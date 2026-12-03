import json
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

from orchestrator.adapters.agents.base import (
    AgentAdapter,
    AgentExecutionCancelled,
)
from orchestrator.config import web_base_url
from orchestrator.adapters.agents.interaction import (
    TURN_SCHEMA, ProgressOnlyTurn, parse_turn, session_from_event, resume_candidates, resume_command, has_exec_schema,
)


POST_EXIT_DRAIN_SECONDS = 1.0


class TraeAdapter(AgentAdapter):
    """Runs a Skill through TRAE CLI exec and captures its JSONL event stream."""

    def run(self, execution, on_output):
        executable = shutil.which("traecli")
        if not executable:
            raise RuntimeError("找不到 traecli。请在 Worker 所在环境安装并登录 TRAE CLI 2.0。")

        workspace = Path(execution["workspace"]).expanduser().resolve()
        if not workspace.is_dir():
            raise RuntimeError(f"工作目录不存在或不是目录：{workspace}")
        execution = dict(execution)
        execution["workspace"] = str(workspace)
        if execution.get("scratch_path"):
            scratch = Path(execution["scratch_path"])
            if (not scratch.is_absolute() or scratch.resolve() != scratch or not scratch.is_dir()
                    or scratch.is_relative_to(workspace) or workspace.is_relative_to(scratch)):
                raise RuntimeError(f"临时资源目录不存在或与工作区重叠：{scratch}")
        sandbox_mode = execution.get("sandbox_mode", "read-only")
        if sandbox_mode not in {"read-only", "workspace-write"}:
            raise ValueError("不支持的工作区权限。")
        # Windows compatibility: disable the TRAE filesystem sandbox for all executions.
        if os.name == "nt":
            sandbox_mode = "danger-full-access"

        event_helper = Path(__file__).resolve().parents[2] / "event_cli.py"
        helper_command = (
            subprocess.list2cmdline([sys.executable, str(event_helper)])
            if os.name == "nt"
            else " ".join(shlex.quote(part) for part in (sys.executable, str(event_helper)))
        )
        interactive = execution.get("interactive", False)
        state = execution.get("interaction", {}) if interactive else {}
        expected_session = state.get("session_id")
        prompt = self._build_prompt(execution, helper_command)
        if interactive:
            if expected_session:
                prompt = "用户对上一轮请求的真实回复：\n" + state["reply"] + "\n请在原会话中按 Skill 说明继续，仅完成当前 Task。"
            final_instructions = (
                '\n\n本轮最终回复必须且只能是一个 JSON 对象，格式为 '
                '{"status":"awaiting_input","message":"用户可读正文"}。'
                'status 必须且只能从 awaiting_input、completed、failed 中选择一个；'
                'message 必须是非空字符串。不要输出 JSON 之外的文字，不要使用 Markdown 代码围栏，'
                '不要先写摘要再给 JSON；整个最终消息必须能被 json.loads 直接解析。'
                '需要用户回复时使用 awaiting_input，当前 Task 真正完成时使用 completed，执行失败时使用 failed。'
                '工作仍在进行时请继续执行；进度说明可写入日志，不能用 in_progress 结束本轮。'
                '不得自行代替用户确认，不得将等待确认标记为完成。'
            )
            if expected_session:
                prompt += self._directory_context(execution)
            prompt += final_instructions
        exec_args = ["exec"]
        if interactive:
            mode = self._preflight(executable, on_output)
            if expected_session:
                exec_args = resume_command(mode, expected_session)

        timeout = execution.get("timeout_seconds")
        deadline = time.monotonic() + timeout if timeout else None
        turn = state.get("turn", 0) + 1
        for attempt in range(2):
            output, session_id = self._run_cli(execution, on_output, executable, workspace, sandbox_mode,
                                               exec_args, expected_session, prompt, deadline)
            if not interactive:
                return output
            try:
                if not session_id:
                    raise RuntimeError("TRAE CLI JSONL 缺少可识别的 Session ID；请检查 thread.started/session.started 事件。")
                return parse_turn(output, session_id)
            except ProgressOnlyTurn as error:
                on_output(f"[Kestra Lite] 第 {turn} 轮最终回复：" + output[:12000])
                if attempt:
                    raise RuntimeError(f'第 {turn} 轮续跑后仍返回 in_progress，已停止任务。') from error
            except (ValueError, RuntimeError):
                on_output("[Kestra Lite] 未能解析交互结果，原始最终消息：" + output[:12000])
                raise
            if execution.get("should_cancel") and execution["should_cancel"]():
                raise AgentExecutionCancelled("Execution cancelled by user.")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"Task 超时：运行时间超过 {timeout} 秒。")
            expected_session = session_id
            exec_args = resume_command(mode, session_id)
            on_output(f"[Kestra Lite] 第 {turn} 轮收到进度状态 in_progress，在原会话中续跑一次。")
            prompt = ("平台续跑提示：请接着完成当前 Task 尚未完成的操作。先核对已有产物和已执行的步骤，"
                      "避免重复写入或重复执行。此消息不代表用户确认。"
                      + self._directory_context(execution) + final_instructions)

    def _run_cli(self, execution, on_output, executable, workspace, sandbox_mode, exec_args,
                 expected_session, prompt, deadline):
        session_id = None
        interactive = execution.get("interactive", False)
        with TemporaryDirectory(prefix="kestra-lite-") as directory:
            output_path = Path(directory) / "last-message.md"
            command = [
                executable,
                "--sandbox",
                sandbox_mode,
                "--ask-for-approval",
                "never",
                *exec_args,
                "--json",
                "--skip-git-repo-check",
                "--output-last-message",
                str(output_path),
                "-",
            ]
            if interactive:
                schema_path = Path(directory) / "turn-schema.json"
                schema_path.write_text(json.dumps(TURN_SCHEMA), encoding="utf-8")
                command[-1:-1] = ["--output-schema", str(schema_path)]
            env = os.environ.copy()
            base_url = web_base_url()
            env["KESTRA_LITE_EVENT_URL"] = (
                f"{base_url}/api/executions/{execution['id']}/events"
            )
            env["KESTRA_LITE_EVENT_TOKEN"] = execution["event_token"]
            env["KESTRA_LITE_TASK_RUN_ID"] = str(execution["task_run_id"])
            env["KESTRA_WORKSPACE"] = str(workspace)
            # Do not inherit a stale Scratch path from the host environment.
            env.pop("KESTRA_SCRATCH", None)
            if execution.get("scratch_path"):
                env["KESTRA_SCRATCH"] = execution["scratch_path"]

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
                stream_finished = False
                process_exit_at = None
                try:
                    process.stdin.write(prompt)
                    process.stdin.close()
                    while True:
                        if execution.get("should_cancel") and execution["should_cancel"]():
                            self._terminate_process(process)
                            raise AgentExecutionCancelled("Execution cancelled by user.")
                        if (
                            deadline is not None and time.monotonic() >= deadline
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
                            line = item.rstrip("\r\n")
                            on_output(line)
                            if interactive:
                                observed = session_from_event(line)
                                if observed:
                                    if (expected_session and observed != expected_session) or (session_id and observed != session_id):
                                        raise RuntimeError("TRAE CLI returned an unexpected session ID; stopped.")
                                    session_id = observed

                        process_return_code = process.poll()
                        if process_return_code is not None and reader.is_alive():
                            if process_exit_at is None:
                                process_exit_at = time.monotonic()
                            elif time.monotonic() - process_exit_at >= POST_EXIT_DRAIN_SECONDS:
                                raise RuntimeError(
                                    "TRAE CLI exited while child processes kept its output stream open."
                                )
                        else:
                            process_exit_at = None

                        if stream_finished and process_return_code is not None:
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
            return output, session_id

    @staticmethod
    def _preflight(executable, on_output):
        """Probe argument parsing with --help only; never start a model turn during detection."""
        def read_help(args):
            try:
                result = subprocess.run([executable, *args, "--help"], capture_output=True,
                                        text=True, encoding="utf-8", errors="replace", timeout=8)
            except (OSError, subprocess.SubprocessError) as error:
                raise RuntimeError("无法读取 TRAE CLI 帮助，请验证 CLI 版本及安装。") from error
            return result.returncode, result.stdout + "\n" + result.stderr

        code, exec_help = read_help(["exec"])
        if code or not has_exec_schema(exec_help):
            on_output("[Kestra Lite] exec --help：\n" + exec_help[:6000])
            raise RuntimeError("本机 traecli exec --help 未确认 --json / --output-schema，无法启动多轮交互。")
        _, global_help = read_help([])
        candidates = resume_candidates(exec_help, global_help)
        for mode in candidates:
            args = resume_command(mode, "kestra-help-probe")
            code, help_text = read_help(args)
            if code == 0 and has_exec_schema(help_text):
                on_output("[Kestra Lite] CLI 多轮交互参数预检通过：" + mode + "（仅验证帮助解析，实际恢复仍需验证）")
                return mode
        on_output("[Kestra Lite] exec --help：\n" + exec_help[:6000])
        on_output("[Kestra Lite] traecli --help：\n" + global_help[:6000])
        raise RuntimeError("本机 TRAE CLI 未确认支持非交互式 resume；已在首轮执行前停止。请查看日志中的 CLI 帮助。")

    @staticmethod
    def _terminate_process(process):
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
                if process.poll() is None:
                    try:
                        process.terminate()
                    except OSError:
                        pass
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            # The group may outlive its leader; always signal it again after the grace period.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if process.poll() is None:
                process.kill()
            process.wait()

    @staticmethod
    def _directory_context(execution):
        workspace = execution.get("workspace")
        scratch = execution.get("scratch_path")
        if not workspace:
            return ""
        context = (
            f"\n\n### 平台执行目录约定\nWorkspace（业务输出根目录）：{workspace}\n"
            "所有声明的输出文件、业务中间文档及交付物必须基于 Workspace 的绝对路径写入。"
            "即使进入源码目录执行命令，也不得改变输出根目录。Artifact 路径相对于 Workspace。"
            "归档文件不得修改。环境变量 KESTRA_WORKSPACE 指向该目录。"
        )
        if scratch:
            context += (
                f"\nScratch（临时资源目录）：{scratch}\n"
                "Git clone、临时下载、源码副本及非交付工具文件放入 Scratch；不要 clone 到 Workspace。"
                "环境变量 KESTRA_SCRATCH 指向该目录。多轮交互及任务重试期间保留所需资源，"
                "不要提前删除或移动 Scratch；最终清理由平台负责。"
                "若实际沙箱禁止写入 Scratch，请明确报告限制，不得自行放宽权限或将源码 clone 到 Workspace。"
            )
        return context

    @staticmethod
    def _build_prompt(execution, helper_command):
        dependency_outputs = execution.get("dependency_outputs", [])
        dependency_sections = []
        remaining_chars = 30000
        # Give every dependency a share of the inline budget; never omit its artifact references.
        for index, item in enumerate(dependency_outputs):
            budget = remaining_chars // (len(dependency_outputs) - index)
            text = str(item.get("text", ""))
            truncated = len(text) > budget
            text = text[:budget]
            dependency_sections.append(
                f"### 上游 Task：{item['name']}（{item['task_id']}）\n{text}"
                + ("\n[上游输出已截断，请按权限读取归档文件]" if truncated else "")
                + "\n" + "\n".join(f"归档文件：{file['name']} -> {file['path']}" for file in item.get("artifacts", []))
            )
            remaining_chars -= len(text)
        dependency_context = "\n\n".join(dependency_sections) or "当前 Task 没有显式上游依赖。"
        skill_path = str(execution.get("skill_path", "")).strip()
        skill_source = (
            f"平台已解析到本次执行使用的 Skill 文件：{skill_path}\n"
            "开始工作前必须先读取这个 SKILL.md，并严格遵循其中的流程、约束和输出要求。"
            "如果它引用 scripts/、references/ 或其他相对路径资源，必须以该 SKILL.md 所在目录为基准解析。运行脚本时保持本次 Execution 的工作目录，将任务输出写入工作区。"
            "不要只根据 Skill 名称推测其内容，也不要改用其他目录中的同名 Skill。"
            if skill_path else
            "请按 TRAE CLI 当前加载的 Skill 说明执行；如果无法确认 Skill 内容，先明确报告。"
        )
        revision = str(execution.get("revision_feedback", ""))
        revision_context = revision[:30000] + ("\n[上一版输出已截断]" if len(revision) > 30000 else "")
        revision_files = "\n".join(f"归档文件：{file['name']} -> {file['path']}" for file in execution.get("revision_artifacts", []))
        return f"""你正在 Kestra Lite 中执行一个独立 Workflow Task。

Task：{execution.get('task_name', execution['skill_name'])}
Skill：{execution['skill_name']}
{skill_source}
{TraeAdapter._directory_context(execution)}
用户任务：
{execution['prompt']}

上游 Task 输出：
{dependency_context}
人工退回修改上下文：
{revision_context or '无'}
{revision_files}

归档文件是已保存的上游结果，仅在现有沙箱权限允许时读取，不修改归档文件。
只完成当前 Task 的目标并返回非空最终结果。工作流调度由平台负责；
{("遵循 Skill 自身的人工确认要求，需要回复时暂停本轮并返回结构化等待状态。" if execution.get("interactive") else "人工确认由平台负责；不要自行等待人工输入。")}不要执行后续 Task。可以按 Skill 需要使用可用工具。
可选的进度和产物登记工具前缀：{helper_command}
- step-start --id <步骤 ID> --name <名称>，可带 --parent 和 --input-json
- step-complete --id <步骤 ID>，可带 --output-json
- step-fail --id <步骤 ID> --error <原因>
- log --message <日志>，可带 --step-id
- artifact --path <工作目录内文件>，可带 --name
这些事件仅用于展示，不参与 Workflow 调度。
"""
