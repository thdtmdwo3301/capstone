"""Camera UI: scored events and separate technical monitoring notices."""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from config import Config
from models import RiskEvent, VisionFrameResult

# Also used by window/exit detection. Keep the existing window identity.
WINDOW_TITLE = "Multimodal Anti-Cheating Monitor"


@dataclass(frozen=True)
class _Notice:
    title: str
    detail: str
    english_title: str
    english_detail: str
    tone: str = "warning"


_EVENT_COPY = {
    "HEAD_AWAY": (
        "고개가 정면에서 벗어났습니다", "화면을 정면으로 바라봐 주세요.",
        "Head turned away", "Please face the exam screen."),
    "GAZE_AWAY": (
        "시선 이탈이 감지되었습니다", "시험 화면을 바라봐 주세요.",
        "Gaze moved away", "Please look at the exam screen."),
    "FACE_MISSING": (
        "얼굴이 일정 시간 확인되지 않았습니다", "카메라 안에 얼굴이 보이도록 위치를 확인해 주세요.",
        "Face not visible", "Please keep your face within the camera view."),
    "MULTIPLE_FACES": (
        "여러 얼굴이 감지되었습니다", "카메라에 응시자만 보이도록 확인해 주세요.",
        "Multiple faces detected", "Please check who is visible in the camera."),
    "WINDOW_FOCUS_LOST": (
        "허용된 시험 창을 벗어났습니다", "응시 중인 시험 창으로 돌아와 주세요.",
        "Outside the allowed exam window", "Please return to an allowed exam window."),
    "LARGE_PASTE": (
        "대량 붙여넣기 시도가 감지되었습니다", "클립보드 크기를 기준으로 검토 사건을 기록했습니다.",
        "Large paste shortcut detected", "Recorded clipboard size; insertion is not verified."),
    "COMBINED_BEHAVIOR": (
        "영상과 입력 행동이 함께 감지되었습니다", "자세와 시험 화면을 확인해 주세요.",
        "Visual and input events occurred together", "Please check your posture and exam window."),
    "TYPING_SPEED_SPIKE": (
        "입력 속도 변화가 함께 관찰되었습니다", "다른 감지 행동과 함께 검토 사건으로 기록했습니다.",
        "Typing speed changed alongside another event", "Recorded together with supporting observations."),
    "TYPING_RHYTHM_ANOMALY": (
        "입력 리듬 변화가 함께 관찰되었습니다", "다른 감지 행동과 함께 검토 사건으로 기록했습니다.",
        "Typing rhythm changed alongside another event", "Recorded together with supporting observations."),
    "LONG_IDLE_THEN_BURST": (
        "급입력 행동이 함께 관찰되었습니다", "다른 감지 행동과 함께 검토 사건으로 기록했습니다.",
        "Rapid input occurred alongside another event", "Recorded together with supporting observations."),
}
_GENERIC_COPY = (
    "검토할 행동이 기록되었습니다", "시험 화면과 자세를 확인해 주세요.",
    "An event was recorded for review", "Please check your posture and exam window.")


def _latest_scored_event(recent_events, engine, now: float,
                         display_sec: float) -> RiskEvent | None:
    """Read the accepted contribution, never infer a warning from R or raw weight."""
    latest = None
    latest_order = (-float("inf"), -1)
    for event in recent_events:
        accepted = engine.ledger.get(event.event_id)
        if accepted is None or accepted[3] <= 0:
            continue
        age = now - event.timestamp
        if not 0 <= age < display_sec:
            continue
        order = (event.timestamp, accepted[0])
        if order > latest_order:
            latest, latest_order = event, order
    return latest


