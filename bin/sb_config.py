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
