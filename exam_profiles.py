"""User-editable launch profiles shared by coding and standalone CBT exams."""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

BASE_DIR = Path(__file__).resolve().parent
PROFILE_PATH = BASE_DIR / 'exam_profiles.json'
from proctor_link import ConnectionSettings, load_connection, save_connection


@dataclass(frozen=True)
class ExamProfile:
    id: str
    name: str
    executable: str
    arguments: tuple[str, ...] = ()
    working_directory: str = ''
    kind: str = 'generic'
    platform: str = 'windows'
    console: bool = False
    window_keywords: tuple[str, ...] = ()
    allowed_windows: tuple[dict, ...] = ()

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise ValueError('프로필은 항목별 객체여야 합니다.')
        for name in ('arguments', 'window_keywords'):
            if not isinstance(data.get(name, []), list) or not all(isinstance(v, str) for v in data.get(name, [])):
                raise ValueError(f'{name}은 문자열 목록이어야 합니다.')
        for name in ('id', 'name', 'executable', 'working_directory', 'kind', 'platform'):
            if name in data and not isinstance(data[name], str):
                raise ValueError(f'{name}은 문자열이어야 합니다.')
        if not isinstance(data.get('console', False), bool):
            raise ValueError('console은 true/false여야 합니다.')
        rules = data.get('allowed_windows', [])
        if not isinstance(rules, list):
            raise ValueError('allowed_windows는 규칙 목록이어야 합니다.')
        for rule in rules:
            if (not isinstance(rule, dict) or set(rule) != {'executable', 'title_keywords'}
                    or not isinstance(rule['executable'], str) or not Path(rule['executable']).is_absolute()
                    or not isinstance(rule['title_keywords'], list) or not rule['title_keywords']
                    or not all(isinstance(k, str) and k.strip() for k in rule['title_keywords'])):
                raise ValueError('허용 창 규칙에는 실행 파일 절대경로와 비어 있지 않은 제목 키워드 목록이 필요합니다.')
        result = cls(**{**data, 'arguments': tuple(data.get('arguments', [])),
                        'window_keywords': tuple(data.get('window_keywords', [])), 'allowed_windows': tuple(rules)})
        if not result.id or not result.name.strip() or not result.executable.strip():
            raise ValueError('프로필 ID, 이름, 실행 파일을 입력하세요.')
        if result.kind not in {'generic', 'vscode', 'ipython'} or result.platform not in {'windows', 'linux'}:
            raise ValueError('지원하지 않는 실행 방식 또는 운영체제입니다.')
        return result

    def expand(self, text: str, session_dir: Path) -> str:
        for key, value in {'python': sys.executable, 'project': str(BASE_DIR),
                           'session_dir': str(session_dir)}.items():
            text = text.replace('{' + key + '}', value)
        return os.path.expanduser(os.path.expandvars(text))

    def command(self, session_dir: Path) -> tuple[list[str], Path]:
        current = 'windows' if os.name == 'nt' else 'linux'
        if self.platform != current:
            raise ValueError(f'{self.name}: {self.platform}용 프로필입니다. 현재 PC는 {current}입니다.')
        executable = self.expand(self.executable, session_dir)
        resolved = shutil.which(executable) or (str(Path(executable).resolve()) if Path(executable).is_file() else '')
        if not resolved:
            raise ValueError(f'실행 파일을 찾을 수 없습니다: {executable}')
        if os.name == 'nt' and Path(resolved).suffix.lower() != '.exe':
            raise ValueError('Windows에서는 실제 .exe 파일을 선택하세요. .cmd/.bat 바로가기는 지원하지 않습니다.')
        if Path(resolved).name.lower() in {'wsl.exe', 'ubuntu.exe', 'wsl', 'ubuntu'}:
            raise ValueError('WSL 실행기로 원격 Linux 앱을 제어할 수 없습니다. Ubuntu 안에서 감시기를 실행하고 앱을 등록하세요.')
        cwd = Path(self.expand(self.working_directory or '{project}', session_dir)).resolve()
        if not cwd.is_dir():
            raise ValueError(f'작업 폴더를 찾을 수 없습니다: {cwd}')
        args = [self.expand(value, session_dir) for value in self.arguments]
        if self.kind == 'vscode':
            if Path(resolved).with_name('data').is_dir():
                raise ValueError('Portable VS Code는 독립 프로필이 무시됩니다. 일반 설치본 Code.exe를 선택하세요.')
            if any(a.startswith(('--user-data-dir', '--reuse-window')) for a in args):
                raise ValueError('VS Code 독립 실행 옵션은 자동으로 지정됩니다. 중복 옵션을 제거하세요.')
            args = ['--new-window', '--user-data-dir', str(session_dir / 'vscode-profile'), *args]
        return [resolved, *args], cwd


