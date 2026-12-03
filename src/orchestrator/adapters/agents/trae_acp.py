"""TRAE ACP adapter. No exec/resume fallback."""
import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from orchestrator.adapters.agents.trae import TraeAdapter as LegacyTraeAdapter
from orchestrator.adapters.agents.acp_client import run_turn
from orchestrator.adapters.agents.interaction import SkillTurn, parse_turn, _unique_object, _reject_json_constant
from orchestrator.config import web_base_url


class TraeAcpAdapter(LegacyTraeAdapter):
    """Reuse only prompt formatting from the old adapter during migration."""

    def run(self, execution, on_output):
        executable = shutil.which("traecli")
        if not executable:
            raise RuntimeError("找不到 traecli。请安装并登录 TRAE CLI 2.0。")
        execution = dict(execution)
        workspace = Path(execution["workspace"]).expanduser().resolve()
        if not workspace.is_dir():
            raise RuntimeError("工作目录不存在：" + str(workspace))
        execution["workspace"] = str(workspace)
        scratch = execution.get("scratch_path")
        if scratch:
            path = Path(scratch)
            if (not path.is_absolute() or path.resolve() != path or not path.is_dir()
                    or path.is_relative_to(workspace) or workspace.is_relative_to(path)):
                raise RuntimeError("临时资源目录不存在或与工作区重叠：" + scratch)
        sandbox = execution.get("sandbox_mode", "read-only")
        if sandbox not in {"read-only", "workspace-write"}:
            raise ValueError("不支持的工作区权限。")
        # Global options are documented by TRAE; actual ACP enforcement must
        # be verified on the target OS. Never silently widen Windows access.
        command = [executable, "--sandbox", sandbox, "--permission-mode", "default"]
        if scratch and sandbox == "workspace-write":
            command += ["--add-dir", scratch]
        command += ["acp", "serve"]
        env = os.environ.copy()
        env.update(KESTRA_LITE_EVENT_URL=f"{web_base_url()}/api/executions/{execution['id']}/events",
                   KESTRA_LITE_EVENT_TOKEN=execution["event_token"],
                   KESTRA_LITE_TASK_RUN_ID=str(execution["task_run_id"]),
                   KESTRA_WORKSPACE=str(workspace))
        env.pop("KESTRA_SCRATCH", None)
        if scratch:
            env["KESTRA_SCRATCH"] = scratch
        event_helper = Path(__file__).resolve().parents[2] / "event_cli.py"
        parts = [sys.executable, str(event_helper)]
        helper = subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)
        interactive = execution.get("interactive", False)
        state = execution.get("interaction", {}) if interactive else {}
        expected = state.get("session_id")
        if expected and state.get("protocol") != "acp":
            raise RuntimeError("旧 CLI Session 不能自动恢复为 ACP Session，请重新执行任务。")
        if expected:
            prompt = ("用户对上一轮请求的真实回复：\n" + state["reply"]
                      + "\n在原会话中继续，仅完成当前 Task。" + self._directory_context(execution))
        else:
            prompt = self._build_prompt(execution, helper)
        if interactive:
            prompt += (
                "\n\n最终回复只能是单个 JSON 对象，字段为 status 和 message。"
                'status 仅可为 "completed"、"awaiting_input" 或 "failed"，'
                "message 必须为非空字符串。需要用户回复时返回 awaiting_input；"
                "真正完成当前 Skill 后返回 completed；失败返回 failed。"
                "不要使用 Markdown 围栏或 in_progress 结束本轮，不代替用户确认。"
            )
        on_output("[Kestra Lite] ACP v1 实验模式；请求沙箱 " + sandbox
                  + "，拒绝额外工具授权，实际隔离能力需在目标环境验证。")
        output, session_id = asyncio.run(run_turn(
            command, workspace=str(workspace), env=env, prompt=prompt,
            expected_session=expected, interactive=interactive,
            should_cancel=execution.get("should_cancel") or (lambda: False),
            timeout_seconds=execution.get("timeout_seconds"), on_output=on_output))
        if not interactive:
            return output
        try:
            # Do not guess which object in prose or an example is the result.
            value = json.loads(output, object_pairs_hook=_unique_object,
                               parse_constant=_reject_json_constant)
            if not isinstance(value, dict):
                raise ValueError("Expected a JSON object")
            parsed = parse_turn(json.dumps(value, ensure_ascii=False), session_id)
        except (ValueError, RuntimeError) as error:
            on_output("[Kestra Lite] ACP 业务结果校验失败：" + output[:12000])
            raise RuntimeError("Invalid structured ACP Skill output.") from error
        return SkillTurn(parsed.status, parsed.message, parsed.session_id, protocol="acp")
