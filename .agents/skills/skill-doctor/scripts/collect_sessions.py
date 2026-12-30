#!/usr/bin/env python3
"""Collect local Claude Code, Codex, Cursor, Warp, Pi, Grok Build, and ZCode sessions and skills for scoring.

Scans Claude Code project history, Codex rollout files, Cursor Agent
transcripts, Warp's local
conversation databases, Pi agent session JSONL, Grok Build chat history,
and/or ZCode model-io rollouts, discovers installed skills, detects which
sessions used which skills, and emits:

  <out>/inventory.json        - skills, per-session stats, sampling decisions
  <out>/transcripts/<id>.md   - condensed transcripts for sampled sessions

Everything runs locally; nothing is uploaded. Python 3.9+, stdlib only.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import deque
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote
from warp_decoder import ProtobufDecodeError, decode_task

MAX_WARP_CONVERSATION_BYTES = 32 * 1024 * 1024
MAX_MSG_CHARS = 1500
MAX_TOOL_CHARS = 500
MAX_TRANSCRIPT_ENTRIES = 160
TRANSCRIPT_HEAD = 100
TRANSCRIPT_TAIL = 40

CODE_EDIT_HINTS = ("apply_patch", "*** Begin Patch", "edit_file", "create_file", "str_replace", "write_file")
CLAUDE_CODE_EDIT_TOOLS = {"Edit", "MultiEdit", "NotebookEdit", "Write"}
GENERIC_EDIT_TOOLS = {"edit", "write", "apply_patch", "edit_file", "write_file", "str_replace", "search_replace"}
CURSOR_EDIT_TOOLS = {"ApplyPatch", "Delete", "EditNotebook", "StrReplace", "Write"}
CURSOR_QUERY_RE = re.compile(
    r"<user_query>\s*(.*?)\s*</user_query>",
    re.DOTALL,
)
CURSOR_TIMESTAMP_RE = re.compile(
    r"<timestamp>[^,]+,\s+"
    r"([A-Z][a-z]{2} \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M) "
    r"\(UTC([+-]\d{1,2})(?::(\d{2}))?\)</timestamp>"
)
CURSOR_ATTACHED_SKILL_RE = re.compile(
    r"^Skill Name:\s*([^\n]+)$",
    re.MULTILINE,
)
CURSOR_ATTACHED_SKILLS_BLOCK_RE = re.compile(
    r"<manually_attached_skills>\s*(.*?)\s*</manually_attached_skills>",
    re.DOTALL,
)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--harness",
        choices=(
            "auto",
            "all",
            "claude",
            "codex",
            "cursor",
            "warp",
            "pi",
            "grok",
            "zcode",
            "hermes",
        ),
        default="auto",
        help="session source (default: auto; scans every locally available source)",
    )
    p.add_argument(
        "--cursor-home",
        default=os.environ.get("CURSOR_HOME", "~/.cursor"),
        help="Cursor home directory (default: CURSOR_HOME or ~/.cursor)",
    )
    p.add_argument(
        "--cursor-transcript",
        action="append",
        default=[],
        help="explicit Cursor transcript JSONL path (repeatable)",
    )
    p.add_argument(
        "--claude-home",
        default=os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"),
        help="Claude Code config directory (default: CLAUDE_CONFIG_DIR or ~/.claude)",
    )
    p.add_argument("--codex-home", default=os.environ.get("CODEX_HOME", "~/.codex"))
    p.add_argument(
        "--pi-home",
        default="~/.pi/agent",
        help="Pi agent home (default: ~/.pi/agent)",
    )
    p.add_argument(
        "--grok-home",
        default="~/.grok",
        help="Grok Build home (default: ~/.grok)",
    )
    p.add_argument(
        "--zcode-home",
        default="~/.zcode",
        help="ZCode home (default: ~/.zcode)",
    )
    p.add_argument(
        "--hermes-home",
        default=None,
        help="Hermes Agent home containing state.db (default: HERMES_HOME, ~/.hermes, then ~)",
    )
    p.add_argument(
        "--warp-db",
        action="append",
        default=[],
        help="explicit Warp warp.sqlite path (repeatable)",
    )
    p.add_argument(
        "--warp-data-dir",
        default=os.environ.get("WARP_DATA_DIR"),
        help="directory containing Warp channel data directories",
    )
    p.add_argument(
        "--repo",
        action="append",
        default=[],
        help="project to include (repeatable; default: git root of cwd, else cwd)",
    )
    p.add_argument(
        "--all-conversations",
        action="store_true",
        help="score conversations from every project represented in local history",
    )
    p.add_argument("--include-global-skills", action="store_true",
                   help="also discover skills outside the repo (~/.codex/skills, ~/.cursor/skills, ~/.agents/skills, ~/.claude/skills, ~/.pi/agent/skills, ~/.grok/skills, ~/.zcode/skills, Hermes home/skills)")
    p.add_argument("--days", type=int, default=45, help="only consider sessions modified in the last N days")
    p.add_argument("--max-sessions", type=int, default=12, help="max sessions to sample for scoring (0 = no limit)")
    p.add_argument("--per-skill", type=int, default=3, help="max sampled sessions per skill (0 = no limit)")
    p.add_argument("--no-skill", type=int, default=4, help="max sampled sessions that used no skill (0 = no limit)")
    p.add_argument("--skills-dir", action="append", default=[], help="extra skills directory to scan (repeatable)")
    p.add_argument("--include-subagents", action="store_true", help="include subagent/child sessions")
    p.add_argument("--out", default="./skill-doctor-report")
    return p.parse_args()


def resolve_repo(repo_arg) -> Path:
    if repo_arg:
        return Path(repo_arg).expanduser().resolve()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10
        )
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
    except (subprocess.TimeoutExpired, OSError):
        pass
    return Path.cwd().resolve()


def resolve_repos(repo_args):
    if not repo_args:
        return [resolve_repo(None)]
    repos = []
    seen = set()
    for value in repo_args:
        repo = resolve_repo(value)
        if repo in seen:
            continue
        seen.add(repo)
        repos.append(repo)
    return repos


def discover_skills(repos, codex_home: Path, cursor_home, extra_dirs, include_global: bool,
                    pi_home: Path = None, grok_home: Path = None, zcode_home: Path = None,
                    hermes_home: Path = None):
    if isinstance(repos, Path):
        repos = [repos]
    roots = []
    for repo in repos:
        roots.extend((
            repo / ".agents" / "skills",
            repo / ".claude" / "skills",
            repo / ".codex" / "skills",
            repo / ".cursor" / "skills",
        ))
    if include_global:
        roots += [
            codex_home / "skills",
            Path.home() / ".agents" / "skills",
            Path.home() / ".claude" / "skills",
        ]
        if cursor_home is not None:
            roots.append(Path(cursor_home) / "skills")
        for home in (pi_home, grok_home, zcode_home, hermes_home):
            if home is not None:
                roots.append(Path(home) / "skills")
    roots += [Path(d).expanduser() for d in extra_dirs]

    skills = {}
    for root in roots:
        if not root.is_dir():
            continue
        for skill_md in sorted(root.glob("*/SKILL.md")):
            name = skill_md.parent.name
            if name in skills:
                continue
            try:
                text = skill_md.read_text(errors="replace")
            except OSError:
                continue
            desc = ""
            m = re.search(r"^description:\s*(.+)$", text, re.MULTILINE)
            if m:
                desc = m.group(1).strip().strip("\"'")[:300]
            skills[name] = {
                "name": name,
                "path": str(skill_md),
                "description": desc,
                "bytes": skill_md.stat().st_size,
                "modified_at": datetime.fromtimestamp(skill_md.stat().st_mtime, tz=timezone.utc).isoformat(),
            }
    return skills


def find_codex_session_files(codex_home: Path, cutoff: datetime):
    files = []
    for sub in ("sessions", "archived_sessions"):
        root = codex_home / sub
        if not root.is_dir():
            continue
        for f in root.rglob("rollout-*.jsonl"):
            try:
                mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            if mtime >= cutoff:
                files.append((mtime, f))
    files.sort(key=lambda t: t[0], reverse=True)
    return files


def find_claude_session_files(claude_home: Path, cutoff: datetime, include_subagents: bool):
    """Find recent Claude Code parent sessions and, optionally, sidechains."""
    projects = claude_home / "projects"
    if not projects.is_dir():
        return []

    candidates = list(projects.glob("*/*.jsonl"))
    if include_subagents:
        candidates.extend(projects.glob("*/*/subagents/*.jsonl"))

    files = []
    for path in candidates:
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime >= cutoff:
            files.append((mtime, path))
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f" …[truncated {len(text) - limit} chars]"


def extract_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                t = block.get("text") or block.get("content") or ""
                if isinstance(t, str) and t:
                    parts.append(t)
            elif isinstance(block, str):
                parts.append(block)
    return "\n".join(parts)


def detect_skill_candidates(text: str):
    """Extract possible installed-skill names from one tool argument payload."""
    normalized = text.replace("\\", "/")
    candidates = set(re.findall(r"(?:^|/)skills/+([^/]+)/+", normalized))
    candidates.update(re.findall(
        r'"(?:skill|name|bundled_skill_id)"\s*:\s*"([^"]+)"',
        normalized,
    ))
    return candidates


def parse_cursor_prompt_timestamp(text):
    match = CURSOR_TIMESTAMP_RE.search(text)
    if not match:
        return None
    local_time, hour_text, minute_text = match.groups()
    offset_hours = int(hour_text)
    offset_minutes = int(minute_text or "0")
    if offset_hours < 0:
        offset_minutes = -offset_minutes
    tz = timezone(timedelta(hours=offset_hours, minutes=offset_minutes))
    try:
        parsed = datetime.strptime(
            local_time,
            "%b %d, %Y, %I:%M %p",
        )
    except ValueError:
        return None
    return parsed.replace(tzinfo=tz).isoformat()


def extract_cursor_user_payload(text):
    attached_skills = set()
    for block in CURSOR_ATTACHED_SKILLS_BLOCK_RE.findall(text):
        attached_skills.update(
            name.strip()
            for name in CURSOR_ATTACHED_SKILL_RE.findall(block)
            if name.strip()
        )
        attached_skills.update(detect_skill_candidates(block))
    timestamp = parse_cursor_prompt_timestamp(text)
    query = CURSOR_QUERY_RE.search(text)
    if query:
        return query.group(1).strip(), timestamp, attached_skills
    if looks_injected(text):
        return "", timestamp, attached_skills
    return text.strip(), timestamp, attached_skills


def cursor_cwd_candidates_from_tool_input(value):
    if not isinstance(value, dict):
        return [], []
    working_directories = []
    path_directories = []
    for key in ("working_directory", "cwd", "target_directory"):
        candidate = value.get(key)
        if isinstance(candidate, str) and os.path.isabs(candidate):
            working_directories.append(candidate)
    for key in ("path", "file_path"):
        candidate = value.get(key)
        if not isinstance(candidate, str) or not os.path.isabs(candidate):
            continue
        path = Path(candidate)
        path_directories.append(str(path if path.is_dir() else path.parent))
    nested = value.get("arguments")
    if isinstance(nested, dict):
        nested_working, nested_paths = cursor_cwd_candidates_from_tool_input(
            nested
        )
        working_directories.extend(nested_working)
        path_directories.extend(nested_paths)
    return working_directories, path_directories


def normalize_cursor_candidate(value):
    try:
        return str(Path(value).expanduser().resolve())
    except OSError:
        return str(Path(value).expanduser())


@lru_cache(maxsize=None)
def _git_root_for_normalized_directory(normalized_directory):
    path = Path(normalized_directory)
    if not path.is_dir():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return str(Path(result.stdout.strip()).resolve())


def git_root_for_directory(value):
    return _git_root_for_normalized_directory(
        normalize_cursor_candidate(value)
    )


git_root_for_directory.cache_clear = (
    _git_root_for_normalized_directory.cache_clear
)
git_root_for_directory.cache_info = (
    _git_root_for_normalized_directory.cache_info
)


def unique_cursor_candidates(*groups):
    candidates = []
    seen = set()
    for group in groups:
        for value in group:
            normalized = normalize_cursor_candidate(value)
            if normalized in seen:
                continue
            seen.add(normalized)
            candidates.append(normalized)
    return candidates


def select_cursor_cwd(workspace_hint, working_directories, path_directories):
    if workspace_hint:
        return str(Path(workspace_hint).expanduser().resolve())
    if working_directories:
        return working_directories[0]
    if path_directories:
        return path_directories[0]
    return None


def iter_jsonl_records(path: Path):
    """Yield every valid JSON object without loading the whole file."""
    stream = path.open("r", encoding="utf-8", errors="replace")

    def records():
        with stream:
            for line in stream:
                try:
                    yield json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue

    return records()


class TranscriptBuffer:
    """Keep complete short transcripts and a bounded head/tail for long ones."""

    def __init__(self):
        self._entries = []
        self._tail = None
        self._total = 0

    def append(self, entry):
        self._total += 1
        if self._tail is None:
            self._entries.append(entry)
            if len(self._entries) > MAX_TRANSCRIPT_ENTRIES:
                self._tail = deque(self._entries[-TRANSCRIPT_TAIL:], maxlen=TRANSCRIPT_TAIL)
                self._entries = self._entries[:TRANSCRIPT_HEAD]
        else:
            self._tail.append(entry)

    def finish(self):
        if self._tail is None:
            return self._entries
        omitted = self._total - TRANSCRIPT_HEAD - TRANSCRIPT_TAIL
        return self._entries + [
            ("note", f"[... {omitted} entries omitted ...]")
        ] + list(self._tail)


def cursor_project_key(path: Path) -> str:
    """Best-effort encoding observed in Cursor's local project directory.

    Runs of non-alphanumerics collapse to one hyphen: ``/Users/a.b/.herdr/x``
    is stored as ``Users-a-b-herdr-x``.
    """
    text = str(path.expanduser().resolve())
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")


def find_cursor_session_files(
    cursor_home: Path,
    cutoff: datetime,
    include_subagents: bool,
    explicit_paths,
    return_explicit_counts=False,
):
    candidates = []
    root = cursor_home / "projects"
    if root.is_dir():
        candidates.extend(
            root.glob("*/agent-transcripts/*/*.jsonl")
        )
        if include_subagents:
            candidates.extend(
                root.glob(
                    "*/agent-transcripts/*/subagents/*.jsonl"
                )
            )

    files = []
    seen = set()
    for path in candidates:
        try:
            resolved = path.resolve()
            modified = datetime.fromtimestamp(
                resolved.stat().st_mtime,
                tz=timezone.utc,
            )
        except OSError:
            continue
        if resolved in seen or modified < cutoff:
            continue
        if resolved.parent.name == "subagents" and not include_subagents:
            continue
        seen.add(resolved)
        files.append((modified, path))

    explicit_seen = set()
    explicit_accepted = 0
    for value in explicit_paths:
        path = Path(value).expanduser()
        try:
            resolved = path.resolve()
        except OSError as exc:
            print(
                f"warning: rejected explicit Cursor transcript {path}: {exc}",
                file=sys.stderr,
            )
            continue
        if resolved in explicit_seen:
            print(
                f"warning: rejected explicit Cursor transcript {path}: "
                "duplicate path",
                file=sys.stderr,
            )
            continue
        explicit_seen.add(resolved)
        try:
            modified = datetime.fromtimestamp(
                resolved.stat().st_mtime,
                tz=timezone.utc,
            )
            with resolved.open("r", encoding="utf-8", errors="replace"):
                pass
        except OSError as exc:
            print(
                f"warning: rejected explicit Cursor transcript {path}: "
                f"not readable ({exc})",
                file=sys.stderr,
            )
            continue
        if modified < cutoff:
            print(
                f"warning: rejected explicit Cursor transcript {path}: "
                "older than cutoff",
                file=sys.stderr,
            )
            continue
        if resolved.parent.name == "subagents" and not include_subagents:
            print(
                f"warning: rejected explicit Cursor transcript {path}: "
                "subagents are excluded",
                file=sys.stderr,
            )
            continue
        explicit_accepted += 1
        if resolved not in seen:
            seen.add(resolved)
            files.append((modified, resolved))
    files.sort(key=lambda item: item[0], reverse=True)
    if return_explicit_counts:
        return files, {
            "requested": len(explicit_paths),
            "accepted": explicit_accepted,
        }
    return files


def cursor_project_name(path: Path, cursor_home: Path):
    """The ``~/.cursor/projects/<name>`` directory a transcript lives under."""
    try:
        return path.resolve().relative_to(
            (cursor_home / "projects").resolve()
        ).parts[0]
    except (OSError, ValueError, IndexError):
        return None


def cursor_workspace_hint(path: Path, repos, cursor_home: Path):
    project_name = cursor_project_name(path, cursor_home)
    if not project_name:
        return None
    for repo in repos:
        resolved = repo.expanduser().resolve()
        if project_name == cursor_project_key(resolved):
            return resolved
    return None


def cursor_workspace_from_candidates(path: Path, candidates, cursor_home: Path):
    """Find the workspace folder whose encoded key names the transcript's
    project directory, searching each tool-derived directory and its parents.

    Used when no --repo was given, so the workspace cannot be matched against
    selected repositories. Returns None when nothing matches (for example the
    ``empty-window`` project).
    """
    project_name = cursor_project_name(path, cursor_home)
    if not project_name:
        return None
    for candidate in candidates:
        current = Path(candidate)
        for directory in (current, *current.parents):
            if cursor_project_key(directory) == project_name:
                return str(directory)
    return decode_cursor_project_key(project_name)


@lru_cache(maxsize=None)
def decode_cursor_project_key(project_name, root="/", max_depth=12):
    """Find an existing directory whose encoded key equals project_name.

    The encoding is lossy (``a-b`` and ``a.b`` both become ``a-b``), so walk
    the filesystem from root and follow only entries whose encoded name is a
    prefix of what remains. Returns None when no directory matches, as for
    deleted temp workspaces.
    """
    def walk(directory, remaining, depth):
        if depth > max_depth:
            return None
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return None
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            key = re.sub(r"[^A-Za-z0-9]+", "-", entry.name).strip("-")
            if not key:
                continue
            if remaining == key:
                return str(Path(entry.path).resolve())
            if remaining.startswith(key + "-"):
                found = walk(entry.path, remaining[len(key) + 1:], depth + 1)
                if found:
                    return found
        return None

    return walk(root, project_name, 0)


def parse_claude_session(path: Path, skill_names, include_subagents: bool):
    """Normalize one Claude Code JSONL session to the shared transcript shape."""
    try:
        records = iter_jsonl_records(path)
    except OSError:
        return None

    meta = {}
    stats = {
        "user_turns": 0,
        "assistant_turns": 0,
        "tool_calls": 0,
        "repeated_tool_calls": 0,
        "error_outputs": 0,
    }
    entries = TranscriptBuffer()
    seen_calls = {}
    seen_assistant_messages = set()
    used_tool_names = set()
    skills_used = set()
    has_code_edit_hint = False
    first_ts = last_ts = None
    is_sidechain = False

    for obj in records:
        ts = obj.get("timestamp")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts

        if obj.get("isSidechain"):
            is_sidechain = True
            if not include_subagents:
                return None

        if not meta and obj.get("sessionId"):
            session_id = obj.get("sessionId")
            agent_id = obj.get("agentId")
            meta = {
                "id": f"{session_id}-{agent_id}" if agent_id else session_id,
                "cwd": obj.get("cwd"),
                "started_at": ts,
                "originator": "claude-code",
                "thread_source": "subagent" if obj.get("isSidechain") else None,
                "cli_version": obj.get("version"),
                "entrypoint": obj.get("entrypoint"),
            }
        elif meta:
            meta["cwd"] = meta.get("cwd") or obj.get("cwd")
            meta["started_at"] = meta.get("started_at") or ts
            meta["cli_version"] = meta.get("cli_version") or obj.get("version")
            meta["entrypoint"] = meta.get("entrypoint") or obj.get("entrypoint")
            agent_id = obj.get("agentId")
            if agent_id and not meta["id"].endswith(f"-{agent_id}"):
                meta["id"] = f"{obj.get('sessionId') or meta['id']}-{agent_id}"

        record_type = obj.get("type")
        message = obj.get("message")
        if record_type not in ("user", "assistant") or not isinstance(message, dict):
            continue

        role = message.get("role") or record_type
        content = message.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        has_user_text = False

        if role == "assistant":
            message_id = message.get("id") or obj.get("uuid")
            if message_id and message_id not in seen_assistant_messages:
                seen_assistant_messages.add(message_id)
                stats["assistant_turns"] += 1

        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str) or not text or looks_injected(text):
                    continue
                if role == "user":
                    has_user_text = True
                    entries.append(("user", truncate(text, MAX_MSG_CHARS)))
                elif role == "assistant":
                    entries.append(("assistant", truncate(text, MAX_MSG_CHARS)))
            elif block_type == "tool_use":
                stats["tool_calls"] += 1
                name = str(block.get("name") or "unknown")
                args = block.get("input") or {}
                args_text = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                key = hashlib.sha1((name + args_text).encode()).hexdigest()
                seen_calls[key] = seen_calls.get(key, 0) + 1
                if seen_calls[key] > 1:
                    stats["repeated_tool_calls"] += 1
                used_tool_names.add(name)
                skills_used.update(detect_skill_candidates(args_text))
                has_code_edit_hint = has_code_edit_hint or any(
                    hint in args_text for hint in CODE_EDIT_HINTS
                )
                if name == "Skill" and isinstance(args, dict):
                    skill_name = args.get("skill")
                    if skill_name:
                        skills_used.add(skill_name)
                entries.append((f"tool:{name}", truncate(args_text, MAX_TOOL_CHARS)))
            elif block_type == "tool_result":
                result = extract_text(block.get("content"))
                low = result[:2000].lower()
                if block.get("is_error") or "error" in low or "failed" in low or "traceback" in low:
                    stats["error_outputs"] += 1
                entries.append(("output", truncate(result, MAX_TOOL_CHARS)))

        if role == "user" and has_user_text:
            stats["user_turns"] += 1

    if not meta:
        meta = {
            "id": path.stem,
            "cwd": None,
            "started_at": first_ts,
            "originator": "claude-code",
            "thread_source": "subagent" if is_sidechain else None,
        }
    elif is_sidechain:
        meta["thread_source"] = "subagent"

    stats["first_ts"] = first_ts
    stats["last_ts"] = last_ts
    stats["has_code_edits"] = (
        bool(used_tool_names & CLAUDE_CODE_EDIT_TOOLS)
        or has_code_edit_hint
    )
    return meta, stats, entries.finish(), sorted(skills_used)


def parse_cursor_session(
    path: Path,
    skill_names,
    include_subagents: bool,
    workspace_hint=None,
):
    """Normalize one Cursor Agent JSONL transcript."""
    is_subagent = path.parent.name == "subagents"
    if is_subagent and not include_subagents:
        return None
    try:
        records = iter_jsonl_records(path)
        modified_at = datetime.fromtimestamp(
            path.stat().st_mtime,
            tz=timezone.utc,
        ).isoformat()
    except OSError:
        return None

    meta = {
        "id": path.stem,
        "cwd": str(workspace_hint) if workspace_hint else None,
        "started_at": None,
        "originator": "cursor",
        "thread_source": "subagent" if is_subagent else None,
    }
    stats = {
        "user_turns": 0,
        "assistant_turns": 0,
        "tool_calls": 0,
        "repeated_tool_calls": 0,
        "error_outputs": 0,
    }
    entries = TranscriptBuffer()
    seen_calls = {}
    skills_used = set()
    used_tool_names = set()
    working_directories = []
    path_directories = []
    has_code_edit_hint = False
    first_ts = last_ts = None

    for obj in records:
        if not isinstance(obj, dict):
            continue
        message = obj.get("message") or {}
        if not isinstance(message, dict):
            continue
        role = obj.get("role") or message.get("role")
        record_ts = obj.get("timestamp") or message.get("timestamp")
        if isinstance(record_ts, str):
            first_ts = first_ts or record_ts
            last_ts = record_ts
        content = message.get("content")
        blocks = content if isinstance(content, list) else [
            {"type": "text", "text": content}
        ]
        has_user_text = False
        has_assistant_content = False

        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str) or not text:
                    continue
                if role == "user":
                    visible, prompt_ts, attached = extract_cursor_user_payload(
                        text
                    )
                    skills_used.update(attached)
                    if prompt_ts:
                        first_ts = first_ts or prompt_ts
                        last_ts = prompt_ts
                    if visible:
                        has_user_text = True
                        entries.append((
                            "user",
                            truncate(visible, MAX_MSG_CHARS),
                        ))
                elif role == "assistant" and not looks_injected(text):
                    has_assistant_content = True
                    entries.append((
                        "assistant",
                        truncate(text, MAX_MSG_CHARS),
                    ))
            elif block_type == "tool_use":
                has_assistant_content = True
                stats["tool_calls"] += 1
                name = str(block.get("name") or "unknown")
                args = block.get("input") or {}
                args_text = (
                    args
                    if isinstance(args, str)
                    else json.dumps(args, ensure_ascii=False, sort_keys=True)
                )
                key = hashlib.sha1((name + args_text).encode()).hexdigest()
                seen_calls[key] = seen_calls.get(key, 0) + 1
                if seen_calls[key] > 1:
                    stats["repeated_tool_calls"] += 1
                used_tool_names.add(name)
                skills_used.update(detect_skill_candidates(args_text))
                has_code_edit_hint = has_code_edit_hint or any(
                    hint in args_text for hint in CODE_EDIT_HINTS
                )
                working, paths = cursor_cwd_candidates_from_tool_input(args)
                working_directories.extend(working)
                path_directories.extend(paths)
                entries.append((
                    f"tool:{name}",
                    truncate(args_text, MAX_TOOL_CHARS),
                ))
            elif block_type == "tool_result" or role in (
                "tool",
                "toolResult",
            ):
                result = extract_text(
                    block.get("content") or block.get("text")
                )
                if not result:
                    continue
                low = result[:2000].lower()
                if (
                    block.get("is_error")
                    or block.get("isError")
                    or "error" in low
                    or "failed" in low
                    or "traceback" in low
                ):
                    stats["error_outputs"] += 1
                entries.append((
                    "output",
                    truncate(result, MAX_TOOL_CHARS),
                ))

        if role == "user" and has_user_text:
            stats["user_turns"] += 1
        elif role == "assistant" and has_assistant_content:
            stats["assistant_turns"] += 1

    stats["first_ts"] = first_ts or modified_at
    stats["last_ts"] = last_ts or modified_at
    stats["has_code_edits"] = (
        bool(used_tool_names & CURSOR_EDIT_TOOLS)
        or bool(used_tool_names & GENERIC_EDIT_TOOLS)
        or has_code_edit_hint
    )
    meta["_cwd_candidates"] = unique_cursor_candidates(
        working_directories,
        path_directories,
    )
    meta["cwd"] = select_cursor_cwd(
        workspace_hint,
        working_directories,
        path_directories,
    )
    meta["started_at"] = stats["first_ts"]
    return (
        meta,
        stats,
        entries.finish(),
        sorted(skills_used),
    )


def looks_injected(text: str) -> bool:
    head = text.lstrip()[:80]
    return head.startswith("<") and any(
        tag in head
        for tag in (
            "environment_context", "user_instructions", "ENVIRONMENT", "system-reminder",
            "permissions", "collaboration_mode", "recommended_plugins", "turn_context",
            "user_info",
        )
    )


def parse_codex_session(path: Path, skill_names, include_subagents: bool):
    """Returns (meta, stats, entries) or None if the session should be skipped."""
    try:
        records = iter_jsonl_records(path)
    except OSError:
        return None

    meta = {}
    stats = {"user_turns": 0, "assistant_turns": 0, "tool_calls": 0, "repeated_tool_calls": 0, "error_outputs": 0}
    entries = TranscriptBuffer()
    seen_calls = {}
    skills_used = set()
    has_code_edits = False
    first_ts = last_ts = None

    for obj in records:
        ltype = obj.get("type")
        payload = obj.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        ts = obj.get("timestamp")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts

        if ltype == "session_meta":
            meta = {
                "id": payload.get("id") or payload.get("session_id") or path.stem,
                "cwd": payload.get("cwd"),
                "started_at": payload.get("timestamp"),
                "originator": payload.get("originator"),
                "thread_source": payload.get("thread_source"),
                "cli_version": payload.get("cli_version"),
            }
            source = payload.get("source")
            is_subagent = payload.get("thread_source") == "subagent" or (
                isinstance(source, dict) and "subagent" in source
            )
            if is_subagent and not include_subagents:
                return None

        elif ltype == "event_msg":
            ptype = payload.get("type")
            if ptype == "user_message":
                stats["user_turns"] += 1
            elif ptype == "agent_message":
                stats["assistant_turns"] += 1

        elif ltype == "response_item":
            ptype = payload.get("type")
            if ptype == "message":
                role = payload.get("role")
                text = extract_text(payload.get("content"))
                if not text:
                    continue
                if role == "user":
                    if looks_injected(text):
                        continue
                    entries.append(("user", truncate(text, MAX_MSG_CHARS)))
                elif role == "assistant":
                    entries.append(("assistant", truncate(text, MAX_MSG_CHARS)))
            elif ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                stats["tool_calls"] += 1
                name = payload.get("name") or ptype
                args = payload.get("arguments") or payload.get("input") or ""
                if not isinstance(args, str):
                    args = json.dumps(args)
                key = hashlib.sha1((name + args).encode()).hexdigest()
                seen_calls[key] = seen_calls.get(key, 0) + 1
                if seen_calls[key] > 1:
                    stats["repeated_tool_calls"] += 1
                skills_used.update(detect_skill_candidates(args))
                has_code_edits = has_code_edits or any(
                    hint in args for hint in CODE_EDIT_HINTS
                )
                entries.append((f"tool:{name}", truncate(args, MAX_TOOL_CHARS)))
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                out = payload.get("output") or ""
                if not isinstance(out, str):
                    out = json.dumps(out)
                low = out[:2000].lower()
                if "error" in low or "failed" in low or "traceback" in low:
                    stats["error_outputs"] += 1
                entries.append(("output", truncate(out, MAX_TOOL_CHARS)))

    if not meta:
        meta = {"id": path.stem, "cwd": None, "started_at": first_ts}

    stats["first_ts"] = first_ts
    stats["last_ts"] = last_ts
    stats["has_code_edits"] = has_code_edits
    return meta, stats, entries.finish(), sorted(skills_used)


def parse_sqlite_timestamp(value):
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_activity_timestamp(value):
    """Parse an ISO string or epoch (seconds or milliseconds) to aware UTC."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e12 else value
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        return parse_sqlite_timestamp(value)
    return None


