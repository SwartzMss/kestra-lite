from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


def workspace_root(data_dir):
    config = Path.cwd() / "kestra-lite.toml"
    try:
        with config.open("rb") as stream:
            settings = tomllib.load(stream)
    except FileNotFoundError:
        return data_dir / "workspaces"
    workspace = settings.get("workspace", {})
    if not isinstance(workspace, dict):
        raise ValueError("配置文件的 workspace 必须是一个表。")
    if "root" not in workspace:
        return data_dir / "workspaces"
    root = workspace["root"]
    if not isinstance(root, str) or not root.strip():
        raise ValueError("配置文件中的 workspace.root 必须是非空路径。")
    return (config.parent / Path(root).expanduser()).resolve()
