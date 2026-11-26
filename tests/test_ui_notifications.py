from __future__ import annotations

import copy
import sys
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import Config
from models import RiskEvent, VisionFrameResult
from risk_engine import RiskEngine
from ui import render


class NotificationUITests(unittest.TestCase):
    def setUp(self):
        self.config = Config(test_mode=False)
        self.engine = RiskEngine(self.config)
        self.vision = VisionFrameResult(calibration_ready=True)
        self.keyboard = SimpleNamespace(hook_failed=False)
        self.window = SimpleNamespace()
        self.recent = deque(maxlen=20)

    def accept(self, event):
        accepted, _ = self.engine.add(event)
        self.recent.extend(accepted)

    def picture(self, now, shape=(480, 640, 3)):
        frame = np.full(shape, 51, dtype=np.uint8)
        render(frame, self.vision, self.engine, self.keyboard, self.window,
               self.recent, now, self.config)
        return frame

    def test_normal_view_has_no_permanent_text_in_either_mode(self):
        for mode in (False, True):
            with self.subTest(test_mode=mode):
                self.config = Config(test_mode=mode)
                self.engine = RiskEngine(self.config)
                self.assertTrue(np.all(self.picture(100) == 51))

    def test_scored_event_shows_for_six_seconds_without_mutating_scores(self):
        self.accept(RiskEvent(100, 'vision', 'HEAD_AWAY', 7, confidence=.5))
        before = copy.deepcopy(self.engine.__dict__)
        self.assertFalse(np.all(self.picture(100) == 51))
        self.assertFalse(np.all(self.picture(105.999) == 51))
        self.assertTrue(np.all(self.picture(106) == 51))
        self.assertEqual(self.engine.__dict__, before)

    def test_unaccepted_and_zero_contribution_events_do_not_warn(self):
        for mode in (False, True):
            for event in (
                RiskEvent(100, 'keyboard', 'CTRL+C', 99),
                RiskEvent(100, 'vision', 'HEAD_AWAY', 7, confidence=0),
                RiskEvent(100, 'typing', 'TYPING_SPEED_SPIKE', 7),
            ):
                with self.subTest(test_mode=mode, kind=event.kind):
                    self.config = Config(test_mode=mode)
                    self.engine = RiskEngine(self.config)
                    self.engine.add(event)
                    # Deliberately retain the raw weight: the accepted ledger is
                    # authoritative for whether any points were actually added.
                    self.recent = deque([event])
                    self.assertTrue(np.all(self.picture(101) == 51))
        self.engine = RiskEngine(self.config)
        self.recent = deque([RiskEvent(100, 'vision', 'HEAD_AWAY', 7)])
        self.assertTrue(np.all(self.picture(101) == 51))

    def test_zero_point_observation_does_not_hide_a_recent_scored_event(self):
        self.accept(RiskEvent(100, 'vision', 'HEAD_AWAY', 7))
        first = self.picture(100)
        self.accept(RiskEvent(101, 'keyboard', 'CTRL+V', 0))
        np.testing.assert_array_equal(first, self.picture(101))

    def test_future_event_is_not_displayed_early(self):
        self.accept(RiskEvent(100, 'vision', 'HEAD_AWAY', 7))
        self.assertTrue(np.all(self.picture(99) == 51))
        self.assertFalse(np.all(self.picture(100) == 51))

    def test_duplicate_delivery_does_not_extend_the_notice(self):
        event = RiskEvent(100, 'vision', 'HEAD_AWAY', 7)
        self.accept(event)
        self.accept(event)
        self.recent.append(event)
        self.assertEqual(self.engine.total_points, 7)
        self.assertTrue(np.all(self.picture(106) == 51))

    def test_pending_review_remains_visible_after_decay_until_explicit_review(self):
        self.accept(RiskEvent(100, 'vision', 'HEAD_AWAY', 120))
        self.engine.check_review()
        self.engine.refresh(130)
        self.assertEqual(self.engine.score, 0)
        self.assertEqual(self.engine.total_points, 120)
        self.assertFalse(np.all(self.picture(130) == 51))
        self.assertTrue(self.engine.review_pending)
        self.engine.mark_reviewed(self.engine.ledger[self.recent[0].event_id][0], 120)
        self.assertTrue(np.all(self.picture(130) == 51))

    def test_calibration_and_monitoring_failure_keep_necessary_guidance(self):
        self.vision.calibration_ready = False
        self.assertFalse(np.all(self.picture(100) == 51))
        self.vision.calibration_ready = True
        self.keyboard.hook_failed = True
        self.assertFalse(np.all(self.picture(100) == 51))

    def test_multiple_notices_fit_small_and_large_frames(self):
        self.accept(RiskEvent(100, 'vision', 'HEAD_AWAY', 120))
        self.engine.check_review()
        self.keyboard.hook_failed = True
        self.vision.calibration_ready = False
        for shape in ((120, 160, 3), (240, 320, 3), (480, 640, 3), (720, 1280, 3)):
            with self.subTest(shape=shape):
                result = self.picture(101, shape)
                self.assertEqual(result.shape, shape)
                self.assertEqual(result.dtype, np.uint8)
                self.assertFalse(np.all(result == 51))


if __name__ == '__main__':
    unittest.main()