def session_recency(session):
    """Sort key: the conversation's last activity, not the file's mtime.

    Harnesses and sync tools rewrite old session files (Claude Code does),
    which would otherwise put weeks-old conversations ahead of recent ones.
    Falls back to the file mtime when no activity timestamp was parsed.
    """
    last = parse_activity_timestamp(session.get("stats", {}).get("last_ts"))
    if last is None:
        last = parse_activity_timestamp(session.get("modified_at"))
    return last or datetime.min.replace(tzinfo=timezone.utc)


def discover_warp_databases(explicit_paths=(), data_dir=None):
    """Find Warp channel databases, preferring explicit paths when provided."""
    candidates = []
    for value in explicit_paths:
        candidates.append(Path(value).expanduser())

    roots = []
    if data_dir:
        roots.append(Path(data_dir).expanduser())
    elif sys.platform == "darwin":
        roots.append(
            Path.home()
            / "Library"
            / "Group Containers"
            / "2BBY89MBSN.dev.warp"
            / "Library"
            / "Application Support"
        )
    elif sys.platform.startswith("linux"):
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        roots.extend((xdg_data / "warp-terminal", xdg_data / "warp"))
    elif os.name == "nt" and os.environ.get("APPDATA"):
        roots.append(Path(os.environ["APPDATA"]) / "Warp")

    for root in roots:
        if root.is_file():
            candidates.append(root)
            continue
        candidates.append(root / "warp.sqlite")
        if root.is_dir():
            candidates.extend(root.glob("*/warp.sqlite"))

    databases = []
    seen = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        databases.append(resolved)
    return sorted(databases)


