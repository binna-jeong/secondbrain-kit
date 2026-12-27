#!/usr/bin/env python3
"""기록층 건강 점검 — 막힌 길을 조용히 두지 않는다.

  sb health                 점검 결과(사람용). 문제 없으면 한 줄
  sb health --json          JSON
  sb health --fix           고칠 수 있는 것은 고친다(워커·Ollama 기동, 밀린 메모리 동기화, 놓친 야간 배치,
                            벡터 미반영 백필용 워커 재시작 — 하루 1회)
  sb health ensure          워커·Ollama만 띄운다(야간 배치 첫 단계)

점검 항목
  worker      claude-mem 워커 응답 (/api/health)
  ollama      벡터 임베딩(bge-m3-ko) 서버 응답 — 꺼지면 벡터 저장·검색이 멈춘다
  nightly     야간 배치 결과·신선도 (nightly_status.json)
  automemory  메모리 파일 중 기록층에 아직 안 들어간 것
  vector      벡터 색인에 빠진 관측 수 (SQLite 대비). claude-mem 17+ 는 내장 벡터(search_vectors)로 센다
  ko-index    한국어 형태소 색인 지연
  spool       claude-mem 훅 대기열 정체·만료(만료 = 세션 기록 유실)
  chroma-pending  워커가 Chroma 에 아직 못 넣은 대기분(chroma-sync-state.json pending 합계)
  chroma-log      워커 로그의 최근 6시간 Chroma 장애 줄(차단기 열림·prewarm 실패·조회 실패·추가 실패·Ollama 연결 실패)
  decisions   상태층 마지막 채택 이후 쌓인 [결정] 저장 수
  capture     최근 12시간 발화 수 대비 새 관측 수 — 발화는 들어오는데 관측이 거의 안 생기면 기록이 멈춘 것
  observer    관찰기(관측 생성 LLM) 연속 실패 수 (~/.claude-mem/observer-health.json)
  capture-marker  claude-mem 이 남긴 캡처 중단 표식(CAPTURE_BROKEN) 뒤로 새 관측이 없는지
  reranker    회수 서버 재순위기 적재 실패(패키지·모델 없음) — 회수는 돌지만 무관한 기록이 앞에 온다
  recall-vectors  회수 서버가 벡터 없이 키워드로만 답하고 있는가(적재 실패·최근 회수 연속 off)
  capture·observer·capture-marker 가 걸리면 경고 줄이 '🚨 기록이 쌓이지 않음'으로 앞에 선다(판 경고 등에 묻히지 않게).

결과는 SB_HOME/logs/health.json 에 남는다. 세션 시작 훅(session_context.py)은 금방 끝나는 점검만 직접 하고, 나머지(DEFERRED_KEYS)는
이 파일의 직전 결과를 경고 줄에 붙인 뒤 백그라운드로 `--fix --startup` 을 띄워 새로 점검한다(SB_HEALTH_REFRESH_MIN 분에 한 번).
끄기: SB_HEALTH=0 / 자동 복구만 끄기: SB_HEALTH_AUTOFIX=0(점검은 돈다).
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import sb_config  # noqa: E402
import sb_lock  # noqa: E402

OLLAMA_URL = os.environ.get('SB_OLLAMA_URL', 'http://127.0.0.1:11434')
VECTOR_WARN = int(os.environ.get('SB_HEALTH_VECTOR_WARN', '30'))     # 이 수를 넘게 빠지면 경고
KO_WARN = int(os.environ.get('SB_HEALTH_KO_WARN', '50'))
NIGHTLY_MAX_AGE_DAYS = int(os.environ.get('SB_HEALTH_NIGHTLY_DAYS', '1'))
DECISION_WARN = int(os.environ.get('SB_HEALTH_DECISION_WARN', '3'))
PENDING_WARN = int(os.environ.get('SB_HEALTH_PENDING_WARN', '200'))
CHROMA_LOG_WARN = int(os.environ.get('SB_HEALTH_CHROMA_LOG_WARN', '20'))
CHROMA_LOG_HOURS = 6
# 캡처 정지 판정(2026-12 윈도우 실가동 DB 백테스트: 활동이 있던 12시간 창 757개 중 요청 한도로 관측이 끊긴 창만 걸림,
# 평소 발화당 관측 중앙값 4.9건)
CAPTURE_HOURS = int(os.environ.get('SB_HEALTH_CAPTURE_HOURS', '12'))
CAPTURE_MIN_PROMPTS = int(os.environ.get('SB_HEALTH_CAPTURE_MIN_PROMPTS', '8'))
CAPTURE_MIN_RATIO = float(os.environ.get('SB_HEALTH_CAPTURE_MIN_RATIO', '0.5'))
OBSERVER_FAIL_WARN = int(os.environ.get('SB_HEALTH_OBSERVER_FAILS', '3'))
CAPTURE_KEYS = ('capture', 'observer', 'capture-marker')
# 세션 시작 훅이 직접 하지 않고 직전 점검 결과로 알리는 항목(서버 응답·긴 조회·자식 프로세스가 든다). 'worker' 는 일부러 없다 —
# 세션 시작엔 워커가 막 뜨는 중일 수 있고, 바쁜 PC 에서는 살아 있어도 응답이 늦어 낡은 '꺼짐'이 오탐이 된다.
DEFERRED_KEYS = ('observer-proxy', 'ollama', 'automemory', 'vector', 'decisions', 'recall', 'reranker', 'recall-vectors',
                 'chroma-pending', 'chroma-log', 'chroma-owner')
REFRESH_MIN = float(os.environ.get('SB_HEALTH_REFRESH_MIN', '10'))
# 워커 로그 줄 형식: [YYYY-MM-DD HH:MM:SS.mmm] [LEVEL] [TAG   ] … — chroma·워커 태그의 경고·오류 줄만 센다.
# 훅 줄([HOOK  ])에는 실행한 명령 문자열이 그대로 찍혀, 명령에 아래 문구가 들어 있으면 오탐이 난다.
CHROMA_LOG_TAG = re.compile(r'^\[[^\]]+\] \[(?:WARN |ERROR)\] \[(?:CHROMA_MCP|CHROMA_SYNC|WORKER)\s*\]')
# 'Batch add failed'·'Failed to connect to Ollama': 임베딩 서버(Ollama)가 꺼지면 워커가 저장할 때마다 이 줄을 남긴다
# (claude-mem 13.34 실측: '[ERROR] [CHROMA_SYNC] Batch add failed — … Failed to connect to Ollama. …'). 2026-10 운영 PC 에서
# Ollama 가 사흘 꺼져 하루 수백 줄 쌓였는데 위 네 문구로는 0건이었다.
CHROMA_LOG_PATTERNS = ('circuit breaker open', 'prewarm failed', 'Chroma search failed',
                       'Chroma unavailable before write', 'Batch add failed', 'Failed to connect to Ollama')


def _get(url: str, timeout: float = 2.0) -> Optional[int]:
    try:
        with urllib.request.urlopen(sb_config.local(url), timeout=timeout) as r:
            return r.status
    except Exception:  # noqa: BLE001
        return None


def _ro(path) -> sqlite3.Connection:
    return sqlite3.connect('file:%s?mode=ro' % Path(path).as_posix(), uri=True, timeout=2)


def _detached() -> Dict[str, Any]:
    kw: Dict[str, Any] = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == 'nt':
        # NEW_GROUP | NO_WINDOW. DETACHED_PROCESS(0x8)를 같이 주면 NO_WINDOW 가 무시되고, 콘솔이 없는 venv python.exe 가
        # 진짜 파이썬을 띄울 때 새 콘솔 창이 뜬다. 숨은 콘솔은 따로 생기므로 부모가 끝나도 계속 돈다.
        kw['creationflags'] = 0x00000200 | 0x08000000
    else:
        kw['start_new_session'] = True
    return kw


# ---------------------------------------------------------------- 복구 동작

def worker_up(timeout: float = 2.0) -> bool:
    return _get(sb_config.worker_base_url() + '/api/health', timeout) == 200


def plugin_root() -> Optional[Path]:
    """설치된 claude-mem 플러그인 중 가장 높은 버전(고아 표시 제외). 기준은 sb_claude_mem 한 곳."""
    import sb_claude_mem
    return sb_claude_mem.plugin_root()


def check_claude_mem_version() -> Dict[str, Any]:
    """설치된 claude-mem 이 키트 검증 범위 밖이면 경고만 한다(고치기 없음). 세션 시작마다 도는 점검이라
    worker-service.cjs(수 MB)는 읽지 않는다 — 워커 인자 확인은 doctor 몫."""
    import sb_claude_mem
    v = sb_claude_mem.installed_version()
    if not v or sb_claude_mem.in_tested(v):
        return {'ok': True, 'version': v}
    if sb_claude_mem.native_checked(v) and native_vectors():
        return {'ok': True, 'version': v, 'vectors': 'claude-mem'}   # Chroma 를 안 쓰는 판 — 캡처·관찰기·벡터는 아래 실측 점검이 본다
    lo, hi = sb_claude_mem.TESTED
    scope = '(DB 읽기 경로만 확인됨) ' if sb_claude_mem.read_checked(v) else ''
    return {'ok': False, 'version': v, 'fix': None,
            'msg': 'claude-mem {}는 키트 검증 범위({}~{}) 밖 {}— `python "{}" --doctor`로 chroma-mcp 기동 확인'.format(
                v, lo, hi, scope, BIN.parent / 'installer' / 'install.py')}


def ensure_worker(wait: float = 30.0) -> bool:
    """워커가 꺼져 있으면 claude-mem 자체 기동 명령으로 띄운다. 테스트 환경(SB_MEM_BASE_URL)에서는 띄우지 않는다."""
    if worker_up():
        return True
    if os.environ.get('SB_WORKER_AUTOSTART', '1') == '0' or os.environ.get('SB_MEM_BASE_URL'):
        return False
    root, node = plugin_root(), shutil.which('node')
    if not root or not node:
        return False
    runner = root / 'scripts' / 'bun-runner.js'
    cmd = [node, str(runner), str(root / 'scripts' / 'worker-service.cjs'), 'start'] if runner.is_file() \
        else [node, str(root / 'scripts' / 'worker-service.cjs'), 'start']
    try:
        subprocess.run(cmd, timeout=90, **{k: v for k, v in _detached().items() if k != 'close_fds'})
    except Exception:  # noqa: BLE001
        pass
    if _wait_worker(min(wait, 25.0)):   # 느린 PC 는 정상 기동에도 10초 넘게 걸린다 — 대체 경로로 이중 기동하지 않게 충분히 기다린다
        return True
    # Windows 에서 claude-mem 은 PowerShell Start-Process 로 데몬을 띄우는데, 프로세스 기동이 느린 PC 에서는
    # 그 호출이 시간 제한(ETIMEDOUT)에 걸리고 2분간 재시도를 막는다(2026-10-05 확인). 같은 데몬 명령을 직접 띄운다.
    bun = shutil.which('bun') or str(Path.home() / '.bun' / 'bin' / ('bun.exe' if os.name == 'nt' else 'bun'))
    if Path(bun).is_file():
        try:
            subprocess.Popen([bun, str(root / 'scripts' / 'worker-service.cjs'), '--daemon'],
                             cwd=str(root), **_detached())
        except Exception:  # noqa: BLE001
            return False
    return _wait_worker(wait)


def worker_pid() -> Optional[int]:
    """워커 /api/health 응답의 pid. 응답이 없거나 pid 를 못 읽으면 None."""
    try:
        with urllib.request.urlopen(sb_config.local(sb_config.worker_base_url() + '/api/health'), timeout=2.0) as r:
            pid = json.loads(r.read().decode('utf-8')).get('pid')
    except Exception:  # noqa: BLE001
        return None
    return pid if isinstance(pid, int) else None


# claude-mem 재시작 경로 확인(2026-10-30, worker-service.cjs grep): 설치기 기본 고정판 13.24.23(npm 패키지
# claude-mem@13.24.23 의 plugin/scripts — 로컬 플러그인 캐시의 13.24.23 은 고아 표시에 scripts 가 없어 패키지로 확인)과
# 13.34.2 모두 ① 'restart' 명령(case"restart")이 있고 ② 워커 기동 직후 backfillAllProjects(getSessionStore()) 를
# 부르며 ③ /api/health 가 pid:process.pid 를 돌려준다. 두 버전 모두 restart 명령이 포트가 안 풀리면
# 'nothing spawned' 로 끝날 수 있다 — 그래서 성공은 pid 가 바뀌었는지로만 판정한다.
# 15.18.3(2026-11-16 npm 패키지 정적 대조)도 ①②③ 이 같다. restart 는 먼저 워커 스스로 후계 워커를 띄우는 인계를 기다리고,
# 안 되면 CLI 로 띄운다. CLAUDE_MEM_WORKER_URL 이 설정돼 있으면 exit 1 로 거부하므로 아래 ensure_worker 로 넘어간다.
def restart_worker(wait: float = 60.0) -> str:
    """떠 있는 워커를 claude-mem 자체 restart 명령으로 다시 띄운다. 자동 기동 끔·테스트 환경(SB_MEM_BASE_URL)이면 안 한다.
    결과: 'ok'(재시작 전후 pid 가 다름 — 새 워커라 기동 백필이 돈다), 'noop'(응답은 하지만 pid 그대로 —
    restart 가 아무것도 안 했다), 'fail'(안 했거나 워커가 안 뜸)."""
    if os.environ.get('SB_WORKER_AUTOSTART', '1') == '0' or os.environ.get('SB_MEM_BASE_URL'):
        return 'fail'
    root, node = plugin_root(), shutil.which('node')
    if not root or not node:
        return 'fail'
    before = worker_pid()
    runner = root / 'scripts' / 'bun-runner.js'
    cmd = [node] + ([str(runner)] if runner.is_file() else []) + [str(root / 'scripts' / 'worker-service.cjs'), 'restart']
    try:
        subprocess.run(cmd, timeout=120, **{k: v for k, v in _detached().items() if k != 'close_fds'})
    except Exception:  # noqa: BLE001
        pass
    # restart 가 새 워커를 못 띄웠으면(Windows 의 느린 기동 등) 기동 경로(대체 데몬 포함)로 마저 띄운다.
    if not (_wait_worker(min(wait, 25.0)) or ensure_worker(wait)):
        return 'fail'
    after = worker_pid()
    return 'ok' if after is not None and after != before else 'noop'


def restart_for_backfill() -> str:
    """벡터 백필용 워커 재시작, 하루 1회. 재시작 전에 오늘 날짜를 먼저 적어 두어 재시작이 실패하거나
    세션 여러 개가 동시에 --fix 를 띄워도 같은 날 다시 재시작하지 않는다(잠금으로 확인·기록을 한 번에)."""
    state = Path(sb_config.sb_path('logs', 'worker-restart.json'))
    today = date.today().isoformat()
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.with_name(state.name + '.lock').open('a') as lock:
        try:
            sb_lock.lock_with_timeout(lock, sb_lock.LOCK_EX, 5)
        except TimeoutError:
            return 'busy'
        try:
            last = json.loads(state.read_text(encoding='utf-8')).get('date')
        except (OSError, ValueError, AttributeError):
            last = None
        if last == today:
            return 'cooldown'
        record = {'date': today, 'at': datetime.now().isoformat(timespec='seconds')}
        state.write_text(json.dumps(record), encoding='utf-8')
    result = restart_worker()
    try:   # 같은 날 다른 실행은 위에서 cooldown 으로 끝나므로 결과만 덧붙인다
        state.write_text(json.dumps({**record, 'result': result}), encoding='utf-8')
    except OSError:
        pass
    return result


def _wait_worker(wait: float) -> bool:
    deadline = time.time() + wait
    while time.time() < deadline:
        if worker_up():
            return True
        time.sleep(1)
    return worker_up()


def ollama_up() -> bool:
    return _get(OLLAMA_URL + '/api/tags', 1.5) == 200


def _ollama_exe() -> Optional[Path]:
    if os.name == 'nt':
        app = Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'Ollama' / 'ollama app.exe'
        if app.is_file():
            return app
    found = shutil.which('ollama')
    return Path(found) if found else None


def ensure_ollama(wait: float = 20.0) -> bool:
    if ollama_up():
        return True
    if os.environ.get('SB_OLLAMA_AUTOSTART', '1') == '0':
        return False
    exe = _ollama_exe()
    if not exe:
        return False
    cmd = [str(exe)] if exe.name == 'ollama app.exe' else [str(exe), 'serve']
    try:
        subprocess.Popen(cmd, **_detached())
    except Exception:  # noqa: BLE001
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        if ollama_up():
            return True
        time.sleep(1)
    return False


def observer_proxy() -> Optional[str]:
    """claude-mem .env 의 ANTHROPIC_BASE_URL(관찰기 프록시, 예: teamclaude). 없으면 None."""
    try:
        for line in (sb_config.claude_mem_dir() / '.env').read_text(encoding='utf-8').splitlines():
            if line.strip().startswith('ANTHROPIC_BASE_URL='):
                return line.split('=', 1)[1].strip() or None
    except OSError:
        pass
    return None


def proxy_up(url: str) -> bool:
    import socket
    from urllib.parse import urlparse
    u = urlparse(url)
    host = u.hostname or '127.0.0.1'
    # 윈도우의 localhost 는 ::1 이 먼저다. 프록시가 127.0.0.1 에만 열려 있으면 ::1 이 제한 시간을 다 쓴 뒤에야 붙는다
    # (2026-12-25 실측: localhost 1.5초, 127.0.0.1 1ms — 떠 있는 프록시를 볼 때마다 1.5초를 버렸다).
    for h in (('127.0.0.1', '::1') if host == 'localhost' else (host,)):
        try:
            with socket.create_connection((h, u.port or 80), timeout=1.5):
                return True
        except OSError:
            continue
    return False


def ensure_proxy(url: str, wait: float = 20.0) -> bool:
    """관찰기 프록시가 teamclaude(로컬 다계정 프록시)이면 headless 로 띄운다. 끄기: SB_PROXY_AUTOSTART=0."""
    if proxy_up(url):
        return True
    shim = shutil.which('teamclaude') or str(Path(os.environ.get('APPDATA', '')) / 'npm' / 'teamclaude.cmd')
    if os.environ.get('SB_PROXY_AUTOSTART', '1') == '0' or not Path(shim).is_file():
        return False
    try:
        subprocess.Popen([shim, 'server', '--headless'], **_detached())
    except Exception:  # noqa: BLE001
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        if proxy_up(url):
            return True
        time.sleep(1)
    return False


# ---------------------------------------------------------------- 점검

def _max_obs(db) -> int:
    return db.execute('SELECT COALESCE(MAX(id),0) FROM observations').fetchone()[0]


def check_capture(db, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """발화는 계속 들어오는데 관측이 거의 안 생기는가. 워커는 살아 있고 관찰기 LLM 만 막혔을 때(요청 한도 등) 다른 점검은 모두 정상이라
    이 비율로만 보인다. 발화가 적은 창은 판정하지 않는다(새 설치·쉬는 날)."""
    until = now_ms if now_ms is not None else int(time.time() * 1000)
    since = until - CAPTURE_HOURS * 3600 * 1000
    try:
        prompts = db.execute('SELECT COUNT(*) FROM user_prompts WHERE created_at_epoch BETWEEN ? AND ?',
                             (since, until)).fetchone()[0]
        obs = db.execute('SELECT COUNT(*) FROM observations WHERE created_at_epoch BETWEEN ? AND ?',
                         (since, until)).fetchone()[0]
    except sqlite3.Error:
        return {'ok': True, 'skipped': 'schema'}
    ok = prompts < CAPTURE_MIN_PROMPTS or obs >= CAPTURE_MIN_RATIO * prompts
    return {'ok': ok, 'prompts': prompts, 'observations': obs, 'hours': CAPTURE_HOURS, 'fix': None,
            'msg': '' if ok else '최근 {}시간 발화 {}건에 새 기록 {}건 — 관측이 만들어지지 않음(관찰기·워커 확인)'.format(
                CAPTURE_HOURS, prompts, obs)}


def check_observer() -> Dict[str, Any]:
    """관찰기(관측을 만드는 LLM 호출)가 연속으로 실패하는가 — claude-mem 이 남기는 observer-health.json."""
    try:
        h = json.loads((sb_config.claude_mem_dir() / 'observer-health.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'ok': True, 'skipped': 'no file'}
    fails = h.get('consecutiveFailures') if isinstance(h, dict) else None
    if not isinstance(fails, int) or fails < OBSERVER_FAIL_WARN:
        return {'ok': True, 'failures': fails or 0}
    kind = h.get('lastErrorKind') or 'error'
    return {'ok': False, 'failures': fails, 'kind': kind, 'fix': None,
            'msg': '관찰기 연속 실패 {}회({}) — 새 기록이 만들어지지 않음'.format(fails, kind)}


def check_capture_marker(db) -> Dict[str, Any]:
    """claude-mem 이 워커를 못 띄우면 CAPTURE_BROKEN 표식을 남긴다. 그 뒤로 새 관측이 있으면 회복된 낡은 표식이라
    경고하지 않는다(표식 파일은 claude-mem 것이라 지우지 않는다)."""
    marker = sb_config.claude_mem_dir() / 'CAPTURE_BROKEN'
    try:
        since_ms = int(marker.stat().st_mtime * 1000)
    except OSError:
        return {'ok': True}
    try:
        newer = db.execute('SELECT COUNT(*) FROM observations WHERE created_at_epoch > ?', (since_ms,)).fetchone()[0]
    except sqlite3.Error:
        return {'ok': True, 'skipped': 'schema'}
    when = datetime.fromtimestamp(since_ms / 1000).strftime('%m-%d %H:%M')
    if newer:
        return {'ok': True, 'stale': True, 'since': when}
    return {'ok': False, 'since': when, 'fix': None,
            'msg': 'claude-mem 캡처 중단 표식({}) 뒤로 새 기록 없음 — 워커 기동 실패'.format(when)}


def check_nightly() -> Dict[str, Any]:
    p = Path(sb_config.sb_path('logs', 'nightly_status.json'))
    try:
        s = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'ok': False, 'msg': '야간 배치 기록 없음', 'fix': 'nightly'}
    try:
        age = (date.today() - date.fromisoformat(s.get('date'))).days
    except (TypeError, ValueError):
        age = 99
    ok = s.get('status') == 'ok' and age <= NIGHTLY_MAX_AGE_DAYS
    msg = []
    if s.get('status') != 'ok':
        msg.append('야간 배치 {}({})'.format(s.get('status'), ','.join(s.get('failed_stages') or [])))
    if age > NIGHTLY_MAX_AGE_DAYS:
        msg.append('야간 배치 {}일째 미실행'.format(age))
    return {'ok': ok, 'age_days': age, 'status': s.get('status'), 'msg': ' · '.join(msg),
            'fix': None if ok else 'nightly'}


def check_automemory() -> Dict[str, Any]:
    try:
        import sync_automemory
        r = sync_automemory.sync(dry_run=True)
    except Exception as e:  # noqa: BLE001
        return {'ok': False, 'msg': '메모리 동기화 점검 실패: {}'.format(e)[:120], 'pending': None}
    pending = [Path(d['path']).name for d in r['details'] if d.get('action') == 'would_save']
    return {'ok': not pending, 'pending': len(pending), 'files': pending[:20],
            'msg': '메모리 동기화 대기 {}건'.format(len(pending)) if pending else '', 'fix': 'automemory' if pending else None}


def native_vectors() -> bool:
    """claude-mem 17+ 내장 벡터를 쓰는 PC 인가(그러면 Chroma·Ollama 상태는 벡터 저장과 무관하다)."""
    try:
        import sb_native_vectors
        return sb_native_vectors.active()
    except Exception:  # noqa: BLE001
        return False


def check_native_vector(db) -> Dict[str, Any]:
    import sb_native_vectors
    n, top = sb_native_vectors.missing(db)
    ok = n <= VECTOR_WARN
    return {'ok': ok, 'source': 'claude-mem', 'missing': n, 'max_vector_id': top,
            'msg': '' if ok else '벡터 미반영 {}건(claude-mem 워커 색인 대기)'.format(n), 'fix': None if ok else 'worker'}


def check_vector(max_obs_ids, shared_max: int = sys.maxsize) -> Dict[str, Any]:
    """벡터 색인에 빠진 관측 수. sqlite_id 는 관측·요약·발화가 각자 1부터 매긴 번호라 종류(doc_type)를 확인해야 한다.
    shared_max(요약·발화 번호의 최댓값)보다 큰 번호는 관측뿐이므로 색인만 읽고, 종류 확인은 그 아래 구간에만 한다."""
    chroma = Path(os.environ.get('SB_CHROMA_PATH') or sb_config.claude_mem_dir() / 'chroma') / 'chroma.sqlite3'
    if not chroma.is_file():
        return {'ok': True, 'msg': '', 'skipped': 'no chroma'}
    try:
        with closing(_ro(chroma)) as c:
            rows = c.execute("SELECT DISTINCT int_value FROM embedding_metadata WHERE key='sqlite_id' AND int_value > ?",
                             (shared_max,)).fetchall()
            # CROSS JOIN: 번호로 좁힌 m1 을 먼저 읽게 순서를 고정한다
            rows += c.execute(
                "SELECT DISTINCT m1.int_value FROM embedding_metadata m1 CROSS JOIN embedding_metadata m2 "
                "ON m2.id=m1.id AND m2.key='doc_type' AND m2.string_value='observation' "
                "WHERE m1.key='sqlite_id' AND m1.int_value <= ?", (shared_max,)).fetchall()
    except sqlite3.Error as e:
        return {'ok': False, 'msg': '벡터 색인 읽기 실패: {}'.format(e)[:120]}
    have = {r[0] for r in rows if r[0] is not None}
    missing = [i for i in max_obs_ids if i not in have]
    ok = len(missing) <= VECTOR_WARN
    return {'ok': ok, 'missing': len(missing), 'max_vector_id': max(have) if have else 0,
            'msg': '' if ok else '벡터 미반영 {}건(워커 재시작 때 백필)'.format(len(missing)),
            'fix': None if ok else ('ollama' if uses_ollama() else 'worker')}


def check_ko(max_obs: int) -> Dict[str, Any]:
    ko = Path(os.environ.get('SB_KO_INDEX') or sb_config.sb_path('index', 'ko_fts.sqlite'))
    try:
        with closing(_ro(ko)) as c:
            m = int(dict(c.execute('SELECT key, value FROM ko_meta').fetchall()).get('max_id') or 0)
    except (sqlite3.Error, ValueError, OSError):
        return {'ok': False, 'msg': '한국어 색인 없음', 'lag': None}
    lag = max_obs - m
    ok = lag <= KO_WARN
    return {'ok': ok, 'lag': lag, 'msg': '' if ok else '한국어 색인 {}건 지연'.format(lag), 'fix': None if ok else 'ko'}


def check_spool(prev: Dict[str, Any]) -> Dict[str, Any]:
    spool = sb_config.claude_mem_dir() / 'state' / 'hook-spool'
    if not spool.is_dir():
        return {'ok': True, 'msg': ''}
    now = time.time()
    stuck = [p for p in spool.glob('*.json') if now - p.stat().st_mtime > 3600]
    expired = len(list((spool / 'expired').glob('*.json'))) if (spool / 'expired').is_dir() else 0
    new_exp = max(0, expired - int((prev.get('spool') or {}).get('expired') or 0))
    msg = []
    if stuck:
        msg.append('훅 대기열 정체 {}건'.format(len(stuck)))
    if new_exp:
        msg.append('세션 기록 만료(유실) {}건'.format(new_exp))
    return {'ok': not msg, 'stuck': len(stuck), 'expired': expired, 'new_expired': new_exp,
            'msg': ' · '.join(msg), 'fix': 'worker' if stuck else None}


def check_chroma_pending() -> Dict[str, Any]:
    """워커가 Chroma 에 아직 못 넣은 대기분 합계(chroma-sync-state.json 의 프로젝트별 pending).
    2026-10-12 chroma-mcp 기동 실패로 벡터 동기화가 4시간 넘게 아무 알림 없이 멈췄다(워커 차단기가 조용히 재시도를 미룸).
    대기분은 원인을 없앤 뒤 워커를 재시작할 때만 백필된다 — 떠 있는 워커를 띄우는 복구로는 안 풀려 fix 는 None."""
    path = sb_config.claude_mem_dir() / 'chroma-sync-state.json'
    if not path.is_file():
        return {'ok': True, 'msg': '', 'skipped': 'no sync state'}
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        return {'ok': False, 'msg': 'Chroma 동기화 상태 판독 실패: {}'.format(e)[:120], 'fix': None}
    kinds: Dict[str, int] = {}
    for value in state.values() if isinstance(state, dict) else []:
        pending = value.get('pending') if isinstance(value, dict) else None
        for kind, rows in pending.items() if isinstance(pending, dict) else []:
            kinds[kind] = kinds.get(kind, 0) + (len(rows) if isinstance(rows, list) else 0)
    n = sum(kinds.values())
    ok = n < PENDING_WARN
    return {'ok': ok, 'pending': n, 'kinds': kinds,
            'msg': '' if ok else 'Chroma 대기 {}건 — 원인 해소 후 워커 재시작으로 백필'.format(n), 'fix': None}


def check_chroma_log(now: Optional[datetime] = None) -> Dict[str, Any]:
    """claude-mem 워커 로그(어제·오늘)의 Chroma 장애 줄 수. 등급은 최근 CHROMA_LOG_HOURS 시간 안의 줄로만 매긴다 —
    이미 끝난 장애가 세션 시작마다 이틀 내내 경고로 뜨지 않게 하고, 이틀 총계는 참고값(total_2d)으로 남긴다.
    워커·Chroma 쪽 원인(의존성·디스크 등)은 여기서 고칠 수 없어 fix 는 None."""
    logs = sb_config.claude_mem_dir() / 'logs'
    if not logs.is_dir():
        return {'ok': True, 'msg': '', 'skipped': 'no logs'}
    now = now or datetime.now()   # 로그 시각은 워커가 찍은 현지 시각이다
    cutoff = (now - timedelta(hours=CHROMA_LOG_HOURS)).strftime('%Y-%m-%d %H:%M:%S')
    total, recent, last = 0, 0, ''
    for day in (now.date() - timedelta(days=1), now.date()):
        try:
            with (logs / 'claude-mem-{}.log'.format(day.isoformat())).open(encoding='utf-8', errors='replace') as f:
                for raw in f:
                    if CHROMA_LOG_TAG.match(raw) and any(p in raw for p in CHROMA_LOG_PATTERNS):
                        total += 1
                        last = raw[1:20]
                        recent += last >= cutoff
        except OSError:
            continue
    ok = recent < CHROMA_LOG_WARN
    return {'ok': ok, 'recent': recent, 'hours': CHROMA_LOG_HOURS, 'total_2d': total, 'last': last or None,
            'msg': '' if ok else 'claude-mem 워커 Chroma 장애 줄 최근 {}시간 {}건(마지막 {}) — 벡터 저장·검색 멈춤 의심'.format(
                CHROMA_LOG_HOURS, recent, last),
            'fix': None}


def check_decisions(db) -> Dict[str, Any]:
    try:
        with closing(_ro(sb_config.sb_path('state.db'))) as s:
            last = s.execute('SELECT MAX(accepted_at) FROM state_acceptance').fetchone()[0]
    except sqlite3.Error:
        return {'ok': True, 'msg': ''}
    if not last:
        return {'ok': True, 'msg': ''}
    n = db.execute("SELECT COUNT(*) FROM observations WHERE title LIKE '%·결정]%' AND created_at > ?",
                   (last,)).fetchone()[0]
    ok = n < DECISION_WARN
    return {'ok': ok, 'since': last, 'count': n,
            'msg': '' if ok else '상태층 미반영 [결정] {}건 (마지막 채택 {})'.format(n, last[:10])}


def check_recall(db) -> Dict[str, Any]:
    """찾아다 쓰기 자가 시험: 회수 대상이 될 최근 기록 하나를 골라 그 제목으로 실제 회수(sb_recalld)를 돌리고,
    그 기록이 결과에 나오는지 본다. 색인 누락·회수 서버 고장·필터 과잉 중 무엇이 생겨도 여기서 실패한다."""
    try:
        import sb_recalld
    except Exception as e:  # noqa: BLE001
        return {'ok': False, 'msg': '회수 모듈 적재 실패: {}'.format(e)[:120]}
    if not sb_recalld.is_up():
        return {'ok': False, 'msg': '회수 서버 꺼짐(프롬프트별 회수 주입 중단)', 'fix': 'recalld'}
    dead = set()
    try:
        dead = sb_recalld.superseded_ids()
    except Exception:  # noqa: BLE001
        pass
    cutoff = int((time.time() - (sb_recalld.FRESH_MINUTES + 5) * 60) * 1000)
    rows = db.execute('SELECT id, project, title FROM observations WHERE created_at_epoch < ? AND length(title) >= 12 '
                      'ORDER BY id DESC LIMIT 40', (cutoff,)).fetchall()
    sample = next((r for r in rows if r[0] not in dead), None)
    if not sample:
        return {'ok': True, 'msg': '', 'skipped': 'no sample'}
    oid, proj, title = sample
    import urllib.parse
    # limit 20: 같은 세션에서 제목이 비슷한 기록이 여러 건 쌓이면 표본이 8위 밖으로 밀려 '색인 고장' 오경보가 났다
    # (2026-11-16: #8199가 비슷한 Chroma 잠금 기록 11건 뒤 12위). 이 시험은 순위가 아니라 '찾히는가'를 본다.
    url = sb_recalld.base_url() + '/recall?' + urllib.parse.urlencode({'q': title, 'project': proj or '', 'limit': '20'})
    got, err, slow = None, None, False
    for timeout in (5, 15):   # 한 번 더: 부하·콜드부팅으로 5초를 넘긴 것만으로 '실패' 경고를 띄우지 않는다
        try:
            with urllib.request.urlopen(sb_config.local(url), timeout=timeout) as r:
                got = [it.get('id') for it in json.loads(r.read().decode('utf-8')).get('items', [])]
            break
        except Exception as e:  # noqa: BLE001
            err, slow = e, True
    if got is None:
        return {'ok': False, 'msg': '회수 질의 실패: {}'.format(err)[:120], 'fix': 'recalld'}
    ok = oid in got
    return {'ok': ok, 'sample_id': oid, 'returned': got[:8], 'slow': slow,
            'msg': '' if ok else '회수 자가 시험 실패 — 최근 기록 #{}이 제목으로도 안 나옴(색인·필터 점검)'.format(oid),
            'fix': None if ok else 'ko'}


def check_reranker() -> Dict[str, Any]:
    """회수 서버 재순위기가 적재에 실패했는가(패키지·모델 없음 포함). 서버가 꺼져 있거나 아직 적재 중이면 판정하지 않는다.
    재순위가 꺼지면 회수는 돌지만 무관한 기록이 앞에 오는 일이 늘어난다(2026-12-05 한 PC 재생: 주입 항목 중
    관련 비율 0.33→0.46). SB_RECALLD_RERANK=0 으로 일부러 끈 PC 는 점검하지 않는다."""
    if os.environ.get('SB_RECALLD_RERANK', '1') == '0' or os.environ.get('SB_RECALLD_HYBRID', '1') == '0':
        return {'ok': True, 'skipped': 'rerank off by setting'}
    try:
        import sb_recalld
        if not sb_recalld.is_up():
            return {'ok': True, 'skipped': 'recalld down'}
        with urllib.request.urlopen(sb_config.local(sb_recalld.base_url() + '/health'), timeout=3) as r:
            h = json.loads(r.read().decode('utf-8'))
    except Exception as e:  # noqa: BLE001
        return {'ok': True, 'skipped': 'health unavailable: {}'.format(type(e).__name__)}
    if h.get('reranker') or not h.get('reranker_error'):
        return {'ok': True}
    return {'ok': False, 'error': str(h['reranker_error'])[:200],
            'msg': '회수 재순위기 꺼짐(무관한 기록이 앞에 옴) — venv 에 sentence-transformers, 로컬 캐시에 {} 모델이 필요'.format(
                sb_recalld.RERANK_MODEL)}


VECTOR_OFF_RUN = 5          # 서버가 뜬 뒤 최근 회수가 이만큼 연속으로 벡터 없이 끝났으면 꺼진 것으로 본다
VECTOR_LOAD_GRACE = 300     # 서버가 뜬 뒤 이 시간(초)까지는 적재 중으로 보고 경고하지 않는다
VECTOR_STALE_DAYS = 3       # 갱신 오류가 난 채 이만큼 옛 벡터로 답하고 있으면 경고


def _recent_vector_states(since: float) -> List[str]:
    """회수 훅 기록(recall.jsonl) 끝부분에서 since 뒤 회수의 벡터 사용 표시(on/off)를 오래된 것부터."""
    out = []
    try:
        with open(sb_config.sb_path('logs', 'recall.jsonl'), 'rb') as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 200_000))
            lines = f.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            ev = json.loads(line)
            state = (ev.get('gate') or {}).get('vectors')
            if state in ('on', 'off') and time.mktime(time.strptime(ev['ts'][:19], '%Y-%m-%dT%H:%M:%S')) >= since:
                out.append(state)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue
    return out


def check_recall_vectors() -> Dict[str, Any]:
    """회수 서버가 실제로 벡터를 쓰고 있는가. 'vector' 점검은 저장 쪽만 세서, 서버가 벡터를 못 열고 키워드로만 답한
    18일(2026-12-06~24) 동안 계속 정상으로 나왔다. 원인을 가리지 않고 결과(지금 상태·최근 회수)로 본다."""
    if os.environ.get('SB_RECALLD_HYBRID', '1') == '0':
        return {'ok': True, 'skipped': 'hybrid off by setting'}
    try:
        import sb_recalld
        with urllib.request.urlopen(sb_config.local(sb_recalld.base_url() + '/health'), timeout=3) as r:
            h = json.loads(r.read().decode('utf-8'))
    except Exception as e:  # noqa: BLE001 — 서버가 꺼진 것은 'recall' 점검이 본다
        return {'ok': True, 'skipped': 'health unavailable: {}'.format(type(e).__name__)}
    started = float(h.get('started') or 0)
    err, age = h.get('vectors_error'), h.get('vectors_age_s') or 0
    states = _recent_vector_states(started)
    tail = states[-VECTOR_OFF_RUN:]
    why = None
    if not h.get('vectors') and (err or time.time() - started > VECTOR_LOAD_GRACE):
        why = err or '적재가 끝나지 않음'
    elif len(tail) == VECTOR_OFF_RUN and set(tail) == {'off'}:
        why = err or '최근 회수 {}건 연속 벡터 없이 답함'.format(VECTOR_OFF_RUN)
    elif err and age > VECTOR_STALE_DAYS * 86400:
        why = '{}일째 갱신 실패: {}'.format(int(age // 86400), err)
    elif h.get('vectors') and h.get('vectors_source') != 'claude-mem' and native_vectors():
        # 서버가 뜬 뒤 claude-mem 이 내장 벡터로 바뀌었거나, 뜰 때 DB 를 못 읽어 더는 갱신되지 않는 옛 저장소를 골랐다
        return {'ok': False, 'source': h.get('vectors_source') or 'chroma', 'recent': {},
                'msg': '회수 서버가 옛 벡터 저장소를 쓰는 중 — 서버를 다시 띄워야 함(sb_recalld.py stop 뒤 ensure)'}
    return {'ok': why is None, 'source': h.get('vectors_source') or 'chroma', 'recent': dict((s, states.count(s)) for s in set(states)),
            'msg': '회수 벡터 검색 꺼짐 — 키워드로만 찾는 중({})'.format(str(why)[:120]) if why else ''}


def gate_server_state(port, home, timeout: float = 4) -> str:
    """그 포트의 회수 서버가 회상 게이트 HTTP 훅을 받을 수 있는가(읽기만 한다).
    'ready' 받음 | 'off' 꺼짐 | 'old' 옛 코드로 떠 있음 | 'other' 다른 SB_HOME 을 씀 | 'unknown' 답이 없음(적재 중)이거나 다른 프로그램.
    윈도우는 닫힌 포트의 거절까지 약 2초 걸려, timeout 이 그보다 짧으면 꺼진 서버도 'unknown' 이다."""
    try:
        with urllib.request.urlopen(sb_config.local('http://127.0.0.1:{}/health'.format(port)), timeout=timeout) as r:
            h = json.loads(r.read().decode('utf-8'))
    except Exception as e:  # noqa: BLE001 — 서버 없음·적재 중·다른 프로그램
        return 'off' if isinstance(getattr(e, 'reason', e), ConnectionRefusedError) else 'unknown'
    if not isinstance(h, dict) or h.get('ok') is not True:
        return 'unknown'
    if not h.get('gate_hook'):
        return 'old'
    same = [os.path.normcase(os.path.realpath(os.path.expanduser(str(p)))) for p in (h.get('home'), home)]
    return 'ready' if same[0] == same[1] else 'other'


def check_gate_hook(settings: Optional[Path] = None) -> Dict[str, Any]:
    """회상 게이트를 HTTP 훅으로 건 PC 에서 회수 서버가 그 훅을 받을 수 있는가(2026-12-25). 옛 코드로 떠 있는 서버는 501 을
    돌려주고 Claude Code 는 그것을 비차단 오류로 넘기므로, Stop 되돌림·서브에이전트 안내가 빠진 채 간다. 서버는 요청이 있는 한
    안 꺼져(6시간 유휴) 그 상태가 며칠씩 갈 수 있다. 서버를 대신 멈추지는 않고 알리기만 한다."""
    import urllib.parse
    try:
        cur = json.loads((settings or Path.home() / '.claude' / 'settings.json').read_text(encoding='utf-8'))
        env = cur.get('env') or {}
        urls = sorted({str(h.get('url')) for groups in (cur.get('hooks') or {}).values() for g in groups for h in g.get('hooks', [])
                       if h.get('type') == 'http' and sb_config.GATE_HOOK_HEADER in (h.get('headers') or {})})
        ports = [str(urllib.parse.urlsplit(u).port) for u in urls]
    except (OSError, ValueError, AttributeError, TypeError):
        urls = []
    if not urls:
        return {'ok': True, 'msg': '', 'skipped': 'command hook'}
    # 훅과 서버는 Claude 설정의 env 를 받아 돈다 — 이 점검을 셸·스케줄러에서 돌려도 그 값을 기준으로 본다
    port = str(env.get('SB_RECALLD_PORT') or os.environ.get('SB_RECALLD_PORT') or sb_config.RECALLD_PORT)
    if ports != [port]:
        return {'ok': False, 'msg': '회상 게이트 훅 주소({})가 회수 서버 포트({})와 다름 — 설치기를 다시 실행'.format(', '.join(urls), port)}
    state = gate_server_state(port, env.get('SB_HOME') or sb_config.home(), timeout=1)
    why = {'old': '옛 코드로 떠 있어', 'other': '다른 SB_HOME 을 써서'}.get(state)
    if why:
        return {'ok': False, 'msg': '회수 서버가 {} 회상 게이트(Stop·서브에이전트 안내)가 빠지는 중 — '
                                    'sb_recalld.py stop 뒤 새 세션을 열면 해결'.format(why)}
    # 꺼짐은 'recall' 점검이 본다. 적재 중에는 /health 가 답하지 않지만 게이트 훅에는 답하므로 문제로 보지 않는다
    return {'ok': True, 'msg': ''} if state == 'ready' else {'ok': True, 'msg': '', 'skipped': 'recalld ' + state}


def recall_usage(days: int = 7) -> Dict[str, Any]:
    """활용 통계(정보용, 실패 판정 없음): 최근 N일 회수 주입·빈 결과·기간 질문 안내·확인 게이트 판정 수."""
    since = time.time() - days * 86400
    out = {'ok': True, 'days': days, 'injections': 0, 'empty': 0, 'history_hints': 0, 'gate_block': 0, 'gate_pass': 0, 'automation': 0}

    def rows(name):
        try:
            with open(sb_config.sb_path('logs', name), encoding='utf-8') as f:
                for line in f:
                    try:
                        ev = json.loads(line)
                        if time.mktime(time.strptime(ev.get('ts', '')[:19], '%Y-%m-%dT%H:%M:%S')) >= since:
                            yield ev
                    except (ValueError, OverflowError):
                        continue
        except OSError:
            return

    for ev in rows('recall.jsonl'):
        if ev.get('automation'):   # 자동화로 판정해 회수를 건너뛴 줄(M3-T3)은 주입 시도가 아니다
            out['automation'] += 1
            continue
        if ev.get('skip') and 'ids' not in ev and 'failed' not in ev:
            continue               # 계측(2026-11-17): 짧은 프롬프트·재제출 등 회수를 건너뛴 사유만 적힌 줄도 시도가 아니다
        out['injections'] += 1
        out['empty'] += 0 if ev.get('ids') else 1
        out['history_hints'] += 1 if ev.get('hint') else 0
    for ev in rows('recall-gate.jsonl'):
        if ev.get('decision') == 'block':
            out['gate_block'] += 1
        elif ev.get('decision') == 'pass':
            out['gate_pass'] += 1
    return out


def uses_ollama() -> bool:
    """설치기가 Ollama 임베딩(bge-m3-ko·bge-m3)을 켠 PC 인가 — ~/.chroma_env 의 CHROMA_OPENAI_API_KEY=ollama 표시.
    기본 임베딩을 쓰는 PC 에서 'Ollama 꺼짐' 경고가 늘 뜨지 않게 한다. SB_HEALTH_OLLAMA=1|0 으로 강제."""
    forced = os.environ.get('SB_HEALTH_OLLAMA')
    if forced in ('0', '1'):
        return forced == '1'
    try:
        return 'CHROMA_OPENAI_API_KEY=ollama' in (Path.home() / '.chroma_env').read_text(encoding='utf-8')
    except OSError:
        return False


def needs_ollama() -> bool:
    """지금 벡터 저장·검색에 Ollama 가 필요한가. claude-mem 17+ 내장 벡터를 쓰면 필요 없다 — 야간 배치가 매일 다시 띄우지 않게 한다."""
    return uses_ollama() and not native_vectors()


CHROMA_OWNER_GRACE_SEC = int(os.environ.get('SB_HEALTH_CHROMA_OWNER_GRACE', '300'))


def _proc_cmdline(pid: int) -> Optional[str]:
    """pid 의 명령줄. 프로세스가 없거나 못 읽으면 None. (Windows 의 os.kill(pid, 0) 은 프로세스를 죽이므로 쓰지 않는다.)"""
    try:
        if os.name == 'nt':
            r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command',
                                '(Get-CimInstance Win32_Process -Filter "ProcessId={}").CommandLine'.format(int(pid))],
                               capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        else:
            r = subprocess.run(['ps', '-o', 'command=', '-p', str(int(pid))], capture_output=True, text=True,
                               timeout=10)
    except Exception:  # noqa: BLE001
        return None
    out = (r.stdout or '').strip()
    return out or None


def _parse_iso(s: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    except ValueError:
        return None


def check_chroma_owner(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Chroma 쓰기 잠금을 현재 워커가 아닌 다른 claude-mem 워커가 쥐고 있는지(고아 워커).
    2026-11-09 claude-mem 15.12 업데이트로 기본 포트가 37777→37761 로 바뀌자, 훅이 옛 워커(37777)를 '포트 없는 PID'로
    보고 PID 파일만 지운 채 새 워커를 띄웠다. 옛 워커는 살아서 잠금을 쥐고 있어 새 워커의 Chroma 연결이 이틀간
    'already owned by PID … refusing to start a second writer' 로 막혔다(ERROR·WARN 700여 줄, 벡터 동기화 정지).
    오탐을 막으려고 ① 잠금 PID ≠ 워커 PID ② 잠금 PID 가 claude-mem worker-service 프로세스 ③ 현재 워커가
    CHROMA_OWNER_GRACE_SEC 넘게 떠 있음 — 셋이 모두 맞을 때만 경고하고, fix 는 잠금 쥔 고아 워커를 끝낸다."""
    base = sb_config.claude_mem_dir()
    try:
        lock = json.loads((base / 'chroma' / '.claude-mem-chroma-writer.lock').read_text(encoding='utf-8'))
        worker = json.loads((base / 'worker.pid').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'ok': True, 'msg': '', 'skipped': 'no lock or worker.pid'}
    lock_pid, worker_pid_ = lock.get('pid'), worker.get('pid')
    if not isinstance(lock_pid, int) or not isinstance(worker_pid_, int) or lock_pid == worker_pid_:
        return {'ok': True, 'msg': ''}
    started = _parse_iso(worker.get('startedAt'))
    now = now or datetime.now(timezone.utc)
    if started is None or (now - started).total_seconds() < CHROMA_OWNER_GRACE_SEC:
        return {'ok': True, 'msg': '', 'skipped': 'worker just started'}
    lock_cmd = _proc_cmdline(lock_pid)
    if not lock_cmd or 'worker-service' not in lock_cmd:
        return {'ok': True, 'msg': '', 'skipped': 'lock holder not a live worker'}   # 낡은 잠금은 워커가 스스로 지운다
    if 'worker-service' not in (_proc_cmdline(worker_pid_) or ''):
        return {'ok': True, 'msg': '', 'skipped': 'current worker not live'}
    return {'ok': False, 'lock_pid': lock_pid, 'worker_pid': worker_pid_,
            'msg': 'Chroma 쓰기 잠금을 고아 워커(PID {})가 쥐고 있음 — 현재 워커(PID {})의 벡터 저장·검색 막힘'.format(
                lock_pid, worker_pid_),
            'fix': 'chroma-owner'}


