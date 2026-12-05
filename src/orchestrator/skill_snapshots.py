"""Create and verify immutable, per-Workflow-task Skill snapshots."""

import hashlib
import os
import re
import shutil
import stat
from pathlib import Path

from orchestrator.output_files import open_source


SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\\Z")
MAX_SKILL_FILES = 1024
MAX_SKILL_FILE_BYTES = 10 * 1024 * 1024
MAX_SKILL_TOTAL_BYTES = 50 * 1024 * 1024


def _raise_walk_error(error):
    raise error


def _skill_files(root):
    """Walk regular files only; reject links and special files instead of following them."""
    for current, directories, filenames in os.walk(
        root, topdown=True, followlinks=False, onerror=_raise_walk_error
    ):
        parent = Path(current)
        kept_directories = []
        for name in sorted(directories):
            path = parent / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Skill snapshot contains an unsafe directory: {path.name}")
            # Git metadata is not a runtime Skill resource and can be arbitrarily large.
            if name != ".git":
                kept_directories.append(name)
        directories[:] = kept_directories
        for name in sorted(filenames):
            path = parent / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Skill snapshot contains a link or special file: {path.name}")
            yield path


def _tree_stats(root, destination=None):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("Skill directory cannot be a symbolic link.")
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Skill directory is not a directory.")
    destination = Path(destination) if destination is not None else None

    digest = hashlib.sha256()
    count = 0
    total = 0
    for source in _skill_files(root):
        count += 1
        if count > MAX_SKILL_FILES:
            raise ValueError(f"Skill contains more than {MAX_SKILL_FILES} files.")
        relative = source.relative_to(root)
        target = destination / relative if destination is not None else None
        if target is not None:
            target.parent.mkdir(parents=True, exist_ok=True)

        file_digest = hashlib.sha256()
        size = 0
        with open_source(root, source) as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > MAX_SKILL_FILE_BYTES:
                raise ValueError(
                    f"Skill resource exceeds the {MAX_SKILL_FILE_BYTES // (1024 * 1024)} MiB snapshot limit: {relative.as_posix()}"
                )
            output = target.open("xb") if target is not None else None
            try:
                while chunk := stream.read(256 * 1024):
                    size += len(chunk)
                    total += len(chunk)
                    if size > MAX_SKILL_FILE_BYTES:
                        raise ValueError(f"Skill resource is too large: {relative.as_posix()}")
                    if total > MAX_SKILL_TOTAL_BYTES:
                        raise ValueError(
                            f"Skill directory exceeds the {MAX_SKILL_TOTAL_BYTES // (1024 * 1024)} MiB snapshot limit."
                        )
                    file_digest.update(chunk)
                    if output is not None:
                        output.write(chunk)
                after = os.fstat(stream.fileno())
            finally:
                if output is not None:
                    output.close()

        signature_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        signature_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        if signature_before != signature_after or size != before.st_size:
            raise ValueError(f"Skill resource changed while being snapshotted: {relative.as_posix()}")

        mode = stat.S_IMODE(before.st_mode)
        if target is not None:
            os.chmod(target, mode)
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(b"\\0")
        digest.update(str(mode & 0o111).encode("ascii"))
        digest.update(b"\\0")
        digest.update(file_digest.digest())

    return {
        "tree_sha256": digest.hexdigest(),
        "file_count": count,
        "total_bytes": total,
    }


def _file_sha256(root, relative_path):
    path = Path(root) / relative_path
    with open_source(Path(root), path) as stream:
        digest = hashlib.sha256()
        size = 0
        while chunk := stream.read(256 * 1024):
            size += len(chunk)
            if size > MAX_SKILL_FILE_BYTES:
                raise ValueError(f"Skill file is too large: {relative_path}")
            digest.update(chunk)
        return digest.hexdigest()


def _ensure_directory(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"Platform Skill snapshot directory cannot be a symbolic link: {path.name}")
    if path.exists():
        if not path.is_dir() or path.resolve(strict=True) != path:
            raise ValueError(f"Platform Skill snapshot path is not a safe directory: {path.name}")
    else:
        path.mkdir()
    return path


def create_skill_snapshot(workspace, task_id, skills):
    """Copy selected Skills into the reserved Workspace tree and fingerprint every file."""
    if not isinstance(task_id, str) or not SKILL_NAME.fullmatch(task_id):
        raise ValueError("Agent Task id is invalid for a Skill snapshot.")
    if not isinstance(skills, list) or not skills:
        raise ValueError("Agent Task must have at least one Skill to snapshot.")

    workspace = Path(workspace).resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("Agent Task Workspace is not a directory.")
    reserved = _ensure_directory(workspace / ".kestra")
    snapshots = _ensure_directory(reserved / "skill-snapshots")
    snapshot_root = snapshots / task_id
    marker = snapshot_root / ".kestra-skill-snapshot-owner"
    marker_content = f"kestra-lite-skill-snapshot-v1\\n{task_id}\\n"
    if snapshot_root.exists() or snapshot_root.is_symlink():
        if (
            snapshot_root.is_symlink()
            or not snapshot_root.is_dir()
            or marker.is_symlink()
            or not marker.is_file()
            or marker.read_text(encoding="utf-8") != marker_content
        ):
            raise ValueError("An unowned Skill snapshot path already exists for this Agent Task.")
        # A crash may have happened after the snapshot copy but before its DB manifest commit.
        shutil.rmtree(snapshot_root)
    snapshot_root.mkdir()
    marker.write_text(marker_content, encoding="utf-8")

    entries = []
    names = set()
    try:
        for skill in skills:
            name = skill.get("name")
            if not isinstance(name, str) or not SKILL_NAME.fullmatch(name) or name in names:
                raise ValueError("Skill snapshot contains an invalid or duplicate Skill name.")
            names.add(name)
            source_file = Path(skill.get("path", "")).resolve(strict=True)
            if source_file.name != "SKILL.md" or not source_file.is_file():
                raise ValueError(f"Skill '{name}' does not have a valid SKILL.md.")
            source_root = source_file.parent
            destination = snapshot_root / name
            destination.mkdir()

            before = _tree_stats(source_root)
            copied = _tree_stats(source_root, destination)
            after = _tree_stats(source_root)
            actual = _tree_stats(destination)
            if before != copied or copied != after or copied != actual:
                raise ValueError(f"Skill '{name}' changed while its snapshot was being created.")
            if not (destination / "SKILL.md").is_file():
                raise ValueError(f"Skill '{name}' snapshot is missing SKILL.md.")

            entries.append({
                "name": name,
                "description": str(skill.get("description") or "")[:2000],
                "directory": str(destination),
                "path": str(destination / "SKILL.md"),
                "sha256": _file_sha256(destination, "SKILL.md"),
                **actual,
            })
    except BaseException:
        shutil.rmtree(snapshot_root, ignore_errors=True)
        raise

    return {"version": 1, "root": str(snapshot_root), "skills": entries}