def open_warp_database(path):
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def warp_database_has_sessions(connection):
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'agent_conversations'"
    ).fetchone()
    return row is not None

def sqlite_table_columns(connection, table):
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}


def find_warp_conversations(databases, cutoff):
    """Return newest copies of Warp conversations across installed channels."""
    newest_by_id = {}
    scanned = 0
    cutoff_text = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    for database in databases:
        connection = None
        try:
            connection = open_warp_database(database)
            if not warp_database_has_sessions(connection):
                continue
            conversation_columns = sqlite_table_columns(connection, "agent_conversations")
            summary_expression = "summary" if "summary" in conversation_columns else "NULL"
            rows = connection.execute(
                f"""
                SELECT conversation_id, conversation_data, last_modified_at,
                       {summary_expression} AS summary
                FROM agent_conversations
                WHERE last_modified_at >= ?
                ORDER BY last_modified_at DESC
                """,
                (cutoff_text,),
            ).fetchall()
        except sqlite3.Error as exc:
            print(f"warning: could not read Warp database {database}: {exc}", file=sys.stderr)
            continue
        finally:
            if connection is not None:
                connection.close()
        scanned += len(rows)
        for row in rows:
            modified_at = parse_sqlite_timestamp(row["last_modified_at"])
            if modified_at is None or modified_at < cutoff:
                continue
            record = {
                "conversation_id": row["conversation_id"],
                "conversation_data": row["conversation_data"],
                "summary": row["summary"],
                "modified_at": modified_at,
                "database": database,
                "channel": database.parent.name,
            }
            existing = newest_by_id.get(record["conversation_id"])
            if existing is None or modified_at > existing["modified_at"]:
                newest_by_id[record["conversation_id"]] = record
    records = sorted(newest_by_id.values(), key=lambda row: row["modified_at"], reverse=True)
    return records, scanned


