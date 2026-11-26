"""Large synthetic logs: background reads, stable cutoffs, bounded Tk rows."""
import csv
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from reviewer import ReviewerApp
from reviewer_data import FIELDS, read_snapshot, save_decision


def synthetic_log(path, count, sid=None):
    sid = sid or uuid4().hex
    with path.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS); writer.writeheader()
        for i in range(count):
            row = {k: '' for k in FIELDS}
            row.update(WallTime='2026-11-26T12:00:00', ElapsedSec=str(i), Source='system',
                Event='SESSION_START' if i==0 else 'HEAD_AWAY', Value=sid if i==0 else 'LEFT',
                DurationSec='2', Confidence='1', ScoreContribution='0' if i==0 else '1',
                RiskScore='1', RiskState='NORMAL', SessionId=sid, EventId=uuid4().hex,
                EventSequence=str(i), Weight='1', CumulativeScore=str(i), ReviewedScore='0',
                ReviewedThrough='0', ReviewPending='0', ReviewThreshold='100')
            writer.writerow(row)
    return sid


class ReviewerResponsivenessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'events.csv'
        synthetic_log(self.path, 1201)
        self.root = tk.Tk(); self.root.withdraw()
        self.ui = ReviewerApp(self.root, self.path)
        self.addCleanup(self.ui.close)

    def wait_for(self, condition):
        deadline = time.monotonic()+3
        while not condition() and time.monotonic()<deadline:
            self.root.update(); time.sleep(.005)
        self.assertTrue(condition())

    def test_paging_keeps_complete_evidence_and_unchanged_rows_are_not_rebuilt(self):
        self.wait_for(lambda: self.ui.snapshot is not None)
        ui = self.ui
        self.assertEqual(len(ui.tree.get_children()),300)
        cutoff = ui.review_snapshot
        selected = ui.tree.get_children()[5]
        ui.tree.selection_set(selected)
        with patch.object(ui.tree,'insert',wraps=ui.tree.insert) as insert, patch.object(ui.tree,'delete',wraps=ui.tree.delete) as delete:
            ui._fill_events()
            insert.assert_not_called(); delete.assert_not_called()
        self.assertEqual(ui.tree.selection(),(selected,))
        seen = set(ui.tree.get_children())
        for _ in range(3):
            ui._older_page(); seen.update(ui.tree.get_children())
        self.assertEqual(len(seen),1200)
        self.assertEqual(str(ui.older_button.cget('state')),'disabled')
        self.assertIs(ui.review_snapshot,cutoff)
        saved=save_decision(cutoff,Path(self.temp.name)/'reviews',reviewer='test',decision='계속 응시',reason='synthetic pagination')
        evidence=read_snapshot(saved.with_name('reviewed_events.csv'))
        self.assertEqual(len(evidence.events),1201)
        self.assertEqual(evidence.cumulative,1200)
        ui._latest_page()
        self.assertEqual(ui.tree.get_children()[0],'1201')

    def test_slow_reader_does_not_block_tk_or_control_acknowledgement(self):
        self.wait_for(lambda: self.ui.snapshot is not None)
        ui=self.ui; gate=threading.Event(); entered=threading.Event()
        def slow(path):
            entered.set(); gate.wait(3); return read_snapshot(path)
        try:
            with patch('review_loader.read_snapshot',side_effect=slow):
                ui._request_refresh(); ui._poll()
                self.assertTrue(entered.wait(1))
                heartbeat=[];self.root.after(1,lambda:heartbeat.append(True))
                ui.pending_command=Path(self.temp.name)/'command.json'
                with patch('reviewer.command_status',return_value=('completed','synthetic complete')):
                    start=time.perf_counter(); ui._poll()
                    self.assertLess(time.perf_counter()-start,.1)
                self.wait_for(lambda: bool(heartbeat))
                self.assertIsNone(ui.pending_command)
        finally:
            gate.set()
            if ui.loader.thread: ui.loader.thread.join(2)

    def test_result_for_previous_file_cannot_replace_new_session(self):
        self.wait_for(lambda: self.ui.snapshot is not None)
        ui=self.ui;gate=threading.Event();entered=threading.Event()
        original=read_snapshot(self.path)
        def slow(path):
            entered.set();gate.wait(3);return original
        new=Path(self.temp.name)/'new.csv';new_sid=synthetic_log(new,4)
        try:
            with patch('review_loader.read_snapshot',side_effect=slow):
                ui._request_refresh();ui._poll();self.assertTrue(entered.wait(1))
                ui._switch(new)
                gate.set();ui.loader.thread.join(2)
            self.wait_for(lambda: ui.snapshot is not None and ui.snapshot.session_id==new_sid)
            self.assertEqual(ui.review_snapshot.session_id,new_sid)
            self.assertEqual(ui.snapshot.cumulative,3)
        finally:gate.set()


if __name__=='__main__':unittest.main()
