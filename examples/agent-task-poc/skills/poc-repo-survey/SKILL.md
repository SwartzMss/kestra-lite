---
name: poc-repo-survey
description: Survey a code repository at a high level, identify entry points, major modules and the main execution path, then write a concise repository map.
---

# Repository Survey

## Goal

Build a newcomer-friendly map of the current repository before making architectural claims.

## Procedure

1. Inspect the Workspace root, README, build configuration and top-level source directories.
2. Identify the application entry points, major modules, runtime boundaries and important external dependencies.
3. Trace one primary end-to-end execution path from entry point through the main components.
4. Distinguish facts supported by source files from assumptions or unresolved questions.
5. Read `references/survey-checklist.md` with the Skill resource tool when needed.
6. Write the result to `poc/01-repo-survey.md`.

## Output requirements

- Use concise Chinese.
- Explain the repository purpose, entry points, major modules and primary flow.
- Cite concrete repository-relative file paths as evidence.
- Do not turn this into a security audit or a line-by-line code review.
- Do not modify source code.
- Keep the output in the current Workspace.