def resolve_hermes_home(explicit_path=None):
    """Resolve the Hermes home used for global skill discovery.

    Preference order matches database discovery: explicit path, HERMES_HOME,
    ~/.hermes, then ~/.
    """
    roots = []
    if explicit_path:
        roots.append(Path(explicit_path).expanduser())
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        roots.append(Path(env_home).expanduser())
    roots.append(Path.home() / ".hermes")
    roots.append(Path.home())

    resolved_roots = []
    seen = set()
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        resolved_roots.append(resolved)

    for root in resolved_roots:
        if (root / "state.db").is_file():
            return root
    return resolved_roots[0] if resolved_roots else Path.home().resolve()


def discover_hermes_databases(explicit_path=None):
    """Find Hermes Agent ``state.db`` files (HERMES_HOME, ~/.hermes, ~)."""
    if explicit_path:
        roots = [Path(explicit_path).expanduser()]
    else:
        roots = []
        env_home = os.environ.get("HERMES_HOME")
        if env_home:
            roots.append(Path(env_home).expanduser())
        roots.extend((Path.home() / ".hermes", Path.home()))
    seen = set()
    databases = []
    for root in roots:
        try:
            resolved_root = root.resolve()
        except OSError:
            continue
        candidate = resolved_root / "state.db"
        if candidate in seen or not candidate.is_file():
            continue
        seen.add(candidate)
        databases.append(candidate)
    return databases


def hermes_database_has_sessions(connection):
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions'"
    ).fetchone()
    return row is not None


def parse_epoch_timestamp(value):
    """Parse a float/int epoch-seconds column into an aware UTC datetime."""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def parse_hermes_session(connection, session_row, skill_names, include_subagents: bool):
    """Normalize one Hermes Agent session (from state.db) to the shared transcript shape."""
    if session_row["parent_session_id"] and not include_subagents:
        return None
    meta = {
        "id": session_row["id"],
        "source": session_row["source"] or "cli",
        "cwd": session_row["cwd"],
        "title": session_row["title"] or session_row["display_name"],
    }
    stats = {
        "user_turns": 0,
        "assistant_turns": 0,
        "tool_calls": 0,
        "repeated_tool_calls": 0,
        "error_outputs": 0,
    }
    entries = TranscriptBuffer()
    seen_calls = {}
    used_tool_names = set()
    skills_used = detect_skill_candidates(session_row["cwd"] or "")
    has_code_edit_hint = False
    first_ts = last_ts = None

    rows = connection.execute(
        """
        SELECT role, content, tool_calls, timestamp
        FROM messages
        WHERE session_id = ?
        ORDER BY timestamp
        """,
        (session_row["id"],),
    ).fetchall()
    for row in rows:
        ts = parse_epoch_timestamp(row["timestamp"])
        if ts is not None:
            first_ts = first_ts or ts
            last_ts = ts
        role = row["role"]
        tool_calls_raw = row["tool_calls"]
        content = row["content"] or ""
        if role == "user" and content.strip():
            if looks_injected(content):
                continue
            stats["user_turns"] += 1
            entries.append(("user", truncate(content, MAX_MSG_CHARS)))
        elif role == "assistant":
            stats["assistant_turns"] += 1
            if content.strip() and not looks_injected(content):
                skills_used |= detect_skill_candidates(content) & set(skill_names)
                entries.append(("assistant", truncate(content, MAX_MSG_CHARS)))
            if tool_calls_raw:
                try:
                    parsed_calls = json.loads(tool_calls_raw)
                except ValueError:
                    parsed_calls = []
                for tool, args_text in assistant_tool_calls({"tool_calls": parsed_calls}):
                    stats["tool_calls"] += 1
                    used_tool_names.add(tool)
                    if tool in CODE_EDIT_HINTS or tool in GENERIC_EDIT_TOOLS:
                        has_code_edit_hint = True
                    call_key = hashlib.sha1((tool + args_text).encode()).hexdigest()
                    seen_calls[call_key] = seen_calls.get(call_key, 0) + 1
                    for name in detect_skill_candidates(args_text) & set(skill_names):
                        skills_used.add(name)
                    if tool == "skill_view":
                        try:
                            payload = json.loads(args_text)
                            name = (payload or {}).get("name")
                            if name in skill_names:
                                skills_used.add(name)
                        except (ValueError, TypeError):
                            pass
                    entries.append((f"tool:{tool}", truncate(args_text, MAX_TOOL_CHARS)))
        elif role == "tool" and content.strip():
            lowered = content[:200].lower()
            if "error" in lowered or "traceback" in lowered:
                stats["error_outputs"] += 1
            entries.append(("tool_output", truncate(content, MAX_TOOL_CHARS)))

    if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
        return None

    for tool, count in seen_calls.items():
        if count > 1:
            stats["repeated_tool_calls"] += count - 1

    session_started_at = parse_epoch_timestamp(session_row["started_at"])
    first_seen = first_ts or session_started_at
    latest_seen = (
        last_ts
        or parse_epoch_timestamp(session_row["last_activity_at"])
        or parse_epoch_timestamp(session_row["ended_at"])
        or first_seen
    )

    if first_seen is not None:
        meta["started_at"] = first_seen.isoformat()
    if latest_seen is not None:
        meta["timestamp"] = latest_seen.isoformat()
    else:
        meta["timestamp"] = datetime.now(tz=timezone.utc).isoformat()
    stats["first_ts"] = first_seen.isoformat() if first_seen is not None else None
    stats["last_ts"] = latest_seen.isoformat() if latest_seen is not None else None
    stats["has_code_edits"] = has_code_edit_hint
    stats["skills"] = sorted(skills_used & set(skill_names))
    return meta, stats, entries.finish(), sorted(skills_used & set(skill_names))


