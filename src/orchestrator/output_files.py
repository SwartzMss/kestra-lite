"""Collect declared files from a task's shared execution workspace."""

import hashlib
import mimetypes
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile


MAX_FILE_SIZE = 50 * 1024 * 1024
_WINDOWS_RESERVED_BASENAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"}
    | {f"{prefix}{index}" for prefix in ("COM", "LPT") for index in range(1, 10)}
    | {f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in ("¹", "²", "³")}
)


def is_windows_reserved_component(component):
    """Return whether a path component aliases a reserved Windows device name."""
    basename = component.split(".", 1)[0].rstrip(" .").upper()
    return basename in _WINDOWS_RESERVED_BASENAMES


def _invalid_windows_component(component):
    return (
        component.endswith((" ", "."))
        or any(ord(char) < 32 or char in '<>"|' for char in component)
        or is_windows_reserved_component(component)
    )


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
        if any(_invalid_windows_component(part) for part in parts):
            raise ValueError("输出文件路径包含 Windows 不支持的名称或字符。")
        if parts[0].casefold() == ".kestra":
            raise ValueError("输出文件请使用工作区相对路径，不能使用平台保留的 .kestra/ 目录。")
        if pattern not in result:
            result.append(pattern)
    return result


class FileTooLarge(ValueError):
    pass


def _windows_handle_path(source):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = final_path(msvcrt.get_osfhandle(source.fileno()), buffer, len(buffer), 0)
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= len(buffer):
        raise ValueError("输出文件路径过长。")
    value = buffer.value
    if value.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + value[8:])
    return Path(value.removeprefix("\\\\?\\"))


@contextmanager
def open_source(root, path):
    relative = path.relative_to(root)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("输出文件不在执行工作区内。")
    with ExitStack() as stack:
        if os.name == "nt":
            source = stack.enter_context(path.open("rb"))
            expected_path = root.resolve(strict=True).joinpath(*relative.parts)
            if _windows_handle_path(source) != expected_path:
                raise ValueError("输出文件不在指定工作区路径。")
        else:
            # Pin each directory before opening its child, including the workspace root.
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(path.anchor, flags)
            stack.callback(os.close, directory)
            for component in path.parts[1:-1]:
                directory = os.open(component, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            source = stack.enter_context(os.fdopen(fd, "rb"))
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Artifact 路径不是文件。")
        yield source


def fingerprint(source, path, destination=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(256 * 1024):
        size += len(chunk)
        if size > MAX_FILE_SIZE:
            raise FileTooLarge(f"输出文件超过 50 MiB：{path.name}")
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
            with open_source(root, path) as source:
                info = os.fstat(source.fileno())
                files[path] = ((info.st_size, info.st_mtime_ns) if info.st_size > MAX_FILE_SIZE
                               else fingerprint(source, path))
    return files


@contextmanager
def archive_file(root, path, archive_dir, name, expected=None):
    archive_dir.mkdir(parents=True, exist_ok=True)
    destination = NamedTemporaryFile(dir=archive_dir, prefix="file-", suffix=path.suffix, delete=False)
    archived = Path(destination.name)
    try:
        with destination, open_source(root, path) as source:
            signature = fingerprint(source, path, destination)
        if expected is not None and signature != expected:
            raise ValueError(f"归档期间输出文件有变化：{path.name}")
        media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        key = os.path.normcase(str(path.relative_to(root))).replace(os.sep, "/")
        yield (name, archived, media_type, signature[0], key, signature[1])
    except BaseException:
        archived.unlink(missing_ok=True)
        raise


def active_artifact_ids(root, versions):
    """Select only archived digests that match existing files, including a revert to an older digest."""
    by_path = {}
    for version in versions:
        by_path.setdefault(version["source_path"], {})[version["digest"]] = version["artifact_id"]
    result = []
    for source, digests in by_path.items():
        path = root / source
        if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
            continue
        try:
            with open_source(root, path) as stream:
                _, digest = fingerprint(stream, path)
        except (OSError, ValueError):
            continue
        if digest in digests:
            result.append(digests[digest])
    return sorted(result)


@contextmanager
def archive_changes(root, before, after, archive_dir):
    with ExitStack() as stack:
        records = [
            stack.enter_context(archive_file(root, path, archive_dir, path.relative_to(root).as_posix(), signature))
            for path, signature in sorted(after.items()) if before.get(path) != signature
        ]
        yield records
