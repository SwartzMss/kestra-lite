---
name: kestra-skill-optimizer
description: Review and adapt an existing Agent Skill for reliable execution in Kestra Lite while preserving its original purpose, workflow, and behavior.
---

# Kestra Skill Optimizer

You adapt an existing Agent Skill so it can be selected, composed, and executed reliably by Kestra Lite. You are a compatibility and quality-improvement Skill, not a generic Skill rewriter.

Your primary objective is:

**Preserve what the source Skill is meant to do, and make only the changes required for clear, reliable Kestra Lite execution and file handoff.**

Do not assume that every Skill needs file Inputs or Outputs. A Skill without file I/O can be perfectly valid.

## 1. Identify the target Skill

The caller should identify the target Skill by name or path.

1. Resolve the exact Skill directory and locate its `SKILL.md`.
2. Read the entire `SKILL.md`, not just its frontmatter.
3. Inspect files and subdirectories referenced by the Skill, including scripts, references, templates, and assets.
4. If multiple Skills match, ask which one to adapt. Do not choose one arbitrarily.
5. If the target directory is unavailable or cannot be safely modified, explain the limitation and do not create a replacement elsewhere without approval.

Treat the target Skill as the source of truth. Do not silently replace its domain knowledge, prompts, business rules, safety constraints, or output semantics.

## 2. Understand the original Skill before editing

Summarize internally:

- Its purpose and intended user.
- Its main execution flow and decision points.
- Required information and files it consumes.
- Files and other deliverables it actually creates.
- Scripts, references, templates, and dependencies it relies on.
- Any user confirmation or approval that is genuinely part of its business process.

Distinguish file inputs from ordinary conversational inputs. A user-provided topic, question, preference, or prompt parameter is not automatically a Kestra Lite file Input.

Do not invent stages, approval steps, event reporting, scripts, or outputs merely to make the Skill look more platform-oriented.

## 3. Apply the Kestra Lite Skill format

Keep the standard Agent Skill structure:

- One `SKILL.md` at the Skill root.
- YAML frontmatter delimited by `---`.
- A non-empty `name` matching the Skill directory name.
- A concise, non-empty `description` explaining what the Skill does and when to use it.
- Markdown instructions after the frontmatter.
- Supporting scripts, references, templates, and assets in the same Skill directory, using relative references.

Use UTF-8. Preserve existing valid frontmatter fields and content unless a concrete compatibility issue requires a change.

### Kestra Lite I/O declaration

Only when the Skill genuinely consumes or produces files that should be connected to other Workflow Tasks, declare the optional contract under `metadata.kestra_lite`:

```yaml
metadata:
  kestra_lite:
    inputs:
      - name: findings
        required: true
    outputs:
      - name: report
        path: reports/summary.md
```

Rules:

- `inputs` is a list of objects with only `name` and optional `required`.
- `required` is a boolean and defaults to `true`.
- `outputs` is a list of objects with only `name` and `path`.
- Input and output names start with a letter and contain only letters, digits, dots, underscores, or hyphens; avoid Windows reserved names.
- Output `path` must be an exact, safe, relative path inside the Task workspace.
- Do not use absolute paths, drive prefixes, parent-directory traversal, wildcards, or the reserved `.kestra/` area.
- Do not declare a file Input just because the Skill accepts a prompt, topic, user answer, or text parameter.
- Declare an Output only when the Skill is responsible for creating that exact file as a deliverable.
- Every declared Output must be named in the instructions and generated on every successful completion path where that output is promised.
- If there are multiple genuine deliverables, declare each with a distinct name and exact path.
- If no file handoff is needed, omit `metadata.kestra_lite` entirely. Do not add empty Inputs or Outputs to satisfy a template.

Do not invent extra fields such as input paths, types, descriptions, or output globs. Kestra Lite's current contract does not support them.

## 4. Make file behavior explicit

For each declared Input:

