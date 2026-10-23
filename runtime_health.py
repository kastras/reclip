import threading
import time


class TelegramHealth:
    def __init__(self):
        self.lock = threading.Lock()
        self.heartbeat = None
        self.poll_activity = None
        self.poll_error = None
        self.running = False
        self.handling_since = None

    def tick(self, running):
        with self.lock:
            self.heartbeat = time.monotonic()
            self.running = running

    def polled(self, error=None):
        with self.lock:
            self.poll_activity = time.monotonic()
            self.poll_error = error

    def handling(self, active):
        with self.lock:
            self.handling_since = time.monotonic() if active else None

    def status(self, enabled, thread, handler_timeout=900):
        if not enabled:
            return "disabled", True
        if thread is None or not thread.is_alive():
            return "thread_stopped", False
        now = time.monotonic()
        with self.lock:
            if self.heartbeat is None:
                return "starting", False
            if now - self.heartbeat > 60:
                return "loop_stalled", False
            if not self.running:
                return "polling_stopped", False
            if self.handling_since is not None and now - self.handling_since > handler_timeout:
                return "handler_stalled", False
            if self.poll_activity is None or now - self.poll_activity > 120:
                return "polling_stalled", False
            if self.poll_error:
                return self.poll_error, self.poll_error == "connection_error"
        return "ok", True
