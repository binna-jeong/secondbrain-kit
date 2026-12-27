"""Provenance-aware claude-mem saves using only the Python standard library."""

import hashlib
import json
import os
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple

import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sb_config  # noqa: E402
from sb_scope import require_scope, resolve_scope_id  # noqa: E402  (M2: 단일 scope 해석기)

LANDING_WAIT = 5   # 마지막 시도까지 답이 없을 때 DB 에 들어오는지 더 지켜보는 시간(초)
PROVENANCE_KINDS = ('manual', 'wrap-backfill', 'consolidation', 'automemory-sync', 'import')


def current_scope_id(cwd: Optional[str] = None) -> str:
    """호출자가 project 를 모를 때 쓰는 단일 해석 경로 — 폴더 이름 매칭 없음."""
    return resolve_scope_id(cwd)[0]


def build_provenance(source: str, kind: str, origin: str, created_by: str,
                     sid: Optional[str] = None, source_ids: Optional[List[Any]] = None,
                     content_hash: Optional[str] = None, verification: str = 'unreviewed',
                     extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if kind not in PROVENANCE_KINDS:
        raise ValueError('invalid provenance kind: ' + kind)
    prov = {'source': source, 'kind': kind, 'origin': origin,
            'created_by': created_by, 'sid': sid, 'source_ids': source_ids,
            'content_hash': content_hash, 'verification': verification,
            'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'schema': 'sb-prov-1'}
    if extra is not None:
        prov['extra'] = extra
    return prov


def content_hash(text: str, title: str = '') -> str:
    """Hash an unambiguous UTF-8 JSON pair, without normalizing content."""
    data = json.dumps([text, title], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(data.encode('utf-8')).hexdigest()[:16]


def dedup_key(prov: Dict[str, Any], text: str, title: str) -> str:
    return '{}:{}'.format(prov['source'], prov.get('sid') or content_hash(text, title))


def find_saved_id(key: str, db_path: str = None) -> Optional[int]:
    target = Path(db_path or os.environ.get('SB_CLAUDE_MEM_DB') or
                  sb_config.claude_mem_db()).expanduser().resolve()
    if not target.exists():
        return None
    with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute(
            "SELECT id FROM observations WHERE json_extract(metadata,'$.dedup_key') = ? LIMIT 1",
            (key,)).fetchone()
    return row[0] if row else None


def already_saved(key: str, db_path: str = None) -> bool:
    return find_saved_id(key, db_path) is not None


def journal(event: Dict[str, Any], path: str = None) -> None:
    target = Path(path or os.environ.get('SB_MEM_JOURNAL') or
                  sb_config.sb_path('logs', 'memory_journal.jsonl')).expanduser()
    line = json.dumps({'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                       **event}, ensure_ascii=False, allow_nan=False) + '\n'
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('a', encoding='utf-8') as stream:
        stream.write(line)


def _http_post(url: str, payload: Dict[str, Any], timeout: int) -> Tuple[int, str]:
    request = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(sb_config.local(request), timeout=timeout) as response:
            return response.status, response.read().decode('utf-8')
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read().decode('utf-8', errors='replace')


_post = _http_post


def _worker_unreachable(exc: BaseException) -> bool:
    reason = getattr(exc, 'reason', exc)
    if isinstance(reason, (ConnectionRefusedError, ConnectionResetError, TimeoutError)):
        return True
    return getattr(reason, 'errno', None) in (111, 10061, 10060) or getattr(reason, 'winerror', None) in (10061, 10060)


def _no_answer(exc: BaseException) -> bool:
    """요청은 닿았을 수 있는데 답만 못 받았는가(시간 초과·중간에 끊김). 연결을 거절당한 것은 아니다."""
    reason = getattr(exc, 'reason', exc)
    return isinstance(reason, (TimeoutError, socket.timeout, ConnectionResetError, ConnectionAbortedError, HTTPException))


def _landed(key: str, db_path: Optional[str]) -> Optional[int]:
    """답을 못 받은 저장이 DB 에 들어가 있으면 그 관측 id."""
    try:
        return find_saved_id(key, db_path)
    except sqlite3.Error:
        return None


_MASKER = []


def _pii_masker():
    """선택형 개인정보 마스킹 — SB_PII_MASK(경로) 또는 $SB_HOME/local/pii_mask.py 에 mask(str)->str 이 있으면 쓴다.
    사람 이름 사전 등은 PC마다 다르므로 키트에는 두지 않고, 있으면 연결만 한다. SB_PII_MASK=0 이면 끈다."""
    if _MASKER:
        return _MASKER[0]
    fn = None
    path = os.environ.get('SB_PII_MASK') or sb_config.sb_path('local', 'pii_mask.py')
    if path != '0' and os.path.isfile(path):
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location('sb_local_pii_mask', path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            fn = getattr(mod, 'mask', None)
        except Exception:  # noqa: BLE001 — 마스킹 모듈 오류로 저장이 막히면 안 된다
            fn = None
    _MASKER.append(fn)
    return fn


def is_excluded_project(project: str) -> bool:
    """claude-mem 설정 CLAUDE_MEM_EXCLUDED_PROJECTS 의 이름 항목 + automemory_exclude.txt. 경로·glob 항목은 마지막 이름으로 비교."""
    if os.environ.get('SB_SAVE_ALLOW_EXCLUDED') == '1' or not project:
        return False
    names = set()
    raw = str(sb_config.claude_mem_settings().get('CLAUDE_MEM_EXCLUDED_PROJECTS') or '')
    for item in raw.split(','):
        item = item.strip().replace('\\', '/').rstrip('*').rstrip('/')
        if item:
            names.add(item.rsplit('/', 1)[-1].lower())
    try:
        with open(sb_config.sb_path('config', 'automemory_exclude.txt'), encoding='utf-8') as f:
            for line in f.read().splitlines():
                line = line.strip().lower()
                if line and not line.startswith('#'):
                    names.add(line)
                    if line.startswith('workspace-'):
                        names.add(line[len('workspace-'):])
    except OSError:
        pass
    names.discard('memories')   # ~/.codex/memories 경로 항목의 꼬리 — 프로젝트 이름이 아니다
    return project.lower() in names


def save_memory(text: str, title: str, project: str, prov: Dict[str, Any],
                base_url: str = None, db_path: str = None, retries: int = 2) -> int:
    if not text.strip() or not title.strip():
        raise ValueError('text and title must be nonempty')
    if type(retries) is not int or retries < 0:
        raise ValueError('retries must be a nonnegative integer')
    # M2 격리 규약: scope_id(project) 또는 명시적 'global' 없는 쓰기는 거부 — 생략은 에러다.
    project = require_scope(project)
    if is_excluded_project(project):
        # claude-mem 수집 제외 프로젝트(개인 폴더 등)를 sb save·동기화가 우회해 저장하던 구멍
        journal({'dedup_key': '', 'project': project, 'event': 'excluded'})
        raise RuntimeError('project %r is excluded from memory capture (CLAUDE_MEM_EXCLUDED_PROJECTS / '
                           'automemory_exclude.txt); set SB_SAVE_ALLOW_EXCLUDED=1 to override' % project)
    key = dedup_key(prov, text, title)
    event = {'dedup_key': key, 'project': project}
    if already_saved(key, db_path):
        journal({**event, 'event': 'skipped'})
        return -1
    masker = _pii_masker()
    if masker is not None:   # 모든 저장 경로(sb save·automemory 동기화·통합)에서 개인정보를 가린다
        text, title = masker(text), masker(title)
    payload = {'text': text, 'title': title, 'project': project,
               'metadata': {**prov, 'dedup_key': key}}
    # SB_MEM_BASE_URL 이 있으면 worker_base_url() 이 그대로 돌려준다(env 우선).
    url = (base_url or sb_config.worker_base_url()).rstrip('/') + '/api/memory/save'
    for attempt in range(retries + 1):
        try:
            status, body = _post(url, payload, 10)
            result = json.loads(body)
            if (status != 200 or not isinstance(result, dict) or
                    result.get('success') is not True or type(result.get('id')) is not int):
                raise ValueError('invalid memory-save response (HTTP {})'.format(status))
        except (OSError, HTTPException, ValueError) as exc:
            # 바쁜 워커는 10초를 넘겨 저장하기도 한다. 답만 못 받고 '실패'로 알리던 것(2026-09-27: 실패로 알린 2초 뒤에 저장됨)을 DB 로 확인한다
            lost = _no_answer(exc)
            saved = _landed(key, db_path) if lost else None
            for _ in range(LANDING_WAIT if lost and attempt == retries > 0 else 0):   # retries=0 은 기다리지 않는다는 뜻이다
                if saved:
                    break
                time.sleep(1)
                saved = _landed(key, db_path)
            if saved:
                journal({**event, 'event': 'saved', 'id': saved, 'attempts': attempt + 1, 'confirmed': 'db'})
                return saved
            if attempt == 0 and base_url is None and _worker_unreachable(exc):
                # 워커가 꺼져 있으면(연결 거부) 띄우고 다시 시도한다 — 9/28~10/2 동기화 실패 재발 방지
                try:
                    import sb_health
                    journal({**event, 'event': 'worker_autostart', 'ok': sb_health.ensure_worker()})
                except Exception:  # noqa: BLE001
                    pass
            if attempt == retries:
                journal({**event, 'event': 'failed', 'attempts': attempt + 1,
                         'error': str(exc)})
                raise RuntimeError('memory save failed after {} attempts{}'.format(
                    attempt + 1, ' (worker did not answer; it may still store this — running the same save again is safe)' if lost else '')) from exc
            time.sleep(0.5 * (2 ** attempt))
        else:
            journal({**event, 'event': 'saved', 'id': result['id'], 'attempts': attempt + 1})
            return result['id']
    raise RuntimeError('unreachable retry state')


# ---------------------------------------------------------------------------
# L2 현재 상태 층 (2026-09-16 memory-layer-refactor M4 파일럿)
#
# claude-mem `observations`(L0 이력)는 건드리지 않는다. 세컨브레인이 소유하는 별도 SQLite 에
# "지금 참인 것"을 scope_id + fact_key 단위의 버전 체인으로 둔다. head 는 항상 1건, 구 버전은 이력.
#  - memory_kind 는 내용 분류(fact/entry_card 등). provenance `kind`(생성 경로)와 분리한다.
#  - observed_at 은 nullable — 모르면 null 로 둔다(created_at/recorded_at 로 채우지 않는다).
#  - 교체는 같은 scope_id + fact_key 의 head 만. 다른 대상의 head 를 닫으려는 호출은 거부.
#  - 쓰기 허용 scope: SB_STATE_PILOT_SCOPES(쉼표 목록)로 제한할 수 있다. 미설정·빈 값·'*' = 전 scope 허용.
#    조회는 제한 없음.
#  - dedup 키 = scope_id + source + write_id (세션 sid 를 여러 건에 재사용하지 않는다).
# ---------------------------------------------------------------------------

STATE_MEMORY_KINDS = ('fact', 'entry_card', 'decision')
_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_kind TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    fact_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    is_head INTEGER NOT NULL DEFAULT 1,
    observation_ref TEXT,
    observed_at TEXT,
    recorded_at TEXT NOT NULL,
    body TEXT NOT NULL,
    source TEXT NOT NULL,
    write_id TEXT NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    superseded_by INTEGER,
    UNIQUE(scope_id, fact_key, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS state_head_idx ON state(scope_id, fact_key) WHERE is_head = 1;
CREATE INDEX IF NOT EXISTS state_scope_idx ON state(scope_id, memory_kind, is_head);
"""


def state_db_path(db_path: str = None) -> Path:
    return Path(db_path or os.environ.get('SB_STATE_DB') or sb_config.sb_path('state.db')).expanduser()


def state_pilot_scopes() -> Tuple[str, ...]:
    """명시적으로 제한된 scope 목록. 빈 튜플 = 제한 없음(전 scope 허용). '*' 가 들어 있어도 전 scope 허용."""
    raw = os.environ.get('SB_STATE_PILOT_SCOPES') or ''
    return tuple(s.strip() for s in raw.split(',') if s.strip())


def state_scope_allowed(scope_id: str) -> bool:
    scopes = state_pilot_scopes()
    return not scopes or '*' in scopes or scope_id in scopes


def state_connect(db_path: str = None) -> sqlite3.Connection:
    target = state_db_path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(target), isolation_level=None)  # 명시적 BEGIN/COMMIT 로 원자성 제어
    db.row_factory = sqlite3.Row
    db.executescript(_STATE_SCHEMA)
    return db


def state_dedup_key(scope_id: str, source: str, write_id: str) -> str:
    if not (source and source.strip()) or not (write_id and write_id.strip()):
        raise ValueError('source and write_id must be nonempty (do not reuse a session sid across writes)')
    return '{}:{}:{}'.format(scope_id, source.strip(), write_id.strip())


def state_put(scope_id: str, fact_key: str, body: str, memory_kind: str, source: str, write_id: str,
              observation_ref: Optional[str] = None, observed_at: Optional[str] = None,
              expected_version: Optional[int] = None, db_path: str = None) -> Dict[str, Any]:
    """새 버전을 head 로 세우고 직전 head 를 같은 트랜잭션에서 내린다.

    반환: {'id', 'version', 'superseded': 이전 head id 또는 None, 'skipped': dedup 생략 여부}
    거부: scope 없음 / 파일럿 밖 scope / 빈 fact_key·body / 잘못된 memory_kind /
          expected_version 불일치(낙관적 잠금).
    """
    scope_id = require_scope(scope_id)
    if not state_scope_allowed(scope_id):
        raise ValueError('state layer pilot: scope {!r} not in SB_STATE_PILOT_SCOPES {}'.format(
            scope_id, state_pilot_scopes()))
    if memory_kind not in STATE_MEMORY_KINDS:
        raise ValueError('invalid memory_kind: {!r} (allowed: {})'.format(memory_kind, STATE_MEMORY_KINDS))
    if not (fact_key and fact_key.strip()) or not (body and body.strip()):
        raise ValueError('fact_key and body must be nonempty')
    fact_key = fact_key.strip()
    key = state_dedup_key(scope_id, source, write_id)
    recorded_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    with closing(state_connect(db_path)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            if db.execute('SELECT 1 FROM state WHERE dedup_key = ?', (key,)).fetchone():
                db.execute('ROLLBACK')
                return {'id': -1, 'version': None, 'superseded': None, 'skipped': True}
            head = db.execute('SELECT id, version FROM state WHERE scope_id = ? AND fact_key = ? AND is_head = 1',
                              (scope_id, fact_key)).fetchone()
            current_version = head['version'] if head else 0
            if expected_version is not None and expected_version != current_version:
                raise ValueError('version conflict for {}/{}: head is v{}, expected v{}'.format(
                    scope_id, fact_key, current_version, expected_version))
            if head:
                # 같은 scope_id + fact_key 의 head 만 내린다 — WHERE 절이 그 보증이다.
                # (head 유일 partial index 때문에 새 head insert 보다 먼저 내려야 한다; 같은 트랜잭션이라 원자적)
                changed = db.execute(
                    'UPDATE state SET is_head = 0 WHERE id = ? AND scope_id = ? AND fact_key = ? AND is_head = 1',
                    (head['id'], scope_id, fact_key)).rowcount
                if changed != 1:
                    raise ValueError('refused: previous head {} does not belong to {}/{}'.format(
                        head['id'], scope_id, fact_key))
            cur = db.execute(
                'INSERT INTO state(memory_kind, scope_id, fact_key, version, is_head, observation_ref, observed_at, '
                'recorded_at, body, source, write_id, dedup_key) VALUES (?,?,?,?,1,?,?,?,?,?,?,?)',
                (memory_kind, scope_id, fact_key, current_version + 1, observation_ref, observed_at,
                 recorded_at, body, source.strip(), write_id.strip(), key))
            new_id = cur.lastrowid
            if head:
                db.execute('UPDATE state SET superseded_by = ? WHERE id = ?', (new_id, head['id']))
            db.execute('COMMIT')
        except Exception:
            db.execute('ROLLBACK')
            raise
    return {'id': new_id, 'version': current_version + 1, 'superseded': head['id'] if head else None,
            'skipped': False}


def _rows(cursor) -> List[Dict[str, Any]]:
    return [dict(r) for r in cursor.fetchall()]


def state_head(scope_id: str, fact_key: Optional[str] = None, memory_kind: Optional[str] = None,
               db_path: str = None) -> List[Dict[str, Any]]:
    """현재 참인 것만(head). 다른 scope 의 head 는 돌려주지 않는다."""
    scope_id = require_scope(scope_id)
    sql, args = 'SELECT * FROM state WHERE is_head = 1 AND scope_id = ?', [scope_id]
    if fact_key:
        sql += ' AND fact_key = ?'; args.append(fact_key)
    if memory_kind:
        sql += ' AND memory_kind = ?'; args.append(memory_kind)
    sql += ' ORDER BY fact_key'
    with closing(state_connect(db_path)) as db:
        return _rows(db.execute(sql, args))


def state_history(scope_id: str, fact_key: str, db_path: str = None) -> List[Dict[str, Any]]:
    """전 버전(교체 체인 포함), 오래된 것부터."""
    scope_id = require_scope(scope_id)
    with closing(state_connect(db_path)) as db:
        return _rows(db.execute('SELECT * FROM state WHERE scope_id = ? AND fact_key = ? ORDER BY version',
                                (scope_id, fact_key)))
