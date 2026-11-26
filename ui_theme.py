"""Shared visual styles for setup, operation controls and proctor review."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

APP_NAME = "멀티모달 기반 위험행동 감지 시스템"
BG = "#f3f6fb"
TEXT = "#18263d"
MUTED = "#64748b"
ACCENT = "#315bdb"
MODE_NAMES = {"exhibition": "전시 모드", "operation": "실제 운용 모드"}


def apply_theme(root, caption, size=(900, 720), minimum=(680, 480)):
    root.title(f"{caption} · {APP_NAME}")
    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    width, height = min(size[0], screen_w-60), min(size[1], screen_h-80)
    root.geometry(f"{width}x{height}")
    root.minsize(min(minimum[0], width), min(minimum[1], height))
    root.configure(background=BG)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", font=("Malgun Gothic", 10))
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=TEXT)
    style.configure("Muted.TLabel", foreground=MUTED)
    style.configure("Title.TLabel", font=("Malgun Gothic", 21, "bold"))
    style.configure("Card.TLabel", font=("Malgun Gothic", 17, "bold"))
    style.configure("TLabelframe", background=BG, bordercolor="#dce3ee")
    style.configure("TLabelframe.Label", background=BG, foreground=TEXT)
    style.configure("TNotebook", background=BG, borderwidth=0)
    style.configure("TNotebook.Tab", padding=(16, 9))
    style.configure("TButton", padding=(10, 7))
    style.configure("TRadiobutton", background=BG, foreground=TEXT, padding=5)
    style.configure("TCheckbutton", background=BG)
    style.configure("Primary.TButton", background=ACCENT, foreground="white",
                    padding=(15, 10), font=("Malgun Gothic", 11, "bold"))
    style.map("Primary.TButton", background=[("active", "#2345b5"), ("disabled", "#cbd5e1")])
    style.configure("Danger.TButton", background="#b93843", foreground="white", padding=(12, 9))
    style.map("Danger.TButton", background=[("active", "#942c37")])
    style.configure("Treeview", rowheight=29, font=("Malgun Gothic", 10))
    style.configure("Treeview.Heading", font=("Malgun Gothic", 10, "bold"))
    # Preserve the existing reviewer style name while giving its commit action emphasis.
    style.configure("Action.TButton", background=ACCENT, foreground="white",
                    padding=(12, 10), font=("Malgun Gothic", 11, "bold"))
    style.map("Action.TButton", background=[("active", "#2345b5")])
    return style


def header(parent, step, title, subtitle):
    ttk.Label(parent, text=f"{APP_NAME}  ·  {step}", style="Muted.TLabel").pack(anchor="w")
    ttk.Label(parent, text=title, style="Title.TLabel").pack(anchor="w", pady=(6, 4))
    description = ttk.Label(parent, text=subtitle, wraplength=780, style="Muted.TLabel")
    description.pack(anchor="w", pady=(0, 16))
    parent.bind("<Configure>", lambda event: description.configure(wraplength=max(180, event.width-40)), add="+")


class ScrollArea(ttk.Frame):
    """A bounded form keeps its footer reachable on smaller screens."""
    def __init__(self, parent):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, background=BG, highlightthickness=0, height=250, width=280)
        bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.body = ttk.Frame(self.canvas, padding=8)
        item = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(item, width=event.width))
        self.canvas.bind("<MouseWheel>", lambda event: self.canvas.yview_scroll(-int(event.delta/120), "units"))
