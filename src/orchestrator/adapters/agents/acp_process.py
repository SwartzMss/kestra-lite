"""Own the ACP process tree, including descendants on Windows."""
import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time

# Wait for the parent to assign this launcher to a Job Object before launching
# TRAE. Read exactly one byte, without buffering or consuming ACP frames.
_WINDOWS_LAUNCHER = (
    "import os, subprocess, sys; "
    "os.setmode(0, os.O_BINARY) if hasattr(os, 'setmode') else None; "
    "sys.exit(subprocess.call(sys.argv[1:]) if os.read(0, 1) == b'G' else 1)"
)


class WindowsJob:
    def __init__(self, pid):
        import ctypes as c
        from ctypes import wintypes as w

        class BasicLimit(c.Structure):
            _fields_ = [("PerProcessUserTimeLimit", c.c_int64),
                        ("PerJobUserTimeLimit", c.c_int64), ("LimitFlags", w.DWORD),
                        ("MinimumWorkingSetSize", c.c_size_t), ("MaximumWorkingSetSize", c.c_size_t),
                        ("ActiveProcessLimit", w.DWORD), ("Affinity", c.c_size_t),
                        ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

        class IoCounters(c.Structure):
            _fields_ = [(name, c.c_uint64) for name in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimit(c.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", c.c_size_t), ("JobMemoryLimit", c.c_size_t),
                        ("PeakProcessMemoryUsed", c.c_size_t), ("PeakJobMemoryUsed", c.c_size_t)]

        api = c.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
        api.CreateJobObjectW.restype = w.HANDLE
        api.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
        api.SetInformationJobObject.restype = w.BOOL
        api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        api.OpenProcess.restype = w.HANDLE
        api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        api.AssignProcessToJobObject.restype = w.BOOL
        api.CloseHandle.argtypes = [w.HANDLE]
        api.CloseHandle.restype = w.BOOL
        self.api = api
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        try:
            limit = ExtendedLimit()
            limit.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(self.handle, 9, c.byref(limit), c.sizeof(limit)):
                raise c.WinError(c.get_last_error())
            process = api.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
            if not process:
                raise c.WinError(c.get_last_error())
            try:
                if not api.AssignProcessToJobObject(self.handle, process):
                    raise c.WinError(c.get_last_error())
            finally:
                api.CloseHandle(process)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


class AgentProcess:
    def __init__(self, proc, job=None):
        self.proc = proc
        self.job = job

    @classmethod
    async def start(cls, command, *, cwd, env):
        windows = os.name == "nt"
        args = command
        if windows:
            # A venv's python.exe can spawn the real interpreter before the
            # redirector is assigned to the Job. Gate the real interpreter.
            interpreter = getattr(sys, "_base_executable", None) or sys.executable
            args = [interpreter, "-I", "-S", "-c", _WINDOWS_LAUNCHER, *command]
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if windows else {"start_new_session": True}
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024, **options)
        owner = cls(proc)
        if windows:
            try:
                owner.job = WindowsJob(proc.pid)
                proc.stdin.write(b"G")
                await proc.stdin.drain()
            except BaseException:
                await owner.stop()
                raise
        return owner

    async def stop(self, graceful=False):
        proc = self.proc
        clean = False
        try:
            if proc.stdin:
                proc.stdin.close()
            if graceful:
                # asyncio Process.wait may also wait for pipes held by descendants.
                # Observe leader exit independently of pipe EOF.
                deadline = time.monotonic() + 10
                while proc.returncode is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                clean = proc.returncode == 0
        finally:
            try:
                if self.job is not None:
                    self.job.close()
                elif os.name != "nt":
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGTERM)
                    await asyncio.sleep(0.2)
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                await asyncio.wait_for(proc.wait(), 5)
            finally:
                if self.job is not None:
                    self.job.close()
        if graceful and not clean:
            raise RuntimeError("TRAE ACP did not exit cleanly; session persistence is not guaranteed.")
