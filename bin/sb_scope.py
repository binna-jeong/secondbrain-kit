#!/usr/bin/env python3
"""scope_id 해석기 — 세컨브레인 전 층(loops·session_context·sb_memory·state)이 공유하는 단일 프로젝트 귀속 규칙.

우선순위 (memory-layer-refactor M2, 2026-09-16):
  1. realpath(cwd) 가 project_aliases.json 의 별칭/경로에 매칭되면 그 프로젝트 키
  2. git remote origin URL 이 있으면 정규화한 URL (동명 폴더·클론 위치 무관)
  3. 그 외에는 realpath 자체

절대 basename 으로 매칭하지 않는다 — /a/shared 와 /b/shared 는 다른 scope 다.

project_aliases.json 형식:
  { "<project_key>": ["<별칭 또는 절대경로>", ...], ... }
  값이 절대경로('/', '~', Windows 'C:\\...')면 경로(realpath 비교), 아니면 폴더 basename 별칭
  (단, 경로 항목이 하나도 없는 프로젝트에만 적용). Windows 에서는 경로 비교가 대소문자를 구분하지 않는다.
  기본 위치: $SB_HOME/config/project_aliases.json (SB_PROJECT_ALIASES 로 변경).

사용:
  sb_scope.py [<cwd>]          → scope_id 한 줄 출력
  sb_scope.py --json [<cwd>]   → {"scope_id":..., "method":..., "realpath":...}
"""
import json
import os
import re
import subprocess
import sys
import unicodedata
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sb_config  # noqa: E402

GLOBAL_SCOPE = 'global'


def aliases_path() -> str:
    return os.path.expanduser(os.environ.get('SB_PROJECT_ALIASES') or
                              sb_config.sb_path('config', 'project_aliases.json'))


def _load_aliases(path: Optional[str] = None) -> Dict[str, List[str]]:
    p = path or aliases_path()
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding='utf-8') as source:
            data = json.load(source)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):   # [], null, 문자열 등 — 파싱 오류와 같게 빈 별칭으로 본다(M3 Pro 리뷰 P2-2)
        return {}
    return {k: (v if isinstance(v, list) else [v]) for k, v in data.items() if isinstance(k, str)}


def is_path_entry(entry) -> bool:
    """별칭 항목이 경로인가(이름 별칭이 아니라)."""
    return isinstance(entry, str) and sb_config.is_abs_like(entry)


def _norm_path(p: str) -> str:
    """비교용 경로 — realpath + normcase(Windows 는 대소문자·구분자 무시, POSIX 는 그대로)."""
    return os.path.normcase(os.path.realpath(os.path.expanduser(p)))


def path_within(child: str, root: str) -> bool:
    """child 가 root 와 같거나 그 하위인가 — 둘 다 _norm_path 를 거친 값이어야 한다."""
    if child == root:
        return True
    base = root if root.endswith(os.sep) else root + os.sep
    return child.startswith(base)


def _nfc(s: str) -> str:
    """맥 파일시스템의 NFD 한글과 입력의 NFC 한글을 같은 이름으로 본다(M3 Pro 리뷰 P2-1)."""
    return unicodedata.normalize('NFC', s)


def _name_key(s: str) -> str:
    """이름 비교 공통 규칙: NFC, 소문자, '_'→'-', '-' 옆 공백은 없애고 나머지 공백 연속은 '-'.
    'my app'·'My_App'·'my - app' 은 'my-app' 으로 같고 'myapp' 과는 다르다."""
    t = _nfc(s).strip().lower().replace('_', '-')
    t = re.sub(r'\s*-\s*', '-', t)
    return '-'.join(t.split())


def _norm_name(s: str) -> str:
    """미결·상태·별칭 이름 비교 키 — project_key 의 이름 규칙(_name_key)과 같다(M3 Pro 리뷰 P1-6).
    끄기: SB_SCOPE_NAME_LEGACY=1 (예전처럼 공백을 모두 없앤다 — 'my app' == 'myapp')."""
    if os.environ.get('SB_SCOPE_NAME_LEGACY') == '1':
        return ''.join(_nfc(s).lower().replace('_', '-').split())
    return _name_key(s)


# ── claude-mem project 꼬리표 비교 키(M3-T2, 2026-11-16) ────────────────────────────────
# claude-mem 꼬리표는 세션 cwd 의 폴더 이름(가끔 경로형)이다. 홈 폴더가 '<u>'·'/Users/<u>'·'~' 로 갈라지고
# 같은 폴더가 대소문자·'_'/'-' 차이로 갈라져 같은 프로젝트 기록이 '다른 프로젝트'로 취급됐다.
# 훅(refine)과 recalld(같은 프로젝트 몫·project 질의)가 이 함수 하나로 비교한다. 끄기: SB_SCOPE_NORM=0.
# 홈으로 묶는 것은 이 PC 현재 사용자의 홈뿐이다. 다른 PC 의 내 홈 이름은 SB_HOME_ALIASES(쉼표 구분 이름)에 적는다.
PROJECT_HOME_KEY = '~'
_HOME_ROOTS = ('/users', '/home', 'c:/users')
_HOME_CACHE: Dict[Tuple[str, str, str], Tuple[frozenset, frozenset]] = {}


