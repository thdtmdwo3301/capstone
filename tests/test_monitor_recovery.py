"""Isolated fault injection: no real webcam, keyboard hooks or user logs."""
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import cv2
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from camera_reader import CameraReader
from config import Config
from event_logger import EventLogger
from exam_profiles import ExamProfile
from models import RiskEvent, VisionFrameResult
from monitor_health import MonitoringHealth
from operation_panel import OperationPanel
from proctor_link import ConnectionSettings, FrameSender, SupervisorServer
from reviewer_data import read_snapshot, save_decision
from review_control import ReviewControl, request_control
from risk_engine import RiskEngine
from supervisor import CameraTile
from typing_setup import TypingReference
from ui import render
from vision_monitor import VisionMonitor, Calibrator, MeasurementSmoother, SustainedEventTracker
import main as app


class CameraReaderTests(unittest.TestCase):
    def collect(self, reader, now):
        reader.read(now)
        deadline = time.monotonic() + 2
        while reader.results.empty() and time.monotonic() < deadline:
            time.sleep(.002)
        self.assertFalse(reader.results.empty())
        return reader.read(now)

    def test_temporary_failure_reopens_and_recovers(self):
        cap = MagicMock()
        picture = np.ones((30, 40, 3), np.uint8)
        cap.read.side_effect = [(False, None), (True, picture)]
        reader = CameraReader(cap, 0)
        try:
            self.assertIsNone(self.collect(reader, 100))
            self.assertTrue(reader.failed)
            reader.read(100.9)
            self.assertEqual(cap.read.call_count, 1)
            self.assertIs(self.collect(reader, 101), picture)
            self.assertFalse(reader.failed)
            cap.open.assert_called_once_with(0)
        finally: reader.close()

    def test_retries_are_bounded_until_manual_retry(self):
        cap = MagicMock(); cap.read.return_value = (False, None)
        reader = CameraReader(cap, 0)
        try:
            for now in range(100, 104): self.collect(reader, now)
            self.assertTrue(reader.exhausted)
            for now in range(104, 900): reader.read(now)
            self.assertEqual(cap.read.call_count, 4)
            self.assertEqual(cap.open.call_count, 3)
            reader.retry()
            self.collect(reader, 900)
            self.assertEqual(cap.read.call_count, 5)
        finally: reader.close()

    def test_blocked_native_read_does_not_block_poll_or_spawn_workers(self):
        gate = threading.Event(); entered = threading.Event()
        cap = MagicMock()
        def blocked():
            entered.set(); gate.wait(3); return False, None
        cap.read.side_effect = blocked
        reader = CameraReader(cap, 0)
        try:
            reader.read(100); self.assertTrue(entered.wait(1))
            start = time.perf_counter()
            for now in range(103, 200): reader.read(now)
            self.assertLess(time.perf_counter()-start, .1)
            self.assertTrue(reader.failed)
            reader.retry(); reader.read(200)
            cap.read.assert_called_once()
            start = time.perf_counter(); reader.close()
            self.assertLess(time.perf_counter()-start, .6)
            cap.release.assert_not_called()  # no concurrent release of a blocked driver
        finally:
            gate.set(); reader.thread.join(2)
        cap.release.assert_called_once()

    def test_driver_exception_is_a_retryable_failure(self):
        cap = MagicMock(); cap.read.side_effect = cv2.error('synthetic')
        reader = CameraReader(cap, 0)
        try:
            self.collect(reader, 100)
            self.assertTrue(reader.failed)
        finally: reader.close()


