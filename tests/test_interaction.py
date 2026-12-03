import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.adapters.agents.interaction import SkillTurn, parse_turn, resume_candidates, resume_command, session_from_event
from orchestrator.adapters.agents.trae import TraeAdapter


class InteractionTests(unittest.TestCase):
    def test_structured_result_and_session_validation(self):
        self.assertEqual(session_from_event('{"type":"thread.started","thread_id":"session-1"}'), "session-1")
        self.assertEqual(session_from_event('{"type":"session.started","session_id":"session-2"}'), "session-2")
        self.assertIsNone(session_from_event('{"type":"turn.completed"}'))
        self.assertIsNone(session_from_event("plain log"))
        self.assertEqual(parse_turn('{"status":"awaiting_input","message":"confirm"}', "session-1"),
                         SkillTurn("awaiting_input", "confirm", "session-1"))
        for raw, sid in [('not json', "session-1"), ('{"status":"unknown","message":"x"}', "session-1"),
                         ('{"status":"completed","message":"x"}', None),
                         ('{"status":"failed","message":"failed"}', "session-1")]:
            with self.subTest(raw=raw, sid=sid), self.assertRaises((ValueError, RuntimeError)):
                parse_turn(raw, sid)

    def test_parse_turn_extracts_json_fence_after_prose(self):
        raw = """资料收集摘要：已经扫描模块接口并整理出待确认项。
```json
{"status":"awaiting_input","message":"请确认收集结果"}
```
"""
        self.assertEqual(parse_turn(raw, "session-1"),
                         SkillTurn("awaiting_input", "请确认收集结果", "session-1"))

    def test_parse_turn_extracts_plain_fence_and_tolerates_prose_braces(self):
        raw = """已分析 {module} 模块，字段说明见下文。
```
{"status":"completed","message":"完成，保留 {request_id} 原样"}
```
"""
        self.assertEqual(parse_turn(raw, "session-1"),
                         SkillTurn("completed", "完成，保留 {request_id} 原样", "session-1"))

    def test_parse_turn_accepts_json_embedded_in_prose(self):
        raw = '收集已完成，下面是本轮状态： {"status":"awaiting_input","message":"请确认 {A, B}"}'
        self.assertEqual(parse_turn(raw, "session-1"),
                         SkillTurn("awaiting_input", "请确认 {A, B}", "session-1"))

    def test_parse_turn_ignores_json_quoted_in_prose(self):
        raw = '说明：“{"status":"completed","message":"example"}”。\\n实际状态： {"status":"awaiting_input","message":"confirm"}'
        self.assertEqual(parse_turn(raw, "session-1"),
                         SkillTurn("awaiting_input", "confirm", "session-1"))

    def test_parse_turn_rejects_multiple_status_objects(self):
        raw = """示例：
```json
{"status":"completed","message":"example"}
```
实际结果：
```json
{"status":"awaiting_input","message":"confirm"}
```
"""
        with self.assertRaisesRegex(RuntimeError, "multiple structured"):
            parse_turn(raw, "session-1")

    def test_parse_turn_rejects_partial_extra_and_duplicate_fields(self):
        invalid = [
            '{"status":"completed"}',
            '{"status":"unknown","message":"x"}',
            '{"status":"completed","message":"x","extra":true}',
            '{"status":[],"message":"x"}',
            '{"status":"completed","status":"awaiting_input","message":"x"}',
            '{"status":"completed","message":"x","nested":{"key":NaN}}',
        ]
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(RuntimeError):
                parse_turn(raw, "session-1")

    def test_parse_turn_ignores_quoted_json_example(self):
        raw = '说明："{"status":"completed","message":"example"}"。\n实际状态： {"status":"awaiting_input","message":"confirm"}'
        self.assertEqual(parse_turn(raw, "session-1"),
                         SkillTurn("awaiting_input", "confirm", "session-1"))

    def test_resume_syntax_requires_explicit_help_support(self):
        self.assertEqual(resume_candidates("Commands:\n  resume   Resume a session", ""), ["subcommand"])
        self.assertEqual(resume_candidates("Options:\n  --resume <SESSION_ID>", ""), ["exec-option"])
        self.assertEqual(resume_candidates("--json", "Options:\n  --resume[=SESSION_ID]"), ["global-option"])
        self.assertEqual(resume_candidates("--json", "Commands:\n  resume   Resume a session"), [])
        self.assertEqual(resume_command("subcommand", "session-1"), ["exec", "resume", "session-1"])
        self.assertEqual(resume_command("exec-option", "session-1"), ["exec", "--resume=session-1"])
        self.assertEqual(resume_command("global-option", "session-1"), ["--resume=session-1", "exec"])

    def test_preflight_checks_global_position_and_rejects_unavailable_resume(self):
        schema_help = "--json\n--output-schema <FILE>"
        def run_help(command, **kwargs):
            if command == ["traecli", "--help"]:
                return SimpleNamespace(returncode=0, stdout="  --resume[=SESSION_ID]", stderr="")
            if command == ["traecli", "exec", "--help"]:
                return SimpleNamespace(returncode=0, stdout=schema_help, stderr="")
            self.assertEqual(command, ["traecli", "--resume=kestra-help-probe", "exec", "--help"])
            return SimpleNamespace(returncode=0, stdout=schema_help, stderr="")
        with patch("orchestrator.adapters.agents.trae.subprocess.run", side_effect=run_help):
            self.assertEqual(TraeAdapter._preflight("traecli", lambda line: None), "global-option")
        logs = []
        with patch("orchestrator.adapters.agents.trae.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout=schema_help, stderr="")):
            with self.assertRaisesRegex(RuntimeError, "首轮"):
                TraeAdapter._preflight("traecli", logs.append)
        self.assertTrue(any("exec --help" in line for line in logs))

    def test_interactive_adapter_checks_capability_before_first_process(self):
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae.shutil.which", return_value="traecli"
        ), patch("orchestrator.adapters.agents.trae.subprocess.run",
                 return_value=SimpleNamespace(returncode=0, stdout="--json\n--output-schema", stderr="")
        ), patch("orchestrator.adapters.agents.trae.subprocess.Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "首轮"):
                TraeAdapter().run({"workspace": workspace, "skill_name": "test", "prompt": "work",
                                   "interactive": True}, lambda line: None)
            popen.assert_not_called()

    def test_adapter_invokes_structured_first_and_resumed_turn(self):
        class Stdin(io.StringIO):
            def close(self):
                self.sent = self.getvalue()
                super().close()

        class Process:
            pid = 12345
            def __init__(self):
                self.stdin = Stdin()
                self.stdout = io.StringIO('{"type":"thread.started","thread_id":"session-1"}\n')
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def poll(self):
                return 0
            def wait(self, timeout=None):
                return 0

        calls = []
        statuses = iter(["awaiting_input", "in_progress", "completed", "in_progress", "in_progress"])
        def popen(command, **kwargs):
            schema = json.loads(Path(command[command.index("--output-schema") + 1]).read_text(encoding="utf-8"))
            self.assertIn("awaiting_input", schema["properties"]["status"]["enum"])
            resumed = "--resume=session-1" in command
            output = {"status": next(statuses),
                      "message": "done" if resumed else "question"}
            Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps(output), encoding="utf-8")
            process = Process()
            calls.append((command, process))
            return process

        with tempfile.TemporaryDirectory() as workspace, (
            patch("orchestrator.adapters.agents.trae.shutil.which", return_value="traecli")
        ), patch("orchestrator.adapters.agents.trae.subprocess.Popen", side_effect=popen), patch(
            "orchestrator.adapters.agents.trae.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout="Options:\n  --resume <SESSION_ID>\n  --json\n  --output-schema <FILE>", stderr="")
        ):
            execution = {"id": 1, "event_token": "token", "task_run_id": 2, "workspace": workspace,
                         "skill_name": "test", "prompt": "work", "interactive": True}
            first = TraeAdapter().run(execution, lambda line: None)
            self.assertEqual(first.status, "awaiting_input")
            self.assertIn("本轮最终回复必须且只能是一个 JSON 对象", calls[0][1].stdin.sent)
            self.assertIn("不要输出 JSON 之外的文字", calls[0][1].stdin.sent)
            self.assertIn("不要使用 Markdown 代码围栏", calls[0][1].stdin.sent)
            execution["interaction"] = {"session_id": first.session_id, "turn": 1, "reply": "yes"}
            logs = []
            second = TraeAdapter().run(execution, logs.append)
            self.assertTrue(any("在原会话中续跑一次" in line for line in logs))
            self.assertIn("--resume=session-1", calls[2][0])
            self.assertIn("平台续跑提示", calls[2][1].stdin.sent)
            self.assertNotIn("真实回复", calls[2][1].stdin.sent)
            with self.assertRaisesRegex(RuntimeError, "第 2 轮续跑后仍返回 in_progress"):
                TraeAdapter().run(execution, logs.append)
            self.assertEqual(len(calls), 5)
        self.assertEqual(second, SkillTurn("completed", "done", "session-1"))
        self.assertNotIn("--resume=session-1", calls[0][0])
        self.assertIn("--resume=session-1", calls[1][0])
        self.assertIn("yes", calls[1][1].stdin.sent)

    def test_progress_continuation_respects_timeout_and_cancel(self):
        from orchestrator.adapters.agents.base import AgentExecutionCancelled

        progress = ('{"status":"in_progress","message":"working"}', "session-1")
        with tempfile.TemporaryDirectory() as workspace, patch(
            "orchestrator.adapters.agents.trae.shutil.which", return_value="traecli"
        ), patch.object(TraeAdapter, "_preflight", return_value="exec-option"):
            for cancelled, error in [(True, AgentExecutionCancelled), (False, TimeoutError)]:
                with self.subTest(cancelled=cancelled), patch.object(
                    TraeAdapter, "_run_cli", return_value=progress
                ) as invoke, patch("orchestrator.adapters.agents.trae.time.monotonic", side_effect=[10, 15]):
                    execution = {"workspace": workspace, "skill_name": "test", "prompt": "work",
                                 "interactive": True, "timeout_seconds": 5, "should_cancel": lambda: cancelled}
                    with self.assertRaises(error):
                        TraeAdapter().run(execution, lambda line: None)
                    invoke.assert_called_once()
