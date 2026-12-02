"""Synthetic seven-seat TLS integration; never reads the user's session or camera."""
from __future__ import annotations
import base64
import hashlib
import io
import json
import os
import subprocess
from contextlib import ExitStack
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from config import Config
from event_logger import EventLogger
from models import RiskEvent, VisionFrameResult
from proctor_link import (ConnectionSettings, FrameSender, SupervisorServer, STALE_SEC,
                          complete_records, decode_code, post_packet)
from review_control import ReviewControl, request_control, command_status
from review_session import ReviewSession
from reviewer_data import read_snapshot, save_decision
from risk_engine import RiskEngine
from supervisor import SupervisorApp


class SupervisorLinkTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.server=SupervisorServer(self.root/'supervisor','127.0.0.1',0).start()
        self.clients=[]

    def tearDown(self):
        for _,_,_,sender,_ in self.clients: sender.close()
        self.server.close();self.temp.cleanup()

    def client(self,seat=1,settings=None):
        path=self.root/f'client-{seat}-{len(self.clients)}'/'events.csv'
        cfg=Config(log_path=path,review_threshold=50)
        engine=RiskEngine(cfg);logger=EventLogger(path,100);logger.engine=engine
        logger.write(RiskEvent(100,'system','SESSION_START',0,value=logger.session_id),0,'NORMAL')
        settings=settings or ConnectionSettings(True,seat,self.server.code('127.0.0.1'))
        sender=FrameSender(settings,logger);controller=ReviewControl(path,logger.session_id)
        result=(settings,engine,logger,sender,controller);self.clients.append(result);return result

    def add(self,client,points,kind='HEAD_AWAY',at=101):
        _,engine,logger,_,_=client
        event=RiskEvent(at,'vision' if kind=='HEAD_AWAY' else 'keyboard',kind,points)
        accepted,_=engine.add(event)
        for accepted_event in accepted:logger.write(accepted_event,engine.score,engine.state)
        engine.check_review()
        logger.write(RiskEvent(at,'system','SCORE_STATUS',0),engine.score,engine.state)
        return event

    def test_seven_independent_tls_streams_keep_seats_logs_and_frames_separate(self):
        clients=[self.client(seat) for seat in range(1,8)]
        for seat,client in enumerate(clients,1):
            self.add(client,seat)
            client[3].submit(np.full((180,320,3),seat*20,dtype=np.uint8))
        with ThreadPoolExecutor(max_workers=7) as pool:
            list(pool.map(lambda client:client[3].sync_once(),clients))
        states=self.server.registry.list_seats()
        self.assertEqual(set(states),set(range(1,8)))
        for seat,state in states.items():
            self.assertTrue(state.online());self.assertTrue(state.frame)
            self.assertEqual(state.snapshot.cumulative,seat)
            self.assertEqual(state.session_id,clients[seat-1][2].session_id)
            self.assertEqual(state.path.read_bytes(),clients[seat-1][2].session_path.read_bytes())
        self.assertFalse(list((self.root/'supervisor').rglob('*.jpg')))

    def test_same_event_retransmission_does_not_repeat_flash_and_zero_shortcut_does_not_flash(self):
        client=self.client();self.add(client,0,'CTRL+C');client[3].sync_once()
        self.assertEqual(self.server.registry.seats[1].blink_until,0)
        self.add(client,7,at=102);client[3].sync_once()
        deadline=self.server.registry.seats[1].blink_until
        client[3].offset=0;client[3].sync_once()
        self.assertEqual(self.server.registry.seats[1].blink_until,deadline)
        self.add(client,0,'ALT+TAB',103);client[3].sync_once()
        self.assertEqual(self.server.registry.seats[1].blink_until,deadline)
        self.assertEqual(self.server.registry.seats[1].snapshot.cumulative,7)

    def test_remote_continue_keeps_fixed_cutoff_and_new_events_realert_above_100(self):
        client=self.client();_,engine,logger,sender,controller=client
        self.add(client,51);sender.sync_once()
        state=self.server.registry.list_seats()[1]
        cutoff=state.snapshot
        saved=save_decision(cutoff,state.path.parent/'reviews',reviewer='synthetic proctor',
                            decision='계속 응시',reason='reviewed first event only')
        command_path=request_control(state.path,saved)
        self.add(client,55,at=110);sender.sync_once()
        command=controller.poll();self.assertIsNotNone(command)
        review=ReviewSession(engine,logger,controller,MagicMock())
        self.assertFalse(review.apply(command))
        self.assertEqual((engine.total_points,engine.reviewed_points),(106,51))
        self.assertTrue(engine.check_review())
        logger.write(RiskEvent(111,'system','SCORE_STATUS',0),engine.score,engine.state)
        sender.sync_once()
        remote=self.server.registry.list_seats()[1]
        self.assertEqual((remote.snapshot.cumulative,remote.snapshot.latest.reviewed),(106,51))
        self.assertEqual(command_status(command_path)[0],'completed')
        sender.sync_once();controller.last_poll=-1
        self.assertIsNone(controller.poll())
        self.assertEqual(read_snapshot(saved.with_name('reviewed_events.csv')).cumulative,51)

    def test_reminder_tls_retransmission_and_both_uis_preserve_fixed_scope(self):
        from reviewer import ReviewerApp
        client = self.client()
        _, engine, logger, sender, controller = client
        review = ReviewSession(engine, logger, controller, MagicMock())
        review.remote_active = lambda: True
        event = RiskEvent(100, 'vision', 'HEAD_AWAY', 51)
        accepted, _ = engine.add(event)
        for item in accepted: logger.write(item, engine.score, engine.state)
        with patch('review_session.time.monotonic', return_value=100): review.tick(100)
        sender.sync_once()
        state = self.server.registry.list_seats()[1]
        initial_id = state.latest_review_id
        root = tk.Tk(); root.withdraw()
        app = SupervisorApp(root, self.server)
        detail = tk.Toplevel(root)
        ui = ReviewerApp(detail, state.path)
        try:
            ui._refresh(True)
            cutoff = ui.review_snapshot
            with patch.object(root, 'lift') as wall_lift, patch.object(detail, 'lift') as detail_lift:
                with patch('review_session.time.monotonic', return_value=160): review.tick(160)
                sender.sync_once()
                state = self.server.registry.list_seats()[1]
                self.assertNotEqual(initial_id, state.latest_review_id)
                app._poll(); ui._refresh(True)
                wall_lift.assert_called_once(); detail_lift.assert_called_once()
                self.assertIs(ui.review_snapshot, cutoff)
                self.assertEqual((engine.total_points, engine.reviewed_points), (51, 0))
                sender.offset = 0; sender.sync_once()
                app._poll(); ui._refresh(True)
                wall_lift.assert_called_once(); detail_lift.assert_called_once()
                self.assertEqual(state.path.read_bytes(), logger.session_path.read_bytes())
                review.opener.assert_not_called()
        finally:
            ui.close(); app.closed = True
            # _poll was explicitly called above as well as scheduled by construction.
            for timer in root.tk.call('after', 'info'): root.after_cancel(timer)
            root.destroy()

    def test_remote_terminal_action_reaches_only_its_session_and_retest_archives_remain(self):
        first=self.client(1);second=self.client(2)
        for client in (first,second):self.add(client,51);client[3].sync_once()
        state=self.server.registry.list_seats()[1]
        saved=save_decision(state.snapshot,state.path.parent/'reviews',reviewer='synthetic',decision='재시험 요청',reason='test')
        request_control(state.path,saved)
        first[3].sync_once();second[3].sync_once()
        command=first[4].poll();self.assertEqual(command.action,'restart');self.assertIsNone(second[4].poll())
        self.assertTrue(ReviewSession(first[1],first[2],first[4],MagicMock()).apply(command))
        first[2].write(RiskEvent(120,'system','SESSION_END',0,value='RESTART'),first[1].score,first[1].state)
        first[4].complete(command);first[3].sync_once()
        before=state.path.read_bytes()
        restarted=self.client(1,first[0]);restarted[3].sync_once()
        self.assertNotEqual(self.server.registry.seats[1].session_id,first[2].session_id)
        self.assertEqual(self.server.registry.seats[1].snapshot.cumulative,0)
        self.assertEqual(state.path.read_bytes(),before)
        with self.assertRaises(ValueError):first[3].sync_once()
        self.assertIsNone(restarted[4].poll())

    def test_wrong_certificate_or_pairing_token_does_not_receive_any_logs(self):
        client=self.client();info=decode_code(client[0].code)
        for field in ('fingerprint','token'):
            changed=info|{field:'0'*64}
            code='CAP1-'+base64.urlsafe_b64encode(json.dumps(changed).encode()).decode()
            client[3].connection=replace(client[0],code=code)
            with self.assertRaises(ValueError):client[3].sync_once()
            self.assertEqual(self.server.registry.list_seats(),{})

    def test_different_pc_cannot_overwrite_occupied_seat(self):
        first=self.client();first[3].sync_once()
        other=self.client()
        with self.assertRaises(ValueError):other[3].sync_once()
        self.assertEqual(self.server.registry.seats[1].client_id,first[0].client_id)

    def test_stale_or_ended_camera_is_not_shown_as_live_and_click_does_not_review(self):
        client=self.client();self.add(client,51);client[3].submit(np.zeros((180,320,3),np.uint8));client[3].sync_once()
        root=tk.Tk();root.withdraw();app=SupervisorApp(root,self.server)
        try:
            root.deiconify();root.update()
            state=self.server.registry.list_seats()[1];now=time.monotonic()
            tile=app.tiles[1];tile.show(state,now)
            self.assertTrue(any(tile.canvas.type(item)=='image' for item in tile.canvas.find_all()))
            app.select(1)
            self.assertEqual(client[1].reviewed_points,0)
            tile.show(state,now+STALE_SEC+1)
            self.assertFalse(any(tile.canvas.type(item)=='image' for item in tile.canvas.find_all()))
            self.assertIn('연결 끊김',tile.status.cget('text'))
            self.assertIn('확인 대기 유지',tile.status.cget('text'))
            self.assertEqual(len(app.tiles),7)
        finally:
            # Leave server ownership to tearDown.
            app.closed=True
            root.after_cancel(app.poll_id)
            root.destroy()

    def test_review_windows_are_scoped_to_the_seat_path_and_show_seat_identity(self):
        first=self.client(1);second=self.client(2)
        first[3].sync_once();second[3].sync_once()
        states=self.server.registry.list_seats()
        root=tk.Tk();root.withdraw();app=SupervisorApp(root,self.server)
        try:
            process=MagicMock(pid=123);process.poll.return_value=None
            with patch('supervisor.subprocess.Popen',return_value=process) as launch, patch('review_session._restore_review_window') as restore:
                app.open_review(states[1].path,'same-untrusted-session-id',1)
                app.open_review(states[2].path,'same-untrusted-session-id',2)
                self.assertEqual(launch.call_count,2)
                self.assertEqual(launch.call_args.args[0][-2:],['--seat-label','자리 2'])
                app.open_review(states[1].path,'same-untrusted-session-id',1)
                self.assertEqual(launch.call_count,2);restore.assert_called_once_with(123)
            from reviewer import ReviewerApp
            detail=tk.Toplevel(root)
            reviewer=ReviewerApp(detail,states[1].path,seat_label='자리 1')
            self.assertIn('자리 1',detail.title());reviewer.close()
        finally:
            app.closed=True;root.after_cancel(app.poll_id);root.destroy()

    def test_slow_or_missing_network_does_not_block_frame_submission(self):
        client=self.client();sender=client[3];entered=threading.Event();release=threading.Event()
        def delayed(*args):
            entered.set();release.wait(2);raise OSError('synthetic network outage')
        with patch('proctor_link.post_packet',side_effect=delayed):
            sender.start();self.assertTrue(entered.wait(1))
            started=time.monotonic()
            for _ in range(20):sender.submit(np.zeros((180,320,3),np.uint8))
            self.assertLess(time.monotonic()-started,.3)
            self.add(client,51)
            self.assertEqual(read_snapshot(client[2].path).cumulative,51)
            release.set();sender.close()
        self.assertIn('전송 미완료',sender.status)
        self.assertEqual(json.loads(sender.transfer_report.read_text(encoding='utf-8'))['status'],'pending')

    def test_split_quoted_multiline_csv_records_are_not_sent_partially(self):
        client=self.client();logger=client[2]
        logger.write(RiskEvent(101,'system','NOTE',0,context='line one\nline two, with quotes "here"'),0,'NORMAL')
        raw=logger.session_path.read_bytes()
        part=raw[:raw.index(b'line two')]
        self.assertNotIn(b'line one',complete_records(part))
        self.assertEqual(complete_records(raw),raw)

    @unittest.skipUnless(os.name=='nt', 'Windows managed process integration')
    def test_remote_human_stop_in_main_only_closes_owned_exam_and_returns_result(self):
        import main as app
        from exam_profiles import ExamProfile
        from exam_process import ExamApplication
        from typing_setup import TypingReference
        cfg=Config(display_mode='operation', log_path=self.root/'full-loop'/'events.csv',review_threshold=50)
        connection=ConnectionSettings(True,1,self.server.code('127.0.0.1'))
        profile=ExamProfile('synthetic','synthetic remote CBT',sys.executable,
                            ('-c','import time; time.sleep(60)'),str(self.root))
        unrelated=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],creationflags=subprocess.CREATE_NO_WINDOW)
        targets=[];saved_paths=[];frame_count=[0]
        def make_target(*args):
            target=ExamApplication(*args);targets.append(target);return target
        cap=MagicMock();cap.isOpened.return_value=True;cap.get.return_value=30
        def read():
            frame_count[0]+=1
            self.assertTrue(targets[0].alive());self.assertIsNone(unrelated.poll())
            state=self.server.registry.list_seats().get(1)
            if state and state.snapshot and state.snapshot.cumulative>=51 and not saved_paths:
                saved=save_decision(state.snapshot,state.path.parent/'reviews',reviewer='synthetic',decision='퇴장 조치 결정',reason='end-to-end synthetic test')
                saved_paths.append(request_control(state.path,saved))
            if frame_count[0]>160:self.fail('remote command did not reach main')
            time.sleep(.02)
            return True,np.zeros((180,320,3),np.uint8)
        cap.read.side_effect=read
        vision=MagicMock()
        vision.process.side_effect=lambda *args:VisionFrameResult(calibration_ready=True,events=[RiskEvent(args[-1],'vision','HEAD_AWAY',51)] if frame_count[0]==1 else [])
        panel=MagicMock();panel.take_reset_request.return_value=False;panel.is_foreground.return_value=False
        window=MagicMock(focus_lost=False,focus_lost_since=None)
        popup=MagicMock(pid=-1);popup.poll.return_value=None
        try:
            with ExitStack() as stack:
                for name,value in [('Config',cfg),('run_typing_setup',TypingReference(300)),('VisionMonitor',vision),
                    ('KeyboardMonitor',MagicMock()),('WindowActivityMonitor',window),('ClipboardChangeMonitor',MagicMock()),
                    ('ExitMonitor',MagicMock()),('OperationPanel',panel),('_open_reviewer',popup)]:
                    stack.enter_context(patch.object(app,name,return_value=value))
                stack.enter_context(patch.object(app,'ExamApplication',side_effect=make_target))
                stack.enter_context(patch.object(app.cv2,'VideoCapture',return_value=cap))
                stack.enter_context(patch.object(app,'print_summary'))
                stack.enter_context(patch.object(app.signal,'signal'))
                for name in ('namedWindow','imshow','waitKey','destroyAllWindows'):
                    stack.enter_context(patch.object(app.cv2,name,side_effect=AssertionError('operation must not show HighGUI')))
                app.run_application(profile,connection=connection)
            self.assertFalse(targets[0].alive());self.assertIsNone(unrelated.poll())
            self.assertEqual(len(saved_paths),1)
            self.assertEqual(command_status(saved_paths[0])[0],'completed')
            state=self.server.registry.list_seats()[1]
            self.assertTrue(state.ended)
            self.assertEqual(state.snapshot.cumulative,51)
            self.assertTrue(any(e.kind=='EXAM_APP_STOPPED' for e in state.snapshot.events))
            cap.release.assert_called_once();panel.close.assert_called_once()
        finally:
            for target in targets:target.close()
            unrelated.terminate();unrelated.wait(timeout=5)

    def test_wrong_session_decision_is_never_published_to_local_command_queue(self):
        first=self.client(1);second=self.client(2)
        for client in (first,second):self.add(client,51);client[3].sync_once()
        state=self.server.registry.list_seats()[1]
        saved=save_decision(state.snapshot,state.path.parent/'reviews',reviewer='synthetic',decision='시험 중단 결정',reason='test')
        bundle={'record':json.loads(saved.read_text(encoding='utf-8')),'evidence':base64.b64encode(saved.with_name('reviewed_events.csv').read_bytes()).decode()}
        with self.assertRaises(ValueError):second[3]._accept_decision(bundle)
        self.assertIsNone(second[4].poll())


if __name__=='__main__':unittest.main()
