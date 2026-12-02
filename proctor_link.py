"""TLS camera/evidence relay. Frames stay in memory; human decisions reuse ReviewControl."""
from __future__ import annotations
import base64
import csv
import hashlib
import hmac
import http.client
import io
import json
import math
import os
import re
import secrets
import socket
import ssl
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from PIL import Image
from reviewer_data import FIELDS, read_snapshot, append_snapshot
from review_control import _write_json, request_control

BASE_DIR = Path(__file__).resolve().parent
CONNECTION_PATH = BASE_DIR / 'supervisor_connection.json'
MAX_CHUNK = 512 * 1024
MAX_LOG = 64 * 1024 * 1024
STALE_SEC = 8.0


def _unpack(text):
    return base64.b64decode(text, validate=True)


def _pack(raw):
    return base64.b64encode(raw).decode('ascii')


def _identity(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('잘못된 세션/장치 ID')
    return value


def _review_id(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
        raise ValueError('잘못된 검토 ID')
    return value


@dataclass(frozen=True)
class ConnectionSettings:
    enabled: bool = False
    seat: int = 1
    code: str = ''
    client_id: str = field(default_factory=lambda: uuid4().hex)

    def validate(self):
        if type(self.enabled) is not bool:
            raise ValueError('감독관 연결 여부는 true/false여야 합니다.')
        if type(self.seat) is not int or not 1 <= self.seat <= 64:
            raise ValueError('자리 번호는 1~64 사이여야 합니다.')
        _identity(self.client_id)
        if self.enabled:
            decode_code(self.code)
        return self


def load_connection(path=CONNECTION_PATH):
    if not Path(path).exists():
        return ConnectionSettings()
    return ConnectionSettings(**json.loads(Path(path).read_text(encoding='utf-8-sig'))).validate()


def save_connection(settings, path=CONNECTION_PATH):
    settings.validate()
    _write_json(Path(path), asdict(settings))


def decode_code(code):
    try:
        if len(code) > 4096 or not code.startswith('CAP1-'):
            raise ValueError()
        result = json.loads(base64.urlsafe_b64decode(code[5:].encode('ascii')))
        if (set(result) != {'host','port','token','fingerprint'}
                or not isinstance(result['host'],str) or not result['host'] or len(result['host'])>253
                or any(c in result['host'] for c in '/\\\r\n\t ')
                or type(result['port']) is not int or not 1<=result['port']<=65535
                or not re.fullmatch('[0-9a-f]{64}',result['token'])
                or not re.fullmatch('[0-9a-f]{64}',result['fingerprint'])):
            raise ValueError()
        return result
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise ValueError('감독관 PC에서 복사한 연결 코드를 입력하세요.') from None


def complete_records(raw):
    """Keep complete CSV records, including quoted multiline values, within one chunk."""
    text = raw[:MAX_CHUNK].decode('utf-8',errors='ignore')
    stream=io.StringIO(text,newline=''); end=0
    try:
        for row in csv.reader(stream,strict=True):
            pos=stream.tell()
            if len(row)==len(FIELDS) and text[pos-1] == '\n':
                end=pos
    except csv.Error:
        pass
    return text[:end].encode('utf-8')


def create_certificate(folder):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    key=ec.generate_private_key(ec.SECP256R1())
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Capstone supervisor')])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name)
          .public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=7))
          .sign(key,hashes.SHA256()))
    cert_path,key_path=folder/'certificate.pem',folder/'private.key'
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    return cert_path,key_path,cert.fingerprint(hashes.SHA256()).hex()


@dataclass
class SeatState:
    seat: int
    client_id: str
    session_id: str
    path: Path
    last_seen: float = 0
    frame_at: float = 0
    frame: bytes = b''
    frame_version: int = 0
    snapshot: object = None
    blink_until: float = 0
    latest_event: object = None
    event_ids: set = field(default_factory=set)
    ended: bool = False
    video_status: str = ''
    review_failed: bool = False
    # None supports older/manual SeatState fixtures; production caches alert IDs.
    latest_review_id: str | None = None
    log_signature: tuple | None = None

    def online(self, now=None):
        return not self.ended and (time.monotonic() if now is None else now)-self.last_seen < STALE_SEC


