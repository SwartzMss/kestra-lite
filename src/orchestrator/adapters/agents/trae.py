import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from orchestrator.adapters.agents.base import AgentAdapter


class TraeAdapter(AgentAdapter):
    """Runs a Skill through TRAE CLI exec and captures its JSONL event stream."""

    def run(self, execution, on_output):
        executable = shutil.which("traecli")
        if not executable:
            raise RuntimeError("找不到 traecli。请在 Worker 所在环境安装并登录 TRAE CLI 2.0。")

        workspace = Path(execution["workspace"]).expanduser().resolve()
        if not workspace.is_dir():
            raise RuntimeError(f"工作目录不存在或不是目录：{workspace}")

        event_helper = Path(__file__).resolve().parents[2] / "event_cli.py"
        helper_command = (
            subprocess.list2cmdline([sys.executable, str(event_helper)])
            if os.name == "nt"
            else " ".join(shlex.quote(part) for part in (sys.executable, str(event_helper)))
        )
        prompt = self._build_prompt(execution, helper_command)

        with TemporaryDirectory(prefix="kestra-lite-") as directory:
            output_path = Path(directory) / "last-message.md"
            command = [
                executable,
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--output-last-message",
                str(output_path),
                "-",
            ]
            env = os.environ.copy()
            base_url = env.get("KESTRA_LITE_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
            env["KESTRA_LITE_EVENT_URL"] = (
                f"{base_url}/api/executions/{execution['id']}/events"
            )
            env["KESTRA_LITE_EVENT_TOKEN"] = execution["event_token"]

            with subprocess.Popen(
                command,
                cwd=workspace,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            ) as process:
                try:
                    process.stdin.write(prompt)
                    process.stdin.close()
                    for line in process.stdout:
                        on_output(line.rstrip("\r\n"))
                    return_code = process.wait()
                except BaseException:
                    process.kill()
                    process.wait()
                    raise

            if return_code != 0:
                raise RuntimeError(f"TRAE CLI 退出，exit code={return_code}。请查看执行日志。")
            if not output_path.is_file():
                raise RuntimeError("TRAE CLI 没有生成最终消息文件。")
            output = output_path.read_text(encoding="utf-8").strip()
            if not output:
                raise RuntimeError("TRAE CLI 返回了空的最终消息。")
            return output

    @staticmethod
    def _build_prompt(execution, helper_command):
        return f"""你正在 Kestra Lite 中执行一个 Skill 工作流。

Skill：{execution['skill_name']}
用户任务：
{execution['prompt']}

请按该 Skill 自身的说明完成任务。不要假设存在 Git、Wiki 或其他固定业务数据源。

执行过程上报协议：
Kestra Lite 会把你上报的阶段、日志和产物显示在 Execution 页面。请在每个有意义的阶段开始和结束时调用下面的本地事件工具。不要伪造完成事件；只有真实完成后才能上报 step-complete。

工具命令前缀：
{helper_command}

支持的命令：
- step-start --id <稳定且唯一的步骤 ID> --name <步骤名称>
- step-start 还可带 --parent <父步骤 ID> 和 --input-json '<JSON>'
- step-complete --id <步骤 ID>，可带 --output-json '<JSON>'
- step-fail --id <步骤 ID> --error <失败原因>
- log --message <日志内容>，可带 --step-id <步骤 ID> 和 --level info|warning|error
- artifact --path <工作目录内的相对文件路径>，可带 --name <展示名称>

要求：
1. 步骤应反映实际工作阶段，不要把每次思考或每条工具调用都拆成步骤。
2. 步骤 ID 在一次 Execution 内保持稳定；有子步骤时使用 --parent 关联父步骤。
3. 对重要阶段提供简洁的输入、输出摘要。
4. 生成文件后使用 artifact 登记相对工作目录的文件路径。
5. 即使没有阶段需要拆分，也应正常完成任务并给出最终答复。
"""
