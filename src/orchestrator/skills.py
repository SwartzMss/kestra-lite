"""Discover TRAE-compatible Skills and parse optional Kestra Lite I/O contracts."""

import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

import yaml

from orchestrator.output_files import is_windows_reserved_component


SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
CONTRACT_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,79}\Z")
FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)


class SkillNotFound(FileNotFoundError):
    """Raised when a named Skill cannot be found in supported discovery roots."""


def _skill_roots(home):
    home = Path(home or Path.home()).expanduser().resolve()
    return (
        home / ".trae-cn" / "skills",
        home / ".trae" / "skills",
        home / ".agents" / "skills",
    )


def _parse_frontmatter(markdown, skill_name):
    markdown = markdown.removeprefix("\ufeff")
    match = FRONTMATTER_RE.match(markdown)
    if not match:
        opening = re.match(r"\A---[ \t]*\r?\n", markdown)
        if opening:
            header = markdown[opening.end():].splitlines()[:64]
            if any(re.match(r"^(?:name|description|metadata):(?:[ \t]|$)", line) for line in header):
                raise ValueError(
                    f"Skill '{skill_name}' 的 SKILL.md Frontmatter 缺少结束分隔符。"
                )
        return {}
    try:
        value = yaml.safe_load(match.group(1))
    except yaml.YAMLError as error:
        raise ValueError(f"Skill '{skill_name}' 的 SKILL.md Frontmatter YAML 格式无效。") from error
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Skill '{skill_name}' 的 SKILL.md Frontmatter 必须是对象。")
    return value


def _contract_name(value, skill_name, kind):
    if not isinstance(value, str) or not CONTRACT_NAME_RE.fullmatch(value.strip()):
        raise ValueError(
            f"Skill '{skill_name}' 的 {kind} name 必须以字母开头，且仅包含字母、数字、点、下划线和连字符。"
        )
    name = value.strip()
    if name.endswith(".") or is_windows_reserved_component(name):
        raise ValueError(
            f"Skill '{skill_name}' 的 {kind} name 不能以点结尾或使用 Windows 保留设备名。"
        )
    return name


def _contract_path(value, skill_name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Skill '{skill_name}' 的 output path 必须是非空工作区相对路径。")
    path = value.strip().replace("\\", "/")
    parts = path.split("/")
    if (
        len(path) > 512
        or path.startswith("/")
        or PureWindowsPath(path).drive
        or ":" in path
        or "\x00" in path
        or any(part in {"", ".", ".."} for part in parts)
        or any(char in path for char in "*?[]")
        or any(
            part.endswith((" ", "."))
            or any(ord(char) < 32 or char in '<>"|' for char in part)
            or is_windows_reserved_component(part)
            for part in parts
        )
        or parts[0].casefold() == ".kestra"
    ):
        raise ValueError(
            f"Skill '{skill_name}' 的 output path 必须是安全的 Workspace 相对文件路径，不能使用绝对路径、通配符或 .kestra 目录。"
        )
    return PurePosixPath(*parts).as_posix()


def _parse_contract_items(items, skill_name, kind):
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError(f"Skill '{skill_name}' 的 kestra_lite.{kind} 必须是列表。")
    result = []
    names = set()
    output_paths = set()
    allowed = {"name", "required"} if kind == "inputs" else {"name", "path"}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"Skill '{skill_name}' 的 {kind}[{index}] 必须是对象。")
        unknown = set(item) - allowed
        if unknown:
            raise ValueError(
                f"Skill '{skill_name}' 的 {kind}[{index}] 包含不支持的字段：{', '.join(sorted(unknown))}"
            )
        name = _contract_name(item.get("name"), skill_name, kind)
        name_key = name.casefold() if kind == "inputs" else name
        if name_key in names:
            raise ValueError(f"Skill '{skill_name}' 的 {kind} 存在重复名称：{name}")
        names.add(name_key)
        if kind == "inputs":
            required = item.get("required", True)
            if not isinstance(required, bool):
                raise ValueError(f"Skill '{skill_name}' 的 input '{name}' required 必须是布尔值。")
            result.append({"name": name, "required": required})
        else:
            path = _contract_path(item.get("path"), skill_name)
            parts = tuple(part.casefold() for part in PurePosixPath(path).parts)
            if any(
                parts[:len(existing)] == existing or existing[:len(parts)] == parts
                for existing in output_paths
            ):
                raise ValueError(
                    f"Skill '{skill_name}' 的 outputs 路径冲突或存在父子路径重叠：{path}"
                )
            output_paths.add(parts)
            result.append({"name": name, "path": path})
    return result


