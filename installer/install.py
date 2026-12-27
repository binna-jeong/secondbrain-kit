#!/usr/bin/env python3
"""secondbrain-kit 설치기 (macOS · Windows). 표준 라이브러리만 쓴다.

  python installer/install.py [--dry-run] [--no-embed] [--no-codex] [--no-schedule]
                              [--provider claude|gemini|openrouter] [--with-consolidate]
  python installer/install.py --uninstall
  python installer/install.py --doctor

하는 일 (각 단계는 멱등 — 여러 번 돌려도 같은 결과):
  1  사전 요구사항 확인 (node, git, uv, claude, codex, ollama)
  2  venv (~/.secondbrain/.venv) + requirements
  2b 재순위: sentence-transformers·재순위 모델 내려받기, 윈도우 인텔 그래픽이면 openvino, 측정(장치·한 쌍 시간) — --no-rerank 로 생략
  3  claude-mem 설치 (npx claude-mem install — bun/uv 자동 설치, 플러그인 등록까지) + chroma-mcp 고정 도구
     (권장판·워커 인자는 bin/sb_claude_mem.py 가 기준)
  4  한국어 임베딩: Ollama bge-m3-ko(BGE-m3-ko GGUF, 실패 시 bge-m3) + Chroma 컬렉션 선생성(OpenAI 호환 EF → Ollama /v1)
  5  claude-mem settings.json 병합 (한국어 모드, 주입량)
  6  Claude Code 훅 (~/.claude/settings.json)
  7  Codex: claude-mem 플러그인 + 우리 훅 (~/.codex/hooks.json)
  8  에이전트 규칙 블록 (~/.claude/CLAUDE.md, ~/.codex/AGENTS.md)
  9  sb 명령 (PATH)
  10 스케줄 (launchd / 작업 스케줄러)
  11 볼트 온보딩: 기본 볼트(vault.json) + 기록이 있으면 분석·구성안(적용은 사용자 승인 뒤 sb vault apply)
  12 셋업: 셋업 스킬 링크(~/.claude·~/.codex skills/secondbrain-setup) + 첫 실행 질문(터미널일 때만) + sb setup 단계 실행
     (멈춘 단계는 안내만 — 설치는 실패로 끝나지 않는다. --no-setup 으로 질문·실행 생략)
설정 파일을 바꾸기 전에 <파일>.sbkit-bak-<시각> 백업을 남긴다.
"""
import argparse
import datetime as dt
import fnmatch
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import urllib.parse
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

KIT = Path(__file__).resolve().parent.parent
HOME = Path.home()
IS_WIN = os.name == 'nt'
IS_MAC = sys.platform == 'darwin'
SB_HOME = Path(os.environ.get('SB_HOME') or HOME / '.secondbrain')
VENV = SB_HOME / '.venv'
VPY = VENV / ('Scripts/python.exe' if IS_WIN else 'bin/python')
CM_DIR = Path(os.environ.get('SB_CLAUDE_MEM_DIR') or HOME / '.claude-mem').expanduser()   # sb_config.claude_mem_dir 와 같은 규칙
sys.path.insert(0, str(KIT / 'bin'))
import sb_claude_mem  # noqa: E402  claude-mem 버전·chroma-mcp 워커 인자의 기준값(한 곳)
import sb_config  # noqa: E402  회수 서버 포트·게이트 훅 주소
import sb_store  # noqa: E402  윈도우에서 파일이 잠깐 잡혀 있을 때 다시 시도하는 교체

CLAUDE_MEM_VERSION = os.environ.get('SBKIT_CLAUDE_MEM_VERSION', sb_claude_mem.RECOMMENDED)
MARK_BEGIN = '<!-- secondbrain-kit:begin -->'
MARK_END = '<!-- secondbrain-kit:end -->'
HOOK_TAG = 'secondbrain-kit'
STAMP = dt.datetime.now().strftime('%Y%m%d-%H%M%S')

DRY = False
WARNINGS = []  # 설치는 계속하되 끝에 다시 보여 줄 문제
LOG = []


# ── 공통 ─────────────────────────────────────────────────────────────
def say(msg: str) -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:   # cp949 등으로 리디렉션된 출력 — ✅·— 같은 글자 때문에 설치가 죽지 않게
        enc = getattr(sys.stdout, 'encoding', None) or 'ascii'
        print(msg.encode(enc, 'replace').decode(enc, 'replace'), flush=True)
    LOG.append(msg)


def run(cmd, check=True, capture=False, env=None, cwd=None):
    shown = ' '.join(str(c) for c in cmd)
    if DRY:
        say('  [dry-run] ' + shown)
        return subprocess.CompletedProcess(cmd, 0, '', '')
    say('  $ ' + shown)
    # 받은 출력은 UTF-8 로 읽는다 — 키트 스크립트는 UTF-8 로 쓰고, 윈도우 cp949 로 읽으면 한국어가 깨진다
    return subprocess.run([str(c) for c in cmd], check=check, text=True, env=env, cwd=cwd,
                          encoding='utf-8' if capture else None, errors='replace' if capture else None,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)


def which(name: str):
    return shutil.which(name)


def posix(p) -> str:
    """훅 명령에 넣을 경로. Windows 도 / 로 쓴다(Git Bash·cmd 모두 받아들인다)."""
    return str(p).replace('\\', '/')


def backup(path: Path) -> None:
    if path.exists() and not DRY:
        shutil.copy2(path, path.with_name(path.name + '.sbkit-bak-' + STAMP))


