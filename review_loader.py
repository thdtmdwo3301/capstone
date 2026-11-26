"""Read/validate snapshots off the Tk thread; never mutate review cutoffs."""
import queue
import threading
from reviewer_data import read_snapshot


class SnapshotLoader:
    def __init__(self):
        self.results = queue.Queue()
        self.thread = None

    def request(self, path, token, previous_signature=None):
        if self.thread is not None and self.thread.is_alive():
            return False
        def run():
            try:
                stat = path.stat() if path.exists() else None
                signature = (str(path), stat.st_size, stat.st_mtime_ns) if stat else (str(path), None)
                snapshot = read_snapshot(path) if signature != previous_signature else None
                self.results.put((token, signature, snapshot, None))
            except (OSError, ValueError, UnicodeError) as error:
                self.results.put((token, None, None, str(error)))
        self.thread = threading.Thread(target=run, name='review-log-reader', daemon=True)
        self.thread.start()
        return True

    def take(self):
        try:
            return self.results.get_nowait()
        except queue.Empty:
            return None
