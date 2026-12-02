import json
import os
import signal
import sqlite3
import sys
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from orchestrator.adapters.agents import get_agent_adapter
from orchestrator.adapters.agents.base import AgentExecutionCancelled, AgentExecutionPaused
from orchestrator.skills import resolve_skill, valid_phase_output_file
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
        _retry_sqlite_busy(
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


def _phase_markdown(response):
    if not isinstance(response, str):
        raise ValueError("TRAE did not return a phase document.")
    response = response.strip()
    lines = response.splitlines()
    if len(lines) >= 3 and lines[0] in {"```", "```json"} and lines[-1] == "```":
        response = "\n".join(lines[1:-1])
    data = json.loads(response)
    markdown = data.get("markdown") if isinstance(data, dict) else None
    if not isinstance(markdown, str) or not markdown.strip() or len(markdown) > 4000:
        raise ValueError("TRAE must return non-empty Markdown of up to 4000 characters in the 'markdown' field.")
    return markdown.strip()


def _save_phase_document(execution, phase, markdown):
    execution_id, task_run_id = execution["id"], execution["task_run_id"]
    filename = phase["output_file"]
    workspace = Path(execution["workspace"])
    if (
        not execution.get("managed_workspace") or not valid_phase_output_file(filename)
        or workspace.parent.resolve() != store.DATA.resolve() / "workspaces"
        or not workspace.name.startswith("run-") or workspace.resolve(strict=True) != workspace.parent.resolve() / workspace.name
    ):
        raise ValueError("Worker-managed phase output requires a new Kestra Lite workspace.")

    artifact_dir = store.DATA / "artifacts" / str(execution_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    archive_path = artifact_dir / f"phase-{uuid.uuid4().hex}-{filename}"
    content = markdown.encode("utf-8")
    temporary = None
    try:
        with NamedTemporaryFile(dir=workspace, prefix=".kestra-", delete=False) as file:
            temporary = Path(file.name)
            file.write(content)
        archive_path.write_bytes(content)
        temporary.replace(workspace / filename)
        _retry_sqlite_busy(
            lambda: store.record_agent_event(execution_id, {
                "event": "phase_completed", "task_run_id": task_run_id, "phase_id": phase["id"],
                "output": {"markdown": markdown, "file": filename},
            }, worker_phase=True, artifact=(filename, archive_path, "text/markdown; charset=utf-8", len(content))),
            f"finish Skill phase {phase['id']}",
        )
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _run_managed_phases(execution, phases, adapter, on_output):
    previous = ""
    for row, phase in phases:
        if row["status"] == "succeeded":
            previous = json.loads(row["output_json"]).get("markdown", "")
            continue
        if not execution.get("managed_workspace") or not valid_phase_output_file(phase.get("output_file")):
            raise ValueError("Worker-managed phase output requires a new Kestra Lite workspace.")
        _retry_sqlite_busy(
            lambda: store.record_agent_event(execution["id"], {
                "event": "phase_started", "task_run_id": execution["task_run_id"], "phase_id": phase["id"],
            }, worker_phase=True),
            f"start Skill phase {phase['id']}",
        )
        response = adapter.run({
            **execution, "worker_output_phase": phase, "previous_phase_markdown": previous,
        }, on_output)
        if execution["should_cancel"]():
            raise AgentExecutionCancelled("Execution cancelled by user.")
        previous = _phase_markdown(response)
        _save_phase_document(execution, phase, previous)
        if phase["confirm_after"]:
            break
    return previous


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
            "skill_name": definition["skill"],
            "agent": definition["agent"],
            "prompt": definition["prompt"],
            "task_name": task["name"],
            "task_run_id": task_run_id,
            "dependency_outputs": definition.get("dependency_outputs", []),
            "timeout_seconds": definition.get("timeout_seconds"),
            "resume_context": definition.get("resume_context", ""),
            "resume_from_phase": definition.get("resume_from_phase", ""),
            "resume_action": definition.get("resume_action", ""),
            "atomic_skill": definition.get("type") == "skill",
            "revision_feedback": definition.get("revision_feedback", ""),
            "should_cancel": lambda: _retry_sqlite_busy(
                lambda: store.is_execution_cancelling(execution_id),
                f"check cancellation for Execution #{execution_id}",
            ),
            "should_pause": lambda: _retry_sqlite_busy(
                lambda: store.has_pending_confirmation(execution_id, task_run_id),
                f"check confirmation for Execution #{execution_id}",
            ),
        })

        def record_output(line):
            _retry_sqlite_busy(
                lambda: store.append_output(execution_id, task_run_id, line),
                f"persist output for Execution #{execution_id}",
            )

        try:
            skill = resolve_skill(execution["workspace"], definition["skill"], parse_phases=False) if task_execution["atomic_skill"] else resolve_skill(execution["workspace"], definition["skill"])
            task_execution["skill_path"] = skill["path"]
            task_execution["skill_phases"] = skill["phases"]
            _retry_sqlite_busy(
                lambda: store.initialize_skill_phases(execution_id, task_run_id, skill["phases"]),
                f"initialize Skill phases for Task Run #{task_run_id}",
            )
            adapter = get_agent_adapter(definition["agent"])
            phases = [
                (row, json.loads(row["input_json"]))
                for row in _retry_sqlite_busy(
                    lambda: store.get_skill_phases(execution_id, task_run_id),
                    f"read Skill phases for Task Run #{task_run_id}",
                )
            ] if skill["phases"] or definition.get("resume_from_phase") else []
            if any(phase.get("output_file") for _, phase in phases):
                output = _run_managed_phases(task_execution, phases, adapter, record_output)
            else:
                output = adapter.run(task_execution, record_output)
            if _retry_sqlite_busy(
                lambda: store.has_pending_confirmation(execution_id, task_run_id),
                f"check confirmation for Execution #{execution_id}",
            ):
                _retry_sqlite_busy(
                    lambda: store.await_confirmation(execution_id, task_run_id),
                    f"pause Execution #{execution_id} for confirmation",
                )
                print(
                    f"Execution #{execution_id} is awaiting confirmation for Task={definition['id']}.",
                    flush=True,
                )
                return
            if _retry_sqlite_busy(
                lambda: store.is_execution_cancelling(execution_id),
                f"check cancellation for Execution #{execution_id}",
            ):
                _retry_sqlite_busy(
                    lambda: store.finish_cancel_execution(execution_id, root_task_run_id),
                    f"finalize cancellation for Execution #{execution_id}",
                )
                return
            if not isinstance(output, str) or not output.strip():
                raise RuntimeError(
                    "TRAE CLI returned an empty final message; Task cannot succeed without output."
                )
            _write_artifact(
                execution_id,
                task_run_id,
                f"{task['name']} - 输出",
                output,
                f"task-run-{task_run_id}.md",
            )
            _retry_sqlite_busy(
                lambda: store.complete_task_run(execution_id, task_run_id, output),
                f"complete Task Run #{task_run_id}",
            )
        except AgentExecutionPaused:
            _retry_sqlite_busy(
                lambda: store.await_confirmation(execution_id, task_run_id),
                f"pause Execution #{execution_id} for confirmation",
            )
            print(
                f"Execution #{execution_id} is awaiting confirmation for Task={definition['id']}.",
                flush=True,
            )
            return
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
            if store.has_pending_confirmation(execution_id, task_run_id):
                store.await_confirmation(execution_id, task_run_id)
                print(
                    f"Execution #{execution_id} is awaiting confirmation for Task={definition['id']}.",
                    flush=True,
                )
                return
            detail = f"{type(error).__name__}: {error}"
            try:
                _retry_sqlite_busy(
                    lambda: store.fail_task_run(execution_id, task_run_id, detail),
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
