from __future__ import annotations

import gc
import queue
import signal
import sys
import subprocess
import json
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4
import threading
import time
from collections import deque

import cv2
import numpy as np

from activity_monitor import ClipboardChangeMonitor, WindowActivityMonitor
from config import Config
from event_logger import EventLogger, print_summary
from exit_monitor import ExitMonitor
from keyboard_monitor import KeyboardMonitor
from camera_reader import CameraReader
from monitor_health import MonitoringHealth
from models import RiskEvent, VisionFrameResult
from risk_engine import RiskEngine
from review_control import ReviewControl
from review_session import ReviewSession
from ui import WINDOW_TITLE, render
from vision_monitor import VisionMonitor
from typing_setup import run_typing_setup
from exam_profiles import ExamProfile, choose_launch
from operation_panel import OperationPanel
from proctor_link import FrameSender
from exam_process import ExamApplication
from session_lock import SessionLock


def _ignore_console_ctrl_c(_signum, _frame) -> None:
    """Keep Ctrl+C as a monitored shortcut instead of a termination signal."""
    print("\nCtrl+C 감지 - 프로그램은 종료되지 않습니다. 전시 모드는 ESC, 실제 운용 모드는 상태창의 종료 버튼을 사용하세요.")


def _add_and_log(engine: RiskEngine, logger: EventLogger, event: RiskEvent,
                 recent_events: deque[RiskEvent]) -> None:
    accepted, transition = engine.add(event)
    for item in accepted:
        logger.write(item, engine.score, engine.state)
        if item.weight > 0 or item.kind in {
            "CLIPBOARD_CHANGED", "CALIBRATION_RETRY", "CALIBRATION_VERIFYING"
        }:
            recent_events.append(item)
        if item.weight > 0:
            print(
                f">>> {item.kind}: +{item.weight:.0f} "
                f"| Risk={engine.score:.1f} | {engine.state}"
            )
    if transition:
        logger.write(RiskEvent(
            event.timestamp, "system", "STATE_CHANGE", 0.0,
            value=f"{transition[0]}->{transition[1]}",
            context="현재 위험도 R 단계 변경; 감독관 호출과 독립",
        ), engine.score, engine.state)


def _drain_events(event_queue: queue.Queue, engine: RiskEngine,
                  logger: EventLogger, recent_events: deque[RiskEvent]) -> None:
    while True:
        try:
            _add_and_log(engine, logger, event_queue.get_nowait(), recent_events)
        except queue.Empty:
            return


def _window_closed() -> bool:
    try:
        return cv2.getWindowProperty(WINDOW_TITLE, cv2.WND_PROP_VISIBLE) < 1
    except cv2.error:
        # HighGUI raises when the user has already destroyed the window.
        return True


def _runtime_settings(config: Config) -> str:
    return (
        f"mode={'TEST' if config.test_mode else 'NORMAL'},"
        f"display={config.display_mode},"
        f"scoring=dual,R_window={config.score_window_sec},R_half_life={config.score_half_life_sec},review_at={config.review_threshold},"
        f"head_left={config.head_left_yaw_threshold:g},"
        f"head_right={config.head_right_yaw_threshold:g},"
        f"head_pitch={config.head_pitch_threshold:g},"
        f"head_hold={config.head_min_duration:g}s,"
        f"head_repeat={config.head_repeat_sec:g}s,"
        f"min_face_size={config.min_face_quality:g}"
    )


def _open_reviewer(log_path: Path, *, control_log_path: Path):
    try:
        return subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("reviewer.py")),
             "--log", str(log_path), "--control-log", str(control_log_path), "--auto-review"],
            cwd=Path(__file__).resolve().parent,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as error:
        print(f"감독관 창 실행 실패: {error}. reviewer.cmd로 다시 열 수 있습니다.")
        return None


