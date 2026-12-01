"""Small stdlib-only helper that lets an Agent report progress to Kestra Lite."""

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def parse_json(value):
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise argparse.ArgumentTypeError(f"Invalid JSON: {error}") from error


def build_parser():
    parser = argparse.ArgumentParser(description="Report Agent execution events to Kestra Lite.")
    commands = parser.add_subparsers(dest="command", required=True)

    phase_start = commands.add_parser("phase-start")
    phase_start.add_argument("--id", required=True)

    phase_complete = commands.add_parser("phase-complete")
    phase_complete.add_argument("--id", required=True)
    phase_complete.add_argument("--output-json", type=parse_json, default={})

    start = commands.add_parser("step-start")
    start.add_argument("--id", required=True)
    start.add_argument("--name", required=True)
    start.add_argument("--parent")
    start.add_argument("--input-json", type=parse_json, default={})

    complete = commands.add_parser("step-complete")
    complete.add_argument("--id", required=True)
    complete.add_argument("--output-json", type=parse_json, default={})

    failed = commands.add_parser("step-fail")
    failed.add_argument("--id", required=True)
    failed.add_argument("--error", required=True)

    log = commands.add_parser("log")
    log.add_argument("--message", required=True)
    log.add_argument("--step-id")
    log.add_argument("--level", choices=("info", "warning", "error"), default="info")

    artifact = commands.add_parser("artifact")
    artifact.add_argument("--path", required=True)
    artifact.add_argument("--name")
    return parser


def main():
    args = build_parser().parse_args()
    url = os.environ.get("KESTRA_LITE_EVENT_URL")
    token = os.environ.get("KESTRA_LITE_EVENT_TOKEN")
    task_run_id = os.environ.get("KESTRA_LITE_TASK_RUN_ID")
    if not url or not token or not task_run_id:
        print("Kestra Lite event endpoint or Task Run context is not configured.", file=sys.stderr)
        return 2

    try:
        task_run_id = int(task_run_id)
    except ValueError:
        print("Invalid Kestra Lite Task Run context.", file=sys.stderr)
        return 2

    if args.command == "phase-start":
        payload = {"event": "phase_started", "phase_id": args.id}
    elif args.command == "phase-complete":
        payload = {
            "event": "phase_completed", "phase_id": args.id,
            "output": args.output_json,
        }
    elif args.command == "step-start":
        payload = {
            "event": "step_started", "step_id": args.id, "name": args.name,
            "parent_step_id": args.parent, "input": args.input_json,
        }
    elif args.command == "step-complete":
        payload = {"event": "step_completed", "step_id": args.id, "output": args.output_json}
    elif args.command == "step-fail":
        payload = {"event": "step_failed", "step_id": args.id, "error": args.error}
    elif args.command == "log":
        payload = {
            "event": "log", "step_id": args.step_id, "message": args.message,
            "level": args.level,
        }
    else:
        payload = {"event": "artifact", "path": args.path, "name": args.name}
    payload["task_run_id"] = task_run_id

    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            response.read()
    except (HTTPError, URLError, TimeoutError) as error:
        print(f"Could not report event to Kestra Lite: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
