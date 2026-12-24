#!/usr/bin/env python3
"""claude-mem 17+ 내장 벡터(claude-mem.db 의 search_vectors) 읽기 — 읽기 전용.

claude-mem 은 17 부터 Chroma·외부 임베딩(Ollama)을 쓰지 않고, 워커가 직접 만든 벡터를 SQLite 에 넣는다
(2026-12-15 자동 업데이트 뒤 ~/.claude-mem/chroma 는 더 이상 갱신되지 않았다). 옛 Chroma 만 보면 그 뒤 기록은
뜻으로 찾을 수 없고 sb health 는 '벡터 미반영'을 계속 센다.

벡터: int8[dims] × scale(길이 1로 정규화됨). 질의도 워커와 같은 모델 파일·규칙(CLS, 최대 512토큰, 접두어 없음)으로 만든다.
모델 규칙은 claude-mem 17.20.1 scripts/embedding-host.cjs 에서 확인했다. 모르는 모델이면 쓰지 않는다(다른 공간의 벡터 비교 방지)."""
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sb_config  # noqa: E402

# search_vectors.model 앞부분 → (모델 폴더 이름, 최대 토큰)
MODELS = {'granite-embedding-97m-multilingual-r2': ('granite-embedding-97m-multilingual-r2-ONNX', 512)}
REFRESH_SEC = float(os.environ.get('SB_NATIVE_VECTOR_REFRESH', '60'))


def _ro(path) -> sqlite3.Connection:
    return sqlite3.connect('file:{}?mode=ro'.format(Path(path).as_posix()), uri=True, timeout=5)


def _db() -> Path:
    return Path(os.environ.get('SB_CLAUDE_MEM_DB') or sb_config.claude_mem_db())


