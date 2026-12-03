"""Single TRAE ACP command builder shared by runtime and diagnostics."""
import os


def build_acp_command(executable, sandbox, scratch=None, permission_mode=None):
    if sandbox not in {"read-only", "workspace-write"}:
        raise ValueError("不支持的工作区权限。")
    mode = permission_mode if permission_mode is not None else os.environ.get("KESTRA_ACP_PERMISSION_MODE", "default")
    if mode not in {"default", "auto"}:
        raise ValueError("KESTRA_ACP_PERMISSION_MODE 仅支持 default / auto。")
    if sandbox == "read-only" and mode == "auto":
        # Never relax a requested read-only execution by selecting auto mode.
        mode = "default"
    command = [executable, "--sandbox", sandbox, "--permission-mode", mode]
    if scratch and sandbox == "workspace-write":
        command += ["--add-dir", str(scratch)]
    # Sandbox flags must be validated against the installed ACP CLI.
    # Unsupported arguments fail startup; no retry without the flags.
    return command + ["acp", "serve"]