class SeatRegistry:
    def __init__(self, directory):
        self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock();self.seats={}

    def list_seats(self):
        from dataclasses import replace
        with self.lock:
            return {seat:replace(state) for seat,state in self.seats.items()}

    def receive(self, packet):
        if not isinstance(packet,dict): raise ValueError('전송 객체 형식 오류')
        seat=packet.get('seat');client=_identity(packet.get('client_id'));sid=_identity(packet.get('session_id'))
        if type(seat) is not int or not 1<=seat<=64:
            raise ValueError('잘못된 자리 번호')
        offset=packet.get('offset')
        if type(offset) is not int or not 0<=offset<=MAX_LOG:
            raise ValueError('잘못된 로그 위치')
        chunk=_unpack(packet.get('log',''));frame=_unpack(packet.get('frame',''))
        if len(chunk)>MAX_CHUNK or len(frame)>300_000:
            raise ValueError('전송 크기 초과')
        if frame:
            with Image.open(io.BytesIO(frame)) as im:
                if im.format!='JPEG' or im.width>1280 or im.height>720:
                    raise ValueError('영상 크기/형식 오류')
                im.verify()
        with self.lock:
            state=self.seats.get(seat)
            if state and state.client_id!=client:
                raise ValueError('다른 PC가 사용하는 자리 번호입니다.')
            if state and state.session_id!=sid:
                if state.online():
                    raise ValueError('기존 자리 세션이 아직 진행 중입니다.')
                old=self.directory/str(seat)/client/sid/'events.csv'
                if old.exists():
                    raise ValueError('이전 세션으로 되돌릴 수 없습니다.')
                state=None
            if state is None:
                path=self.directory/str(seat)/client/sid/'events.csv'
                path.parent.mkdir(parents=True,exist_ok=True)
                state=SeatState(seat,client,sid,path)
                self.seats[seat]=state
            stat = state.path.stat() if state.path.exists() else None
            size = stat.st_size if stat else 0
            signature = (size, stat.st_mtime_ns) if stat else None
            if size and (state.snapshot is None or state.log_signature != signature):
                # One recovery read if an existing file changed outside this receiver.
                with state.path.open('r', encoding='utf-8-sig', newline='') as stream:
                    if next(csv.reader(stream), []) != list(FIELDS):
                        raise ValueError('현재 세션 로그 형식이 아닙니다.')
                recovered = read_snapshot(state.path)
                if (recovered.warning or recovered.pending
                        or (recovered.events and recovered.session_id != sid)
                        or (recovered.events and tuple(recovered.events[0].row) != FIELDS)):
                    raise ValueError('손상되거나 다른 세션의 사건 로그')
                self._publish_events(state, recovered, recovered.events)
                state.log_signature = signature
            if offset > size:
                return {'offset': size, 'decisions': []}
            if offset < size:
                # Retransmission verifies its byte range, not the entire log.
                with state.path.open('rb') as stream:
                    stream.seek(offset)
                    if stream.read(len(chunk)) != chunk:
                        raise ValueError('로그 재전송 내용 불일치')
            elif chunk:
                if size + len(chunk) > MAX_LOG:
                    raise ValueError('이 세션의 감독관 로그 용량 한도 초과; 응시자 PC 원본 유지')
                previous = state.snapshot if size else None
                snapshot = append_snapshot(previous, chunk, state.path)
                if snapshot.events and snapshot.session_id != sid:
                    raise ValueError('손상되거나 다른 세션의 사건 로그')
                # Validate before append. Readers already tolerate a record in flight.
                # Roll a failed write back to the last acknowledged byte boundary.
                try:
                    with state.path.open('ab') as stream:
                        if stream.write(chunk) != len(chunk):
                            raise OSError('감독관 로그 추가 기록이 완료되지 않았습니다.')
                except OSError:
                    if state.path.exists() and state.path.stat().st_size != size:
                        with state.path.open('r+b') as stream:
                            stream.truncate(size)
                    raise
                added = snapshot.events[len(previous.events):] if previous else snapshot.events
                self._publish_events(state, snapshot, added)
                stat = state.path.stat()
                state.log_signature = (stat.st_size, stat.st_mtime_ns)
            state.last_seen=time.monotonic()
            if frame and not state.ended:
                state.frame=frame;state.frame_at=state.last_seen;state.frame_version+=1
            if state.ended:
                state.frame=b''
            self._results(state,packet.get('results',[]))
            decisions=self._decisions(state)
            return {'offset':state.path.stat().st_size if state.path.exists() else 0,'decisions':decisions}

    def _publish_events(self, state, snapshot, events):
        state.snapshot = snapshot
        if state.latest_review_id is None:
            state.latest_review_id = ''
        for event in events:
            event_id = event.row['EventId']
            if event_id in state.event_ids:
                continue
            state.event_ids.add(event_id)
            if event.kind == 'VIDEO_STATUS':
                from monitor_health import VIDEO_MESSAGES
                value = event.row['Value']
                state.video_status = value if value in VIDEO_MESSAGES else ''
            elif event.kind == 'REVIEW_WINDOW_FAILED':
                state.review_failed = True
            elif event.kind == 'REVIEW_WINDOW_RECOVERED':
                state.review_failed = False
            elif event.kind == 'REVIEW_REQUESTED':
                state.latest_review_id = event_id
            elif event.kind == 'SESSION_END':
                state.ended = True
            if event.contribution > 0:
                state.latest_event = event
                state.blink_until = time.monotonic() + 6

    def _decisions(self,state):
        result=[]
        folder=state.path.parent
        for path in sorted((folder/'review_commands'/state.session_id).glob('*.json')):
            if path.name.endswith('.result.json'):
                continue
            status=path.with_suffix('.result.json')
            if status.exists() and json.loads(status.read_text(encoding='utf-8')).get('status') in {'completed','rejected','error'}:
                continue
            rid=_review_id(path.stem)
            record_path=folder/'reviews'/state.session_id/rid/'decision.json'
            record=json.loads(record_path.read_text(encoding='utf-8'))
            result.append({'record':record,'evidence':_pack(record_path.with_name('reviewed_events.csv').read_bytes())})
        return result[:8]

    def _results(self,state,results):
        if not isinstance(results,list) or len(results)>1000:
            raise ValueError('잘못된 판단 결과 목록')
        folder=state.path.parent
        for result in results:
            rid=_review_id(result.get('review_id'))
            command=folder/'review_commands'/state.session_id/f'{rid}.json'
            if (result.get('session_id')!=state.session_id or not command.exists()
                    or result.get('status') not in {'received','completed','rejected','error'}):
                raise ValueError('다른 세션 또는 요청되지 않은 판단 결과')
            if json.loads(command.read_text(encoding='utf-8'))['action']!=result.get('action'):
                raise ValueError('조치 결과 불일치')
            result_path=command.with_suffix('.result.json')
            if result_path.exists() and json.loads(result_path.read_text(encoding='utf-8')).get('status') in {'completed','rejected','error'}:
                continue
            _write_json(result_path,result)
            _write_json(folder/'reviews'/state.session_id/rid/'control_result.json',result)


