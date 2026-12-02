"""Discover TRAE-compatible Skills and read their optional Kestra Lite phases."""

import json
import re
from pathlib import Path


SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
PHASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
OUTPUT_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.md\Z")
RESERVED_FILE_STEM_RE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])\Z", re.IGNORECASE)


def valid_phase_output_file(value):
    return (
        isinstance(value, str) and OUTPUT_FILE_RE.fullmatch(value) is not None
        and RESERVED_FILE_STEM_RE.fullmatch(value[:-3]) is None
    )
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
    output_names = set()
    for index, raw in enumerate(raw_phases):
        if not isinstance(raw, dict):
            raise ValueError(f"Skill phase #{index + 1} must be an object.")
        phase_id = raw.get("id")
        name = raw.get("name")
        confirm_after = raw.get("confirm_after", False)
        require_report = raw.get("require_report", False)
        output_file = raw.get("output_file")
        confirmation_message = raw.get("confirmation_message", "")
        if not isinstance(phase_id, str) or not PHASE_ID_RE.fullmatch(phase_id):
            raise ValueError(f"Skill phase #{index + 1} has an invalid id.")
        if phase_id in seen:
            raise ValueError(f"Duplicate Skill phase id: {phase_id}")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 160:
            raise ValueError(f"Skill phase '{phase_id}' has an invalid name.")
        if not isinstance(confirm_after, bool):
            raise ValueError(f"Skill phase '{phase_id}' confirm_after must be a boolean.")
        if not isinstance(require_report, bool):
            raise ValueError(f"Skill phase '{phase_id}' require_report must be a boolean.")
        if not isinstance(confirmation_message, str) or len(confirmation_message) > 1000:
            raise ValueError(f"Skill phase '{phase_id}' has an invalid confirmation_message.")
        if "output_file" in raw:
            if not valid_phase_output_file(output_file) or output_file.casefold() in output_names:
                raise ValueError(f"Skill phase '{phase_id}' must use a unique, simple Markdown filename.")
            output_names.add(output_file.casefold())
        seen.add(phase_id)
        phases.append({
            "id": phase_id,
            "name": name.strip(),
            "confirm_after": confirm_after,
            "confirmation_message": confirmation_message.strip(),
            **({"require_report": True} if require_report or output_file else {}),
            **({"output_file": output_file} if output_file else {}),
        })
    if output_names and len(output_names) != len(phases):
        raise ValueError("Every phase must declare output_file when the Worker manages phase files.")
    return phases


def _markdown_headings(lines):
    headings = []
    fence = None
    for index, line in enumerate(lines):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip()):
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        heading = re.match(r"^ {0,3}(#{1,6})[ 	]+(.*)$", line)
        if heading:
            title = re.sub(r"[ 	]+#+[ 	]*$", "", heading[2]).strip()
            headings.append((index, len(heading[1]), title))
        elif index and re.fullmatch(r" {0,3}(=+|-+)[ 	]*", line):
            title = lines[index - 1]
            if title.strip() and not title.lstrip().startswith(("#", ">", "-", "*", "+", "`", "~")):
                headings.append((index - 1, 1 if "=" in line else 2, title.strip()))
    return headings


def parse_skill_phases(markdown):
    """Parse an explicit JSON declaration, or conventional Phase/阶段 headings."""
    lines = markdown.splitlines()
    headings = _markdown_headings(lines)

    def section_body(position):
        line, level, _ = headings[position]
        end = next(
            (next_line for next_line, next_level, _ in headings[position + 1:] if next_level <= level),
            len(lines),
        )
        return "\n".join(lines[line + 1:end])

    for index, (_, level, title) in enumerate(headings):
        if level != 2 or title.casefold() != "kestra lite workflow":
            continue
        code = re.search(
            r"(?ims)^ {0,3}(`{3,}|~{3,})json[ 	]*$\n(.*?)^ {0,3}\1[ 	]*$",
            section_body(index),
        )
        if not code:
            raise ValueError(
                "The 'Kestra Lite Workflow' section must contain a fenced JSON declaration."
            )
        try:
            declaration = json.loads(code.group(2))
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid Kestra Lite Workflow JSON: {error}") from error
        if not isinstance(declaration, dict):
            raise ValueError("Kestra Lite Workflow declaration must be a JSON object.")
        return _normalize_phases(declaration.get("phases"))

    inferred = []
    for index, (_, level, title) in enumerate(headings):
        phase = PHASE_HEADING_RE.match("#" * level + " " + title)
        if not phase:
            continue
        body = section_body(index)
        ordinal = phase[2] or phase[3]
        ordinal_number = {
            "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
            "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
        }.get(ordinal, ordinal)
        inferred.append({
            "id": f"phase-{ordinal_number}",
            "name": phase[4].strip(),
            "confirm_after": bool(CONFIRM_RE.search(body)),
            "confirmation_message": "",
        })
    return _normalize_phases(inferred)


def _skill_roots(workspace, home):
    workspace = Path(workspace).expanduser().resolve()
    return (
        workspace / ".trae" / "skills",
        workspace / ".agents" / "skills",
        workspace / ".trae-cn" / "skills",
        home / ".trae-cn" / "skills",
        home / ".trae" / "skills",
        home / ".agents" / "skills",
    )


def list_skill_names(workspace, home=None):
    home = Path(home or Path.home()).expanduser().resolve()
    names = set()
    for root in _skill_roots(workspace, home):
        try:
            names.update(
                child.name for child in root.iterdir()
                if SKILL_NAME_RE.fullmatch(child.name) and (child / "SKILL.md").is_file()
            )
        except OSError:
            continue
    return sorted(names, key=str.casefold)


def _candidate_skill_files(workspace, skill_name, home):
    seen = set()
    for root in _skill_roots(workspace, home):
        candidate = root / skill_name / "SKILL.md"
        key = str(candidate).casefold()
        if key not in seen:
            seen.add(key)
            yield candidate


def resolve_skill(workspace, skill_name, home=None, *, parse_phases=True):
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
        phases = parse_skill_phases(markdown) if parse_phases else []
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
