"""secondbrain-kit 공통 설정 — 경로·포트·실행 파일을 한 곳에서 정한다.

모든 스크립트는 여기서 기본값을 얻는다. 개별 환경변수(SB_KO_INDEX 등)는 여전히 우선한다.

  SB_HOME            데이터 루트 (기본 ~/.secondbrain)
  SB_CLAUDE_MEM_DIR  claude-mem 데이터 (기본 ~/.claude-mem)
  SB_MEM_BASE_URL    claude-mem worker URL (기본: claude-mem settings.json → 계산값)
  SB_CLAUDE_BIN      claude CLI (기본: PATH 탐색)
  SB_LLM_MODEL       배치 LLM 모델 (기본 sonnet)

표준 라이브러리만 쓴다(시스템 파이썬·venv 어디서든 import 가능해야 한다).
"""
import json
import os
import shutil
import sys
from pathlib import Path

IS_WINDOWS = os.name == 'nt'

# 윈도우에서는 venv 의 python.exe(진짜 파이썬을 한 번 더 띄우는 껍데기)를 거치지 않고 기본 파이썬으로 키트를 바로 띄울 수 있다. 그때 명령에
# -X sb_python=<venv 파이썬> 이 붙는다(설치기 base_python_argv). 기본 파이썬은 venv 의 패키지를 모르므로 맨 뒤에 붙여, 선택 패키지
# (SB_BRIEFING_SELECT=relevance 의 kiwipiepy 등)가 안 보여 결과가 달라지는 일이 없게 한다. 앞은 표준 라이브러리 그대로다.
_VENV_PYTHON = getattr(sys, '_xoptions', {}).get('sb_python')
if not isinstance(_VENV_PYTHON, str):
    _VENV_PYTHON = ''
if _VENV_PYTHON and sys.prefix == sys.base_prefix:
    sys.path.append(str(Path(_VENV_PYTHON).parent.parent / 'Lib' / 'site-packages'))

if IS_WINDOWS:
    # 파이프로 연결된 stdout/stderr 는 코드페이지(cp949 등)로 인코딩된다 — '—'·이모지 한 글자에
    # UnicodeEncodeError 로 CLI 가 통째로 죽지 않게, 인코딩은 그대로 두고 표현 못 하는 글자만 \uXXXX 로 바꾼다
    # (JSON 문자열 안이면 파서가 원래 글자로 복원한다). 인코딩을 UTF-8 로 바꾸면 PowerShell 이 코드페이지로
    # 해석해 한국어가 깨진다. 훅은 따로 UTF-8 로 고정한다. errors 기본값은 strict 또는 surrogateescape.
    for _stream in (sys.stdout, sys.stderr):
        try:
            if (_stream is not None and (_stream.encoding or '').lower().replace('-', '') != 'utf8'
                    and _stream.errors in ('strict', 'surrogateescape')):
                _stream.reconfigure(errors='backslashreplace')
        except Exception:  # noqa: BLE001
            pass


# 상주 회수 서버 포트와, 그 서버가 대신 답하는 회상 게이트 HTTP 훅(sb_recalld·설치기·점검이 같이 쓴다)
RECALLD_PORT = '37791'
GATE_HOOK_PATH = '/hook/gate'
GATE_HOOK_HEADER = 'X-SB-Gate'


def home() -> Path:
    return Path(os.environ.get('SB_HOME') or '~/.secondbrain').expanduser()


def sb_path(*parts: str) -> str:
    """SB_HOME 아래 경로(문자열). 기존 코드의 '~/secondbrain/...' 기본값 대체용."""
    return str(home().joinpath(*parts))


def claude_mem_dir() -> Path:
    return Path(os.environ.get('SB_CLAUDE_MEM_DIR') or '~/.claude-mem').expanduser()


def claude_mem_db() -> str:
    return str(claude_mem_dir() / 'claude-mem.db')


