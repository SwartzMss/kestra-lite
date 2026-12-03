"""Strict business result contract for ACP Skill turns."""
import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SkillTurn:
    status: str
    message: str
    session_id: str
    protocol: str = "acp"

    def __post_init__(self):
        validate_session_id(self.session_id)
        if self.status not in ("completed", "awaiting_input"):
            raise ValueError("Invalid Skill turn status.")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("Empty Skill turn message.")
        if self.protocol != "acp":
            raise ValueError("Unsupported Skill session protocol.")


def validate_session_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", value):
        raise ValueError("ACP session ID missing or invalid.")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


_FENCE_LINE = re.compile(r"(?m)^[ \t]*(?:`{3,}|~{3,})[^\r\n]*")
_JSON_OPEN = re.compile(r'\{\s*(?:"|\})')


def _load_result(raw):
    if not isinstance(raw, str):
        raise RuntimeError("Expected one JSON result object.")
    def decode(text):
        return json.loads(text, object_pairs_hook=_unique_object,
                          parse_constant=_reject_json_constant)
    try:
        return decode(raw)
    except (ValueError, RecursionError):
        pass
    # Exactly one explicit Markdown JSON fence, closed at the end of the reply.
    # A second fence or JSON-looking object in the prefix is ambiguous; reject
    # rather than infer which result the model intended.
    markers = list(_FENCE_LINE.finditer(raw))
    if len(markers) != 2:
        raise RuntimeError("Expected one JSON result object.")
    opening, closing = markers
    prefix = raw[:opening.start()]
    if (opening.group().strip() != "```json"
            or closing.group().strip() != "```"
            or raw[closing.end():].strip()
            or _JSON_OPEN.search(prefix)):
        raise RuntimeError("Expected one JSON result object.")
    try:
        return decode(raw[opening.end():closing.start()])
    except (ValueError, RecursionError) as error:
        raise RuntimeError("Expected one JSON result object.") from error


def parse_acp_turn(raw, session_id, *, interactive):
    """Accept a bare JSON object or a sole terminal json fence after prose."""
    value = _load_result(raw)
    if (not isinstance(value, dict) or set(value) != {"status", "message"}
            or not isinstance(value["status"], str)
            or not isinstance(value["message"], str) or not value["message"].strip()):
        raise RuntimeError("Invalid structured Skill output.")
    status = value["status"]
    if status == "failed":
        raise RuntimeError("Skill reported failure: " + value["message"][:4000])
    if status not in ("completed", "awaiting_input"):
        raise RuntimeError(f"Skill returned invalid final status {status[:100]!r}.")
    if status == "awaiting_input" and not interactive:
        raise RuntimeError("Non-interactive Skill cannot await human input.")
    return SkillTurn(status, value["message"], session_id)
