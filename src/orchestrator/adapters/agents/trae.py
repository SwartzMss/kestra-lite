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

    from orchestrator.adapters.agents.prompt import _directory_context, _build_prompt
    _directory_context = staticmethod(_directory_context)
    _build_prompt = staticmethod(_build_prompt)
