"""Run the official ACP client against a deterministic stdio test Agent."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.adapters.agents import get_agent_adapter
from orchestrator.adapters.agents.acp_client import run_turn
from orchestrator.adapters.agents.base import AgentExecutionCancelled
from orchestrator.adapters.agents.trae_acp import TraeAcpAdapter

FAKE_AGENT = r'''
import json
import os
import sys
import subprocess
from pathlib import Path

def send(value):
    print(json.dumps(value), flush=True)

def update(session, text):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": session, "update": {"sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": text}}}})

mode = sys.argv[1]
pending_session = False
for line in sys.stdin:
    r = json.loads(line)
    method = r.get("method")
    p = r.get("params", {})
    if method == "session/cancel":
        Path("cancelled.txt").write_text("cancelled")
        continue
    if "id" not in r:
        continue
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": mode != "unsupported"},
                  "authMethods": []}
    elif method == "session/new":
        pending_session = True
        result = {"sessionId": "session-123"}
    elif method == "session/load":
        if not Path("saved-session.txt").is_file() or p["sessionId"] != "session-123":
            send({"jsonrpc": "2.0", "id": r["id"], "error": {"code": -32602, "message": "missing session"}})
            continue
        update(p["sessionId"], "HISTORICAL TEXT")
        result = {}
    elif method == "session/prompt":
        session = p["sessionId"]
        if mode == "hang":
            Path("started.txt").write_text("started")
            continue
        if mode == "exit":
            sys.exit(3)
        if mode == "wrong-session":
            update("different-session", "wrong")
        if mode.startswith("permission"):
            options = [{"optionId":"always","name":"Always","kind":"allow_always"},
                       {"optionId":"allow","name":"Allow","kind":"allow_once"}]
            if mode == "permission-always":
                options = options[:1]
            elif mode == "permission-no-allow":
                options = [{"optionId":"deny","name":"Reject","kind":"reject_once"}]
            send({"jsonrpc":"2.0","id":987,"method":"session/request_permission","params":{
                "sessionId":"different-session" if mode == "permission-foreign" else session,
                "toolCall":{"toolCallId":"t1","title":"write","status":"pending"},
                "options":options}})
            response = json.loads(sys.stdin.readline())
            Path("permission.json").write_text(json.dumps(response))
        if mode == "stderr":
            print("diagnostic line", file=sys.stderr, flush=True)
        if mode != "empty":
            update(session, "new ")
            update(session, "output")
        if mode == "late-tool":
            send({"jsonrpc":"2.0","method":"session/update","params":{"sessionId":session,"update":{"sessionUpdate":"tool_call_update","toolCallId":"t1","status":"completed"}}})
        result = {"stopReason": "max_tokens" if mode == "tokens" else "end_turn"}
    else:
        send({"jsonrpc": "2.0", "id": r["id"], "error": {"code": -32601, "message": "unknown"}})
        continue
    send({"jsonrpc": "2.0", "id": r["id"], "result": result})
# Persist only when the client closes stdin, like an agent flushing history.
if pending_session:
    Path("saved-session.txt").write_text("session-123")
if mode == "descendant":
    subprocess.Popen([sys.executable, "-c", "import time; from pathlib import Path; time.sleep(3); Path('escaped.txt').write_text('escaped')"])
'''


class AcpTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        self.script = self.workspace / "fake_agent.py"
        self.script.write_text(FAKE_AGENT, encoding="utf-8")
        self.events = []

    async def invoke(self, mode="ok", expected=None, interactive=False, timeout=10,
                     should_cancel=lambda: False, sandbox="read-only", permission_mode="default"):
        return await run_turn([sys.executable, str(self.script), mode],
                              workspace=str(self.workspace), env=os.environ.copy(),
                              prompt="test", expected_session=expected, interactive=interactive,
                              should_cancel=should_cancel, timeout_seconds=timeout,
                              on_output=lambda line: self.events.append(json.loads(line)),
                              sandbox=sandbox, permission_mode=permission_mode)

    async def test_one_turn(self):
        self.assertEqual(await self.invoke(), ("new output", "session-123"))
        self.assertIn("agent.turn.completed", [event["type"] for event in self.events])

    async def test_late_tool_update_preserves_final_text(self):
        self.assertEqual(await self.invoke(mode="late-tool"), ("new output", "session-123"))

    async def test_permission_policy_denies_readonly_default_and_write_default(self):
        for sandbox, mode in (("read-only", "default"),
                              ("read-only", "bypass_permissions"), ("workspace-write", "default")):
            with self.subTest(sandbox=sandbox, mode=mode):
                with self.assertRaisesRegex(RuntimeError, "额外工具授权"):
                    await self.invoke(mode="permission", sandbox=sandbox, permission_mode=mode)
                response = json.loads((self.workspace / "permission.json").read_text())
                self.assertEqual(response["id"], 987)
                self.assertEqual(response["result"]["outcome"]["outcome"], "cancelled")

    async def test_readonly_auto_approval_can_grant_tool_request(self):
        self.assertEqual(await self.invoke(mode="permission", sandbox="read-only",
                                           permission_mode="auto"),
                         ("new output", "session-123"))
        response = json.loads((self.workspace / "permission.json").read_text())
        self.assertEqual(response["result"]["outcome"],
                         {"outcome": "selected", "optionId": "allow"})
        self.assertTrue(any(e["type"] == "agent.permission.granted" for e in self.events))

    async def test_permission_request_granted_with_allow_once_preferred(self):
        for mode in ("auto", "bypass_permissions"):
            with self.subTest(mode=mode):
                self.assertEqual(await self.invoke(mode="permission", sandbox="workspace-write",
                                                   permission_mode=mode),
                                 ("new output", "session-123"))
                response = json.loads((self.workspace / "permission.json").read_text())
                self.assertEqual(response["result"]["outcome"],
                                 {"outcome": "selected", "optionId": "allow"})
        self.assertTrue(any(e["type"] == "agent.permission.granted" for e in self.events))

    async def test_permission_fallback_and_no_allow(self):
        self.assertEqual(await self.invoke(mode="permission-always", sandbox="workspace-write",
                                           permission_mode="bypass_permissions"),
                         ("new output", "session-123"))
        response = json.loads((self.workspace / "permission.json").read_text())
        self.assertEqual(response["result"]["outcome"],
                         {"outcome": "selected", "optionId": "always"})
        with self.assertRaisesRegex(RuntimeError, "额外工具授权"):
            await self.invoke(mode="permission-no-allow", sandbox="workspace-write",
                              permission_mode="bypass_permissions")
        response = json.loads((self.workspace / "permission.json").read_text())
        self.assertEqual(response["result"]["outcome"]["outcome"], "cancelled")

    async def test_permission_foreign_session_is_never_approved(self):
        with self.assertRaisesRegex(RuntimeError, "different or unknown session"):
            await self.invoke(mode="permission-foreign", sandbox="workspace-write",
                              permission_mode="bypass_permissions")
        self.assertFalse(any(e["type"] == "agent.permission.granted" for e in self.events))
        self.assertTrue(any(e["type"] == "agent.permission.denied" for e in self.events))

    async def test_turn_text_budget(self):
        with patch("orchestrator.adapters.agents.acp_client.MAX_TURN_TEXT", 5):
            with self.assertRaisesRegex(RuntimeError, "turn text exceeds"):
                await self.invoke()

    async def test_descendant_cannot_outlive_agent(self):
        self.assertEqual(await self.invoke(mode="descendant"), ("new output", "session-123"))
        await asyncio.sleep(3.2)
        self.assertFalse((self.workspace / "escaped.txt").exists())

    async def test_cross_process_load_and_replay(self):
        _, session = await self.invoke(interactive=True)
        self.events.clear()
        output, restored = await self.invoke(expected=session, interactive=True)
        self.assertEqual((output, restored), ("new output", session))
        self.assertNotIn("HISTORICAL TEXT", json.dumps(self.events))
        self.assertIn("agent.session.loaded", [event["type"] for event in self.events])

    async def test_no_load_capability_fails_before_task(self):
        with self.assertRaisesRegex(RuntimeError, "loadSession"):
            await self.invoke(mode="unsupported", interactive=True)
        self.assertFalse((self.workspace / "saved-session.txt").exists())

    async def test_missing_session_is_not_recreated(self):
        with self.assertRaises(Exception):
            await self.invoke(expected="session-123", interactive=True)
        self.assertFalse((self.workspace / "saved-session.txt").exists())

    async def test_stop_reasons_and_empty_output_fail(self):
        for mode in ("tokens", "empty", "wrong-session", "exit"):
            with self.subTest(mode=mode), self.assertRaises(Exception):
                await self.invoke(mode=mode)

    async def test_timeout_cancels_prompt(self):
        with self.assertRaises(TimeoutError):
            await self.invoke(mode="hang", timeout=2)
        self.assertTrue((self.workspace / "cancelled.txt").exists())

    async def test_cancel_during_prompt(self):
        with self.assertRaises(AgentExecutionCancelled):
            await self.invoke(mode="hang", should_cancel=lambda: (self.workspace / "started.txt").exists())
        self.assertTrue((self.workspace / "cancelled.txt").exists())

    async def test_stderr_does_not_corrupt_result(self):
        self.assertEqual(await self.invoke(mode="stderr"), ("new output", "session-123"))
        self.assertTrue(any("diagnostic line" in event.get("text", "")
                            for event in self.events if event["type"] == "agent.log"))


class AcpAdapterTests(unittest.TestCase):
    def test_registry_defaults_to_acp(self):
        self.assertIsInstance(get_agent_adapter("trae"), TraeAcpAdapter)

    def test_missing_cli_fails_before_transport(self):
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae_acp.shutil.which", return_value=None
        ), patch("orchestrator.adapters.agents.trae_acp.run_turn") as turn:
            with self.assertRaisesRegex(RuntimeError, "找不到 traecli"):
                TraeAcpAdapter().run({"workspace": workspace}, lambda line: None)
            turn.assert_not_called()

    def test_business_turn_and_resume(self):
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae_acp.shutil.which", return_value="traecli"
        ), patch("orchestrator.adapters.agents.trae_acp.run_turn") as turn:
            execution = {"workspace": workspace, "id": 1, "event_token": "test",
                         "task_run_id": 2, "skill_name": "test", "prompt": "test",
                         "interactive": True, "sandbox_mode": "workspace-write",
                         "inputs_path": str(Path(workspace) / ".kestra" / "inputs" / "task-run-2"),
                         "input_manifest_path": str(Path(workspace) / ".kestra" / "inputs" / "task-run-2.manifest.json")}
            turn.return_value = ('收集完成。\nA) 确认\n```json\n{"status":"awaiting_input","message":"confirm"}\n```', "session-123")
            first = TraeAcpAdapter().run(execution, lambda line: None)
            self.assertEqual((first.status, first.protocol), ("awaiting_input", "acp"))
            first_prompt = turn.call_args.kwargs["prompt"]
            first_env = turn.call_args.kwargs["env"]
            self.assertIsNone(turn.call_args.kwargs["expected_session"])
            self.assertIn("acp", turn.call_args.args[0])
            self.assertNotIn("exec", turn.call_args.args[0])
            self.assertNotIn("danger-full-access", turn.call_args.args[0])
            execution["event_token"] = "fresh-token"
            execution["interaction"] = {"session_id": first.session_id, "protocol": first.protocol,
                                        "reply": "approved", "turn": 1}
            turn.return_value = ('{"status":"completed","message":"done"}', "session-123")
            self.assertEqual(TraeAcpAdapter().run(execution, lambda line: None).message, "done")
            self.assertEqual(turn.call_args.kwargs["expected_session"], "session-123")
            resumed_prompt = turn.call_args.kwargs["prompt"]
            resumed_env = turn.call_args.kwargs["env"]
            self.assertIn("approved", resumed_prompt)
            marker = "### 平台执行约束（每轮适用）"
            self.assertEqual(first_prompt.count(marker), 1)
            self.assertEqual(resumed_prompt.count(marker), 1)
            self.assertEqual(first_prompt.split(marker, 1)[1], resumed_prompt.split(marker, 1)[1])
            for instruction in ("step-start", "step-complete", "step-fail", "artifact --path",
                                "log --message", "event_cli.py", "不重复启动或上报已完成阶段",
                                "不是任务成功的必要条件"):
                self.assertIn(instruction, first_prompt)
                self.assertIn(instruction, resumed_prompt)
            self.assertEqual(first_env["KESTRA_LITE_EVENT_TOKEN"], "test")
            self.assertEqual(resumed_env["KESTRA_LITE_EVENT_TOKEN"], "fresh-token")
            self.assertEqual(first_env["KESTRA_INPUTS"], execution["inputs_path"])
            self.assertEqual(resumed_env["KESTRA_INPUTS"], execution["inputs_path"])
            self.assertEqual(first_env["KESTRA_INPUT_MANIFEST"], execution["input_manifest_path"])
            self.assertEqual(resumed_env["KESTRA_INPUT_MANIFEST"], execution["input_manifest_path"])
            self.assertEqual(first_env["KESTRA_LITE_TASK_RUN_ID"], resumed_env["KESTRA_LITE_TASK_RUN_ID"])
            self.assertNotIn("用户任务：", resumed_prompt)
            self.assertNotIn("上游 Task 输出：", resumed_prompt)
            self.assertIn("message 字符串原样封装", turn.call_args.kwargs["prompt"])
            self.assertIn("唯一一个 ```json 围栏", turn.call_args.kwargs["prompt"])
            execution["interaction"].pop("protocol")
            with self.assertRaisesRegex(RuntimeError, "旧 CLI Session"):
                TraeAcpAdapter().run(execution, lambda line: None)

    def test_agent_task_passes_scoped_skill_registry_to_acp(self):
        allowed = [{
            "name": "code-analysis",
            "description": "Analyze the main code path.",
            "path": "/skills/code-analysis/SKILL.md",
            "sha256": "a" * 64,
        }]
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae_acp.shutil.which", return_value="traecli"
        ), patch("orchestrator.adapters.agents.trae_acp.run_turn") as turn:
            execution = {
                "workspace": workspace, "id": 1, "event_token": "test",
                "task_run_id": 2, "task_name": "Agent analysis",
                "task_type": "agent", "skill_name": "Agent Task",
                "allowed_skills": allowed, "prompt": "Analyze this module.",
                "interactive": True, "sandbox_mode": "workspace-write",
            }
            turn.return_value = ('{"status":"completed","message":"done"}', "session-123")
            result = TraeAcpAdapter().run(execution, lambda line: None)
            self.assertEqual(result.message, "done")
            env = turn.call_args.kwargs["env"]
            self.assertEqual(json.loads(env["KESTRA_ALLOWED_SKILLS"]), allowed)
            prompt = turn.call_args.kwargs["prompt"]
            for text in ("code-analysis", "skill-list", "skill-start", "skill-resource",
                         "skill-complete", "skill-fail", "同一个 ACP Session"):
                self.assertIn(text, prompt)
            self.assertNotIn("SKILL.md 的完整内容", prompt)

    def test_adapter_passes_effective_policy_to_transport(self):
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae_acp.shutil.which", return_value="traecli"
        ), patch("orchestrator.adapters.agents.trae_acp.run_turn") as turn:
            for sandbox, requested, effective in (
                ("workspace-write", "bypass_permissions", "bypass_permissions"),
                ("workspace-write", "auto", "auto"),
                ("workspace-write", "default", "default"),
                ("read-only", "bypass_permissions", "default"),
                ("read-only", "auto", "default"),
            ):
                with self.subTest(sandbox=sandbox, requested=requested), patch.dict(
                    os.environ, {"KESTRA_ACP_PERMISSION_MODE": requested}
                ):
                    execution = {"workspace": workspace, "id": 1, "event_token": "test",
                                 "task_run_id": 2, "skill_name": "test", "prompt": "test",
                                 "sandbox_mode": sandbox}
                    turn.return_value = ('{"status":"completed","message":"done"}', "session-123")
                    TraeAcpAdapter().run(execution, lambda line: None)
                    command = turn.call_args.args[0]
                    self.assertEqual(command[command.index("--permission-mode") + 1], effective)
                    self.assertEqual(turn.call_args.kwargs["permission_mode"], effective)
                    self.assertEqual(turn.call_args.kwargs["sandbox"], sandbox)

    def test_noninteractive_requires_completed_envelope(self):
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae_acp.shutil.which", return_value="traecli"
        ), patch("orchestrator.adapters.agents.trae_acp.run_turn") as turn:
            execution = {"workspace": workspace, "id": 1, "event_token": "test",
                         "task_run_id": 2, "skill_name": "test", "prompt": "test"}
            turn.return_value = ('{"status":"completed","message":"done"}', "session-123")
            self.assertEqual(TraeAcpAdapter().run(execution, lambda line: None), "done")
            for raw in ('plain text', '{"status":"failed","message":"cannot write"}',
                        '{"status":"awaiting_input","message":"confirm"}'):
                turn.return_value = (raw, "session-123")
                with self.assertRaisesRegex(RuntimeError, "Invalid structured ACP"):
                    TraeAcpAdapter().run(execution, lambda line: None)

    def test_invalid_business_output_does_not_guess_or_retry(self):
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae_acp.shutil.which", return_value="traecli"
        ), patch("orchestrator.adapters.agents.trae_acp.run_turn") as turn:
            execution = {"workspace": workspace, "id": 1, "event_token": "test",
                         "task_run_id": 2, "skill_name": "test", "prompt": "test",
                         "interactive": True}
            for raw in ('{"status":"in_progress","message":"working"}',
                        'text {"status":"completed","message":"done"}'):
                turn.reset_mock()
                turn.return_value = (raw, "session-123")
                with self.assertRaisesRegex(RuntimeError, "Invalid structured ACP"):
                    TraeAcpAdapter().run(execution, lambda line: None)
                turn.assert_awaited_once()


class AcpLaunchTests(unittest.TestCase):
    def test_permission_policy_and_scratch(self):
        from orchestrator.adapters.agents.acp_launch import build_acp_command
        cmd = build_acp_command("traecli", "workspace-write", "/scratch", "auto")
        self.assertIn("--add-dir", cmd)
        self.assertIn("auto", cmd)
        readonly = build_acp_command("traecli", "read-only", "/scratch", "auto")
        self.assertNotIn("--add-dir", readonly)
        self.assertIn("auto", readonly)
        bypass = build_acp_command("traecli", "workspace-write", "/scratch", "bypass_permissions")
        self.assertIn("bypass_permissions", bypass)
        readonly_bypass = build_acp_command("traecli", "read-only", "/scratch", "bypass_permissions")
        self.assertIn("default", readonly_bypass)
        self.assertNotIn("bypass_permissions", readonly_bypass)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn("bypass_permissions", build_acp_command("traecli", "workspace-write"))
            self.assertIn("default", build_acp_command("traecli", "read-only"))
        with patch.dict(os.environ, {"KESTRA_ACP_PERMISSION_MODE": "default"}):
            self.assertIn("default", build_acp_command("traecli", "workspace-write"))
        with self.assertRaises(ValueError):
            build_acp_command("traecli", "workspace-write", permission_mode="nonsense")


class AcpEventSinkTests(unittest.TestCase):
    def test_flush_order_and_failure(self):
        from orchestrator.adapters.agents.acp_events import EventSink
        lines = []
        with EventSink(lines.append) as sink:
            sink.emit("one")
            sink.emit("two")
        self.assertEqual(lines, ["one", "two"])

        def broken(line):
            raise ValueError("database failure")
        with self.assertRaisesRegex(RuntimeError, "event persistence failed"):
            with EventSink(broken) as sink:
                sink.emit("event")


class AcpCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_status_query_does_not_block_event_loop(self):
        import threading
        from orchestrator.adapters.agents.acp_events import CancelMonitor
        entered, release = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            release.wait(2)
            return True

        with CancelMonitor(blocked) as monitor:
            try:
                for _ in range(50):
                    if entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(entered.is_set())
                self.assertFalse(monitor.check())
                release.set()
                for _ in range(50):
                    if monitor.check():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(monitor.check())
            finally:
                release.set()


    async def test_transient_sqlite_busy_recovers(self):
        import sqlite3
        import threading
        from orchestrator.adapters.agents.acp_events import CancelMonitor
        attempts = []
        ready = threading.Event()

        def query():
            attempts.append(1)
            if len(attempts) < 3:
                raise sqlite3.OperationalError("database is locked")
            ready.set()
            return True

        with CancelMonitor(query, interval=0.01) as monitor:
            for _ in range(100):
                if monitor.check():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(ready.is_set())
            self.assertTrue(monitor.check())
        self.assertEqual(len(attempts), 3)

    async def test_persistent_busy_and_other_errors_are_bounded(self):
        import sqlite3
        from orchestrator.adapters.agents.acp_events import CancelMonitor
        for message, count in (("database is locked", 3), ("no such table", 1)):
            attempts = []

            def query():
                attempts.append(1)
                raise sqlite3.OperationalError(message)

            with CancelMonitor(query, interval=0.01, max_busy_attempts=3) as monitor:
                for _ in range(100):
                    if monitor.error is not None:
                        break
                    await asyncio.sleep(0.01)
                with self.assertRaisesRegex(RuntimeError, "cancellation status query failed"):
                    monitor.check()
            self.assertEqual(len(attempts), count)
