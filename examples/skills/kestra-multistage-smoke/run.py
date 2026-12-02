import json
import subprocess
import sys
import os
from pathlib import Path


def report(command, step, output=None):
    if not os.environ.get("KESTRA_LITE_EVENT_URL"):
        return
    arguments = [sys.executable, "-m", "orchestrator.event_cli", command, "--id", step]
    if command == "step-start":
        arguments.extend(["--name", step])
    if output is not None:
        arguments.extend(["--output-json", json.dumps(output)])
    try:
        subprocess.run(arguments, check=False, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        pass


def main():
    report("step-start", "read")
    sample = Path(__file__).with_name("sample.txt")
    entries = sample.read_text(encoding="utf-8").splitlines()
    report("step-complete", "read", {"file": sample.name, "lines": len(entries)})

    report("step-start", "validate")
    if entries != ["alpha", "beta", "gamma"]:
        raise ValueError("The sample must contain alpha, beta and gamma in order.")
    report("step-complete", "validate", {"valid": True, "items": len(entries)})

    report("step-start", "summarize")
    summary = f"KESTRA_MULTISTAGE_SMOKE_OK: {len(entries)} items"
    report("step-complete", "summarize", {"summary": summary})
    print(summary)


if __name__ == "__main__":
    main()
