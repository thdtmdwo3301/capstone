"""Keep destroyed startup Tk resources off worker-thread garbage collection."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


@unittest.skipUnless(os.name == "nt", "Windows Tk startup regression")
class TkStartupTests(unittest.TestCase):
    def test_destroyed_setup_interpreter_is_collected_before_worker_gc(self):
        # Tcl aborts the entire process on an off-thread interpreter deletion,
        # so exercise the real Tk lifetime in a disposable child process.
        code = textwrap.dedent("""
            import gc
            import tempfile
            import threading
            import tkinter as tk
            from pathlib import Path
            from unittest.mock import patch
            import main as app
            from config import Config
            from typing_setup import TypingReference

            class ProbeFinished(Exception):
                pass

            def setup(_config):
                root = tk.Tk()
                root.withdraw()
                retained = {'root': root, 'variable': tk.StringVar(master=root)}
                retained['cycle'] = retained
                root.destroy()
                return TypingReference(300)

            def first_worker(_config):
                worker = threading.Thread(target=gc.collect)
                worker.start()
                worker.join(timeout=5)
                assert not worker.is_alive()
                raise ProbeFinished()

            gc.disable()
            with tempfile.TemporaryDirectory() as temporary:
                config = Config(log_path=Path(temporary) / 'events.csv')
                with patch.object(app, 'Config', return_value=config), \\
                     patch.object(app, 'run_typing_setup', side_effect=setup), \\
                     patch.object(app, 'VisionMonitor', side_effect=first_worker), \\
                     patch.object(app.cv2, 'destroyAllWindows'):
                    try:
                        app.main()
                    except ProbeFinished:
                        pass
                    else:
                        raise AssertionError('Startup probe did not run')
            print('TK_STARTUP_SAFE')
        """)
        result = subprocess.run([sys.executable, '-X', 'utf8', '-c', code],
                                cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('TK_STARTUP_SAFE', result.stdout)


if __name__ == '__main__':
    unittest.main()