def current_model(db: sqlite3.Connection) -> Optional[str]:
    """가장 최근에 쓰인 벡터의 모델. 표가 없거나 비었으면 None."""
    try:
        row = db.execute("SELECT model FROM search_vectors WHERE doc_kind='observation' "
                         "ORDER BY doc_id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError as e:
        if 'no such table' in str(e):
            return None
        raise
    return row[0] if row else None


def active(db_path=None) -> bool:
    """이 PC 의 claude-mem 이 내장 벡터를 쓰는가. SB_CHROMA_PATH 로 옛 저장소를 지정하면 그쪽을 존중한다."""
    if os.environ.get('SB_CHROMA_PATH') or os.environ.get('SB_NATIVE_VECTORS') == '0':
        return False
    path = Path(db_path or _db())
    if not path.is_file():
        return False
    for wait in (0.5, 1, None):   # 잠깐 못 읽은 것을 '내장 벡터 없음'으로 보면 서버가 재시작 전까지 옛 Chroma 를 쓴다
        try:
            with closing(_ro(path)) as db:
                return current_model(db) is not None
        except sqlite3.Error as exc:
            if wait is None:
                sys.stderr.write('sb_native_vectors: cannot read {}: {}\n'.format(path.name, exc))
                return False
            time.sleep(wait)


def missing(db: sqlite3.Connection) -> Tuple[int, int]:
    """(현재 모델의 벡터가 없는 관측 수, 벡터가 있는 가장 큰 관측 번호)."""
    model = current_model(db)
    n = db.execute("SELECT count(*) FROM observations o WHERE NOT EXISTS (SELECT 1 FROM search_vectors v "
                   "WHERE v.doc_kind='observation' AND v.doc_id=o.id AND v.model=?)", (model,)).fetchone()[0]
    top = db.execute("SELECT max(doc_id) FROM search_vectors WHERE doc_kind='observation' AND model=?", (model,)).fetchone()[0]
    return n, top or 0


class Embedder:
    def __init__(self, model: str):
        name = model.split(':')[0]
        if name not in MODELS:
            raise RuntimeError('모르는 claude-mem 임베딩 모델: ' + model)
        folder, limit = MODELS[name]
        found = sorted((sb_config.claude_mem_dir() / 'models').glob('*/*/{}/onnx/model_quantized.onnx'.format(folder)))
        if not found:
            raise RuntimeError('claude-mem 임베딩 모델 파일 없음: ' + folder)
        import onnxruntime as ort
        from tokenizers import Tokenizer
        self.tok = Tokenizer.from_file(str(found[-1].parent.parent / 'tokenizer.json'))
        self.tok.enable_truncation(limit)
        self.tok.no_padding()
        opt = ort.SessionOptions()
        opt.intra_op_num_threads = 2
        opt.add_session_config_entry('session.x64quantprecision', '1')   # 워커와 같은 정밀도 설정(x64-precise)
        self.run = ort.InferenceSession(str(found[-1]), opt, providers=['CPUExecutionProvider'])
        self.inputs = {i.name for i in self.run.get_inputs()}

    def __call__(self, text: str):
        import numpy as np
        e = self.tok.encode(text)
        feed = {'input_ids': np.array([e.ids], dtype=np.int64), 'attention_mask': np.array([e.attention_mask], dtype=np.int64),
                'token_type_ids': np.zeros((1, len(e.ids)), dtype=np.int64)}
        v = self.run.run(['last_hidden_state'], {k: x for k, x in feed.items() if k in self.inputs})[0][0, 0]
        return v / np.linalg.norm(v)


_LOCAL: Dict[str, 'NativeVectors'] = {}


def search_shared(query: str, n: int, projects: Optional[List[str]] = None):
    """(결과 또는 None, 오류). 떠 있는 회수 서버의 벡터를 빌려 쓰고, 없으면 이 프로세스에서 한 번만 적재한다."""
    import sb_recalld
    found = sb_recalld.borrow('/vectors', query, n, projects)
    if found is not None:
        return found, None
    key = str(_db())
    local = _LOCAL.get(key)
    if local is None:
        local = _LOCAL[key] = NativeVectors(background=False)
        local.refresh()
    return local.search(query, n, projects=projects), local.error


class NativeVectors:
    """관측 벡터를 메모리에 올려 두고 전수 비교한다(3만 조각에 수 ms). sb_recalld.Vectors 와 같은 모양(search·embed·health)."""
    source = 'claude-mem'

    def __init__(self, db_path=None, background: bool = True):
        self.path = Path(db_path or _db())
        self.lock = threading.Lock()
        self.loading = threading.Lock()
        self.data = self.embedder = self.model = self.error = None
        self.stamp, self.checked, self.opened = None, 0.0, 0.0
        if background:
            threading.Thread(target=self.refresh, daemon=True).start()

    def refresh(self) -> None:
        if not self.loading.acquire(blocking=False):
            return
        try:
            import numpy as np
            self.checked = time.time()
            with closing(_ro(self.path)) as db:
                model = current_model(db)
                if model is None:
                    raise RuntimeError('내장 벡터 없음')
                stamp = db.execute("SELECT model, count(*), max(created_at_epoch), max(doc_id) FROM search_vectors "
                                   "WHERE doc_kind='observation' AND model=?", (model,)).fetchone()
                if stamp == self.stamp and self.data:
                    # 다시 읽혔다 — 지나간 오류(DB 잠김 등)를 지우고, 새 기록이 없어도 '방금 확인함'으로 친다
                    self.error, self.opened = None, time.time()
                    return
                rows = db.execute("SELECT v.doc_id, v.scale, v.vector, o.project FROM search_vectors v JOIN observations o "
                                  "ON o.id=v.doc_id WHERE v.doc_kind='observation' AND v.model=?", (model,)).fetchall()
            embedder = self.embedder if model == self.model else Embedder(model)
            ids = np.array([r[0] for r in rows], dtype=np.int64)
            mat = np.frombuffer(b''.join(r[2] for r in rows), dtype=np.int8).reshape(len(rows), -1).astype(np.float32)
            mat *= np.array([r[1] for r in rows], dtype=np.float32)[:, None]
            projects = np.array([r[3] or '' for r in rows], dtype=object)
            with self.lock:
                self.data, self.embedder, self.model, self.stamp = (ids, mat, projects), embedder, model, stamp
                self.error, self.opened = None, time.time()
        except Exception as exc:  # noqa: BLE001 — 벡터는 선택 기능: 실패하면 이전 것(없으면 키워드만)
            self.error = '{}: {}'.format(type(exc).__name__, exc)[:300]
            sys.stderr.write('sb_native_vectors: refresh failed: {}\n'.format(self.error))
        finally:
            self.loading.release()

    def maybe_refresh(self) -> None:
        if time.time() - self.checked > REFRESH_SEC:
            threading.Thread(target=self.refresh, daemon=True).start()

    def embed(self, query):
        """질의 임베딩 하나 — 의도 판정(sb_intent)과 검색이 같이 쓴다. 적재 전·실패면 None."""
        with self.lock:
            embedder = self.embedder if self.data else None
        if embedder is None or not query.strip():
            return None
        try:
            return embedder(query)
        except Exception as exc:  # noqa: BLE001
            self.error = '{}: {}'.format(type(exc).__name__, exc)[:300]
            return None

    def search(self, query: str, n: int, emb=None, projects: Optional[List[str]] = None) -> Optional[List[Tuple[int, float]]]:
        self.maybe_refresh()
        with self.lock:
            data, embedder = self.data, self.embedder
        if not data or not query.strip():
            return None
        try:
            import numpy as np
            ids, mat, proj = data
            scores = mat @ (embedder(query) if emb is None else emb)
            if projects:
                scores = np.where(np.isin(proj, projects), scores, -np.inf)
            best: Dict[int, float] = {}
            for i in np.argsort(-scores)[:n * 7]:   # 관측 하나의 조각은 최대 7개
                if np.isfinite(scores[i]):
                    best.setdefault(int(ids[i]), float(scores[i]))
            return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)[:300]
            return None

    def health(self, now=None) -> Dict[str, Any]:
        now = time.time() if now is None else now
        return {'vectors': self.data is not None, 'vectors_error': self.error, 'vectors_source': 'claude-mem',
                'vectors_age_s': round(now - self.opened, 1) if self.data is not None else None, 'vectors_next_retry_s': None}
