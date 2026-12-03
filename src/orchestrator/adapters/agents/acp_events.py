"""Bounded bridges between ACP callbacks and synchronous platform I/O."""
import json
import queue
import sqlite3
import threading


class CancelMonitor:
    """Never query SQLite on the ACP event-loop thread."""
    def __init__(self, callback, interval=0.2, max_busy_attempts=5):
        self.callback = callback or (lambda: False)
        self.interval = interval
        self.max_busy_attempts = max_busy_attempts
        self.closed = threading.Event()
        self.cancelled = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._poll, daemon=True, name="kestra-acp-cancel")

    def _poll(self):
        try:
            busy_attempts = 0
            while not self.closed.is_set():
                try:
                    cancelled = self.callback()
                except sqlite3.OperationalError as error:
                    message = str(error).lower()
                    busy_attempts += 1
                    if (("locked" not in message and "busy" not in message)
                            or busy_attempts >= self.max_busy_attempts):
                        raise
                    self.closed.wait(self.interval)
                    continue
                busy_attempts = 0
                if cancelled:
                    self.cancelled.set()
                    return
                self.closed.wait(self.interval)
        except Exception as error:
            self.error = error

    def check(self):
        if self.error is not None:
            raise RuntimeError("ACP cancellation status query failed") from self.error
        return self.cancelled.is_set()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.closed.set()
        self.thread.join(0.5)


class EventSink:
    """Bound diagnostic memory; preserve lifecycle events or fail explicitly."""
    def __init__(self, callback, capacity=512):
        self.callback = callback
        self.queue = queue.Queue(maxsize=capacity)
        self.closed = threading.Event()
        self.abort = threading.Event()
        self.error = None
        self.dropped = 0
        self.thread = threading.Thread(target=self._write, daemon=True, name="kestra-acp-events")

    def _write(self):
        try:
            while not self.abort.is_set() and (not self.closed.is_set() or not self.queue.empty()):
                try:
                    line = self.queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                batch = [line]
                for _ in range(31):
                    try:
                        batch.append(self.queue.get_nowait())
                    except queue.Empty:
                        break
                write_batch = getattr(self.callback, "write_batch", None)
                if write_batch is not None:
                    write_batch(batch)
                else:
                    for line in batch:
                        if self.abort.is_set():
                            return
                        self.callback(line)
            if not self.abort.is_set() and self.dropped:
                self.callback(json.dumps({"type": "agent.log",
                    "text": f"[Kestra Lite] 已省略 {self.dropped} 条高频诊断日志；最终结果未截断。"}))
        except Exception as error:
            self.error = error

    def check(self):
        if self.error is not None:
            raise RuntimeError("ACP event persistence failed") from self.error

    def emit(self, line):
        self.check()
        if self.closed.is_set():
            raise RuntimeError("ACP event sink is closed")
        try:
            self.queue.put_nowait(line)
        except queue.Full:
            try:
                kind = json.loads(line).get("type")
            except (ValueError, AttributeError):
                kind = None
            if kind in {"agent.message.delta", "agent.log", "agent.tool.updated", "agent.plan.updated"}:
                self.dropped += 1
                return
            self.error = RuntimeError("ACP event queue is full; lifecycle event cannot be persisted")
            self.check()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed.set()
        self.thread.join(20)
        if self.thread.is_alive():
            self.abort.set()
            if exc_type is None:
                raise RuntimeError("ACP event persistence did not finish before deadline")
        elif exc_type is None:
            self.check()