class HealthTests(unittest.TestCase):
    def test_quality_debounce_recovery_and_no_score_change(self):
        for kind in ('FACE_TOO_SMALL', 'POSE_UNAVAILABLE'):
            health = MonitoringHealth(); engine = RiskEngine(Config())
            engine.add(RiskEvent(100, 'vision', 'HEAD_AWAY', 51))
            before = (engine.total_points, engine.reviewed_points, dict(engine.ledger))
            bad = VisionFrameResult(calibration_ready=True, head_status=kind)
            good = VisionFrameResult(calibration_ready=True, head_status='CENTER')
            self.assertEqual(health.update(bad, 100), [])
            self.assertEqual(health.update(good, 101), [])
            health.update(bad, 102)
            self.assertEqual(health.update(bad, 103.99), [])
            events = health.update(bad, 104)
            self.assertEqual(health.video_status, kind)
            self.assertEqual(events[0].weight, 0)
            self.assertEqual(health.update(bad, 110), [])
            self.assertEqual(health.update(good, 111)[0].value, 'AVAILABLE')
            self.assertEqual(before, (engine.total_points, engine.reviewed_points, engine.ledger))

    def test_local_ui_quality_and_launch_failure_preserve_pending(self):
        stop = threading.Event(); panel = OperationPanel(stop, open_review=lambda: True)
        panel.root.withdraw()
        try:
            vision = VisionFrameResult(calibration_ready=True, head_status='POSE_UNAVAILABLE')
            engine = RiskEngine(Config(review_threshold=50))
            engine.add(RiskEvent(100, 'vision', 'HEAD_AWAY', 51)); engine.check_review()
            health = MonitoringHealth('POSE_UNAVAILABLE', True)
            keyboard = SimpleNamespace(hook_failed=False)
            panel.update_status(vision, engine, keyboard, health=health)
            self.assertIn('판단할 수 없습니다', panel.status.get())
            self.assertIn('감독관 확인 대기', panel.detail.get())
            self.assertIn('실행 실패', panel.detail.get())
            frame = np.zeros((480, 640, 3), np.uint8)
            render(frame, vision, engine, keyboard, None, [], 100, Config(), health=health)
            self.assertTrue(frame.any())
            health.video_status = 'CAMERA_READ_FAILED'
            panel.update_status(vision, engine, keyboard, health=health)
            self.assertEqual(panel.reset_button.cget('text'), '카메라 다시 연결')
            self.assertEqual((engine.total_points, engine.reviewed_points), (51, 0))
            self.assertFalse(stop.is_set())
        finally: panel.close()

    def test_suspending_vision_clears_only_transient_trackers(self):
        monitor = VisionMonitor.__new__(VisionMonitor)
        monitor.calibrator = Calibrator(Config())
        monitor.calibrator.ready = True
        monitor.calibrator.baseline = {'yaw': 3}
        monitor.smoother = MeasurementSmoother(.4)
        monitor.tracker = SustainedEventTracker()
        monitor.tracker.states = {'HEAD_AWAY': {'started': 10, 'emitted': True}}
        monitor.suspend()
        self.assertEqual(monitor.tracker.states, {})
        self.assertTrue(monitor.calibrator.ready)
        self.assertEqual(monitor.calibrator.baseline, {'yaw': 3})

    def test_technical_status_reaches_remote_without_points_or_stale_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            rootpath = Path(tmp)
            server = SupervisorServer(rootpath/'server', '127.0.0.1', 0).start()
            logger = EventLogger(rootpath/'client'/'events.csv', 100)
            engine = logger.engine = RiskEngine(Config())
            logger.write(RiskEvent(100, 'system', 'SESSION_START', 0, value=logger.session_id), 0, 'NORMAL')
            sender = FrameSender(ConnectionSettings(True, 1, server.code('127.0.0.1')), logger)
            root = tk.Tk(); root.withdraw(); tile = CameraTile(root, 1, lambda _: None)
            try:
                sender.submit(np.zeros((180, 320, 3), np.uint8)); sender.sync_once()
                for kind in ('FACE_TOO_SMALL', 'POSE_UNAVAILABLE', 'CAMERA_READ_FAILED', 'AVAILABLE'):
                    logger.write(RiskEvent(101, 'system', 'VIDEO_STATUS', 0, value=kind), 0, 'NORMAL')
                    sender.sync_once()
                    state = server.registry.list_seats()[1]
                    tile.show(state, time.monotonic())
                    self.assertEqual(state.snapshot.cumulative, 0)
                    self.assertEqual(state.blink_until, 0)
                    self.assertTrue(state.snapshot.latest.needs_review)
                    if kind == 'CAMERA_READ_FAILED':
                        self.assertFalse(any(tile.canvas.type(i)=='image' for i in tile.canvas.find_all()))
                        self.assertIn('카메라', tile.status.cget('text'))
                    else:
                        self.assertEqual(state.video_status, '' if kind=='AVAILABLE' else kind)
                self.assertEqual(engine.total_points, 0)
            finally:
                root.destroy(); sender.close(); server.close()


