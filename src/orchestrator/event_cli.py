"""CLI bridge for Agent progress events and the per-Task Skill registry."""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from orchestrator.output_files import open_source
from orchestrator.skill_snapshots import verify_skill_entry


SKILL_CALL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
MAX_SKILL_TEXT = 2 * 1024 * 1024


def parse_json(value):
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise argparse.ArgumentTypeError(f"Invalid JSON: {error}") from error


def build_parser():
    parser = argparse.ArgumentParser(description="Report Agent events and use the authorized Skill registry.")
    commands = parser.add_subparsers(dest="command", required=True)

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

    commands.add_parser("skill-list")

    skill_start = commands.add_parser("skill-start")
    skill_start.add_argument("--id", required=True)
    skill_start.add_argument("--name", required=True)

    resource = commands.add_parser("skill-resource")
    resource.add_argument("--name", required=True)
    resource.add_argument("--path", required=True)

    skill_complete = commands.add_parser("skill-complete")
    skill_complete.add_argument("--id", required=True)
    skill_complete.add_argument("--summary", default="")
    skill_complete.add_argument("--output-json", type=parse_json, default={})

    skill_failed = commands.add_parser("skill-fail")
    skill_failed.add_argument("--id", required=True)
    skill_failed.add_argument("--error", required=True)
    return parser


def _allowed_skill_manifest():
    raw = os.environ.get("KESTRA_ALLOWED_SKILLS", "")
    if not raw:
        return {}
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("Agent Task Skill allowlist is invalid JSON.") from error
    if not isinstance(entries, list):
        raise ValueError("Agent Task Skill allowlist must be a list.")
    result = {}
    for item in entries:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not SKILL_CALL_ID.fullmatch(item["name"])
            or not isinstance(item.get("directory"), str)
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
            or not isinstance(item.get("tree_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", item["tree_sha256"])
            or type(item.get("file_count")) is not int
            or item["file_count"] < 1
            or type(item.get("total_bytes")) is not int
            or item["total_bytes"] < 0
            or not isinstance(item.get("description", ""), str)
        ):
            raise ValueError("Agent Task Skill allowlist contains an invalid entry.")
        if item["name"] in result:
            raise ValueError("Agent Task Skill allowlist contains duplicate names.")
        result[item["name"]] = item
    return result


def _resolve_allowed_skill(name):
    allowed = _allowed_skill_manifest()
    entry = allowed.get(name)
    if entry is None:
        raise ValueError(f"Skill '{name}' is not allowed in this Agent Task.")
    path, digest, _ = verify_skill_entry(entry)
    directory = Path(entry["directory"])
    with open_source(directory, path) as stream:
        content = stream.read(MAX_SKILL_TEXT + 1)
    if len(content) > MAX_SKILL_TEXT:
        raise ValueError(f"Skill '{name}' SKILL.md exceeds the 2 MiB loading limit.")
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError(f"Skill '{name}' SKILL.md changed while it was being loaded.")
    verify_skill_entry(entry)
    return entry, path, content.decode("utf-8-sig")


def _read_skill_resource(name, relative_path):
    entry, skill_file, _ = _resolve_allowed_skill(name)
    normalized = relative_path.replace("\\", "/")
    relative = PurePosixPath(normalized)
    if (
        not normalized
        or relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
        or ":" in normalized
        or "\x00" in normalized
    ):
        raise ValueError("Skill resource path must be a safe relative path.")
    root = skill_file.parent.resolve(strict=True)
    candidate = root.joinpath(*relative.parts)
    path = candidate.resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Skill resource must be a file inside the selected Skill directory.")
    with open_source(root, path) as stream:
        content = stream.read(MAX_SKILL_TEXT + 1)
    if len(content) > MAX_SKILL_TEXT:
        raise ValueError("Skill resource exceeds the 2 MiB reading limit.")
    verify_skill_entry(entry)
    try:
        return path, content.decode("utf-8-sig")
    except UnicodeError as error:
        raise ValueError("Skill resource is not a UTF-8 text file.") from error


def _post_event(payload):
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


def main():
    args = build_parser().parse_args()
    if args.command == "skill-list":
        try:
            entries = _allowed_skill_manifest()
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        print(json.dumps([
            {"name": item["name"], "description": item.get("description", "")}
            for item in entries.values()
        ], ensure_ascii=False, indent=2))
        return 0

    if args.command == "skill-resource":
        try:
            path, content = _read_skill_resource(args.name, args.path)
        except (OSError, ValueError, UnicodeError) as error:
            print(str(error), file=sys.stderr)
            return 2
        print(f"Resource: {path}")
        print("---")
        sys.stdout.write(content)
        if not content.endswith("\n"):
            sys.stdout.write("\n")
        return 0

    if args.command == "step-start":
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
    elif args.command == "artifact":
        payload = {"event": "artifact", "path": args.path, "name": args.name}
    elif args.command == "skill-start":
        if not SKILL_CALL_ID.fullmatch(args.id):
            print("Skill call id must contain 1 to 80 valid characters.", file=sys.stderr)
            return 2
        try:
            entry, path, markdown = _resolve_allowed_skill(args.name)
        except (OSError, ValueError, UnicodeError) as error:
            print(str(error), file=sys.stderr)
            return 2
        payload = {
            "event": "skill_started",
            "step_id": args.id,
            "name": args.name,
            "input": {
                "description": entry.get("description", ""),
                "sha256": entry["sha256"],
                "tree_sha256": entry["tree_sha256"],
            },
        }
        result = _post_event(payload)
        if result:
            return result
        print(f"Skill: {args.name}")
        print(f"Directory: {path.parent}")
        print(f"SKILL.md SHA-256: {entry['sha256']}")
        print("--- SKILL.md ---")
        sys.stdout.write(markdown)
        if not markdown.endswith("\n"):
            sys.stdout.write("\n")
        return 0
    elif args.command == "skill-complete":
        if not SKILL_CALL_ID.fullmatch(args.id):
            print("Skill call id must contain 1 to 80 valid characters.", file=sys.stderr)
            return 2
        if len(args.summary) > 4000 or not isinstance(args.output_json, dict):
            print("Skill completion summary or output metadata is invalid.", file=sys.stderr)
            return 2
        output_text = args.summary or (
            json.dumps(args.output_json, ensure_ascii=False) if args.output_json else ""
        )
        output = {"text": output_text, "metadata": args.output_json}
        payload = {"event": "skill_completed", "step_id": args.id, "output": output}
    else:
        if not SKILL_CALL_ID.fullmatch(args.id):
            print("Skill call id must contain 1 to 80 valid characters.", file=sys.stderr)
            return 2
        payload = {"event": "skill_failed", "step_id": args.id, "error": args.error}

    return _post_event(payload)


if __name__ == "__main__":
    raise SystemExit(main())