def _reset_calibration(vision_monitor, engine, logger):
    vision_monitor.reset_calibration()
    engine.set_active_visual(set())
    engine.set_sustained({
        kind: duration for kind, duration in engine.sustained_durations.items()
        if kind == "WINDOW_FOCUS_LOST"
    })
    logger.write(RiskEvent(
        time.monotonic(), "system", "CALIBRATION_MANUAL_RESET", 0.0,
        context="사용자가 얼굴 재보정 시작",
    ), engine.score, engine.state)
    print("재캘리브레이션 시작 - 정면을 보고 움직이지 마세요.")


def main(profile: ExamProfile | None = None, display_mode: str | None = None, connection=None):
    signal.signal(signal.SIGINT, _ignore_console_ctrl_c)
    config = Config()
    if display_mode is not None:
        config = replace(config, display_mode=display_mode)
    if profile:
        config = replace(config, exam_window_keywords=profile.window_keywords or ('capstone exam',))
    runtime_settings = _runtime_settings(config)
    print(f"실행 파일: {__file__}", flush=True)
    print(f"Python: {sys.executable}", flush=True)
    print(f"적용 설정: {runtime_settings}", flush=True)
    typing_reference = run_typing_setup(config)
    # Destroyed setup windows can retain Tk objects in reference cycles.
    # Collect them on their owning thread before MediaPipe/input/network workers
    # can trigger Python GC; off-thread Tcl finalization aborts the process.
    gc.collect()
    if typing_reference is None:
        return
    session_start = time.monotonic()
    stop_event = threading.Event()
    event_queue: queue.Queue = queue.Queue()
    recent_events: deque[RiskEvent] = deque(maxlen=20)
    session_id = uuid4().hex
    logger = EventLogger(config.log_path, session_start, session_id=session_id)
    review_control = ReviewControl(config.log_path, session_id)
    control_command = None
    end_reason = 'CLOSED'
    engine = RiskEngine(config)
    logger.engine = engine
    review = ReviewSession(engine, logger, review_control, _open_reviewer)
    keyboard_monitor = KeyboardMonitor(event_queue, stop_event, config)
    keyboard_monitor.set_typing_reference(typing_reference)
    window_monitor = WindowActivityMonitor(event_queue, stop_event, config)
    clipboard_monitor = ClipboardChangeMonitor(event_queue, stop_event, config)
    control_panel = None
    control_was_active = False
    def operator_active():
        return review.operator_active() or bool(control_panel is not None and control_panel.is_foreground())
    keyboard_monitor.operator_active = operator_active
    window_monitor.operator_active = operator_active
    exit_monitor = ExitMonitor(stop_event, keyboard_monitor)
    vision_monitor: VisionMonitor | None = None
    cap = None
    camera_reader = None
    camera_was_failed = False
    health = MonitoringHealth()
    vision = VisionFrameResult()
    last_frame = np.zeros((480, 640, 3), dtype=np.uint8)
    preview_created = False
    target = None
    stop_error = None
    remote_sender = None
    remote_was_connected = False
    session_dir = config.log_path.parent / 'exam_runs' / session_id

    logger.write(RiskEvent(
        session_start, "system", "SESSION_START", 0.0, value=session_id,
        context=(
            f"{runtime_settings},"
            f"profile={profile.name if profile else 'monitor-only'},"
            f"typing_window={config.typing_window_sec}s,weights={config.event_weights}"
        ),
    ), engine.score, engine.state)

    try:
        vision_monitor = VisionMonitor(config)
        source = config.camera_index if config.use_webcam else config.video_path
        cap = cv2.VideoCapture(source)
        if not cap.isOpened():
            raise RuntimeError("영상 또는 웹캠을 열 수 없습니다.")
        fps = cap.get(cv2.CAP_PROP_FPS)
        fps = fps if fps > 0 else 30.0
        delay = 1 if config.use_webcam else max(1, int(1000 / fps))
        frame_count, last_timestamp_ms = 0, -1

        if config.show_monitor_window:
            cv2.namedWindow(WINDOW_TITLE, cv2.WINDOW_NORMAL)
            preview_created = True
        if profile:
            session_dir.mkdir(parents=True, exist_ok=False)
            (session_dir / 'profile.json').write_text(json.dumps(asdict(profile), ensure_ascii=False, indent=2), encoding='utf-8')
            target = ExamApplication(profile, session_dir)
            pid = target.start()
            logger.write(RiskEvent(time.monotonic(), 'system', 'EXAM_APP_STARTED', 0,
                                  value=profile.name, context=f'pid={pid},session_id={session_id}'), engine.score, engine.state)
            window_monitor.foreground_predicate = target.foreground_allowed
        if not config.show_monitor_window:
            control_panel = OperationPanel(stop_event, open_review=review.open_window,
                                           profile_name=profile.name if profile else "감시 전용")
        if connection is not None and connection.enabled:
            remote_sender = FrameSender(connection, logger)
            review_control.remote_sender = remote_sender
            review.remote_active = lambda: remote_sender.connected
            remote_sender.start()
        keyboard_monitor.start()
        window_monitor.start()
        clipboard_monitor.start()
        exit_monitor.start()
        print("정면을 바라보며 얼굴 캘리브레이션을 진행해 주세요.")
        print("타이핑은 공통 기준과 시작 문구 측정을 보조로 사용합니다. 단독 이상은 점수에 반영하지 않습니다.")
        print("점수는 누적됩니다. 미검토 누적점수가 기준에 도달하면 감독관 확인창이 열립니다. 시험과 감시는 계속됩니다.")
        if config.show_monitor_window:
            print("전시 모드: 영상 표시. 종료는 단독 ESC 또는 감시 창 X입니다.")
        else:
            print("실제 운용 모드: 보정 중에만 영상 표시. 완료 후 영상은 자동으로 닫히며 감시는 계속됩니다.")
        print("감시 종료 시 이번 세션의 시험 앱도 닫힙니다.")

        if config.use_webcam:
            camera_reader = CameraReader(cap, source)

        while not stop_event.is_set():
            if control_panel is not None:
                control_panel.pump()
                if stop_event.is_set():
                    end_reason = 'CONTROL_PANEL_STOP'
                    break
                if control_panel.take_reset_request():
                    if camera_reader is not None and camera_reader.failed:
                        camera_reader.retry()
                    else:
                        _reset_calibration(vision_monitor, engine, logger)
                control_active = control_panel.is_foreground()
                if control_active != control_was_active:
                    control_was_active = control_active
                    logger.write(RiskEvent(time.monotonic(), 'system',
                        'CONTROL_PANEL_FOCUS_ENTER' if control_active else 'CONTROL_PANEL_FOCUS_LEAVE', 0,
                        context='운용 상태창의 입력·창 이탈 체류 시간 제외; 영상 감시는 유지'),
                        engine.score, engine.state)
            if target is not None and not target.alive():
                end_reason = 'EXAM_APP_EXITED'
                logger.write(RiskEvent(time.monotonic(), 'system', 'EXAM_APP_EXITED', 0,
                                      context='시험 앱 종료 감지'), engine.score, engine.state)
                break
            command = review_control.poll()
            if command is not None and review.apply(command):
                control_command = command
                end_reason = command.action.upper()
                stop_event.set()
                break
            now = time.monotonic()
            if camera_reader is not None:
                frame = camera_reader.read(now)
                camera_failed = camera_reader.failed
                if camera_failed != camera_was_failed:
                    camera_was_failed = camera_failed
                    logger.write(RiskEvent(now, 'system',
                        'CAMERA_READ_FAILED' if camera_failed else 'CAMERA_RECOVERED', 0,
                        context='웹캠 기술 장애; 시험 앱·입력 감시 유지' if camera_failed else '동일 세션에서 웹캠 수신 복구'),
                        engine.score, engine.state)
                    if camera_failed:
                        vision_monitor.suspend()
                        vision = VisionFrameResult(calibration_ready=vision.calibration_ready)
                        engine.set_active_visual(set())
                if camera_failed:
                    last_frame = np.zeros_like(last_frame)
            else:
                success, frame = cap.read()
                if not success:
                    end_reason = 'VIDEO_EOF'
                    print('영상 파일 재생 종료')
                    break
                camera_failed = False

            if frame is not None:
                if config.use_webcam:
                    frame = cv2.flip(frame, 1)
                last_frame = frame
                height, width = frame.shape[:2]
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                timestamp_ms = (
                    int((now - session_start) * 1000)
                    if config.use_webcam else int(frame_count * 1000 / fps)
                )
                timestamp_ms = max(timestamp_ms, last_timestamp_ms + 1)
                last_timestamp_ms, frame_count = timestamp_ms, frame_count + 1
                vision = vision_monitor.process(rgb, width, height, timestamp_ms, now)
                engine.set_active_visual(vision.confirmed_active)

            durations = dict(vision.durations) if not camera_failed else {}
            focus_since = window_monitor.focus_lost_since
            if window_monitor.focus_lost and focus_since is not None:
                durations['WINDOW_FOCUS_LOST'] = max(0.0, now - focus_since)
            engine.set_sustained(durations)
            _drain_events(event_queue, engine, logger, recent_events)
            if frame is not None:
                for event in vision.events:
                    _add_and_log(engine, logger, event, recent_events)
                if vision.calibration_just_completed and vision.calibration_baseline:
                    baseline = ','.join(f'{name}={value:.5f}' for name, value in vision.calibration_baseline.items())
                    logger.write(RiskEvent(now, 'system', 'CALIBRATION_COMPLETE', 0.0,
                        value=str(vision.calibration_samples), context=baseline), engine.score, engine.state)

            transition = engine.refresh(now)
            if transition:
                logger.write(RiskEvent(
                    now, "system", "STATE_CHANGE", 0.0,
                    value=f"{transition[0]}->{transition[1]}",
                    context="현재 위험도 R 단계 변경; 감독관 호출과 독립",
                ), engine.score, engine.state)

            review.tick(now)
            for event in health.update(vision, now, camera_failed=camera_failed,
                                       review_failed=review.open_failed and engine.review_pending and not review.remote_active()):
                logger.write(event, engine.score, engine.state)
            if remote_sender is not None:
                if frame is not None:
                    remote_sender.submit(frame)
                connected = remote_sender.connected
                if connected != remote_was_connected:
                    remote_was_connected = connected
                    logger.write(RiskEvent(now, 'system',
                        'SUPERVISOR_CONNECTED' if connected else 'SUPERVISOR_DISCONNECTED', 0,
                        context=f'seat={connection.seat}; local detection and logs continue'), engine.score, engine.state)
                keyboard_monitor.supervisor_connected = remote_sender.connected
                keyboard_monitor.supervisor_status = remote_sender.status
                if control_panel is not None:
                    control_panel.set_connection_status(remote_sender.status)

            if config.show_monitor_window:
                display_frame = last_frame.copy()
                render(display_frame, vision, engine, keyboard_monitor, window_monitor,
                       recent_events, now, config, health=health)
                cv2.imshow(WINDOW_TITLE, display_frame)
                key_code = cv2.waitKey(delay) & 0xFF
                if _window_closed():
                    stop_event.set()
                    break
                # The keyboard monitor retains the modified-ESC guard.
                if key_code in (ord("r"), ord("R")):
                    if camera_reader is not None and camera_reader.failed:
                        camera_reader.retry()
                    else:
                        _reset_calibration(vision_monitor, engine, logger)
            else:
                control_panel.update_status(vision, engine, keyboard_monitor, frame=frame, health=health)
                # Tk shows only the calibration preview; analysis/transmission keep running.
                stop_event.wait(delay / 1000.0)
            if frame is None:
                stop_event.wait(.02)

    finally:
        stop_event.set()
        exit_monitor.join()
        keyboard_monitor.join()
        window_monitor.join()
        clipboard_monitor.join()
        if camera_reader is not None:
            camera_reader.close()
        elif cap is not None:
            cap.release()
        if vision_monitor is not None:
            vision_monitor.close()
        if preview_created:
            cv2.destroyAllWindows()
        if control_panel is not None:
            control_panel.close()
        _drain_events(event_queue, engine, logger, recent_events)
        engine.refresh(time.monotonic())
        failed = sys.exc_info()[0] is not None
        review.close()
        # Always stop only this session's owned app, including monitor failure.
        if target is not None:
            try:
                target.stop()
                logger.write(RiskEvent(time.monotonic(), 'system', 'EXAM_APP_STOPPED', 0,
                    value=profile.name, context='reason=' + end_reason), engine.score, engine.state)
            except (OSError, RuntimeError) as error:
                stop_error = str(error)
                logger.write(RiskEvent(time.monotonic(), 'system', 'EXAM_APP_STOP_FAILED', 0,
                    context=str(error)), engine.score, engine.state)
                print(f'시험 앱 종료 확인 실패: {error}', flush=True)
            finally:
                target.close()
        if failed:
            logger.write(RiskEvent(time.monotonic(), 'system', 'SESSION_END', 0,
                                  value='ERROR', context=f'session_id={session_id}'), engine.score, engine.state)
        if failed and remote_sender is not None:
            _finish_remote(remote_sender)
        if failed and control_command is not None:
            review_control.complete(control_command, "error", "모니터링 종료 중 오류가 발생했습니다. 실행 로그를 확인하세요.")
    logger.write(RiskEvent(time.monotonic(), 'system', 'SESSION_END', 0,
                          value=control_command.action.upper() if control_command else end_reason,
                          context=f'session_id={session_id}'), engine.score, engine.state)
    print_summary(engine, keyboard_monitor.counts, config.log_path)
    if control_command is not None:
        if stop_error:
            review_control.complete(control_command, 'error', '시험 앱 종료 확인 실패: ' + stop_error)
            if remote_sender is not None: _finish_remote(remote_sender)
            return None
        return review_control, control_command
    if remote_sender is not None: _finish_remote(remote_sender)
    return None


