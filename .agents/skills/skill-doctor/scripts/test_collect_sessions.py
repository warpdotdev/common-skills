#!/usr/bin/env python3
"""Tests for skill-doctor session collection."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from collect_sessions import (
    cursor_project_key,
    cursor_workspace_hint,
    decode_cursor_project_key,
    detect_skills_from_entries,
    discover_hermes_databases,
    discover_skills,
    find_claude_session_files,
    find_cursor_session_files,
    find_grok_session_files,
    find_hermes_sessions,
    find_pi_session_files,
    git_root_for_directory,
    infer_session_repos,
    parse_claude_session,
    parse_codex_session,
    parse_cursor_session,
    parse_grok_session,
    parse_hermes_session,
    parse_pi_session,
    parse_zcode_session,
    resolve_hermes_home,
    session_meta_matches_repos,
    session_recency,
    session_matches_repos,
)

PREVIOUS_FILE_LIMIT = 8 * 1024 * 1024


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")


def write_jsonl_past_previous_limit(path, first_record, last_records):
    path.parent.mkdir(parents=True, exist_ok=True)
    filler = json.dumps({"type": "ignored", "padding": "x" * 1024}) + "\n"
    with path.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(first_record) + "\n")
        while stream.tell() <= PREVIOUS_FILE_LIMIT:
            stream.write(filler)
        for record in last_records:
            stream.write(json.dumps(record) + "\n")


class ClaudeSessionTests(unittest.TestCase):
    def test_all_conversations_infers_repo_without_rewriting_non_cursor_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subdirectory = repo / "src" / "nested"
            subdirectory.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            original_cwd = str(subdirectory)
            sessions = [{
                "harness": "claude",
                "meta": {"cwd": original_cwd},
            }]
            git_root_for_directory.cache_clear()

            repos = infer_session_repos(sessions)

            self.assertEqual(repos, [repo.resolve()])
            self.assertEqual(sessions[0]["meta"]["cwd"], original_cwd)
            git_root_for_directory.cache_clear()

    def test_discovers_skills_and_matches_sessions_across_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first"
            second = root / "second"
            first_skill = first / ".agents" / "skills" / "alpha" / "SKILL.md"
            second_skill = second / ".claude" / "skills" / "beta" / "SKILL.md"
            first_skill.parent.mkdir(parents=True)
            second_skill.parent.mkdir(parents=True)
            first_skill.write_text("---\ndescription: Alpha\n---\n")
            second_skill.write_text("---\ndescription: Beta\n---\n")

            skills = discover_skills(
                [first, second],
                root / "codex-home",
                None,
                [],
                False,
            )

            self.assertEqual(set(skills), {"alpha", "beta"})
            self.assertTrue(
                session_matches_repos(second / "src", [first, second])
            )
            self.assertFalse(
                session_matches_repos(root / "elsewhere", [first, second])
            )

    def test_discovers_global_skills_without_repositories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            homes = {
                name: root / f"{name}-home"
                for name in ("codex", "cursor", "pi", "grok", "zcode", "hermes")
            }
            for name, home in homes.items():
                skill = home / "skills" / f"{name}-skill" / "SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.write_text(f"---\ndescription: {name.title()} skill\n---\n")

            skills = discover_skills(
                [],
                homes["codex"],
                homes["cursor"],
                [],
                True,
                pi_home=homes["pi"],
                grok_home=homes["grok"],
                zcode_home=homes["zcode"],
                hermes_home=homes["hermes"],
            )

            self.assertTrue(
                {
                    "codex-skill",
                    "cursor-skill",
                    "pi-skill",
                    "grok-skill",
                    "zcode-skill",
                    "hermes-skill",
                }.issubset(skills)
            )

    def test_detects_skills_from_deferred_tool_entries(self):
        entries = [
            ("tool:Skill", '{"skill": "alpha"}'),
            ("tool:read", '{"path": "/repo/.agents/skills/beta/SKILL.md"}'),
            ("assistant", "Mentioning gamma here does not count."),
        ]

        self.assertEqual(
            detect_skills_from_entries(entries, {"alpha", "beta", "gamma"}),
            {"alpha", "beta"},
        )

    def test_discovers_parent_sessions_and_optional_subagents(self):
        with tempfile.TemporaryDirectory() as tmp:
            claude_home = Path(tmp)
            parent = claude_home / "projects" / "-repo" / "parent.jsonl"
            subagent = (
                claude_home
                / "projects"
                / "-repo"
                / "parent"
                / "subagents"
                / "agent-child.jsonl"
            )
            old = claude_home / "projects" / "-repo" / "old.jsonl"
            for path in (parent, subagent, old):
                write_jsonl(path, [{"type": "user"}])
            old_time = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
            os.utime(old, (old_time, old_time))
            cutoff = datetime.now(timezone.utc) - timedelta(days=1)

            parents = find_claude_session_files(claude_home, cutoff, False)
            with_subagents = find_claude_session_files(claude_home, cutoff, True)

            self.assertEqual([path for _, path in parents], [parent])
            self.assertEqual(
                {path for _, path in with_subagents},
                {parent, subagent},
            )

    def test_parses_messages_tools_skills_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            common = {
                "sessionId": "session-1",
                "cwd": "/tmp/repo",
                "timestamp": "2026-08-20T10:00:00Z",
                "version": "1.0.0",
            }
            write_jsonl(path, [
                {
                    **common,
                    "type": "user",
                    "uuid": "user-1",
                    "message": {"role": "user", "content": "Improve my skill"},
                },
                {
                    **common,
                    "type": "assistant",
                    "uuid": "assistant-1",
                    "message": {
                        "id": "message-1",
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "I will inspect it."},
                            {
                                "type": "tool_use",
                                "name": "Skill",
                                "input": {"skill": "update-skill"},
                            },
                        ],
                    },
                },
                {
                    **common,
                    "type": "assistant",
                    "uuid": "assistant-2",
                    "message": {
                        "id": "message-1",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Edit",
                                "input": {"file_path": "/tmp/repo/SKILL.md"},
                            }
                        ],
                    },
                },
                {
                    **common,
                    "type": "user",
                    "uuid": "result-1",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "is_error": True,
                                "content": "permission denied",
                            }
                        ],
                    },
                },
            ])

            meta, stats, entries, skills = parse_claude_session(
                path,
                {"update-skill"},
                False,
            )

            self.assertEqual(meta["id"], "session-1")
            self.assertEqual(meta["cwd"], "/tmp/repo")
            self.assertEqual(stats["user_turns"], 1)
            self.assertEqual(stats["assistant_turns"], 1)
            self.assertEqual(stats["tool_calls"], 2)
            self.assertEqual(stats["error_outputs"], 1)
            self.assertTrue(stats["has_code_edits"])
            self.assertEqual(skills, ["update-skill"])
            self.assertIn(("user", "Improve my skill"), entries)
            self.assertIn(("assistant", "I will inspect it."), entries)

    def test_excludes_sidechains_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent-child.jsonl"
            write_jsonl(path, [{
                "type": "user",
                "sessionId": "session-1",
                "agentId": "child-1",
                "isSidechain": True,
                "cwd": "/tmp/repo",
                "timestamp": "2026-08-20T10:00:00Z",
                "message": {"role": "user", "content": "Investigate"},
            }])

            self.assertIsNone(parse_claude_session(path, set(), False))
            parsed = parse_claude_session(path, set(), True)
            self.assertEqual(parsed[0]["id"], "session-1-child-1")
            self.assertEqual(parsed[0]["thread_source"], "subagent")


class CursorSessionTests(unittest.TestCase):
    def test_git_root_resolution_caches_normalized_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            clear_cache = getattr(
                git_root_for_directory,
                "cache_clear",
                lambda: None,
            )
            clear_cache()
            equivalent_repo = repo / ".." / repo.name

            with mock.patch(
                "collect_sessions.subprocess.run",
                wraps=subprocess.run,
            ) as run:
                first = git_root_for_directory(repo)
                second = git_root_for_directory(equivalent_repo)

            self.assertEqual(first, str(repo.resolve()))
            self.assertEqual(second, first)
            self.assertEqual(run.call_count, 1)
            self.assertTrue(callable(
                getattr(git_root_for_directory, "cache_clear", None)
            ))
            git_root_for_directory.cache_clear()

    def test_selected_repo_exclusion_does_not_probe_git_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            selected = root / "selected"
            excluded = root / "excluded"
            selected.mkdir()
            excluded.mkdir()
            path = root / "excluded-session.jsonl"
            write_jsonl(path, [
                {
                    "role": "user",
                    "message": {"content": "Inspect another repository"},
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "name": "Shell",
                            "input": {
                                "command": "pwd",
                                "working_directory": str(excluded),
                            },
                        }]
                    },
                },
            ])

            with mock.patch("collect_sessions.subprocess.run") as run:
                parsed = parse_cursor_session(path, set(), False)
                in_scope = session_meta_matches_repos(
                    parsed[0],
                    [selected.resolve()],
                )

            self.assertFalse(in_scope)
            run.assert_not_called()

    def test_parses_wrapped_query_tools_attached_skills_and_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session-1.jsonl"
            write_jsonl(path, [
                {
                    "role": "user",
                    "message": {
                        "content": [{
                            "type": "text",
                            "text": (
                                "<manually_attached_skills>\n"
                                "Skill Name: attached-skill\n"
                                "Path: /tmp/.cursor/skills/attached-skill/SKILL.md\n"
                                "</manually_attached_skills>\n"
                                "<timestamp>Monday, Nov 9, 2026, 1:02 PM (UTC-5)</timestamp>\n"
                                "<user_query>\nFix the collector\n</user_query>"
                            ),
                        }]
                    },
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "I will inspect it."},
                            {
                                "type": "tool_use",
                                "name": "ReadFile",
                                "input": {
                                    "path": "/repo/.agents/skills/read-skill/SKILL.md"
                                },
                            },
                            {
                                "type": "tool_use",
                                "name": "ApplyPatch",
                                "input": {"patch": "*** Begin Patch"},
                            },
                        ]
                    },
                },
            ])

            meta, stats, entries, skills = parse_cursor_session(
                path,
                {"attached-skill", "read-skill"},
                False,
                workspace_hint="/repo",
            )

            self.assertEqual(meta["id"], "session-1")
            self.assertEqual(meta["cwd"], "/repo")
            self.assertEqual(meta["originator"], "cursor")
            self.assertEqual(meta["thread_source"], None)
            self.assertEqual(stats["user_turns"], 1)
            self.assertEqual(stats["assistant_turns"], 1)
            self.assertEqual(stats["tool_calls"], 2)
            self.assertEqual(stats["repeated_tool_calls"], 0)
            self.assertTrue(stats["has_code_edits"])
            self.assertEqual(
                stats["first_ts"],
                "2026-11-09T13:02:00-05:00",
            )
            self.assertEqual(skills, ["attached-skill", "read-skill"])
            self.assertIn(("user", "Fix the collector"), entries)
            self.assertIn(("assistant", "I will inspect it."), entries)
            self.assertNotIn("manually_attached_skills", json.dumps(entries))

    def test_counts_repeated_calls_and_optional_tool_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session-2.jsonl"
            tool = {
                "type": "tool_use",
                "name": "Shell",
                "input": {"command": "false", "working_directory": "/tmp/repo"},
            }
            write_jsonl(path, [
                {
                    "role": "user",
                    "message": {"content": [{"type": "text", "text": "Run it"}]},
                },
                {
                    "role": "assistant",
                    "message": {"content": [tool, tool]},
                },
                {
                    "role": "tool",
                    "message": {
                        "content": [{
                            "type": "tool_result",
                            "is_error": True,
                            "content": "command failed",
                        }]
                    },
                },
            ])

            meta, stats, entries, skills = parse_cursor_session(
                path, set(), False
            )

            self.assertEqual(meta["cwd"], "/tmp/repo")
            self.assertEqual(stats["tool_calls"], 2)
            self.assertEqual(stats["repeated_tool_calls"], 1)
            self.assertEqual(stats["error_outputs"], 1)
            self.assertIn(("output", "command failed"), entries)
            self.assertEqual(skills, [])

    def test_ignores_malformed_lines_unknown_blocks_and_injected_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session-3.jsonl"
            path.write_text(
                '{"role":"user","message":{"content":[{"type":"text",'
                '"text":"<user_info>hidden</user_info>"}]}}\n'
                '{"role":"assistant","message":{"content":['
                '{"type":"future_block","value":"ignored"},'
                '{"type":"text","text":"Done"}]}}\n'
                '{"partial":'
            )

            _, stats, entries, _ = parse_cursor_session(path, set(), False)

            self.assertEqual(stats["user_turns"], 0)
            self.assertEqual(stats["assistant_turns"], 1)
            self.assertEqual(entries, [("assistant", "Done")])

    def test_does_not_credit_skill_path_mentioned_in_user_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session-query-skill.jsonl"
            write_jsonl(path, [{
                "role": "user",
                "message": {
                    "content": [{
                        "type": "text",
                        "text": (
                            "<user_query>Review "
                            "/repo/.agents/skills/example/SKILL.md"
                            "</user_query>"
                        ),
                    }]
                },
            }])

            _, _, entries, skills = parse_cursor_session(
                path, {"example"}, False
            )

            self.assertEqual(skills, [])
            self.assertIn(
                ("user", "Review /repo/.agents/skills/example/SKILL.md"),
                entries,
            )

    def test_returns_none_for_nested_subagent_unless_included(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "parent-1" / "subagents" / "child-1.jsonl"
            write_jsonl(path, [{"role": "user"}])

            self.assertIsNone(parse_cursor_session(path, set(), False))
            parsed = parse_cursor_session(path, set(), True)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed[0]["thread_source"], "subagent")

    def test_discovers_parents_and_optional_subagents(self):
        with tempfile.TemporaryDirectory() as tmp:
            cursor_home = Path(tmp)
            transcript_root = (
                cursor_home
                / "projects"
                / "tmp-repo"
                / "agent-transcripts"
                / "parent-1"
            )
            parent = transcript_root / "parent-1.jsonl"
            child = transcript_root / "subagents" / "child-1.jsonl"
            old = (
                cursor_home
                / "projects"
                / "tmp-repo"
                / "agent-transcripts"
                / "old"
                / "old.jsonl"
            )
            for transcript in (parent, child, old):
                write_jsonl(transcript, [{"role": "user"}])
            old_time = (
                datetime.now(timezone.utc) - timedelta(days=10)
            ).timestamp()
            os.utime(old, (old_time, old_time))
            cutoff = datetime.now(timezone.utc) - timedelta(days=1)

            parents = find_cursor_session_files(
                cursor_home, cutoff, False, []
            )
            with_children = find_cursor_session_files(
                cursor_home, cutoff, True, []
            )

            self.assertEqual([path for _, path in parents], [parent])
            self.assertEqual(
                {path for _, path in with_children},
                {parent, child},
            )

    def test_deduplicates_explicit_and_discovered_transcripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            cursor_home = Path(tmp)
            transcript = (
                cursor_home
                / "projects"
                / "tmp-repo"
                / "agent-transcripts"
                / "parent-1"
                / "parent-1.jsonl"
            )
            write_jsonl(transcript, [{"role": "user"}])
            cutoff = datetime.now(timezone.utc) - timedelta(days=1)

            files = find_cursor_session_files(
                cursor_home,
                cutoff,
                False,
                [str(transcript)],
            )

            self.assertEqual([path for _, path in files], [transcript])

    def test_matches_selected_repo_without_decoding_project_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cursor_home = root / ".cursor"
            repo = root / "repo-with-hyphens"
            repo.mkdir()
            transcript = (
                cursor_home
                / "projects"
                / cursor_project_key(repo)
                / "agent-transcripts"
                / "parent-1"
                / "parent-1.jsonl"
            )
            write_jsonl(transcript, [{"role": "user"}])

            hint = cursor_workspace_hint(
                transcript,
                [repo],
                cursor_home,
            )

            self.assertEqual(hint, repo.resolve())

    def test_encodes_dot_in_repository_path_as_hyphen(self):
        repo = Path("/Users/ada.lovelace/src/sample-repo")
        self.assertEqual(
            cursor_project_key(repo),
            "Users-ada-lovelace-src-sample-repo",
        )

    def test_collapses_separator_runs_like_cursor(self):
        # Observed: ~/.herdr/worktrees/... -> Users-<user>-herdr-worktrees-...
        repo = Path("/Users/ada.lovelace/.herdr/worktrees/repo__x")
        self.assertEqual(
            cursor_project_key(repo),
            "Users-ada-lovelace-herdr-worktrees-repo-x",
        )

    def test_decodes_project_key_by_walking_filesystem(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "a.b" / "my-repo"
            target.mkdir(parents=True)
            (root / "a-b-my").mkdir()  # shares a prefix, wrong branch
            self.assertEqual(
                decode_cursor_project_key("a-b-my-repo", str(root)),
                str(target.resolve()),
            )
            self.assertIsNone(
                decode_cursor_project_key("a-b-gone", str(root))
            )

    def test_marks_code_edits_for_cursor_edit_tools(self):
        for tool in ("StrReplace", "Write", "Delete", "ApplyPatch"):
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as tmp:
                transcript = Path(tmp) / "s" / "s.jsonl"
                write_jsonl(transcript, [
                    {"role": "user", "message": {"content": "edit it"}},
                    {"role": "assistant", "message": {"content": [{
                        "type": "tool_use",
                        "name": tool,
                        "input": {"path": "/tmp/x.py", "contents": "y"},
                    }]}},
                ])
                _, stats, _, _ = parse_cursor_session(transcript, [], False)
                self.assertTrue(stats["has_code_edits"])

    def test_discovers_project_cursor_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            skill = repo / ".cursor" / "skills" / "cursor-project" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\ndescription: Cursor project skill\n---\n")

            skills = discover_skills([repo], Path(tmp) / "codex", None, [], False)

            self.assertIn("cursor-project", skills)


class PiSessionTests(unittest.TestCase):
    def test_parses_bash_executions_and_failure_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            command = "apply_patch .agents/skills/update-skill/SKILL.md"
            write_jsonl(path, [
                {"type": "session", "id": "bash-session", "cwd": "/tmp/repo"},
                {"type": "message", "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Checking the result."}],
                }},
                {"type": "message", "message": {
                    "role": "bashExecution",
                    "command": command,
                    "output": "No matching text",
                    "exitCode": 1,
                }},
                {"type": "message", "message": {
                    "role": "bashExecution",
                    "command": command,
                    "output": "Interrupted",
                    "cancelled": True,
                }},
                {"type": "message", "message": {
                    "role": "bashExecution",
                    "command": "printf finished",
                    "output": "finished",
                    "exitCode": 0,
                }},
            ])

            _, stats, entries, skills = parse_pi_session(path, {"update-skill"}, False)

            self.assertEqual(stats["assistant_turns"], 1)
            self.assertEqual(stats["tool_calls"], 3)
            self.assertEqual(stats["repeated_tool_calls"], 1)
            self.assertEqual(stats["error_outputs"], 2)
            self.assertTrue(stats["has_code_edits"])
            self.assertEqual(skills, ["update-skill"])
            self.assertIn(("tool:bash", command), entries)
            self.assertIn(("output", "finished"), entries)

    def test_parses_messages_tools_skills_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "2026-08-20T10-00-00-000Z_session-1.jsonl"
            write_jsonl(path, [
                {
                    "type": "session",
                    "id": "session-1",
                    "cwd": "/tmp/repo",
                    "timestamp": "2026-08-20T10:00:00.000Z",
                },
                {"type": "model_change", "provider": "zai", "modelId": "glm"},
                {
                    "type": "message",
                    "timestamp": "2026-08-20T10:00:01.000Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "Improve my skill"}],
                    },
                },
                {
                    "type": "message",
                    "timestamp": "2026-08-20T10:00:02.000Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "plan the edit"},
                            {"type": "text", "text": "I will inspect it."},
                            {
                                "type": "toolCall",
                                "name": "read",
                                "arguments": {
                                    "path": "/repo/.agents/skills/update-skill/SKILL.md"
                                },
                            },
                        ],
                    },
                },
                {
                    "type": "message",
                    "timestamp": "2026-08-20T10:00:03.000Z",
                    "message": {
                        "role": "toolResult",
                        "toolName": "read",
                        "content": [{"type": "text", "text": "--- description: alpha"}],
                    },
                },
                {
                    "type": "message",
                    "timestamp": "2026-08-20T10:00:04.000Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "toolCall",
                                "name": "edit",
                                "arguments": {
                                    "path": "/tmp/repo/SKILL.md",
                                    "oldText": "a",
                                    "newText": "b",
                                },
                            },
                        ],
                    },
                },
                {
                    "type": "message",
                    "timestamp": "2026-08-20T10:00:05.000Z",
                    "message": {
                        "role": "toolResult",
                        "toolName": "edit",
                        "content": [
                            {"type": "text", "text": "oldText not found", "isError": True}
                        ],
                    },
                },
            ])

            meta, stats, entries, skills = parse_pi_session(path, {"update-skill"}, False)

            self.assertEqual(meta["id"], "session-1")
            self.assertEqual(meta["cwd"], "/tmp/repo")
            self.assertEqual(meta["originator"], "pi")
            self.assertEqual(stats["user_turns"], 1)
            self.assertEqual(stats["assistant_turns"], 2)
            self.assertEqual(stats["tool_calls"], 2)
            self.assertEqual(stats["repeated_tool_calls"], 0)
            self.assertEqual(stats["error_outputs"], 1)
            self.assertTrue(stats["has_code_edits"])
            self.assertEqual(stats["first_ts"], "2026-08-20T10:00:00.000Z")
            self.assertEqual(stats["last_ts"], "2026-08-20T10:00:05.000Z")
            self.assertEqual(skills, ["update-skill"])
            self.assertIn(("user", "Improve my skill"), entries)
            self.assertIn(("assistant", "I will inspect it."), entries)
            self.assertIn(("output", "--- description: alpha"), entries)
            self.assertFalse(any(role == "thinking" for role, _ in entries))

    def test_accepts_include_subagents_without_changing_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session-2.jsonl"
            write_jsonl(path, [
                {"type": "session", "id": "session-2", "cwd": "/tmp/repo",
                 "timestamp": "2026-08-20T10:00:00.000Z"},
                {"type": "message", "timestamp": "2026-08-20T10:00:01.000Z",
                 "message": {"role": "user", "content": "Hello there"}},
            ])

            without_flag = parse_pi_session(path, set(), False)
            with_flag = parse_pi_session(path, set(), True)

            self.assertEqual(without_flag, with_flag)
            self.assertEqual(with_flag[0]["originator"], "pi")

    def test_finds_recent_session_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            pi_home = Path(tmp)
            recent = pi_home / "sessions" / "--tmp-repo" / "recent.jsonl"
            old = pi_home / "sessions" / "--tmp-repo" / "old.jsonl"
            for path in (recent, old):
                write_jsonl(path, [{"type": "session", "id": "x"}])
            old_time = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
            os.utime(old, (old_time, old_time))
            cutoff = datetime.now(timezone.utc) - timedelta(days=1)

            files = find_pi_session_files(pi_home, cutoff)

            self.assertEqual([path for _, path in files], [recent])


class GrokSessionTests(unittest.TestCase):
    def test_parses_tool_calls_and_skips_synthetic_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            grok_home = Path(tmp)
            session_dir = grok_home / "sessions" / "%2Ftmp%2Frepo" / "abc-123"
            path = session_dir / "chat_history.jsonl"
            write_jsonl(path, [
                {"type": "system", "content": "You are Grok."},
                {
                    "type": "user",
                    "synthetic_reason": "system_reminder",
                    "content": [{"type": "text", "text": "<system-reminder>skills</system-reminder>"}],
                },
                {"type": "user", "content": "Fix the collector"},
                {
                    "type": "reasoning",
                    "id": "rs-1",
                    "summary": "[]",
                    "encrypted_content": "xx",
                    "status": "completed",
                },
                {
                    "type": "assistant",
                    "content": "I will read the skill.",
                    "tool_calls": [{
                        "id": "call-1",
                        "name": "read_file",
                        "arguments": "{\"path\": \"/repo/.grok/skills/update-skill/SKILL.md\"}",
                    }],
                },
                {"type": "tool_result", "tool_call_id": "call-1", "content": "file body"},
                {
                    "type": "assistant",
                    "content": "Now writing the file.",
                    "tool_calls": [{
                        "id": "call-2",
                        "name": "write",
                        "arguments": "{\"path\": \"/tmp/repo/out.txt\", \"content\": \"hi\"}",
                    }],
                },
            ])
            cutoff = datetime.now(timezone.utc) - timedelta(days=1)

            files = find_grok_session_files(grok_home, cutoff)
            self.assertEqual([found for _, found in files], [path])

            meta, stats, entries, skills = parse_grok_session(path, {"update-skill"}, False)

            self.assertEqual(meta["id"], "abc-123")
            self.assertEqual(meta["cwd"], "/tmp/repo")
            self.assertEqual(meta["originator"], "grok")
            self.assertEqual(stats["user_turns"], 1)
            self.assertEqual(stats["assistant_turns"], 2)
            self.assertEqual(stats["tool_calls"], 2)
            self.assertEqual(stats["error_outputs"], 0)
            self.assertTrue(stats["has_code_edits"])
            self.assertEqual(skills, ["update-skill"])
            self.assertEqual(entries[0], ("user", "Fix the collector"))
            self.assertNotIn("system-reminder", json.dumps(entries))


class ZcodeSessionTests(unittest.TestCase):
    def test_parses_last_request_messages_and_tool_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model-io-sess_1.jsonl"
            empty_request = {"request": {"body": {"messages": []}}}
            full_request = {
                "request": {
                    "body": {
                        "messages": [
                            {"role": "system", "content": "You are ZCode."},
                            {"role": "user", "content": "Update the skill"},
                            {
                                "role": "assistant",
                                "content": "Checking.",
                                "tool_calls": [{
                                    "id": "c1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": "{\"path\": \"/r/.agents/skills/update-skill/SKILL.md\"}",
                                    },
                                }],
                            },
                            {"role": "tool", "content": "skill body"},
                        ]
                    }
                }
            }
            path.write_text(
                json.dumps(empty_request) + "\n" + json.dumps(full_request) + "\n"
            )

            meta, stats, entries, skills = parse_zcode_session(path, {"update-skill"}, False)

            self.assertEqual(meta["id"], "sess_1")
            self.assertEqual(meta["originator"], "zcode")
            self.assertEqual(stats["user_turns"], 1)
            self.assertEqual(stats["assistant_turns"], 1)
            self.assertEqual(stats["tool_calls"], 1)
            self.assertEqual(skills, ["update-skill"])
            self.assertEqual(entries[0], ("user", "Update the skill"))

    def test_returns_none_without_request_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model-io-sess_2.jsonl"
            path.write_text("{\"unrelated\": true}\n")

            self.assertIsNone(parse_zcode_session(path, set(), False))


class StreamingSessionReadTests(unittest.TestCase):
    def test_claude_and_codex_parse_records_after_previous_file_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_path = root / "claude.jsonl"
            codex_path = root / "codex.jsonl"
            write_jsonl_past_previous_limit(
                claude_path,
                {
                    "type": "user",
                    "sessionId": "claude-session",
                    "cwd": "/tmp/repo",
                    "timestamp": "2026-08-30T10:00:00Z",
                    "message": {"role": "user", "content": "hello"},
                },
                [{
                    "type": "assistant",
                    "sessionId": "claude-session",
                    "cwd": "/tmp/repo",
                    "timestamp": "2026-08-30T10:01:00Z",
                    "message": {
                        "id": "late-message",
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "late claude message"},
                            {
                                "type": "tool_use",
                                "name": "Read",
                                "input": {
                                    "file_path": "/tmp/.agents/skills/late-skill/SKILL.md"
                                },
                            },
                        ],
                    },
                }],
            )
            write_jsonl_past_previous_limit(
                codex_path,
                {
                    "type": "session_meta",
                    "payload": {"id": "codex-session", "cwd": "/tmp/repo"},
                },
                [{
                    "type": "response_item",
                    "timestamp": "2026-08-30T10:00:30Z",
                    "payload": {
                        "type": "function_call",
                        "name": "read_file",
                        "arguments": {
                            "path": "/tmp/.codex/skills/late-skill/SKILL.md",
                            "operation": "apply_patch",
                        },
                    },
                }, {
                    "type": "response_item",
                    "timestamp": "2026-08-30T10:01:00Z",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "late codex message"}],
                    },
                }],
            )

            parsed_claude = parse_claude_session(claude_path, {"late-skill"}, False)
            parsed_codex = parse_codex_session(codex_path, {"late-skill"}, False)

            self.assertEqual(parsed_claude[1]["assistant_turns"], 1)
            self.assertEqual(parsed_claude[1]["tool_calls"], 1)
            self.assertEqual(parsed_claude[3], ["late-skill"])
            self.assertIn(("assistant", "late claude message"), parsed_claude[2])
            self.assertEqual(parsed_codex[1]["tool_calls"], 1)
            self.assertTrue(parsed_codex[1]["has_code_edits"])
            self.assertEqual(parsed_codex[3], ["late-skill"])
            self.assertIn(("assistant", "late codex message"), parsed_codex[2])

    def test_codex_keeps_only_transcript_head_and_tail_while_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.jsonl"
            records = [{
                "type": "session_meta",
                "payload": {"id": "codex-session", "cwd": "/tmp/repo"},
            }]
            for index in range(201):
                records.extend(({
                    "type": "event_msg",
                    "payload": {"type": "agent_message"},
                }, {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": f"message-{index}"}],
                    },
                }))
            write_jsonl(path, records)

            _, stats, entries, _ = parse_codex_session(path, set(), False)

            self.assertEqual(stats["assistant_turns"], 201)
            self.assertEqual(len(entries), 141)
            self.assertEqual(entries[0], ("assistant", "message-0"))
            self.assertEqual(entries[99], ("assistant", "message-99"))
            self.assertEqual(entries[100], ("note", "[... 61 entries omitted ...]"))
            self.assertEqual(entries[101], ("assistant", "message-161"))
            self.assertEqual(entries[-1], ("assistant", "message-200"))


class HermesCollectorTests(unittest.TestCase):
    def _make_db(self, root):
        import sqlite3

        db_path = root / "state.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """CREATE TABLE sessions (
                id TEXT, source TEXT, cwd TEXT, title TEXT, display_name TEXT,
                parent_session_id TEXT, started_at REAL, last_activity_at REAL, ended_at REAL)"""
        )
        conn.execute(
            """CREATE TABLE messages (
                session_id TEXT, role TEXT, content TEXT, tool_calls TEXT, timestamp REAL)"""
        )
        return conn

    def test_parse_hermes_session_extracts_stats_and_skills(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = self._make_db(Path(tmp))
            base = 1_800_000_000.0
            conn.execute(
                "INSERT INTO sessions VALUES ('s1','cli','/tmp/repo','t','d',NULL,?,?,?)",
                (base, base + 60, base + 60),
            )
            conn.execute(
                "INSERT INTO messages VALUES ('s1','user','do the thing',NULL,?)", (base,)
            )
            tool_calls = json.dumps([
                {"function": {"name": "skill_view", "arguments": "{\"name\":\"my-skill\"}"}},
                {"function": {"name": "terminal", "arguments": "ls"}},
            ])
            conn.execute(
                "INSERT INTO messages VALUES ('s1','assistant','ok',?,?)", (tool_calls, base + 1)
            )
            conn.execute(
                "INSERT INTO messages VALUES ('s1','tool','error: boom',NULL,?)", (base + 2,)
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM sessions").fetchone()

            parsed = parse_hermes_session(conn, row, {"my-skill"}, False)

            self.assertIsNotNone(parsed)
            meta, stats, entries, skills_used = parsed
            self.assertEqual(meta["id"], "s1")
            self.assertEqual(meta["started_at"], datetime.fromtimestamp(base, tz=timezone.utc).isoformat())
            self.assertEqual(meta["timestamp"], datetime.fromtimestamp(base + 2, tz=timezone.utc).isoformat())
            self.assertEqual(stats["user_turns"], 1)
            self.assertEqual(stats["assistant_turns"], 1)
            self.assertEqual(stats["tool_calls"], 2)
            self.assertEqual(stats["error_outputs"], 1)
            self.assertEqual(stats["first_ts"], datetime.fromtimestamp(base, tz=timezone.utc).isoformat())
            self.assertEqual(stats["last_ts"], datetime.fromtimestamp(base + 2, tz=timezone.utc).isoformat())
            self.assertEqual(skills_used, ["my-skill"])

    def test_parse_hermes_session_skips_injected_user_content(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = self._make_db(Path(tmp))
            base = 1_800_000_000.0
            conn.execute(
                "INSERT INTO sessions VALUES ('s-inj','cli','/tmp/repo',NULL,NULL,NULL,?,?,?)",
                (base, base + 60, base + 60),
            )
            conn.execute(
                "INSERT INTO messages VALUES ('s-inj','user','<environment_context injected>',NULL,?)",
                (base,),
            )
            conn.execute(
                "INSERT INTO messages VALUES ('s-inj','assistant','ok',?,?)",
                (json.dumps([{"function": {"name": "terminal", "arguments": "ls"}}]), base + 1),
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM sessions WHERE id='s-inj'").fetchone()

            parsed = parse_hermes_session(conn, row, set(), False)

            self.assertIsNotNone(parsed)
            _, stats, entries, _ = parsed
            self.assertEqual(stats["user_turns"], 0)
            self.assertFalse(any(role == "user" for role, _ in entries))

    def test_parse_hermes_session_skips_subagents(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = self._make_db(Path(tmp))
            base = 1_800_000_000.0
            conn.execute(
                "INSERT INTO sessions VALUES ('s2','subagent','/tmp',NULL,NULL,'parent',?,?,?)",
                (base, base, base),
            )
            conn.execute(
                "INSERT INTO messages VALUES ('s2','assistant','hi',?,?)",
                (json.dumps([{"function": {"name": "terminal", "arguments": "ls"}}]), base),
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM sessions").fetchone()

            self.assertIsNone(parse_hermes_session(conn, row, set(), False))
            self.assertIsNotNone(parse_hermes_session(conn, row, set(), True))

    def test_find_hermes_sessions_filters_by_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = self._make_db(root)
            old, new = 1_000_000_000.0, datetime.now(tz=timezone.utc).timestamp()
            for sid, started_at, last_activity_at, ended_at in (
                ("old", old, old, old),
                ("recent", new - 30, new - 30, new - 30),
                ("completed", old, None, new),
            ):
                conn.execute(
                    "INSERT INTO sessions VALUES (?,?,?,?,?,NULL,?,?,?)",
                    (sid, "cli", "/tmp", None, None, started_at, last_activity_at, ended_at),
                )
            conn.commit()
            conn.close()

            records, scanned = find_hermes_sessions(
                [root / "state.db"], datetime.fromtimestamp(new - 60, tz=timezone.utc)
            )

            self.assertEqual(scanned, 2)
            self.assertEqual([row["id"] for _, row in records], ["completed", "recent"])

    def test_find_hermes_sessions_skips_incompatible_messages_schema(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """CREATE TABLE sessions (
                    id TEXT, source TEXT, cwd TEXT, title TEXT, display_name TEXT,
                    parent_session_id TEXT, started_at REAL, last_activity_at REAL, ended_at REAL)"""
            )
            conn.execute(
                """CREATE TABLE messages (
                    session_id TEXT, role TEXT, content TEXT, timestamp REAL)"""
            )
            ts = datetime.now(tz=timezone.utc).timestamp()
            conn.execute(
                "INSERT INTO sessions VALUES ('bad','cli','/tmp',NULL,NULL,NULL,?,?,?)",
                (ts, ts, ts),
            )
            conn.commit()
            conn.close()

            records, scanned = find_hermes_sessions(
                [db_path], datetime.fromtimestamp(ts - 60, tz=timezone.utc)
            )

            self.assertEqual(records, [])
            self.assertEqual(scanned, 0)

    def test_parse_hermes_session_counts_repeated_calls_by_name_and_args(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = self._make_db(Path(tmp))
            base = 1_800_000_000.0
            conn.execute(
                "INSERT INTO sessions VALUES ('s3','cli','/tmp/repo',NULL,NULL,NULL,?,?,?)",
                (base, base + 60, base + 60),
            )
            tool_calls = json.dumps([
                {"function": {"name": "terminal", "arguments": "ls"}},
                {"function": {"name": "terminal", "arguments": "pwd"}},
                {"function": {"name": "terminal", "arguments": "ls"}},
            ])
            conn.execute(
                "INSERT INTO messages VALUES ('s3','assistant','ok',?,?)", (tool_calls, base + 1)
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM sessions WHERE id='s3'").fetchone()

            parsed = parse_hermes_session(conn, row, set(), False)

            self.assertIsNotNone(parsed)
            _, stats, _, _ = parsed
            self.assertEqual(stats["tool_calls"], 3)
            self.assertEqual(stats["repeated_tool_calls"], 1)

    def test_parse_hermes_session_handles_non_string_tool_args(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = self._make_db(Path(tmp))
            base = 1_800_000_000.0
            conn.execute(
                "INSERT INTO sessions VALUES ('s4','cli','/tmp/repo',NULL,NULL,NULL,?,?,?)",
                (base, base + 60, base + 60),
            )
            tool_calls = json.dumps([
                {"function": {"name": "skill_view", "arguments": {"name": "my-skill"}}},
            ])
            conn.execute(
                "INSERT INTO messages VALUES ('s4','assistant','ok',?,?)", (tool_calls, base + 1)
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM sessions WHERE id='s4'").fetchone()

            parsed = parse_hermes_session(conn, row, {"my-skill"}, False)

            self.assertIsNotNone(parsed)
            _, stats, entries, skills_used = parsed
            self.assertEqual(stats["tool_calls"], 1)
            self.assertIn(("tool:skill_view", '{"name": "my-skill"}'), entries)
            self.assertEqual(skills_used, ["my-skill"])

    def test_parse_hermes_session_reads_top_level_tool_call_shape(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            conn = self._make_db(Path(tmp))
            base = 1_800_000_000.0
            conn.execute(
                "INSERT INTO sessions VALUES ('s5','cli','/tmp/repo',NULL,NULL,NULL,?,?,?)",
                (base, base + 60, base + 60),
            )
            tool_calls = json.dumps([
                {"name": "skill_view", "arguments": '{"name":"my-skill"}'},
            ])
            conn.execute(
                "INSERT INTO messages VALUES ('s5','assistant','ok',?,?)", (tool_calls, base + 1)
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM sessions WHERE id='s5'").fetchone()

            parsed = parse_hermes_session(conn, row, {"my-skill"}, False)

            self.assertIsNotNone(parsed)
            _, stats, entries, skills_used = parsed
            self.assertEqual(stats["tool_calls"], 1)
            self.assertIn(("tool:skill_view", '{"name":"my-skill"}'), entries)
            self.assertEqual(skills_used, ["my-skill"])

    def test_discover_hermes_databases_resolves_relative_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            (hermes_home / "state.db").write_text("sqlite")

            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                discovered = discover_hermes_databases("hermes-home")
            finally:
                os.chdir(old_cwd)

            self.assertEqual(discovered[0], (hermes_home / "state.db").resolve())

    def test_discover_hermes_databases_explicit_path_is_authoritative(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env_home = home / "env-hermes"
            env_home.mkdir()
            (env_home / "state.db").write_text("sqlite")
            bad_path = home / "does-not-exist"

            old_home = os.environ.get("HOME")
            old_hermes_home = os.environ.get("HERMES_HOME")
            try:
                os.environ["HOME"] = str(home)
                os.environ["HERMES_HOME"] = str(env_home)
                discovered = discover_hermes_databases(str(bad_path))
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_hermes_home is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = old_hermes_home

            self.assertEqual(discovered, [])

    def test_resolve_hermes_home_prefers_dot_hermes_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            dot_hermes = home / ".hermes"
            dot_hermes.mkdir()
            (dot_hermes / "state.db").write_text("sqlite")

            old_home = os.environ.get("HOME")
            old_hermes_home = os.environ.get("HERMES_HOME")
            try:
                os.environ["HOME"] = str(home)
                os.environ.pop("HERMES_HOME", None)
                resolved = resolve_hermes_home(None)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_hermes_home is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = old_hermes_home

            self.assertEqual(resolved, dot_hermes.resolve())


class SamplingOrderTests(unittest.TestCase):
    def test_recency_uses_last_activity_not_file_mtime(self):
        touched_old = {
            "modified_at": "2026-11-09T22:00:00+00:00",
            "stats": {"last_ts": "2026-10-23T14:17:00Z"},
        }
        recent = {
            "modified_at": "2026-11-09T17:00:00+00:00",
            "stats": {"last_ts": "2026-11-09T11:59:00-05:00"},
        }
        epoch_ms = {
            "modified_at": "2026-11-09T22:00:00+00:00",
            "stats": {"last_ts": 1762646400000},  # 2025-11-09T00:00Z
        }
        no_activity = {"modified_at": "2026-11-01T00:00:00+00:00", "stats": {}}

        ordered = sorted(
            [touched_old, epoch_ms, no_activity, recent],
            key=session_recency,
            reverse=True,
        )

        self.assertEqual(ordered, [recent, no_activity, touched_old, epoch_ms])


class CursorCollectorIntegrationTests(unittest.TestCase):
    def run_collector(self, *args):
        script = Path(__file__).with_name("collect_sessions.py")
        return subprocess.run(
            [sys.executable, str(script), *map(str, args)],
            capture_output=True,
            text=True,
        )

    def test_main_writes_cursor_inventory_and_condensed_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sample-repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            skill = repo / ".agents" / "skills" / "sample-skill" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(
                "---\nname: sample-skill\ndescription: Test skill\n---\n"
            )

            cursor_home = root / "cursor-home"
            transcript = (
                cursor_home
                / "projects"
                / cursor_project_key(repo)
                / "agent-transcripts"
                / "session-1"
                / "session-1.jsonl"
            )
            write_jsonl(transcript, [
                {
                    "role": "user",
                    "message": {
                        "content": [{
                            "type": "text",
                            "text": "<user_query>Use the skill</user_query>",
                        }]
                    },
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "name": "ReadFile",
                            "input": {"path": str(skill)},
                        }]
                    },
                },
            ])
            out = root / "report"
            script = Path(__file__).with_name("collect_sessions.py")

            result = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--harness",
                    "cursor",
                    "--cursor-home",
                    str(cursor_home),
                    "--repo",
                    str(repo),
                    "--out",
                    str(out),
                ],
                capture_output=True,
                text=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            self.assertEqual(inventory["harness"], "cursor")
            self.assertEqual(inventory["cursor_home"], str(cursor_home))
            self.assertEqual(inventory["stats"]["sessions_sampled"], 1)
            self.assertEqual(inventory["skill_usage"]["sample-skill"], 1)
            rendered = next((out / "transcripts").glob("*.md")).read_text()
            self.assertIn("[user] Use the skill", rendered)
            self.assertIn("skills detected: sample-skill", rendered)

    def test_inventory_omits_internal_cursor_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sample-repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            cursor_home = root / "cursor-home"
            transcript = (
                cursor_home
                / "projects"
                / cursor_project_key(repo)
                / "agent-transcripts"
                / "session-internal"
                / "session-internal.jsonl"
            )
            write_jsonl(transcript, [
                {
                    "role": "user",
                    "message": {"content": "Inspect the repository"},
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "name": "Shell",
                            "input": {
                                "command": "git status",
                                "working_directory": str(repo),
                            },
                        }]
                    },
                },
            ])
            out = root / "report"

            result = self.run_collector(
                "--harness", "cursor",
                "--cursor-home", cursor_home,
                "--repo", repo,
                "--out", out,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            meta = inventory["sessions"][0]["meta"]
            self.assertNotIn("cwd_candidates", meta)
            self.assertNotIn("_cwd_candidates", meta)

    def test_selected_repo_accepts_any_tool_derived_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "selected-repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            cursor_home = root / "cursor-home"
            transcript = (
                cursor_home
                / "projects"
                / "nonstandard-project-key"
                / "agent-transcripts"
                / "session-selected"
                / "session-selected.jsonl"
            )
            write_jsonl(transcript, [
                {
                    "role": "user",
                    "message": {"content": "Inspect the repository"},
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "ReadFile",
                                "input": {
                                    "path": str(
                                        cursor_home
                                        / "skills"
                                        / "global"
                                        / "SKILL.md"
                                    ),
                                },
                            },
                            {
                                "type": "tool_use",
                                "name": "ReadFile",
                                "input": {"path": str(repo / "README.md")},
                            },
                        ]
                    },
                },
            ])
            out = root / "report"

            result = self.run_collector(
                "--harness", "cursor",
                "--cursor-home", cursor_home,
                "--repo", repo,
                "--out", out,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            self.assertEqual(inventory["stats"]["sessions_considered"], 1)

    def test_all_conversations_infers_repo_after_global_skill_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "inferred-repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            skill = (
                repo / ".agents" / "skills" / "project-skill" / "SKILL.md"
            )
            skill.parent.mkdir(parents=True)
            skill.write_text("---\ndescription: Project skill\n---\n")
            cursor_home = root / "cursor-home"
            transcript = (
                cursor_home
                / "projects"
                / "opaque-key"
                / "agent-transcripts"
                / "session-all"
                / "session-all.jsonl"
            )
            write_jsonl(transcript, [
                {
                    "role": "user",
                    "message": {"content": "Use the project skill"},
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "ReadFile",
                                "input": {
                                    "path": str(
                                        cursor_home
                                        / "skills"
                                        / "global-skill"
                                        / "SKILL.md"
                                    ),
                                },
                            },
                            {
                                "type": "tool_use",
                                "name": "Shell",
                                "input": {
                                    "command": "git status",
                                    "working_directory": str(repo),
                                },
                            },
                            {
                                "type": "tool_use",
                                "name": "ReadFile",
                                "input": {"path": str(skill)},
                            },
                        ]
                    },
                },
            ])
            out = root / "report"

            result = self.run_collector(
                "--harness", "cursor",
                "--cursor-home", cursor_home,
                "--all-conversations",
                "--out", out,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            self.assertEqual(inventory["repos"], [str(repo.resolve())])
            self.assertEqual(inventory["skill_usage"]["project-skill"], 1)

    def test_all_conversations_credits_attached_project_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "attached-repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            skill = (
                repo / ".agents" / "skills" / "attached-project" / "SKILL.md"
            )
            skill.parent.mkdir(parents=True)
            skill.write_text("---\ndescription: Attached project skill\n---\n")
            cursor_home = root / "cursor-home"
            transcript = (
                cursor_home
                / "projects"
                / "opaque-key"
                / "agent-transcripts"
                / "session-attached"
                / "session-attached.jsonl"
            )
            write_jsonl(transcript, [
                {
                    "role": "user",
                    "message": {
                        "content": (
                            "<manually_attached_skills>\n"
                            "Skill Name: attached-project\n"
                            f"Path: {skill}\n"
                            "</manually_attached_skills>\n"
                            "<user_query>Use the attached skill</user_query>"
                        )
                    },
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "name": "Shell",
                            "input": {
                                "command": "git status",
                                "working_directory": str(repo),
                            },
                        }]
                    },
                },
            ])
            out = root / "report"

            result = self.run_collector(
                "--harness", "cursor",
                "--cursor-home", cursor_home,
                "--all-conversations",
                "--out", out,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            self.assertEqual(
                inventory["skill_usage"]["attached-project"],
                1,
            )

    def test_all_conversations_uses_project_key_workspace_and_one_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "work.space" / "main-repo"
            other = root / "plugin-cache"
            for path in (repo, other):
                path.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(path)], check=True)
            other_skill = other / ".agents" / "skills" / "cache-skill" / "SKILL.md"
            other_skill.parent.mkdir(parents=True)
            other_skill.write_text("---\ndescription: Cache skill\n---\n")
            cursor_home = root / "cursor-home"
            transcript = (
                cursor_home
                / "projects"
                / cursor_project_key(repo)
                / "agent-transcripts"
                / "session-key"
                / "session-key.jsonl"
            )
            # The first file read is in another git repo; the project key
            # names main-repo, which no tool call uses as a directory.
            write_jsonl(transcript, [
                {"role": "user", "message": {"content": "Look around"}},
                {"role": "assistant", "message": {"content": [
                    {
                        "type": "tool_use",
                        "name": "ReadFile",
                        "input": {"path": str(other_skill)},
                    },
                    {
                        "type": "tool_use",
                        "name": "ReadFile",
                        "input": {"path": str(repo / "src" / "app.py")},
                    },
                ]}},
            ])
            out = root / "report"

            result = self.run_collector(
                "--harness", "cursor",
                "--cursor-home", cursor_home,
                "--all-conversations",
                "--out", out,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            self.assertEqual(inventory["repos"], [str(repo.resolve())])
            self.assertNotIn("cache-skill", inventory["skill_usage"])

    def test_cursor_source_exists_with_zero_recent_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cursor_home = root / "cursor-home"
            old = (
                cursor_home
                / "projects"
                / "opaque-key"
                / "agent-transcripts"
                / "old"
                / "old.jsonl"
            )
            write_jsonl(old, [{"role": "user", "message": {"content": "old"}}])
            old_time = (
                datetime.now(timezone.utc) - timedelta(days=10)
            ).timestamp()
            os.utime(old, (old_time, old_time))
            out = root / "report"

            result = self.run_collector(
                "--harness", "cursor",
                "--cursor-home", cursor_home,
                "--days", "1",
                "--out", out,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            self.assertEqual(
                inventory["sources"]["cursor"]["records_in_window"],
                0,
            )
            self.assertEqual(inventory["stats"]["sessions_considered"], 0)

    def test_zero_limits_sample_every_scoreable_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cursor_home = root / "cursor-home"
            skill = cursor_home / "skills" / "busy-skill" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\ndescription: Busy skill\n---\n")
            # Five sessions that use the same skill, and five that use none.
            for index in range(10):
                tool_input = (
                    {"path": str(skill)} if index < 5 else {"path": "/tmp/x"}
                )
                write_jsonl(
                    cursor_home / "projects" / "key" / "agent-transcripts"
                    / f"s{index}" / f"s{index}.jsonl",
                    [
                        {"role": "user", "message": {"content": "go"}},
                        {"role": "assistant", "message": {"content": [{
                            "type": "tool_use",
                            "name": "ReadFile",
                            "input": tool_input,
                        }]}},
                    ],
                )

            def sampled(*limits):
                out = root / f"report-{len(limits)}"
                result = self.run_collector(
                    "--harness", "cursor",
                    "--cursor-home", cursor_home,
                    "--all-conversations",
                    "--include-global-skills",
                    "--out", out,
                    *limits,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                inventory = json.loads((out / "inventory.json").read_text())
                return inventory["stats"]["sessions_sampled"]

            # Defaults: 3 for the skill + 4 with no skill.
            self.assertEqual(sampled(), 7)
            self.assertEqual(
                sampled(
                    "--max-sessions", "0",
                    "--per-skill", "0",
                    "--no-skill", "0",
                ),
                10,
            )

    def test_explicit_transcripts_warn_and_report_requested_and_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cursor_home = root / "cursor-home"
            accepted = root / "accepted.jsonl"
            old = root / "old.jsonl"
            missing = root / "missing.jsonl"
            unreadable = root / "not-a-file.jsonl"
            unreadable.mkdir()
            records = [
                {
                    "role": "user",
                    "message": {"content": "Inspect this"},
                },
                {
                    "role": "assistant",
                    "message": {
                        "content": [{
                            "type": "tool_use",
                            "name": "Shell",
                            "input": {"command": "pwd"},
                        }]
                    },
                },
            ]
            write_jsonl(accepted, records)
            write_jsonl(old, records)
            old_time = (
                datetime.now(timezone.utc) - timedelta(days=10)
            ).timestamp()
            os.utime(old, (old_time, old_time))
            out = root / "report"

            result = self.run_collector(
                "--harness", "cursor",
                "--cursor-home", cursor_home,
                "--cursor-transcript", accepted,
                "--cursor-transcript", old,
                "--cursor-transcript", missing,
                "--cursor-transcript", unreadable,
                "--all-conversations",
                "--days", "1",
                "--out", out,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            for rejected in (old, missing, unreadable):
                self.assertIn(str(rejected), result.stderr)
            inventory = json.loads((out / "inventory.json").read_text())
            source = inventory["sources"]["cursor"]
            self.assertEqual(source["explicit_transcripts_requested"], 4)
            self.assertEqual(source["explicit_transcripts_accepted"], 1)


if __name__ == "__main__":
    unittest.main()
