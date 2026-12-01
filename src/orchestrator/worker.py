import os
import time
from contextlib import contextmanager

from orchestrator.adapters.agents.trae import TraeAdapter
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


def execute(execution):
    adapter = TraeAdapter()
    task_run_id = execution["root_task_run_id"]

    def record_output(line):
        store.append_output(execution["id"], task_run_id, line)

    output = adapter.run(execution, record_output)
    artifact_dir = store.DATA / "artifacts" / str(execution["id"])
    artifact_dir.mkdir(parents=True, exist_ok=True)
    output_path = artifact_dir / "final-output.md"
    output_path.write_text(output, encoding="utf-8")
    store.add_artifact(
        execution["id"], task_run_id, "Final output", output_path,
        "text/markdown; charset=utf-8", output_path.stat().st_size,
    )
    store.complete_execution(execution["id"], task_run_id, output)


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
                f"Execution #{execution['id']} · Skill={execution['skill_name']} · Agent={execution['agent']}",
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
