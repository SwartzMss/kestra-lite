"""Experimental structured Skill turns; CLI session transport must be verified locally."""
import json
import re
from dataclasses import dataclass

TURN_SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string", "enum": ["completed", "awaiting_input", "failed"]},
                   "message": {"type": "string"}},
    "required": ["status", "message"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class SkillTurn:
    status: str
    message: str
    session_id: str

    def __post_init__(self):
        validate_session_id(self.session_id)
        if self.status not in ("completed", "awaiting_input"):
            raise ValueError("Invalid Skill turn status.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Empty Skill turn message.")


def validate_session_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", value):
        raise ValueError("TRAE CLI session ID missing or invalid.")
    return value


def session_from_event(line):
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    if event.get("type") == "thread.started":
        return validate_session_id(event["thread_id"]) if "thread_id" in event else None
    if event.get("type") == "session.started":
        return validate_session_id(event["session_id"]) if "session_id" in event else None
    return None


def parse_turn(raw, session_id):
    try:
        value = json.loads(raw)
    except ValueError as error:
        raise RuntimeError("TRAE CLI returned invalid structured Skill output.") from error
    if (not isinstance(value, dict) or set(value) != {"status", "message"}
            or not isinstance(value["message"], str) or not value["message"].strip()):
        raise RuntimeError("Invalid structured Skill output.")
    if value["status"] == "failed":
        raise RuntimeError("Skill reported failure: " + value["message"][:4000])
    return SkillTurn(value["status"], value["message"], session_id)


def resume_candidates(exec_help, global_help):
    """Return only syntaxes advertised by the installed CLI; help is not proof of resume semantics."""
    option = r"(?m)^\s*(?:-[A-Za-z],\s*)?--resume(?:[\s=\[]|$)"
    modes = []
    if re.search(r"(?m)^\s+resume\s{2,}\S", exec_help):
        modes.append("subcommand")
    if re.search(option, exec_help):
        modes.append("exec-option")
    if re.search(option, global_help):
        modes.append("global-option")
    return modes


def resume_command(mode, session_id):
    validate_session_id(session_id)
    if mode == "subcommand":
        return ["exec", "resume", session_id]
    if mode == "exec-option":
        return ["exec", "--resume=" + session_id]
    if mode == "global-option":
        return ["--resume=" + session_id, "exec"]
    raise ValueError("Unsupported resume mode.")


def has_exec_schema(help_text):
    return "--output-schema" in help_text and "--json" in help_text