def claude_mem_settings() -> dict:
    try:
        return json.loads((claude_mem_dir() / 'settings.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _default_port() -> int:
    """claude-mem 기본 포트 규칙(15.12+): 37700 + (uid % 100). uid 가 없는 Windows 는
    37700 + sha256(소문자 데이터 폴더 절대경로) 앞 4바이트 % 100 — 예전 37777 이 아니다(2026-11-09 포트 전환 사고)."""
    getuid = getattr(os, 'getuid', None)
    if getuid:
        return 37700 + (getuid() % 100)
    import hashlib
    path = os.path.abspath(str(claude_mem_dir())).lower()
    return 37700 + int.from_bytes(hashlib.sha256(path.encode('utf-8')).digest()[:4], 'big') % 100


def worker_base_url() -> str:
    env = os.environ.get('SB_MEM_BASE_URL')
    if env:
        return env.rstrip('/')
    s = claude_mem_settings()
    host = str(s.get('CLAUDE_MEM_WORKER_HOST') or '127.0.0.1')
    port = s.get('CLAUDE_MEM_WORKER_PORT')
    # worker.pid 가 실제 포트를 가장 정확히 안다
    try:
        pid = json.loads((claude_mem_dir() / 'worker.pid').read_text(encoding='utf-8'))
        port = pid.get('port') or port
    except (OSError, ValueError, AttributeError):
        pass
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = _default_port()
    return 'http://%s:%d' % (host, port)


# 윈도우는 닫힌 로컬 포트에 연결하면 거절을 받고도 약 2초 동안(연결 제한이 더 짧으면 그만큼) 다시 붙어 본다. 서버가 꺼져 있으면
# 훅과 명령이 요청마다 그만큼 멈췄다(2026-12-26 실측 2,036ms). 대기열이 찬 서버의 거절도 똑같이 생겨서, 다시 붙기를 그냥 끄면
# 바쁜 서버를 꺼진 것으로 잘못 본다(대기열 5·동시 20: 실패 0 → 51%). 그래서 그 포트를 듣는 프로세스가 없을 때만 끈다.
_FAIL_FAST = set()   # fail_fast 로 부른 (호스트, 포트)
_LOCAL_OPENER = []   # local 이 urllib 에 끼운 것(한 번만 만든다)
_FIRST_TRY = 0.03    # 떠 있는 로컬 서버는 1ms 안팎에 붙는다. 이 안에 못 붙을 때만 듣는 프로세스를 찾는다
_LAUNCH_WAIT = 30    # 서버를 띄운 뒤 이 시간(초)까지는 아직 포트를 잡기 전일 수 있다고 본다


def _is_loopback(host) -> bool:
    """이 PC 를 가리키는 이름인가(127.0.0.0/8 포함). 127.example.com 같은 바깥 이름은 아니다."""
    return host in ('localhost', '::1') or bool(host) and host.startswith('127.') and host.replace('.', '').isdigit()


def local(target):
    """target(주소나 Request)을 그대로 돌려주되, 이 PC 의 서버로 가는 요청은 프록시를 거치지 않게 한다 — urlopen(local(x), …).
    urllib 은 HTTP_PROXY(윈도우는 시스템 프록시 설정도)가 있으면 127.0.0.1 요청까지 프록시로 보낸다. 그러면 프롬프트와 저장할 글이 PC 밖으로 나가고
    기억 서버에는 닿지도 않는다(2026-12-27). 다른 주소는 그대로 프록시를 쓴다. NO_PROXY 를 채우지 않는 까닭: 그것만 있어도 urllib 이 시스템 프록시 설정을 안 읽는다."""
    import urllib.parse
    import urllib.request
    url = target if isinstance(target, str) else target.full_url
    if _is_loopback(urllib.parse.urlsplit(url).hostname) and (not _LOCAL_OPENER or urllib.request._opener is not _LOCAL_OPENER[0]):
        import http.client

        class Proxy(urllib.request.ProxyHandler):
            def proxy_open(self, req, proxy, type):
                if not _is_loopback(urllib.parse.urlsplit('//' + req.host).hostname):
                    return super().proxy_open(req, proxy, type)

        class Connection(http.client.HTTPConnection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._create_connection = _connect

        class Handler(urllib.request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(Connection if req.get_method() == 'GET' else http.client.HTTPConnection, req)
        _LOCAL_OPENER[:] = [urllib.request.build_opener(Proxy, Handler)]
        urllib.request.install_opener(_LOCAL_OPENER[0])
    return target


def local_env() -> None:
    """chromadb 를 열기 전에 부른다. 컬렉션의 임베딩 클라이언트(httpx → Ollama)는 urllib 을 거치지 않고 프록시 설정을 스스로 읽어, 질의가 프록시로 나간다.
    NO_PROXY 만 채우면 시스템 프록시 설정이 통째로 무시되므로, 프록시가 있을 때만 그 주소도 함께 적는다."""
    import urllib.request
    proxies = urllib.request.getproxies()
    skip = [h.strip() for h in proxies.get('no', '').split(',') if h.strip()]
    if '*' in skip or not any(proxies.get(k) for k in ('http', 'https', 'all')):
        return
    for kind in ('http', 'https', 'all'):
        if proxies.get(kind):
            os.environ.setdefault(kind + '_proxy', proxies[kind])
    os.environ['no_proxy'] = os.environ['NO_PROXY'] = ','.join(skip + [h for h in ('127.0.0.1', 'localhost', '::1') if h not in skip])


def fail_fast(url: str) -> str:
    """local 과 같고, 그 로컬 서버가 꺼져 있으면 urlopen 이 바로 거절받게 한다 — urlopen(fail_fast(url), …).
    윈도우의 루프백 GET 에만 듣는다. 서버가 바쁘거나 적재 중이거나 방금 띄운 것(mark_launch)이면 예전처럼 기다린다.
    저장(POST)은 뺐다: 다시 붙어 보는 2초 사이에 재시작한 워커가 돌아와 저장되기도 한다."""
    local(url)
    if IS_WINDOWS:
        import urllib.parse
        u = urllib.parse.urlsplit(url)
        if u.scheme == 'http' and u.hostname in ('127.0.0.1', 'localhost', '::1'):
            _FAIL_FAST.add((u.hostname, u.port or 80))
    return url


def _connect(address, timeout=None, source_address=None):
    """socket.create_connection 과 같되, fail_fast 로 부른 서버가 꺼져 있으면 기다리지 않고 ConnectionRefusedError."""
    import socket
    if address not in _FAIL_FAST or not isinstance(timeout, (int, float)):
        return socket.create_connection(address, timeout, source_address)
    first = min(_FIRST_TRY, timeout / 2)
    for family, kind, proto, _name, target in socket.getaddrinfo(address[0], address[1], 0, socket.SOCK_STREAM):
        for again in (False, True):
            sock = socket.socket(family, kind, proto)
            try:
                if again and not _has_listener(address[1], family == socket.AF_INET6) and not _just_launched(address[1]):
                    _no_resend(sock)
                sock.settimeout(timeout - first if again else first)
                sock.connect(target)
                sock.settimeout(timeout)
                return sock
            except OSError as exc:
                sock.close()
                error = exc
                if not isinstance(exc, socket.timeout):
                    break
    raise error


def _launch_mark(port: int) -> Path:
    return Path(sb_path('logs', 'launch-%d.mark' % port))


def mark_launch(port: int) -> None:
    """port 의 서버를 지금 띄운다고 적는다. 뜨는 서버는 포트를 잡기까지 몇 초(실측 2.7초) 걸리는데, 그 사이에 바로 거절받으면
    곧 답할 서버를 꺼진 것으로 보고 한 벌 더 띄운다. 그래서 띄운 직후에는 예전처럼 다시 붙어 보게 둔다."""
    if IS_WINDOWS:
        try:
            _launch_mark(port).parent.mkdir(parents=True, exist_ok=True)
            _launch_mark(port).write_bytes(b'')
        except OSError:
            pass


def _just_launched(port: int) -> bool:
    import time
    try:
        return time.time() - _launch_mark(port).stat().st_mtime < _LAUNCH_WAIT
    except OSError:
        return False


def _has_listener(port: int, ipv6: bool) -> bool:
    """이 PC 에 port 를 듣는 프로세스가 있나(윈도우 TCP 표, 0.2ms). 못 알아내면 True — 예전처럼 기다린다."""
    import ctypes
    import struct
    try:
        table = ctypes.WinDLL('iphlpapi').GetExtendedTcpTable
        # (주소 종류, 한 줄 크기, 줄 안의 포트 자리). IPv6 소켓이 127.0.0.1 도 받을 수 있어 IPv4 는 두 표를 다 본다
        for family, row, at in ((23, 56, 20),) if ipv6 else ((2, 24, 8), (23, 56, 20)):
            size = ctypes.c_ulong(0)
            for _ in range(5):   # 크기를 묻고 읽는 사이에 표가 커지면 다시
                buf = ctypes.create_string_buffer(size.value)
                code = table(buf, ctypes.byref(size), 0, family, 3, 0)   # 3 = TCP_TABLE_OWNER_PID_LISTENER
                if code != 122:   # ERROR_INSUFFICIENT_BUFFER
                    break
            if code:
                return True
            rows = buf.raw
            if any(struct.unpack_from('>H', rows, 4 + i * row + at)[0] == port for i in range(struct.unpack_from('<I', rows)[0])):
                return True
        return False
    except Exception:  # noqa: BLE001
        return True


def _no_resend(sock) -> None:
    """거절받으면 다시 붙어 보지 않게 한다(SIO_TCP_INITIAL_RTO). 못 바꾸면 예전처럼 약 2초를 쓸 뿐이다."""
    import ctypes
    try:
        got = ctypes.c_ulong()
        ctypes.WinDLL('ws2_32').WSAIoctl(ctypes.c_size_t(sock.fileno()), 0x98000011, b'\xff\xff\xfe\x00', 4,
                                         None, 0, ctypes.byref(got), None, None)
    except Exception:  # noqa: BLE001
        pass


def claude_bin() -> str:
    env = os.environ.get('SB_CLAUDE_BIN')
    if env:
        return env
    found = shutil.which('claude')
    if found:
        return found
    for cand in ('~/.local/bin/claude', '~/.claude/local/claude'):
        p = Path(cand).expanduser()
        if p.exists():
            return str(p)
    return 'claude'


def llm_model() -> str:
    return os.environ.get('SB_LLM_MODEL') or 'sonnet'


def python_exe() -> str:
    """키트 스크립트를 자식으로 띄울 파이썬(venv). 훅이 닿는 코드는 sys.executable 을 바로 쓰지 않는다 — 기본 파이썬으로 뜬 프로세스에서는
    그것이 venv 가 아니라서, 형태소 분석기·numpy 없는 회수 서버가 떠 포트를 차지한다."""
    return _VENV_PYTHON or sys.executable


def git_exe() -> str:
    """git 실행 파일. Git Bash 를 거친 훅은 PATH 맨 앞의 mingw64/bin/git.exe 를 바로 썼다. 셸 없이 뜬 윈도우 훅은 진짜 git 을 한 번 더
    띄우는 cmd/git.exe 를 찾고(회수 훅의 git 제한은 1초다), Git 을 'Git Bash 에서만 쓰기'로 깐 PC 에서는 아예 못 찾아 scope 가 달라진다.
    그래서 bash 가 고르던 그 파일을 찾는다. 못 찾으면 예전처럼 이름만 돌려준다."""
    if not IS_WINDOWS:
        return 'git'
    found = shutil.which('git.exe') or ''
    if not os.path.isabs(found):   # 윈도우의 which 는 현재 폴더(작업 중인 저장소)부터 본다
        found = ''
    env = os.environ.get
    bash = Path(env('CLAUDE_CODE_GIT_BASH_PATH') or '')   # Claude Code 가 PATH 에 git 이 없을 때 쓰는 설정: <Git>/bin/bash.exe
    roots = [Path(found).parent.parent] if found else \
        [bash.parent.parent, bash.parent.parent.parent] + \
        [Path(env(v) or '') / sub / 'Git' for v, sub in (('ProgramFiles', ''), ('ProgramFiles(x86)', ''), ('LOCALAPPDATA', 'Programs'))]
    for root in roots:
        for arch in ('mingw64', 'clangarm64', 'mingw32'):
            exe = root / arch / 'bin' / 'git.exe'
            if exe.is_absolute() and exe.is_file():
                return str(exe)
    return found or 'git'


def path_list_sep() -> str:
    return os.pathsep


def is_abs_like(entry: str) -> bool:
    """별칭·허용 루트 항목이 절대경로(또는 ~)인지 — Windows 드라이브 경로 포함."""
    return entry.startswith(('/', '~')) or os.path.isabs(entry)
