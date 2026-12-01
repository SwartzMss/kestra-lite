import json
import subprocess
import sys
from pathlib import Path


def report(command, phase, output=None):
    arguments = [sys.executable, "-m", "orchestrator.event_cli", command, "--id", phase]
    if output is not None:
        arguments.extend(["--output-json", json.dumps(output)])
    subprocess.run(arguments, check=True)


def main():
    report("phase-start", "read")
    sample = Path(__file__).with_name("sample.txt")
    entries = sample.read_text(encoding="utf-8").splitlines()
    report("phase-complete", "read", {"file": sample.name, "lines": len(entries)})

    report("phase-start", "validate")
    if entries != ["alpha", "beta", "gamma"]:
        raise ValueError("The sample must contain alpha, beta and gamma in order.")
    report("phase-complete", "validate", {"valid": True, "items": len(entries)})

    report("phase-start", "summarize")
    summary = f"KESTRA_MULTISTAGE_SMOKE_OK: {len(entries)} items"
    report("phase-complete", "summarize", {"summary": summary})
    print(summary)


if __name__ == "__main__":
    main()
