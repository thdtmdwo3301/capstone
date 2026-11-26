"""Operation controls with a temporary calibration preview, pumped by the camera loop."""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageDraw, ImageTk

from activity_monitor import foreground_details
from ui_theme import apply_theme, header


class OperationPanel:
    def __init__(self, stop_event, *, open_review, profile_name="시험 프로그램"):
        self.root = tk.Tk()
        self.closed = False
        self.focused = False
        self.pid = os.getpid()
        self.stop_event = stop_event
        self.open_review = open_review
        self.reset_requested = False
        self.confirming_stop = False
        self.calibration_window = None
        self.calibration_photo = None
        apply_theme(self.root, "실제 운용 · 감시 상태", (580, 440), (580, 440))
        panel = ttk.Frame(self.root, padding=22)
        panel.pack(fill="both", expand=True)
        header(panel, "실제 운용 모드", "감시 상태", "보정 중에만 영상을 표시합니다. 보정 후에도 감지와 기록은 계속됩니다.")
        ttk.Label(panel, text=profile_name, style="Muted.TLabel").pack(anchor="w", pady=(0, 10))
        self.status = tk.StringVar(master=self.root, value="카메라 기준을 준비하고 있습니다")
        self.detail = tk.StringVar(master=self.root, value="정면을 바라보고 잠시 움직이지 말아 주세요.")
        ttk.Label(panel, textvariable=self.status, font=("Malgun Gothic", 15, "bold"),
                  wraplength=490).pack(anchor="w", pady=5)
        ttk.Label(panel, textvariable=self.detail, wraplength=490).pack(anchor="w", pady=(0, 14))
        buttons = ttk.Frame(panel)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="감독관 확인창", command=self._open_review).pack(side="left")
        self.reset_button = ttk.Button(buttons, text="얼굴 재보정", command=self._request_reset)
        self.reset_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="최소화", command=self.minimize).pack(side="right")
        self.confirmation = ttk.Frame(panel)
        ttk.Label(self.confirmation, text="감시와 이번 시험 앱을 종료합니다. 답안을 먼저 저장하세요.",
                  foreground="#a12a37", wraplength=490).pack(anchor="w", pady=(10, 3))
        ttk.Button(self.confirmation, text="계속 감시", command=self.cancel_stop).pack(side="left")
        self.stop_button = ttk.Button(panel, text="감시 종료…", command=self.request_stop)
        self.stop_button.pack(anchor="e", pady=(12, 0))
        ttk.Label(panel, text="창의 X는 최소화합니다. ESC로 감시가 종료되지 않습니다.",
                  style="Muted.TLabel", wraplength=490).pack(anchor="w", pady=(10, 0))
        self.connection_text = tk.StringVar(master=self.root)
        ttk.Label(panel, textvariable=self.connection_text, style="Muted.TLabel", wraplength=490).pack(anchor="w", pady=5)
        self.root.protocol("WM_DELETE_WINDOW", self.minimize)
        self.root.bind("<FocusIn>", lambda _: setattr(self, "focused", True))
        self.root.bind("<FocusOut>", lambda _: setattr(self, "focused", False))

    def set_connection_status(self, text):
        self.connection_text.set(text)

    def minimize(self):
        self.root.iconify()

    def _open_review(self):
        if not self.open_review():
            self.detail.set("확인창을 열지 못했습니다. 감독관에게 알려 주세요.")

    def _request_reset(self):
        self.reset_requested = True

    def take_reset_request(self):
        requested = self.reset_requested
        self.reset_requested = False
        return requested

    def request_stop(self):
        # Two explicit button presses, without a modal dialog blocking analysis.
        if self.confirming_stop:
            self.stop_event.set()
            return
        self.confirming_stop = True
        self.confirmation.pack(fill="x", before=self.stop_button)
        self.stop_button.configure(text="감시·시험 앱 종료 확정", style="Danger.TButton")
        self.root.geometry("580x530")

    def cancel_stop(self):
        self.confirming_stop = False
        self.confirmation.pack_forget()
        self.stop_button.configure(text="감시 종료…", style="TButton")

    def is_foreground(self):
        if self.closed:
            return False
        # Called by keyboard/window worker threads: no Tk access here.
        return foreground_details()[2] == self.pid if os.name == "nt" else self.focused

    def _close_calibration_preview(self):
        if self.calibration_window is not None:
            self.calibration_window.destroy()
            self.calibration_window = None
            self.calibration_photo = None

    def _update_calibration_preview(self, vision, frame):
        if vision.calibration_ready:
            self._close_calibration_preview()
            return
        if frame is None or self.closed:
            return
        if self.calibration_window is None:
            window = self.calibration_window = tk.Toplevel(self.root)
            apply_theme(window, "얼굴·시선 보정", (700, 620), (480, 440))
            body = ttk.Frame(window, padding=18)
            body.pack(fill="both", expand=True)
            header(body, "실제 운용 · 시작 준비", "정면을 바라봐 주세요",
                   "보정이 끝나면 이 영상은 자동으로 닫힙니다. 감독관 영상과 감지는 계속됩니다.")
            self.calibration_hint = tk.StringVar(master=window)
            ttk.Label(body, textvariable=self.calibration_hint).pack(anchor="w", pady=(0, 8))
            self.calibration_canvas = tk.Canvas(body, width=640, height=360,
                                                background="#172235", highlightthickness=0)
            self.calibration_canvas.pack(fill="both", expand=True)
            self.calibration_image = self.calibration_canvas.create_image(0, 0)
            # Manual dismissal must never stop monitoring or mark calibration ready.
            window.protocol("WM_DELETE_WINDOW", window.iconify)
        progress = round(max(0.0, min(1.0, vision.calibration_progress)) * 100)
        self.calibration_hint.set(f"얼굴·시선 기준 설정 중 · {progress}%")
        picture = Image.fromarray(frame[:, :, ::-1])
        if vision.bbox:
            ImageDraw.Draw(picture).rectangle(vision.bbox, outline="#ffdc00", width=2)
        canvas = self.calibration_canvas
        width, height = max(1, canvas.winfo_width()), max(1, canvas.winfo_height())
        picture.thumbnail((width, height))
        self.calibration_photo = ImageTk.PhotoImage(picture, master=canvas)
        canvas.itemconfigure(self.calibration_image, image=self.calibration_photo)
        canvas.coords(self.calibration_image, width/2, height/2)

    def update_status(self, vision, engine, keyboard_monitor, *, frame=None, health=None):
        camera_failed = bool(health and health.video_status == 'CAMERA_READ_FAILED')
        self.reset_button.configure(text='카메라 다시 연결' if camera_failed else '얼굴 재보정')
        if camera_failed:
            self._close_calibration_preview()
        else:
            self._update_calibration_preview(vision, frame)
        if keyboard_monitor.hook_failed:
            title, detail = "키보드 감시 확인이 필요합니다", "감독관에게 알려 프로그램 상태를 확인해 주세요."
        elif engine.review_pending:
            title, detail = "감독관 확인 대기", "시험은 계속할 수 있습니다. 확인창에서 근거를 검토해 주세요."
        elif not vision.calibration_ready:
            progress = round(max(0.0, min(1.0, vision.calibration_progress))*100)
            title, detail = f"얼굴 기준 설정 중 · {progress}%", "카메라에 얼굴을 맞추고 정면을 바라봐 주세요."
        else:
            title, detail = "감시 중", "창을 최소화해도 감지와 기록은 계속됩니다."
        if engine.review_pending and keyboard_monitor.hook_failed:
            detail += " 감독관 확인 대기도 유지됩니다."
        if engine.review_pending and not vision.calibration_ready:
            detail += " 얼굴 재보정도 진행 중이므로 정면을 바라봐 주세요."
        if health and health.messages:
            messages = health.messages
            previous = title if engine.review_pending or keyboard_monitor.hook_failed else ''
            title = messages[0][0]
            detail = ' '.join(item[1] for item in messages)
            if len(messages) > 1:
                detail += ' ' + messages[1][0]
            if camera_failed:
                detail += ' 자동 재연결 3회 후에는 카메라 다시 연결 버튼을 누르세요.'
            if previous:
                detail += ' · ' + previous
        self.status.set(title)
        self.detail.set(detail)

    def pump(self):
        if not self.closed:
            self.root.update_idletasks()
            self.root.update()

    def close(self):
        if not self.closed:
            self.closed = True
            self._close_calibration_preview()
            self.root.destroy()