def scope_norm_on() -> bool:
    return os.environ.get('SB_SCOPE_NORM', '1') != '0'


def slash_key(p: str) -> str:
    """비교용 경로 문자열 — 구분자 '/' 통일, 끝 구분자 제거, 소문자(맥·윈도우 기본 파일시스템은 대소문자 무시)."""
    s = re.sub(r'/+', '/', _nfc(p).replace('\\', '/'))
    return (s.rstrip('/') or '/').lower()


def tag_base(p: str) -> str:
    """claude-mem 규칙의 폴더 이름 — 윈도우 '\\' 구분자도 자른다."""
    parts = [x for x in re.split(r'[\\/]+', p.strip()) if x]
    return parts[-1] if parts else ''


def is_pathlike_tag(s: str) -> bool:
    return s.startswith(('/', '~', '\\')) or bool(re.match(r'^[A-Za-z]:[\\/]', s))


def home_forms() -> Tuple[frozenset, frozenset]:
    """현재 사용자의 홈 경로(비교용)와 홈 꼬리표 이름(홈 폴더 이름 + SB_HOME_ALIASES). 환경이 같으면 캐시한다."""
    home = os.path.expanduser('~')
    ck = (home, os.environ.get('SB_HOME_ALIASES', ''), os.name)
    hit = _HOME_CACHE.get(ck)
    if hit:
        return hit
    paths = {slash_key(home)}
    try:
        paths.add(slash_key(os.path.realpath(home)))
    except (OSError, ValueError):
        pass
    names = {slash_key(home).rsplit('/', 1)[-1]}
    names |= {_nfc(x).strip().lower() for x in ck[1].split(',') if x.strip()}
    names.discard('')
    names.discard('/')
    out = (frozenset(paths), frozenset(names))
    if len(_HOME_CACHE) > 32:
        _HOME_CACHE.clear()
    _HOME_CACHE[ck] = out
    return out


def _tag_name_key(s: str) -> str:
    # 대소문자·'_'/'-' 차이만 없앤다. 공백은 '-' 로 바꿔 'my app' 과 'myapp' 을 합치지 않는다(_norm_name 과 같은 규칙)
    return _name_key(s)


def project_key(name) -> str:
    """claude-mem project 꼬리표 비교 키. 현재 사용자 홈 표기('~'·'/Users/<u>'·'<u>'·'C:\\Users\\<u>')는 '~',
    경로형 꼬리표는 그 폴더 이름(claude-mem 규칙), 이름은 대소문자·'_'/'-' 차이를 없앤다.
    경로형 꼬리표의 폴더 이름이 사용자명과 같아도 홈으로 보지 않는다(홈 경로 자체일 때만)."""
    s = str(name or '').strip()
    if not s:
        return ''
    if not scope_norm_on():
        return s
    s = _nfc(s)
    home_paths, home_names = home_forms()
    if is_pathlike_tag(s):
        p = slash_key(os.path.expanduser(s) if s.startswith('~') else s)
        parent, _, last = p.rpartition('/')
        # 이 PC 의 홈, 또는 다른 PC 의 같은 사용자 홈(/Users·/home·C:/Users 바로 아래 + 홈 이름)만 홈이다.
        # 다른 사용자의 홈·/home/<공유폴더>·/Users/Shared 는 그냥 폴더 이름이다.
        if p in home_paths or (parent in _HOME_ROOTS and last in home_names):
            return PROJECT_HOME_KEY
        base = tag_base(s)
        return _tag_name_key(base) if base and base != '~' else ''
    if s.lower() in home_names:
        return PROJECT_HOME_KEY
    return _tag_name_key(s)


