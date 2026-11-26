"""Display modes use isolated data and never start a real camera or keyboard hook."""
from __future__ import annotations

import queue
import sys
import tempfile
import threading
import tkinter as tk
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import Config
from exam_profiles import ExamProfile, LaunchSelection, LaunchWindow
from proctor_link import ConnectionSettings
from exit_monitor import ExitMonitor
from keyboard_monitor import KeyboardMonitor, keyboard
from main import _reset_calibration, run_application
from models import RiskEvent, VisionFrameResult
from operation_panel import OperationPanel
from risk_engine import RiskEngine


class DisplayModeTests(unittest.TestCase):
    def test_display_mode_does_not_change_detection_or_scoring_configuration(self):
        for scoring_test_mode in (True, False):
            exhibition = Config(test_mode=scoring_test_mode, display_mode='exhibition')
            operation = Config(test_mode=scoring_test_mode, display_mode='operation')
            self.assertEqual(asdict(exhibition) | {'display_mode': 'operation'}, asdict(operation))
            self.assertTrue(exhibition.show_monitor_window)
            self.assertFalse(operation.show_monitor_window)
        with self.assertRaises(ValueError):
            Config(display_mode='typo')

    def test_operation_escape_and_modified_escape_do_not_stop_monitoring(self):
        stop = threading.Event()
        monitor = KeyboardMonitor(queue.Queue(), stop, Config(display_mode='operation'))
        poller = ExitMonitor(stop, monitor)
        for keys in ((keyboard.Key.esc,), (keyboard.Key.ctrl_l, keyboard.Key.shift, keyboard.Key.esc)):
            for key in keys:
                monitor._on_press(key)
            for key in reversed(keys):
                monitor._on_release(key)
            self.assertFalse(stop.is_set())
        with patch('exit_monitor.key_down', return_value=True) as down:
            poller.poll()
            down.assert_not_called()
        with patch.object(poller.thread, 'start') as start:
            poller.start()
            start.assert_not_called()
        self.assertFalse(stop.is_set())

    def test_recalibration_preserves_c_b_and_ledger(self):
        engine = RiskEngine(Config(display_mode='operation'))
        engine.add(RiskEvent(10, 'vision', 'HEAD_AWAY', 51))
        engine.mark_reviewed(len(engine.ledger), engine.total_points)
        engine.add(RiskEvent(20, 'vision', 'HEAD_AWAY', 30))
        before = (engine.total_points, engine.reviewed_points, tuple(engine.ledger))
        vision, logger = MagicMock(), MagicMock()
        _reset_calibration(vision, engine, logger)
        self.assertEqual(before, (engine.total_points, engine.reviewed_points, tuple(engine.ledger)))
        vision.reset_calibration.assert_called_once()
        self.assertEqual(logger.write.call_args.args[0].kind, 'CALIBRATION_MANUAL_RESET')

    def test_launch_choice_and_mode_survive_human_retest(self):
        profile = ExamProfile('test', 'synthetic CBT', sys.executable)
        controller = MagicMock()
        with patch('main.choose_launch', return_value=LaunchSelection(profile, 'operation')), \
             patch('main.main', side_effect=[(controller, SimpleNamespace(action='restart')), None]) as run:
            run_application()
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs, {'profile': profile, 'display_mode': 'operation'})
        controller.complete.assert_called_once()


class OperationPanelTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.opener = MagicMock(return_value=True)
        self.panel = OperationPanel(self.stop, open_review=self.opener, profile_name='synthetic CBT')
        self.panel.root.withdraw()

    def tearDown(self):
        self.panel.close()

    def test_close_minimizes_and_only_explicit_confirmation_stops(self):
        with patch.object(self.panel.root, 'iconify') as iconify:
            self.panel.root.tk.call(self.panel.root.protocol('WM_DELETE_WINDOW'))
            iconify.assert_called_once()
        self.assertFalse(self.stop.is_set())
        self.panel.request_stop()
        self.assertFalse(self.stop.is_set())
        self.panel.cancel_stop()
        self.panel.request_stop()
        self.assertFalse(self.stop.is_set())
        self.panel.request_stop()
        self.assertTrue(self.stop.is_set())

    def test_status_reset_and_review_controls_do_not_complete_review(self):
        engine = RiskEngine(Config(review_threshold=50, display_mode='operation'))
        engine.add(RiskEvent(10, 'vision', 'HEAD_AWAY', 51))
        engine.check_review()
        engine.refresh(40)
        self.panel.update_status(VisionFrameResult(calibration_ready=True), engine, SimpleNamespace(hook_failed=False))
        self.assertEqual(self.panel.status.get(), '감독관 확인 대기')
        self.panel._open_review()
        self.opener.assert_called_once()
        self.panel._request_reset()
        self.assertTrue(self.panel.take_reset_request())
        self.assertFalse(self.panel.take_reset_request())
        self.assertTrue(engine.review_pending)
        self.assertEqual(engine.reviewed_points, 0)
        self.assertEqual(engine.total_points, 51)
        self.assertFalse(self.stop.is_set())

    def test_foreground_operator_query_does_not_call_tk_from_worker(self):
        with patch('operation_panel.os.name', 'nt'), \
             patch('operation_panel.foreground_details', return_value=('control', 'python.exe', self.panel.pid)):
            result = []
            worker = threading.Thread(target=lambda: result.append(self.panel.is_foreground()))
            worker.start(); worker.join(timeout=2)
            self.assertEqual(result, [True])
        with patch('operation_panel.os.name', 'nt'), \
             patch('operation_panel.foreground_details', return_value=('exam', 'exam.exe', -1)):
            self.assertFalse(self.panel.is_foreground())

    def test_calibration_video_closes_on_ready_and_reopens_only_for_recalibration(self):
        engine = RiskEngine(Config(display_mode='operation'))
        engine.add(RiskEvent(10, 'vision', 'HEAD_AWAY', 51))
        before = (engine.total_points, engine.reviewed_points, tuple(engine.ledger))
        keyboard = SimpleNamespace(hook_failed=False)
        frame = np.full((240, 320, 3), 30, dtype=np.uint8)
        original = frame.copy()
        pending = VisionFrameResult(calibration_progress=.5, bbox=(20, 20, 180, 200))
        self.panel.update_status(pending, engine, keyboard, frame=frame)
        first = self.panel.calibration_window
        self.assertIsNotNone(first)
        self.panel.pump()
        self.panel.update_status(pending, engine, keyboard, frame=frame)
        self.assertIs(self.panel.calibration_window, first)
        self.assertIn('50%', self.panel.calibration_hint.get())
        np.testing.assert_array_equal(frame, original)
        ready = VisionFrameResult(calibration_ready=True)
        self.panel.update_status(ready, engine, keyboard, frame=frame)
        self.assertIsNone(self.panel.calibration_window)
        self.assertFalse(first.winfo_exists())
        self.assertTrue(self.panel.root.winfo_exists())
        self.assertEqual(self.panel.status.get(), '감시 중')
        self.panel.update_status(ready, engine, keyboard, frame=frame)
        self.assertIsNone(self.panel.calibration_window)
        self.panel._request_reset()
        self.assertTrue(self.panel.take_reset_request())
        self.panel.update_status(pending, engine, keyboard, frame=frame)
        self.assertIsNotNone(self.panel.calibration_window)
        self.assertIsNot(self.panel.calibration_window, first)
        self.assertFalse(self.stop.is_set())
        self.assertEqual(before, (engine.total_points, engine.reviewed_points, tuple(engine.ledger)))

    def test_calibration_window_x_and_panel_cleanup_do_not_acknowledge_review(self):
        engine = RiskEngine(Config(display_mode='operation', review_threshold=50))
        engine.add(RiskEvent(10, 'vision', 'HEAD_AWAY', 51))
        engine.check_review()
        self.panel.update_status(VisionFrameResult(), engine, SimpleNamespace(hook_failed=False),
                                 frame=np.zeros((120, 160, 3), dtype=np.uint8))
        preview = self.panel.calibration_window
        with patch.object(preview, 'iconify') as minimize:
            preview.protocol('WM_DELETE_WINDOW', preview.iconify)
            preview.tk.call(preview.protocol('WM_DELETE_WINDOW'))
            minimize.assert_called_once()
        self.assertFalse(self.stop.is_set())
        self.assertTrue(engine.review_pending)
        self.assertEqual(engine.reviewed_points, 0)
        self.panel.close()
        self.assertIsNone(self.panel.calibration_window)

    def test_stop_control_remains_visible_with_confirmation(self):
        self.panel.root.deiconify()
        self.panel.request_stop()
        self.panel.pump()
        root = self.panel.root
        button = self.panel.stop_button
        self.assertGreater(button.winfo_height(), 20)
        self.assertLessEqual(button.winfo_rooty()+button.winfo_height(), root.winfo_rooty()+root.winfo_height())
        self.assertFalse(self.stop.is_set())


class LaunchWindowTests(unittest.TestCase):
    def test_choice_saves_existing_profile_rules_and_passes_selected_mode(self):
        for mode in ('exhibition', 'operation'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                rule = {'executable': sys.executable, 'title_keywords': ['allowed terminal']}
                profile = ExamProfile('test', 'synthetic CBT', sys.executable,
                                      working_directory=tmp, allowed_windows=(rule,))
                root = tk.Tk(); root.withdraw()
                try:
                    with patch('exam_profiles.load_connection', return_value=ConnectionSettings()), \
                         patch('exam_profiles.BASE_DIR', Path(tmp)), \
                         patch('exam_profiles.load_profiles', return_value=[profile]), \
                         patch('exam_profiles.save_profiles') as save:
                        window = LaunchWindow(root)
                        window.mode.set(mode)
                        window.save(start=True)
                    self.assertEqual(window.result, LaunchSelection(profile, mode))
                    self.assertEqual(save.call_args.args[0][0].allowed_windows, (rule,))
                finally:
                    if window.result is None:
                        root.destroy()


if __name__ == '__main__':
    unittest.main()