def _finish_remote(sender):
    if sender is None:
        return
    if sender.close() is False:
        if getattr(sender, '_transfer_warning_shown', False):
            return
        sender._transfer_warning_shown=True
        import tkinter as tk
        from tkinter import messagebox
        root=tk.Tk(); root.withdraw()
        try:
            messagebox.showwarning('감독관 기록 전송 미완료',
                '시험 감시는 종료했지만 감독관 PC에 모든 기록 전달을 확인하지 못했습니다.\n'
                '응시자 PC의 원본 기록은 보존했습니다.\n'
                f'전송 확인 파일: {sender.transfer_report}\n'
                'README의 미전송 기록 복구 절차를 확인하세요.', parent=root)
        finally:
            root.destroy()


def run_application(profile: ExamProfile | None = None, display_mode: str | None = None, connection=None) -> None:
    if profile is None:
        selection = choose_launch()
        if selection is None:
            return
        profile, display_mode = selection.profile, selection.display_mode
        connection = selection.connection
    while True:
        options = {'profile': profile, 'display_mode': display_mode}
        if connection is not None: options['connection'] = connection
        result = main(**options)
        if result is None:
            return
        controller, command = result
        if command.action == "stop":
            controller.complete(command, message="모니터링 종료 완료. 감독관 판단과 근거를 보관했습니다.")
            sender = getattr(controller, "remote_sender", None)
            if sender is not None: _finish_remote(sender)
            return
        if command.action != 'restart':
            raise ValueError('새 시험은 명시적인 재시험 요청으로만 시작합니다.')
        controller.complete(command, message="기존 세션 보관 및 시험 앱 종료 완료. 새 세션 시작 안내로 이동합니다.")
        sender = getattr(controller, "remote_sender", None)
        if sender is not None: _finish_remote(sender)


if __name__ == "__main__":
    try:
        log_path = Config().log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with SessionLock(log_path.with_suffix('.lock')):
            run_application()
    except Exception as error:
        import traceback
        traceback.print_exc()
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk(); root.withdraw()
        messagebox.showerror('시험 실행 오류', str(error), parent=root)
        root.destroy()
        raise SystemExit(1)
