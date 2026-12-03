"""Probe the actual Kestra Lite ACP transport in an isolated temp directory."""
import argparse
import asyncio
import importlib.metadata
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from orchestrator.adapters.agents.acp_client import run_turn
from orchestrator.adapters.agents.acp_launch import build_acp_command, resolve_permission_mode
from orchestrator.adapters.agents.interaction import parse_acp_turn


def report(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


async def probe(executable, workspace, scratch, timeout, sandbox, permission_mode, mode="interactive"):
    nonce = "KES_TRAE_" + secrets.token_hex(8)
    permission_mode = resolve_permission_mode(sandbox, permission_mode)
    command = build_acp_command(executable, sandbox, scratch, permission_mode)
    env = os.environ.copy()
    # A probe must never publish events to an actual execution.
    for key in ("KESTRA_LITE_EVENT_URL", "KESTRA_LITE_EVENT_TOKEN", "KESTRA_LITE_TASK_RUN_ID"):
        env.pop(key, None)
    env.update(KESTRA_WORKSPACE=workspace, KESTRA_SCRATCH=scratch)
    report("launch", mode=mode, sandbox=sandbox, arguments=command[1:])
    interactive = mode == "interactive"

    async def invoke(prompt, expected_session=None):
        def on_output(line):
            event = json.loads(line)
            # Report capabilities and lifecycle without printing the model's transcript.
            if event["type"] not in {"agent.message.delta", "agent.log"}:
                report("runtime", detail=event)
        raw, session = await run_turn(
            command, workspace=workspace, env=env, prompt=prompt,
            expected_session=expected_session, interactive=interactive,
            should_cancel=lambda: False, timeout_seconds=timeout, on_output=on_output,
            sandbox=sandbox, permission_mode=permission_mode)
        return parse_acp_turn(raw, session, interactive=interactive)

    if not interactive:
        result = await invoke('Do not use tools or write files. Return only a JSON object with '
                              'status "completed" and message equal to this exact code: ' + nonce)
        if result.status != "completed" or result.message != nonce:
            raise RuntimeError("Single-turn result contract failed")
        report("passed", scope="production transport, single turn, graceful exit, structured result",
               unverified=["session load", "skill loading", "artifact writing", "sandbox enforcement",
                           "actual TRAE tool permissions", "elicitation"])
        return

    first = await invoke(
        "Pure text memory test. Do not use tools or write files. Remember this exact code: "
        + nonce + '. Return only {"status":"awaiting_input","message":"OK"} and wait.')
    if first.status != "awaiting_input" or first.message != "OK":
        raise RuntimeError("First turn failed the structured waiting contract")
    report("first_turn_closed", status=first.status)
    restored = await invoke(
        'Continue the previous text-only test. Return only a JSON object with status "completed" '
        'and message equal to the original exact code. Do not use tools.',
        expected_session=first.session_id)
    if (restored.session_id != first.session_id or restored.status != "completed"
            or restored.message != nonce):
        raise RuntimeError("Cross-process recovery or structured result failed")
    report("passed", scope="production transport, graceful exit, cross-process load, structured result",
           unverified=["skill loading", "artifact writing", "sandbox enforcement",
                       "actual TRAE tool permissions", "elicitation"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["single", "interactive"], default="interactive")
    parser.add_argument("--timeout", type=float, default=120, help="Per-turn timeout in seconds")
    parser.add_argument("--sandbox", choices=["read-only", "workspace-write"], default="workspace-write")
    parser.add_argument("--permission-mode", choices=["default", "auto", "bypass_permissions"], default=None,
                        help="Defaults to KESTRA_ACP_PERMISSION_MODE or bypass_permissions; read-only uses default")
    args = parser.parse_args()
    if not 0 < args.timeout <= 1800:
        parser.error("timeout must be in (0, 1800]")
    executable = shutil.which("traecli")
    if not executable:
        parser.error("Install and log in to TRAE CLI 2.0 first")
    try:
        version = subprocess.run([executable, "--version"], capture_output=True,
                                 text=True, errors="replace", timeout=10, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        version = "unknown"
    report("environment", os=platform.platform(), python=platform.python_version(),
           sdk=importlib.metadata.version("agent-client-protocol"), trae=version)
    try:
        with TemporaryDirectory(prefix="kestra-acp-probe-") as directory:
            root = Path(directory).resolve()
            workspace, scratch = root / "workspace", root / "scratch"
            workspace.mkdir()
            scratch.mkdir()
            asyncio.run(probe(executable, str(workspace), str(scratch), args.timeout,
                              args.sandbox, args.permission_mode, args.mode))
    except (Exception, KeyboardInterrupt) as error:
        report("failed", error_type=type(error).__name__, message=str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
