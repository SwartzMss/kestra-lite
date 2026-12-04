"""Single TRAE ACP command builder shared by runtime and diagnostics."""
import os


def resolve_permission_mode(sandbox, permission_mode=None):
    if sandbox not in {"read-only", "workspace-write"}:
        raise ValueError("不支持的工作区权限。")
    mode = permission_mode if permission_mode is not None else os.environ.get(
        "KESTRA_ACP_PERMISSION_MODE", "bypass_permissions")
    if mode not in {"default", "auto", "bypass_permissions"}:
        raise ValueError("KESTRA_ACP_PERMISSION_MODE 仅支持 default / auto / bypass_permissions。")
    if sandbox == "read-only":
        # Read-only callers may explicitly auto-approve ACP tool requests, but
        # must never inherit bypass_permissions from configuration.
        return "auto" if permission_mode == "auto" else "default"
    return mode


def allows_tool_approval(sandbox, permission_mode):
    return resolve_permission_mode(sandbox, permission_mode) in {"auto", "bypass_permissions"}


def build_acp_command(executable, sandbox, scratch=None, permission_mode=None):
    mode = resolve_permission_mode(sandbox, permission_mode)
    command = [executable, "--sandbox", sandbox, "--permission-mode", mode]
    if scratch and sandbox == "workspace-write":
        command += ["--add-dir", str(scratch)]
    # Unsupported sandbox arguments fail startup; never silently remove them.
    return command + ["acp", "serve"]
