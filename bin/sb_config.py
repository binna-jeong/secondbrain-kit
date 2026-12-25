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
    return sys.executable


def path_list_sep() -> str:
    return os.pathsep


def is_abs_like(entry: str) -> bool:
    """별칭·허용 루트 항목이 절대경로(또는 ~)인지 — Windows 드라이브 경로 포함."""
    return entry.startswith(('/', '~')) or os.path.isabs(entry)