def parse_skill_contract(markdown, skill_name):
    """Parse the optional metadata.kestra_lite input/output contract."""
    frontmatter = _parse_frontmatter(markdown, skill_name)
    metadata = frontmatter.get("metadata", {})
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError(f"Skill '{skill_name}' 的 metadata 必须是对象。")
    contract = metadata.get("kestra_lite", {})
    if contract is None:
        contract = {}
    if not isinstance(contract, dict):
        raise ValueError(f"Skill '{skill_name}' 的 metadata.kestra_lite 必须是对象。")
    unknown = set(contract) - {"inputs", "outputs"}
    if unknown:
        raise ValueError(
            f"Skill '{skill_name}' 的 metadata.kestra_lite 包含不支持的字段：{', '.join(sorted(unknown))}"
        )
    return {
        "inputs": _parse_contract_items(contract.get("inputs"), skill_name, "inputs"),
        "outputs": _parse_contract_items(contract.get("outputs"), skill_name, "outputs"),
    }


def list_skill_names(*, home=None):
    names = set()
    for root in _skill_roots(home):
        try:
            names.update(
                child.name for child in root.iterdir()
                if (
                    SKILL_NAME_RE.fullmatch(child.name)
                    and (child / "SKILL.md").is_file()
                    and not (child / "SKILL.md").is_symlink()
                )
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
        # A Skill's entry document must be a regular file in its own directory.
        # The Skill directory itself may be a deliberate user-level symlink; it is
        # resolved below and its contents are snapshotted into the Execution Workspace.
        if candidate.is_symlink():
            raise ValueError(f"Skill '{skill_name}' SKILL.md cannot be a symbolic link.")
        try:
            skill_root = candidate.parent.resolve(strict=True)
            path = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not path.is_file():
            continue
        if path.parent != skill_root:
            raise ValueError(f"Skill '{skill_name}' SKILL.md must be inside its Skill directory.")
        try:
            markdown = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as error:
            raise ValueError(f"无法读取 Skill {skill_name} 的 SKILL.md。") from error
        frontmatter = _parse_frontmatter(markdown, skill_name)
        description = frontmatter.get("description", "")
        if description is None:
            description = ""
        if not isinstance(description, str):
            raise ValueError(f"Skill '{skill_name}' 的 description 必须是字符串。")
        contract = parse_skill_contract(markdown, skill_name)
        return {
            "name": skill_name,
            "path": str(path),
            "description": description.strip(),
            **contract,
        }
    locations = "\n".join(f"- {path}" for path in attempted)
    raise SkillNotFound(f"Skill '{skill_name}' was not found. Checked:\n{locations}")


def list_skill_definitions(*, home=None):
    """Return Skill metadata for the editor while keeping invalid contracts visible."""
    result = []
    for name in list_skill_names(home=home):
        try:
            definition = resolve_skill(name, home=home)
            definition.pop("path", None)
            result.append(definition)
        except ValueError as error:
            result.append({
                "name": name, "path": "", "description": "",
                "inputs": [], "outputs": [], "error": str(error),
            })
    return result



SKILL_MARKDOWN = MarkdownIt("commonmark", {"html": False})


def _skill_resource_references(markdown, skill_dir, *, resource_root=None):
    """Check local Markdown references without allowing escape from the package root."""
    root = skill_dir.resolve()
    allowed_root = Path(resource_root).resolve() if resource_root is not None else root
    findings = []
    seen = set()
    for block in SKILL_MARKDOWN.parse(markdown):
        if block.type != "inline" or not block.children:
            continue
        for token in block.children:
            target = None
            if token.type == "link_open":
                target = token.attrGet("href")
            elif token.type == "image":
                target = token.attrGet("src")
            if not target:
                continue
            parsed = urlsplit(target.strip())
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            raw_path = unquote(parsed.path)
            label = target.strip()
            if label in seen:
                continue
            seen.add(label)
            windows_path = PureWindowsPath(raw_path)
            if (
                raw_path.startswith("/")
                or windows_path.drive
                or "\\" in raw_path
                or "\x00" in raw_path
            ):
                findings.append({
                    "code": "resource_path_unsafe", "severity": "error",
                    "message": f"本地资源引用使用了绝对路径或不安全路径：{label}",
                })
                continue
            candidate = root / Path(raw_path)
            try:
                resolved = candidate.resolve(strict=True)
            except (OSError, RuntimeError):
                try:
                    unresolved = candidate.resolve(strict=False)
                except (OSError, RuntimeError):
                    unresolved = None
                if unresolved is None or not unresolved.is_relative_to(allowed_root):
                    findings.append({
                        "code": "resource_path_unsafe", "severity": "error",
                        "message": f"本地资源引用超出 Skill 套件目录：{label}",
                    })
                else:
                    findings.append({
                        "code": "resource_missing", "severity": "error",
                        "message": f"引用的本地资源不存在：{label}",
                    })
                continue
            if not resolved.is_relative_to(allowed_root):
                findings.append({
                    "code": "resource_path_unsafe", "severity": "error",
                    "message": f"本地资源引用超出 Skill 套件目录：{label}",
                })
            elif not resolved.is_file():
                findings.append({
                    "code": "resource_not_file", "severity": "error",
                    "message": f"引用的本地资源不是文件：{label}",
                })
    return findings

def validate_skill_directory(skill_dir, *, skill_name=None, resource_root=None):
    """Validate one Skill directory without requiring it to be installed."""
    skill_dir = Path(skill_dir).resolve()
    skill_name = skill_name or skill_dir.name
    skill_path = skill_dir / "SKILL.md"
    if not skill_path.is_file():
        raise FileNotFoundError(f"Skill '{skill_name}' 缺少 SKILL.md。")
    findings = []
    try:
        markdown = skill_path.read_text(encoding="utf-8-sig")
        frontmatter = _parse_frontmatter(markdown, skill_name)
        declared_name = frontmatter.get("name")
        description = frontmatter.get("description")
        if not isinstance(declared_name, str) or not declared_name.strip():
            findings.append({
                "code": "missing_name", "severity": "error",
                "message": "SKILL.md Frontmatter 缺少 name。",
            })
        elif declared_name.strip() != skill_name:
            findings.append({
                "code": "name_mismatch", "severity": "error",
                "message": f"Frontmatter name「{declared_name.strip()}」与目录名「{skill_name}」不一致。",
            })
        else:
            findings.append({
                "code": "name_valid", "severity": "success",
                "message": "Skill name 与目录名一致。",
            })
        if not isinstance(description, str) or not description.strip():
            findings.append({
                "code": "missing_description", "severity": "error",
                "message": "SKILL.md Frontmatter 缺少非空 description。",
            })
        elif len(description.strip()) > 1024:
            findings.append({
                "code": "description_too_long", "severity": "error",
                "message": f"description 长度为 {len(description.strip())}，超过 1024 字符。",
            })
        else:
            findings.append({
                "code": "description_valid", "severity": "success",
                "message": "description 存在且长度符合规范。",
            })
        findings.extend(_skill_resource_references(
            markdown, skill_dir, resource_root=resource_root,
        ))
        contract = parse_skill_contract(markdown, skill_name)
        findings.append({
            "code": "io_contract_valid", "severity": "success",
            "message": "Kestra Lite I/O Contract 格式合法。",
        })
        if not contract["inputs"] and not contract["outputs"]:
            findings.append({
                "code": "io_not_declared", "severity": "info",
                "message": "未声明 Inputs / Outputs；普通 Skill 可以不定义文件 I/O。",
            })
        else:
            findings.append({
                "code": "io_summary", "severity": "info",
                "message": f"Inputs：{len(contract['inputs'])} 个；Outputs：{len(contract['outputs'])} 个。",
            })
    except (OSError, UnicodeError) as error:
        findings.append({
            "code": "skill_read_error", "severity": "error",
            "message": f"无法读取 SKILL.md：{error}",
        })
        contract = {"inputs": [], "outputs": []}
    except ValueError as error:
        findings.append({
            "code": "skill_format_invalid", "severity": "error",
            "message": str(error),
        })
        contract = {"inputs": [], "outputs": []}
    errors = sum(item["severity"] == "error" for item in findings)
    warnings = sum(item["severity"] == "warning" for item in findings)
    return {
        "name": skill_name,
        "status": "failed" if errors else "warning" if warnings else "passed",
        "error_count": errors,
        "warning_count": warnings,
        "inputs": contract["inputs"],
        "outputs": contract["outputs"],
        "findings": findings,
    }

def validate_skills(*, home=None):
    """Return deterministic, read-only Skill standard and Kestra Lite I/O checks."""
    results = []
    for skill_name in list_skill_names(home=home):
        skill_path = next(
            (root / skill_name / "SKILL.md" for root in _skill_roots(home)
             if (root / skill_name / "SKILL.md").is_file()),
            None,
        )
        if skill_path is not None:
            results.append(validate_skill_directory(skill_path.parent, skill_name=skill_name))
    return results
