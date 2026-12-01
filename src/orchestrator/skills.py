"""Discover TRAE-compatible Skills and read their optional Kestra Lite phases."""

import json
import re
from pathlib import Path


SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
PHASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
PHASE_HEADING_RE = re.compile(
    r"^(#{2,4})\s*(?:(?:Phase\s*([0-9]+))|(?:阶段\s*([0-9一二三四五六七八九十]+)))"
    r"\s*[-—:：、.]\s*(.+?)\s*$",
    re.IGNORECASE,
)
CONFIRM_RE = re.compile(
    r"<!--\s*kestra-lite:\s*confirm-after\s*-->"
    r"|等待(?:人工|用户)确认"
    r"|(?:人工|用户)确认后(?:再|才)?(?:继续|进入|开始)"
    r"|wait for human approval"
    r"|await(?:ing)? user confirmation",
    re.IGNORECASE,
)


class SkillNotFound(FileNotFoundError):
    """Raised when a named Skill cannot be found in supported discovery roots."""


def _normalize_phases(raw_phases):
    if not isinstance(raw_phases, list) or len(raw_phases) > 20:
        raise ValueError("Kestra Lite Skill phases must be an array with at most 20 entries.")
    phases = []
    seen = set()
    for index, raw in enumerate(raw_phases):
        if not isinstance(raw, dict):
            raise ValueError(f"Skill phase #{index + 1} must be an object.")
        phase_id = raw.get("id")
        name = raw.get("name")
        confirm_after = raw.get("confirm_after", False)
        confirmation_message = raw.get("confirmation_message", "")
        if not isinstance(phase_id, str) or not PHASE_ID_RE.fullmatch(phase_id):
            raise ValueError(f"Skill phase #{index + 1} has an invalid id.")
        if phase_id in seen:
            raise ValueError(f"Duplicate Skill phase id: {phase_id}")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 160:
            raise ValueError(f"Skill phase '{phase_id}' has an invalid name.")
        if not isinstance(confirm_after, bool):
            raise ValueError(f"Skill phase '{phase_id}' confirm_after must be a boolean.")
        if not isinstance(confirmation_message, str) or len(confirmation_message) > 1000:
            raise ValueError(f"Skill phase '{phase_id}' has an invalid confirmation_message.")
        seen.add(phase_id)
        phases.append({
            "id": phase_id,
            "name": name.strip(),
            "confirm_after": confirm_after,
            "confirmation_message": confirmation_message.strip(),
        })
    return phases


def parse_skill_phases(markdown):
    """Parse an explicit JSON declaration, or conventional Phase/阶段 headings."""
    section = re.search(
        r"(?ims)^##\s+Kestra Lite Workflow\s*\n(.*?)(?=^##\s+|\Z)",
        markdown,
    )
    if section:
        fence = re.escape(chr(96) * 3)
        code = re.search(r"(?is)" + fence + r"json\s*(.*?)" + fence, section.group(1))
        if not code:
            raise ValueError(
                "The 'Kestra Lite Workflow' section must contain a fenced JSON declaration."
            )
        try:
            declaration = json.loads(code.group(1))
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid Kestra Lite Workflow JSON: {error}") from error
        if not isinstance(declaration, dict):
            raise ValueError("Kestra Lite Workflow declaration must be a JSON object.")
        return _normalize_phases(declaration.get("phases"))

    lines = markdown.splitlines()
    headings = []
    for index, line in enumerate(lines):
        match = PHASE_HEADING_RE.match(line)
        if match:
            headings.append({
                "line": index,
                "level": len(match.group(1)),
                "ordinal": match.group(2) or match.group(3),
                "name": match.group(4).strip(),
            })
    inferred = []
    for index, heading in enumerate(headings):
        next_line = len(lines)
        for candidate in headings[index + 1:]:
            if candidate["level"] <= heading["level"]:
                next_line = candidate["line"]
                break
        body = "\n".join(lines[heading["line"] + 1:next_line])
        ordinal = heading["ordinal"]
        ordinal_number = {
            "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
            "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
        }.get(ordinal, ordinal)
        inferred.append({
            "id": f"phase-{ordinal_number}",
            "name": heading["name"],
            "confirm_after": bool(CONFIRM_RE.search(body)),
            "confirmation_message": "",
        })
    return _normalize_phases(inferred)


def _candidate_skill_files(workspace, skill_name, home):
    workspace = Path(workspace).expanduser().resolve()
    roots = [
        workspace / ".trae" / "skills",
        workspace / ".agents" / "skills",
        workspace / ".trae-cn" / "skills",
        home / ".trae-cn" / "skills",
        home / ".trae" / "skills",
        home / ".agents" / "skills",
    ]
    seen = set()
    for root in roots:
        candidate = root / skill_name / "SKILL.md"
        key = str(candidate).casefold()
        if key not in seen:
            seen.add(key)
            yield candidate


def resolve_skill(workspace, skill_name, home=None):
    """Resolve a Skill from project or user-level TRAE / Agent Skills directories."""
    if not isinstance(skill_name, str) or not SKILL_NAME_RE.fullmatch(skill_name):
        raise ValueError("Skill name has an invalid format.")
    home = Path(home or Path.home()).expanduser().resolve()
    attempted = []
    for candidate in _candidate_skill_files(workspace, skill_name, home):
        attempted.append(str(candidate))
        try:
            path = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not path.is_file():
            continue
        try:
            markdown = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise ValueError(f"Cannot read Skill file '{path}': {error}") from error
        phases = parse_skill_phases(markdown)
        frontmatter = ""
        if markdown.startswith("---") and markdown.count("---") >= 2:
            frontmatter = markdown.split("---", 2)[1]
        description_match = re.search(r"(?im)^description\s*:\s*(.*?)\s*$", frontmatter)
        return {
            "name": skill_name,
            "path": str(path),
            "description": description_match.group(1).strip() if description_match else "",
            "phases": phases,
        }
    locations = "\n".join(f"- {path}" for path in attempted)
    raise SkillNotFound(f"Skill '{skill_name}' was not found. Checked:\n{locations}")
