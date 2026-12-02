"""Discover TRAE-compatible Skills without interpreting their business instructions."""

import re
from pathlib import Path


SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
class SkillNotFound(FileNotFoundError):
    """Raised when a named Skill cannot be found in supported discovery roots."""


def _skill_roots(home):
    home = Path(home or Path.home()).expanduser().resolve()
    return (
        home / ".trae-cn" / "skills",
        home / ".trae" / "skills",
        home / ".agents" / "skills",
    )


def list_skill_names(*, home=None):
    names = set()
    for root in _skill_roots(home):
        try:
            names.update(
                child.name for child in root.iterdir()
                if SKILL_NAME_RE.fullmatch(child.name) and (child / "SKILL.md").is_file()
            )
        except OSError:
            continue
    return sorted(names, key=str.casefold)


def resolve_skill(skill_name, *, home=None):
    """Resolve a Skill from user-level TRAE / Agent Skills directories."""
    if not isinstance(skill_name, str) or not SKILL_NAME_RE.fullmatch(skill_name):
        raise ValueError("Skill name has an invalid format.")
    attempted = []
    for root in _skill_roots(home):
        candidate = root / skill_name / "SKILL.md"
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
            raise ValueError(f"无法读取 Skill {skill_name} 的 SKILL.md。") from error
        frontmatter = ""
        if markdown.startswith("---") and markdown.count("---") >= 2:
            frontmatter = markdown.split("---", 2)[1]
        description_match = re.search(r"(?im)^description\s*:\s*(.*?)\s*$", frontmatter)
        return {
            "name": skill_name,
            "path": str(path),
            "description": description_match.group(1).strip() if description_match else "",
        }
    locations = "\n".join(f"- {path}" for path in attempted)
    raise SkillNotFound(f"Skill '{skill_name}' was not found. Checked:\n{locations}")
