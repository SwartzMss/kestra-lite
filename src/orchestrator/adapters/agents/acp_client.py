"""ACP v1 session transport, independent of Workflow scheduling."""
import asyncio
import contextlib
import json
import time

from acp import Client, connect_to_agent
from acp.schema import AllowedOutcome, ClientCapabilities, DeniedOutcome, RequestPermissionResponse, TextContentBlock

from orchestrator.adapters.agents.base import AgentExecutionCancelled
from orchestrator.adapters.agents.acp_process import AgentProcess
from orchestrator.adapters.agents.acp_launch import allows_tool_approval
from orchestrator.adapters.agents.interaction import validate_session_id


MAX_TURN_TEXT = 2 * 1024 * 1024  # characters, includes intermediate messages


class KestraClient(Client):
    def __init__(self, on_output, *, sandbox="read-only", permission_mode="default"):
        self.auto_approve = allows_tool_approval(sandbox, permission_mode)
        self.on_output = on_output
        self.session_id = None
        self.phase = "setup"
        self.parts = []
        self.text_size = 0
        self.final_start = 0
        self.permission_denied = False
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
        # Business approval is independent of tool approval. Grant only for
        # the current prompt and a workspace-write auto/bypass policy.
        reason = "policy"
        if self.session_id is None or session_id != self.session_id:
            self.protocol_error = "ACP permission request belongs to a different or unknown session"
            reason = "session"
        elif self.phase != "prompt":
            reason = "phase"
        elif self.auto_approve:
            reason = "no_allow_option"
            for preferred in ("allow_once", "allow_always"):
                option = next((o for o in options if o.kind == preferred), None)
                if option is not None:
                    self.emit("agent.permission.granted", session_id=session_id,
                              option_id=option.option_id, kind_selected=preferred)
                    return RequestPermissionResponse(
                        outcome=AllowedOutcome(outcome="selected", option_id=option.option_id))
        self.permission_denied = True
        self.emit("agent.permission.denied", session_id=session_id, reason=reason)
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
                if not text:
                    return
                self.text_size += len(text)
                if self.text_size > MAX_TURN_TEXT:
                    self.protocol_error = "ACP turn text exceeds 2 Mi characters; use file artifacts."
                    return
                self.parts.append(text)
                self.pending.append(text)
                self.pending_size += len(text)
                if self.pending_size >= 4096 or time.monotonic() - self.last_flush >= 0.5:
                    self.flush()
        elif kind in ("tool_call", "tool_call_update"):
            self.flush()
            self.emit("agent.tool.started" if kind == "tool_call" else "agent.tool.updated",
                      tool_call_id=str(data.get("toolCallId") or "")[:500],
                      title=str(data.get("title") or "")[:500],
                      status=data.get("status"))
            # Keep the transcript. A new tool call (not a late status update)
            # is a candidate boundary for the final result.
            if kind == "tool_call":
                self.final_start = len(self.parts)
        elif kind == "plan":
            self.flush()
            self.emit("agent.plan.updated", entries=[
                {**entry, "content": str(entry.get("content", ""))[:500]}
                for entry in data.get("entries", [])[:20]])
        # Deliberately omit thoughts, tool arguments and raw tool results.


async def _drain_stderr(stream, client):
    while True:
        data = await stream.read(8192)
        if not data:
            return
        client.emit("agent.log", text=data.decode("utf-8", errors="replace"))


async def _request(awaitable, *, should_cancel, deadline, proc, client, stderr_task, conn=None, session_id=None):
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            if should_cancel():
                raise AgentExecutionCancelled("Execution cancelled by user.")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("ACP request exceeded Task timeout.")
            if client.protocol_error:
                raise RuntimeError(client.protocol_error)
            if stderr_task.done():
                stderr_task.result()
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
                   should_cancel, timeout_seconds, on_output,
                   sandbox="read-only", permission_mode="default", embedded_sources_only=False):
    """Run one prompt; session/load is required for durable human waits."""
    client = KestraClient(on_output, sandbox=sandbox, permission_mode=permission_mode)
    deadline = time.monotonic() + timeout_seconds if timeout_seconds else None
    if should_cancel():
        raise AgentExecutionCancelled("Execution cancelled by user.")
    owner = await AgentProcess.start(command, cwd=workspace, env=env)
    proc = owner.proc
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
                                  deadline=limit, proc=proc, client=client, stderr_task=stderr_task,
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
            session_options = {}
            if embedded_sources_only:
                metadata = capabilities.get("_meta") or {}
                trae = metadata.get("trae")
                options = trae.get("options") if isinstance(trae, dict) else None
                if isinstance(options, dict):
                    session_options = {name: [] for name in ("skills", "mcpServers") if name in options}
            result = await request(
                conn.new_session(cwd=workspace, mcp_servers=[], **session_options), setup=True,
            )
            client.session_id = validate_session_id(result.session_id)
            client.emit("agent.session.created", session_id=client.session_id)
        client.phase = "prompt"
        result = await request(conn.prompt(session_id=client.session_id,
                                           prompt=[TextContentBlock(text=prompt)]),
                               session_id=client.session_id)
        client.phase = "idle"
        client.flush()
        if should_cancel():
            raise AgentExecutionCancelled("Execution cancelled by user.")
        if client.protocol_error:
            raise RuntimeError(client.protocol_error)
        client.emit("agent.turn.completed", stop_reason=result.stop_reason)
        if client.permission_denied:
            # TRAE may report a denied tool-permission request as "cancelled".
            # Surface the actionable cause before interpreting the stop reason.
            if embedded_sources_only:
                raise RuntimeError("TRAE 在只读审查中尝试调用额外工具，审查已停止。请重新发起审查；如果再次发生，请切换审查模型。")
            raise RuntimeError("TRAE ACP 请求了额外工具授权，平台已拒绝；请检查权限与工作区配置。")
        if result.stop_reason != "end_turn":
            raise RuntimeError(f"ACP prompt stopped without completion: {result.stop_reason}")
        output = "".join(client.parts[client.final_start:]).strip()
        if not output:
            raise RuntimeError("TRAE ACP returned no final text.")
        failed = False
        return output, client.session_id
    finally:
        try:
            if failed:
                await owner.stop()
            else:
                # Close the protocol input and wait for normal process exit.
                # Do not report a successful turn if persistence may be incomplete.
                await owner.stop(graceful=True)
        finally:
            try:
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(conn.close(), 2)
            finally:
                stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stderr_task