class SupervisorServer:
    def __init__(self,directory,host='0.0.0.0',port=8765):
        self.directory=Path(directory);self.registry=SeatRegistry(self.directory/'seats')
        self.token=secrets.token_hex(32)
        cert,key,self.fingerprint=create_certificate(self.directory/'tls')
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass  # Tokens/frames are never written to HTTP access logs.
            def do_POST(self):
                try:
                    if self.path!='/update' or not hmac.compare_digest(self.headers.get('Authorization',''), 'Bearer '+owner.token):
                        self.send_error(403);return
                    length=int(self.headers.get('Content-Length','0'))
                    if not 0<length<2*1024*1024:
                        self.send_error(413);return
                    self.connection.settimeout(3)
                    raw=self.rfile.read(length)
                    if len(raw)!=length: raise ValueError('불완전한 요청')
                    result=owner.registry.receive(json.loads(raw))
                    body=json.dumps(result,ensure_ascii=False).encode('utf-8')
                    self.send_response(200);self.send_header('Content-Type','application/json')
                    self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
                except (ValueError,TypeError,KeyError,OSError) as error:
                    body=json.dumps({'error':str(error)},ensure_ascii=False).encode('utf-8')
                    try:
                        self.send_response(400);self.send_header('Content-Length',str(len(body)))
                        self.end_headers();self.wfile.write(body)
                    except OSError: pass
        class Server(ThreadingHTTPServer):
            daemon_threads=True
            block_on_close=False
            def get_request(self):
                connection,address=super().get_request()
                connection.settimeout(3)
                try: return self.tls.wrap_socket(connection,server_side=True),address
                except Exception:
                    connection.close();raise
        self.http=Server((host,port),Handler)
        self.http.tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.http.tls.minimum_version=ssl.TLSVersion.TLSv1_2
        self.http.tls.load_cert_chain(cert,key)
        self.port=self.http.server_port
        self.thread=threading.Thread(target=self.http.serve_forever,daemon=True)

    def start(self):
        self.thread.start()
        return self

    def code(self,host):
        data={'host':host,'port':self.port,'token':self.token,'fingerprint':self.fingerprint}
        code='CAP1-'+base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        decode_code(code)
        return code

    def close(self):
        if self.thread.is_alive():
            self.http.shutdown();self.thread.join(timeout=3)
        self.http.server_close()


