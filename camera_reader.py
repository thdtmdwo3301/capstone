"""One bounded camera worker; a stalled driver must not block review or input."""
from __future__ import annotations

import queue
import threading
import cv2


class CameraReader:
    READ_TIMEOUT = 2.0
    RETRY_DELAY = 1.0
    MAX_RETRIES = 3

    def __init__(self, capture, source):
        self.capture, self.source = capture, source
        self.commands = queue.Queue(maxsize=1)
        self.results = queue.Queue(maxsize=1)
        self.stopped = threading.Event()
        self.busy = False
        self.started_at = 0.0
        self.next_attempt = 0.0
        self.failures = 0
        self.failed = False
        self.thread = threading.Thread(target=self._run, name='exam-camera', daemon=True)
        self.thread.start()

    @property
    def exhausted(self):
        return self.failures > self.MAX_RETRIES

    def _run(self):
        try:
            while not self.stopped.is_set():
                try:
                    reopen = self.commands.get(timeout=.1)
                except queue.Empty:
                    continue
                if self.stopped.is_set():
                    break
                try:
                    if reopen:
                        self.capture.release()
                        self.capture.open(self.source)
                    ok, frame = self.capture.read()
                    ok = bool(ok and frame is not None and frame.size)
                except (cv2.error, OSError):
                    ok, frame = False, None
                self.results.put((ok, frame))
        finally:
            self.capture.release()

    def read(self, now):
        """Return a fresh frame or None; there is never a second concurrent read."""
        try:
            ok, frame = self.results.get_nowait()
        except queue.Empty:
            if self.busy and now - self.started_at >= self.READ_TIMEOUT:
                self.failed = True
            if not self.busy and not self.exhausted and now >= self.next_attempt:
                self.busy = True
                self.started_at = now
                self.commands.put_nowait(self.failed)
            return None
        self.busy = False
        if ok:
            self.failed = False
            self.failures = 0
            return frame
        self.failed = True
        self.failures += 1
        self.next_attempt = now + self.RETRY_DELAY
        return None

    def retry(self):
        # A blocked native read cannot safely be killed or released concurrently.
        # Keep the same worker; retry begins after that read returns.
        self.failures = 0
        self.next_attempt = 0.0

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=.25)
