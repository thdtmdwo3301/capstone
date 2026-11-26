"""Local proctor review window: live CSV evidence and explicit human decisions."""
from __future__ import annotations

import argparse
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from review_loader import SnapshotLoader
from config import Config
from reviewer_data import (DECISIONS, STATE_NAMES, LogSnapshot, decision_history,
                           elapsed_text, event_name, read_snapshot, save_decision)
from review_control import command_status, request_control
from ui_theme import apply_theme, header, ScrollArea


def control_log_path_for(log_path: Path, explicit: Path | None = None) -> Path:
    """Evidence can live in sessions/; controls belong to the live monitor root."""
    source = Path(log_path).resolve()
    if explicit is not None:
        return Path(explicit).resolve()
    if source.parent.name == 'sessions':
        # Compatibility with already-running monitors from before --control-log.
        configured = Config().log_path.resolve()
        if configured.parent == source.parent.parent:
            return configured
        # A standalone archive is readable, but session checks still prevent
        # sending its decision to a different or nonexistent current session.
        return source.parent.parent / 'anti_cheating_events.csv'
    return source


class ReviewerApp:
    def __init__(self, root: tk.Tk, log_path: Path, auto_review=False,
                 control_log_path: Path | None = None, seat_label: str = ""):
        self.root = root
        self.seat_label = seat_label.strip()[:64]
        self.live_path = control_log_path_for(log_path, control_log_path)
        self.path = Path(log_path).resolve()
        self.review_dir = self.live_path.parent / 'reviews'
        self.snapshot: LogSnapshot | None = None
        self.review_snapshot: LogSnapshot | None = None
        self.signature = None
        self.loader = SnapshotLoader()
        self.read_token = 0
        self.next_read_at = 0.0
        self.page_end = None
        self.visible_events = ()
        self.table_session = None
        self.pending_command: Path | None = None
        self.last_alert_id = None
        self.closed = False
        self.poll_id = None
        self.auto_review = auto_review
        self.follow = tk.BooleanVar(master=self.root, value=True)
        self.filter = tk.StringVar(master=self.root, value='검토 이벤트')
        self.notice = tk.StringVar(master=self.root, value='로그를 읽는 중입니다.')
        self.command_notice = tk.StringVar(master=self.root, value='감독관의 판단을 저장하면 선택한 조치를 적용합니다.')
        self.reviewer = tk.StringVar(master=self.root, )
        self.examinee = tk.StringVar(master=self.root, )
        self.decision = tk.StringVar(master=self.root, value='판단 보류')
        apply_theme(root, (self.seat_label+' · ' if self.seat_label else '')+'감독관 확인', (1280, 850), (1000, 680))
        self._build()
        self.root.bind("<Configure>", self._fit_layout, add="+")
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self._poll()

    def _build(self):
        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill='both', expand=True)
        header(outer, '감독관 검토', (self.seat_label+' · 사건 확인') if self.seat_label else '근거를 확인하고 판단해 주세요',
               '확인 대기 중에도 시험과 감시는 계속됩니다. 점수는 부정행위 확정이나 확률이 아닙니다.')
        toolbar = ttk.Frame(outer)
        toolbar.pack(fill='x')
        ttk.Button(toolbar, text='현재 세션 보기', command=self._open_live).pack(side='left')
        if not self.seat_label:
            ttk.Button(toolbar, text='이전 CSV 열기', command=self._choose_file).pack(side='left', padx=6)
        ttk.Checkbutton(toolbar, text='1초마다 갱신', variable=self.follow).pack(side='left', padx=8)
        ttk.Button(toolbar, text='새로고침', command=self._request_refresh).pack(side='left')
        ttk.Button(toolbar, text='새 사건까지 검토 범위에 포함', command=self._include_latest).pack(side='left', padx=8)
        self.scope_notice = tk.StringVar(master=self.root, value='검토 범위 준비 중')
        ttk.Label(outer, textvariable=self.scope_notice, foreground='#175a86', wraplength=1150).pack(anchor='w', pady=4)
        self.path_label = ttk.Label(outer, text='', wraplength=1180)
        self.path_label.pack(anchor='w', pady=(7, 8))
        cards = ttk.Frame(outer)
        cards.pack(fill='x', pady=(0, 8))
        self.cards = []
        for title in ('현재 위험도', '누적 기록 점수', '미검토 점수 / 호출 기준', '검토 상태'):
            card = ttk.LabelFrame(cards, text=title, padding=9)
            card.pack(side='left', fill='x', expand=True, padx=(0, 8))
            label = ttk.Label(card, text='—', style='Card.TLabel')
            label.pack(anchor='w')
            self.cards.append(label)
        ttk.Label(outer, textvariable=self.notice, wraplength=1200).pack(side='bottom', anchor='w', pady=(10, 0))
        panes = ttk.Panedwindow(outer, orient='horizontal')
        panes.pack(fill='both', expand=True)
        left, right = ttk.Frame(panes), ttk.Frame(panes, padding=(16, 0, 0, 0))
        panes.add(left, weight=3)
        panes.add(right, weight=1)
        review_tabs = ttk.Notebook(right)
        review_tabs.pack(fill='both', expand=True)
        decision_panel = ttk.Frame(review_tabs, padding=6)
        history_panel = ttk.Frame(review_tabs, padding=6)
        review_tabs.add(decision_panel, text='감독관 판단')
        review_tabs.add(history_panel, text='판단 이력')
        decision_scroll = ScrollArea(decision_panel)
        decision_scroll.pack(fill='both', expand=True)
        right = decision_scroll.body
        filters = ttk.Frame(left)
        filters.pack(fill='x', pady=(0, 6))
        ttk.Label(filters, text='사건 목록').pack(side='left')
        selector = ttk.Combobox(filters, state='readonly', width=16, textvariable=self.filter,
                                values=('검토 이벤트', '점수 가산 이벤트', '전체 기록'))
        selector.pack(side='right')
        selector.bind('<<ComboboxSelected>>', lambda _: self._latest_page())
        navigation = ttk.Frame(left)
        navigation.pack(fill='x', pady=(0, 5))
        self.page_label = ttk.Label(navigation, text='')
        self.page_label.pack(side='left')
        self.older_button = ttk.Button(navigation, text='이전 300건', command=self._older_page)
        self.older_button.pack(side='right')
        ttk.Button(navigation, text='최신 300건', command=self._latest_page).pack(side='right', padx=5)
        table_frame = ttk.Frame(left)
        table_frame.pack(fill='both', expand=True)
        columns = ('time', 'event', 'value', 'duration', 'contribution', 'risk', 'cumulative')
        self.tree = ttk.Treeview(table_frame, columns=columns, show='headings', selectmode='extended', height=4)
        for key, label, width in zip(columns, ('경과', '감지 행동', '방향·값', '지속(초)', '기여점수', '위험도 R', '누적 C'), (60, 150, 65, 55, 65, 65, 70)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=50, stretch=key == 'event')
        scroll = ttk.Scrollbar(table_frame, orient='vertical', command=self.tree.yview)
        horizontal = ttk.Scrollbar(table_frame, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky='nsew')
        scroll.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        self.tree.tag_configure('SUSPICIOUS', background='#ffe4e6')
        self.tree.tag_configure('REVIEW_REQUIRED', background='#ffd5d9')
        self.tree.tag_configure('WATCH', background='#fff2d6')
        self.tree.bind('<<TreeviewSelect>>', lambda _: self._show_event())
        detail_panel = ttk.Frame(left)
        detail_panel.pack(side='bottom', fill='x', before=filters)
        ttk.Label(detail_panel, text='선택 사건의 근거 · Ctrl/Shift로 여러 사건 선택', style='Muted.TLabel').pack(anchor='w', pady=(6, 4))
        details_body = ttk.Frame(detail_panel)
        details_body.pack(fill='x')
        self.details = tk.Text(details_body, width=60, height=4, wrap='word', font=('Malgun Gothic', 10), relief='flat', padx=9, pady=7)
        detail_scroll = ttk.Scrollbar(details_body, orient='vertical', command=self.details.yview)
        self.details.configure(yscrollcommand=detail_scroll.set, state='disabled')
        detail_scroll.pack(side='right', fill='y')
        self.details.pack(side='left', fill='x', expand=True)
        ttk.Label(right, text='감독관 판단', font=('Malgun Gothic', 13, 'bold')).pack(anchor='w')
        for label, variable in (('감독관 이름', self.reviewer), ('응시자·시험 식별 (선택)', self.examinee)):
            ttk.Label(right, text=label).pack(anchor='w', pady=(6, 2))
            ttk.Entry(right, textvariable=variable).pack(fill='x')
        ttk.Label(right, text='판단').pack(anchor='w', pady=(6, 2))
        ttk.Combobox(right, values=DECISIONS, state='readonly', textvariable=self.decision).pack(fill='x')
        ttk.Label(right, text='근거와 사유').pack(anchor='w', pady=(6, 2))
        self.reason = tk.Text(right, width=32, height=4, wrap='word', font=('Malgun Gothic', 10), relief='flat', padx=7, pady=6)
        self.reason.pack(fill='x')
        ttk.Label(right, text='재시험: 같은 환경에서 새 세션을 0점으로 시작\n중단·퇴장: 판단을 기록하고 종료\n계속 응시: 고정된 검토 범위만 완료\n창 닫기·새로고침: 검토 완료 아님', wraplength=310, font=('Malgun Gothic', 9)).pack(anchor='w', pady=8)
        decision_actions = ttk.Frame(decision_panel)
        decision_actions.pack(side='bottom', fill='x', before=decision_scroll)
        self.save_button = ttk.Button(decision_actions, text='판단 저장 · 조치 적용', style='Action.TButton', command=self._save)
        self.save_button.pack(fill='x')
        ttk.Label(decision_actions, textvariable=self.command_notice, wraplength=285, foreground='#175a86').pack(anchor='w', pady=8)
        ttk.Label(history_panel, text='이 세션의 판단 이력', font=('Malgun Gothic', 11, 'bold')).pack(anchor='w', pady=(9, 4))
        self.history = tk.Text(history_panel, width=32, height=4, wrap='word', font=('Malgun Gothic', 9), relief='flat', padx=7, pady=6)
        history_scroll = ttk.Scrollbar(history_panel, orient='vertical', command=self.history.yview)
        self.history.configure(yscrollcommand=history_scroll.set)
        history_scroll.pack(side='right', fill='y')
        self.history.pack(side='left', fill='both', expand=True)
        self.history.configure(state='disabled')

    def _fit_layout(self, event):
        if event.widget is not self.root:
            return
        compact = event.height < 760
        self.details.configure(height=2 if compact else 5)

    @staticmethod
    def _set_text(widget, text):
        widget.configure(state='normal')
        widget.delete('1.0', 'end')
        widget.insert('1.0', text)
        widget.configure(state='disabled')

    def _allow_switch(self):
        if self.reason.get('1.0', 'end-1c').strip():
            return messagebox.askyesno('검토 세션 변경', '작성 중인 사유를 지우고 다른 로그를 여시겠습니까?', parent=self.root)
        return True

    def _open_live(self):
        if self._allow_switch():
            self._switch(self.live_path)

    def _choose_file(self):
        if not self._allow_switch():
            return
        selected = filedialog.askopenfilename(parent=self.root, title='검토할 모니터링 CSV',
                    initialdir=str(self.live_path.parent), filetypes=[('CSV 기록', '*.csv')])
        if selected:
            self._switch(Path(selected))

    def _switch(self, path):
        self.path = Path(path).resolve()
        self.snapshot = None
        self.review_snapshot = None
        self.signature = None
        self.reason.delete('1.0', 'end')
        self.examinee.set('')
        self.decision.set('판단 보류')
        self.follow.set(self.path == self.live_path)
        self.page_end = None
        self._request_refresh()

    def _include_latest(self):
        if self.pending_command or self.snapshot is None:
            return
        self.review_snapshot = self.snapshot
        self._scope_label()
        self._fill_events()

    def _scope_label(self):
        cut, live = self.review_snapshot, self.snapshot
        if not cut or not live:
            return
        self.scope_notice.set(f'이번 검토: 사건 순번 1–{cut.through_sequence}, C={cut.cumulative:.2f}까지 고정 | '
                              f'검토 중 추가된 누적분 {max(0, live.cumulative-cut.cumulative):.2f}점은 미포함')

    def _request_refresh(self):
        # Invalidate any read of an old file or earlier manual refresh.
        self.read_token += 1
        self.next_read_at = 0.0
        self.signature = None

    def _refresh(self, force=False, loaded=None):
        try:
            if loaded is None:
                # Explicit synchronous API for tests/tools. UI reads use the worker.
                self.read_token += 1
                stat = self.path.stat() if self.path.exists() else None
                signature = (str(self.path), stat.st_size, stat.st_mtime_ns) if stat else (str(self.path), None)
                if not force and signature == self.signature:
                    return
                incoming = read_snapshot(self.path)
            else:
                signature, incoming = loaded
            if self.snapshot and incoming.session_id != self.snapshot.session_id:
                if self.reason.get('1.0', 'end-1c').strip():
                    archives = sorted((self.live_path.parent / 'sessions').glob(f'{self.snapshot.session_id}_*.csv'))
                    if archives:
                        self.path = archives[-1]
                        self.snapshot = replace(self.snapshot, path=self.path)
                    self.follow.set(False)
                    self.signature = None
                    self.notice.set('새 세션이 시작됐습니다. 작성 중인 검토는 유지했습니다. 완료 후 현재 세션 보기를 누르세요.')
                    self.path_label.configure(text=f'검토 보류 중: {self.path}')
                    return
                self.page_end = None
                self.examinee.set('')
                self.decision.set('판단 보류')
                self.tree.selection_remove(self.tree.selection())
            self.signature = signature
            self.snapshot = incoming
            alerts = [e for e in incoming.events if e.kind == 'REVIEW_REQUESTED']
            alert_id = alerts[-1].row.get('EventId') if alerts else None
            if alert_id is not None and alert_id != self.last_alert_id:
                self.root.deiconify()
                self.root.lift()
                self.root.bell()
            self.last_alert_id = alert_id
            if self.review_snapshot is None or self.review_snapshot.session_id != incoming.session_id:
                self.review_snapshot = incoming
            self._scope_label()
            self.path_label.configure(text=f'세션 시작: {incoming.started_at or "대기"}  |  기록: {self.path.name}')
            latest = incoming.latest
            self.cards[0].configure(text=f'{latest.score:.1f}' if latest else '—')
            modern = latest and 'CumulativeScore' in latest.row
            self.cards[1].configure(text=f'{incoming.cumulative:.1f}' if modern else '이전 형식')
            unreviewed = max(0.0, incoming.cumulative-latest.reviewed) if modern else 0
            threshold = float(latest.row['ReviewThreshold']) if modern else 100
            self.cards[2].configure(text=f'{unreviewed:.1f} / {threshold:g}' if modern else '—')
            state = '확인 대기' if modern and latest.row['ReviewPending'] == '1' else '감시 중'
            self.cards[3].configure(text=f'{state} · 완료 {latest.reviewed:.1f}' if modern else '이전 기록')
            ended = any(e.kind == 'SESSION_END' for e in incoming.events)
            label = '종료 기록 있음' if ended else '마지막 기록: ' + (latest.row['WallTime'] if latest else '없음')
            self.notice.set(f'{label}  ·  {len(incoming.events)}개 기록  {incoming.warning}' + (' · 마지막 행 기록 중' if incoming.pending else ''))
            self._fill_events()
            self._history()
        except (OSError, ValueError, UnicodeError) as error:
            self.notice.set(f'로그 읽기 대기: {error}')

    def _latest_page(self):
        self.page_end = None
        self._fill_events()

    def _older_page(self):
        if self.visible_events:
            self.page_end = self.visible_events[-1].index - 1
            self._fill_events()

    def _fill_events(self):
        if not self.snapshot:
            self.tree.delete(*self.tree.get_children())
            return
        events = self.snapshot.events
        mode = self.filter.get()
        if mode == '검토 이벤트':
            events = tuple(e for e in events if e.needs_review)
        elif mode == '점수 가산 이벤트':
            events = tuple(e for e in events if e.contribution > 0)
        total = len(events)
        if self.page_end is not None:
            events = tuple(e for e in events if e.index <= self.page_end)
        self.visible_events = tuple(reversed(events[-300:]))
        self.page_label.configure(text=f'전체 {total:,}건 · 이 페이지 {len(self.visible_events)}건')
        self.older_button.configure(state='normal' if len(events) > 300 else 'disabled')
        if self.table_session != self.snapshot.session_id:
            self.tree.delete(*self.tree.get_children())
            self.table_session = self.snapshot.session_id
        wanted = {str(e.index) for e in self.visible_events}
        remove = [iid for iid in self.tree.get_children() if iid not in wanted]
        if remove:
            self.tree.delete(*remove)
        # Keep unchanged rows and selections: a 1 Hz status append should not
        # rebuild thousands of widgets or move the row being inspected.
        for position, event in enumerate(self.visible_events):
            row, iid = event.row, str(event.index)
            values = (elapsed_text(event.elapsed),
                      ('[미포함] ' if self.review_snapshot and event.index > len(self.review_snapshot.events) else '') + event_name(event.kind),
                      row['Value'][:32], f"{float(row['DurationSec']):.1f}", f'{event.contribution:.2f}',
                      f'{event.score:.1f}', f'{event.cumulative:.1f}')
            tags = (row['RiskState'],)
            if not self.tree.exists(iid):
                self.tree.insert('', position, iid=iid, values=values, tags=tags)
            else:
                if tuple(map(str, self.tree.item(iid, 'values'))) != values or self.tree.item(iid, 'tags') != tags:
                    self.tree.item(iid, values=values, tags=tags)
                if self.tree.index(iid) != position:
                    self.tree.move(iid, '', position)
        self._show_event()

    def _show_event(self):
        selection = self.tree.selection()
        if not selection or not self.snapshot:
            self._set_text(self.details, '사건을 선택하면 발생 시각, 지속시간, 방향·값과 원본 근거를 표시합니다.\n기여점수는 해당 이벤트 발생 시점의 값이며 현재 총점이나 부정행위 확률이 아닙니다.')
            return
        event = self.snapshot.events[int(selection[-1]) - 1]
        row = event.row
        text = (f"선택 {len(selection)}건 · {row['WallTime']} · 경과 {elapsed_text(event.elapsed)}\n"
                f"{event_name(event.kind)} ({event.kind}) | 값: {row['Value']} | 지속 {row['DurationSec']}초\n"
                f"이벤트 기여 {event.contribution:.2f}점 | 당시 위험도 {event.score:.1f} | {STATE_NAMES.get(row['RiskState'], row['RiskState'])}\n"
                f"사건 ID: {row.get('EventId', '이전 형식')} | 결합 ID: {row.get('RelatedEventIds', '')}\n"
                f"C={event.cumulative:.2f} / B={event.reviewed:.2f} / 가중치={row.get('Weight', '이전 형식')} | 보정 계수: {row['Confidence']} (부정행위 확률 아님)\n근거: {row['Context']}")
        self._set_text(self.details, text)

    def _history(self):
        records = decision_history(self.review_dir, self.snapshot.session_id if self.snapshot else '')
        lines = [f"{r['reviewed_at']}\n{r['reviewer']} · {r['decision']}\n{r['reason']}" for r in records]
        self._set_text(self.history, '\n\n'.join(lines) or '저장된 판단이 없습니다.')

    def _save(self):
        if self.snapshot is None:
            return
        if self.pending_command:
            messagebox.showinfo('조치 처리 중', '이전 제어 요청의 처리 결과를 기다리고 있습니다.', parent=self.root)
            return
        try:
            saved = save_decision(self.review_snapshot, self.review_dir, reviewer=self.reviewer.get(),
                                  examinee=self.examinee.get(), decision=self.decision.get(),
                                  reason=self.reason.get('1.0', 'end-1c'),
                                  selected_indices=tuple(int(item) for item in self.tree.selection()))
        except (OSError, ValueError) as error:
            messagebox.showerror('판단 저장 실패', str(error), parent=self.root)
            return
        self.reason.delete('1.0', 'end')
        self._history()
        try:
            self.pending_command = request_control(self.live_path, saved)
        except (OSError, ValueError) as error:
            self.command_notice.set(str(error))
            return
        if self.pending_command:
            self.command_notice.set('판단 저장 완료 · 모니터링 제어 요청 전달 대기')
        else:
            self.command_notice.set('판단과 검토한 CSV 근거를 저장했습니다.')

    def _poll(self):
        if self.poll_id is not None:
            self.root.after_cancel(self.poll_id)
            self.poll_id = None
        if self.closed:
            return
        result = self.loader.take()
        if result is not None:
            token, signature, incoming, error = result
            if token == self.read_token:
                if error:
                    self.notice.set('로그 읽기 대기: ' + error)
                elif incoming is not None:
                    self._refresh(loaded=(signature, incoming))
        now = time.monotonic()
        if (self.follow.get() or self.snapshot is None or self.signature is None) and now >= self.next_read_at:
            if self.loader.request(self.path, self.read_token, self.signature):
                self.next_read_at = now + 1.0
        if self.pending_command:
            status, message = command_status(self.pending_command)
            self.command_notice.set(message)
            if status in {'completed', 'rejected', 'error'}:
                self.pending_command = None
                if status == 'completed':
                    self.command_notice.set(message + ' 다음 사건은 검토 범위 포함 버튼으로 확인하세요.')
        self.poll_id = self.root.after(100, self._poll)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.poll_id is not None:
            self.root.after_cancel(self.poll_id)
            self.poll_id = None
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description='감독관 CSV 검토창')
    parser.add_argument('--log', type=Path, default=Config().log_path)
    parser.add_argument('--control-log', type=Path,
                        help='실행 중인 감시기의 현재 CSV 경로; 검토 근거 경로와 별도로 지정')
    parser.add_argument('--auto-review', action='store_true')
    parser.add_argument('--seat-label', default='', help='선택한 자리 표시; 해당 세션 검토에 한정')
    arguments = parser.parse_args()
    root = tk.Tk()
    ReviewerApp(root, arguments.log, arguments.auto_review, arguments.control_log, arguments.seat_label)
    root.mainloop()


if __name__ == '__main__':
    main()