class CameraLoopTests(unittest.TestCase):
    def exercise(self, blocked=False, mode='operation'):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = replace(Config(), log_path=Path(tmp)/'events.csv', display_mode=mode, review_threshold=50)
            profile = ExamProfile('test', 'synthetic CBT', sys.executable)
            target = MagicMock(); target.alive.return_value = True
            cap = MagicMock(); cap.isOpened.return_value = True; cap.get.return_value = 30
            gate = threading.Event(); state = {'reads': 0, 'continued': False, 'stopped': False}
            captured_queues = []
            def keyboard_factory(output, *args):
                captured_queues.append(output); return MagicMock()
            def read():
                state['reads'] += 1
                target.stop.assert_not_called()
                if state['reads'] == 2:
                    if blocked: gate.wait(5)
                    return False, None
                return True, np.zeros((120, 160, 3), np.uint8)
            cap.read.side_effect = read
            vision = MagicMock()
            vision.process.side_effect = lambda *a: VisionFrameResult(calibration_ready=True,
                events=[RiskEvent(a[-1], 'vision', 'HEAD_AWAY', 51)] if vision.process.call_count==1 else [])
            real_control = None
            def make_controller(*args):
                nonlocal real_control
                real_control = ReviewControl(*args)
                real_poll = real_control.poll
                def poll():
                    snapshot = read_snapshot(cfg.log_path)
                    kinds = [e.kind for e in snapshot.events]
                    if 'CAMERA_READ_FAILED' in kinds:
                        target.stop.assert_not_called()
                        self.assertEqual(snapshot.cumulative, 51)
                        action = None
                        if not state['continued']:
                            action = '계속 응시'; state['continued'] = True
                            captured_queues[0].put(RiskEvent(time.monotonic(), 'keyboard', 'CTRL+C', 0))
                        elif not state['stopped'] and (blocked or 'CAMERA_RECOVERED' in kinds):
                            action = '시험 중단 결정'; state['stopped'] = True
                        if action:
                            saved = save_decision(snapshot, Path(tmp)/'reviews', reviewer='test', decision=action, reason='synthetic camera fault')
                            request_control(cfg.log_path, saved)
                            real_control.last_poll = -1
                    return real_poll()
                real_control.poll = poll
                return real_control
            panel = MagicMock(); panel.is_foreground.return_value=False; panel.take_reset_request.return_value=False
            popup = MagicMock(pid=-1); popup.poll.return_value=None
            start = time.monotonic()
            try:
                with ExitStack() as stack:
                    for name, result in [('Config',cfg), ('run_typing_setup',TypingReference(300)), ('ExamApplication',target),
                         ('VisionMonitor',vision), ('WindowActivityMonitor',MagicMock(focus_lost=False)),
                         ('ClipboardChangeMonitor',MagicMock()), ('ExitMonitor',MagicMock()), ('OperationPanel',panel), ('_open_reviewer',popup)]:
                        stack.enter_context(patch.object(app,name,return_value=result))
                    stack.enter_context(patch.object(app,'KeyboardMonitor',side_effect=keyboard_factory))
                    stack.enter_context(patch.object(app,'ReviewControl',side_effect=make_controller))
                    stack.enter_context(patch.object(app.cv2,'VideoCapture',return_value=cap))
                    for name in ('namedWindow','imshow','destroyAllWindows','waitKey'):
                        stack.enter_context(patch.object(app.cv2,name,return_value=-1))
                    stack.enter_context(patch.object(app,'_window_closed',return_value=False))
                    stack.enter_context(patch.object(app,'render'))
                    stack.enter_context(patch.object(app,'print_summary'))
                    stack.enter_context(patch.object(app.signal,'signal'))
                    stack.enter_context(patch.object(CameraReader,'READ_TIMEOUT', .05))
                    stack.enter_context(patch.object(CameraReader,'RETRY_DELAY', .05))
                    result = app.main(profile)
                self.assertLess(time.monotonic()-start, 4)
                self.assertEqual(result[1].action, 'stop')
                target.stop.assert_called_once()
                snapshot=read_snapshot(cfg.log_path)
                self.assertEqual((snapshot.cumulative,snapshot.latest.reviewed),(51,51))
                kinds=[e.kind for e in snapshot.events]
                self.assertEqual(kinds.count('CAMERA_READ_FAILED'),1)
                self.assertEqual(kinds.count('CAMERA_RECOVERED'),0 if blocked else 1)
                self.assertNotIn('FACE_MISSING', kinds)
                self.assertIn('CTRL+C', kinds)
                self.assertEqual(kinds.count('HEAD_AWAY'),1)
                self.assertEqual(snapshot.latest.row['Value'],'STOP')
                self.assertFalse(snapshot.warning)
                if mode=='operation': self.assertGreater(panel.pump.call_count,2)
            finally: gate.set()

    def test_temporary_fault_keeps_session_and_managed_app_until_human_stop(self):
        self.exercise()

    def test_blocked_camera_still_accepts_continue_and_stop(self):
        self.exercise(blocked=True)

    def test_exhibition_temporary_fault_keeps_session(self):
        self.exercise(mode='exhibition')


if __name__ == '__main__': unittest.main()
