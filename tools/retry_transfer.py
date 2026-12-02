"""Retry an archived session's evidence/results; never run exam control commands."""
import argparse
from dataclasses import replace
import json
import math
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from proctor_link import ConnectionSettings, FrameSender
from reviewer_data import read_snapshot
from session_lock import SessionLock


def retry_transfer(report_path, *, code=None, timeout=30):
    record=json.loads(Path(report_path).read_text(encoding='utf-8-sig'))
    if record.get('version')!=1:
        raise ValueError('지원하지 않는 전송 확인 파일')
    session_path=Path(record['session_path'])
    snapshot=read_snapshot(session_path)
    if (snapshot.warning or snapshot.pending or snapshot.session_id!=record['session_id']
            or not any(e.kind=='SESSION_END' for e in snapshot.events)):
        raise ValueError('종료된 세션의 온전한 원본 기록이 필요합니다.')
    connection=ConnectionSettings(**record['connection'])
    if code is not None:
        connection=replace(connection,code=code)
    connection.validate()
    if not math.isfinite(timeout) or timeout<=0:
        raise ValueError('재전송 제한 시간은 양수여야 합니다.')
    logger=SimpleNamespace(path=Path(record['log_path']),session_path=session_path,
                           session_id=record['session_id'],lock=threading.Lock())
    with SessionLock(session_path.with_suffix('.transfer.lock')):
        sender=FrameSender(connection,logger)
        # Starting at zero verifies existing server bytes, including when the
        # previous shutdown's acknowledgement was lost. The original is untouched.
        sender.stop.set()
        sender.start()
        return sender.close(timeout=timeout)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report',type=Path)
    parser.add_argument('--code',help='감독관이 재시작된 경우 새 연결 코드')
    parser.add_argument('--timeout',type=float,default=30)
    args=parser.parse_args()
    try:
        complete=retry_transfer(args.report,code=args.code,timeout=args.timeout)
    except (OSError,ValueError,KeyError,TypeError) as error:
        print(f'재전송 실패: {error}',file=sys.stderr)
        return 1
    print('감독관 기록 전달 확인 완료' if complete else '미전송 기록이 남아 있습니다. 원본은 보존했습니다.')
    return 0 if complete else 1


if __name__=='__main__':
    raise SystemExit(main())