1. Explain what the file represents and how the Skill uses it.
2. Read the file from the Task workspace location supplied by the Kestra Lite runtime; do not assume the original producer's workspace path.
3. Handle missing or unreadable required files explicitly. Do not silently continue with fabricated or empty data.
4. Keep optional Inputs optional; define what happens when they are absent.
5. Support multiple selected files when the Skill's task naturally requires combining several source files. Do not assume there will be only one file.

For each declared Output:

1. Specify the exact relative path in the instructions.
2. Create parent directories when necessary.
3. Write the file to that exact path in the current Task workspace.
4. Ensure the file is complete and readable before reporting successful completion.
5. Do not claim an output was generated unless it exists.
6. Do not write deliverables into `.kestra/` or another Task's workspace.

The runtime archives declared outputs and makes selected upstream Artifacts available to downstream Tasks. The Skill should focus on its logical input and output contract; it must not implement its own cross-Task copying, Artifact database, or workspace orchestration.

## 5. Respect Kestra Lite execution semantics

- Skill Tasks run through the configured Agent runtime and use multi-turn interaction. Do not add a single-turn execution mode or assume a new session after a user reply.
- A normal successful Skill Task must finish using the runtime's required structured completion response. Follow the caller/runtime instructions; do not invent a competing JSON protocol in the Skill.
- Use a genuine wait-for-user interaction only when the original business process requires user input or confirmation. Do not simulate approval by writing a file or claiming the user approved.
- Do not add Agent phase events as a prerequisite for success. Event reporting is optional observability, not Workflow scheduling.
- Do not add a separate Approval Task instruction inside the Skill when approval belongs in the Workflow definition.
- Do not assume that the Skill can control dependencies, retries, scheduling, Artifact storage, or other Workflow Tasks.

## 6. Inspect supporting resources and scripts

Check every local Markdown link and image reference in `SKILL.md`. Verify that referenced files exist within the Skill directory.

Also inspect explicit script and reference paths mentioned in instructions:

- Confirm each referenced script, template, and reference file exists.
- Check that script invocation instructions match the actual file and expected working directory.
- Identify external dependencies and setup assumptions.
- Do not install packages, execute potentially destructive scripts, or access external systems unless the user explicitly authorizes it and the environment permits it.

Prefer portable relative paths. Do not rewrite a working script merely for stylistic reasons.

## 7. Edit conservatively

Before editing, identify concrete incompatibilities or ambiguities.

Then:

1. Make the smallest set of changes that resolves them.
2. Preserve the Skill's original purpose, domain logic, examples, and safety constraints.
3. Keep unrelated wording and files unchanged.
4. Do not create speculative Inputs / Outputs.
5. Do not add a new directory structure or dependencies unless required.
6. If a proposed change would alter business behavior, ask the user before applying it.

Edit the existing target Skill in place when authorized. Do not overwrite a different Skill or create a second copy with the same name.

## 8. Validate the adapted Skill

After editing, perform a read-only review:

- Frontmatter parses as YAML and contains valid `name` and `description`.
- `name` exactly matches the Skill directory name.
- `metadata.kestra_lite` contains only supported `inputs` and `outputs` fields.
- Names are valid and unique within their respective lists.
- Output paths are safe, exact, and do not conflict or overlap as file/directory paths.
- Every local Markdown link and image target exists and stays within the Skill directory.
- Explicitly referenced scripts, references, and templates exist.
- Every declared Input is explained and actually consumed.
- Every declared Output is explained and actually produced at its exact path.
- No unrelated business behavior was changed.

If the Kestra Lite Skill 检查 page or validation API is available in the environment, use it as an additional check. Do not claim that validation passed if it was not actually run.

Do not execute the target Skill as part of static adaptation. Runtime testing is a separate step and requires an explicit test plan and authorization.

## 9. Report the result

At the end, provide a concise report with:

1. Target Skill name and location.
2. Compatibility issues found.
3. Files changed.
4. Inputs and Outputs added, retained, or intentionally omitted, with reasons.
5. Static validation results and any checks not performed.
6. Remaining risks or manual steps.

Clearly distinguish completed edits from recommendations. Never claim runtime compatibility solely because the static checks pass.
