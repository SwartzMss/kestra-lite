import os
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from orchestrator.adapters.agents.base import AgentAdapter, AgentExecutionCancelled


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
                "--sandbox",
                "read-only",
                "--ask-for-approval",
                "never",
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
            env["KESTRA_LITE_TASK_RUN_ID"] = str(execution["task_run_id"])

            output_queue = queue.Queue()

            def read_output(stream):
                try:
                    for line in stream:
                        output_queue.put(line)
                except BaseException as error:
                    output_queue.put(error)
                finally:
                    output_queue.put(None)

            popen_options = {}
            if os.name == "nt":
                popen_options["creationflags"] = getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                )
            else:
                popen_options["start_new_session"] = True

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
                **popen_options,
            ) as process:
                reader = threading.Thread(
                    target=read_output, args=(process.stdout,), daemon=True
                )
                reader.start()
                timeout_seconds = execution.get("timeout_seconds")
                started_at = time.monotonic()
                stream_finished = False
                try:
                    process.stdin.write(prompt)
                    process.stdin.close()
                    while True:
                        if execution.get("should_cancel") and execution["should_cancel"]():
                            self._terminate_process(process)
                            raise AgentExecutionCancelled("Execution cancelled by user.")
                        if (
                            timeout_seconds
                            and time.monotonic() - started_at >= timeout_seconds
                        ):
                            self._terminate_process(process)
                            raise TimeoutError(
                                f"Task 超时：运行时间超过 {timeout_seconds} 秒。"
                            )

                        try:
                            item = output_queue.get(timeout=0.2)
                        except queue.Empty:
                            item = ...

                        if item is None:
                            stream_finished = True
                        elif item is not ...:
                            if isinstance(item, BaseException):
                                raise item
                            on_output(item.rstrip("\r\n"))

                        if stream_finished and process.poll() is not None:
                            break

                    return_code = process.wait()
                except BaseException:
                    self._terminate_process(process)
                    raise
                finally:
                    reader.join(timeout=1)

            if return_code != 0:
                raise RuntimeError(f"TRAE CLI 退出，exit code={return_code}。请查看执行日志。")
            if not output_path.is_file():
                raise RuntimeError("TRAE CLI 没有生成最终消息文件。")
            output = output_path.read_text(encoding="utf-8").strip()
            if not output:
                raise RuntimeError("TRAE CLI 返回了空的最终消息。")
            return output

    @staticmethod
    def _terminate_process(process):
        if process.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.poll() is None:
                process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                try:
                    process.terminate()
                except OSError:
                    pass
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            # Kill remaining descendants even if the CLI parent exited on SIGTERM.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    @staticmethod
    def _build_prompt(execution, helper_command):
        dependency_outputs = execution.get("dependency_outputs", [])
        dependency_sections = []
        remaining_chars = 30000
        for item in dependency_outputs:
            if remaining_chars <= 0:
                break
            text = str(item.get("text", ""))
            truncated = len(text) > remaining_chars
            text = text[:remaining_chars]
            dependency_sections.append(
                f"### 上游 Task：{item['name']}（{item['task_id']}）\n{text}"
                + ("\n[上游输出已截断]" if truncated else "")
            )
            remaining_chars -= len(text)
        dependency_context = "\n\n".join(dependency_sections) or "当前 Task 没有显式上游依赖。"
        return f"""你正在 Kestra Lite 中执行一个 Workflow Task。

Task：{execution.get('task_name', execution['skill_name'])}
Skill：{execution['skill_name']}
用户任务：
{execution['prompt']}

上游 Task 输出：
{dependency_context}

请按该 Skill 自身的说明完成本 Task。只处理本 Task 的输入和目标，不要假设存在 Git、Wiki 或其他固定业务数据源。

执行过程上报协议：
Kestra Lite 会把你上报的阶段、日志和产物显示在当前 Task 下。请在每个有意义的阶段开始 / 结束时调用下面的本地事件工具。不要伪造完成事件；只有真实完成后才能上报 step-complete。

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
1. 步骤应反映当前 Task 的真实工作阶段，不要把每次思考或每条工具调用都拆成步骤。
2. 步骤 ID 在当前 Task 内保持稳定；有子步骤时使用 --parent 关联父步骤。
3. 对重要阶段提供简洁的输入、输出摘要。
4. 生成文件后使用 artifact 登记相对工作目录的文件路径。
5. 当前 Task 完成后，给出可供后续 Task 使用的清晰结果摘要。
"""
