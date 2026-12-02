"""Fault injection with temporary records/TLS; no real camera or examinee data."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from config import Config
from event_logger import EventLogger
from models import RiskEvent
from proctor_link import ConnectionSettings, FrameSender, SupervisorServer, MAX_CHUNK
from risk_engine import RiskEngine
from supervisor import SupervisorApp
from tools.retry_transfer import retry_transfer


class TransferShutdownTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.server=SupervisorServer(self.root/'server','127.0.0.1',0).start()
        self.logger=EventLogger(self.root/'events.csv',100)
        self.logger.engine=RiskEngine(Config())
        self.logger.write(RiskEvent(100,'system','SESSION_START',0,value=self.logger.session_id),0,'NORMAL')
        self.sender=FrameSender(ConnectionSettings(True,1,self.server.code('127.0.0.1')),self.logger)

    def tearDown(self):
        if self.sender.thread.is_alive(): self.sender.close(timeout=.1)
        self.server.close();self.temp.cleanup()

    def backlog(self):
        for i in range(2200):
            self.logger.write(RiskEvent(101+i,'system','SCORE_STATUS',0,context='x'*350),0,'NORMAL')
        self.logger.write(RiskEvent(2400,'system','SESSION_END',0,value='ESC'),0,'NORMAL')
        self.assertGreater(self.logger.session_path.stat().st_size,MAX_CHUNK*2)

    def start_closing(self):
        self.sender.stop.set();self.sender.start()

    def test_shutdown_drains_all_chunks_and_end_exactly_once(self):
        self.backlog();original=self.logger.session_path.read_bytes()
        self.start_closing()
        self.assertTrue(self.sender.close())
        state=self.server.registry.list_seats()[1]
        self.assertTrue(state.ended)
        self.assertEqual(state.path.read_bytes(),original)
        report=json.loads(self.sender.transfer_report.read_text(encoding='utf-8'))
        self.assertEqual(report['status'],'completed')
        self.assertEqual(report['acknowledged_bytes'],len(original))
        self.assertTrue(self.sender.close())

    def test_temporary_outage_during_closing_retries_then_drains(self):
        self.backlog()
        from proctor_link import post_packet
        calls=[0]
        def flaky(*args):
            calls[0]+=1
            if calls[0]<3: raise OSError('synthetic temporary outage')
            return post_packet(*args)
        with patch('proctor_link.post_packet',side_effect=flaky):
            self.start_closing();self.assertTrue(self.sender.close())
        self.assertGreater(calls[0],3)
        self.assertTrue(self.server.registry.list_seats()[1].ended)

    def test_offline_timeout_preserves_report_and_later_recovery(self):
        self.backlog();original=self.logger.session_path.read_bytes()
        with patch('proctor_link.post_packet',side_effect=OSError('offline')):
            self.start_closing()
            started=time.monotonic()
            self.assertFalse(self.sender.close(timeout=.3))
            self.assertLess(time.monotonic()-started,1.0)
            self.sender.thread.join(1)
        report=json.loads(self.sender.transfer_report.read_text(encoding='utf-8'))
        self.assertEqual(report['status'],'pending')
        self.assertEqual(self.logger.session_path.read_bytes(),original)
        self.assertTrue(retry_transfer(self.sender.transfer_report))
        self.assertEqual(self.server.registry.list_seats()[1].path.read_bytes(),original)
        self.assertEqual(json.loads(self.sender.transfer_report.read_text(encoding='utf-8'))['status'],'completed')

    def test_recovery_with_new_supervisor_code_and_session_identity(self):
        self.backlog()
        self.sender.close(timeout=0)
        original_id=self.sender.connection.client_id
        old_server=self.server
        self.server=SupervisorServer(self.root/'replacement','127.0.0.1',0).start()
        old_server.close()
        self.assertTrue(retry_transfer(self.sender.transfer_report,code=self.server.code('127.0.0.1')))
        state=self.server.registry.list_seats()[1]
        self.assertEqual(state.client_id,original_id)
        self.assertTrue(state.ended)
        self.assertEqual(state.path.read_bytes(),self.logger.session_path.read_bytes())

    def test_incomplete_transfer_warns_visibly_once(self):
        from main import _finish_remote
        sender=MagicMock();sender.close.return_value=False
        sender._transfer_warning_shown=False
        with patch('tkinter.Tk') as window, patch('tkinter.messagebox.showwarning') as warning:
            _finish_remote(sender);_finish_remote(sender)
            warning.assert_called_once()
            self.assertIn('전송 미완료',warning.call_args.args[0])
            window.return_value.destroy.assert_called_once()

    def test_recovery_rejects_live_session(self):
        self.sender.close(timeout=0)
        with self.assertRaises(ValueError): retry_transfer(self.sender.transfer_report)

    def test_closing_never_accepts_a_late_control_command(self):
        self.logger.write(RiskEvent(101,'system','SESSION_END',0),0,'NORMAL')
        size=self.logger.session_path.stat().st_size
        with patch('proctor_link.post_packet',return_value={'offset':size,'decisions':[{'invalid':'late command'}]}), \
             patch.object(self.sender,'_accept_decision') as accept:
            self.start_closing();self.assertTrue(self.sender.close())
            accept.assert_not_called()

    def test_unresponsive_request_does_not_block_shutdown_or_claim_success(self):
        gate=threading.Event();entered=threading.Event()
        def blocked(*_):
            entered.set();gate.wait(3);raise OSError('offline')
        with patch('proctor_link.post_packet',side_effect=blocked):
            self.sender.start();self.assertTrue(entered.wait(1))
            started=time.monotonic()
            self.assertFalse(self.sender.close(timeout=.1))
            self.assertLess(time.monotonic()-started,.6)
            self.assertEqual(json.loads(self.sender.transfer_report.read_text(encoding='utf-8'))['status'],'pending')
            gate.set();self.sender.thread.join(2)


class ZSupervisorPopupRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.rootdir=Path(self.temp.name)
        self.server=SupervisorServer(self.rootdir/'server','127.0.0.1',0).start()
        self.root=tk.Tk();self.root.withdraw();self.app=SupervisorApp(self.root,self.server)
        self.path=self.rootdir/'events.csv';self.path.write_text('synthetic path',encoding='utf-8')
        self.process=MagicMock(pid=123);self.process.poll.return_value=None

    def tearDown(self):
        self.app.close();self.temp.cleanup();__import__('gc').collect()

    def test_spawn_failure_notice_retry_interval_and_recovery(self):
        with patch('supervisor.time.monotonic',return_value=100), \
             patch('supervisor.subprocess.Popen',side_effect=OSError('synthetic spawn failure')) as launch:
            self.assertFalse(self.app.open_review(self.path,'sid',1))
            self.assertIn('5초',self.app.review_notice.get())
            self.app.open_review(self.path,'sid',1)
            self.assertEqual(launch.call_count,1)
        with patch('supervisor.time.monotonic',return_value=104.999), \
             patch('supervisor.subprocess.Popen',return_value=self.process) as launch:
            self.app._retry_reviews({},104.999);launch.assert_not_called()
        with patch('supervisor.time.monotonic',return_value=105), \
             patch('supervisor.subprocess.Popen',return_value=self.process) as launch:
            self.app._retry_reviews({},105);launch.assert_called_once()
        self.assertFalse(self.app.review_retries)
        self.assertEqual(self.app.review_notice.get(),'')
        with patch('review_session._restore_review_window') as restore:
            self.app.open_review(self.path,'sid',1);restore.assert_called_once_with(123)

    def test_new_session_cancels_old_retry(self):
        with patch('supervisor.subprocess.Popen',side_effect=OSError('failure')):
            self.app.open_review(self.path,'old',1)
        state=MagicMock(session_id='new')
        with patch('supervisor.subprocess.Popen') as launch:
            self.app._retry_reviews({1:state},time.monotonic()+10);launch.assert_not_called()
        self.assertFalse(self.app.review_retries)

    def test_child_crash_retries_but_normal_close_does_not(self):
        key=str(self.path.resolve())
        state=MagicMock(session_id='sid',seat=1,path=self.path)
        self.app.reviewers[key]=self.process;self.process.poll.return_value=1
        self.app._retry_reviews({1:state},time.monotonic())
        self.assertIn(key,self.app.review_retries)
        self.app.review_retries.clear()
        self.app.reviewers[key]=self.process;self.process.poll.return_value=0
        self.app._retry_reviews({1:state},time.monotonic())
        self.assertFalse(self.app.review_retries)


if __name__=='__main__': unittest.main()
