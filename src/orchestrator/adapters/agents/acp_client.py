"""ACP v1 session transport, independent of Workflow scheduling."""
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import time

from acp import Client, connect_to_agent
from acp.schema import ClientCapabilities, DeniedOutcome, RequestPermissionResponse, TextContentBlock

from orchestrator.adapters.agents.base import AgentExecutionCancelled
from orchestrator.adapters.agents.interaction import validate_session_id


class KestraClient(Client):
    def __init__(self, on_output):
        self.on_output = on_output
        self.session_id = None
        self.phase = "setup"
        self.parts = []
        self.pending = []
        self.pending_size = 0
        self.last_flush = time.monotonic()
        self.protocol_error = None

    def emit(self, kind, **fields):
        self.on_output(json.dumps({"type": kind, **fields}, ensure_ascii=False))

    def flush(self):
        if self.pending:
            self.emit("agent.message.delta", text="".join(self.pending))
            self.pending.clear()
            self.pending_size = 0
            self.last_flush = time.monotonic()

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        self.emit("agent.permission.denied", session_id=session_id)
        # No tool approval is inferred from a business confirmation.
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    async def session_update(self, session_id, update, **kwargs):
        if self.session_id is not None and session_id != self.session_id:
            self.protocol_error = "ACP update belongs to a different session"
            return
        if self.phase != "prompt":
            return  # session/load replays history; never treat it as this turn's output
        data = update.model_dump(mode="json", by_alias=True, exclude_none=True)
        kind = data.get("sessionUpdate")
        if kind == "agent_message_chunk":
            block = data.get("content", {})
            if block.get("type") == "text":
                text = block.get("text", "")
                self.parts.append(text)
                self.pending.append(text)
                self.pending_size += len(text)
                if self.pending_size >= 4096 or time.monotonic() - self.last_flush >= 0.5:
                    self.flush()
        elif kind in ("tool_call", "tool_call_update"):
            self.flush()
            self.emit("agent.tool.started" if kind == "tool_call" else "agent.tool.updated",
                      tool_call_id=data.get("toolCallId"), title=data.get("title"),
                      status=data.get("status"))
            # ACP v1 has no universal final-message marker. Text before a tool
            # call is progress, not the final result; retain only post-tool text.
            self.parts.clear()
        elif kind == "plan":
            self.flush()
            self.emit("agent.plan.updated", entries=data.get("entries", []))
        # Deliberately omit thoughts, tool arguments and raw tool results.


async def _drain_stderr(stream, client):
    while True:
        data = await stream.read(8192)
        if not data:
            return
        client.emit("agent.log", text=data.decode("utf-8", errors="replace"))


async def _stop_process(proc):
    # POSIX process group can survive the parent. Always clean up the group.
    if os.name == "nt":
        if proc.returncode is None:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                await asyncio.wait_for(killer.wait(), 5)
            except asyncio.TimeoutError:
                killer.kill()
                await killer.wait()
            except ProcessLookupError:
                pass
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        await asyncio.sleep(0.2)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    await asyncio.wait_for(proc.wait(), 5)


async def _request(awaitable, *, should_cancel, deadline, proc, client, conn=None, session_id=None):
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            if should_cancel():
                raise AgentExecutionCancelled("Execution cancelled by user.")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("ACP request exceeded Task timeout.")
            if client.protocol_error:
                raise RuntimeError(client.protocol_error)
            if proc.returncode is not None:
                raise RuntimeError(f"TRAE ACP process exited: {proc.returncode}")
            done, _ = await asyncio.wait({task}, timeout=0.2)
            if done:
                if client.protocol_error:
                    raise RuntimeError(client.protocol_error)
                return task.result()
    except (AgentExecutionCancelled, TimeoutError):
        if conn is not None and session_id is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.cancel(session_id=session_id), 2)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), 2)
        raise
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def run_turn(command, *, workspace, env, prompt, expected_session, interactive,
                   should_cancel, timeout_seconds, on_output):
    """Run one prompt; session/load is required for durable human waits."""
    client = KestraClient(on_output)
    deadline = time.monotonic() + timeout_seconds if timeout_seconds else None
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True})
    if should_cancel():
        raise AgentExecutionCancelled("Execution cancelled by user.")
    proc = await asyncio.create_subprocess_exec(
        *command, cwd=workspace, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=8 * 1024 * 1024, **options)
    stderr_task = asyncio.create_task(_drain_stderr(proc.stderr, client))
    conn = None
    failed = True
    try:
        conn = connect_to_agent(client, proc.stdin, proc.stdout)
        async def request(awaitable, session_id=None, setup=False):
            limit = deadline
            if setup:
                setup_limit = time.monotonic() + 30
                limit = min(limit, setup_limit) if limit is not None else setup_limit
            return await _request(awaitable, should_cancel=should_cancel,
                                  deadline=limit, proc=proc, client=client,
                                  conn=conn, session_id=session_id)
        init = await request(conn.initialize(protocol_version=1,
                                             client_capabilities=ClientCapabilities()), setup=True)
        if init.protocol_version != 1:
            raise RuntimeError("TRAE did not negotiate ACP v1")
        capabilities = init.model_dump(mode="json", by_alias=True).get("agentCapabilities") or {}
        client.emit("agent.acp.initialized", protocol_version=1, capabilities=capabilities)
        if interactive and not capabilities.get("loadSession"):
            raise RuntimeError("TRAE ACP does not advertise loadSession; interactive task cannot be resumed safely.")
        if expected_session:
            client.session_id = validate_session_id(expected_session)
            client.phase = "load"
            await request(conn.load_session(session_id=expected_session, cwd=workspace,
                                            mcp_servers=[]), setup=True)
            client.emit("agent.session.loaded", session_id=expected_session)
        else:
            result = await request(conn.new_session(cwd=workspace, mcp_servers=[]), setup=True)
            client.session_id = validate_session_id(result.session_id)
            client.emit("agent.session.created", session_id=client.session_id)
        client.phase = "prompt"
        result = await request(conn.prompt(session_id=client.session_id,
                                           prompt=[TextContentBlock(text=prompt)]),
                               session_id=client.session_id)
        client.phase = "idle"
        client.flush()
        if client.protocol_error:
            raise RuntimeError(client.protocol_error)
        client.emit("agent.turn.completed", stop_reason=result.stop_reason)
        if result.stop_reason != "end_turn":
            raise RuntimeError(f"ACP prompt stopped without completion: {result.stop_reason}")
        output = "".join(client.parts).strip()
        if not output:
            raise RuntimeError("TRAE ACP returned no final text.")
        failed = False
        return output, client.session_id
    finally:
        # On failure kill first so an unresponsive transport cannot hold the Worker.
        try:
            if failed:
                await _stop_process(proc)
            try:
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(conn.close(), 2)
            finally:
                if not failed:
                    await _stop_process(proc)
        finally:
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task