def find_hermes_sessions(databases, cutoff):
    """Return Hermes session rows (with their database) newer than cutoff, newest first."""
    records = []
    scanned = 0
    cutoff_epoch = cutoff.timestamp()
    for database in databases:
        connection = None
        try:
            connection = open_warp_database(database)
            if not hermes_database_has_sessions(connection):
                continue
            columns = sqlite_table_columns(connection, "sessions")
            if "cwd" not in columns:
                continue
            message_columns = sqlite_table_columns(connection, "messages")
            required_message_columns = {"session_id", "role", "content", "tool_calls", "timestamp"}
            if not required_message_columns.issubset(message_columns):
                print(
                    f"warning: skipping Hermes database {database}: incompatible messages schema",
                    file=sys.stderr,
                )
                continue
            rows = connection.execute(
                """
                SELECT id, source, cwd, title, display_name, parent_session_id,
                       started_at, last_activity_at, ended_at
                FROM sessions
                WHERE COALESCE(last_activity_at, ended_at, started_at) >= ?
                ORDER BY COALESCE(last_activity_at, ended_at, started_at) DESC
                """,
                (cutoff_epoch,),
            ).fetchall()
        except sqlite3.Error as exc:
            print(f"warning: could not read Hermes database {database}: {exc}", file=sys.stderr)
            continue
        finally:
            if connection is not None:
                connection.close()
        scanned += len(rows)
        for row in rows:
            records.append((database, row))
    records.sort(
        key=lambda pair: parse_epoch_timestamp(
            pair[1]["last_activity_at"] or pair[1]["ended_at"] or pair[1]["started_at"]
        ) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return records, scanned

def load_warp_conversation_data(record):
    """Load task blobs and ai_query fallback metadata for one conversation."""
    connection = open_warp_database(record["database"])
    try:
        task_rows = connection.execute(
            """
            SELECT task
            FROM agent_tasks
            WHERE conversation_id = ?
            ORDER BY id
            """,
            (record["conversation_id"],),
        ).fetchall()
        query_rows = []
        query_columns = sqlite_table_columns(connection, "ai_queries")
        if {"conversation_id", "start_ts"}.issubset(query_columns):
            working_directory_expression = (
                "working_directory" if "working_directory" in query_columns else "NULL"
            )
            query_rows = connection.execute(
                f"""
                SELECT start_ts, {working_directory_expression} AS working_directory
                FROM ai_queries
                WHERE conversation_id = ?
                ORDER BY start_ts
                """,
                (record["conversation_id"],),
            ).fetchall()
    finally:
        connection.close()
    task_blobs = [bytes(row["task"]) for row in task_rows]
    total_bytes = sum(len(blob) for blob in task_blobs)
    if total_bytes > MAX_WARP_CONVERSATION_BYTES:
        raise ProtobufDecodeError(
            f"conversation task snapshot is {total_bytes} bytes "
            f"(limit {MAX_WARP_CONVERSATION_BYTES})"
        )

    first_query_at = None
    working_directory = None
    for row in query_rows:
        first_query_at = first_query_at or parse_sqlite_timestamp(row["start_ts"])
        working_directory = working_directory or row["working_directory"]
    return task_blobs, first_query_at, working_directory


def skill_name_from_reference(reference, skill_names):
    if not reference:
        return None
    candidates = [
        reference.get("name"),
        reference.get("bundled_skill_id"),
    ]
    path = reference.get("path")
    if path:
        skill_path = Path(path)
        candidates.extend((skill_path.parent.name, skill_path.stem))
    return next((name for name in candidates if name in skill_names), None)


def parse_warp_conversation(record, skill_names, include_subagents):
    """Normalize one persisted Warp conversation to the Codex transcript shape."""
    try:
        conversation_data = json.loads(record["conversation_data"] or "{}")
    except (json.JSONDecodeError, TypeError):
        conversation_data = {}
    is_child = bool(
        conversation_data.get("parent_agent_id")
        or conversation_data.get("parent_conversation_id")
    )
    if is_child and not include_subagents:
        return None

    try:
        summary = json.loads(record["summary"] or "{}")
    except (json.JSONDecodeError, TypeError):
        summary = {}

    try:
        task_blobs, first_query_at, query_cwd = load_warp_conversation_data(record)
        tasks = [decode_task(blob) for blob in task_blobs]
    except (OSError, sqlite3.Error, ProtobufDecodeError) as exc:
        print(
            f"warning: could not decode Warp conversation "
            f"{record['conversation_id']} from {record['channel']}: {exc}",
            file=sys.stderr,
        )
        return None

    messages = []
    sequence = 0
    for task in tasks:
        for message in task["messages"]:
            message["_sequence"] = sequence
            sequence += 1
            messages.append(message)
    messages.sort(
        key=lambda message: (
            message.get("order_key") is None,
            message.get("order_key") or (0, 0),
            message["_sequence"],
        )
    )

    stats = {
        "user_turns": 0,
        "assistant_turns": 0,
        "tool_calls": 0,
        "repeated_tool_calls": 0,
        "error_outputs": 0,
    }
    entries = []
    seen_calls = {}
    skills_used = set()
    first_ts = last_ts = None
    cwd = summary.get("initial_working_directory") or query_cwd
    has_code_edits = False

    for message in messages:
        timestamp = message.get("timestamp")
        if timestamp:
            first_ts = first_ts or timestamp
            last_ts = timestamp
        kind = message["kind"]
        if kind == "user_query":
            text = message.get("text", "")
            cwd = cwd or message.get("cwd")
            if text and not looks_injected(text):
                stats["user_turns"] += 1
                entries.append(("user", truncate(text, MAX_MSG_CHARS)))
        elif kind == "invoke_skill":
            skill_reference = message.get("skill")
            skill_name = skill_name_from_reference(skill_reference, skill_names)
            if skill_name:
                skills_used.add(skill_name)
            if skill_reference:
                entries.append((
                    "skill",
                    truncate(json.dumps(skill_reference, ensure_ascii=False), MAX_TOOL_CHARS),
                ))
            user_query = message.get("user_query") or {}
            text = user_query.get("text", "")
            cwd = cwd or user_query.get("cwd")
            if text and not looks_injected(text):
                stats["user_turns"] += 1
                entries.append(("user", truncate(text, MAX_MSG_CHARS)))
        elif kind == "agent_output":
            text = message.get("text", "")
            if text:
                stats["assistant_turns"] += 1
                entries.append(("assistant", truncate(text, MAX_MSG_CHARS)))
        elif kind == "tool_call":
            stats["tool_calls"] += 1
            name = message.get("name", "unknown")
            payload = message.get("payload", "")
            key = hashlib.sha1((name + payload).encode()).hexdigest()
            seen_calls[key] = seen_calls.get(key, 0) + 1
            if seen_calls[key] > 1:
                stats["repeated_tool_calls"] += 1
            has_code_edits = has_code_edits or name == "apply_file_diffs"
            skill_reference = message.get("skill")
            skill_name = skill_name_from_reference(skill_reference, skill_names)
            if skill_name:
                skills_used.add(skill_name)
            entries.append((f"tool:{name}", truncate(payload, MAX_TOOL_CHARS)))
            if skill_reference:
                entries.append((
                    "skill",
                    truncate(json.dumps(skill_reference, ensure_ascii=False), MAX_TOOL_CHARS),
                ))
        elif kind == "tool_call_result":
            payload = message.get("payload", "")
            cwd = cwd or message.get("cwd")
            low = payload[:2000].lower()
            if "error" in low or "failed" in low or "traceback" in low:
                stats["error_outputs"] += 1
            entries.append(("output", truncate(payload, MAX_TOOL_CHARS)))

    started_at = first_ts or (first_query_at.isoformat() if first_query_at else None)
    meta = {
        "id": record["conversation_id"],
        "cwd": cwd,
        "started_at": started_at,
        "originator": "warp",
        "thread_source": "subagent" if is_child else None,
        "channel": record["channel"],
    }
    stats["first_ts"] = first_ts
    stats["last_ts"] = last_ts
    stats["has_code_edits"] = has_code_edits
    return meta, stats, entries, sorted(skills_used)


def find_pi_session_files(pi_home: Path, cutoff: datetime):
    root = pi_home / "sessions"
    if not root.is_dir():
        return []
    files = []
    for path in root.glob("*/*.jsonl"):
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime >= cutoff:
            files.append((mtime, path))
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def parse_pi_session(path: Path, skill_names, include_subagents: bool):
    """Normalize one Pi agent JSONL session to the shared transcript shape.

    Pi has no subagent sessions; include_subagents is accepted for signature
    compatibility with the Claude parser and ignored.
    """
    try:
        records = iter_jsonl_records(path)
    except OSError:
        return None

    meta = {}
    stats = {"user_turns": 0, "assistant_turns": 0, "tool_calls": 0, "repeated_tool_calls": 0, "error_outputs": 0}
    entries = TranscriptBuffer()
    seen_calls = {}
    used_tool_names = set()
    skills_used = set()
    has_code_edit_hint = False
    first_ts = last_ts = None

    for obj in records:
        record_type = obj.get("type")
        ts = obj.get("timestamp")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts

        if record_type == "session":
            if not meta:
                meta = {
                    "id": obj.get("id") or path.stem,
                    "cwd": obj.get("cwd"),
                    "started_at": ts,
                    "originator": "pi",
                    "thread_source": None,
                }
            else:
                meta["cwd"] = meta.get("cwd") or obj.get("cwd")
                meta["started_at"] = meta.get("started_at") or ts
            continue

        if record_type != "message":
            continue
        message = obj.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]

        if role == "bashExecution":
            command = message.get("command") or ""
            output = message.get("output") or ""
            if not isinstance(command, str) or not isinstance(output, str):
                continue
            stats["tool_calls"] += 1
            key = hashlib.sha1(("bash" + command).encode()).hexdigest()
            seen_calls[key] = seen_calls.get(key, 0) + 1
            if seen_calls[key] > 1:
                stats["repeated_tool_calls"] += 1
            skills_used.update(detect_skill_candidates(command))
            has_code_edit_hint = has_code_edit_hint or any(
                hint in command for hint in CODE_EDIT_HINTS
            )
            entries.append(("tool:bash", truncate(command, MAX_TOOL_CHARS)))
            low = output[:2000].lower()
            exit_code = message.get("exitCode")
            if message.get("cancelled") or (exit_code is not None and exit_code != 0) or (
                "error" in low or "failed" in low or "traceback" in low
            ):
                stats["error_outputs"] += 1
            entries.append(("output", truncate(output, MAX_TOOL_CHARS)))
            continue

        if role == "toolResult":
            message_error = bool(message.get("isError"))
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                result = block.get("text") or ""
                if not isinstance(result, str) or not result:
                    continue
                low = result[:2000].lower()
                if (
                    message_error
                    or block.get("isError")
                    or "error" in low
                    or "failed" in low
                    or "traceback" in low
                ):
                    stats["error_outputs"] += 1
                entries.append(("output", truncate(result, MAX_TOOL_CHARS)))
            continue

        has_user_text = False
        if role == "assistant":
            stats["assistant_turns"] += 1

        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str) or not text or looks_injected(text):
                    continue
                if role == "user":
                    has_user_text = True
                    entries.append(("user", truncate(text, MAX_MSG_CHARS)))
                elif role == "assistant":
                    entries.append(("assistant", truncate(text, MAX_MSG_CHARS)))
            elif block_type == "toolCall":
                stats["tool_calls"] += 1
                name = str(block.get("name") or "unknown")
                args = block.get("arguments") or {}
                args_text = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                key = hashlib.sha1((name + args_text).encode()).hexdigest()
                seen_calls[key] = seen_calls.get(key, 0) + 1
                if seen_calls[key] > 1:
                    stats["repeated_tool_calls"] += 1
                used_tool_names.add(name)
                skills_used.update(detect_skill_candidates(args_text))
                has_code_edit_hint = has_code_edit_hint or any(
                    hint in args_text for hint in CODE_EDIT_HINTS
                )
                entries.append((f"tool:{name}", truncate(args_text, MAX_TOOL_CHARS)))

        if role == "user" and has_user_text:
            stats["user_turns"] += 1

    if not meta:
        meta = {
            "id": path.stem,
            "cwd": None,
            "started_at": first_ts,
            "originator": "pi",
            "thread_source": None,
        }

    stats["first_ts"] = first_ts
    stats["last_ts"] = last_ts
    stats["has_code_edits"] = (
        bool(used_tool_names & GENERIC_EDIT_TOOLS)
        or has_code_edit_hint
    )
    return meta, stats, entries.finish(), sorted(skills_used & set(skill_names))


