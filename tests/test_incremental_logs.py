"""Incremental relay must preserve the original CSV and immutable review evidence."""
import csv
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from proctor_link import SeatRegistry, _pack
from reviewer_data import FIELDS, LEGACY_FIELDS, read_snapshot, save_decision


class IncrementalLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.registry = SeatRegistry(self.root/'server')
        self.sid, self.client = uuid4().hex, uuid4().hex
        self.packet = dict(seat=1, session_id=self.sid, client_id=self.client,
                           offset=0, log='', frame='', results=[])
        self.offset = 0

    def row(self, index, **overrides):
        row = dict.fromkeys(FIELDS, '')
        row.update(WallTime='2026-12-01T12:00:00+09:00', ElapsedSec=str(index),
                   Source='system' if index==0 else 'vision',
                   Event='SESSION_START' if index==0 else 'HEAD_AWAY',
                   Value=self.sid if index==0 else 'LEFT', DurationSec='2',
                   Confidence='1', ScoreContribution='0' if index==0 else '1',
                   RiskScore='1', RiskState='NORMAL', Context='합성 근거, "인용"\n여러 줄',
                   SessionId=self.sid, EventId=uuid4().hex, EventSequence=str(index),
                   Weight='1', CumulativeScore=str(index), ReviewedScore='0',
                   ReviewedThrough='0', ReviewPending='0', ReviewThreshold='100')
        row.update(overrides)
        return row

    def encode(self, rows, header=False, fields=FIELDS):
        stream=io.StringIO(newline='')
        writer=csv.DictWriter(stream,fieldnames=fields)
        if header: writer.writeheader()
        writer.writerows(rows)
        return stream.getvalue().encode('utf-8-sig' if header else 'utf-8')

    def send(self, chunk=b''):
        response=self.registry.receive(self.packet | {'offset':self.offset,'log':_pack(chunk)})
        self.offset=response['offset']
        return response

    @property
    def state(self):
        return self.registry.list_seats()[1]

    def seed(self, count=3):
        raw=self.encode([self.row(i) for i in range(count)],header=True)
        self.send(raw)
        return raw

    def assert_full_reader_matches(self):
        snapshot=self.state.snapshot
        disk=read_snapshot(self.state.path)
        self.assertEqual(snapshot.events,disk.events)
        self.assertEqual(snapshot.session_id,disk.session_id)
        self.assertEqual(snapshot.started_at,disk.started_at)
        self.assertEqual(snapshot.cumulative,disk.cumulative)
        self.assertEqual(snapshot.through_sequence,disk.through_sequence)

    def test_mixed_unicode_multiline_batches_match_full_reader_and_exact_bytes(self):
        raw=self.seed()
        for begin in (3,5,7):
            chunk=self.encode([self.row(i) for i in range(begin,begin+2)])
            self.send(chunk);raw+=chunk
            self.assertEqual(self.state.path.read_bytes(),raw)
            self.assert_full_reader_matches()

    def test_heartbeat_does_not_read_history(self):
        self.seed(1200)
        with patch('proctor_link.read_snapshot',side_effect=AssertionError('full parse')), \
             patch.object(Path,'read_bytes',side_effect=AssertionError('full file read')):
            for _ in range(10):self.send()
        self.assertEqual(len(self.state.snapshot.events),1200)

    def test_append_only_parses_small_new_chunk(self):
        self.seed(1200)
        import reviewer_data
        original=reviewer_data.snapshot_from_bytes
        sizes=[]
        def parse(raw,path):sizes.append(len(raw));return original(raw,path)
        chunk=self.encode([self.row(1200)])
        with patch('proctor_link.read_snapshot',side_effect=AssertionError('full parse')), \
             patch('reviewer_data.snapshot_from_bytes',side_effect=parse):
            self.send(chunk)
        self.assertEqual(len(sizes),1)
        self.assertLess(sizes[0],len(chunk)+500)
        self.assert_full_reader_matches()

    def test_retransmission_checks_bytes_without_recounting_or_new_blink(self):
        raw=self.seed();old=self.state
        with patch('proctor_link.read_snapshot',side_effect=AssertionError('full parse')), \
             patch.object(Path,'read_bytes',side_effect=AssertionError('full file read')):
            response=self.registry.receive(self.packet | {'log':_pack(raw)})
        self.assertEqual(response['offset'],len(raw))
        self.assertIs(self.state.snapshot,old.snapshot)
        self.assertEqual(self.state.blink_until,old.blink_until)

    def test_mismatched_retransmission_is_rejected(self):
        raw=self.seed();before=self.state.path.read_bytes()
        with self.assertRaises(ValueError):
            self.registry.receive(self.packet | {'log':_pack(raw.replace(b'LEFT',b'FAKE',1))})
        self.assertEqual(self.state.path.read_bytes(),before)

    def test_invalid_appends_leave_acknowledged_file_and_snapshot_unchanged(self):
        self.seed();before=self.state
        bad_rows=[self.row(3,SessionId=uuid4().hex),
                  self.row(3,CumulativeScore='0'),
                  self.row(3,Confidence='nan'),
                  self.row(3,Event='SESSION_START',Value=self.sid),
                  self.row(3,Weight='-1')]
        original=before.path.read_bytes()
        for row in bad_rows:
            with self.subTest(row=row),self.assertRaises(ValueError):
                self.send(self.encode([row]))
            self.assertIs(self.state.snapshot,before.snapshot)
            self.assertEqual(self.state.path.read_bytes(),original)

    def test_partial_csv_and_invalid_utf8_are_rejected(self):
        self.seed();before=self.state.path.read_bytes()
        raw=self.encode([self.row(3)])
        for chunk in (raw[:-2],raw+b'\xff\n'):
            with self.assertRaises(ValueError):self.send(chunk)
            self.assertEqual(self.state.path.read_bytes(),before)

    def test_initial_legacy_header_is_rejected(self):
        with self.assertRaises(ValueError):self.send(self.encode([],True,LEGACY_FIELDS))
        self.assertFalse(self.state.path.exists())

    def test_header_only_then_first_start_is_valid(self):
        self.send(self.encode([],True))
        self.send(self.encode([self.row(0),self.row(1)]))
        self.assert_full_reader_matches()

    def test_partial_disk_write_is_rolled_back_before_acknowledgement(self):
        before=self.seed();state=self.state;original_open=Path.open
        class BrokenWrite:
            def __enter__(self):self.stream=original_open(state.path,'ab');return self
            def write(self,data):self.stream.write(data[:len(data)//2]);self.stream.flush();raise OSError('synthetic write failure')
            def __exit__(self,*_):self.stream.close()
        def open_path(path,*args,**kwargs):
            if path==state.path and args and args[0]=='ab':return BrokenWrite()
            return original_open(path,*args,**kwargs)
        chunk=self.encode([self.row(3)])
        with patch.object(Path,'open',open_path),self.assertRaises(OSError):self.send(chunk)
        self.assertEqual(state.path.read_bytes(),before)
        self.assertIs(self.state.snapshot,state.snapshot)
        self.send(chunk)
        self.assert_full_reader_matches()

    def test_review_cutoff_is_immutable_when_new_records_arrive(self):
        self.seed();cutoff=self.state.snapshot
        self.send(self.encode([self.row(3)]))
        self.assertEqual(len(cutoff.events),3)
        self.assertEqual(cutoff.cumulative,2)
        saved=save_decision(cutoff,self.root/'reviews',reviewer='synthetic',decision='계속 응시',reason='fixed scope')
        evidence=read_snapshot(saved.with_name('reviewed_events.csv'))
        self.assertEqual(evidence.events,cutoff.events)
        self.assertEqual(self.state.snapshot.cumulative,3)

    def test_alert_and_health_cache_changes_only_for_new_events(self):
        self.seed()
        notice=self.row(3,Event='REVIEW_REQUESTED',Source='system',Weight='0',ScoreContribution='0',CumulativeScore='2')
        chunk=self.encode([notice,self.row(4,Event='VIDEO_STATUS',Value='FACE_TOO_SMALL',Source='system',Weight='0',ScoreContribution='0',CumulativeScore='2')])
        self.send(chunk)
        self.assertEqual(self.state.latest_review_id,notice['EventId'])
        self.assertEqual(self.state.video_status,'FACE_TOO_SMALL')
        self.assertEqual(self.state.snapshot.cumulative,2)

    def test_external_file_edit_is_revalidated(self):
        self.seed();state=self.state
        with state.path.open('ab') as stream:stream.write(b'broken,record\n')
        with self.assertRaises(ValueError):self.send()

    def test_existing_header_only_legacy_file_is_not_upgraded_implicitly(self):
        path = self.root/'server'/'1'/self.client/self.sid/'events.csv'
        path.parent.mkdir(parents=True)
        path.write_bytes(self.encode([],True,LEGACY_FIELDS))
        with self.assertRaises(ValueError):self.send()
        self.assertIsNone(self.state.snapshot)

    def test_size_limit_rejects_before_append(self):
        raw=self.seed();snapshot=self.state.snapshot
        chunk=self.encode([self.row(3)])
        with patch('proctor_link.MAX_LOG',len(raw)),self.assertRaises(ValueError):
            self.send(chunk)
        self.assertEqual(self.state.path.read_bytes(),raw)
        self.assertIs(self.state.snapshot,snapshot)

    def test_duplicate_session_start_across_batches_is_rejected(self):
        self.send(self.encode([self.row(0)],True))
        with self.assertRaises(ValueError):self.send(self.encode([self.row(0)]))


if __name__=='__main__':unittest.main()