def default_profiles():
    if os.name == 'nt':
        candidates = [Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs/Microsoft VS Code/Code.exe',
                      Path(os.environ.get('ProgramFiles', '')) / 'Microsoft VS Code/Code.exe']
        code = next((str(path) for path in candidates if path.is_file()), 'Code.exe')
    else:
        code = 'code'
    platform = 'windows' if os.name == 'nt' else 'linux'
    return [ExamProfile('vscode', '코드 시험 · VS Code', code, ('{project}/exam_workspace',),
                        '{project}/exam_workspace', 'vscode', platform),
            ExamProfile('ipython', '코드 시험 · IPython', '{python}', ('-m', 'IPython'),
                        '{project}/exam_workspace', 'ipython', platform, True)]


def load_profiles(path: Path = PROFILE_PATH) -> list[ExamProfile]:
    if not path.exists():
        return default_profiles()
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('profiles'), list):
        raise ValueError('시험 프로필 파일 형식이 잘못됐습니다.')
    profiles = [ExamProfile.from_dict(row) for row in data['profiles']]
    if len({p.id for p in profiles}) != len(profiles):
        raise ValueError('중복된 프로필 ID가 있습니다.')
    return profiles


def save_profiles(profiles: list[ExamProfile], path: Path = PROFILE_PATH):
    if len({p.id for p in profiles}) != len(profiles):
        raise ValueError('중복된 프로필 ID가 있습니다.')
    payload = {'version': 1, 'profiles': [asdict(profile) for profile in profiles]}
    # Validate the serialized form before replacing an existing configuration.
    for row in json.loads(json.dumps(payload))['profiles']:
        ExamProfile.from_dict(row)
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)



@dataclass(frozen=True)
class LaunchSelection:
    profile: ExamProfile
    display_mode: str = 'exhibition'
    connection: ConnectionSettings | None = None

    def __post_init__(self):
        if self.display_mode not in {'exhibition', 'operation'}:
            raise ValueError('전시 모드 또는 실제 운용 모드를 선택하세요.')