def find_grok_session_files(grok_home: Path, cutoff: datetime):
    root = grok_home / "sessions"
    if not root.is_dir():
        return []
    files = []
    for path in root.glob("*/*/chat_history.jsonl"):
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime >= cutoff:
            files.append((mtime, path))
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def assistant_tool_calls(message):
    """Extract (name, args_text) pairs from OpenAI-style tool_calls entries."""
    calls = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        name = call.get("name") or fn.get("name") or "unknown"
        args = call.get("arguments")
        if args is None:
            args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        calls.append((str(name), args))
    return calls


def parse_grok_session(path: Path, skill_names, include_subagents: bool):
    """Normalize one Grok Build chat_history.jsonl to the shared transcript shape.

    Grok stores a session as one flat file; subagent activity appears as
    synthetic_reason injections which are skipped, so include_subagents is
    accepted for signature compatibility and ignored.
    """
    try:
        records = iter_jsonl_records(path)
    except OSError:
        return None

    stats = {"user_turns": 0, "assistant_turns": 0, "tool_calls": 0, "repeated_tool_calls": 0, "error_outputs": 0}
    entries = TranscriptBuffer()
    seen_calls = {}
    used_tool_names = set()
    skills_used = set()
    has_code_edit_hint = False

    for obj in records:
        record_type = obj.get("type")
        if record_type in ("system", "reasoning", "backend_tool_call"):
            continue
        if obj.get("synthetic_reason"):
            continue

        if record_type == "user":
            text = extract_text(obj.get("content"))
            if not text or looks_injected(text):
                continue
            stats["user_turns"] += 1
            entries.append(("user", truncate(text, MAX_MSG_CHARS)))
        elif record_type == "assistant":
            text = extract_text(obj.get("content"))
            if text:
                stats["assistant_turns"] += 1
                entries.append(("assistant", truncate(text, MAX_MSG_CHARS)))
            for name, args_text in assistant_tool_calls(obj):
                stats["tool_calls"] += 1
                key = hashlib.sha1((name + args_text).encode()).hexdigest()
                seen_calls[key] = seen_calls.get(key, 0) + 1
                if seen_calls[key] > 1:
                    stats["repeated_tool_calls"] += 1
                used_tool_names.add(name)
                skills_used.update(detect_skill_candidates(args_text))
                has_code_edit_hint = has_code_edit_hint or any(
                    hint in args_text for hint in CODE_EDIT_HINTS
                )
                entries.append((f"tool:{name}", truncate(args_text, MAX_TOOL_CHARS)))
        elif record_type == "tool_result":
            result = extract_text(obj.get("content"))
            if not result:
                continue
            low = result[:2000].lower()
            if "error" in low or "failed" in low or "traceback" in low:
                stats["error_outputs"] += 1
            entries.append(("output", truncate(result, MAX_TOOL_CHARS)))

    meta = {
        "id": path.parent.name,
        "cwd": unquote(path.parent.parent.name),
        "started_at": None,
        "originator": "grok",
        "thread_source": None,
    }
    stats["first_ts"] = None
    stats["last_ts"] = None
    stats["has_code_edits"] = (
        bool(used_tool_names & GENERIC_EDIT_TOOLS)
        or has_code_edit_hint
    )
    return meta, stats, entries.finish(), sorted(skills_used & set(skill_names))


def find_zcode_session_files(zcode_home: Path, cutoff: datetime):
    root = zcode_home / "cli" / "rollout"
    if not root.is_dir():
        return []
    files = []
    for path in root.glob("model-io-*.jsonl"):
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime >= cutoff:
            files.append((mtime, path))
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def parse_zcode_session(path: Path, skill_names, include_subagents: bool):
    """Normalize one ZCode model-io rollout to the shared transcript shape.

    Model-io logs are request dumps: only the last request's message list is
    reconstructed, so stats describe the final context window rather than the
    full session.
    """
    try:
        records = iter_jsonl_records(path)
    except OSError:
        return None

    messages = None
    for obj in records:
        if not isinstance(obj, dict):
            continue
        body = (obj.get("request") or {}).get("body") or {}
        candidate = body.get("messages")
        if isinstance(candidate, list) and candidate:
            messages = candidate
    if not messages:
        return None

    stats = {"user_turns": 0, "assistant_turns": 0, "tool_calls": 0, "repeated_tool_calls": 0, "error_outputs": 0}
    entries = TranscriptBuffer()
    seen_calls = {}
    used_tool_names = set()
    skills_used = set()
    has_code_edit_hint = False

    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "user":
            text = extract_text(message.get("content"))
            if not text or looks_injected(text):
                continue
            stats["user_turns"] += 1
            entries.append(("user", truncate(text, MAX_MSG_CHARS)))
        elif role == "assistant":
            text = extract_text(message.get("content"))
            if text:
                stats["assistant_turns"] += 1
                entries.append(("assistant", truncate(text, MAX_MSG_CHARS)))
            for name, args_text in assistant_tool_calls(message):
                stats["tool_calls"] += 1
                key = hashlib.sha1((name + args_text).encode()).hexdigest()
                seen_calls[key] = seen_calls.get(key, 0) + 1
                if seen_calls[key] > 1:
                    stats["repeated_tool_calls"] += 1
                used_tool_names.add(name)
                skills_used.update(detect_skill_candidates(args_text))
                has_code_edit_hint = has_code_edit_hint or any(
                    hint in args_text for hint in CODE_EDIT_HINTS
                )
                entries.append((f"tool:{name}", truncate(args_text, MAX_TOOL_CHARS)))
        elif role == "tool":
            result = extract_text(message.get("content"))
            if not result:
                continue
            low = result[:2000].lower()
            if "error" in low or "failed" in low or "traceback" in low:
                stats["error_outputs"] += 1
            entries.append(("output", truncate(result, MAX_TOOL_CHARS)))

    entries = entries.finish()
    if not entries:
        return None

    meta = {
        "id": path.stem.removeprefix("model-io-"),
        "cwd": None,
        "started_at": None,
        "originator": "zcode",
        "thread_source": None,
    }
    stats["first_ts"] = None
    stats["last_ts"] = None
    stats["has_code_edits"] = (
        bool(used_tool_names & GENERIC_EDIT_TOOLS)
        or has_code_edit_hint
    )
    return meta, stats, entries, sorted(skills_used & set(skill_names))


