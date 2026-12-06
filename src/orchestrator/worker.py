import hashlib
import json
import os
import shutil
import signal
import sqlite3
import sys
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

from orchestrator.adapters.agents import get_agent_adapter
from orchestrator.adapters.agents.base import AgentExecutionCancelled
from orchestrator.adapters.agents.interaction import SkillTurn
from orchestrator import output_files
from orchestrator.skills import resolve_skill
from orchestrator.skill_snapshots import create_skill_snapshot, verify_skill_snapshot
from orchestrator.storage import store


def _retry_sqlite_busy(operation, description):
    """Retry SQLite lock contention instead of failing an otherwise healthy Execution."""
    while True:
        try:
            return operation()
        except sqlite3.OperationalError as error:
            message = str(error).lower()
            if "locked" not in message and "busy" not in message:
                raise
            print(
                f"Worker waiting for SQLite while trying to {description}: {error}",
                flush=True,
            )
            time.sleep(1)


@contextmanager
def single_worker():
    with (store.DATA / "worker.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _write_artifact(execution_id, task_run_id, name, output, filename):
    artifact_dir = store.DATA / "artifacts" / str(execution_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    output_path = artifact_dir / filename
    output_path.write_text(output, encoding="utf-8")
    try:
        return _retry_sqlite_busy(
            lambda: store.add_artifact(
                execution_id,
                task_run_id,
                name,
                output_path,
                "text/markdown; charset=utf-8",
                output_path.stat().st_size,
            ),
            "register an Artifact",
        )
    except Exception:
        output_path.unlink(missing_ok=True)
        raise


def _materialize_inputs(execution, task_run_id, resolved_inputs):
    """Copy immutable archived inputs into a Task Run-scoped Workspace directory."""
    if not resolved_inputs:
        return None, None
    target_names = {}
    for item in resolved_inputs:
        suffix = "".join(Path(item.get("artifact_name", "")).suffixes)
        target_name = f"{item['name']}{suffix}"
        key = target_name.casefold()
        if key in target_names:
            raise RuntimeError(
                f"Task 输入 '{item['name']}' 与 '{target_names[key]}' 会生成相同文件名：{target_name}"
            )
        target_names[key] = item["name"]

    workspace = Path(execution["workspace"]).resolve(strict=True)
    reserved_root = workspace / ".kestra"
    inputs_root = reserved_root / "inputs"
    input_dir = inputs_root / f"task-run-{task_run_id}"
    manifest_path = inputs_root / f"task-run-{task_run_id}.manifest.json"
    owner_path = input_dir / ".kestra-inputs-owner"
    owner_content = f"kestra-lite-task-inputs-v1\n{task_run_id}\n"
    for directory in (reserved_root, inputs_root, input_dir):
        if directory.is_symlink() or directory.resolve() != directory:
            raise RuntimeError("Task 输入目录不能是符号链接或指向 Workspace 之外。")

    existing_input_dir = input_dir.exists()
    if existing_input_dir:
        if not input_dir.is_dir():
            raise RuntimeError("Task 输入路径不是目录。")
        if owner_path.is_symlink() or not owner_path.is_file():
            raise RuntimeError("Task 输入目录已存在且不属于当前 Task Run，拒绝覆盖。")
        try:
            owned = owner_path.read_text(encoding="utf-8") == owner_content
        except (OSError, UnicodeError):
            owned = False
        if not owned:
            raise RuntimeError("Task 输入目录已存在且不属于当前 Task Run，拒绝覆盖。")
    elif manifest_path.exists():
        raise RuntimeError("Task 输入清单路径已存在且不属于当前 Task Run，拒绝覆盖。")

    if manifest_path.is_symlink() or manifest_path.resolve() != manifest_path:
        raise RuntimeError("Task 输入清单路径不能是符号链接或指向 Workspace 之外。")
    if manifest_path.exists():
        if not manifest_path.is_file() or not existing_input_dir:
            raise RuntimeError("Task 输入清单路径已存在且不属于当前 Task Run，拒绝覆盖。")
        manifest_path.unlink()

    if existing_input_dir:
        shutil.rmtree(input_dir)
    input_dir.mkdir(parents=True, exist_ok=False)
    with owner_path.open("x", encoding="utf-8") as stream:
        stream.write(owner_content)
    if input_dir.resolve(strict=True) != input_dir or not input_dir.is_relative_to(workspace):
        raise RuntimeError("Task 输入目录解析到 Workspace 之外。")

    artifact_root = store.DATA / "artifacts" / str(execution["id"])
    artifact_root_resolved = artifact_root.resolve(strict=True)
    manifest = []
    for item in resolved_inputs:
        name = item["name"]
        if not store.TASK_ID_PATTERN.fullmatch(name):
            raise RuntimeError("Task 输入名称格式无效。")
        source = Path(item["artifact_path"])
        try:
            source.relative_to(artifact_root)
            source_resolved = source.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            raise RuntimeError(f"输入 '{name}' 的归档文件不存在或路径不安全。")
        if (not source.is_absolute() or not source.is_file()
                or not source_resolved.is_relative_to(artifact_root_resolved)):
            raise RuntimeError(f"输入 '{name}' 的归档文件不存在或路径不安全。")
        suffix = "".join(Path(item.get("artifact_name", "")).suffixes)
        target = input_dir / f"{name}{suffix}"
        if Path(item["target_path"]) != target:
            raise RuntimeError(f"输入 '{name}' 的目标路径与平台分配路径不一致。")
        digest = hashlib.sha256()
        size = 0
        try:
            with output_files.open_source(artifact_root, source) as source_stream, target.open("xb") as destination:
                while chunk := source_stream.read(256 * 1024):
                    size += len(chunk)
                    digest.update(chunk)
                    destination.write(chunk)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        actual_digest = digest.hexdigest()
        if actual_digest != item.get("digest") or size != item.get("size"):
            target.unlink(missing_ok=True)
            raise RuntimeError(f"输入 '{name}' 的归档内容摘要或大小不匹配。")
        manifest.append({
            "name": name,
            "path": str(target),
            "source_task_id": item.get("source_task_id") or item["from_task"],
            "binding_task_id": item["from_task"],
            "source_task_run_id": item["source_task_run_id"],
            "artifact_id": item["artifact_id"],
            "artifact_name": item["artifact_name"],
            "digest": actual_digest,
            "media_type": item["media_type"],
            "size": size,
        })
    with manifest_path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(
            {"task_run_id": task_run_id, "inputs": manifest},
            ensure_ascii=False, indent=2,
        ))
    return str(input_dir), str(manifest_path)


def _verify_materialized_inputs(inputs_path, resolved_inputs, manifest_path=None):
    """Fail the Task if an Agent modifies or removes platform-provided inputs or their manifest."""
    if not resolved_inputs:
        return
    input_dir = Path(inputs_path)
    try:
        input_root = input_dir.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise RuntimeError("Task 输入目录被删除或替换为不安全路径。") from error
    if input_root != input_dir or not input_root.is_dir():
        raise RuntimeError("Task 输入目录被替换为不安全路径。")
    owner_path = input_root / ".kestra-inputs-owner"
    expected_owner = f"kestra-lite-task-inputs-v1\n{input_root.name.removeprefix('task-run-')}\n"
    try:
        if owner_path.is_symlink() or not owner_path.is_file() or owner_path.read_text(encoding="utf-8") != expected_owner:
            raise RuntimeError("Task 输入目录归属标记被删除或修改。")
    except (OSError, UnicodeError) as error:
        raise RuntimeError("Task 输入目录归属标记不可读取。") from error

    try:
        task_run_id = int(input_root.name.removeprefix("task-run-"))
    except ValueError as error:
        raise RuntimeError("Task 输入目录名称无效。") from error
    expected_manifest_path = input_root.parent / f"task-run-{task_run_id}.manifest.json"
    manifest = Path(manifest_path) if manifest_path is not None else expected_manifest_path
    try:
        if (manifest != expected_manifest_path or manifest.is_symlink()
                or manifest.resolve(strict=True) != expected_manifest_path or not manifest.is_file()):
            raise RuntimeError("Task 输入清单被删除或替换为不安全路径。")
        expected_entries = [{
            "name": item["name"],
            "path": item["target_path"],
            "source_task_id": item.get("source_task_id") or item["from_task"],
            "binding_task_id": item["from_task"],
            "source_task_run_id": item["source_task_run_id"],
            "artifact_id": item["artifact_id"],
            "artifact_name": item["artifact_name"],
            "digest": item["digest"],
            "media_type": item["media_type"],
            "size": item["size"],
        } for item in resolved_inputs]
        expected_content = json.dumps(
            {"task_run_id": task_run_id, "inputs": expected_entries},
            ensure_ascii=False, indent=2,
        )
        if manifest.read_text(encoding="utf-8") != expected_content:
            raise RuntimeError("Task 输入清单在执行期间被修改；请将输入清单视为只读。")
    except (OSError, UnicodeError, RuntimeError) as error:
        if isinstance(error, RuntimeError):
            raise
        raise RuntimeError("Task 输入清单不可读取。") from error

    for item in resolved_inputs:
        target = Path(item["target_path"])
        try:
            resolved_target = target.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise RuntimeError(f"输入 '{item['name']}' 被删除或替换为不安全路径。") from error
        if resolved_target != target or not target.is_file() or not target.is_relative_to(input_root):
            raise RuntimeError(f"输入 '{item['name']}' 被删除或替换为不安全路径。")
        digest = hashlib.sha256()
        size = 0
        try:
            with target.open("rb") as source:
                while chunk := source.read(256 * 1024):
                    size += len(chunk)
                    digest.update(chunk)
        except OSError as error:
            raise RuntimeError(f"输入 '{item['name']}' 无法读取。") from error
        if digest.hexdigest() != item.get("digest") or size != item.get("size"):
            raise RuntimeError(f"输入 '{item['name']}' 在执行期间被修改；请将输入视为只读。")


def _declared_output_state(workspace, outputs):
    """Capture pre-turn identity for declared outputs without changing generic archive semantics."""
    state = {}
    for output in outputs:
        relative = output["path"]
        path = workspace / relative
        try:
            with output_files.open_source(workspace, path) as source:
                info = os.fstat(source.fileno())
                size, digest = output_files.fingerprint(source, path)
        except FileNotFoundError:
            state[relative] = None
            continue
        state[relative] = (info.st_mtime_ns, size, digest.hex())
    return state


def _ensure_declared_output_artifacts(execution_id, workspace, task_run_id, outputs, before):
    """Archive declared outputs even when a rewrite produces identical bytes."""
    if not outputs:
        return
    versions = store.task_file_versions(task_run_id)
    by_path = {}
    for version in versions:
        by_path.setdefault(version["source_path"], []).append(version)
    archive_dir = store.DATA / "artifacts" / str(execution_id)
    records = []
    for output in outputs:
        relative = output["path"]
        path = workspace / relative
        try:
            with output_files.open_source(workspace, path) as source:
                info = os.fstat(source.fileno())
                size, digest = output_files.fingerprint(source, path)
        except (FileNotFoundError, IsADirectoryError) as error:
            raise RuntimeError(
                f"Task 声明的输出 '{output['name']}' 未生成有效文件：{relative}"
            ) from error
        source_key = os.path.normcase(str(path.relative_to(workspace))).replace(os.sep, "/")
        if any(version["digest"] == digest for version in by_path.get(source_key, [])):
            continue
        current = (info.st_mtime_ns, size, digest.hex())
        if before.get(relative) == current:
            raise RuntimeError(
                f"Task 声明的输出 '{output['name']}' 未在本次 Task Run 中生成或更新：{relative}"
            )
        with output_files.archive_file(
            workspace, path, archive_dir, relative, expected=(size, digest)
        ) as record:
            records.append(record)
    if records:
        _retry_sqlite_busy(
            lambda: store.add_artifacts(execution_id, task_run_id, records),
            "register declared Task outputs",
        )


def _named_output_metadata(workspace, task_run_id, outputs):
    """Resolve each declared output to the exact Artifact archived for this Task Run."""
    if not outputs:
        return {}
    versions = store.task_file_versions(task_run_id)
    by_path = {}
    for version in versions:
        by_path.setdefault(version["source_path"], []).append(version)
    result = {}
    for output in outputs:
        relative = output["path"]
        path = workspace / relative
        if not path.is_file() or path.resolve() != path:
            raise RuntimeError(f"Task 声明的输出 '{output['name']}' 未生成：{relative}")
        with output_files.open_source(workspace, path) as source:
            size, digest = output_files.fingerprint(source, path)
        source_key = os.path.normcase(str(path.relative_to(workspace))).replace(os.sep, "/")
        match = next(
            (version for version in by_path.get(source_key, []) if version["digest"] == digest),
            None,
        )
        if match is None:
            raise RuntimeError(
                f"Task 声明的输出 '{output['name']}' 没有本次 Task Run 的归档版本：{relative}"
            )
        result[output["name"]] = {
            "artifact_id": match["artifact_id"],
            "path": relative,
            "digest": digest.hex(),
            "size": size,
            "task_run_id": task_run_id,
        }
    return result


def execute(execution):
    execution_id = execution["id"]
    root_task_run_id = execution["root_task_run_id"]
    attempt = execution["workflow_attempt"]

    while True:
        task = _retry_sqlite_busy(
            lambda: store.claim_next_task(execution_id),
            f"claim the next Task for Execution #{execution_id}",
        )
        if task is None:
            current = _retry_sqlite_busy(
                lambda: store.get_execution(execution_id),
                f"read Execution #{execution_id}",
            )
            if current and current["status"] == "cancelling":
                _retry_sqlite_busy(
                    lambda: store.finish_cancel_execution(execution_id, root_task_run_id),
                    f"finalize cancellation for Execution #{execution_id}",
                )
                return
            task_runs = _retry_sqlite_busy(
                lambda: store.get_task_runs(execution_id),
                f"read Task Runs for Execution #{execution_id}",
            )
            current_tasks = [
                row for row in task_runs
                if row["task_type"] == "workflow_task" and row["attempt"] == attempt
            ]
            if current_tasks and all(row["status"] == "succeeded" for row in current_tasks):
                task_outputs = [
                    json.loads(row["output_json"]).get("text", "")
                    for row in current_tasks
                ]
                if len(current_tasks) == 1:
                    output = task_outputs[0]
                else:
                    output = "\n\n".join(
                        f"## {row['name']}\n\n{task_output}"
                        for row, task_output in zip(current_tasks, task_outputs)
                    )
                _write_artifact(
                    execution_id,
                    root_task_run_id,
                    "Final output",
                    output,
                    f"final-output-attempt-{attempt}.md",
                )
                completed = _retry_sqlite_busy(
                    lambda: store.complete_execution(execution_id, root_task_run_id, output),
                    f"complete Execution #{execution_id}",
                )
                if not completed and _retry_sqlite_busy(
                    lambda: store.is_execution_cancelling(execution_id),
                    f"check cancellation for Execution #{execution_id}",
                ):
                    _retry_sqlite_busy(
                        lambda: store.finish_cancel_execution(execution_id, root_task_run_id),
                        f"finalize cancellation for Execution #{execution_id}",
                    )
            else:
                current = _retry_sqlite_busy(
                    lambda: store.get_execution(execution_id),
                    f"read Execution #{execution_id}",
                )
                if current and current["status"] == "running":
                    _retry_sqlite_busy(
                        lambda: store.fail_execution(
                            execution_id,
                            root_task_run_id,
                            "Workflow scheduler stopped without completing all Tasks.",
                        ),
                        f"fail incomplete Execution #{execution_id}",
                    )
            return

        definition = task["definition"]
        task_run_id = task["id"]
        if definition.get("type") == "approval":
            try:
                _retry_sqlite_busy(lambda: store.pause_approval(execution_id, task_run_id), "pause approval Task")
            except store.Conflict:
                if store.is_execution_cancelling(execution_id):
                    store.finish_cancel_execution(execution_id, root_task_run_id)
                else:
                    raise
            return
        task_execution = dict(execution)
        task_execution.update({
            "skill_name": definition.get("skill") or "Agent Task",
            "task_type": definition["type"],
            "agent": definition["agent"],
            "prompt": definition.get("prompt") or "请按所选 Skill 的说明执行任务。",
            "task_name": task["name"],
            "task_run_id": task_run_id,
            "dependency_outputs": definition.get("dependency_outputs", []),
            "resolved_inputs": definition.get("resolved_inputs", []),
            "skill_inputs": definition.get("skill_inputs", definition.get("inputs", [])),
            "skill_outputs": definition.get("skill_outputs", definition.get("outputs", [])),
            "timeout_seconds": definition.get("timeout_seconds"),
            "revision_feedback": definition.get("revision_feedback", ""),
            "revision_artifacts": definition.get("revision_artifacts", []),
            "interactive": definition.get("interactive", False),
            "interaction": definition.get("interaction", {}),
            "should_cancel": lambda: store.is_execution_cancelling(execution_id, timeout=1),
        })

        def record_output(line):
            # ACP drains logs in a bounded writer thread. The SQLite connection's
            # busy timeout is finite; do not retry indefinitely on that thread.
            store.append_output(execution_id, task_run_id, line, event_token=execution['event_token'])

        record_output.write_batch = lambda lines: store.append_outputs(
            execution_id, task_run_id, lines, event_token=execution['event_token'])

        turn_seconds = None
        try:
            if definition["type"] == "skill":
                skill = resolve_skill(definition["skill"])
                if (
                    skill["inputs"] or skill["outputs"]
                    or "skill_inputs" in definition or "skill_outputs" in definition
                ):
                    if (
                        skill["inputs"] != definition.get("skill_inputs", [])
                        or skill["outputs"] != definition.get("skill_outputs", [])
                    ):
                        raise RuntimeError(
                            "Skill 的 I/O 声明在 Workflow 保存后发生变化，请重新保存 Workflow 再执行。"
                        )
                task_execution["skill_path"] = skill["path"]
            else:
                skill_snapshot = definition.get("skill_snapshot")
                if skill_snapshot is None:
                    source_skills = [
                        resolve_skill(skill_name) for skill_name in definition["skills"]
                    ]
                    skill_snapshot = create_skill_snapshot(
                        task_execution["workspace"], definition["id"], source_skills
                    )
                    skill_snapshot = _retry_sqlite_busy(
                        lambda: store.set_task_skill_snapshot(
                            execution_id, task_run_id, skill_snapshot
                        ),
                        f"persist Skill snapshot for Task Run #{task_run_id}",
                    )
                    definition["skill_snapshot"] = skill_snapshot
                allowed_skills = verify_skill_snapshot(
                    task_execution["workspace"], definition["id"],
                    skill_snapshot, definition["skills"],
                )
                task_execution["skill_snapshot"] = skill_snapshot
                task_execution["allowed_skills"] = allowed_skills
            inputs_path, input_manifest_path = _materialize_inputs(
                task_execution, task_run_id, task_execution["resolved_inputs"]
            )
            if inputs_path:
                task_execution["inputs_path"] = inputs_path
                task_execution["input_manifest_path"] = input_manifest_path
            adapter = get_agent_adapter(definition["agent"])
            declared_outputs = task_execution["skill_outputs"]
            patterns = list(dict.fromkeys(
                [*definition.get("output_files", []), *(item["path"] for item in declared_outputs)]
            ))
            workspace = Path(task_execution["workspace"]).resolve()
            before = output_files.snapshot(workspace, patterns)
            declared_output_before = _declared_output_state(workspace, declared_outputs)
            def collect_files():
                if not patterns:
                    return
                after = output_files.snapshot(workspace, patterns)
                archive_dir = store.DATA / "artifacts" / str(execution_id)
                with output_files.archive_changes(workspace, before, after, archive_dir) as records:
                    if records:
                        _retry_sqlite_busy(
                            lambda: store.add_artifacts(execution_id, task_run_id, records),
                            "register task output files",
                        )

            turn_started = time.monotonic() if task_execution["interactive"] else None
            try:
                output = adapter.run(task_execution, record_output)
                turn_seconds = time.monotonic() - turn_started if turn_started is not None else None
                if task_execution["resolved_inputs"]:
                    _verify_materialized_inputs(
                        task_execution["inputs_path"], task_execution["resolved_inputs"], input_manifest_path
                    )
            except AgentExecutionCancelled:
                raise
            except Exception:
                if turn_started is not None:
                    turn_seconds = time.monotonic() - turn_started
                try:
                    if not store.is_execution_cancelling(execution_id, timeout=1):
                        collect_files()
                except Exception as archive_error:
                    # Best effort; preserve the original execution error.
                    try:
                        record_output(f"[Kestra Lite] 失败后归档文件异常：{archive_error}")
                    except Exception:
                        pass
                raise
            if _retry_sqlite_busy(
                lambda: store.is_execution_cancelling(execution_id),
                f"check cancellation for Execution #{execution_id}",
            ):
                _retry_sqlite_busy(
                    lambda: store.finish_cancel_execution(execution_id, root_task_run_id),
                    f"finalize cancellation for Execution #{execution_id}",
                )
                return
            # Preserve matching changes before validating either execution mode.
            collect_files()
            interaction = None
            turn = None
            if task_execution["interactive"]:
                if not isinstance(output, SkillTurn):
                    raise RuntimeError("Interactive Skill did not return a structured turn.")
                state = task_execution["interaction"]
                if state.get("session_id") and output.session_id != state["session_id"]:
                    raise RuntimeError("TRAE returned a different session.")
                turn = state.get("turn", 0) + 1
                interaction = {"session_id": output.session_id, "turn": turn,
                               "active_seconds": state.get("active_seconds", 0) + turn_seconds}
                if output.protocol:
                    interaction["protocol"] = output.protocol
                waiting = output.status == "awaiting_input"
                output = output.message
            else:
                waiting = False
            if not isinstance(output, str) or not output.strip():
                raise RuntimeError(
                    "TRAE ACP returned an empty final message; Task cannot succeed without output."
                )
            active = None
            if task_execution["interactive"]:
                versions = _retry_sqlite_busy(lambda: store.task_file_versions(task_run_id), "read archived file versions")
                active = output_files.active_artifact_ids(workspace, versions)
                # Explicit Agent artifact events are preserved even if the source file
                # changes later in the same turn; ordinary snapshots remain digest-filtered.
                explicit_ids = _retry_sqlite_busy(
                    lambda: store.task_explicit_artifact_ids(task_run_id),
                    "read explicitly reported Task artifacts",
                )
                active = sorted(set(active).union(explicit_ids))
            if waiting:
                turn_artifact = _write_artifact(execution_id, task_run_id, f"{task['name']} - 第 {turn} 轮.md",
                                                output, f"task-run-{task_run_id}-turn-{turn}.md")
                _retry_sqlite_busy(
                    lambda: store.pause_skill_interaction(execution_id, task_run_id, interaction["session_id"], output, turn,
                                                          active_artifact_ids=active + [turn_artifact],
                                                          turn_artifact_id=turn_artifact,
                                                          active_seconds=interaction["active_seconds"],
                                                          protocol=interaction.get("protocol")),
                    "pause interactive Skill Task",
                )
                return
            _ensure_declared_output_artifacts(
                execution_id, workspace, task_run_id, declared_outputs, declared_output_before
            )
            named_outputs = _named_output_metadata(workspace, task_run_id, declared_outputs)
            final_artifact = _write_artifact(
                execution_id,
                task_run_id,
                f"{task['name']} - 输出",
                output,
                f"task-run-{task_run_id}.md",
            )
            _retry_sqlite_busy(
                lambda: store.complete_task_run(execution_id, task_run_id, output,
                    **({"interaction": interaction, "active_artifact_ids": active + [final_artifact]} if interaction else {}),
                    named_outputs=named_outputs),
                f"complete Task Run #{task_run_id}",
            )
        except AgentExecutionCancelled:
            _retry_sqlite_busy(
                lambda: store.finish_cancel_execution(execution_id, root_task_run_id),
                f"finalize cancellation for Execution #{execution_id}",
            )
            return
        except Exception as error:
            if _retry_sqlite_busy(
                lambda: store.is_execution_cancelling(execution_id),
                f"check cancellation for Execution #{execution_id}",
            ):
                _retry_sqlite_busy(
                    lambda: store.finish_cancel_execution(execution_id, root_task_run_id),
                    f"finalize cancellation for Execution #{execution_id}",
                )
                return
            detail = f"{type(error).__name__}: {error}"
            try:
                _retry_sqlite_busy(
                    lambda: store.fail_task_run(execution_id, task_run_id, detail, turn_seconds=turn_seconds),
                    f"fail Task Run #{task_run_id}",
                )
            except store.Conflict:
                if _retry_sqlite_busy(
                    lambda: store.is_execution_cancelling(execution_id),
                    f"check cancellation for Execution #{execution_id}",
                ):
                    _retry_sqlite_busy(
                        lambda: store.finish_cancel_execution(execution_id, root_task_run_id),
                        f"finalize cancellation for Execution #{execution_id}",
                    )
                    return
                raise
            print(
                f"Execution #{execution_id} · Task={definition['id']} failed: {detail}",
                file=sys.stderr, flush=True,
            )
            return


def main():
    _retry_sqlite_busy(store.initialize, "initialize the database")
    with single_worker():
        _retry_sqlite_busy(store.recover_worker, "recover interrupted Executions")
        print(f"Kestra Lite Worker ready: {store.DB}", flush=True)
        while True:
            try:
                execution = store.claim()
            except sqlite3.OperationalError as error:
                print(
                    f"Worker could not claim an Execution (database operation): {error}",
                    flush=True,
                )
                time.sleep(1)
                continue
            except Exception as error:
                print(
                    f"Worker could not claim an Execution: {type(error).__name__}: {error}",
                    flush=True,
                )
                traceback.print_exc()
                time.sleep(1)
                continue
            if execution is None:
                time.sleep(0.5)
                continue
            print(
                f"Execution #{execution['id']} · Workflow={execution['workflow_name']}",
                flush=True,
            )
            try:
                execute(execution)
            except Exception as error:
                if _retry_sqlite_busy(
                    lambda: store.is_execution_cancelling(execution["id"]),
                    f"check cancellation for Execution #{execution['id']}",
                ):
                    _retry_sqlite_busy(
                        lambda: store.finish_cancel_execution(
                            execution["id"], execution["root_task_run_id"]
                        ),
                        f"finalize cancellation for Execution #{execution['id']}",
                    )
                    continue
                detail = f"{type(error).__name__}: {error}"
                _retry_sqlite_busy(
                    lambda: store.fail_execution(
                        execution["id"], execution["root_task_run_id"], detail
                    ),
                    f"fail Execution #{execution['id']}",
                )
                print(f"Execution #{execution['id']} failed: {detail}", file=sys.stderr, flush=True)


def _handle_sigterm(signum, frame):
    """Convert service-stop signals into an interrupt so the active Adapter can clean up."""
    raise KeyboardInterrupt(f"Worker received signal {signum}.")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        main()
    except KeyboardInterrupt:
        pass
