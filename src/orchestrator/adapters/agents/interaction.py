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
    protocol: str | None = None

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


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _skip_quoted_string(raw, start, decoder):
    opening = raw[start]
    closing = {"“": "”", "‘": "’", "「": "」", "『": "』"}.get(opening, opening)

    # A prose quote may wrap a literal JSON object, whose own keys also use double quotes.
    if opening == '"' and start + 1 < len(raw) and raw[start + 1] in "{[":
        try:
            _, end = decoder.raw_decode(raw, start + 1)
        except (TypeError, ValueError):
            pass
        else:
            if end < len(raw) and raw[end] == closing:
                return end + 1

    index = start + 1
    while index < len(raw):
        if opening == '"' and raw[index] == "\\":
            index += 2
        elif raw.startswith(closing, index):
            return index + len(closing)
        else:
            index += 1
    return len(raw)


def _skip_invalid_container(raw, start):
    """Skip a malformed object/array as a unit, including any nested examples."""
    stack = []
    index = start
    while index < len(raw):
        char = raw[index]
        if char == '"':
            index += 1
            while index < len(raw) and raw[index] != '"':
                index += 2 if raw[index] == "\\" else 1
        elif char in "{[":
            stack.append("}" if char == "{" else "]")
        elif char in "}]":
            if char != stack.pop():
                raise RuntimeError("TRAE CLI returned mismatched JSON delimiters.")
            if not stack:
                return index + 1
        index += 1
    raise RuntimeError("TRAE CLI returned an unclosed JSON container.")


def _extract_json(raw):
    """Extract exactly one status envelope from strict JSON or mixed prose/Markdown output."""
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimeError("TRAE CLI returned an empty structured Skill output.")

    decoder = json.JSONDecoder(
        object_pairs_hook=_unique_object,
        parse_constant=_reject_json_constant,
    )
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_json_constant,
        )
    except (TypeError, ValueError):
        value = None
    if isinstance(value, dict):
        return value

    candidates = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char in '"“‘「『':
            # Do not mistake a JSON example quoted inside prose for the actual response.
            index = _skip_quoted_string(raw, index, decoder)
            continue
        if char not in "{[":
            index += 1
            continue
        try:
            candidate, end = decoder.raw_decode(raw, index)
        except (TypeError, ValueError):
            index = _skip_invalid_container(raw, index)
            continue
        if isinstance(candidate, dict) and ({"status", "message"} & candidate.keys()):
            candidates.append(candidate)
        # Skip nested objects and braces inside message strings; only inspect sibling values.
        index = end

    if len(candidates) > 1:
        raise RuntimeError("TRAE CLI returned multiple structured Skill outputs; refusing ambiguous status.")
    if not candidates:
        raise RuntimeError("TRAE CLI returned invalid structured Skill output.")
    return candidates[0]


class ProgressOnlyTurn(RuntimeError):
    """A progress message was returned in place of the final Skill result."""


def parse_turn(raw, session_id):
    value = _extract_json(raw)
    if (not isinstance(value, dict) or set(value) != {"status", "message"}
            or not isinstance(value["status"], str)
            or not isinstance(value["message"], str) or not value["message"].strip()):
        raise RuntimeError("Invalid structured Skill output.")
    if value["status"] == "in_progress":
        raise ProgressOnlyTurn('最终回复包含进度状态 "in_progress"。')
    if value["status"] not in TURN_SCHEMA["properties"]["status"]["enum"]:
        raise RuntimeError(f"Skill 最终回复包含未知状态 {value['status'][:100]!r}。")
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


def parse_acp_turn(raw, session_id, *, interactive):
    """Strict business envelope for every ACP task; no prose inference."""
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object,
                           parse_constant=_reject_json_constant)
    except (TypeError, ValueError) as error:
        raise RuntimeError("Expected one JSON result object.") from error
    if not isinstance(value, dict):
        raise RuntimeError("Expected one JSON result object.")
    result = parse_turn(json.dumps(value, ensure_ascii=False), session_id)
    if not interactive and result.status != "completed":
        raise RuntimeError("Non-interactive Skill cannot await human input.")
    return result
