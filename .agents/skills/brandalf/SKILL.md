---
name: brandalf
description: Guides creation, revision, and review of Warp- or Oz-branded assets. Use when working on launch pages, docs, HTML/CSS components, UI mockups, prompts, social assets, copy, presentations, or any other branded deliverable that should look and sound unmistakably Warp or Oz.
---

# Brandalf

Use this skill as the entrypoint for Warp and Oz branding work.

## Warp documentation

For Warp documentation, first locate the target `warpdotdev/docs` checkout and read its `AGENTS.md`, `.agents/rules/warp-positioning.md`, `.agents/references/terminology.md`, and `.agents/references/compliance-claims-policy.md`. Those versioned sources govern docs voice, framing, names, and compliance claims. Use the hosted brand skill for applicable visual guidance, not as a replacement for docs editorial rules or evidence of product behavior.

If required docs guidance is missing, pause dependent docs work and report the gap. The best-effort branding fallback below does not replace required docs guidance. For drafting or substantive revision, also follow the checkout's `.agents/skills/draft_docs/SKILL.md`.

## Source of truth

The canonical brand skill lives at:

`https://warp-brand-site.vercel.app/brand/skill`

Before creating or revising any Warp- or Oz-branded asset, read that URL and use its contents for the following, subject to the documentation precedence above:

- visual style
- color usage
- typography
- voice and tone
- component rules
- naming and capitalization
- implementation guidance

Do not rely on memory when the hosted skill can be fetched.

## Workflow

1. Fetch the hosted brand skill from `https://warp-brand-site.vercel.app/brand/skill`.
2. Extract the guidance relevant to the asset being created.
3. Apply those rules to the requested output.
4. When presenting the result, briefly note any important brand constraints that materially shaped the output.

## Scope

Use Brandalf for assets related to:

- Warp
- Oz
- Warp Drive
- agentic development / ADE materials that are explicitly branded for Warp or Oz

## If the source is unavailable

If the hosted skill cannot be fetched, say that the canonical branding source was unavailable and ask the user whether to proceed with best-effort branding guidance or to retry fetching it.
