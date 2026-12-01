import json
import os
import sqlite3
import time
import traceback
from contextlib import contextmanager

from orchestrator.adapters.agents import get_agent_adapter
from orchestrator.adapters.agents.base import AgentExecutionCancelled, AgentExecutionPaused
from orchestrator.skills import resolve_skill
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
        store.add_artifact(
            execution_id,
            task_run_id,
            name,
            output_path,
            "text/markdown; charset=utf-8",
            output_path.stat().st_size,
        )
    except Exception:
        output_path.unlink(missing_ok=True)
        raise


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
            current = store.get_execution(execution_id)
            if current and current["status"] == "cancelling":
                store.finish_cancel_execution(execution_id, root_task_run_id)
                return
            task_runs = store.get_task_runs(execution_id)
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
                completed = store.complete_execution(execution_id, root_task_run_id, output)
                if not completed and store.is_execution_cancelling(execution_id):
                    store.finish_cancel_execution(execution_id, root_task_run_id)
            else:
                current = store.get_execution(execution_id)
                if current and current["status"] == "running":
                    store.fail_execution(
                        execution_id,
                        root_task_run_id,
                        "Workflow scheduler stopped without completing all Tasks.",
                    )
            return

        definition = task["definition"]
        task_run_id = task["id"]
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
            "should_cancel": lambda: store.is_execution_cancelling(execution_id),
            "should_pause": lambda: store.has_pending_confirmation(execution_id, task_run_id),
        })

        def record_output(line):
            store.append_output(execution_id, task_run_id, line)

        try:
            skill = resolve_skill(execution["workspace"], definition["skill"])
            task_execution["skill_path"] = skill["path"]
            task_execution["skill_phases"] = skill["phases"]
            store.initialize_skill_phases(execution_id, task_run_id, skill["phases"])
            adapter = get_agent_adapter(definition["agent"])
            output = adapter.run(task_execution, record_output)
            if store.has_pending_confirmation(execution_id, task_run_id):
                store.await_confirmation(execution_id, task_run_id)
                print(
                    f"Execution #{execution_id} is awaiting confirmation for Task={definition['id']}.",
                    flush=True,
                )
                return
            if store.is_execution_cancelling(execution_id):
                store.finish_cancel_execution(execution_id, root_task_run_id)
                return
            _write_artifact(
                execution_id,
                task_run_id,
                f"{task['name']} - 输出",
                output,
                f"task-{definition['id']}-attempt-{task['attempt']}.md",
            )
            store.complete_task_run(execution_id, task_run_id, output)
        except AgentExecutionPaused:
            store.await_confirmation(execution_id, task_run_id)
            print(
                f"Execution #{execution_id} is awaiting confirmation for Task={definition['id']}.",
                flush=True,
            )
            return
        except AgentExecutionCancelled:
            store.finish_cancel_execution(execution_id, root_task_run_id)
            return
        except Exception as error:
            if store.is_execution_cancelling(execution_id):
                store.finish_cancel_execution(execution_id, root_task_run_id)
                return
            detail = f"{type(error).__name__}: {error}"
            try:
                store.fail_task_run(execution_id, task_run_id, detail)
            except store.Conflict:
                if store.is_execution_cancelling(execution_id):
                    store.finish_cancel_execution(execution_id, root_task_run_id)
                    return
                raise
            print(
                f"Execution #{execution_id} · Task={definition['id']} failed: {detail}",
                flush=True,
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
                if store.is_execution_cancelling(execution["id"]):
                    store.finish_cancel_execution(
                        execution["id"], execution["root_task_run_id"]
                    )
                    continue
                detail = f"{type(error).__name__}: {error}"
                _retry_sqlite_busy(
                    lambda: store.fail_execution(
                        execution["id"], execution["root_task_run_id"], detail
                    ),
                    f"fail Execution #{execution['id']}",
                )
                print(f"Execution #{execution['id']} failed: {detail}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
