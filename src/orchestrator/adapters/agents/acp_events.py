"""Bounded bridge from ACP callbacks to synchronous event persistence."""
import queue
import threading


class EventSink:
    def __init__(self, callback, capacity=512):
        self.callback = callback
        self.queue = queue.Queue(maxsize=capacity)
        self.closed = threading.Event()
        self.abort = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._write, daemon=True, name="kestra-acp-events")

    def _write(self):
        try:
            while not self.abort.is_set() and (not self.closed.is_set() or not self.queue.empty()):
                try:
                    line = self.queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                self.callback(line)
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
            self.error = RuntimeError("ACP event queue is full; task stopped rather than silently dropping events")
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