def kill_orphan_worker(pid: int) -> bool:
    """잠금 쥔 고아 워커와 그 자식(chroma-mcp)을 끝낸다. 끝내기 직전에 worker-service 프로세스인지 다시 확인한다."""
    if 'worker-service' not in (_proc_cmdline(pid) or ''):
        return False
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(int(pid)), '/T', '/F'], capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        else:
            import signal
            os.kill(int(pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        return False
    return _proc_cmdline(pid) is None


def run_checks(services: bool = True, worker: bool = True, recall: bool = True, deep: bool = True) -> Dict[str, Any]:
    """worker=False: 세션 시작 훅용 — 그 시점엔 claude-mem 이 워커를 막 띄우는 중이라 '꺼짐'이 오탐이 되고,
    같은 순간 복구가 워커를 또 띄우면 충돌한다. 워커는 claude-mem 자체 훅에 맡긴다.
    deep=False: 메모리 파일 훑기·벡터·미반영 결정·Chroma·활용 통계를 뺀다(세션 시작 훅은 직전 결과를 쓴다 — quick_checks)."""
    prev = load_last()
    out: Dict[str, Any] = {'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    if services:
        if worker:
            w = worker_up() or worker_up(8.0)   # 바쁜 PC 는 살아 있는 워커도 4~5초 만에 답한다 — 한 번 더 길게 본다
            out['worker'] = {'ok': w, 'msg': '' if w else 'claude-mem 워커 꺼짐', 'fix': None if w else 'worker'}
        px = observer_proxy()
        if px:
            up = proxy_up(px)
            out['observer-proxy'] = {'ok': up, 'url': px, 'msg': '' if up else '관찰기 프록시(teamclaude) 꺼짐 — 새 기록 생성 중단',
                                     'fix': None if up else 'proxy'}
        if needs_ollama():
            o = ollama_up()
            out['ollama'] = {'ok': o, 'msg': '' if o else 'Ollama 꺼짐(벡터 저장 중단)', 'fix': None if o else 'ollama'}
    out['claude-mem-version'] = check_claude_mem_version()
    out['nightly'] = check_nightly()
    if deep:
        out['automemory'] = check_automemory()
    try:
        with closing(_ro(sb_config.claude_mem_db())) as db:
            if deep:
                if native_vectors():
                    out['vector'] = check_native_vector(db)
                else:
                    ids = [r[0] for r in db.execute('SELECT id FROM observations')]
                    shared = max(db.execute('SELECT coalesce(max(id), 0) FROM ' + t).fetchone()[0] for t in ('session_summaries', 'user_prompts'))
                    out['vector'] = check_vector(ids, shared)
                out['decisions'] = check_decisions(db)
            out['ko-index'] = check_ko(_max_obs(db))
            out['capture'] = check_capture(db)
            out['capture-marker'] = check_capture_marker(db)
            if recall:
                out['recall'] = check_recall(db)
    except sqlite3.Error as e:
        out['db'] = {'ok': False, 'msg': 'claude-mem DB 읽기 실패: {}'.format(e)[:120]}
    out['observer'] = check_observer()
    out['spool'] = check_spool(prev)
    if deep and not native_vectors():
        out['chroma-pending'] = check_chroma_pending()
        out['chroma-log'] = check_chroma_log()
        out['chroma-owner'] = check_chroma_owner()
    if services:
        out['reranker'] = check_reranker()
        out['gate-hook'] = check_gate_hook()
        out['recall-vectors'] = check_recall_vectors()
    if deep:
        out['usage'] = recall_usage()
    problems = [k for k, v in out.items() if isinstance(v, dict) and v.get('ok') is False]
    out['ok'] = not problems
    out['problems'] = problems
    return out


def quick_checks(last: Dict[str, Any]) -> Dict[str, Any]:
    """세션 시작 훅용: 금방 끝나는 점검(기록 멈춤·야간 배치·색인 지연·대기열·판)은 지금 하고, 나머지는 직전 점검(health.json)의
    실패를 점검 시각과 함께 싣는다. 2026-12-25 실측: 훅 본체 2.4초 중 2.2초가 전체 점검이었다."""
    out = run_checks(services=False, worker=False, recall=False, deep=False)
    checked = _parse_iso(last.get('checked_at'))
    when = checked.astimezone().strftime(' %m-%d %H:%M') if checked else ''
    keys = list(DEFERRED_KEYS)
    if (out.get('spool') or {}).get('ok'):
        keys.append('spool')   # 유실 건수는 직전 점검 대비로 센다 — 백그라운드 점검이 먼저 세어 버린 유실도 한 번은 알린다
    for k in keys:
        v = last.get(k)
        if not isinstance(v, dict) or v.get('ok') is not False or not v.get('msg') or (k == 'spool' and not v.get('new_expired')):
            continue
        out[k] = {'ok': False, 'msg': '{} (직전 점검{})'.format(v['msg'], when), 'fix': v.get('fix')}
    return out


# ---------------------------------------------------------------- 고치기

def installed_home() -> bool:
    """실제 설치된 SB_HOME 인지(야간 배치를 한 번이라도 돌린 흔적). 임시·테스트 SB_HOME 에서 실제 워커에
    쓰는 사고를 막는다 — 2026-10-05 테스트 중 자동 복구가 매핑 없는 프로젝트명으로 메모리를 재저장한 사례."""
    return Path(sb_config.sb_path('logs', 'nightly.log')).exists() and not os.environ.get('SB_HEALTH_NO_WRITE')


def fix(result: Dict[str, Any]) -> List[str]:
    done = []
    if not installed_home():
        return ['skipped: not an installed SB_HOME']
    wants = {v.get('fix') for v in result.values() if isinstance(v, dict) and v.get('fix')}
    # 아래 기동 복구 전의 워커 상태. 꺼져 있던 워커는 방금 기동이 백필을 하므로 재시작이 필요 없다.
    worker_was_up = result['worker'].get('ok') if isinstance(result.get('worker'), dict) else worker_up()
    if 'chroma-owner' in wants:
        pid = (result.get('chroma-owner') or {}).get('lock_pid')
        # 고아를 끝내면 워커의 다음 Chroma 연결이 낡은 잠금을 지우고 잡는다. 밀린 벡터는 아래 vector-backfill 이 맡는다.
        done.append('chroma-owner:' + ('ok' if isinstance(pid, int) and kill_orphan_worker(pid) else 'fail'))
    if 'proxy' in wants:
        done.append('proxy:' + ('ok' if ensure_proxy(observer_proxy() or '') else 'fail'))
    if wants & {'worker', 'automemory'}:
        done.append('worker:' + ('ok' if ensure_worker() else 'fail'))
    if 'ollama' in wants:
        done.append('ollama:' + ('ok' if ensure_ollama() else 'fail'))
    if 'automemory' in wants and worker_up():
        try:
            import sync_automemory
            r = sync_automemory.sync()
            done.append('automemory:saved={} failed={}'.format(r['saved'], r['failed']))
        except Exception as e:  # noqa: BLE001
            done.append('automemory:error {}'.format(e)[:80])
    # 벡터 미반영(Chroma 에 없는 관측)은 워커가 '시작할 때만' 백필한다 — claude-mem 13.34 worker-service 의
    # backfillAllProjects(pending 재시도 포함) 호출 지점이 기동 직후·손상 컬렉션 재생성뿐이다(13.24.23 도 같다 — restart_worker 위 주석). 그래서 Ollama·워커가
    # 이미 떠 있으면 위 기동 복구는 아무것도 안 하고 미반영이 그대로 남는다.
    # 임베딩 서버가 아직 꺼져 있으면 재시작해도 같은 실패라 하루 1회 기회를 쓰지 않는다.
    vector = result.get('vector') or {}
    if vector.get('ok') is False and vector.get('missing') and worker_was_up \
            and (not needs_ollama() or ollama_up()):
        done.append('vector-backfill:' + restart_for_backfill())
    if 'recalld' in wants:
        try:
            import sb_recalld
            sb_recalld.ensure_running()
            deadline = time.time() + 30   # 색인 적재까지 기다려야 재점검이 '꺼짐'으로 다시 나오지 않는다
            while time.time() < deadline and not sb_recalld.is_up():
                time.sleep(1)
            done.append('recalld:' + ('ok' if sb_recalld.is_up() else 'starting'))
        except Exception:  # noqa: BLE001
            done.append('recalld:fail')
    if 'ko' in wants:
        try:
            r = subprocess.run([sb_config.python_exe(), str(BIN / 'sb_fts_ko.py'), 'build'], cwd=str(BIN), timeout=900,
                               capture_output=True, env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
            done.append('ko-index:' + ('ok' if r.returncode == 0 else 'exit {}'.format(r.returncode)))
        except Exception:  # noqa: BLE001
            done.append('ko-index:fail')
    if 'nightly' in wants and (result.get('nightly') or {}).get('age_days', 0) > NIGHTLY_MAX_AGE_DAYS:
        try:   # 놓친 야간 배치를 지금 백그라운드로 — 잠금이 있어 중복 실행되지 않는다
            subprocess.Popen([sb_config.python_exe(), str(BIN / 'nightly.py')], cwd=str(BIN), **_detached())
            done.append('nightly:started')
        except Exception:  # noqa: BLE001
            done.append('nightly:fail')
    return done


def health_path() -> Path:
    return Path(sb_config.sb_path('logs', 'health.json'))


def load_last() -> Dict[str, Any]:
    try:
        return json.loads(health_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def write(result: Dict[str, Any]) -> None:
    p = health_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name('{}.{}.tmp'.format(p.name, os.getpid()))   # 백그라운드 점검·야간 배치·CLI 가 겹쳐도 서로의 임시 파일을 덮지 않게
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding='utf-8')
    for i in range(6):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:   # 윈도우: 세션 시작 훅이 마침 읽는 중이면 교체가 거부된다
            if i == 5:
                tmp.unlink()
                raise
            time.sleep(0.1 * (i + 1))


def warning_line(result: Dict[str, Any]) -> str:
    failing = [(k, v['msg']) for k, v in result.items() if isinstance(v, dict) and v.get('ok') is False and v.get('msg')]
    severe = [m for k, m in failing if k in CAPTURE_KEYS]
    if severe:   # 기록 자체가 안 쌓이는 문제는 판 경고 같은 다른 줄에 묻히지 않게 따로 앞에 세운다
        rest = [m for k, m in failing if k not in CAPTURE_KEYS]
        return ('🚨 기록이 쌓이지 않음: ' + ' · '.join(severe)
                + (' (그 밖에: ' + ' · '.join(rest) + ')' if rest else '') + ' — 상세 `sb health`')
    msgs = [m for _, m in failing]
    return ('⚠ 기록층 점검: ' + ' · '.join(msgs) + ' — 상세 `sb health`') if msgs else ''


def claim_refresh(last: Dict[str, Any]) -> bool:
    """이번 세션이 백그라운드 점검을 띄울 차례인가. 직전 점검이나 직전에 띄운 때부터 REFRESH_MIN 분이 지났을 때만 True 이고,
    세션 여럿이 한꺼번에 시작해도 하나만 True 다(터미널 복원으로 열 개 넘게 동시에 뜨는 PC 가 있다)."""
    checked = _parse_iso(last.get('checked_at'))
    if checked and 0 <= (datetime.now(timezone.utc) - checked).total_seconds() < REFRESH_MIN * 60:
        return False
    stamp = Path(sb_config.sb_path('logs', 'health-refresh.stamp'))
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(stamp) + '.lock', 'a') as lk:
            sb_lock.lock_with_timeout(lk, sb_lock.LOCK_EX, 0.5)
            if stamp.exists() and 0 <= time.time() - stamp.stat().st_mtime < REFRESH_MIN * 60:
                return False
            stamp.write_text(datetime.now(timezone.utc).isoformat(timespec='seconds'), encoding='utf-8')
            return True
    except OSError:   # 잠금 시간 초과도 OSError — 다른 세션이 띄우는 중이다
        return False


def spawn_refresh(fix: bool = True) -> bool:
    """전체 점검을 분리된 프로세스로 띄운다(fix=True 면 고칠 수 있는 것도 고친다). 결과는 health.json 에 남아 다음 세션이 읽는다."""
    try:
        subprocess.Popen([sb_config.python_exe(), str(BIN / 'sb_health.py')] + (['--fix'] if fix else []) + ['--quiet', '--startup'],
                         cwd=str(BIN), **_detached())
        return True
    except Exception:  # noqa: BLE001
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='sb health', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('action', nargs='?', choices=('check', 'ensure'), default='check')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--fix', action='store_true')
    ap.add_argument('--quiet', action='store_true')
    ap.add_argument('--startup', action='store_true',
                    help='세션 시작 훅이 띄운 점검·복구 — claude-mem 이 워커를 다 띄울 시간을 먼저 준다(동시 기동 충돌 방지)')
    a = ap.parse_args(argv)
    if a.action == 'ensure':
        px = observer_proxy()
        p = ensure_proxy(px) if px else None
        w, o = ensure_worker(), (ensure_ollama() if needs_ollama() else None)
        print(json.dumps({'worker': w, 'ollama': o, 'observer_proxy': p}))
        return 0
    if a.startup:
        time.sleep(float(os.environ.get('SB_HEALTH_STARTUP_WAIT', '20')))
    result = run_checks()
    if a.fix and not result['ok']:
        result['fixed'] = fix(result)
        time.sleep(3)
        after = run_checks()
        after['fixed'] = result['fixed']
        result = after
    write(result)
    if a.quiet:
        return 0
    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        line = warning_line(result)
        print(line or '✓ 기록층 정상 (워커·임베딩·야간 배치·메모리 동기화·벡터·색인·회수 자가 시험)')
        u = result.get('usage') or {}
        if u.get('injections') or u.get('gate_block') or u.get('gate_pass'):
            print('  회수 활용(최근 {}일): 주입 {}회 · 빈 결과 {}회 · 기간 질문 안내 {}회 · 확인 게이트 차단 {}회/통과 {}회'.format(
                u['days'], u['injections'], u['empty'], u['history_hints'], u['gate_block'], u['gate_pass']))
        if result.get('fixed'):
            print('  조치: ' + ', '.join(result['fixed']))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
