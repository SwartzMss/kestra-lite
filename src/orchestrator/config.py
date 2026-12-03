from pathlib import Path
from urllib.parse import urlsplit

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


def _setting(section, key, default):
    config = Path.cwd() / "kestra-lite.toml"
    try:
        with config.open("rb") as stream:
            settings = tomllib.load(stream)
    except FileNotFoundError:
        return default
    table = settings.get(section, {})
    if not isinstance(table, dict):
        raise ValueError(f"配置文件的 {section} 必须是一个表。")
    value = table.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"配置文件中的 {section}.{key} 必须是非空字符串。")
    return value.strip()


def data_root():
    return (Path.cwd() / Path(_setting("storage", "root", ".kestra-lite")).expanduser()).resolve()


def workspace_root(data_dir):
    return (Path.cwd() / Path(_setting("workspace", "root", str(data_dir / "workspaces"))).expanduser()).resolve()


def web_base_url():
    value = _setting("web", "base_url", "http://127.0.0.1:8000").rstrip("/")
    try:
        url = urlsplit(value)
        if url.scheme in ("http", "https") and url.hostname and not (url.query or url.fragment or url.username or url.password):
            # Accessing port validates the numeric range.
            if url.port is None or url.port > 0:
                return value
    except ValueError:
        pass
    raise ValueError("配置文件中的 web.base_url 必须是有效的 HTTP 或 HTTPS 地址。")
