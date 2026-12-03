"""Standalone ACP v1 capability probe; does not change Kestra Lite runtime."""
import argparse
import asyncio
import importlib.metadata
import json
import platform
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from acp import Client, spawn_agent_process
from orchestrator.adapters.agents.acp_launch import build_acp_command
from acp.schema import DeniedOutcome, RequestPermissionResponse, TextContentBlock


def report(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


class ProbeClient(Client):
    def __init__(self):
        self.phase = "initialize"
        self.session_id = None
        self.text = []
        self.counts = {}
        self.foreign_updates = 0

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        report("permission_denied", phase=self.phase)
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    async def session_update(self, session_id, update, **kwargs):
        if self.session_id is not None and session_id != self.session_id:
            self.foreign_updates += 1
            return
        data = update.model_dump(by_alias=True, exclude_none=True, mode="json")
        kind = data.get("sessionUpdate", "unknown")
        key = self.phase + ":" + kind
        self.counts[key] = self.counts.get(key, 0) + 1
        if self.phase == "prompt" and kind == "agent_message_chunk":
            block = data.get("content", {})
            if block.get("type") == "text":
                self.text.append(block.get("text", ""))


async def bounded(awaitable, timeout):
    return await asyncio.wait_for(awaitable, timeout=timeout)


async def initialize(conn, client, timeout):
    result = await bounded(conn.initialize(protocol_version=1), timeout)
    data = result.model_dump(by_alias=True, exclude_none=True, mode="json")
    report("initialized", protocol_version=data.get("protocolVersion"),
           agent_info=data.get("agentInfo"),
           capabilities=data.get("agentCapabilities", {}),
           auth_required=bool(data.get("authMethods")))
    if data.get("protocolVersion") != 1:
        raise RuntimeError("Agent did not negotiate ACP v1")
    return data.get("agentCapabilities", {})


async def prompt(conn, client, session_id, message, expected, timeout, label):
    client.phase = "prompt"
    client.text.clear()
    try:
        result = await bounded(
            conn.prompt(session_id=session_id, prompt=[TextContentBlock(text=message)]),
            timeout,
        )
    finally:
        client.phase = "idle"
    text = "".join(client.text).strip()
    reason = result.stop_reason
    passed = reason == "end_turn" and text == expected and not client.foreign_updates
    report("turn", label=label, stop_reason=reason, exact_match=passed,
           output_chars=len(text), events=dict(client.counts))
    if not passed:
        raise RuntimeError("Turn did not return the expected text or clean end_turn")


async def probe(executable, workspace, timeout):
    nonce = "KES_TRAE_" + secrets.token_hex(8)
    client = ProbeClient()
    args = build_acp_command(executable, "workspace-write")[1:]
    async with spawn_agent_process(client, executable, *args, cwd=workspace) as (conn, proc):
        capabilities = await initialize(conn, client, timeout)
        client.phase = "new"
        session = await bounded(conn.new_session(cwd=workspace, mcp_servers=[]), timeout)
        session_id = session.session_id
        if not session_id:
            raise RuntimeError("Missing session ID")
        client.session_id = session_id
        report("session_created", pid=proc.pid)
        await prompt(conn, client, session_id,
                     "This is a pure text memory test. Do not use any tools. "
                     "Remember this exact code for subsequent messages: " + nonce +
                     ". Reply with only OK.",
                     "OK", timeout, "initial")
        await prompt(conn, client, session_id,
                     "Without using tools, return only the exact code I asked you to remember.",
                     nonce, timeout, "same_process")
        if not capabilities.get("loadSession"):
            raise RuntimeError("Agent does not advertise loadSession; durable pause/resume blocked")
    report("first_connection_closed", return_code=proc.returncode)
    if proc.returncode is None:
        raise RuntimeError("First agent process did not exit; cannot verify cross-process load")

    restored = ProbeClient()
    restored.session_id = session_id
    async with spawn_agent_process(restored, executable, *args, cwd=workspace) as (conn, proc):
        capabilities = await initialize(conn, restored, timeout)
        if not capabilities.get("loadSession"):
            raise RuntimeError("New connection does not advertise loadSession")
        restored.phase = "load"
        await bounded(conn.load_session(cwd=workspace, session_id=session_id, mcp_servers=[]), timeout)
        restored.phase = "idle"
        report("session_loaded", replay_events=dict(restored.counts))
        await prompt(conn, restored, session_id,
                     "Again, without using tools, return only the exact code I originally asked you to remember.",
                     nonce, timeout, "cross_process")
    if proc.returncode is None:
        raise RuntimeError("Restored agent process did not exit")
    report("passed", scope="text turns and cross-process session load",
           unverified=["skill loading", "artifact writing", "sandbox enforcement",
                       "cancellation", "elicitation", "process tree cleanup"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=120,
                        help="Per ACP request timeout in seconds")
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
            asyncio.run(probe(executable, str(Path(directory).resolve()), args.timeout))
    except (Exception, KeyboardInterrupt) as error:
        report("failed", error_type=type(error).__name__, message=str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