def render_transcript(meta, stats, skills_used, entries) -> str:
    lines = [
        f"# Session {meta.get('id')}",
        f"- cwd: {meta.get('cwd')}",
        f"- started: {meta.get('started_at') or stats.get('first_ts')}",
        f"- skills detected: {', '.join(skills_used) or '(none)'}",
        f"- stats: {stats['user_turns']} user turns, {stats['assistant_turns']} assistant turns, "
        f"{stats['tool_calls']} tool calls ({stats['repeated_tool_calls']} repeated), "
        f"{stats['error_outputs']} error-ish outputs, code edits: {stats['has_code_edits']}",
        "",
        "## Condensed transcript",
        "",
    ]
    shown = entries
    if len(entries) > MAX_TRANSCRIPT_ENTRIES:
        omitted = len(entries) - TRANSCRIPT_HEAD - TRANSCRIPT_TAIL
        shown = entries[:TRANSCRIPT_HEAD] + [("note", f"[... {omitted} entries omitted ...]")] + entries[-TRANSCRIPT_TAIL:]
    for role, text in shown:
        lines.append(f"[{role}] {text}")
        lines.append("")
    return "\n".join(lines)


def session_matches_repo(cwd, repo: Path) -> bool:
    """True when a session's recorded cwd belongs to this repo.

    Two ways to match:
    1. cwd is inside the repo root (same-machine sessions).
    2. cwd's trailing directory name equals the repo's name (git/Codex
       worktrees like ~/.codex/worktrees/<id>/<repo-name>, and sessions
       imported from another machine where the checkout path differs).
    Basename matching can over-match if two different projects share a
    directory name; acceptable for a report, and prefix matching alone
    misses every worktree session.
    """
    if not cwd:
        return False
    p = Path(cwd)
    try:
        if p.resolve().is_relative_to(repo):
            return True
    except OSError:
        pass  # cwd from another machine may not exist locally
    return p.name == repo.name or repo.name in p.parts


def session_matches_repos(cwd, repos) -> bool:
    return any(session_matches_repo(cwd, repo) for repo in repos)


def session_meta_matches_repos(meta, repos) -> bool:
    candidates = [meta.get("cwd")]
    candidates.extend(meta.get("_cwd_candidates") or [])
    return any(session_matches_repos(candidate, repos) for candidate in candidates)


def matching_repo_for_session_meta(meta, repos):
    candidates = [meta.get("cwd")]
    candidates.extend(meta.get("_cwd_candidates") or [])
    for candidate in candidates:
        for repo in repos:
            if session_matches_repo(candidate, repo):
                return repo.resolve()
    return None


def infer_session_repos(sessions):
    repos = []
    seen = set()
    for session in sessions:
        meta = session["meta"]
        has_cursor_candidates = "_cwd_candidates" in meta
        candidates = [meta.get("cwd")]
        candidates.extend(meta.get("_cwd_candidates") or [])
        # One repository per session: the first git root, in priority order
        # (workspace, working directories, then file paths). Adding every root
        # a tool touched would pull in plugin caches and scratch clones.
        session_root = None
        for cwd in candidates:
            if cwd:
                session_root = git_root_for_directory(cwd)
                if session_root:
                    break
        if not session_root:
            continue
        repo = Path(session_root)
        if repo not in seen:
            seen.add(repo)
            repos.append(repo)
        if has_cursor_candidates:
            meta["cwd"] = session_root
    return repos


def detect_skills_from_entries(entries, skill_names):
    tool_text = "\n".join(
        text
        for role, text in entries
        if role == "skill" or role.startswith("tool:")
    ).replace("\\", "/")
    detected = set()
    for name in skill_names:
        markers = (
            f"skills/{name}/",
            f"{name}/SKILL.md",
            f'"skill": "{name}"',
            f'"name": "{name}"',
            f'"bundled_skill_id": "{name}"',
        )
        if any(marker in tool_text for marker in markers):
            detected.add(name)
    return detected