class LaunchWindow:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        from ui_theme import apply_theme, header, ScrollArea
        self.root = root
        self.result = None
        self.current_id = None
        self.profiles = load_profiles()
        self.connection_settings = load_connection()
        (BASE_DIR / 'exam_workspace').mkdir(exist_ok=True)
        apply_theme(root, '시작 준비', (900, 730), (720, 540))
        outer = ttk.Frame(root, padding=22)
        outer.pack(fill='both', expand=True)
        header(outer, '01 / 02', '어떤 방식으로 실행할까요?',
               '표시 방식과 시험 환경을 선택하세요. 두 모드의 감지 기준과 점수 계산은 같습니다.')
        self.mode = tk.StringVar(master=self.root, value='exhibition')
        self.note = tk.StringVar(master=self.root, value='설정은 이 PC에 저장됩니다.')
        self.summary = tk.StringVar(master=self.root, )
        self.picker = ttk.Combobox(outer, state='readonly', values=[p.name for p in self.profiles])
        ttk.Label(outer, text='시험 프로그램', font=('Malgun Gothic', 11, 'bold')).pack(anchor='w', pady=(0, 5))
        self.picker.pack(fill='x', pady=(0, 12))
        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill='both', expand=True)
        mode_page = ScrollArea(self.tabs)
        self.tabs.add(mode_page, text='모드 선택')
        start = mode_page.body
        editor = ScrollArea(self.tabs)
        self.tabs.add(editor, text='시험 환경 설정')
        network = ttk.Frame(self.tabs, padding=18)
        self.tabs.add(network, text='감독관 연결')
        self.network_enabled = tk.BooleanVar(master=root, value=self.connection_settings.enabled)
        self.network_code = tk.StringVar(master=root, value=self.connection_settings.code)
        self.network_seat = tk.StringVar(master=root, value=str(self.connection_settings.seat))
        ttk.Checkbutton(network, text='감독관 PC로 실시간 영상·사건 보내기', variable=self.network_enabled).pack(anchor='w', pady=(0,16))
        ttk.Label(network, text='감독관 PC에서 복사한 연결 코드').pack(anchor='w')
        ttk.Entry(network, textvariable=self.network_code, show='●').pack(fill='x', pady=(6,16))
        ttk.Label(network, text='이 PC의 자리 번호 · 다른 PC와 겹치지 않게 입력').pack(anchor='w')
        ttk.Spinbox(network, from_=1, to=64, textvariable=self.network_seat, width=10).pack(anchor='w', pady=6)
        ttk.Label(network, text='연결하면 감독관 PC에 이 자리의 영상과 사건이 표시됩니다. 감독관이 기록한 판단은 해당 시험 세션에 적용됩니다. 연결이 끊겨도 이 PC의 감지와 원본 로그는 계속 유지됩니다.',wraplength=680).pack(anchor='w',pady=16)

        for mode, title, detail in (
            ('exhibition', '전시 모드', '카메라 영상과 행동 안내를 화면에 표시합니다.\n관람객에게 감지 동작을 보여줄 때 사용합니다.'),
            ('operation', '실제 운용 모드', '얼굴·시선 보정 중에만 영상을 표시하고 완료되면 자동으로 닫습니다.\n이후에도 감지·기록과 감독관 영상 전송은 계속됩니다.'),
        ):
            card = ttk.LabelFrame(start, text=title, padding=12)
            card.pack(fill='x', pady=(0, 12))
            ttk.Radiobutton(card, text=detail, variable=self.mode, value=mode).pack(anchor='w')
        ttk.Label(start, textvariable=self.summary, wraplength=730, style='Muted.TLabel').pack(anchor='w', pady=(4, 10))
        ttk.Label(start, text='감독관 확인 기준에 도달해도 시험은 계속됩니다.\n시험 중단·재시험은 감독관이 근거를 확인한 뒤 결정합니다.',
                  wraplength=730).pack(anchor='w')
        form = editor.body
        form.columnconfigure(1, weight=1)
        self.name, self.executable, self.cwd = tk.StringVar(master=self.root, ), tk.StringVar(master=self.root, ), tk.StringVar(master=self.root, )
        self.kind_labels = {'generic': '일반 프로그램 · CBT', 'vscode': 'VS Code 독립 시험 창', 'ipython': 'IPython 콘솔'}
        self.kind = tk.StringVar(master=self.root, value=self.kind_labels['generic'])
        self.platform = tk.StringVar(master=self.root, value='windows' if os.name == 'nt' else 'linux')
        self.console, self.keywords = tk.BooleanVar(master=self.root, ), tk.StringVar(master=self.root, )
        for row, (label, variable) in enumerate((('환경 이름', self.name), ('실행 파일', self.executable), ('작업 폴더', self.cwd))):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=7)
            ttk.Entry(form, textvariable=variable).grid(row=row, column=1, sticky='ew')
        ttk.Button(form, text='찾기', command=self._pick_exe).grid(row=1, column=2, padx=6)
        ttk.Button(form, text='찾기', command=self._pick_dir).grid(row=2, column=2, padx=6)
        ttk.Label(form, text='운영체제').grid(row=3, column=0, sticky='w', pady=7)
        ttk.Combobox(form, textvariable=self.platform, values=('windows','linux'), state='readonly').grid(row=3, column=1, sticky='w')
        ttk.Label(form, text='실행 방식').grid(row=4, column=0, sticky='w', pady=7)
        ttk.Combobox(form, textvariable=self.kind, values=tuple(self.kind_labels.values()), state='readonly', width=28).grid(row=4, column=1, sticky='w')
        ttk.Label(form, text='실행 옵션\n한 줄에 하나').grid(row=5, column=0, sticky='nw', pady=10)
        self.args = tk.Text(form, height=3, width=45, font=('Malgun Gothic',10), relief='solid', borderwidth=1)
        self.args.grid(row=5, column=1, columnspan=2, sticky='ew', pady=7)
        ttk.Checkbutton(form, text='별도 콘솔 창 열기 (IPython 등)', variable=self.console).grid(row=6, column=1, sticky='w', pady=7)
        ttk.Label(form, text='창 제목 키워드').grid(row=7, column=0, sticky='w', pady=7)
        ttk.Entry(form, textvariable=self.keywords).grid(row=7, column=1, sticky='ew')
        ttk.Label(form, text='선택 항목이며 쉼표로 구분합니다. 외부 허용 창은 기존 allowed_windows 설정을 사용합니다.\nLinux 창 감시·웹 CBT·원격 앱은 별도 연동 검증이 필요합니다.',
                  wraplength=600, style='Muted.TLabel').grid(row=8, column=1, columnspan=2, sticky='w', pady=10)
        footer = ttk.Frame(outer)
        footer.pack(side='bottom', fill='x', pady=(14,0), before=self.tabs)
        ttk.Button(footer, text='환경 추가', command=self.new).pack(side='left')
        ttk.Button(footer, text='설정 저장', command=self.save).pack(side='left', padx=8)
        ttk.Button(footer, text='감독관 화면', command=self.open_supervisor).pack(side='left')
        self.start_button = ttk.Button(footer, text='입력 확인으로 →', style='Primary.TButton',
                                      command=lambda: self.save(start=True))
        self.start_button.pack(side='right')
        ttk.Label(outer, textvariable=self.note, style='Muted.TLabel', wraplength=800).pack(side='bottom', anchor='w', pady=(8,0), before=footer)
        self.picker.bind('<<ComboboxSelected>>', self.load)
        if self.profiles:
            self.picker.current(0)
            self.load()
        else:
            self.new()

    def open_supervisor(self):
        import subprocess
        subprocess.Popen([sys.executable, str(BASE_DIR/'supervisor.py')], cwd=BASE_DIR,
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))

    def _pick_exe(self):
        from tkinter import filedialog
        value = filedialog.askopenfilename(parent=self.root, title='시험 프로그램 실행 파일')
        if value: self.executable.set(value)

    def _pick_dir(self):
        from tkinter import filedialog
        value = filedialog.askdirectory(parent=self.root, title='시험 작업 폴더')
        if value: self.cwd.set(value)

    def load(self, _event=None):
        index = self.picker.current()
        if index < 0: return
        p = self.profiles[index]
        self.current_id = p.id
        for variable, value in ((self.name,p.name),(self.executable,p.executable),(self.cwd,p.working_directory),
                                (self.kind,self.kind_labels[p.kind]),(self.platform,p.platform),
                                (self.console,p.console),(self.keywords,','.join(p.window_keywords))):
            variable.set(value)
        self.args.delete('1.0','end')
        self.args.insert('1.0','\n'.join(p.arguments))
        self.summary.set(f'선택한 환경: {p.name} · {self.kind_labels[p.kind]}\n경로와 실행 옵션은 「시험 환경 설정」 탭에서 확인하세요.')

    def new(self):
        self.current_id = None
        self.picker.set('새 환경')
        self.name.set('새 시험 환경')
        self.executable.set('')
        self.cwd.set(str(BASE_DIR/'exam_workspace'))
        self.kind.set(self.kind_labels['generic'])
        self.platform.set('windows' if os.name == 'nt' else 'linux')
        self.console.set(False)
        self.keywords.set('')
        self.args.delete('1.0','end')
        self.summary.set('시험 프로그램을 설정한 뒤 저장하세요.')
        self.tabs.select(1)

    def save(self, start=False):
        from tkinter import messagebox
        try:
            p = ExamProfile.from_dict({
                'id': self.current_id or uuid4().hex, 'name': self.name.get().strip(),
                'executable': self.executable.get().strip(), 'working_directory': self.cwd.get().strip(),
                'kind': next(key for key,label in self.kind_labels.items() if label==self.kind.get()),
                'platform': self.platform.get(), 'console': self.console.get(),
                'arguments': [s for s in self.args.get('1.0','end-1c').splitlines() if s],
                'window_keywords': [s.strip().lower() for s in self.keywords.get().split(',') if s.strip()],
                'allowed_windows': list(next((old.allowed_windows for old in self.profiles if old.id==self.current_id), ())),
            })
            connection = ConnectionSettings(self.network_enabled.get(),int(self.network_seat.get()),
                self.network_code.get().strip(),self.connection_settings.client_id).validate()
            selection = LaunchSelection(p, self.mode.get(), connection if connection.enabled else None)
            if start:
                p.command(BASE_DIR/'exam_runs'/'validation')
                if p.kind == 'ipython':
                    import subprocess
                    command, folder = p.command(BASE_DIR/'exam_runs'/'validation')
                    try:
                        check = subprocess.run([command[0],'-c','import IPython'],cwd=folder,
                            capture_output=True,timeout=10,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    except subprocess.TimeoutExpired:
                        raise ValueError('선택한 Python의 IPython 확인 시간이 초과됐습니다.')
                    if check.returncode:
                        raise ValueError('선택한 Python에 IPython이 설치되어 있지 않습니다.')
            updated = [p if old.id==p.id else old for old in self.profiles]
            if self.current_id is None: updated.append(p)
            save_profiles(updated)
            if connection.enabled or self.connection_settings.enabled:
                save_connection(connection)
            self.connection_settings = connection
            self.profiles[:] = updated
            self.current_id = p.id
            self.picker.configure(values=[old.name for old in updated])
            self.picker.current(next(i for i,old in enumerate(updated) if old.id==p.id))
            self.summary.set(f'선택한 환경: {p.name} · {self.kind_labels[p.kind]}')
            self.note.set('환경 설정을 저장했습니다.')
            if start:
                self.result = selection
                self.root.destroy()
        except (OSError, ValueError, TypeError) as error:
            messagebox.showerror('환경 설정 확인',str(error),parent=self.root)


def choose_launch() -> LaunchSelection | None:
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    try:
        window = LaunchWindow(root)
    except (OSError, ValueError, TypeError) as error:
        messagebox.showerror('시험 설정 읽기 실패',str(error),parent=root)
        root.destroy()
        return None
    root.mainloop()
    return window.result


def choose_profile() -> ExamProfile | None:
    """Compatibility entry point for callers that only need an exam profile."""
    selection = choose_launch()
    return selection.profile if selection else None
