"""Nonblocking proctor notification; closing a window never acknowledges evidence."""
from __future__ import annotations

import json
import os
import time
import subprocess

from models import RiskEvent
from activity_monitor import foreground_details


def _restore_review_window(pid):
    """Restore only a window owned by our live reviewer process (Windows)."""
    if os.name != 'nt':
        return
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]

    @callback_type
    def visit(hwnd, _param):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            user32.ShowWindowAsync(hwnd, 9)  # SW_RESTORE, including minimized windows
            user32.SetForegroundWindow(hwnd)
            return False
        return True
    user32.EnumWindows(visit, 0)


class ReviewSession:
    def __init__(self, engine, logger, controller, opener):
        self.engine, self.logger, self.controller, self.opener = engine, logger, controller, opener
        self.process = None
        self.opened_generation = 0
        self.open_failed = False
        self.next_open_attempt = 0.0
        self.last_status = -float('inf')
        self.operator_was_active = False
        self.remote_active = lambda: False
        self.remote_was_active = False
        self.last_alert_at = None
        self.last_alert_points = 0.0

    def log(self, kind, value='', **context):
        self.logger.write(RiskEvent(time.monotonic(), 'system', kind, 0, value=value,
                                   context=json.dumps(context, ensure_ascii=False)),
                          self.engine.score, self.engine.state)

    def operator_active(self):
        return bool(self.process is not None and self.process.poll() is None
                    and foreground_details()[2] == self.process.pid)

    def open_window(self, now=None):
        """Reuse a live window; retry failed launches and reopen on a new alert."""
        now = time.monotonic() if now is None else now
        self.next_open_attempt = now + 5.0
        if self.process is not None and self.process.poll() is None:
            _restore_review_window(self.process.pid)
        else:
            try:
                self.process = self.opener(self.logger.session_path, control_log_path=self.logger.path)
            except OSError:
                self.process = None
        if self.process is None:
            if not self.open_failed:
                self.log('REVIEW_WINDOW_FAILED', context='확인 대기 유지; 5초 간격 재시도')
            self.open_failed = True
            self.opened_generation = 0
            return False
        if self.open_failed:
            self.log('REVIEW_WINDOW_RECOVERED', context='감독관 창 실행 성공; 검토 완료 아님')
        self.open_failed = False
        self.next_open_attempt = 0.0
        if self.engine.review_pending:
            self.opened_generation = self.engine.review_generation
        return True

    def _notify(self, now, reason):
        """A fresh delivery ID, never a fresh scoring event or review scope."""
        engine = self.engine
        self.log('REVIEW_REQUESTED', str(engine.review_generation),
                 reason=reason, reminder=reason != 'initial',
                 threshold=engine.config.review_threshold, cumulative=engine.total_points,
                 reviewed=engine.reviewed_points, through=engine.reviewed_sequence,
                 additional_points=max(0.0, engine.total_points-self.last_alert_points)
                 if self.last_alert_at is not None else 0.0)
        self.last_alert_at = now
        self.last_alert_points = engine.total_points
        self.opened_generation = 0

    def tick(self, now):
        engine = self.engine
        operator = self.operator_active()
        if operator != self.operator_was_active:
            self.operator_was_active = operator
            self.log('PROCTOR_FOCUS_ENTER' if operator else 'PROCTOR_FOCUS_LEAVE',
                     context='자동 실행한 감독관 창의 키 입력·창 이탈 시간 제외; 영상 감시는 유지')
        remote = bool(self.remote_active())
        if engine.check_review():
            self._notify(now, 'initial')
        elif engine.review_pending:
            # Also support a session whose engine was marked pending before attachment.
            if self.last_alert_at is None:
                self._notify(now, 'initial')
            else:
                elapsed = now-self.last_alert_at
                score_due = engine.total_points-self.last_alert_points >= engine.config.review_reminder_points
                time_due = elapsed >= engine.config.review_reminder_sec
                if elapsed >= engine.config.review_reminder_min_sec and (score_due or time_due):
                    self._notify(now, 'score' if score_due else 'time')
        else:
            self.last_alert_at = None
        if self.remote_was_active and not remote and engine.review_pending:
            self.opened_generation = 0  # Restore local delivery when the remote link disappears.
        self.remote_was_active = remote
        if engine.review_pending and self.opened_generation != engine.review_generation and not remote:
            if now >= self.next_open_attempt:
                self.open_window(now)
        if now - self.last_status >= 1.0:
            self.last_status = now
            self.log('SCORE_STATUS')

    def apply(self, command):
        """Return True only for an explicit terminal human decision."""
        self.log('PROCTOR_DECISION', command.decision, reviewer=command.reviewer,
                 reason=command.reason, review_id=command.review_id,
                 reviewed_sequence=command.reviewed_sequence,
                 reviewed_cumulative=command.reviewed_cumulative, action=command.action)
        if command.action in {'stop', 'restart'}:
            return True
        try:
            if command.action == 'continue':
                self.engine.mark_reviewed(command.reviewed_sequence, command.reviewed_cumulative)
                self.log('REVIEW_COMPLETED', command.review_id, reviewer=command.reviewer,
                         reason=command.reason, through=self.engine.reviewed_sequence,
                         reviewed=self.engine.reviewed_points)
            elif command.action == 'defer':
                self.log('REVIEW_DEFERRED', command.review_id, reason=command.reason)
            else:
                raise ValueError('알 수 없는 감독관 조치')
            self.controller.complete(command, message='판단 적용 완료. 시험과 감시를 계속합니다.')
        except ValueError as error:
            self.controller.complete(command, 'rejected', str(error))
        return False

    def close(self):
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                pass