def _git_remote(realpath: str) -> Optional[str]:
    try:
        r = subprocess.run([sb_config.git_exe(), '-C', realpath, 'config', '--get', 'remote.origin.url'],
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    url = r.stdout.strip()
    if r.returncode != 0 or not url:
        return None
    return normalize_git_url(url)


def normalize_git_url(url: str) -> str:
    """git@host:org/repo.git · https://host/org/repo.git · ssh://git@host/org/repo → host/org/repo"""
    u = url.strip()
    u = re.sub(r'^[a-z+]+://', '', u)          # scheme
    u = re.sub(r'^[^@/]+@', '', u)             # user@
    u = u.replace(':', '/', 1) if re.match(r'^[^/]+:[^/]', u) else u
    u = re.sub(r'\.git/?$', '', u)
    return u.lower().rstrip('/')


def resolve_scope_id(cwd: Optional[str] = None, aliases: Optional[Dict[str, List[str]]] = None,
                     use_git: bool = True) -> Tuple[str, str, str]:
    """returns (scope_id, method, realpath). method ∈ alias-path | alias-name | git | realpath"""
    real = os.path.realpath(cwd or os.getcwd())
    real_cmp = os.path.normcase(real)
    table = _load_aliases() if aliases is None else aliases
    # 1) 경로 별칭 (가장 긴 prefix 우선 — 하위 폴더는 상위 프로젝트에 귀속)
    best: Tuple[int, Optional[str]] = (-1, None)
    name_only: Dict[str, List[str]] = {}
    for key, entries in table.items():
        paths = [_norm_path(e) for e in entries if is_path_entry(e)]
        names = [e for e in entries if isinstance(e, str) and not is_path_entry(e)]
        for p in paths:
            if path_within(real_cmp, p):
                if len(p) > best[0]:
                    best = (len(p), key)
        if not paths and names:
            name_only[key] = names
    if best[1]:
        return best[1], 'alias-path', real
    # 1b) 이름 별칭 — 경로 항목이 전혀 없는 레거시 프로젝트에만 (동명 충돌 시 미적용)
    base = _norm_name(os.path.basename(real))
    hits = [k for k, names in name_only.items() if base in {_norm_name(n) for n in names}]
    if len(hits) == 1:
        return hits[0], 'alias-name', real
    # 2) git remote
    if use_git:
        remote = _git_remote(real)
        if remote:
            return remote, 'git', real
    # 3) realpath
    return real, 'realpath', real


ROOT_MARKERS = ('.git', 'CLAUDE.md', 'AGENTS.md')


def memory_project(cwd: Optional[str] = None, aliases: Optional[Dict[str, List[str]]] = None) -> str:
    """claude-mem project 이름(폴더 이름 이름공간)을 워크스페이스 루트 기준으로 정한다.
    하위 폴더(예: <ws>/dash)에서 연 세션도 루트 이름으로 회수하게 — 폴더 이름만 쓰면 하위 폴더 세션은
    그 이름의 기록이 거의 없어 회수가 비었다(2026-11-15 점검: 하위폴더 주입률 9% vs 루트 64%).
    순서: 경로 별칭 키 → cwd에서 위로 올라가며 처음 만나는 루트 표식(.git·CLAUDE.md·AGENTS.md) 폴더 이름(홈 폴더 제외) → cwd 이름."""
    real = os.path.realpath(cwd or os.getcwd())
    real_cmp = os.path.normcase(real)
    table = _load_aliases() if aliases is None else aliases
    best: Tuple[int, Optional[str]] = (-1, None)
    for key, entries in table.items():
        for e in entries:
            if is_path_entry(e):
                p = _norm_path(e)
                if path_within(real_cmp, p) and len(p) > best[0]:
                    best = (len(p), key)
    if best[1]:
        return best[1]
    home = os.path.normcase(os.path.realpath(os.path.expanduser('~')))
    cur = real
    while True:
        cur_cmp = os.path.normcase(cur)
        if cur_cmp == home:
            break
        if any(os.path.exists(os.path.join(cur, m)) for m in ROOT_MARKERS):
            return os.path.basename(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.basename(os.path.normpath(real))


def require_scope(scope_id: Optional[str]) -> str:
    """쓰기 경로용: scope_id 가 비었으면 거부. 'global' 은 명시적 전역 의사표시로 허용."""
    if not scope_id or not str(scope_id).strip():
        raise ValueError('scope_id required (pass an explicit scope_id or "global"); omission is an error')
    return str(scope_id).strip()


def loop_matches_scope(loop_project: Optional[str], scope_id: str) -> bool:
    """미결의 project 값이 현재 scope 에 속하는가.

    허용: 정확 일치, 또는 표기 정규화(NFC·대소문자·'_'↔'-'·공백→'-', _norm_name) 후 일치.
    금지: basename 폴백 — project 이름이 폴더 이름과 우연히 같다는 이유로 붙이지 않는다.
    레거시 이름 project 는 project_aliases.json 에 경로를 등록해 resolve_scope_id 가 그 키를
    돌려주게 만들어서 연결한다.
    """
    if not loop_project or not scope_id:
        return False
    return _norm_name(str(loop_project)) == _norm_name(str(scope_id))


def main(argv: List[str]) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows 파이프(cp949 등)에서도 한글·이모지 출력
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    as_json = '--json' in argv
    args = [a for a in argv if a != '--json']
    scope_id, method, real = resolve_scope_id(args[0] if args else None)
    if as_json:
        print(json.dumps({'scope_id': scope_id, 'method': method, 'realpath': real}, ensure_ascii=False))
    else:
        print(scope_id)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
