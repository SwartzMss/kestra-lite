---
name: poc-architecture-analysis
description: Turn a repository survey into a high-level architecture explanation, including component responsibilities, boundaries, data flow and the main execution sequence.
---

# Architecture Analysis

## Goal

Explain how the major parts of the repository work together. Assume the reader has not worked on this codebase before.

## Procedure

1. Read `poc/01-repo-survey.md` produced by the repository survey Skill.
2. Verify the important claims against the actual source files; do not blindly trust the survey.
3. Identify the major runtime components and their responsibilities.
4. Explain the primary execution sequence and the important data passed between components.
5. Describe the main boundaries and dependencies without drifting into implementation minutiae.
6. Write the result to `poc/02-architecture.md`.

## Output requirements

- Use concise Chinese.
- Include a component overview and a readable end-to-end flow.
- Cite repository-relative source paths for key claims.
- Clearly mark unresolved points instead of guessing.
- Do not modify source code.
- Keep the output in the current Workspace.
