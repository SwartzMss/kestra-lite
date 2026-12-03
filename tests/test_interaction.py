"""Business result contract, independent of ACP transport."""
import unittest

from orchestrator.adapters.agents.interaction import SkillTurn, parse_acp_turn, validate_session_id


class InteractionTests(unittest.TestCase):
    def test_completed_and_waiting(self):
        self.assertEqual(parse_acp_turn('{"status":"completed","message":"完成 {id}"}',
                                       "session-1", interactive=False),
                         SkillTurn("completed", "完成 {id}", "session-1"))
        self.assertEqual(parse_acp_turn('{"status":"awaiting_input","message":"确认？"}',
                                       "session-2", interactive=True),
                         SkillTurn("awaiting_input", "确认？", "session-2"))

    def test_rejects_waiting_in_noninteractive_mode(self):
        with self.assertRaisesRegex(RuntimeError, "Non-interactive"):
            parse_acp_turn('{"status":"awaiting_input","message":"confirm"}',
                           "session-1", interactive=False)

    def test_rejects_invalid_or_ambiguous_results(self):
        valid = '{"status":"completed","message":"done"}'
        invalid = [
            '', 'not json', 'prefix ' + valid, valid + ' suffix',
            '```json\n' + valid + '\n```', valid + valid,
            '[' + valid + ']', '{"metadata":' + valid + '}',
            '{"status":"completed"}', '{"status":"completed","message":""}',
            '{"status":"completed","message":"  "}',
            '{"status":"completed","message":1}',
            '{"status":"completed","message":"x","extra":true}',
            '{"status":[],"message":"x"}',
            '{"status":"completed","status":"awaiting_input","message":"x"}',
            '{"status":"completed","message":NaN}',
            '{"status":"unknown","message":"x"}',
            '{"status":"in_progress","message":"working"}',
        ]
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(RuntimeError):
                parse_acp_turn(raw, "session-1", interactive=True)

    def test_reports_agent_failure(self):
        with self.assertRaisesRegex(RuntimeError, "Skill reported failure: cannot write"):
            parse_acp_turn('{"status":"failed","message":"cannot write"}',
                           "session-1", interactive=True)

    def test_session_validation(self):
        for value in (None, "", "../session", "with space", "a" * 201):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_session_id(value)
        self.assertEqual(validate_session_id("session-1"), "session-1")
        with self.assertRaises(ValueError):
            SkillTurn("completed", "done", "session-1", protocol="exec")