@lru_cache(maxsize=1)
def _font_files() -> tuple[str, str] | None:
    """Prefer installed Korean fonts; English copy is used if none are available."""
    windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = (
        (windows_fonts / "malgun.ttf", windows_fonts / "malgunbd.ttf"),
        (Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf"),
         Path("/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf")),
        (Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
         Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")),
        (Path("/System/Library/Fonts/AppleSDGothicNeo.ttc"),
         Path("/System/Library/Fonts/AppleSDGothicNeo.ttc")),
    )
    for regular, bold in candidates:
        if regular.is_file():
            return str(regular), str(bold if bold.is_file() else regular)
    return None


@lru_cache(maxsize=24)
def _font(size: int, bold: bool = False):
    files = _font_files()
    return ImageFont.truetype(files[int(bold)], size) if files else ImageFont.load_default(size=size)


def _wrap(text: str, font, width: int) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        candidate = (line + " " + word).strip()
        if font.getlength(candidate) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
        line = ""
        for char in word:
            if line and font.getlength(line + char) > width:
                lines.append(line)
                line = ""
            line += char
    if line:
        lines.append(line)
    return lines


@lru_cache(maxsize=16)
def _banner(notice: _Notice, width: int):
    """Cache text rasterization; each video frame only blends the small panel."""
    scale = max(0.55, min(1.4, width / 612))
    pad = max(8, round(14 * scale))
    title_font = _font(max(12, round(20 * scale)), True)
    detail_font = _font(max(10, round(15 * scale)))
    title, detail = ((notice.title, notice.detail) if _font_files()
                     else (notice.english_title, notice.english_detail))
    usable = max(1, width - pad * 2 - 7)
    title_lines = _wrap(title, title_font, usable)
    detail_lines = _wrap(detail, detail_font, usable)
    title_step, detail_step = round(29 * scale), round(23 * scale)
    height = pad * 2 + title_step * len(title_lines) + detail_step * len(detail_lines)
    canvas = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(canvas)
    accent = {"warning": "#fbbf24", "review": "#c4b5fd",
              "info": "#67e8f9", "error": "#fb7185"}[notice.tone]
    draw.rounded_rectangle((0, 0, width-1, height-1), radius=round(12*scale),
                           fill=(17, 24, 39, 232), outline=(148, 163, 184, 150))
    draw.rounded_rectangle((pad, pad, pad+3, height-pad), radius=1, fill=accent)
    y = pad
    for line in title_lines:
        draw.text((pad+10, y), line, font=title_font, fill=accent, anchor="lt")
        y += title_step
    for line in detail_lines:
        draw.text((pad+10, y), line, font=detail_font, fill="#f1f5f9", anchor="lt")
        y += detail_step
    rgba = np.asarray(canvas)
    alpha = rgba[:, :, 3:4].astype(np.float32) / 255.0
    color = rgba[:, :, :3][:, :, ::-1].astype(np.float32) * alpha
    return color, alpha


def _draw_notices(frame, notices: list[_Notice]) -> None:
    if not notices:
        return
    height, width = frame.shape[:2]
    if width < 40 or height < 40:
        return
    margin = max(4, min(18, width // 45))
    gap = max(4, margin // 2)
    panels = [_banner(notice, width - 2*margin) for notice in notices]
    available = height - 2*margin - gap*(len(panels)-1)
    factor = min(1.0, max(1, available) / sum(color.shape[0] for color, _ in panels))
    top = margin
    for color, alpha in panels:
        if factor < 1:
            size = (max(1, round(color.shape[1]*factor)), max(1, int(color.shape[0]*factor)))
            color = cv2.resize(color, size, interpolation=cv2.INTER_AREA)
            alpha = cv2.resize(alpha, size, interpolation=cv2.INTER_AREA)[:, :, None]
        panel_h, panel_w = color.shape[:2]
        left = (width-panel_w)//2
        roi = frame[top:top+panel_h, left:left+panel_w]
        roi[:] = np.clip(color + roi*(1-alpha), 0, 255).astype(np.uint8)
        top += panel_h + gap


def render(frame, vision: VisionFrameResult, engine, keyboard_monitor,
           window_monitor, recent_events, now: float, config: Config, *, health=None) -> None:
    # All scoring, calibration, logging and review state remain owned by their
    # original components. Rendering must not acknowledge or create an event.
    if vision.bbox:
        x1, y1, x2, y2 = vision.bbox
        cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 220, 255), 2)
        for iris in vision.iris_points:
            cv2.circle(frame, iris, 4, (255, 0, 255), -1)

    notices = []
    if health is not None:
        for message in health.messages:
            notices.append(_Notice(*message, tone='error'))
        if health.video_status == 'CAMERA_READ_FAILED':
            notices.append(_Notice('재연결 후 R 키로 다시 시도할 수 있습니다',
                                  '자동 재연결은 최대 3회입니다. 감시 종료는 기존 종료 조작을 사용하세요.',
                                  'Press R to retry after reconnecting the camera',
                                  'Up to three automatic retries. The exam is not stopped.', 'info'))
    if keyboard_monitor.hook_failed:
        notices.append(_Notice(
            "키보드 감시가 중단되었습니다", "감독관에게 알려 프로그램 상태를 확인해 주세요.",
            "Keyboard monitoring stopped", "Please ask the proctor to check the application.", "error"))
    if getattr(keyboard_monitor, "supervisor_status", None) and not keyboard_monitor.supervisor_connected:
        notices.append(_Notice(
            "감독관 연결을 확인해 주세요", "감지는 계속되며 사건 기록은 이 PC에 보관됩니다.",
            "Check the supervisor connection", "Monitoring and local evidence recording continue.", "error"))
    if engine.review_pending:
        notices.append(_Notice(
            "감독관 확인을 기다리고 있습니다", "시험은 계속 진행할 수 있습니다.",
            "Waiting for proctor review", "You may continue the exam.", "review"))
    if not vision.calibration_ready and not (health and health.video_status == "CAMERA_READ_FAILED"):
        progress = round(max(0.0, min(1.0, vision.calibration_progress))*100)
        detail = ("카메라 안에 얼굴을 맞추고 정면을 바라봐 주세요."
                  if not vision.face_count else "정면을 바라보고 잠시 움직이지 말아 주세요.")
        english = ("Keep your face in the camera and look forward."
                   if not vision.face_count else "Look forward and hold still briefly.")
        notices.append(_Notice(
            f"얼굴 기준을 설정하고 있습니다 · {progress}%", detail,
            f"Setting the face reference - {progress}%", english, "info"))

    event = _latest_scored_event(recent_events, engine, now, config.event_display_sec)
    if event is not None:
        notices.append(_Notice(*_EVENT_COPY.get(event.kind, _GENERIC_COPY)))
    _draw_notices(frame, notices)
