"""질의 의도 판정기 — "이 사용자가 에이전트에게 하는 일 질문"인가, 기록과 무관한 일반 질문인가.

회수 관련도 문턱(sb_recalld.gate_pass)은 질의 단어가 기록과 겹치는지로 판정해서, 일반 재무·엑셀·개발 지식 질문처럼
기록에 실제로 있는 단어로 된 무관 질문을 막지 못했다(오프라인 교차검증: 문턱·어휘 신호 조합으로는 무관 주입 0.20~0.25가 한계).
여기서는 질의 임베딩(회수 서버가 벡터 검색에 쓰는 것과 같은 벡터)을 로지스틱 회귀로 판정한다.
  양성: claude-mem 에 쌓인 이 PC 사용자 프롬프트 임베딩(doc_type=user_prompt)
  음성: 일반 질문 문장 — templates/intent_negatives_ko.txt + $SB_HOME/config/intent_negatives.txt(있으면)
문턱은 양성 교차검증 점수의 하위 분위(기본 4%)로 정한다 — 사용자 질문의 약 96%는 통과시키는 기준.
모델: $SB_HOME/index/intent_clf.json. 모델이 없거나 벡터를 못 쓰면 판정하지 않는다(기존 문턱만 적용).

  sb_intent.py train [--quantile 0.04] [--exclude-file texts.txt] [--out path]
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sb_config  # noqa: E402

KIT = Path(__file__).resolve().parent.parent
QUANTILE = 0.04
MIN_POS, MIN_NEG = 200, 100


def model_path() -> str:
    return os.environ.get('SB_INTENT_MODEL') or sb_config.sb_path('index', 'intent_clf.json')


def negatives() -> List[str]:
    out = []
    for p in (KIT / 'templates' / 'intent_negatives_ko.txt', Path(sb_config.sb_path('config', 'intent_negatives.txt'))):
        try:
            out += [ln.strip() for ln in p.read_text(encoding='utf-8').splitlines() if ln.strip() and not ln.startswith('#')]
        except OSError:
            pass
    return list(dict.fromkeys(out))


TITLE_POS = int(os.environ.get('SB_INTENT_TITLE_POS', '800'))


def work_titles(n: int = TITLE_POS, seed: int = 0) -> List[str]:
    """기록 제목 표본 — 날짜·종류 접두([YYYY-MM-DD·결정] 등)를 떼고 짧은 업무 문구로 쓴다."""
    if n <= 0:
        return []
    import random
    import re
    import sqlite3
    from contextlib import closing
    db = os.environ.get('SB_CLAUDE_MEM_DB') or str(sb_config.claude_mem_db())
    try:
        with closing(sqlite3.connect('file:%s?mode=ro' % Path(db).as_posix(), uri=True, timeout=5)) as con:
            skip = {int(x) for x in os.environ.get('SB_INTENT_EXCLUDE_IDS', '').split(',') if x.strip().isdigit()}
            rows = [t for (i, t) in con.execute("SELECT id, title FROM observations WHERE length(title) >= 8") if i not in skip]
    except sqlite3.Error:
        return []
    rows = [re.sub(r'^\[[^\]]*\]\s*', '', t).strip() for t in rows]
    rows = list(dict.fromkeys(t for t in rows if len(t) >= 6))
    random.Random(seed).shuffle(rows)
    return rows[:n]


def _fit(X, y, l2=1.0, iters=400, lr=0.5):
    """L2 로지스틱 회귀(배치 경사하강, 클래스 균형 가중). X 는 정규화된 임베딩."""
    import numpy as np
    n, d = X.shape
    w = np.zeros(d, dtype=np.float64); b = 0.0
    pos = y.sum(); neg = n - pos
    sw = np.where(y == 1, n / (2.0 * pos), n / (2.0 * neg))
    for _ in range(iters):
        z = X @ w + b
        p = 1.0 / (1.0 + np.exp(-z))
        g = (p - y) * sw
        w -= lr * (X.T @ g / n + l2 * w / n)
        b -= lr * g.mean()
    return w, b


def train(pos, neg, quantile: float = QUANTILE, folds: int = 5, seed: int = 0) -> dict:
    """pos·neg: (n, d) 임베딩 배열. 문턱은 양성 k겹 교차검증(학습에 안 쓴 양성) 점수의 quantile 분위."""
    import numpy as np
    pos = pos / np.linalg.norm(pos, axis=1, keepdims=True)
    neg = neg / np.linalg.norm(neg, axis=1, keepdims=True)
    rng = np.random.default_rng(seed)
    pi, ni = rng.permutation(len(pos)), rng.permutation(len(neg))
    held = []
    for k in range(folds):
        tp, vp = np.delete(pi, np.s_[k::folds]), pi[k::folds]
        tn = np.delete(ni, np.s_[k::folds])
        X = np.vstack([pos[tp], neg[tn]]); y = np.r_[np.ones(len(tp)), np.zeros(len(tn))]
        w, b = _fit(X, y)
        held.append(pos[vp] @ w + b)
    held = np.concatenate(held)
    X = np.vstack([pos, neg]); y = np.r_[np.ones(len(pos)), np.zeros(len(neg))]
    w, b = _fit(X, y)
    thr = float(np.quantile(held, quantile))
    return {'w': [round(float(v), 6) for v in w], 'b': float(b), 'threshold': thr, 'quantile': quantile,
            'n_pos': int(len(pos)), 'n_neg': int(len(neg)), 'dim': int(pos.shape[1]), 'trained_at': time.time()}


def score(model: dict, emb) -> float:
    import numpy as np
    v = np.asarray(emb, dtype=np.float64)
    v = v / (np.linalg.norm(v) or 1.0)
    return float(v @ np.asarray(model['w']) + model['b'])


def load(path: Optional[str] = None) -> Optional[dict]:
    try:
        with open(path or model_path(), encoding='utf-8') as f:
            m = json.load(f)
        return m if m.get('w') and 'threshold' in m else None
    except (OSError, ValueError):
        return None


def _collection():
    import contextlib
    import importlib
    os.environ.setdefault('CHROMA_OPENAI_API_KEY', 'ollama')
    sb_config.local_env()
    import chromadb
    from chromadb.config import Settings
    import sb_search
    importlib.import_module('sb_embedding').register()
    stack = contextlib.ExitStack()
    source = Path(os.environ.get('SB_CHROMA_PATH') or (sb_config.claude_mem_dir() / 'chroma'))
    snap = stack.enter_context(sb_search._vector_snapshot(source))
    client = chromadb.PersistentClient(path=snap, settings=Settings(anonymized_telemetry=False))
    return stack, client.get_collection('cm__claude-mem')


def embedder(col):
    """컬렉션에 저장된 임베딩 함수(bge-m3 등). col._embedding_function 은 기본 384차원 함수일 수 있어 쓰지 않는다."""
    try:
        return col.configuration.get('embedding_function')
    except Exception:  # noqa: BLE001
        return None


def _native_examples(skip):
    """claude-mem 17+ 내장 벡터: (사용자 프롬프트 벡터, 임베딩 함수, 모델 이름). 회수 서버의 질의 임베딩과 같은 모델이다."""
    import numpy as np
    from contextlib import closing
    import sb_native_vectors as nv
    with closing(nv._ro(nv._db())) as db:
        model = nv.current_model(db)
        rows = db.execute("SELECT v.scale, v.vector, p.prompt_text FROM search_vectors v JOIN user_prompts p ON p.id=v.doc_id "
                          "WHERE v.doc_kind='prompt' AND v.chunk=0 AND v.model=?", (model,)).fetchall()
    keep = [np.frombuffer(vec, dtype=np.int8).astype(np.float32) * scale
            for scale, vec, text in rows if (text or '').strip()[:200] not in skip]
    embedder = nv.Embedder(model)
    return np.asarray(keep, dtype=np.float32), (lambda texts: [embedder(t) for t in texts]), model


def run_train(quantile=QUANTILE, exclude=None, out=None) -> dict:
    import numpy as np
    import sb_native_vectors
    if sb_native_vectors.active():   # 회수 서버가 내장 벡터로 질의를 임베딩하므로 같은 모델로 학습해야 점수가 맞는다
        pos, ef, name = _native_examples(set(exclude or []))
        titles, neg_txt = work_titles(), negatives()
        if len(pos) + len(titles) < MIN_POS or len(neg_txt) < MIN_NEG:
            return {'status': 'skipped', 'reason': 'too few examples', 'n_pos': len(pos) + len(titles), 'n_neg': len(neg_txt)}
        extra = [np.asarray(ef(titles), dtype=np.float32)] if titles else []
        model = train(np.vstack(([pos] if len(pos) else []) + extra), np.asarray(ef(neg_txt), dtype=np.float32), quantile)
        model['embedder'] = name
        return _write_model(model, out)
    stack, col = _collection()
    try:
        r = col.get(where={'doc_type': 'user_prompt'}, include=['documents', 'embeddings'])
        skip = set(exclude or [])
        keep = [i for i, d in enumerate(r['documents']) if (d or '').strip()[:200] not in skip]
        pos = np.asarray([r['embeddings'][i] for i in keep], dtype=np.float32)
        ef = embedder(col)
        titles = work_titles()
        if titles and ef:   # 짧은 키워드 질의("EBIT 브리핑 예약")도 일 질문으로 보게 — 프롬프트만 쓰면 긴 문장형에 치우쳤다
            te = []
            for i in range(0, len(titles), 32):
                te += list(ef(titles[i:i + 32]))
            pos = np.vstack([pos, np.asarray(te, dtype=np.float32)])
        neg_txt = negatives()
        if len(pos) < MIN_POS or len(neg_txt) < MIN_NEG:
            return {'status': 'skipped', 'reason': 'too few examples', 'n_pos': len(pos), 'n_neg': len(neg_txt)}
        neg = []
        for i in range(0, len(neg_txt), 32):
            neg += list(ef(neg_txt[i:i + 32]))
        model = train(pos, np.asarray(neg, dtype=np.float32), quantile)
    finally:
        stack.close()
    return _write_model(model, out)


def _write_model(model, out=None) -> dict:
    path = out or model_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(model, f)
    os.replace(tmp, path)
    return {'status': 'ok', 'path': str(path), 'n_pos': model['n_pos'], 'n_neg': model['n_neg'],
            'threshold': round(model['threshold'], 4)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='sb_intent')
    ap.add_argument('cmd', choices=('train', 'status'))
    ap.add_argument('--quantile', type=float, default=QUANTILE)
    ap.add_argument('--exclude-file', help='학습 양성에서 뺄 프롬프트(한 줄에 하나, 앞 200자 비교) — 평가용')
    ap.add_argument('--out')
    a = ap.parse_args(argv)
    if a.cmd == 'status':
        m = load(a.out)
        print(json.dumps({k: v for k, v in (m or {}).items() if k != 'w'} or {'status': 'no model'}, ensure_ascii=False))
        return 0
    ex = None
    if a.exclude_file:
        ex = [ln.strip()[:200] for ln in open(a.exclude_file, encoding='utf-8') if ln.strip()]
    print(json.dumps(run_train(a.quantile, ex, a.out), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