def read_json(path: Path) -> dict:
    """없으면 빈 설정. 깨진 JSON 은 빈 설정으로 간주해 덮어쓰지 않고 중단한다(사용자 설정 보호)."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8') or '{}')
    except ValueError as exc:
        raise SystemExit('%s 의 JSON 이 깨져 있습니다(%s). 고친 뒤 다시 실행하세요 — 설정을 덮어쓰지 않았습니다.'
                         % (path, exc))
    if not isinstance(data, dict):
        raise SystemExit('%s 가 JSON 객체가 아닙니다. 고친 뒤 다시 실행하세요.' % path)
    return data


def write_json(path: Path, data: dict) -> None:
    if DRY:
        say('  [dry-run] write ' + str(path))
        return
    path = Path(os.path.realpath(path)) if path.is_symlink() else path   # dotfiles 링크는 링크를 남기고 대상을 바꾼다
    path.parent.mkdir(parents=True, exist_ok=True)
    backup(path)
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.sbkit-tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        # 원자적 교체 — 중간에 끊겨도 반쪽 JSON 이 남지 않는다. 윈도우에서는 ~/.claude 에 새 파일이 생기면 다른 프로그램이
        # 0.1~0.2초 잡아 교체가 WinError 5 로 거부된다(2026-12-27, 12번 중 11번). 한 번에 포기하면 설치가 훅 단계에서 멈춘다.
        sb_store._replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def base_python() -> str:
    """venv 의 python.exe(껍데기)가 다시 띄우는 진짜 파이썬. 없으면 ''. 경로는 pyvenv.cfg 의 home 철자 그대로 쓴다 — uv 가 관리하는
    파이썬의 home 은 마이너 판 링크라서, 링크를 풀어 패치 판 폴더를 적으면 uv 가 파이썬을 올릴 때 venv 는 살고 훅만 죽는다.
    스토어 파이썬(WindowsApps)은 앱 실행 별칭이라 셸 없이 띄울 수 있다고 볼 수 없어 쓰지 않는다."""
    try:
        m = re.search(r'^home\s*=\s*(.+?)\s*$', (VENV / 'pyvenv.cfg').read_text(encoding='utf-8'), re.M)
    except (OSError, ValueError):
        return ''
    exe = Path(m.group(1)) / 'python.exe' if m else None
    return str(exe) if exe and exe.is_file() and 'windowsapps' not in str(exe).lower() else ''


def base_python_argv() -> list:
    """키트 스크립트를 venv 껍데기 없이 띄우는 [실행 파일, 옵션…]. 기본 파이썬이 없거나 실제로 돌려 봐서 안 되면 [].
      -S                site-packages 를 보지 않는다 — 기본 파이썬이나 사용자 폴더에 깔린 패키지가 섞이지 않게(venv 와 같은 격리)
      -X sb_python=…    자식을 띄울 venv 파이썬(sb_config.python_exe). 키트 폴더를 옮긴 뒤의 옛 훅을 _is_ours 가 알아보는 표식이기도 하다"""
    base = base_python()
    argv = [base, '-S', '-X', 'sb_python=%s' % VPY]
    try:   # 키트가 쓰는 표준 모듈까지 읽어 본다
        ok = base and subprocess.run(argv + ['-c', 'import ctypes, sqlite3, ssl, urllib.request'], stdin=subprocess.DEVNULL,
                                     capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    return argv if ok else []


def py_cmd(script: str, *args: str) -> str:
    parts = ['"%s"' % posix(VPY), '"%s"' % posix(KIT / script)] + list(args)
    return ' '.join(parts)


# ── 1 사전 요구사항 ─────────────────────────────────────────────────
def check_prereqs(args) -> dict:
    say('\n[1] 사전 요구사항')
    found = {n: which(n) for n in ('node', 'npx', 'git', 'uv', 'uvx', 'claude', 'codex', 'ollama')}
    for n, p in found.items():
        say('  %-7s %s' % (n, p or '없음'))
    missing = [n for n in ('node', 'npx', 'git') if not found[n]]
    if not found['claude'] and not found['codex']:
        missing.append('claude 또는 codex')
    if missing:
        hint = ('winget install OpenJS.NodeJS.LTS Git.Git' if IS_WIN else 'brew install node git')
        raise SystemExit('필수 도구 없음: %s\n  설치 예: %s' % (', '.join(missing), hint))
    if found['node']:
        v = run(['node', '--version'], capture=True, check=False).stdout.strip().lstrip('v') or '0'
        major, minor = (int(x) for x in (v.split('.') + ['0', '0'])[:2])
        if not DRY and (major, minor) < (20, 12):
            raise SystemExit('Node 20.12 이상이 필요합니다 (현재 %s)' % v)
    if not found['uv']:
        say('  uv 설치')
        if IS_WIN:
            run(['powershell', '-ExecutionPolicy', 'ByPass', '-c', 'irm https://astral.sh/uv/install.ps1 | iex'])
        else:
            run(['sh', '-c', 'curl -LsSf https://astral.sh/uv/install.sh | sh'])
        found['uv'] = which('uv') or str(HOME / ('.local/bin/uv.exe' if IS_WIN else '.local/bin/uv'))
        found['uvx'] = which('uvx') or str(Path(found['uv']).with_name('uvx.exe' if IS_WIN else 'uvx'))
    if not found['ollama'] and find_ollama() != 'ollama':  # 설치돼 있지만 PATH 에 없는 경우
        found['ollama'] = find_ollama()
    if not args.no_embed and not found['ollama']:
        say('  ollama 설치')
        if IS_WIN:
            run(['winget', 'install', '-e', '--id', 'Ollama.Ollama', '--accept-source-agreements',
                 '--accept-package-agreements'])
        elif which('brew'):
            run(['brew', 'install', 'ollama'])
            run(['brew', 'services', 'start', 'ollama'], check=False)
        else:
            raise SystemExit('ollama 가 필요합니다: https://ollama.com/download (또는 --no-embed)')
        found['ollama'] = find_ollama()
    return found


def find_ollama() -> str:
    """설치 직후엔 PATH 가 갱신되지 않은 창일 수 있다 — 기본 설치 위치도 본다."""
    cands = [which('ollama')]
    if IS_WIN:
        local = os.environ.get('LOCALAPPDATA', str(HOME / 'AppData' / 'Local'))
        cands.append(str(Path(local) / 'Programs' / 'Ollama' / 'ollama.exe'))
    else:
        cands += ['/opt/homebrew/bin/ollama', '/usr/local/bin/ollama',
                  '/Applications/Ollama.app/Contents/Resources/ollama']
    for c in cands:
        if c and Path(c).exists():
            return c
    return None


def ensure_ollama_running(exe: str) -> None:
    """11434 가 응답할 때까지 최대 60초 기다리고, 안 뜨면 ollama serve 를 백그라운드로 띄운다."""
    import time
    import urllib.request

    def up() -> bool:
        try:
            urllib.request.urlopen(sb_config.local('http://127.0.0.1:11434/api/tags'), timeout=2).close()
            return True
        except Exception:
            return False
    if DRY or up():
        return
    say('  Ollama 서버 기동')
    flags = {'creationflags': 0x00000008 | 0x00000200} if IS_WIN else {'start_new_session': True}
    subprocess.Popen([exe, 'serve'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    for _ in range(60):
        if up():
            return
        time.sleep(1)
    raise SystemExit('Ollama 서버가 뜨지 않습니다. Ollama 앱을 직접 실행한 뒤 다시 설치하세요 (또는 --no-embed).')


# ── 2 venv ──────────────────────────────────────────────────────────
def setup_venv(tools) -> None:
    say('\n[2] venv ' + str(VENV))
    uv = tools['uv'] or 'uv'
    if not VPY.exists():
        run([uv, 'venv', str(VENV), '--python', '3.12'])
    run([uv, 'pip', 'install', '--python', str(VPY), '-r', str(KIT / 'requirements.txt')])
    for d in ('logs', 'index', 'config', 'loops', 'rules'):
        if not DRY:
            (SB_HOME / d).mkdir(parents=True, exist_ok=True)
    aliases = SB_HOME / 'config' / 'project_aliases.json'
    if not aliases.exists() and not DRY:
        aliases.write_text('{}\n', encoding='utf-8')
    # 상태층 DB 스키마(운영 DB 보호 장치를 명시적으로 통과)
    env = dict(os.environ, SB_HOME=str(SB_HOME), SB_STATE_ALLOW_OPERATIONAL_MIGRATION='1')
    run([str(VPY), str(KIT / 'bin' / 'sb_state.py'), 'migrate', '--db', str(SB_HOME / 'state.db'),
         '--allow-operational'], env=env)


# ── 2b 재순위 ──
RERANK_MODEL = os.environ.get('SB_RERANK_MODEL', 'nlpai-lab/KURE-Reranker-nano')   # sb_recalld.RERANK_MODEL 과 같은 기본값


def intel_gpu() -> bool:
    """윈도우에서 인텔 그래픽 장치가 보이는가 — openvino(내장 그래픽 가속)를 깔지 정한다. 맥은 mps 를 쓴다."""
    if not IS_WIN:
        return False
    r = run(['powershell', '-NoProfile', '-Command', '(Get-CimInstance Win32_VideoController).Name -join "|"'],
            check=False, capture=True) if which('powershell') else None
    return 'intel' in ((r and r.stdout) or '').lower()


def setup_rerank(args, tools) -> None:
    """재순위기 준비(2026-12-06): 예전엔 사람이 패키지·모델을 따로 넣어야 켜졌고, 그래픽 가속 없는 윈도우 노트북은
    CPU 재순위가 수십 초였다. 실패해도 설치는 계속한다(재순위 없이도 회수는 돈다)."""
    say('\n[2b] 재순위 준비·측정')
    if args.no_rerank or os.environ.get('SB_RECALLD_RERANK', '1') == '0':
        say('  건너뜀(--no-rerank 또는 SB_RECALLD_RERANK=0)')
        return
    uv = tools['uv'] or 'uv'
    pkgs = ['sentence-transformers'] + (['openvino'] if intel_gpu() else [])
    if run([uv, 'pip', 'install', '--python', str(VPY), *pkgs], check=False).returncode != 0:
        WARNINGS.append('재순위 패키지(%s) 설치 실패 — 회수는 재순위 없이 돈다. 네트워크를 확인하고 설치기를 다시 실행' % ', '.join(pkgs))
        return
    dl = run([str(VPY), '-c', 'import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1])',
              RERANK_MODEL], check=False, capture=True)
    if dl.returncode != 0:
        WARNINGS.append('재순위 모델 %s 내려받기 실패: %s' % (RERANK_MODEL, (dl.stderr or '').strip()[-160:]))
        return
    env = dict(os.environ, SB_HOME=str(SB_HOME), PYTHONIOENCODING='utf-8')
    b = run([str(VPY), str(KIT / 'bin' / 'sb_recalld.py'), 'rerank-bench', '--json'], check=False, capture=True, env=env)
    if DRY:
        return
    try:
        out = json.loads((b.stdout or '').strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = {'ok': False, 'error': (b.stderr or b.stdout or '').strip()[-160:]}
    import sb_recalld
    say('  ' + sb_recalld.bench_line(out))
    if not out.get('ok'):
        WARNINGS.append('재순위기 측정 실패 — %s' % (out.get('error') or '?'))
    elif out.get('candidates', 0) < 2:
        WARNINGS.append('재순위가 너무 느려(한 쌍 %sms) 회수 대부분에서 건너뛴다 — 그래픽 가속이 없는 PC. '
                        '끌려면 SB_RECALLD_RERANK=0' % out.get('pair_ms'))
    elif out.get('candidates', 0) < sb_recalld.CANDIDATES and out.get('budget_s') is None:
        WARNINGS.append('재순위가 느린 PC(한 쌍 %sms, 후보 30개 모두 %s초)라 매 프롬프트 회수가 보통 약 %.0f초(최대 응답 마감까지) 걸린다. '
                        '줄이려면 SB_RECALLD_RERANK_BUDGET=1.5(후보를 덜 재순위)' % (
                            out.get('pair_ms'), out.get('all_s'), out.get('deadline_s', 4.0) / 2 + sb_recalld.STAGE_MARGIN))
    # 떠 있는 회수 서버는 재순위기 없이 떴을 수 있어 내린다(다음 세션·sb recall 때 다시 뜬다)
    run([str(VPY), str(KIT / 'bin' / 'sb_recalld.py'), 'stop'], check=False, capture=True, env=env)


# ── 3 claude-mem ────────────────────────────────────────────────────
def install_claude_mem(args, tools) -> None:
    say('\n[3] claude-mem %s' % CLAUDE_MEM_VERSION)
    base = HOME / '.claude/plugins/cache/thedotmack/claude-mem'
    # 폴더가 있다는 것만으로는 설치됐다고 보지 않는다 — 워커(scripts/worker-service.cjs)가 있는 판이 있어야 한다.
    # 지난 설치가 중간에 끊겨 빈 폴더만 남았으면 다시 깐다.
    usable = base.is_dir() and any(sb_claude_mem._usable(d) for d in base.iterdir())
    if usable and not args.reinstall_claude_mem:
        say('  이미 설치됨 — 건너뜀 (--reinstall-claude-mem 으로 재실행)')
        return
    if base.exists() and not usable:
        say('  설치 폴더는 있는데 워커가 있는 판이 없습니다 — 다시 설치합니다')
    cmd = ['npx', '-y', 'claude-mem@%s' % CLAUDE_MEM_VERSION, 'install', '--provider', args.provider,
           '--no-auto-start']
    run(cmd if not IS_WIN else ['cmd', '/c'] + cmd)


def chroma_uvx_args(settings=None):
    """(설치된 워커와 같은 요구 + pydantic 고정을 담은 uvx 인자, 워커 인자 읽기 성공 여부).
    끝은 '--from chroma-mcp==<버전>' 이다 — uvx 명령 앞부분으로 쓰거나 [:-2]+[-1] 로 uv tool install 인자로 바꾼다."""
    withs, ver, ok = sb_claude_mem.worker_chroma_spec()
    settings = settings if settings is not None else read_json(CM_DIR / 'settings.json')
    args = ['--python', sb_claude_mem.python_version(settings)]
    for w in sb_claude_mem.tool_requirements(withs):
        args += ['--with', w]
    excl = sb_claude_mem.worker_exclude_newer(settings=settings)   # 17.x 워커는 해석 시점도 고정한다
    if excl:
        args += ['--exclude-newer', excl]
    return args + ['--from', 'chroma-mcp==%s' % ver], ok


def pin_chroma_mcp(tools) -> None:
    """claude-mem 워커가 띄우는 chroma-mcp 에도 pydantic 고정이 걸리게 한다.
    워커는 자기 인자(uvx --python <py> --with … --from chroma-mcp==<버전> chroma-mcp)로 직접 띄우므로 설치기 인자가
    닿지 않는다. uvx 는 같은 이름의 설치된 도구(uv tool install)가 워커의 --python 과 모든 --with 를 이미 만족할 때만
    그 환경을 재사용한다(uv 0.10 실측 'Using existing tool'). 그래서 설치된 워커 인자를 읽어 그 요구 전부에 pydantic
    고정을 더해 도구로 깐다 — 하나라도 빠지면(예: 13.29+ 워커의 chromadb==1.5.9) chromadb 새 판이 나오는 순간 재사용이
    끊기고 pydantic 최신판으로 죽는다. 같은 요구면 uv 가 건너뛰고, claude-mem 을 올린 뒤 다시 돌리면 도구를 고쳐 깐다."""
    args, ok = chroma_uvx_args()
    say('  chroma-mcp 고정 도구 (워커 인자 + %s)' % sb_claude_mem.PYDANTIC_PIN)
    plugin_present = bool(sb_claude_mem.plugin_root()) or (
        sb_claude_mem.plugin_base().is_dir() and any(sb_claude_mem.plugin_base().iterdir()))
    if not ok and plugin_present and not DRY:
        # 설치된 워커가 있는데 인자를 못 읽었다(형식 변경). 기본값으로 깔면 워커 요구와 어긋난 도구가 남아
        # 고쳤다는 착각만 준다 — 깔지 않고 알린다. 플러그인이 아직 없으면(첫 설치) 권장판 기본값으로 깐다.
        WARNINGS.append('설치된 claude-mem 워커의 chroma-mcp 인자를 읽지 못해 고정 도구를 깔지 않았습니다 — '
                        '--doctor 의 chroma-mcp 기동 확인, 키트 업데이트 필요할 수 있음')
        return
    uv = tools.get('uv') or 'uv'
    r = run([uv, 'tool', 'install'] + args[:-2] + [args[-1]], check=False)
    if r.returncode != 0:
        WARNINGS.append('chroma-mcp 고정 설치 실패 — 벡터 동기화가 pydantic 2.14 로 멈출 수 있음(--doctor 의 chroma-mcp 기동 확인)')


# ── 4 임베딩 ────────────────────────────────────────────────────────
PRECREATE = textwrap.dedent('''
    import os, sys, chromadb
    from chromadb.utils.embedding_functions import OpenAIEmbeddingFunction
    os.environ.pop("OPENAI_API_KEY", None); os.environ["CHROMA_OPENAI_API_KEY"] = "ollama"
    c = chromadb.PersistentClient(path=sys.argv[1])
    ef = OpenAIEmbeddingFunction(model_name=sys.argv[2], api_base="http://127.0.0.1:11434/v1",
                                 api_key_env_var="CHROMA_OPENAI_API_KEY")
    col = c.get_or_create_collection("cm__claude-mem", embedding_function=ef,
                                     metadata={"hnsw:space": "cosine"})
    print("collection ok", col.count())
''')


def chroma_ef_name(chroma_dir: Path) -> str:
    db = chroma_dir / 'chroma.sqlite3'
    if not db.exists():
        return ''
    import sqlite3
    try:
        con = sqlite3.connect('file:%s?mode=ro' % db.as_posix(), uri=True)
        row = con.execute("SELECT schema_str FROM collections WHERE name='cm__claude-mem'").fetchone()
        con.close()
    except sqlite3.Error:
        return '?'
    if not row or not row[0]:
        return ''
    m = re.search(r'"embedding_function":\{"type":"known","name":"([^"]+)"', row[0])
    if not m:
        return 'default'
    if m.group(1) in ('openai', 'ollama') and 'bge-m3' not in row[0]:
        return m.group(1) + '(bge-m3 계열 아님)'
    return m.group(1)


def collection_model(chroma_dir: Path) -> str:
    """기존 컬렉션에 저장된 임베딩 모델 이름(bge-m3 / bge-m3-ko 등). 컬렉션이 없거나 읽지 못하면 ''."""
    db = chroma_dir / 'chroma.sqlite3'
    if not db.exists():
        return ''
    import sqlite3
    try:
        con = sqlite3.connect('file:%s?mode=ro' % db.as_posix(), uri=True)
        row = con.execute("SELECT schema_str FROM collections WHERE name='cm__claude-mem'").fetchone()
        con.close()
    except sqlite3.Error:
        return ''
    m = re.search(r'"model_name":"([^"]+)"', (row or [''])[0] or '')
    return m.group(1) if m else ''


# 기본 임베딩은 dragonkue/BGE-m3-ko(bge-m3 를 한국어로 추가 학습, Apache-2.0, 1024차원)다. 2026-11-07 원 PC 기록
# 140질의 블라인드 비교에서 bge-m3 대비 nDCG@10 0.620→0.683, 상위30 회수 91→95(모두 유의)라 교체했다(docs/embedding.md).
# 공개 GGUF(F16)를 리비전·sha256 고정으로 받아 Ollama 'bge-m3-ko' 로 만든다. 두 출처는 원 PC 변환본과 벡터가 같다(cos 1.0).
# 받지 못하면 bge-m3 로 내려간다.
EMBED_MODEL = 'bge-m3-ko'
EMBED_FALLBACK = 'bge-m3'
EMBED_GGUF = [
    ('https://huggingface.co/CHKH01/BGE-m3-ko-GGUF/resolve/87d6f395b1fcefdfdd6bef326a2da1921ed226d9/BGE-m3-ko.f16.gguf',
     'bd933d041b78ee0676ea851c3a95638c49348be2bc05424659c8fdbecae32ff7'),
    ('https://huggingface.co/Neuwhufbox/BGE-m3-ko-gguf/resolve/bdde01133cb0d60c7493e419877c9076880ffeea/BGE-M3-567M-F16.gguf',
     '929e82617dd5f377d3166f0122c2d28b069f704171e7d59c068781840787acea'),
]
# Ollama(0.40.13 실측)는 bge-m3 계열 러너를 -c 8192 -b 2048 -ub 2048 로 띄워 /api/embed·/v1/embeddings 가
# 2048토큰 뒤를 에러 없이 버린다. 모델에 num_batch 8192 를 넣으면 8192토큰(모델 한도)까지 반영된다.
# 짧은 입력의 벡터는 그대로라 기존 컬렉션과 호환된다(docs/embedding.md "입력 길이 한도").
EMBED_NUM_BATCH = 8192


def ollama_num_batch(model: str):
    """모델 파라미터의 num_batch(없으면 0). 모델이 없거나 서버가 응답하지 않으면 None."""
    import urllib.request
    try:
        req = urllib.request.Request('http://127.0.0.1:11434/api/show', data=json.dumps({'model': model}).encode(),
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(sb_config.local(req), timeout=10) as r:
            params = json.loads(r.read().decode('utf-8')).get('parameters') or ''
    except Exception:
        return None
    m = re.search(r'^num_batch\s+(\d+)', params, re.M)
    return int(m.group(1)) if m else 0


def ensure_embed_num_batch(ollama: str, model: str = EMBED_FALLBACK) -> bool:
    if DRY:
        say('  [dry-run] ollama create %s (PARAMETER num_batch %d)' % (model, EMBED_NUM_BATCH))
        return True
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        mf = Path(tmp) / 'Modelfile'
        mf.write_text('FROM %s\nPARAMETER num_batch %d\n' % (model, EMBED_NUM_BATCH), encoding='utf-8')
        r = run([ollama, 'create', model, '-f', mf], check=False, capture=True)
    if r.returncode != 0:
        say('  ⚠ %s num_batch 설정 실패 — 2048토큰 넘는 기록은 앞부분만 임베딩됩니다: %s'
            % (model, (r.stderr or '').strip()[-200:]))
        return False
    say('  %s num_batch=%d (8192토큰까지 임베딩)' % (model, EMBED_NUM_BATCH))
    return True


def download_gguf(dest: Path):
    """EMBED_GGUF 출처를 차례로 받아 sha256 이 맞는 첫 파일 경로를 돌려준다. 모두 실패하면 None."""
    import hashlib
    import urllib.request
    for url, sha in EMBED_GGUF:
        part = dest.with_suffix('.part')
        try:
            say('  받는 중(약 1.2GB): %s' % url.split('/resolve/')[0].replace('https://huggingface.co/', 'hf:'))
            h = hashlib.sha256()
            req = urllib.request.Request(url, headers={'User-Agent': 'secondbrain-kit-installer'})
            with urllib.request.urlopen(req, timeout=60) as r, open(part, 'wb') as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
            if h.hexdigest() != sha:
                say('  ⚠ sha256 불일치 — 다음 출처로')
                part.unlink(missing_ok=True)
                continue
            part.replace(dest)
            return dest
        except Exception as exc:
            say('  ⚠ 받기 실패(%s) — 다음 출처로' % (str(exc)[:120]))
            part.unlink(missing_ok=True)
    return None


def ensure_embed_model(ollama: str) -> str:
    """bge-m3-ko 를 준비하고(이미 있으면 num_batch 만 확인) 쓸 모델 이름을 돌려준다. 실패하면 bge-m3."""
    if DRY:
        say('  [dry-run] BGE-m3-ko GGUF 받기 → ollama create %s (num_batch %d)' % (EMBED_MODEL, EMBED_NUM_BATCH))
        return EMBED_MODEL
    nb = ollama_num_batch(EMBED_MODEL)
    if nb is not None:
        if nb < EMBED_NUM_BATCH:
            ensure_embed_num_batch(ollama, EMBED_MODEL)
        else:
            say('  %s 있음 (num_batch %d)' % (EMBED_MODEL, nb))
        return EMBED_MODEL
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        gguf = download_gguf(Path(tmp) / 'bge-m3-ko-f16.gguf')
        if gguf:
            mf = Path(tmp) / 'Modelfile'
            mf.write_text('FROM %s\nPARAMETER num_batch %d\n' % (gguf.as_posix(), EMBED_NUM_BATCH), encoding='utf-8')
            r = run([ollama, 'create', EMBED_MODEL, '-f', mf], check=False, capture=True)
            if r.returncode == 0 and (ollama_num_batch(EMBED_MODEL) or 0) >= EMBED_NUM_BATCH:
                say('  %s 준비됨 (BGE-m3-ko, num_batch %d)' % (EMBED_MODEL, EMBED_NUM_BATCH))
                return EMBED_MODEL
            say('  ⚠ ollama create %s 실패: %s' % (EMBED_MODEL, (r.stderr or '').strip()[-200:]))
    WARNINGS.append('BGE-m3-ko 를 준비하지 못해 bge-m3 로 설치했습니다. 네트워크를 확인하고 설치기를 다시 실행하세요.')
    say('  ⚠ BGE-m3-ko 준비 실패 — bge-m3 로 진행합니다')
    run([ollama, 'pull', EMBED_FALLBACK])
    ensure_embed_num_batch(ollama, EMBED_FALLBACK)
    return EMBED_FALLBACK


def setup_embedding(args, tools) -> None:
    say('\n[4] 한국어 임베딩 (Ollama %s)' % EMBED_MODEL)
    if args.no_embed:
        say('  --no-embed: 건너뜀 (claude-mem 기본 영어 임베딩 사용)')
        return
    if not tools.get('ollama'):
        raise SystemExit('ollama 실행 파일을 찾지 못했습니다. 방금 설치했다면 새 터미널에서 다시 실행하세요(또는 --no-embed).')
    ensure_ollama_running(tools['ollama'])
    chroma = CM_DIR / 'chroma'
    current = collection_model(chroma)
    if current == EMBED_FALLBACK:
        # 이미 bge-m3 로 쌓인 컬렉션은 그대로 쓴다(모델을 바꾸면 전체 재색인이 필요). pull 이 이름표를 원본으로
        # 되돌리므로 pull 뒤에 매번 num_batch 를 다시 넣는다.
        run([tools['ollama'], 'pull', EMBED_FALLBACK])
        ensure_embed_num_batch(tools['ollama'], EMBED_FALLBACK)
        say('  기존 컬렉션이 bge-m3 — 그대로 씁니다. BGE-m3-ko 로 바꾸려면 docs/embedding.md "BGE-m3-ko 로 바꾸기"')
        model = EMBED_FALLBACK
    else:
        model = ensure_embed_model(tools['ollama'])
    env_file = HOME / '.chroma_env'
    line = 'CHROMA_OPENAI_API_KEY=ollama'
    text = env_file.read_text(encoding='utf-8') if env_file.exists() else ''
    if line not in text and not DRY:
        env_file.write_text(text + ('' if text.endswith('\n') or not text else '\n') + line + '\n', encoding='utf-8')
    chroma = CM_DIR / 'chroma'
    ef = chroma_ef_name(chroma)
    if ef in ('openai', 'ollama'):
        say('  컬렉션이 이미 다국어 임베딩(%s) — 유지' % ef)
        return
    if ef:
        say('  ⚠ 기존 컬렉션이 %s 임베딩입니다. 교체는 재색인이 필요해 자동으로 하지 않습니다(docs/embedding.md).' % ef)
        return
    if worker_alive():
        run(['npx', '-y', 'claude-mem@%s' % CLAUDE_MEM_VERSION, 'stop'], check=False)
    tmp = SB_HOME / 'index' / 'precreate_chroma.py'
    if not DRY:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(PRECREATE, encoding='utf-8')
    env = dict(os.environ)
    env.pop('OPENAI_API_KEY', None)
    args, ok = chroma_uvx_args()
    if not ok and (sb_claude_mem.plugin_root() or (sb_claude_mem.plugin_base().is_dir()
                                                   and any(sb_claude_mem.plugin_base().iterdir()))) and not DRY:
        WARNINGS.append('claude-mem 워커 인자를 읽지 못해 Chroma 컬렉션 선생성을 건너뛰었습니다(첫 관측 저장 때 기본 임베딩으로 생길 수 있음)')
        return
    run([tools['uvx'] or 'uvx'] + args + ['python', str(tmp), str(chroma), model], env=env)
    say('  컬렉션 ef=%s' % (chroma_ef_name(chroma) or '(dry-run)'))


def worker_alive() -> bool:
    """이 설치 대상(CM_DIR)의 worker 가 떠 있는지. worker.pid 가 없으면 남의 worker 로 보고 건드리지 않는다
    (같은 uid 면 포트가 같아 health 응답만으로는 구분이 안 된다)."""
    if not (CM_DIR / 'worker.pid').exists():
        return False
    sys.path.insert(0, str(KIT / 'bin'))
    import urllib.request
    import sb_config
    try:
        with urllib.request.urlopen(sb_config.local(sb_config.worker_base_url() + '/api/health'), timeout=2):
            return True
    except Exception:
        return False


# ── 5 claude-mem 설정 ───────────────────────────────────────────────
CM_SETTINGS = {
    'CLAUDE_MEM_MODE': 'code--ko',
    'CLAUDE_MEM_CONTEXT_OBSERVATIONS': '25',
    'CLAUDE_MEM_CONTEXT_SESSION_COUNT': '3',
    'CLAUDE_MEM_CONTEXT_FULL_COUNT': '0',
    'CLAUDE_MEM_CONTEXT_SHOW_LAST_SUMMARY': 'false',
    'CLAUDE_MEM_CONTEXT_SHOW_LAST_MESSAGE': 'false',
    'CLAUDE_MEM_FOLDER_CLAUDEMD_ENABLED': 'false',
}


def merge_claude_mem_settings(args) -> None:
    say('\n[5] claude-mem 설정')
    path = CM_DIR / 'settings.json'
    cur = read_json(path)
    changed = {k: v for k, v in CM_SETTINGS.items() if k not in cur or args.force_settings}
    if args.lang != 'ko':
        changed.pop('CLAUDE_MEM_MODE', None)
    cur.update(changed)
    excl = [x for x in str(cur.get('CLAUDE_MEM_EXCLUDED_PROJECTS', '')).split(',') if x]
    memdir = str(HOME / '.codex' / 'memories')  # Codex 자체 메모리 정리 에이전트
    if memdir not in excl:
        cur['CLAUDE_MEM_EXCLUDED_PROJECTS'] = ','.join(excl + [memdir])
        changed['CLAUDE_MEM_EXCLUDED_PROJECTS'] = '+codex/memories'
    if not changed:
        say('  변경 없음 (사용자 값 유지. 덮어쓰려면 --force-settings)')
        return
    write_json(path, cur)
    say('  적용: ' + ', '.join(sorted(changed)))


# ── 6·7 훅 ──────────────────────────────────────────────────────────
OUR_HOOK_SCRIPTS = ('hooks/session_context.py', 'hooks/sb_recall.py', 'hooks/recall_gate.py', 'hooks/codex_hook.py',
                    'hooks/sb_error_recall.py')


def _hook_text(hook: dict) -> str:
    """훅 하나를 한 줄로 편 것. exec 형식(args 가 있으면 셸 없이 바로 띄운다)은 command 에 실행 파일만 있어, 키트 훅인지·어느 스크립트인지는
    args 까지 봐야 안다."""
    command, args = str(hook.get('command') or ''), hook.get('args')
    return ' '.join('"%s"' % x for x in [command] + args) if isinstance(args, list) else command


def _is_ours(command: str) -> bool:
    """우리 훅인가: 현재 kit 경로를 담았거나, 키트 venv 파이썬으로 우리 훅 스크립트를 부른다(키트 폴더를 옮긴 뒤의 옛 항목)."""
    c = posix(command)
    return posix(KIT) + '/' in c or (posix(VENV) + '/' in c and any(s in c for s in OUR_HOOK_SCRIPTS))


def _is_our_gate_url(hook: dict) -> bool:
    """회수 서버에 거는 우리 게이트 HTTP 훅인가. 포트를 바꾼 뒤의 옛 항목도 찾게 포트는 보지 않고, 주소의 경로와 전용 헤더로 본다."""
    if hook.get('type') != 'http':
        return False
    try:
        url = urllib.parse.urlsplit(str(hook.get('url') or ''))
    except ValueError:   # 사용자가 적은 잘못된 주소
        return False
    return (url.hostname in ('127.0.0.1', 'localhost') and url.path == sb_config.GATE_HOOK_PATH
            and sb_config.GATE_HOOK_HEADER in (hook.get('headers') or {}))


def _strip_ours(hooks: dict) -> dict:
    """이전 설치가 넣은 우리 훅을 뺀다 — 재설치 멱등, 키트 폴더를 옮겨도 옛 항목이 남지 않는다."""
    out = {}
    for event, groups in (hooks or {}).items():
        kept = []
        for g in groups:
            hs = [h for h in g.get('hooks', []) if not (_is_ours(_hook_text(h)) or _is_our_gate_url(h))]
            if hs:
                kept.append(dict(g, hooks=hs))
        if kept:
            out[event] = kept
    return out


def claude_version() -> tuple:
    """설치된 Claude Code 버전. 읽지 못하면 (0,) — 버전에 따라 걸러야 하는 훅은 등록하지 않는 쪽으로."""
    exe = which('claude') or next((str(p) for p in (HOME / '.local/bin/claude', HOME / '.claude/local/claude') if p.exists()), None)
    if not exe:
        return (0,)
    try:
        out = subprocess.run([exe, '--version'], capture_output=True, text=True, timeout=20).stdout
    except Exception:  # noqa: BLE001
        return (0,)
    m = re.search(r'(\d+)\.(\d+)\.(\d+)', out or '')
    return tuple(int(x) for x in m.groups()) if m else (0,)


# PostToolUseFailure 는 2.1.119 에서 처음 문서에 나온다. 2.1.101 이전 Claude Code 는 모르는 훅 이벤트가 하나라도 있으면
# settings.json 전체를 무시하므로(공식 CHANGELOG 2.1.101), 지원이 확인된 버전에서만 등록한다.
MIN_CLAUDE_FOR_FAILURE_HOOK = (2, 1, 119)


def _script_stems(command: str, exts: str = 'py|sh') -> set:
    """명령 안의 스크립트 경로(…/이름.py, …/이름.sh)에서 이름만 뽑아 하이픈·밑줄을 맞춘다.
    마지막 토큰만 보면 'session_context.py claude' 처럼 인자가 붙은 명령이나 .sh 래퍼를 같은 훅으로 못 알아봤다."""
    return {m.group(1).replace('-', '_').lower()
            for m in re.finditer(r'([^\s"\'/]+)\.(?:%s)(?=$|[\s"\';&|)])' % exts, posix(command))}


def _find_equivalent(hooks: dict, event: str, command: str):
    """사용자가 키트 밖에 둔 같은 역할의 훅(예: 개인 폴더의 sb-recall.py, session_context.sh)을 찾는다
    — 있으면 중복 등록하지 않는다. (그 명령, 같은 .py 스크립트인가) 또는 None.
    같은 .py 이름(경로·인자만 다름)은 키트의 예전 형식으로 보고 조용히 넘기지만, .sh 래퍼 등 이름만 겹치는 훅은
    다른 도구의 것일 수 있어(키트 훅이 아예 안 걸린다) 호출 쪽이 ⚠ 로 드러낸다. 둘 다 있으면 같은 .py 를 먼저 고른다."""
    stems, py = _script_stems(command), _script_stems(command, 'py')
    loose = None
    for g in hooks.get(event, []):
        for h in g.get('hooks', []):
            c = _hook_text(h)
            if _is_ours(c) or not stems & _script_stems(c):
                continue
            if py & _script_stems(c, 'py'):
                return c, True
            loose = loose or (c, False)
    return loose


def _has_equivalent(hooks: dict, event: str, command: str) -> bool:
    return _find_equivalent(hooks, event, command) is not None


def _add(hooks: dict, event: str, matcher, command: str, timeout: int, handler=None) -> None:
    """handler 를 주면 명령 대신 그 훅을 건다. 같은 역할의 사용자 훅을 찾는 기준은 그때도 command(스크립트 이름)다."""
    found = _find_equivalent(hooks, event, command)
    if found:
        user_cmd, same_script = found
        if same_script:
            say(f'  건너뜀: {event} 에 같은 역할의 사용자 훅이 이미 있음')
        else:   # 이름만 겹치는 다른 도구의 훅일 수 있다 — 어떤 명령 때문에 키트 훅을 안 걸었는지 보여 준다
            say(f'  ⚠ 사용자 훅 {user_cmd} 을 같은 역할로 보고 건너뜀({event}) — 키트 훅을 쓰려면 그 훅을 지우고 다시 설치')
        return
    group = {'hooks': [handler or {'type': 'command', 'command': command, 'timeout': timeout}]}
    if matcher is not None:
        group['matcher'] = matcher
    hooks.setdefault(event, []).append(group)


# exec 형식(args)은 Claude Code 2.1.139 에 들어왔다(공식 CHANGELOG). 그 전 판은 모르는 args 를 버리고 command 만 셸로 돌린다고 보고 대비한다(미확인).
MIN_CLAUDE_FOR_EXEC_HOOK = (2, 1, 139)
# 키트가 거는 Claude 훅의 스크립트와 인자
CLAUDE_HOOK_ARGV = (('hooks/session_context.py', '--harness', 'claude'), ('hooks/sb_recall.py',), ('hooks/sb_error_recall.py',),
                    ('hooks/recall_gate.py',))


def exec_hook_python(cur: dict, version: tuple) -> list:
    """exec 형식 훅의 [실행 파일, 파이썬 옵션…]. []면 지금까지의 셸 문자열로 둔다.
    윈도우의 셸 문자열은 이벤트마다 프로세스 4개를 만든다(bash 껍데기 → bash → venv 껍데기 → 파이썬). 셸과 껍데기를 빼면 1개다.
    맥·리눅스는 그대로 둔다: venv 파이썬이 링크라 껍데기가 없고 sh 는 몇 ms 이며, Stop 은 파이썬을 안 띄우는 stop_gate_cmd 가 더 빠르다.
    command 는 역슬래시 경로로 둔다. args 를 모르는 옛 판이 command 만 셸로 돌려도 bash 가 역슬래시를 지워 '없는 명령'(127)으로 바로 끝난다.
    / 로 적으면 파이썬이 떠서 훅 입력(JSON)을 프로그램으로 읽는다."""
    off = (cur.get('env') or {}).get('SB_HOOK_EXEC', os.environ.get('SB_HOOK_EXEC', '1'))
    if not IS_WIN or str(off) == '0' or version < MIN_CLAUDE_FOR_EXEC_HOOK or not VPY.exists():
        return []
    return base_python_argv() or [str(VPY)]


def _use_exec_form(hooks: dict, python: list) -> None:
    """방금 건 키트 명령 훅을 셸 문자열에서 exec 형식으로 바꾼다(HTTP 훅·사용자 훅은 그대로)."""
    forms = {py_cmd(*a): a for a in CLAUDE_HOOK_ARGV}
    forms[stop_gate_cmd()] = ('hooks/recall_gate.py',)   # 표식이 없으면 끝내는 판정은 스크립트도 똑같이 한다
    for h in [h for groups in hooks.values() for g in groups for h in g.get('hooks', [])]:
        argv = forms.get(str(h.get('command')))
        if python and argv:
            h.update(command=python[0], args=python[1:] + [str(KIT / argv[0])] + list(argv[1:]))


def _kit_commands(hooks: dict):
    """키트가 건 명령 훅마다 ((이벤트, 스크립트 이름들), 훅)."""
    for event, groups in (hooks or {}).items():
        for h in (h for g in groups for h in g.get('hooks', [])):
            if h.get('type', 'command') == 'command' and _is_ours(_hook_text(h)):
                yield (event, frozenset(_script_stems(_hook_text(h)))), h


def _seconds(hook: dict):
    value = hook.get('timeout')
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _keep_tuning(old: dict, new: dict) -> None:
    """사용자가 키트 훅에 손으로 넣은 async 와 키트 값보다 긴 timeout 을 새 항목에 이어 붙인다 — 재설치가 말없이 되돌리지 않게.
    짧은 timeout 은 잇지 않는다: 예전 키트의 짧은 값과 구분할 수 없고, 짧으면 훅 결과가 통째로 버려진다."""
    was = {}
    for key, h in _kit_commands(old):
        a, t = was.get(key, (False, 0))
        was[key] = (a or h.get('async') is True, max(t, _seconds(h)))
    for key, h in _kit_commands(new):
        a, t = was.get(key, (False, 0))
        kept = dict({'async': True} if a else {}, **({'timeout': t} if t > _seconds(h) else {}))
        if kept:
            h.update(kept)
            say('  직접 고친 값 유지: %s %s' % (key[0], ', '.join('%s=%s' % kv for kv in kept.items())))


# 세션 시작·회수 훅의 실행 제한(초). 저사양 윈도우에서 파이썬 기동만 2~9초(2026-09-27 8초→15초)이고, 회수 훅 안의 대기는
# recalld 5초(2026-11-22 3→5초) + 워커 폴백 3초다. 15초는 여유가 없어, claude-mem 워커 콜드부팅이 CPU·디스크를 같이 쓰는 순간에는
# 넘겨서 결과가 통째로 버려졌다(실패 안내도 못 남단다, 이슈 #12). 훅 안의 대기는 따로 끊기므로 평소 속도는 그대로다.
HOOK_TIMEOUT = 30


def stop_gate_cmd() -> str:
    """Stop 은 응답이 끝날 때마다 돈다. 게이트가 판정할 일은 과거 맥락 질문 표식(<세션>.needs, sb_recall 이 남김)이 있을 때뿐인데,
    파이썬을 띄우는 데만 수 초가 걸리는 PC 가 있다(윈도우 실측: Stop 2,222회 누적 1.8시간, 5초 초과 325회 — 판정 대상은 그중 수십 회).
    그래서 셸 내장 명령만으로 표식을 보고, 표식이 있거나 게이트 폴더를 환경변수로 바꿨을 때만 파이썬을 띄운다.
    Claude Code 는 훅을 sh/bash(윈도우는 Git Bash)로 돌리므로 for·[·exec 는 모두 내장이다 — 프로세스를 더 띄우지 않는다."""
    gate = py_cmd('hooks/recall_gate.py')
    needs = posix(SB_HOME / 'logs' / 'recall-gate')   # recall_gate.py 의 기본 폴더와 같다
    return ('[ "$SB_STOP_GATE" = 0 ] && exit 0; [ -n "$SB_RECALL_GATE_DIR" ] && exec %s; '
            'for f in "%s"/*.needs; do [ -e "$f" ] && exec %s; done; exit 0' % (gate, needs, gate))


# HTTP 훅은 2.1.63 에 들어왔지만, 로컬 주소가 일부 컴퓨터에서 거절되던 오류가 2.1.340 에서 고쳐졌다(공식 CHANGELOG).
# 거절되면 게이트가 말없이 빠지므로 그 버전부터만 쓴다.
MIN_CLAUDE_FOR_HTTP_HOOK = (2, 1, 340)
# 서버가 꺼져 있으면 연결이 바로 거절되므로(실측 9ms) 이 제한은 서버가 살아서 답을 못 할 때만 찬다. 명령 훅의 5초를 넘기지 않는다.
GATE_HTTP_TIMEOUT = 5


def _setting(cur: dict, name: str, default: str = '') -> str:
    """훅이 실제로 보게 될 환경변수 값. Claude 설정의 env 가 셸 환경을 덮는다(공식 문서 settings-reference 'env')."""
    value = (cur.get('env') or {}).get(name)
    return str(os.environ.get(name, default) if value is None else value).strip()


def _gate_target(cur: dict) -> tuple:
    """훅과 서버가 함께 쓸 (포트, SB_HOME)."""
    return _setting(cur, 'SB_RECALLD_PORT') or sb_config.RECALLD_PORT, _setting(cur, 'SB_HOME') or str(SB_HOME)


def gate_http_hook(port, home) -> dict:
    """회상 게이트를 떠 있는 회수 서버에 묻는 훅. 이벤트마다 프로세스 4개(윈도우 1.7~4초)를 만들지 않는다."""
    names = {'X-SB-Stop-Gate': 'SB_STOP_GATE', 'X-SB-Gate-Dir': 'SB_RECALL_GATE_DIR'}
    if str(home).isascii():   # 헤더에는 한글 경로를 실을 수 없다(요청 자체가 실패한다). 그런 PC 는 폴더 대조 없이 쓴다
        names['X-SB-Home'] = 'SB_HOME'
    return {'type': 'http', 'url': 'http://127.0.0.1:%s%s' % (port, sb_config.GATE_HOOK_PATH), 'timeout': GATE_HTTP_TIMEOUT,
            'headers': {sb_config.GATE_HOOK_HEADER: '1', **{h: '$' + v for h, v in names.items()}},
            'allowedEnvVars': sorted(names.values())}


def gate_http_blocker(cur: dict, hooks: dict, version: tuple) -> str:
    """게이트를 HTTP 훅으로 걸지 못하는 이유. ''이면 걸 수 있다. HTTP 훅은 서버가 못 받으면 말없이 빠지므로, 확실하지 않으면 명령 훅으로 둔다."""
    if _setting(cur, 'SB_GATE_HTTP', '1') == '0':
        return 'SB_GATE_HTTP=0'
    if version < MIN_CLAUDE_FOR_HTTP_HOOK:
        return 'Claude Code %s 미만이거나 버전을 못 읽음' % '.'.join(map(str, MIN_CLAUDE_FOR_HTTP_HOOK))
    for name, off in (('SB_RECALLD_AUTOSTART', '0'), ('SB_SESSION_CONTEXT', '0'), ('SB_RECALL_BACKEND', 'worker')):
        if _setting(cur, name) == off:
            return '%s=%s — 회수 서버가 떠 있다고 볼 수 없음' % (name, off)
    for name in ('SB_CLAUDE_MEM_DB', 'SB_KO_INDEX', 'SB_RECALL_GATE_DIR'):   # 앞의 둘은 서버 자동 기동을 끈다(ensure_running)
        if _setting(cur, name):
            return '%s 를 따로 지정함' % name
    if not any(_is_ours(h.get('command', '')) for g in hooks.get('SessionStart', []) for h in g.get('hooks', [])):
        return '회수 서버를 띄우는 키트의 세션 시작 훅이 없음'
    port, home = _gate_target(cur)
    if not port.isdigit():
        return 'SB_RECALLD_PORT 값이 숫자가 아님'
    hook = gate_http_hook(port, home)
    urls, names = cur.get('allowedHttpHookUrls'), cur.get('httpHookAllowedEnvVars')
    if urls is not None and not any(fnmatch.fnmatchcase(hook['url'], str(u)) for u in urls):
        return 'allowedHttpHookUrls 에 없는 주소'
    if names is not None and not set(hook['allowedEnvVars']) <= set(names):
        return 'httpHookAllowedEnvVars 가 %s 를 막음' % '·'.join(hook['allowedEnvVars'])
    if (cur.get('sandbox') or {}).get('enabled'):
        return '샌드박스가 켜져 있음(허용 주소에 없으면 훅이 막힌다)'
    proxy = any(_setting(cur, n) for n in ('https_proxy', 'HTTPS_PROXY', 'http_proxy', 'HTTP_PROXY'))
    direct = re.split(r'[\s,]+', _setting(cur, 'no_proxy') + ',' + _setting(cur, 'NO_PROXY'))
    if proxy and not {'127.0.0.1', '*'} & set(direct):
        return '프록시를 쓰는데 NO_PROXY 에 127.0.0.1 이 없음'
    import sb_health
    state = sb_health.gate_server_state(port, home)   # 읽기만 한다 — 서버를 멈추거나 띄우지 않는다
    if state in ('off', 'ready'):
        return ''
    if state == 'old':   # 서버는 활발히 쓰는 PC 에서 며칠씩 안 꺼진다. 옛 코드에 HTTP 훅을 걸면 그동안 게이트가 빠진다
        WARNINGS.append('회수 서버가 옛 코드로 떠 있어 회상 게이트를 명령 훅으로 걸었습니다(동작은 같고 느림). '
                        '빠른 HTTP 훅으로 바꾸려면: "%s" "%s" stop 뒤 설치기를 다시 실행' % (VPY, KIT / 'bin' / 'sb_recalld.py'))
        return '회수 서버가 옛 코드로 떠 있음'
    return {'other': '포트 %s 의 회수 서버가 다른 SB_HOME 을 씀', 'unknown': '포트 %s 가 답하지 않음(적재 중이거나 다른 프로그램)'}[state] % port


def claude_hooks(args) -> None:
    say('\n[6] Claude Code 훅')
    path = HOME / '.claude' / 'settings.json'
    cur = read_json(path)
    old = cur.get('hooks', {})
    hooks = _strip_ours(old)
    _add(hooks, 'SessionStart', 'startup|resume|clear|compact',
         py_cmd('hooks/session_context.py', '--harness', 'claude'), HOOK_TIMEOUT)
    _add(hooks, 'UserPromptSubmit', None, py_cmd('hooks/sb_recall.py'), HOOK_TIMEOUT)
    # 도구 실패 시 같은 오류를 다룬 과거 기록 회수(세션 해시로 on/control 무작위 대조, 2026-10-21)
    version = claude_version()
    if version >= MIN_CLAUDE_FOR_FAILURE_HOOK:
        _add(hooks, 'PostToolUseFailure', None, py_cmd('hooks/sb_error_recall.py'), 8)
    else:
        say('  건너뜀: 오류 회수 훅(PostToolUseFailure)은 Claude Code %s 이상에서만 등록'
            % '.'.join(map(str, MIN_CLAUDE_FOR_FAILURE_HOOK)))
    gate = py_cmd('hooks/recall_gate.py')
    why = gate_http_blocker(cur, hooks, version)
    http = None if why else gate_http_hook(*_gate_target(cur))
    say('  회상 게이트(Stop·SubagentStart·AskUserQuestion): ' + ('명령 훅 — ' + why if why else 'HTTP 훅 ' + http['url']))
    _add(hooks, 'PreToolUse', 'AskUserQuestion', gate, 5, http)
    # 회상 여부는 대화기록(transcript)으로 판정 — 도구 호출마다 뜨던 PostToolUse·Edit 훅은 등록하지 않는다
    _add(hooks, 'Stop', None, stop_gate_cmd(), 5, http)  # 과거 맥락 질문에 회상 없이 끝내면 1회 되돌림(명령 훅은 표식 있을 때만 파이썬)
    _add(hooks, 'SubagentStart', None, gate, 5, http)   # 서브에이전트에 기록층 사용법 주입
    cur['hooks'] = hooks
    python = exec_hook_python(cur, version)
    _use_exec_form(hooks, python)
    _keep_tuning(old, hooks)
    say('  명령 훅 형식: ' + ('셸 없이 바로 실행 — ' + python[0] if python else '셸 문자열'))
    env = cur.setdefault('env', {})
    env.setdefault('SB_HOME', str(SB_HOME))
    write_json(path, cur)


CODEX_CAPTURE = [  # (이벤트, matcher, codex_hook 인자, timeout) — claude-mem 플러그인 훅과 같은 구성
    ('SessionStart', 'startup|resume|clear|compact|fork', 'context', 20),
    ('UserPromptSubmit', None, 'session-init', 20),
    ('PreToolUse', '^Bash$|^mcp__.+__(read|view|cat)(_file|_files)?$', 'file-context', 30),
    ('PostToolUse', '.*', 'observation', 120),
    ('Stop', None, 'summarize', 60),
]


def _codex_add(hooks: dict, event: str, matcher, script: str, args: list, timeout: int) -> None:
    """Codex 훅 항목. 신뢰 키가 인덱스 기반이라 기존 배열의 맨 끝에만 붙인다(_strip_ours 뒤라 멱등)."""
    cmd = py_cmd(script, *args)
    # 윈도우 Codex 는 cmd.exe /C "<명령>" 으로 돌린다. cmd 는 따옴표 없는 C:/... 의 '/' 를 스위치로 읽으므로
    # 네이티브 역슬래시 경로를 쓴다. 공백이 있을 때만 따옴표(선두 따옴표 경로는 2026-07 Codex 수정 이후 동작).
    q = (lambda x: '"%s"' % x) if ' ' in str(VPY) + str(KIT) else (lambda x: x)
    win = ' '.join([q(str(VPY).replace('/', '\\')), q(str(KIT / script).replace('/', '\\'))] + list(args))
    h = {'type': 'command', 'command': cmd, 'timeout': timeout, 'commandWindows': win}
    group = {'hooks': [h]}
    if matcher is not None:
        group['matcher'] = matcher
    hooks.setdefault(event, []).append(group)


def codex_setup(args, tools) -> None:
    say('\n[7] Codex')
    if args.no_codex or not tools.get('codex'):
        say('  건너뜀 (codex 없음 또는 --no-codex)')
        return
    codex = tools['codex']
    # 7-1 claude-mem 플러그인: MCP 검색·스킬용. 플러그인 훅은 exec 자동화까지 잡아 끈다(7-3).
    clone = HOME / '.claude/plugins/marketplaces/thedotmack'
    source = str(clone) if (clone / '.agents/plugins/marketplace.json').exists() else 'thedotmack/claude-mem'
    run([codex, 'plugin', 'marketplace', 'add', source], check=False)
    run([codex, 'plugin', 'add', 'claude-mem@claude-mem-local'], check=False)
    # 7-2 캡처(자동화 제외) + 주입 훅
    path = HOME / '.codex' / 'hooks.json'
    cur = read_json(path)
    hooks = _strip_ours(cur.get('hooks', {}))
    for event, matcher, arg, timeout in CODEX_CAPTURE:
        _codex_add(hooks, event, matcher, 'hooks/codex_hook.py', [arg], timeout)
    _codex_add(hooks, 'SessionStart', 'startup|resume|clear|compact|fork', 'hooks/session_context.py',
               ['--harness', 'codex'], HOOK_TIMEOUT)
    _codex_add(hooks, 'UserPromptSubmit', None, 'hooks/sb_recall.py', ['codex'], HOOK_TIMEOUT)
    cur['hooks'] = hooks
    write_json(path, cur)
    # 7-3 신뢰 등록(해시) + 플러그인 훅 끄기 — Codex 는 신뢰되지 않은 훅을 실행하지 않는다
    trust = [str(VPY), str(KIT / 'installer' / 'codex_trust.py')]
    if DRY:
        say('  [dry-run] codex_trust trust/disable')
        return
    # 키트 훅 신뢰가 확인된 뒤에만 플러그인 훅을 끈다 — 실패하면 캡처가 통째로 사라지지 않게 플러그인 훅을 남긴다
    ok = run(trust + ['trust', '--match', posix(KIT), '--codex', codex], check=False).returncode == 0
    if IS_WIN:
        ok = run(trust + ['trust', '--match', str(KIT), '--codex', codex], check=False).returncode == 0 and ok
    if not ok:
        WARNINGS.append('Codex 훅 신뢰 등록 실패 — 플러그인 훅은 그대로 둠. 수리: "%s" "%s" trust --match "%s"'
                        % (VPY, KIT / 'installer' / 'codex_trust.py', KIT))
        return
    if run(trust + ['disable', '--plugin', 'claude-mem', '--codex', codex], check=False).returncode != 0:
        WARNINGS.append('claude-mem 플러그인 Codex 훅 끄기 실패 — 세션이 이중 캡처될 수 있음(codex_trust.py disable --plugin claude-mem)')


# ── 8 규칙 블록 ─────────────────────────────────────────────────────
def upsert_block(path: Path) -> None:
    body = (KIT / 'templates' / 'memory-rules.md').read_text(encoding='utf-8').strip()
    block = '%s\n%s\n%s' % (MARK_BEGIN, body, MARK_END)
    text = path.read_text(encoding='utf-8') if path.exists() else ''
    if MARK_BEGIN in text and MARK_END in text:
        new = re.sub(re.escape(MARK_BEGIN) + r'.*?' + re.escape(MARK_END), lambda _m: block, text, flags=re.S)
    else:
        new = text + ('\n\n' if text.strip() else '') + block + '\n'
    if new == text:
        say('  %s 변경 없음' % path)
        return
    if DRY:
        say('  [dry-run] update ' + str(path))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    backup(path)
    path.write_text(new, encoding='utf-8')
    say('  %s 갱신' % path)


def rules(args, tools) -> None:
    say('\n[8] 에이전트 규칙')
    if tools.get('claude'):
        upsert_block(HOME / '.claude' / 'CLAUDE.md')
    if tools.get('codex') and not args.no_codex:
        upsert_block(HOME / '.codex' / 'AGENTS.md')


# ── 9 sb 명령 ───────────────────────────────────────────────────────
# 윈도우 venv 의 python.exe 는 진짜 파이썬을 한 번 더 띄우고 끝날 때까지 기다리는 껍데기다. 실행 파일이 껍데기와 똑같이 pyvenv.cfg 의 home 을
# 읽어 그 파이썬을 바로 띄운다. __PYVENV_LAUNCHER__ 는 껍데기가 진짜 파이썬에 venv 를 알려 줄 때 쓰는 변수라, sys.executable·prefix·path 가
# 껍데기를 거친 것과 같고(하위 명령을 외부 패키지 유무로 나눌 필요가 없다) 파이썬이 읽고 나면 지워져 자식에게 남지 않는다.
# home 을 설치 때 박아 두지 않는다: venv 를 다른 파이썬으로 다시 만들면 옛 실행 파일과 새 표준 라이브러리가 섞인다. home 에 파이썬이 없으면
# 지금까지처럼 venv 의 python.exe 로 간다. sb.cmd 는 바꾸지 않는다: PowerShell 에서는 남은 시간의 절반 이상이 cmd.exe 라 이득이 작고 흔들렸다.
WIN_SB_SH = """:
# 첫 줄은 ':' 만 둔다: Git Bash 는 이런 글도 실행 파일로 보고, #! 와 달리 sh.exe 를 새로 띄우지 않고 그 자리에서 돌린다.
# pyvenv.cfg 의 줄 끝은 만든 도구마다 다르다(uv 는 LF, python -m venv 는 CRLF).
export PYTHONIOENCODING=utf-8
sbkit_v="{venv}"
if [ -x "$sbkit_v/Scripts/python.exe" ] && while IFS=' ' read -r sbkit_k sbkit_e sbkit_h; do [ "$sbkit_k" = home ] && break; done < "$sbkit_v/pyvenv.cfg" && sbkit_h=${sbkit_h%$'\\r'} && [ -x "$sbkit_h/python.exe" ]; then
  export __PYVENV_LAUNCHER__="{shim}"
  exec "$sbkit_h/python.exe" "{script}" "$@"
fi
exec "$sbkit_v/Scripts/python.exe" "{script}" "$@"
"""


def venv_without_shim() -> bool:
    """venv 껍데기 없이 띄워도 똑같은 venv 로 뜨는가. __PYVENV_LAUNCHER__ 는 문서에 없는 CPython 내부 약속이라 실제로 돌려 견준다."""
    code = 'import json, sys; print(json.dumps([sys._base_executable, sys.executable, sys.prefix, sys.path]))'
    opts = {'stdin': subprocess.DEVNULL, 'capture_output': True, 'timeout': 60}
    try:
        shim = subprocess.run([str(VPY), '-c', code], **opts)
        base = json.loads(shim.stdout)[0]
        direct = subprocess.run([base, '-c', code], env={**os.environ, '__PYVENV_LAUNCHER__': str(VPY)}, **opts)
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return False
    return shim.returncode == direct.returncode == 0 and shim.stdout == direct.stdout and 'windowsapps' not in base.lower()


def win_launchers(direct: bool) -> dict:
    """윈도우의 sb 실행 파일 {이름: 글}. direct=False 면 Git Bash 용(sb)도 지금까지처럼 venv 의 python.exe 를 띄운다."""
    script = KIT / 'bin' / 'sb.py'
    sh = '#!/bin/sh\nexport PYTHONIOENCODING=utf-8\nexec "%s" "%s" "$@"\n' % (Path(VPY).as_posix(), script.as_posix())
    if direct:
        sh = WIN_SB_SH
        for k, v in (('venv', VPY.parents[1].as_posix()), ('shim', VPY), ('script', script.as_posix())):   # 경로에 든 $ ` " 가 셸에서 풀리지 않게 한다
            sh = sh.replace('{%s}' % k, re.sub(r'([\\$`"])', r'\\\1', str(v)))
    out = {'sb.cmd': '@echo off\r\n"%s" "%s" %%*\r\n' % (VPY, script), 'sb': sh}
    if not out['sb.cmd'].isascii():
        # cmd.exe 는 .cmd 를 콘솔 코드페이지(한국어 윈도우는 949)로 읽어, UTF-8 로 적은 한글 경로를 못 찾는다. 코드페이지는 창마다 달라 맞춰 적을 수도 없다.
        # 그래서 글에는 자기 폴더(%~dp0)에서 가는 길만 두고, 키트 경로는 파이썬이 읽는 sb_run.py 에 아스키로 적는다.
        out['sb.cmd'] = '@echo off\r\n"%%~dp0%s" "%%~dp0sb_run.py" %%*\r\n' % os.path.relpath(VPY, SB_HOME / 'bin')
        out['sb_run.py'] = ('import os, runpy, sys\nscript = %s\nsys.argv[0], sys.path[0] = script, os.path.dirname(script)\n'
                            "runpy.run_path(script, run_name='__main__')\n" % ascii(str(script)))
    return out


def sb_launcher() -> None:
    say('\n[9] sb 명령')
    bindir = SB_HOME / 'bin'
    if DRY:
        say('  [dry-run] %s/sb' % bindir)
        return
    bindir.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        # Git Bash(Claude Code 의 Bash 도구)는 .cmd 를 `sb` 로 못 부른다 — sh 런처를 같이 둔다.
        for name, text in win_launchers(venv_without_shim()).items():
            (bindir / name).write_text(text, encoding='utf-8', newline='')
        user_path = subprocess.run(['powershell', '-NoProfile', '-c',
                                    "[Environment]::GetEnvironmentVariable('Path','User')"],
                                   text=True, capture_output=True).stdout.strip()
        if str(bindir).lower() not in user_path.lower():
            run(['powershell', '-NoProfile', '-c',
                 "[Environment]::SetEnvironmentVariable('Path', [Environment]::GetEnvironmentVariable('Path','User') + ';%s', 'User')"
             % str(bindir).replace("'", "''")])
            say('  PATH 에 %s 추가 — 새 터미널부터 적용' % bindir)
    else:
        sb = bindir / 'sb'
        sb.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (VPY, KIT / 'bin' / 'sb.py'), encoding='utf-8')
        sb.chmod(0o755)
        link = HOME / '.local' / 'bin' / 'sb'
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() and Path(os.readlink(link)) == sb:
            pass
        elif link.is_symlink() or link.exists():
            WARNINGS.append('%s 가 이미 다른 명령입니다 — 덮어쓰지 않음. 키트 런처: %s' % (link, sb))
        else:
            link.symlink_to(sb)
        if str(link.parent) not in os.environ.get('PATH', '').split(os.pathsep):
            say('  ⚠ ~/.local/bin 이 PATH 에 없습니다. 셸 설정에 추가하세요: export PATH="$HOME/.local/bin:$PATH"')


# ── 10 스케줄 ───────────────────────────────────────────────────────
JOBS = [  # (이름, 인자, 스케줄)
    ('koindex', ['bin/sb_fts_ko.py', 'build'], {'interval': 3600}),
    ('nightly', ['bin/nightly.py'], {'hour': 5, 'minute': 7}),
]


def schedule(args) -> None:
    say('\n[10] 스케줄')
    if args.no_schedule:
        say('  건너뜀')
        return
    jobs = list(JOBS)
    if args.with_consolidate:
        jobs.append(('consolidate', ['bin/consolidate.py', 'run', '--since-days', '7'],
                     {'weekday': 0, 'hour': 6, 'minute': 13}))
    for name, argv, when in jobs:
        (_launchd if IS_MAC else _schtasks if IS_WIN else _cron_hint)(name, argv, when)


def _launchd(name, argv, when) -> None:
    label = 'com.secondbrain-kit.' + name
    plist = HOME / 'Library' / 'LaunchAgents' / (label + '.plist')
    prog = ''.join('<string>%s</string>' % xml_escape(s) for s in [str(VPY)] + [str(KIT / argv[0])] + argv[1:])
    if 'interval' in when:
        sched = '<key>StartInterval</key><integer>%d</integer>' % when['interval']
    else:
        items = ''.join('<key>%s</key><integer>%d</integer>' % (k.capitalize(), v) for k, v in when.items())
        sched = '<key>StartCalendarInterval</key><dict>%s</dict>' % items
    log = SB_HOME / 'logs' / (name + '.launchd.log')
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
           '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>'
           '<key>Label</key><string>%s</string><key>ProgramArguments</key><array>%s</array>%s'
           '<key>EnvironmentVariables</key><dict><key>SB_HOME</key><string>%s</string>'
           '<key>SB_RECALL</key><string>0</string><key>PATH</key><string>%s</string></dict>'
           '<key>Nice</key><integer>5</integer>'
           '<key>StandardOutPath</key><string>%s</string><key>StandardErrorPath</key><string>%s</string>'
           '</dict></plist>\n') % (label, prog, sched, xml_escape(str(SB_HOME)),
                                   xml_escape(os.pathsep.join([str(HOME / '.local/bin'), '/opt/homebrew/bin',
                                                               '/usr/local/bin', '/usr/bin', '/bin'])),
                                   xml_escape(str(log)), xml_escape(str(log)))
    if DRY:
        say('  [dry-run] %s' % plist)
        return
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text(xml, encoding='utf-8')
    uid = str(os.getuid())
    subprocess.run(['launchctl', 'bootout', 'gui/%s/%s' % (uid, label)], capture_output=True)
    run(['launchctl', 'bootstrap', 'gui/' + uid, str(plist)])


def _schtasks(name, argv, when) -> None:
    task = 'secondbrain-kit\\' + name
    # python.exe 는 콘솔 프로그램이라 작업 스케줄러가 돌릴 때마다 검은 창이 떴다(이슈 #12). 창 없는 pythonw.exe 로
    # bin/sb_task.py 를 돌리면 작업은 숨은 콘솔에서 돌고 출력은 logs/<잡>.task.log 에 남는다. /TR 은 261자 제한이라 스크립트는 키트 기준 경로로 넘긴다.
    pyw = VPY.with_name('pythonw.exe')
    if DRY or pyw.exists():
        cmd = '"%s" "%s" %s %s' % (pyw, KIT / 'bin' / 'sb_task.py', name, ' '.join(argv))
    else:
        WARNINGS.append('venv 에 pythonw.exe 가 없어 %s 작업을 python.exe 로 등록 — 실행마다 콘솔 창이 뜨고 로그가 남지 않음' % name)
        cmd = '"%s" "%s" %s' % (VPY, KIT / argv[0], ' '.join(argv[1:]))
    if 'interval' in when:
        sched = ['/SC', 'HOURLY', '/MO', str(max(1, when['interval'] // 3600))]
    elif 'weekday' in when:
        sched = ['/SC', 'WEEKLY', '/D', 'SUN', '/ST', '%02d:%02d' % (when['hour'], when['minute'])]
    else:
        sched = ['/SC', 'DAILY', '/ST', '%02d:%02d' % (when['hour'], when['minute'])]
    run(['schtasks', '/Create', '/F', '/TN', task, '/TR', cmd] + sched)
    # schtasks 기본값은 "예약 시각을 놓치면 건너뜀 + 배터리면 시작 안 함"이다. 노트북이 새벽 5시에 꺼져 있거나
    # 잠들어 있으면 야간 배치가 며칠씩 안 돌고 아무도 모른다(실사용에서 3일 연속). 깨어나면 바로 따라잡게 한다.
    ps = ("$t = Get-ScheduledTask -TaskPath '\\secondbrain-kit\\' -TaskName '%s'; "
          "$t.Settings.StartWhenAvailable = $true; $t.Settings.DisallowStartIfOnBatteries = $false; "
          "$t.Settings.StopIfGoingOnBatteries = $false; Set-ScheduledTask -InputObject $t | Out-Null") % name
    try:
        run(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps], check=False, capture=True)
    except (OSError, subprocess.SubprocessError):
        say('  (작업 스케줄러 "놓친 작업 따라잡기" 설정 실패 — 작업 속성에서 직접 켜 주세요: %s)' % task)


def _cron_hint(name, argv, when) -> None:
    say('  (이 OS 는 자동 등록 미지원) 수동 cron: %s %s' % (VPY, ' '.join([str(KIT / argv[0])] + argv[1:])))


# ── 제거 ────────────────────────────────────────────────────────────
# ── 11 볼트 온보딩 ──────────────────────────────────────────────────
def vault_onboarding(args) -> None:
    """적재만 세팅되고 볼트(프로젝트·레이어 구성)가 빈 채로 남지 않게 한다. 기본 볼트를 만들고,
    쌓인 기록이 있으면 분석·구성안까지 만든다. 적용은 하지 않는다 — 사용자가 구성안을 보고 승인해야 한다."""
    say('\n[11] 볼트 온보딩')
    if DRY:
        say('  (dry-run) sb vault init / analyze / plan')
        return
    env = dict(os.environ, SB_HOME=str(SB_HOME))
    if args.no_vault_llm:
        env['SB_VAULT_LLM'] = 'off'
    script = str(KIT / 'bin' / 'sb_vault.py')
    run([str(VPY), script, 'init'], check=False, env=env)
    r = run([str(VPY), script, 'analyze', '--json'], check=False, capture=True, env=env)
    try:
        res = json.loads(r.stdout or '{}')
    except ValueError:
        res = {}
    vol = res.get('data_volume')
    if not vol:
        WARNINGS.append('볼트 분석 실패 — 나중에 `sb vault analyze`로 다시 확인')
        return
    if vol != 'enough':
        say('  기록이 아직 적음(%s) — 기본 볼트로 시작. 기록이 쌓이면 세션 시작 때 `sb vault` 안내가 한 번 뜬다' % vol)
        return
    p = run([str(VPY), script, 'plan'], check=False, capture=True, env=env)
    if p.returncode != 0:
        WARNINGS.append('볼트 구성안 만들기 실패 — `sb vault plan`으로 다시 확인 (%s)' % ((p.stderr or '').strip().splitlines() or [''])[-1][:120])
        return
    say(textwrap.indent((p.stdout or '').strip(), '  '))
    say('  ▶ 위 구성안을 확인한 뒤 적용: 에이전트에게 "볼트 구성안 적용해 줘" 또는 `sb vault apply --plan <위 저장 경로>` (되돌리기 `sb vault rollback`)')


# ── 12 셋업 ─────────────────────────────────────────────────────────
SKILL_NAME = 'secondbrain-setup'


def skill_targets(args=None) -> list:
    """셋업 스킬을 둘 곳 — 그 에이전트 홈이 있을 때만."""
    out = []
    if (HOME / '.claude').is_dir() or which('claude'):
        out.append(HOME / '.claude' / 'skills' / SKILL_NAME)
    if not getattr(args, 'no_codex', False) and ((HOME / '.codex').is_dir() or which('codex')):
        out.append(HOME / '.codex' / 'skills' / SKILL_NAME)
    return out


def link_skills(args=None) -> None:
    """키트의 skills/secondbrain-setup 을 에이전트 스킬 폴더에 심볼릭 링크(윈도우는 복사). 이미 있으면 그대로 둔다."""
    src = KIT / 'skills' / SKILL_NAME
    if not (src / 'SKILL.md').is_file():
        WARNINGS.append('셋업 스킬 원본이 없습니다: %s' % src)
        return
    for dst in skill_targets(args):
        if dst.is_symlink() or dst.exists():
            say('  %s 이미 있음 — 그대로 둠' % dst)
            continue
        if DRY:
            say('  [dry-run] link %s → %s' % (dst, src))
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            if IS_WIN:
                shutil.copytree(str(src), str(dst))
            else:
                dst.symlink_to(src, target_is_directory=True)
            say('  셋업 스킬 %s' % dst)
        except OSError as exc:
            WARNINGS.append('셋업 스킬 연결 실패(%s): %s' % (dst, exc))


def _is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def setup_stage(args) -> None:
    """첫 실행 질문(터미널이고 CI·SB_NO_SETUP 이 없을 때만) → sb setup 단계 실행. 멈춘 단계는 안내만 하고
    설치 결과(rc)는 바꾸지 않는다 — 문턱 미달은 설치 실패가 아니라 다음에 할 일이다."""
    say('\n[12] 셋업')
    if DRY:
        say('  (dry-run) 셋업 스킬 링크 / 첫 실행 질문 / sb setup run')
        return
    link_skills(args)
    if getattr(args, 'no_setup', False):
        say('  질문·단계 실행 건너뜀(--no-setup) — 나중에 `sb setup`')
        return
    os.environ['SB_HOME'] = str(SB_HOME)      # 설치기와 같은 데이터 루트를 본다
    try:
        import sb_setup
        sb_setup.ask_first_run()
        if getattr(args, 'no_vault', False):   # 11단계를 끈 사용자 — 4단계(볼트 구성) 앞에서 멈춘다
            res = sb_setup.run(non_interactive=not _is_tty(), stop_before=4)
        else:
            res = sb_setup.run(non_interactive=not _is_tty())
    except BaseException as exc:  # noqa: BLE001 — 셋업이 무엇으로 끝나든 설치는 끝까지 간다
        if isinstance(exc, KeyboardInterrupt):
            say('  셋업 중단 — 나중에 `sb setup`으로 이어서')
            return
        WARNINGS.append('셋업 실행 실패(%s: %s) — 나중에 `sb setup`으로 다시' % (type(exc).__name__, str(exc)[:160]))
        return
    say(textwrap.indent(sb_setup.render(res), '  '))
    if getattr(args, 'no_vault', False) and not res.get('stopped_at'):
        say('  ▶ --no-vault 라 4단계(볼트 구성) 앞에서 멈췄습니다 — 볼트를 쓰려면 `sb setup`')
        return
    if not res.get('complete'):
        say('  ▶ 셋업이 %s단계에서 멈췄습니다(%s). 위 안내대로 한 뒤 `sb setup` 또는 에이전트에게 "세컨브레인 셋업 이어서 해 줘"'
            % (res.get('stopped_at') or res.get('current_stage'), res.get('verdict') or '-'))


def uninstall() -> None:
    say('제거: 훅·규칙 블록·스케줄·sb 명령 (데이터 ~/.secondbrain, ~/.claude-mem 은 남긴다)')
    for path in (HOME / '.claude' / 'settings.json', HOME / '.codex' / 'hooks.json'):
        cur = read_json(path)
        if cur.get('hooks'):
            cur['hooks'] = _strip_ours(cur['hooks'])
            write_json(path, cur)
    for path in (HOME / '.claude' / 'CLAUDE.md', HOME / '.codex' / 'AGENTS.md'):
        if path.exists():
            t = path.read_text(encoding='utf-8')
            n = re.sub(r'\n*' + re.escape(MARK_BEGIN) + r'.*?' + re.escape(MARK_END) + r'\n?', '\n', t, flags=re.S)
            if n != t and not DRY:
                backup(path)
                path.write_text(n, encoding='utf-8')
    for name in ('koindex', 'nightly', 'consolidate'):
        if DRY:
            say('  [dry-run] 스케줄 제거: %s' % name)
        elif IS_MAC:
            label = 'com.secondbrain-kit.' + name
            subprocess.run(['launchctl', 'bootout', 'gui/%d/%s' % (os.getuid(), label)], capture_output=True)
            p = HOME / 'Library' / 'LaunchAgents' / (label + '.plist')
            if p.exists():
                p.unlink()
        elif IS_WIN:
            subprocess.run(['schtasks', '/Delete', '/F', '/TN', 'secondbrain-kit\\' + name], capture_output=True)
    link = HOME / '.local' / 'bin' / 'sb'
    if link.is_symlink() and Path(os.readlink(link)) == SB_HOME / 'bin' / 'sb' and not DRY:
        link.unlink()
    for dst in (HOME / '.claude' / 'skills' / SKILL_NAME, HOME / '.codex' / 'skills' / SKILL_NAME):
        if dst.is_symlink() and Path(os.readlink(dst)) == KIT / 'skills' / SKILL_NAME and not DRY:
            dst.unlink()   # 우리가 건 링크만 푼다(복사본·사용자 폴더는 남긴다)
    # 설치 때 끈 claude-mem 플러그인의 Codex 훅을 되돌린다
    codex = which('codex')
    if codex and VPY.exists() and not DRY:
        run([str(VPY), str(KIT / 'installer' / 'codex_trust.py'), 'enable', '--plugin', 'claude-mem',
             '--codex', codex], check=False)
    say('claude-mem 플러그인 자체 제거: claude plugin uninstall claude-mem@thedotmack / codex plugin remove claude-mem@claude-mem-local')
    # 고정 도구는 claude-mem 워커가 쓰므로 남긴다 — claude-mem 까지 지울 때만 함께 지운다
    say('chroma-mcp 고정 도구 제거(claude-mem 을 지운 뒤): uv tool uninstall chroma-mcp')


def main() -> None:
    global DRY
    ap = argparse.ArgumentParser(description='secondbrain-kit installer')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--uninstall', action='store_true')
    ap.add_argument('--doctor', action='store_true')
    ap.add_argument('--no-embed', action='store_true', help='Ollama 한국어 임베딩 생략')
    ap.add_argument('--no-rerank', action='store_true', help='재순위 패키지·모델 준비·측정(2b단계) 생략')
    ap.add_argument('--no-codex', action='store_true')
    ap.add_argument('--no-schedule', action='store_true')
    ap.add_argument('--with-consolidate', action='store_true', help='주간 LLM 통합 요약 스케줄 추가')
    ap.add_argument('--provider', default='claude', choices=('claude', 'gemini', 'openrouter'))
    ap.add_argument('--lang', default='ko', choices=('ko', 'en'))
    ap.add_argument('--force-settings', action='store_true')
    ap.add_argument('--reinstall-claude-mem', action='store_true')
    ap.add_argument('--no-vault', action='store_true', help='볼트 온보딩(11단계) 생략')
    ap.add_argument('--no-vault-llm', action='store_true', help='볼트 분석에서 LLM 이름 다듬기를 쓰지 않음')
    ap.add_argument('--no-setup', action='store_true', help='셋업(12단계)의 첫 실행 질문·sb setup 실행 생략(스킬 링크는 함)')
    args = ap.parse_args()
    DRY = args.dry_run
    if args.doctor:
        sys.path.insert(0, str(KIT / 'installer'))
        import doctor
        sys.exit(doctor.main())
    if args.uninstall:
        uninstall()
        return
    say('secondbrain-kit 설치 — %s %s, SB_HOME=%s' % (platform.system(), platform.machine(), SB_HOME))
    tools = check_prereqs(args)
    setup_venv(tools)
    setup_rerank(args, tools)
    install_claude_mem(args, tools)
    pin_chroma_mcp(tools)
    setup_embedding(args, tools)
    merge_claude_mem_settings(args)
    if tools.get('claude'):
        claude_hooks(args)
    codex_setup(args, tools)
    rules(args, tools)
    sb_launcher()
    schedule(args)
    if not args.no_vault:
        vault_onboarding(args)
    setup_stage(args)
    if WARNINGS:
        say('\n완료(경고 %d건) — 아래를 처리한 뒤 --doctor 로 확인하세요:' % len(WARNINGS))
        for w in WARNINGS:
            say('  ⚠ ' + w)
    else:
        say('\n완료. 확인: python "%s" --doctor  (새 세션을 열면 재개 브리핑이 뜹니다)' % (KIT / 'installer' / 'install.py'))


if __name__ == '__main__':
    main()
