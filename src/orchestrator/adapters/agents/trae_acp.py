"""TRAE ACP adapter."""
import asyncio
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from orchestrator.adapters.agents.base import AgentAdapter
from orchestrator.adapters.agents.prompt import _directory_context, _build_prompt
from orchestrator.adapters.agents.acp_launch import build_acp_command, resolve_permission_mode, allows_tool_approval
from orchestrator.adapters.agents.acp_events import EventSink, CancelMonitor
from orchestrator.adapters.agents.acp_client import run_turn
from orchestrator.adapters.agents.interaction import parse_acp_turn
from orchestrator.config import web_base_url


class TraeAcpAdapter(AgentAdapter):
    """Execute Skill Tasks through ACP."""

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
        mode = resolve_permission_mode(sandbox)
        command = build_acp_command(executable, sandbox, scratch, mode)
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
                      + "\n在原会话中继续，仅完成当前 Task。" + _directory_context(execution))
        else:
            prompt = _build_prompt(execution, helper)
        prompt += (
            "\n\n### 平台结果契约（适用于本轮，独立于 Skill 的业务正文）\n"
            "最终回复必须包含唯一一个结果 JSON 对象，字段为 status 和 message。"
            "若 Skill 要求仅输出正文、原样文本、Markdown 或 JSON，将该业务结果作为 message 字符串原样封装；"
            "不改变 Skill 要求的交付文件格式。进度通过工具或事件上报。"
            "如果 Skill 要求先输出摘要或确认卡，可在正文末尾单独放置唯一一个 ```json 围栏，独占起止行，闭合后不得有正文。"
            "没有额外正文时直接返回裸 JSON。前置正文不得包含其他 JSON 对象或代码围栏。"
            'status 仅可为 "completed"、"failed"'
            + (' 或 "awaiting_input"。需要用户回复时返回 awaiting_input。' if interactive
               else '。当前任务不允许内部人工等待；无法继续时返回 failed。')
            + "message 必须为非空字符串。真正完成当前 Skill 后返回 completed；失败返回 failed。"
            "不要输出多个 JSON 对象或以 in_progress 结束本轮，不代替用户确认。"
        )
        on_output("[Kestra Lite] ACP v1；请求沙箱 " + sandbox
                  + "，权限模式 " + mode
                  + ("，内部高信任部署自动批准工具授权" if allows_tool_approval(sandbox, mode)
                     else "，拒绝额外工具授权")
                  + "，实际隔离能力需在目标环境验证。")
        with EventSink(on_output) as events, CancelMonitor(execution.get("should_cancel")) as cancel:
            def should_cancel():
                events.check()
                return cancel.check()
            output, session_id = asyncio.run(run_turn(
                command, workspace=str(workspace), env=env, prompt=prompt,
                expected_session=expected, interactive=interactive,
                should_cancel=should_cancel,
                timeout_seconds=execution.get("timeout_seconds"), on_output=events.emit,
                sandbox=sandbox, permission_mode=mode))
        try:
            parsed = parse_acp_turn(output, session_id, interactive=interactive)
        except (ValueError, RuntimeError) as error:
            on_output("[Kestra Lite] ACP 业务结果校验失败：" + output[:12000])
            raise RuntimeError("Invalid structured ACP Skill output: " + str(error)) from error
        if not interactive:
            return parsed.message
        return parsed
