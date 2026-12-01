import json
import os
import time
from contextlib import contextmanager

from orchestrator.adapters.agents import get_agent_adapter
from orchestrator.storage import store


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
    store.add_artifact(
        execution_id,
        task_run_id,
        name,
        output_path,
        "text/markdown; charset=utf-8",
        output_path.stat().st_size,
    )


def execute(execution):
    execution_id = execution["id"]
    root_task_run_id = execution["root_task_run_id"]
    attempt = execution["workflow_attempt"]

    while True:
        task = store.claim_next_task(execution_id)
        if task is None:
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
                store.complete_execution(execution_id, root_task_run_id, output)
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
        })

        def record_output(line):
            store.append_output(execution_id, task_run_id, line)

        try:
            adapter = get_agent_adapter(definition["agent"])
            output = adapter.run(task_execution, record_output)
            _write_artifact(
                execution_id,
                task_run_id,
                f"{task['name']} - 输出",
                output,
                f"task-{definition['id']}-attempt-{task['attempt']}.md",
            )
            store.complete_task_run(execution_id, task_run_id, output)
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            store.fail_task_run(execution_id, task_run_id, detail)
            print(
                f"Execution #{execution_id} · Task={definition['id']} failed: {detail}",
                flush=True,
            )
            return


def main():
    store.initialize()
    with single_worker():
        store.recover_worker()
        print(f"Kestra Lite Worker ready: {store.DB}", flush=True)
        while True:
            execution = store.claim()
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
                detail = f"{type(error).__name__}: {error}"
                store.fail_execution(
                    execution["id"], execution["root_task_run_id"], detail
                )
                print(f"Execution #{execution['id']} failed: {detail}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
