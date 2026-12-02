"""Collect declared files from a task's shared execution workspace."""

import hashlib
import mimetypes
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile


MAX_FILE_SIZE = 50 * 1024 * 1024


def validate_patterns(patterns):
    if not isinstance(patterns, list):
        raise ValueError("输出文件须为路径列表。")
    result = []
    for pattern in patterns:
        if not isinstance(pattern, str):
            raise ValueError("输出文件路径必须是字符串。")
        pattern = pattern.strip().replace("\\", "/")
        parts = pattern.split("/")
        if (any(part in {"", ".", ".."} for part in parts)
                or PureWindowsPath(pattern).drive or ":" in pattern or "\x00" in pattern
                or "**" in pattern or any(c in "/".join(parts[:-1]) for c in "*?[")):
            raise ValueError("输出文件请使用工作区相对路径，仅文件名支持通配符，例如 reports/*.pdf。")
        if pattern not in result:
            result.append(pattern)
    return result


def fingerprint(path, destination=None):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(256 * 1024):
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise ValueError(f"输出文件超过 50 MiB：{path.name}")
            digest.update(chunk)
            if destination is not None:
                destination.write(chunk)
    return size, digest.digest()


def snapshot(root, patterns):
    files = {}
    for pattern in patterns:
        directory = root / Path(pattern).parent
        if directory.resolve() != directory or not directory.is_dir():
            continue
        for path in directory.glob(Path(pattern).name):
            if path in files or path.resolve() != path or not path.is_file():
                continue
            info = path.stat()
            # An unchanged oversized input is not an output of this task.
            files[path] = ((info.st_size, info.st_mtime_ns) if info.st_size > MAX_FILE_SIZE
                           else fingerprint(path))
    return files


@contextmanager
def archive_changes(root, before, after, archive_dir):
    records = []
    created = []
    try:
        for path, signature in sorted(after.items()):
            if before.get(path) == signature:
                continue
            if path.resolve(strict=True) != path or not path.is_relative_to(root):
                raise ValueError("输出文件不在执行工作区内。")
            archive_dir.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=archive_dir, prefix="file-", suffix=path.suffix, delete=False) as destination:
                archived = Path(destination.name)
                created.append(archived)
                if fingerprint(path, destination) != signature:
                    raise ValueError(f"归档期间输出文件有变化：{path.name}")
            media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            records.append((path.relative_to(root).as_posix(), archived, media_type, signature[0]))
        yield records
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