def post_packet(connection, packet):
    info=decode_code(connection.code)
    # A pairing code pins the exact certificate; no insecure fallback is allowed.
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname=False;context.verify_mode=ssl.CERT_NONE
    context.minimum_version=ssl.TLSVersion.TLSv1_2
    client=http.client.HTTPSConnection(info['host'],info['port'],context=context,timeout=2)
    try:
        client.connect()
        actual=hashlib.sha256(client.sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(actual,info['fingerprint']):
            raise ValueError('감독관 인증서가 연결 코드와 다릅니다. 전송하지 않았습니다.')
        client.request('POST','/update',json.dumps(packet).encode('utf-8'),
                       {'Authorization':'Bearer '+info['token'],'Content-Type':'application/json'})
        response=client.getresponse();raw=response.read(MAX_LOG*2+1)
        if len(raw)>MAX_LOG*2: raise ValueError('감독관 응답 크기 초과')
        data=json.loads(raw)
        if response.status!=200: raise ValueError(data.get('error','감독관 연결 거부'))
        return data
    finally:
        client.close()


class FrameSender:
    def __init__(self,connection,logger):
        self.connection=connection.validate();self.logger=logger;self.offset=0
        self._lock=threading.Lock();self._frame=None;self._last_submit=0
        self.stop=threading.Event();self.last_success=0;self.status='감독관 연결 중'
        self.thread=threading.Thread(target=self._run,daemon=True)
        self._sync_lock=threading.Lock()
        self._close_deadline=None
        self._final_sync_ok=False
        self.transfer_report=self.logger.path.parent/'transfer_reports'/f'{self.logger.session_id}.json'

    @property
    def connected(self):
        return self.last_success>0 and time.monotonic()-self.last_success<STALE_SEC

    def start(self):
        self.thread.start()

    def submit(self,frame):
        now=time.monotonic()
        if now-self._last_submit<1/3: return
        self._last_submit=now
        import cv2
        height,width=frame.shape[:2]
        scale=min(1.0,640/width,360/height)
        small=cv2.resize(frame,(max(1,round(width*scale)),max(1,round(height*scale))))
        with self._lock: self._frame=small

    def sync_once(self):
        # A recovery/closing caller must never send a second concurrent offset.
        with self._sync_lock:
            return self._sync_once()

    def _sync_once(self):
        import cv2
        with self._lock:
            frame=self._frame;self._frame=None
        jpeg=b''
        if frame is not None:
            ok,encoded=cv2.imencode('.jpg',frame,[cv2.IMWRITE_JPEG_QUALITY,65])
            if ok: jpeg=encoded.tobytes()
        with self.logger.lock:
            with self.logger.session_path.open('rb') as stream:
                stream.seek(self.offset);chunk=complete_records(stream.read(MAX_CHUNK))
        results=[]
        folder=self.logger.path.parent/'review_commands'/self.logger.session_id
        for path in folder.glob('*.result.json'):
            value=json.loads(path.read_text(encoding='utf-8'))
            # A rejected malformed local command may not have these fields.
            if value.get('session_id')==self.logger.session_id and value.get('review_id'):
                results.append(value)
        data=post_packet(self.connection,{'seat':self.connection.seat,'client_id':self.connection.client_id,
            'session_id':self.logger.session_id,'offset':self.offset,'log':_pack(chunk),
            'frame':_pack(jpeg),'results':results})
        offset=data['offset']
        if type(offset) is not int or not 0<=offset<=self.logger.session_path.stat().st_size:
            raise ValueError('잘못된 로그 수신 확인')
        self.offset=offset
        # Closing/replaying a finished session transports evidence and results only.
        # Never enqueue a late human command after the monitor has stopped polling.
        if not self.stop.is_set():
            for decision in data.get('decisions',[]): self._accept_decision(decision)
        self.last_success=time.monotonic();self.status=f'감독관 연결됨 · 자리 {self.connection.seat}'

    def _accept_decision(self,bundle):
        record=bundle['record'];rid=_review_id(record.get('review_id'))
        if record.get('session_id')!=self.logger.session_id:
            raise ValueError('다른 세션에 대한 감독관 판단')
        evidence=_unpack(bundle['evidence'])
        if hashlib.sha256(evidence).hexdigest()!=record.get('evidence_sha256'):
            raise ValueError('전송된 검토 근거 해시 불일치')
        folder=self.logger.path.parent/'reviews'/self.logger.session_id/rid
        decision=folder/'decision.json'
        if decision.exists():
            if json.loads(decision.read_text(encoding='utf-8'))!=record:
                raise ValueError('이미 받은 감독관 판단이 변경됐습니다.')
        else:
            folder.mkdir(parents=True,exist_ok=True)
            folder.joinpath('reviewed_events.csv').write_bytes(evidence)
            _write_json(decision,record)
        command=self.logger.path.parent/'review_commands'/self.logger.session_id/f'{rid}.json'
        if not command.exists() and not command.with_suffix('.result.json').exists():
            # The existing poller validates the evidence against this PC's live
            # log before any score watermark or application control is applied.
            request_control(self.logger.path,decision)

    def _run(self):
        while True:
            finishing=self.stop.is_set()
            if finishing and self._close_deadline is not None and time.monotonic() >= self._close_deadline:
                return
            success=False
            try:
                self.sync_once()
                success=True
            except (OSError,ValueError,KeyError,TypeError,http.client.HTTPException) as error:
                self.status='감독관 연결 확인 필요 · '+str(error)[:120]
            if finishing:
                self._final_sync_ok=success
                if success and self.offset >= self.logger.session_path.stat().st_size:
                    return
                # Drain all chunks without the live frame interval, but do not
                # hang shutdown forever when the other PC is unreachable.
                if not success:
                    remaining=max(0.0,(self._close_deadline or time.monotonic())-time.monotonic())
                    time.sleep(min(.2,remaining))
            else:
                self.stop.wait(1/3)

    def close(self, timeout=5.0):
        if not math.isfinite(timeout) or timeout<0:
            raise ValueError('종료 전송 제한 시간은 유한한 0 이상의 수여야 합니다.')
        if self._close_deadline is None:
            self._close_deadline=time.monotonic()+max(0.0,timeout)
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=max(0.0,self._close_deadline-time.monotonic()))
        size=self.logger.session_path.stat().st_size
        complete=not self.thread.is_alive() and self._final_sync_ok and self.offset >= size
        record={'version':1, 'session_id':self.logger.session_id,
                'session_path':str(self.logger.session_path.resolve()),
                'log_path':str(self.logger.path.resolve()), 'connection':asdict(self.connection),
                'acknowledged_bytes':self.offset, 'local_bytes':size,
                'status':'completed' if complete else 'pending',
                'message':self.status,
                'updated_at':datetime.now().astimezone().isoformat(timespec='seconds')}
        try:
            _write_json(self.transfer_report,record)
        except OSError as error:
            self.status='전송 결과 기록 실패 · '+str(error)[:120]
            print(self.status,flush=True)
            return False
        if not complete:
            self.status=f'감독관 전송 미완료 · 원본 보존 · {self.transfer_report}'
            print(self.status,flush=True)
        return complete