def verify_skill_entry(item):
    """Verify one helper manifest entry against its complete snapshotted directory."""
    if not isinstance(item, dict):
        raise ValueError("Agent Task Skill manifest entry is invalid.")
    name = item.get("name")
    directory = Path(item.get("directory", ""))
    if (
        not isinstance(name, str)
        or not SKILL_NAME.fullmatch(name)
        or not directory.is_absolute()
        or directory.is_symlink()
        or directory.resolve(strict=True) != directory
        or not directory.is_dir()
        or item.get("path") != str(directory / "SKILL.md")
    ):
        raise ValueError("Agent Task Skill snapshot path is invalid.")
    actual = _tree_stats(directory)
    expected_stats = {
        "tree_sha256": item.get("tree_sha256"),
        "file_count": item.get("file_count"),
        "total_bytes": item.get("total_bytes"),
    }
    if actual != expected_stats:
        raise ValueError(f"Skill '{name}' snapshot changed after it was created.")
    digest = _file_sha256(directory, "SKILL.md")
    if digest != item.get("sha256"):
        raise ValueError(f"Skill '{name}' SKILL.md snapshot digest is invalid.")
    return directory / "SKILL.md", digest, actual


def verify_skill_snapshot(workspace, task_id, snapshot, expected_names):
    """Verify a persisted snapshot and return the helper manifest for this ACP turn."""
    if not isinstance(task_id, str) or not SKILL_NAME.fullmatch(task_id):
        raise ValueError("Agent Task id is invalid for a Skill snapshot.")
    if not isinstance(expected_names, list) or any(
        not isinstance(name, str) or not SKILL_NAME.fullmatch(name) for name in expected_names
    ):
        raise ValueError("Agent Task Skill allowlist is invalid.")
    workspace = Path(workspace).resolve(strict=True)
    expected_root = workspace / ".kestra" / "skill-snapshots" / task_id
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("version") != 1
        or snapshot.get("root") != str(expected_root)
        or expected_root.is_symlink()
        or expected_root.resolve(strict=True) != expected_root
        or not expected_root.is_dir()
    ):
        raise ValueError("Agent Task Skill snapshot is missing or has an invalid location.")
    marker = expected_root / ".kestra-skill-snapshot-owner"
    marker_content = f"kestra-lite-skill-snapshot-v1\\n{task_id}\\n"
    if marker.is_symlink() or not marker.is_file() or marker.read_text(encoding="utf-8") != marker_content:
        raise ValueError("Agent Task Skill snapshot ownership marker is invalid.")

    entries = snapshot.get("skills")
    if (
        not isinstance(entries, list)
        or any(not isinstance(item, dict) for item in entries)
        or [item.get("name") for item in entries] != expected_names
    ):
        raise ValueError("Agent Task Skill snapshot does not match the configured allowlist.")

    verified = []
    for item in entries:
        name = item["name"]
        if not SKILL_NAME.fullmatch(name):
            raise ValueError("Agent Task Skill snapshot contains an invalid Skill name.")
        directory = expected_root / name
        expected_directory = str(directory)
        expected_file = str(directory / "SKILL.md")
        if (
            item.get("directory") != expected_directory
            or item.get("path") != expected_file
            or directory.is_symlink()
            or directory.resolve(strict=True) != directory
            or not directory.is_dir()
        ):
            raise ValueError(f"Skill '{name}' snapshot path is invalid.")

        actual = _tree_stats(directory)
        expected_stats = {
            "tree_sha256": item.get("tree_sha256"),
            "file_count": item.get("file_count"),
            "total_bytes": item.get("total_bytes"),
        }
        if actual != expected_stats:
            raise ValueError(f"Skill '{name}' snapshot changed after it was created.")
        digest = _file_sha256(directory, "SKILL.md")
        if digest != item.get("sha256"):
            raise ValueError(f"Skill '{name}' SKILL.md snapshot digest is invalid.")
        description = item.get("description", "")
        if not isinstance(description, str) or len(description) > 2000:
            raise ValueError(f"Skill '{name}' snapshot description is invalid.")
        verified.append({
            "name": name,
            "description": description,
            "directory": expected_directory,
            "path": expected_file,
            "sha256": digest,
            **actual,
        })
    return verified