def main():
    args = parse_args()
    if args.all_conversations and args.repo:
        print(
            "error: --all-conversations cannot be combined with --repo",
            file=sys.stderr,
        )
        sys.exit(2)
    claude_home = Path(args.claude_home).expanduser()
    codex_home = Path(args.codex_home).expanduser()
    cursor_home = Path(args.cursor_home).expanduser()
    pi_home = Path(args.pi_home).expanduser()
    grok_home = Path(args.grok_home).expanduser()
    zcode_home = Path(args.zcode_home).expanduser()
    hermes_home = resolve_hermes_home(args.hermes_home)
    out_dir = Path(args.out).expanduser()
    transcripts_dir = out_dir / "transcripts"
    transcripts_dir.mkdir(parents=True, exist_ok=True)

    repos = [] if args.all_conversations else resolve_repos(args.repo)
    skills = discover_skills(
        repos,
        codex_home,
        cursor_home,
        args.skills_dir,
        args.include_global_skills,
        pi_home=pi_home,
        grok_home=grok_home,
        zcode_home=zcode_home,
        hermes_home=hermes_home,
    )
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)

    sessions = []
    in_scope_count = 0
    scanned_count = 0
    sources = {}

    requested_claude = args.harness in ("auto", "all", "claude")
    if requested_claude and (claude_home / "projects").is_dir():
        claude_files = find_claude_session_files(
            claude_home,
            cutoff,
            args.include_subagents,
        )
        sources["claude"] = {
            "home": str(claude_home),
            "records_in_window": len(claude_files),
        }
        scanned_count += len(claude_files)
        for mtime, path in claude_files:
            parsed = parse_claude_session(path, skills.keys(), args.include_subagents)
            if parsed is None:
                continue
            meta, stats, entries, skills_used = parsed
            if not args.all_conversations and not session_matches_repos(
                meta.get("cwd"),
                repos,
            ):
                continue
            in_scope_count += 1
            if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                continue
            sessions.append({
                "harness": "claude",
                "meta": meta,
                "stats": stats,
                "skills_used": skills_used,
                "file": str(path),
                "modified_at": mtime.isoformat(),
                "_entries": entries,
            })
    elif args.harness == "claude":
        print(
            f"error: Claude Code project history not found at {claude_home / 'projects'}",
            file=sys.stderr,
        )
        sys.exit(1)

    requested_codex = args.harness in ("auto", "all", "codex")
    if requested_codex and codex_home.is_dir():
        codex_files = find_codex_session_files(codex_home, cutoff)
        sources["codex"] = {"home": str(codex_home), "records_in_window": len(codex_files)}
        scanned_count += len(codex_files)
        for mtime, path in codex_files:
            parsed = parse_codex_session(path, skills.keys(), args.include_subagents)
            if parsed is None:
                continue
            meta, stats, entries, skills_used = parsed
            if not args.all_conversations and not session_matches_repos(
                meta.get("cwd"),
                repos,
            ):
                continue
            in_scope_count += 1
            if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                continue
            sessions.append({
                "harness": "codex",
                "meta": meta,
                "stats": stats,
                "skills_used": skills_used,
                "file": str(path),
                "modified_at": mtime.isoformat(),
                "_entries": entries,
            })
    elif args.harness == "codex":
        print(f"error: Codex home not found at {codex_home}", file=sys.stderr)
        sys.exit(1)

    requested_cursor = args.harness in ("auto", "all", "cursor")
    cursor_files = []
    if requested_cursor:
        cursor_files, explicit_counts = find_cursor_session_files(
            cursor_home,
            cutoff,
            args.include_subagents,
            args.cursor_transcript,
            return_explicit_counts=True,
        )
        cursor_source_exists = (
            (cursor_home / "projects").is_dir()
            or bool(args.cursor_transcript)
        )
        if cursor_source_exists:
            sources["cursor"] = {
                "home": str(cursor_home),
                "records_in_window": len(cursor_files),
                "explicit_transcripts_requested": explicit_counts["requested"],
                "explicit_transcripts_accepted": explicit_counts["accepted"],
            }
            scanned_count += len(cursor_files)
            for mtime, path in cursor_files:
                workspace_hint = cursor_workspace_hint(
                    path,
                    repos,
                    cursor_home,
                )
                parsed = parse_cursor_session(
                    path,
                    skills.keys(),
                    args.include_subagents,
                    workspace_hint=workspace_hint,
                )
                if parsed is None:
                    continue
                meta, stats, entries, skills_used = parsed
                if workspace_hint is None:
                    workspace = cursor_workspace_from_candidates(
                        path,
                        meta["_cwd_candidates"],
                        cursor_home,
                    )
                    if workspace:
                        meta["cwd"] = workspace
                if not args.all_conversations:
                    matched_repo = matching_repo_for_session_meta(meta, repos)
                    if matched_repo is None:
                        continue
                    meta["cwd"] = str(matched_repo)
                in_scope_count += 1
                if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                    continue
                sessions.append({
                    "harness": "cursor",
                    "meta": meta,
                    "stats": stats,
                    "skills_used": skills_used,
                    "file": str(path),
                    "modified_at": mtime.isoformat(),
                    "_entries": entries,
                })
        elif args.harness == "cursor":
            print(
                "error: no Cursor Agent transcripts found under "
                f"{cursor_home / 'projects'} and no readable "
                "--cursor-transcript was supplied",
                file=sys.stderr,
            )
            sys.exit(1)

    requested_warp = args.harness in ("auto", "all", "warp")
    warp_databases = []
    if requested_warp:
        warp_databases = discover_warp_databases(args.warp_db, args.warp_data_dir)
        if warp_databases:
            warp_records, warp_scanned = find_warp_conversations(warp_databases, cutoff)
            sources["warp"] = {
                "databases": [str(path) for path in warp_databases],
                "records_in_window": warp_scanned,
                "records_after_channel_deduplication": len(warp_records),
            }
            scanned_count += warp_scanned
            for record in warp_records:
                parsed = parse_warp_conversation(
                    record,
                    skills.keys(),
                    args.include_subagents,
                )
                if parsed is None:
                    continue
                meta, stats, entries, skills_used = parsed
                if not args.all_conversations and not session_matches_repos(
                    meta.get("cwd"),
                    repos,
                ):
                    continue
                in_scope_count += 1
                if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                    continue
                sessions.append({
                    "harness": "warp",
                    "meta": meta,
                    "stats": stats,
                    "skills_used": skills_used,
                    "file": f"{record['database']}#agent_conversations/"
                            f"{record['conversation_id']}",
                    "modified_at": record["modified_at"].isoformat(),
                    "_entries": entries,
                })
        elif args.harness == "warp":
            print("error: no Warp conversation databases found", file=sys.stderr)
            sys.exit(1)

    requested_pi = args.harness in ("auto", "all", "pi")
    if requested_pi and (pi_home / "sessions").is_dir():
        pi_files = find_pi_session_files(pi_home, cutoff)
        sources["pi"] = {"home": str(pi_home), "records_in_window": len(pi_files)}
        scanned_count += len(pi_files)
        for mtime, path in pi_files:
            parsed = parse_pi_session(path, skills.keys(), args.include_subagents)
            if parsed is None:
                continue
            meta, stats, entries, skills_used = parsed
            if not args.all_conversations and not session_matches_repos(
                meta.get("cwd"),
                repos,
            ):
                continue
            in_scope_count += 1
            if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                continue
            sessions.append({
                "harness": "pi",
                "meta": meta,
                "stats": stats,
                "skills_used": skills_used,
                "file": str(path),
                "modified_at": mtime.isoformat(),
                "_entries": entries,
            })
    elif args.harness == "pi":
        print(f"error: Pi session home not found at {pi_home / 'sessions'}", file=sys.stderr)
        sys.exit(1)

    requested_grok = args.harness in ("auto", "all", "grok")
    if requested_grok and (grok_home / "sessions").is_dir():
        grok_files = find_grok_session_files(grok_home, cutoff)
        sources["grok"] = {"home": str(grok_home), "records_in_window": len(grok_files)}
        scanned_count += len(grok_files)
        for mtime, path in grok_files:
            parsed = parse_grok_session(path, skills.keys(), args.include_subagents)
            if parsed is None:
                continue
            meta, stats, entries, skills_used = parsed
            if not args.all_conversations and not session_matches_repos(
                meta.get("cwd"),
                repos,
            ):
                continue
            in_scope_count += 1
            if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                continue
            sessions.append({
                "harness": "grok",
                "meta": meta,
                "stats": stats,
                "skills_used": skills_used,
                "file": str(path),
                "modified_at": mtime.isoformat(),
                "_entries": entries,
            })
    elif args.harness == "grok":
        print(f"error: Grok Build session home not found at {grok_home / 'sessions'}", file=sys.stderr)
        sys.exit(1)

    requested_zcode = args.harness in ("auto", "all", "zcode")
    if requested_zcode and (zcode_home / "cli" / "rollout").is_dir():
        zcode_files = find_zcode_session_files(zcode_home, cutoff)
        sources["zcode"] = {"home": str(zcode_home), "records_in_window": len(zcode_files)}
        scanned_count += len(zcode_files)
        for mtime, path in zcode_files:
            parsed = parse_zcode_session(path, skills.keys(), args.include_subagents)
            if parsed is None:
                continue
            meta, stats, entries, skills_used = parsed
            if not args.all_conversations and not session_matches_repos(
                meta.get("cwd"),
                repos,
            ):
                continue
            in_scope_count += 1
            if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                continue
            sessions.append({
                "harness": "zcode",
                "meta": meta,
                "stats": stats,
                "skills_used": skills_used,
                "file": str(path),
                "modified_at": mtime.isoformat(),
                "_entries": entries,
            })
    elif args.harness == "zcode":
        print(
            f"error: ZCode model-io rollouts not found at {zcode_home / 'cli' / 'rollout'}",
            file=sys.stderr,
        )
        sys.exit(1)

    requested_hermes = args.harness in ("auto", "all", "hermes")
    hermes_databases = discover_hermes_databases(args.hermes_home)
    if requested_hermes and hermes_databases:
        hermes_records, hermes_scanned = find_hermes_sessions(hermes_databases, cutoff)
        sources["hermes"] = {
            "home": str(hermes_databases[0].parent),
            "records_in_window": len(hermes_records),
        }
        scanned_count += hermes_scanned
        for database, row in hermes_records:
            connection = open_warp_database(database)
            try:
                parsed = parse_hermes_session(connection, row, skills.keys(), args.include_subagents)
            finally:
                connection.close()
            if parsed is None:
                continue
            meta, stats, entries, skills_used = parsed
            if not args.all_conversations and not session_matches_repos(
                meta.get("cwd"),
                repos,
            ):
                continue
            in_scope_count += 1
            if stats["assistant_turns"] < 1 or stats["tool_calls"] < 1:
                continue
            sessions.append({
                "harness": "hermes",
                "meta": meta,
                "stats": stats,
                "skills_used": skills_used,
                "file": str(database),
                "modified_at": meta["timestamp"],
                "_entries": entries,
            })
    elif args.harness == "hermes":
        print(f"error: Hermes state.db not found under {args.hermes_home}", file=sys.stderr)
        sys.exit(1)

    if not sources:
        print(
            "error: no supported session source found (Claude Code, Codex, Cursor, Warp, Pi, Grok, ZCode, or Hermes)",
            file=sys.stderr,
        )
        sys.exit(1)
    if args.all_conversations:
        repos = infer_session_repos(sessions)
        skills = discover_skills(
            repos,
            codex_home,
            cursor_home,
            args.skills_dir,
            args.include_global_skills,
            pi_home=pi_home,
            grok_home=grok_home,
            zcode_home=zcode_home,
            hermes_home=hermes_home,
        )
    for session in sessions:
        session["meta"].pop("_cwd_candidates", None)
    installed_skill_names = set(skills)
    for session in sessions:
        detected = detect_skills_from_entries(
            session["_entries"],
            installed_skill_names,
        )
        session["skills_used"] = sorted(
            (set(session["skills_used"]) | detected) & installed_skill_names
        )

    sessions.sort(key=session_recency, reverse=True)
    for session in sessions:
        session["_key"] = f"{session['harness']}:{session['meta']['id']}"

    # Sample: newest-first, up to per-skill sessions per skill, then no-skill sessions.
    # A limit of 0 means no limit, so 0/0/0 scores every scoreable session.
    max_sessions = args.max_sessions or float("inf")
    per_skill = args.per_skill or float("inf")
    no_skill = args.no_skill or float("inf")
    sampled_keys = set()
    per_skill_count = {name: 0 for name in skills}
    for s in sessions:
        if len(sampled_keys) >= max_sessions:
            break
        for name in s["skills_used"]:
            if per_skill_count.get(name, 0) < per_skill:
                per_skill_count[name] = per_skill_count.get(name, 0) + 1
                sampled_keys.add(s["_key"])
                break
    no_skill_taken = 0
    for s in sessions:
        if len(sampled_keys) >= max_sessions or no_skill_taken >= no_skill:
            break
        if not s["skills_used"] and s["_key"] not in sampled_keys:
            sampled_keys.add(s["_key"])
            no_skill_taken += 1

    for s in sessions:
        sid = s["meta"]["id"]
        s["sampled"] = s["_key"] in sampled_keys
        if s["sampled"]:
            tpath = transcripts_dir / f"{s['harness']}-{sid}.md"
            tpath.write_text(render_transcript(s["meta"], s["stats"], s["skills_used"], s["_entries"]))
            s["transcript_path"] = str(tpath)
        del s["_entries"]
        del s["_key"]

    skill_usage = {name: 0 for name in skills}
    for s in sessions:
        for name in s["skills_used"]:
            skill_usage[name] += 1

    if args.all_conversations:
        conversation_scope = "all"
        scope_name = "all-conversations"
    elif len(repos) == 1:
        conversation_scope = "projects"
        scope_name = repos[0].name
    else:
        conversation_scope = "projects"
        scope_name = "multiple-projects"

    inventory = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "harness": next(iter(sources)) if len(sources) == 1 else "mixed",
        "sources": sources,
        "claude_home": str(claude_home) if "claude" in sources else None,
        "codex_home": str(codex_home) if "codex" in sources else None,
        "cursor_home": str(cursor_home) if "cursor" in sources else None,
        "pi_home": str(pi_home) if "pi" in sources else None,
        "grok_home": str(grok_home) if "grok" in sources else None,
        "zcode_home": str(zcode_home) if "zcode" in sources else None,
        "hermes_home": str(hermes_home) if "hermes" in sources else None,
        "warp_databases": [str(path) for path in warp_databases],
        "conversation_scope": conversation_scope,
        "repo": str(repos[0]) if len(repos) == 1 else None,
        "repos": [str(repo) for repo in repos],
        "repo_name": scope_name,
        "repo_names": [repo.name for repo in repos],
        "window_days": args.days,
        "skills": sorted(skills.values(), key=lambda x: x["name"]),
        "skill_usage": skill_usage,
        "stats": {
            "session_files_in_window": scanned_count,
            "session_records_in_window": scanned_count,
            "sessions_in_repo": in_scope_count,
            "sessions_in_scope": in_scope_count,
            "sessions_considered": len(sessions),
            "sessions_sampled": len(sampled_keys),
            "skills_found": len(skills),
            "skills_used": sum(1 for v in skill_usage.values() if v > 0),
        },
        "sessions": sessions,
    }
    (out_dir / "inventory.json").write_text(json.dumps(inventory, indent=2))

    st = inventory["stats"]
    print(
        "scope:             "
        + (
            "all conversations"
            if args.all_conversations
            else ", ".join(str(repo) for repo in repos)
        )
    )
    print(f"sources:           {', '.join(sources)}")
    print(f"skills found:      {st['skills_found']} ({st['skills_used']} used in window)")
    print(f"sessions in window: {st['session_records_in_window']} records, {st['sessions_in_scope']} in scope, {st['sessions_considered']} scoreable")
    print(f"sessions sampled:  {st['sessions_sampled']} -> {transcripts_dir}")
    print(f"inventory:         {out_dir / 'inventory.json'}")


if __name__ == "__main__":
    main()
