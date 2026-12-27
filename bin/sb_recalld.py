#!/usr/bin/env python3
"""sb_recalld — 회수용 상주 검색 서버(로컬 전용).

왜: 회수 훅은 프롬프트마다 새 파이썬 프로세스로 뜬다. 한국어 형태소 분석기(Kiwi) 적재 ~2초 +
    색인 동기화 ~3초라 매번 직접 검색하면 프롬프트가 4~6초 늦어진다. 이 서버가 Kiwi·색인을 메모리에
    올려 두고 훅은 HTTP 로 ~20ms 에 묻는다(claude-mem 워커와 같은 구조).

평가 근거(eval/retrieval_eval.py, 2026-09-26, 질의 150·판정 1,820쌍):
  - 백엔드: 한국어 형태소 색인(명사만) nDCG@5 0.78 > claude-mem 워커 0.62 > 벡터 0.55
  - 주입 문턱: 질의 명사가 상위 문서에 3개 이상 일치, 또는 2개 이상 + 커버리지 60% 이상
    → 관련 결과 유지 98%, 무관 질문 주입률 100% → 30%

  GET /health                         {"ok":true,"max_id":…}
  POST /hook/gate                     회상 게이트 훅(hooks/recall_gate.py)의 판정 — Claude Code 의 type:"http" 훅이 부른다
  GET /recall?q=…&project=…&limit=5   {"items":[…], "gate":{"matched","coverage","pass","judge_id","vectors","rerank"}}
      계측 필드(2026-11-17, 순서·주입에는 영향 없음): gate.judge_id = 판정에 쓴 문서 id(없으면 null),
      gate.vectors = on(벡터 결합 순서 사용) | off(벡터가 켜져 있으나 이번 응답엔 못 씀 → 키워드 순서) | none(하이브리드 꺼짐),
      gate.rerank = 재순위기가 이번 순서에 쓰였는가, items[].lex_rank = 키워드 후보 안 순위(1부터, 벡터로만 잡혔으면 null)

  python bin/sb_recalld.py serve [--port 37791] [--idle-hours 6]
  python bin/sb_recalld.py ensure     # 떠 있지 않으면 백그라운드로 띄운다
"""
import argparse
import concurrent.futures
import json
import os
import re
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from contextlib import closing
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sb_config  # noqa: E402

PORT = int(os.environ.get('SB_RECALLD_PORT', sb_config.RECALLD_PORT))
DB = ''
# 색인 동기화 최소 간격(초). 평소엔 새 기록만 색인·df에 더한다(1~2초).
# 원장 전수 대조(ensure_current)와 df 전체 재계산은 기록 25만 건에서 합쳐 17초가 걸려 같은 프로세스의
# 회수 요청을 3배 느리게 했다(2026-11-29 실측). 그래서 기동 때와 FULL_SYNC_EVERY마다만 한다.
# 시간당 색인 잡은 색인의 수정·삭제를 바로잡지만 이 프로세스의 df는 건드리지 않는다. 그래서 df에는
# 수정·삭제가 다음 전체 검사까지(최대 FULL_SYNC_EVERY) 늘게 반영된다. df는 드문 단어 판정(비율 10% 미만)에만 쓴다.
SYNC_EVERY = float(os.environ.get('SB_RECALLD_SYNC_EVERY', '20'))
FULL_SYNC_EVERY = float(os.environ.get('SB_RECALLD_FULL_SYNC_EVERY', '21600'))
FRESH_MINUTES = 20         # 이보다 새 실시간 관찰은 회상 대상에서 뺀다(훅의 enrich 와 같은 기준)
GATE_MATCHED, GATE_MATCHED_LOW, GATE_COVERAGE = 3, 2, 0.6
RARE_DF = 0.10             # 이 비율 미만의 기록에만 나오는 단어를 '드문 단어'로 본다
# 작업 지시·진행 질문에 흔한 일반 명사 — 판정에서 세지 않는다("원인 파악해서 수정해", "남은 이슈 개선해줘").
# DOE 재검증: 관련 유지 0.99·모호 0.96 그대로, 진행·지시 질문 주입 4/12 → 0/12, 무관 주입 0.33 → 0.27.
TASK_WORDS = frozenset('원인 파악 수정 확인 정리 진행 작업 문제 이슈 개선 상태 결과 내용 부분 방법 지금 다음 단계 남 뭐 '
                       '것 거 이거 그거 저거 해결 처리 검토 보고 테스트 다시 전체 관련 사항 요청 필요'.split())


def gate_pass(matched: int, coverage: float, rare: int = 1) -> bool:
    """주입할 만큼 관련 있는가 — 질의 명사가 1위 문서에 3개 이상, 또는 2개 이상이면서 커버리지 60% 이상.
    그리고 겹친 단어 중 드문 단어(전체 기록의 10% 미만에 나옴)가 1개 이상 — '진행·상태·이슈·개선'처럼
    흔한 단어만 겹친 진행 질문("남은 이슈 개선해줘")을 거른다(DOE: 관련 유지 98% 그대로, 진행 질문 주입 5→3/10)."""
    return rare >= 1 and (matched >= GATE_MATCHED or (matched >= GATE_MATCHED_LOW and coverage >= GATE_COVERAGE))


def base_url(port=None):
    return 'http://127.0.0.1:%d' % (port or PORT)


def is_up(port=None, timeout=0.5):
    try:
        with urllib.request.urlopen(sb_config.fail_fast(base_url(port) + '/health'), timeout=timeout) as r:
            return json.loads(r.read().decode()).get('ok') is True
    except Exception:  # noqa: BLE001
        return False


def db_path():
    return str(Path(os.environ.get('SB_CLAUDE_MEM_DB') or sb_config.claude_mem_db()).resolve())


def index_path():
    return str(Path(os.environ.get('SB_KO_INDEX') or sb_config.sb_path('index', 'ko_fts.sqlite')).expanduser().resolve())


def borrow(path, query, limit, projects=None, timeout=5):
    """떠 있는 서버의 /vectors·/keywords 결과 [(obs_id, 점수)]. 같은 DB·색인을 보는 서버만 답한다. 못 쓰면 None.
    한 번짜리 명령(sb search)이 형태소 분석기(4초)와 임베딩 모델·벡터(9초)를 매번 새로 읽지 않게 한다(2026-12-25)."""
    args = [('q', query), ('limit', str(limit)), ('db', db_path()), ('index', index_path())]
    args += [('project', p) for p in projects or []]
    try:
        with urllib.request.urlopen(sb_config.fail_fast(base_url() + path + '?' + urllib.parse.urlencode(args)), timeout=timeout) as r:
            items = json.loads(r.read().decode('utf-8'))['items']
        return None if items is None else [(int(i), float(s)) for i, s in items]
    except Exception:  # noqa: BLE001 — 서버 없음·옛 판·적재 중·다른 DB: 부른 쪽이 직접 읽는다
        return None


def ensure_running(port=None):
    """떠 있으면 True. 아니면 분리된 백그라운드 프로세스로 띄우고 False(이번 호출은 기다리지 않는다).
    DB·색인 경로를 환경변수로 바꾼 환경(테스트·임시 실행)에서는 자동으로 띄우지 않는다 —
    임시 DB 를 보는 서버가 공용 포트를 차지하는 사고를 막는다."""
    if is_up(port):
        return True
    if os.environ.get('SB_RECALLD_AUTOSTART', '1') == '0' or os.environ.get('SB_CLAUDE_MEM_DB') or os.environ.get('SB_KO_INDEX'):
        return False
    python = sb_config.python_exe()
    if os.name == 'nt':   # 콘솔 창 없이
        pyw = Path(python).with_name('pythonw.exe')
        python = str(pyw) if pyw.exists() else python
    cmd = [python, str(Path(__file__).resolve()), 'serve', '--port', str(port or PORT)]
    log = _open_log()
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log or subprocess.DEVNULL, close_fds=True,
                  env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUNBUFFERED': '1'})
    if os.name == 'nt':
        kwargs['creationflags'] = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs['start_new_session'] = True
    sb_config.mark_launch(port or PORT)
    try:
        subprocess.Popen(cmd, **kwargs)
    except Exception:  # noqa: BLE001
        pass
    finally:
        if log:
            log.close()
    return False


def _open_log():
    """상주 서버의 stderr 를 받을 logs/recalld.log. 예전엔 버려서 단계별 시간·벡터 적재 오류를 아무도 볼 수 없었다(2026-12-24).
    5MB 를 넘으면 띄울 때 한 번 .1 로 넘긴다. 못 열면 None(서버는 그대로 띄운다)."""
    path = Path(sb_config.sb_path('logs', 'recalld.log'))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > 5_000_000:
                os.replace(path, path.with_suffix('.log.1'))
        except OSError:
            pass   # 아직 없거나 다른 프로세스가 잡고 있음 — 이어서 쓴다
        return open(path, 'ab')
    except OSError:
        return None


# 하이브리드(2026-10-20): 키워드 후보 + 벡터 후보를 점수 결합한 뒤 한국어 재순위기로 섞어 고친다.
SHARE_WINDOW_DEFAULT = 3   # 훅이 실제로 주입하는 건수(SB_RECALL_MAX 기본 3). 훅은 넉넉히(limit 10) 묻고 앞의 3건을 쓴다


def _project_key(name) -> str:
    try:
        import sb_scope
        return sb_scope.project_key(name)
    except Exception:  # noqa: BLE001
        return str(name or '').strip()


def share_window(limit: int) -> int:
    """같은 프로젝트 몫을 셀 상위 구간 — 주입되는 앞쪽 N건(SB_RECALLD_SHARE_WINDOW, 기본 3)과 limit 중 작은 값.
    limit 10 으로 물어도 몫은 앞 3건 기준(2건)이다. 끝에 붙이면 주입되는 앞 3건이 그대로라 효과가 없었다(11-16 검토)."""
    try:
        w = int(os.environ.get('SB_RECALLD_SHARE_WINDOW') or SHARE_WINDOW_DEFAULT)
    except ValueError:
        w = SHARE_WINDOW_DEFAULT
    return max(1, min(w if w > 0 else SHARE_WINDOW_DEFAULT, limit))


def same_min(limit: int) -> int:
    """상위 limit 안에 둘 같은 프로젝트 최소 건수. 기본 ceil(limit*2/3)(limit 3이면 2).
    SB_RECALLD_SAME_MIN: 정수면 건수, 0~1 사이 소수면 비율, 0이면 끈다. 값이 틀리면(nan·inf 포함) 기본값."""
    import math
    dflt = -(-2 * limit // 3)
    raw = (os.environ.get('SB_RECALLD_SAME_MIN') or '').strip()
    if not raw:
        return dflt
    try:
        v = float(raw)
    except ValueError:
        return dflt
    if not math.isfinite(v):
        return dflt
    if v <= 0:
        return 0
    n = -(-int(v * limit * 1000) // 1000) if v < 1 else int(v)
    return min(n, limit)


def same_project_share(rows, project, limit, proj_of, k=None, window=None, eligible=None):
    """상위 window 건(주입되는 앞쪽) 안 같은 프로젝트가 k건보다 적으면, window 밖의 같은 프로젝트 후보 중
    eligible(r) 를 통과한 것으로 window 안 가장 아래의 다른 프로젝트 항목을 바꾼다. 밀려난 항목은 window 바로 뒤로 간다.
    proj_of(r) 는 '같은 프로젝트인가'(참/거짓) 또는 project 문자열(project 와 정확 일치 비교)을 돌려준다.
    eligible 이 없으면 모두 통과. 후보가 모자라면 있는 만큼만. 결과는 상위 limit 건."""
    window = share_window(limit) if window is None else max(0, min(window, limit))
    k = same_min(window) if k is None else min(k, window)
    rows = list(rows)
    if not project or k <= 0 or not rows:
        return rows[:limit]

    def same(r):
        v = proj_of(r)
        return v if isinstance(v, bool) else v == project
    top = rows[:window]
    have = sum(1 for r in top if same(r))
    need = max(0, k - have)
    extra = [r for r in rows[window:] if same(r) and (eligible is None or eligible(r))][:need]
    if not extra:
        return rows[:limit]
    displaced = []
    for i in range(len(top) - 1, -1, -1):
        if len(displaced) == len(extra):
            break
        if not same(top[i]):
            displaced.insert(0, top.pop(i))
    extra = extra[:len(displaced)]
    taken = {id(r) for r in extra}
    rest = [r for r in rows[window:] if id(r) not in taken]
    return (top + extra + displaced + rest)[:limit]


# 실사용 프롬프트 200개(정답=그 프롬프트에서 기록된 관측) 평가 근거는 secondbrain RESEARCH/hybrid-search-quality_20261020_1600.
# 주입 여부 판정(gate)은 그대로 키워드 1위 문서로 한다 — DOE로 맞춘 주입률을 바꾸지 않기 위해서다.
HYBRID = os.environ.get('SB_RECALLD_HYBRID', '1') == '1'
CANDIDATES = 30            # 결합·재순위 후보 수
# 키워드 검색(MATCH)에 넣는 단어 상한 — 문서 빈도(df)가 낮은 것부터. 단어 수십 개를 OR 로 묶으면 bm25 가 기록 대부분을 점수 매겨
# 느려진다(운영 51개 이상 중앙값 3.5초). 509건 격리 실험에서 40개는 MRR 차이 CI −0.009~+0.005, 키워드 검색 중앙값
# 1.44→0.49초(2026-12-03). 판정(문턱)은 전체 단어로 한다. 0 이면 상한 없음.
MATCH_TOKENS = int(os.environ.get('SB_RECALLD_MATCH_TOKENS', '40'))
# 키워드 검색 동시 실행 상한(2026-12-05). 훅은 5초 뒤 포기하지만 서버의 검색은 끝까지 돌아, 버려진 검색이 쌓이면
# 동시 FTS 5개가 각 95~121초로 서로를 늦췄다. 자리를 FTS_WAIT 초 안에 못 잡으면 빈 결과(gate.busy)로 바로 돌려준다.
FTS_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get('SB_RECALLD_FTS_SLOTS', '2'))))
FTS_WAIT = float(os.environ.get('SB_RECALLD_FTS_WAIT', '3'))
FUSE_NORM = os.environ.get('SB_RECALLD_FUSE_NORM', 'minmax')   # minmax | zero
LEX_WEIGHT = 0.3           # 점수 결합에서 키워드 몫(나머지는 벡터). 실사용 질의에서 0.2~0.3이 최고였다
VEC_REFRESH = float(os.environ.get('SB_RECALLD_VEC_REFRESH', '86400'))   # 벡터 스냅샷 갱신 간격(초)
_start, _end = os.environ.get('SB_RECALLD_VEC_REFRESH_HOURS', '3-6').split('-')
VEC_REFRESH_HOURS = (int(_start), int(_end))   # 갱신을 시작해도 되는 시각(시작 포함, 끝 제외)
VEC_RETRY_FIRST, VEC_RETRY_MAX = 120.0, 1800.0   # 갱신 실패 뒤 대기(두 배씩, 상한)
RERANK_MODEL = os.environ.get('SB_RERANK_MODEL', 'nlpai-lab/KURE-Reranker-nano')
# C(facts·concepts 포함): 긴 질의 hit@5 +4%p(95% CI 0~+9%p), 비용은 지연 중앙값 +70ms(짧은 질의 +110ms).
# 회수 한 번(약 1.5초)에 비해 무시할 만한 비용이라 기본으로 둔다(2026-11-23). A는 이전 입력(title·subtitle·narrative).
TEXT_VARIANT = os.environ.get('SB_RECALLD_RERANK_TEXT_VARIANT', 'C').upper()
TEXT_MAX_CHARS = 4000
# 재순위 시간 예산(2026-12-05). 그래픽 가속이 없는 저전력 노트북(배터리)에서 후보 30개 재순위가 51초 걸려 회수 훅(5초)이
# 매번 빈손이었다. 후보 한 쌍당 시간을 재어 예산 안에 드는 상위 몇 개만 재순위하고, 2개도 못 들면 결합 순서를 그대로 쓴다.
# 그 PC의 인텔 내장 그래픽(OpenVINO GPU)에서는 같은 모델이 CPU보다 17배 빨랐다(후보 30·입력 512: 51초→3.0초).
# 입력 길이는 mps 가 아니면 256: 재생 80문항에서 관련 비율 30·512 .455, 30·256 .441, 20·512 .420, 15·512 .392(재순위 끔 .333).
# 예산 기본값은 자동(2026-12-06): 응답 마감까지 남은 시간을 다 쓴다. 같은 PC 같은 그래픽에서도 한 쌍이 40~249ms로 흔들려 고정 숫자는 금방
# 낡았다(1.5초로는 느릴 때 후보 6개만 재순위). 숫자를 주면 그 초를 상한으로 쓴다(예전 동작).
def _rerank_budget():
    raw = (os.environ.get('SB_RECALLD_RERANK_BUDGET') or 'auto').strip()
    try:
        v = float(raw)
    except ValueError:
        return None
    return v if v > 0 else None


RERANK_BUDGET = _rerank_budget()   # None = 자동(응답 마감까지)
RERANK_MAXLEN = int(os.environ.get('SB_RECALLD_RERANK_MAXLEN', '0') or 0)   # 0 = mps 512, 그 밖 256
RERANK_THREADS = int(os.environ.get('SB_RECALLD_RERANK_THREADS', '0') or 0)   # 0 = torch 기본(CPU에서만 적용)
RERANK_DEVICE = os.environ.get('SB_RECALLD_RERANK_DEVICE', 'auto')   # auto | torch | openvino
# torch 없이 실어도 입력이 같은 것을 확인한 모델(2026-12-26, transformers 5.26·tokenizers 0.23). transformers 는 모델에 따라
# tokenizer.json 을 그대로 쓰지 않고 토크나이저를 새로 만든다 — 확인하지 않은 모델은 지금까지처럼 transformers 로 싣는다.
LEAN_MODELS = ('nlpai-lab/KURE-Reranker-nano',)
SLOW_PAIR = 0.1   # 기동 때 잰 쌍당 시간(초)이 이보다 길면 다른 일에 밀린 것일 수 있다(그 PC 내장 그래픽 평소 0.045)
OV_BATCH = 10   # OpenVINO 한 번에 넣는 쌍. 30쌍을 한꺼번에 넣을 때보다 메모리가 190MB 적고 시간·점수는 같다(2026-12-26)
RERANK_REMEASURE = 600.0   # 예산 부족으로 건너뛴 뒤 이 간격마다 뒤에서 다시 잰다(전원 연결 등으로 빨라졌는지)
# 응답 마감(2026-12-05). 훅은 서버 답을 SB_RECALLD_TIMEOUT(5초) 기다린다. 키워드 자리 대기(FTS_WAIT 3초)와 재순위 대기(예산의 2배)가
# 겹치면 7초를 넘길 수 있어, 재순위는 이 마감(훅 대기보다 1초 앞)까지 남은 시간만 쓴다.
def _response_deadline():
    try:   # 훅의 recalld_timeout() 과 같은 해석: 비었거나 0 이하·숫자가 아니면 5초
        v = float(os.environ.get('SB_RECALLD_TIMEOUT') or 5)
    except ValueError:
        v = 5.0
    return max(1.0, (v if v > 0 else 5.0) - 1.0)


RESPONSE_DEADLINE = _response_deadline()


def _local_hour(now):
    return time.localtime(now).tm_hour


def _quiet_hour(hour, hours=None):
    """(3, 6) 이면 3·4·5시. (23, 2) 처럼 자정을 넘겨도 된다."""
    start, end = hours or VEC_REFRESH_HOURS
    return start <= hour < end if start <= end else (hour >= start or hour < end)


class Vectors:
    """상주 벡터 검색. 전용 스냅샷 칸(index/chroma-recalld, chroma-recalld-b)을 열어 둔 채 질의마다 0.1초대로 묻는다.
    원본은 claude-mem 워커가 쓰는 중이라 직접 열지 않는다. 적재 전에는 None 을 돌려 키워드만 쓰게 한다.
    doc_type 은 where 로 걸지 않고 사후에 거른다 — Chroma 1.5.9 로컬은 where 일치 ID 를 전부 꺼내
    필터를 만들어(chroma #4089) 전체의 88%에 걸리는 이 필터가 질의당 2~12초였다.

    갱신(2026-11-30): 스냅샷 한 번이 약 14GB·50초라 30분마다 새로 뜨던 것을 하루 1회 조용한 시간대로 줄였다
    (7일간 주입된 기록 중 24시간 안 된 것은 5.8%, 키워드 색인은 2분마다 따로 따라간다).
    새 스냅샷은 쉬고 있는 칸에 self.lock 없이 만들고 다 연 뒤에만 바꿔 끼운다 — 만드는 동안에도 이전 컬렉션으로
    답하고, 실패하면(원본이 쓰는 중이라 'database is locked' 등) 이전 것을 계속 쓴다."""

    def __init__(self):
        self.lock = threading.Lock()       # 질의와 바꿔 끼우기(col·client·stack)
        self.building = threading.Lock()   # 새 스냅샷 만들기는 한 번에 하나
        self.col = self.client = self.stack = None
        self.dim = self.slot = None
        self.opened = 0.0                  # 지금 쓰는 스냅샷이 만들어진 시각
        self.error = None
        self.backoff = self.next_retry = 0.0
        threading.Thread(target=self.refresh, daemon=True).start()

    @staticmethod
    def slots():
        return [Path(sb_config.sb_path('index', 'chroma-recalld')), Path(sb_config.sb_path('index', 'chroma-recalld-b'))]

    def due(self, now=None):
        """새 스냅샷을 만들 때인가. 벡터가 없으면 바로(대기 시간만 지키고), 있으면 VEC_REFRESH 가 지나고 조용한 시간일 때만."""
        now = time.time() if now is None else now
        if self.building.locked() or now < self.next_retry:
            return False
        if self.col is None:
            return True
        return now - self.opened > VEC_REFRESH and _quiet_hour(_local_hour(now))

    def maybe_refresh(self):
        if self.due():
            threading.Thread(target=self.refresh, daemon=True).start()

    def refresh(self):
        if not self.building.acquire(blocking=False):
            return
        try:
            try:
                new = self._build()
            except Exception as exc:  # noqa: BLE001 — 벡터는 선택 기능: 실패하면 이전 컬렉션(없으면 키워드만)으로 간다
                self.error = str(exc)[:300]
                self.backoff = min(VEC_RETRY_MAX, self.backoff * 2) if self.backoff else VEC_RETRY_FIRST
                self.next_retry = time.time() + self.backoff
                return
            with self.lock:   # 진행 중인 질의가 끝난 뒤 바꿔 끼우고 이전 것을 닫는다
                old = self.client, self.stack
                self.stack, self.client, self.col, self.dim, self.slot, self.opened = new
                self.error, self.backoff, self.next_retry = None, 0.0, 0.0
                self._close(*old)
        finally:
            self.building.release()

    def _build(self):
        """(stack, client, col, dim, slot, created). 기동 때(벡터 없음) 하루가 안 된 완성 칸이 있으면 복사 없이 연다
        — recalld 전용 사본이라 다른 쓰는 쪽이 없다. 아니면 쉬고 있는 칸에 원본을 새로 뜬다."""
        import contextlib
        import importlib
        import sb_search
        os.environ.setdefault('CHROMA_OPENAI_API_KEY', 'ollama')
        importlib.import_module('sb_embedding').register()
        source = Path(os.environ.get('SB_CHROMA_PATH') or (sb_config.claude_mem_dir() / 'chroma'))
        slots = self.slots()
        created = {}
        for slot in slots:
            meta = sb_search._snapshot_metadata(slot, source, check_mtime=False)
            created[slot] = meta['created_at_epoch'] if meta else None
        ready = [s for s in slots if created[s] is not None and time.time() - created[s] < VEC_REFRESH]
        if self.col is None and ready:
            best = max(ready, key=created.get)
            try:
                return self._load(contextlib.ExitStack(), str(best), best, created[best])
            except Exception as exc:  # noqa: BLE001 — 칸이 깨졌으면 아래에서 새로 뜬다
                self.error = str(exc)[:300]
        target = (next(s for s in slots if s != self.slot) if self.slot is not None
                  else min(slots, key=lambda s: created[s] or 0.0))
        stack = contextlib.ExitStack()
        try:
            snap = stack.enter_context(sb_search._vector_snapshot(source, snapshot_path=str(target), ttl=0))
            meta = sb_search._snapshot_metadata(target, source, check_mtime=False)
            return self._load(stack, snap, target, meta['created_at_epoch'] if meta else time.time())
        except BaseException:
            stack.close()
            raise

    def _load(self, stack, path, slot, created):
        sb_config.local_env()
        import chromadb
        from chromadb.config import Settings
        client = chromadb.PersistentClient(path=path, settings=Settings(anonymized_telemetry=False))
        try:
            col = client.get_collection('cm__claude-mem')
            col.query(query_texts=['warmup'], n_results=1)   # 모델·HNSW 적재
            try:
                one = col.get(limit=1, include=['embeddings'])['embeddings']
                dim = len(one[0]) if one is not None and len(one) else None
            except Exception:  # noqa: BLE001
                dim = None
        except BaseException:
            self._close(client, None)
            raise
        return stack, client, col, dim, slot, created

    def health(self, now=None):
        now = time.time() if now is None else now
        on = self.col is not None
        return {'vectors': on, 'vectors_error': self.error,
                'vectors_age_s': round(now - self.opened, 1) if on else None,
                'vectors_next_retry_s': round(max(0.0, self.next_retry - now), 1) if self.next_retry else None}

    def embed(self, query):
        """질의 임베딩(컬렉션과 같은 함수). 벡터를 아직 못 쓰면 None."""
        col = self.col
        if col is None:
            return None
        try:
            import sb_intent
            ef = sb_intent.embedder(col)
            if not ef:
                return None
            v = [float(x) for x in ef([query])[0]]   # numpy float32 목록은 chroma query_embeddings 가 거부한다
            return v if self.dim is None or len(v) == self.dim else None   # 저장 벡터와 차원이 다르면 쓰지 않는다
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)[:300]
            return None

    @staticmethod
    def _close(client, stack):
        for close in (getattr(client, 'close', None), getattr(stack, 'close', None)):
            try:
                if close:
                    close()
            except Exception:  # noqa: BLE001
                pass

    def search(self, query, n, emb=None):
        self.maybe_refresh()
        if not self.lock.acquire(blocking=False):
            return None
        try:
            if self.col is None:
                return None
            if emb is not None:   # 의도 판정에 쓴 질의 임베딩을 그대로 — 질의마다 임베딩은 한 번
                r = self.col.query(query_embeddings=[emb], n_results=n * 9, include=['metadatas', 'distances'])
            else:
                r = self.col.query(query_texts=[query], n_results=n * 9, include=['metadatas', 'distances'])
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)[:300]
            return None
        finally:
            self.lock.release()
        best = {}
        for md, d in zip((r.get('metadatas') or [[]])[0], (r.get('distances') or [[]])[0]):
            oid = (md or {}).get('sqlite_id')
            # bool 은 int 의 하위형이라 True 가 1번 관측으로 섞인다 — sb_search.vector_search 와 같은 이유로 뺀다.
            if ((md or {}).get('doc_type') == 'observation' and isinstance(oid, int) and not isinstance(oid, bool)
                    and d is not None):
                best[oid] = max(best.get(oid, -9.0), 1.0 - float(d))
        return sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def _vectors():
    """claude-mem 17+ 면 그 DB 의 내장 벡터, 아니면 Chroma 스냅샷."""
    import sb_native_vectors
    return sb_native_vectors.NativeVectors() if sb_native_vectors.active() else Vectors()


def _openvino_gpu():
    """openvino 패키지가 있고 그래픽 장치(인텔 내장 등)가 보이면 'GPU', 아니면 None."""
    try:
        import openvino as ov
        return 'GPU' if 'GPU' in ov.Core().available_devices else None
    except Exception:  # noqa: BLE001 — 패키지 없음·드라이버 오류면 torch 로 돈다
        return None


def _openvino_dir():
    return Path(sb_config.sb_path('models')) / RERANK_MODEL.replace('/', '--')


def _openvino_paths():
    """(모델 스냅샷 폴더, 변환본 폴더). 스냅샷은 허깅페이스 캐시에 없으면 None."""
    from huggingface_hub import try_to_load_from_cache
    config = try_to_load_from_cache(RERANK_MODEL, 'config.json')
    snapshot = Path(config).parent if isinstance(config, str) else None
    return snapshot, _openvino_dir() / ('openvino-' + (snapshot.name[:12] if snapshot else 'local'))


def _lean_ready():
    """torch 없이 재순위기를 실을 수 있나: 확인한 모델이고 변환본이 온전히 있다. 맥은 mps 확인에 torch 가 필요해 뺀다."""
    if sys.platform == 'darwin' or RERANK_DEVICE not in ('auto', 'openvino') or RERANK_MODEL not in LEAN_MODELS:
        return False
    if not _openvino_dir().is_dir():   # OpenVINO 로 돌린 적 없는 PC — 패키지를 읽어 보지도 않는다
        return False
    snapshot, out = _openvino_paths()
    files = [out / 'model.xml', out / 'model.bin']
    return snapshot is not None and all(f.is_file() and f.stat().st_size > 0 for f in files)


def _file_tokenizer(snapshot, max_length):
    """AutoTokenizer(truncation=True, padding='max_length') 와 같은 입력을 내는 tokenizers 토크나이저.
    패딩·잘림 설정은 모델 폴더의 파일에서 읽고, 서로 어긋나면 예외를 낸다(transformers 로 싣는 길로 간다)."""
    from tokenizers import Tokenizer
    conf, model = (json.loads((snapshot / n).read_text(encoding='utf-8')) for n in ('tokenizer_config.json', 'config.json'))
    tok = Tokenizer.from_file(str(snapshot / 'tokenizer.json'))
    pad = conf['pad_token']
    pad = pad['content'] if isinstance(pad, dict) else pad
    pad_id = tok.token_to_id(pad)
    if pad_id is None or pad_id != model['pad_token_id']:
        raise ValueError(f'pad token mismatch: {pad_id} != {model["pad_token_id"]}')
    cut, fill = tok.truncation or {}, tok.padding or {}
    tok.enable_truncation(max_length, strategy='longest_first',
                          direction=conf.get('truncation_side') or cut.get('direction', 'right'))
    tok.enable_padding(length=max_length, pad_id=pad_id, pad_token=pad,
                       direction=conf.get('padding_side') or fill.get('direction', 'right'))
    return tok


class _OpenVinoReranker:
    """CrossEncoder.predict 와 같은 꼴(질의·문서 쌍 → 점수)로 OpenVINO 장치에서 돈다. 처음 한 번 PyTorch 모델을
    OpenVINO 형식(16비트)으로 바꿔 SB_HOME/models 에 두고, 컴파일 결과도 캐시한다. 인텔 내장 GPU 점수는 PyTorch CPU 와
    순위 상관 .998~1.0, 상위 3개 일치(2026-12-05, 후보 30·입력 256, 질의 4개). 변환본은 모델 스냅샷별 폴더에
    임시 폴더로 만든 뒤 이름을 바꿔 넣는다(저장이 도중에 끊겨도 반쯤 파일을 읽지 않게).
    lean=True 면 이미 있는 변환본을 transformers·torch 없이 싣는다(_lean_ready 가 참일 때만)."""

    def __init__(self, device, max_length, lean=False):
        import numpy as np
        import openvino as ov
        self.np, self.max_length, self.lean = np, max_length, lean
        snapshot, out = _openvino_paths()
        xml = out / 'model.xml'
        if lean:
            self.tokenizer = _file_tokenizer(snapshot, max_length)
        else:
            from transformers import AutoTokenizer
            self.tokenizer = AutoTokenizer.from_pretrained(RERANK_MODEL, local_files_only=True)
        if not lean and not xml.exists():
            import torch
            from transformers import AutoModelForSequenceClassification
            source = AutoModelForSequenceClassification.from_pretrained(RERANK_MODEL, local_files_only=True).eval()
            example = self.tokenizer(['q'], ['d'], truncation=True, max_length=max_length, padding='max_length', return_tensors='pt')
            with torch.no_grad():
                converted = ov.convert_model(source, example_input={'input_ids': example['input_ids'],
                                                                     'attention_mask': example['attention_mask']})
            tmp = out.with_name(f'{out.name}.tmp{os.getpid()}')
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True)
            ov.save_model(converted, str(tmp / 'model.xml'), compress_to_fp16=True)
            shutil.rmtree(out, ignore_errors=True)
            os.replace(tmp, out)
        core = ov.Core()
        model = core.read_model(str(xml))
        model.reshape({inp.get_any_name(): [-1, max_length] for inp in model.inputs})
        self.compiled = core.compile_model(model, device, {'PERFORMANCE_HINT': 'LATENCY',
                                                           'CACHE_DIR': str(_openvino_dir() / 'openvino-cache')})

    def _encode(self, pairs):
        if self.lean:
            enc = self.tokenizer.encode_batch(list(pairs))
            return [self.np.array(rows, dtype='int64') for rows in ([e.ids for e in enc], [e.attention_mask for e in enc])]
        enc = self.tokenizer([q for q, _ in pairs], [t for _, t in pairs], truncation=True,
                             max_length=self.max_length, padding='max_length', return_tensors='np')
        return [enc['input_ids'].astype('int64'), enc['attention_mask'].astype('int64')]

    def predict(self, pairs, batch_size=16):
        ids, mask = self._encode(pairs)
        # 출력은 다음 계산이 같은 자리를 다시 쓸 수 있어 조각마다 베껴 둔다
        return self.np.concatenate([self.np.asarray(self.compiled([ids[i:i + OV_BATCH], mask[i:i + OV_BATCH]])[0]).reshape(-1).copy()
                                    for i in range(0, len(ids), OV_BATCH)])


class Reranker:
    # 2026-10-21: ThreadingHTTPServer 가 요청마다 스레드를 띄워 mps 위에서 predict 가 동시에 돌면
    # Metal 'failed assertion _status < MTLCommandBufferStatusCommitted' 로 프로세스가 죽었다(동시 16요청 재현).
    # 재순위기가 여럿인 프로세스(시험의 Engine 여럿)에서도 예측은 한 번에 하나다 — 인스턴스마다 전용 스레드가 있어도 같은 장치를 쓴다.
    predict_lock = threading.Lock()
    """한국어 재순위기(KURE-Reranker-nano, 149M). 후보 30개 질의당 약 0.25초(mps).
    재순위 순위와 들어온 결합 순위를 RRF k=10 으로 섞는다 — 재순위 점수만 쓰면 정확한 복합명사 질의에서
    결합 순위보다 떨어졌다(MRR .576→.520). 적재 전·실패 시 None(결합 순위 그대로).

    적재·예측은 전용 스레드 하나에서만 한다. 요청 스레드마다 예측하면 mps 에서는 동시 실행으로 프로세스가 죽었고
    (2026-10-21, Metal 'failed assertion'), 윈도우 CPU 에서는 요청 스레드마다 계산 스레드 묶음이 새로 생겨 하루 만에
    수백 개로 늘었다(2026-12-05, 717개). 예산(RERANK_BUDGET) 안에 드는 상위 후보만 재순위하고, 앞 예측이 아직
    돌고 있으면 기다리지 않는다."""

    def __init__(self):
        self.model = None
        self.error = None
        self.backend = None
        self.pair_s = None          # 후보 한 쌍 예측에 걸리는 초(적재 때 재고 예측마다 갱신)
        self.measured = 0.0
        self.busy = threading.Lock()
        self.worker = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='rerank')
        self.worker.submit(self._load)

    def _load_lean(self):
        """OpenVINO 변환본이 있고 그래픽 장치가 보이면 torch·sentence_transformers 를 싣지 않는다. 계산은 OpenVINO 가 하는데도
        둘을 실으면 적재가 3초에서 20초로, 확보 메모리가 0.7GB 늘어난다(2026-12-26). 못 하면 False — 지금까지의 길로
        싣고, 실패였으면 이유를 남긴다."""
        try:
            gpu = _openvino_gpu() if _lean_ready() else None
            if not gpu:
                return False
            maxlen = RERANK_MAXLEN or 256
            with self.predict_lock:
                model = _OpenVinoReranker(gpu, maxlen, lean=True)
                # 이 길은 색인·벡터를 싣는 도중에 끝난다. CPU 를 다투면 쌍당 시간이 열 배로 부풀어(회수 5개와 겹쳤을 때 556ms,
                # 평소 45ms) 재순위할 후보가 줄거나 10분간 건너뛰므로, 느리면 더 재어 가장 빠른 값을 쓴다.
                self._measure(model, maxlen, tries=5)
            self._publish(model, 'openvino-' + gpu)
            if self.pair_s > SLOW_PAIR:
                self.measured = 0.0   # 그래도 느리면 다음 요청 때 바로 다시 잰다(RERANK_REMEASURE 를 기다리지 않는다)
            return True
        except Exception as exc:  # noqa: BLE001
            reason = ' '.join(str(exc).split())[:300]   # OpenVINO 오류는 여러 줄이다
            sys.stderr.write(f'sb_recalld: reranker without torch failed, loading torch: {type(exc).__name__}: {reason}\n')
            return False

    def _measure(self, model, maxlen, tries=1):
        probe = [('기준 확인', '기록 ' * maxlen)] * 2
        model.predict(probe, batch_size=16)   # 첫 예측은 준비 비용이 섞여 버리고 두 번째로 잰다
        took = []
        while len(took) < tries and (not took or min(took) > SLOW_PAIR):
            began = time.perf_counter()
            model.predict(probe, batch_size=16)
            took.append((time.perf_counter() - began) / len(probe))
        self.pair_s = min(took)

    def _publish(self, model, backend):
        self.backend, self.measured = backend, time.time()
        self.model = model   # 쌍당 시간을 잰 뒤에야 내놓는다 — 그 전 요청이 예산 없이 후보를 다 넘기지 않게

    def _load(self):
        try:
            os.environ.setdefault('HF_HUB_OFFLINE', '1')
            if self._load_lean():
                return
            from sentence_transformers import CrossEncoder
            import torch
            device = 'mps' if torch.backends.mps.is_available() else 'cpu'
            maxlen = RERANK_MAXLEN or (512 if device == 'mps' else 256)
            model, backend = None, 'torch-' + device
            gpu = _openvino_gpu() if device == 'cpu' and RERANK_DEVICE in ('auto', 'openvino') else None
            # 모델 생성(가중치를 장치로 옮김)도 다른 재순위기의 예측과 겹치면 mps 에서 프로세스가 죽는다(시험에서 재현) —
            # 생성부터 측정까지 한 잠금 안에서 한다.
            with self.predict_lock:
                if gpu:
                    try:
                        model, backend = _OpenVinoReranker(gpu, maxlen), 'openvino-' + gpu
                    except Exception as exc:  # noqa: BLE001 — 변환·컴파일 실패면 torch CPU 로 돌고 이유는 남긴다
                        sys.stderr.write(f'sb_recalld: openvino reranker failed, using torch: {type(exc).__name__}: {exc}\n')
                if model is None:
                    if device == 'cpu' and RERANK_THREADS > 0:
                        torch.set_num_threads(RERANK_THREADS)
                    model = CrossEncoder(RERANK_MODEL, device=device, max_length=maxlen, local_files_only=True)
                self._measure(model, maxlen)
            self._publish(model, backend)
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)[:300]

    def _predict(self, pairs):
        model = self.model
        if model is None:
            return None
        with self.predict_lock:   # 잠금을 기다린 시간은 쌍당 시간에 넣지 않는다
            began = time.perf_counter()
            scores = model.predict(pairs, batch_size=16)
            self.pair_s = (time.perf_counter() - began) / len(pairs)
        self.measured = time.time()
        return scores

    def _remeasure(self, pairs):
        if self.busy.acquire(blocking=False):
            self.worker.submit(self._predict, pairs).add_done_callback(lambda _f: self.busy.release())

    def order(self, query, ids, texts, deadline=None):
        """deadline(time.perf_counter 기준)을 주면 그때까지 남은 시간으로 예산·대기를 줄인다."""
        if self.model is None or len(ids) < 2:
            return None
        worker = getattr(self, 'worker', None)
        if worker is None:   # 시험용 가짜 모델(예산·전용 스레드 없이 바로 예측)
            return self._blend(ids, self.model.predict([(query, t) for t in texts], batch_size=16))
        left = RESPONSE_DEADLINE if deadline is None else deadline - time.perf_counter()
        # 자동 예산은 남은 시간의 절반 — 고정 예산처럼 대기 여유를 2배 둔다. 남은 시간을 다 채우면 한 쌍이 측정보다
        # 조금만 느려도 대기를 넘겨 재순위를 통째로 버린다(같은 PC에서 한 쌍이 40~249ms로 흔들렸다).
        budget = max(0.0, left / 2 if RERANK_BUDGET is None else min(RERANK_BUDGET, left))
        k = min(len(ids), int(budget / max(self.pair_s or 0.0, 1e-6)))
        pairs = [(query, t) for t in texts]
        if k < 2:
            if time.time() - self.measured > RERANK_REMEASURE:
                self._remeasure(pairs[:2])
            return None
        if not self.busy.acquire(blocking=False):
            return None
        future = worker.submit(self._predict, pairs[:k])
        future.add_done_callback(lambda _f: self.busy.release())
        try:
            scores = future.result(timeout=max(0.0, left if RERANK_BUDGET is None else min(RERANK_BUDGET * 2, left)))
        except concurrent.futures.TimeoutError:
            return None
        return self._blend(ids[:k], scores) + ids[k:]

    @staticmethod
    def _blend(ids, scores):
        rank = {i: r for r, i in enumerate(sorted(range(len(ids)), key=lambda i: -float(scores[i])), 1)}
        blended = [1 / (11 + i) + 1 / (10 + rank[i]) for i in range(len(ids))]   # ids 는 결합 순위대로 들어온다
        return [ids[i] for i in sorted(range(len(ids)), key=lambda i: -blended[i])]


def fuse(lexical, vector, lex_weight=LEX_WEIGHT):
    """점수 결합(이론 최소 0 정규화). lexical·vector: [(id, 점수)] 높을수록 관련."""
    def norm(pairs):
        # 2026-10-21: 최소 0 정규화는 벡터 후보 30개가 모두 0.9 안팎이 돼 키워드에서만 잡힌 1~3위 기록이 30위 밖으로 밀렸다.
        # 후보 안 최소~최대로 펴면 A/B 30과제 원본 top-5 16→22, 실사용 60턴 정답 재현율 .329→.305(-2건). SB_RECALLD_FUSE_NORM=zero 로 되돌린다.
        if FUSE_NORM == 'zero':
            top = max((s for _, s in pairs), default=0)
            return {i: (s / top if top > 0 else 0.0) for i, s in pairs}
        if not pairs:
            return {}
        lo, hi = min(s for _, s in pairs), max(s for _, s in pairs)
        return {i: ((s - lo) / (hi - lo) if hi > lo else 1.0) for i, s in pairs}
    ln, vn = norm(lexical), norm(vector)
    score = {i: lex_weight * ln.get(i, 0.0) + (1 - lex_weight) * vn.get(i, 0.0) for i in set(ln) | set(vn)}
    return sorted(score, key=lambda i: (-score[i], i))


def _json_strings(value):
    if not isinstance(value, str) or not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [item for item in parsed if isinstance(item, str) and item] if isinstance(parsed, list) else []


class Engine:
    def __init__(self):
        import sb_fts_ko
        self.ko = sb_fts_ko
        self.ko._tokenizer()
        # 분석기를 만드는 동안(1.3초)과 첫 분석(2.3초)은 다른 스레드가 통째로 멈춘다(GIL). 그사이 온 게이트 훅에 답할 틈을 준다
        time.sleep(0.05)
        self.nouns('형태소 분석기 준비')   # Kiwi 는 첫 분석 때 모델을 읽는다(약 3초) — 첫 회수가 떠안지 않게 기동 때 끝낸다
        self.lock = threading.Lock()
        self.last_sync = self.last_full = 0.0
        self.df, self.n_docs, self.df_max_id = Counter(), 1, 0
        self._startup_sync()
        self.vectors = _vectors() if HYBRID else None
        self.reranker = Reranker() if HYBRID and os.environ.get('SB_RECALLD_RERANK', '1') == '1' else None
        self.intent, self.intent_mtime = None, 0.0
        self._load_intent()

    def _load_intent(self):
        """질의 의도 판정기(sb_intent) — 모델 파일이 바뀌면 다시 읽는다. SB_RECALLD_INTENT=0 이면 끈다."""
        if os.environ.get('SB_RECALLD_INTENT', '1') == '0':
            self.intent = None
            return
        try:
            import sb_intent
            path = sb_intent.model_path()
            m = os.path.getmtime(path)
            if m != self.intent_mtime:
                self.intent, self.intent_mtime = sb_intent.load(path), m
        except (OSError, ImportError):
            self.intent = None

    def _startup_sync(self):
        """기동 동기화. 문서가 든 색인이 이미 있으면 그 색인으로 바로 회수하고, 전체 검사(Kiwi 판이 바뀌었으면 재구축)는
        뒤에서 돈다. 재구축은 한 트랜잭션(WAL)이라 끝날 때까지 회수는 이전 색인을 읽는다. 색인이 없거나 비었으면 다 만든 뒤 받는다.
        2026-12-05: 키트 갱신으로 Kiwi 판이 바뀐 윈도우 PC에서 기동 재구축(맥 사본 137초)을 기다리느라 회수가 매번 10초 넘게 걸렸다."""
        try:
            self._load_df()
        except (sqlite3.Error, ValueError):   # 색인 파일이 없거나 못 읽음(경로 설정 오류는 아래 동기화가 기록하고 계속 서비스)
            self.df_max_id = 0
        if self.df_max_id <= 0:
            return self.sync(force=True)
        self.last_sync = time.time()   # 뒤 전체 검사가 끝나기 전 요청이 따로 동기화를 띄우지 않게
        threading.Thread(target=self._sync_now, kwargs={'force': True}, daemon=True).start()

    def sync(self, force=False):
        """force=True(기동 시)만 요청 전에 끝낸다. 평소에는 백그라운드 스레드 하나로 돌리고 즉시 돌아간다."""
        if force:
            return self._sync_now(force=True)
        if time.time() - self.last_sync < SYNC_EVERY or self.lock.locked():
            return
        threading.Thread(target=self._sync_now, daemon=True).start()

    def _sync_now(self, force=False):
        if not self.lock.acquire(blocking=force):
            return
        try:
            if force or time.time() - self.last_sync >= SYNC_EVERY:
                began, mode, rows = time.time(), 'append', 0
                try:
                    if force or time.time() - self.last_full >= FULL_SYNC_EVERY:
                        mode = 'full'
                        self.last_full = time.time()   # 실패해도 다음 전체 검사는 한 주기 뒤(17초짜리를 2분마다 되풀이하지 않게)
                        self.ko.ensure_current(verify=True)   # 원장 지문을 믿지 않고 모든 행을 대조한다
                        self._load_df()
                    else:
                        result = self.ko.append_new()
                        rows = result.get('indexed', 0)
                        if result.get('full'):   # 색인을 통째로 다시 만들었으면 df도 다시 센다
                            mode = 'rebuild'
                            self._load_df()
                            self.last_full = time.time()
                        else:
                            self._add_new_df()
                    if not force:
                        self._load_intent()   # 야간에 다시 학습한 판정기 모델을 읽는다(모델 파일이 있을 때만, PR #11)
                    # 느린 회수가 동기화와 겹쳤는지 훅 기록과 대조할 수 있게 동기화마다 시작 시각·걸린 시간을 남긴다
                    sys.stderr.write(f'sb_recalld: sync mode={mode} rows={rows} start={began:.1f} '
                                     f'took={time.time() - began:.2f}s\n')
                except Exception as exc:  # noqa: BLE001 — 회수는 계속 서비스하고 다음 주기에 다시 한다
                    sys.stderr.write(f'sb_recalld: sync failed: {type(exc).__name__}: {exc} start={began:.1f}\n')
                self.last_sync = time.time()
        finally:
            self.lock.release()

    def _load_df(self):
        """단어별 문서 빈도 — 드문 단어 판정용. 전체 다시 세기는 기록 25만 건에서 12초라 기동·전체 검사 때만 한다."""
        df = Counter()
        n = top = 0
        projects = set()
        with closing(self.ko.open_index(create=False)) as conn:
            for rowid, proj, body in conn.execute('SELECT rowid, project, body FROM ko_fts'):
                n += 1
                top = max(top, rowid)
                projects.add(proj or '')
                df.update(set((body or '').lower().split()))
        self.df, self.n_docs, self.df_max_id = df, max(1, n), top
        self.projects = frozenset(projects)   # 꼬리표 표기 변형(홈·대소문자·'_'/'-')을 같은 프로젝트 질의에 함께 넣는다

    def _add_new_df(self):
        """색인에 새로 들어온 기록(이 프로세스나 시간당 색인 잡이 넣은 것)만 df·꼬리표 목록에 더한다.
        수정·삭제로 생긴 차이는 다음 전체 검사(FULL_SYNC_EVERY)에서 바로잡힌다."""
        with closing(self.ko.open_index(create=False)) as conn:
            rows = conn.execute('SELECT rowid, project, body FROM ko_fts WHERE rowid > ? ORDER BY rowid',
                                (self.df_max_id,)).fetchall()
        for _rowid, _proj, body in rows:
            self.df.update(set((body or '').lower().split()))
        if rows:
            self.n_docs += len(rows)
            self.df_max_id = rows[-1][0]
            new = {proj or '' for _rowid, proj, _body in rows}
            if not new <= getattr(self, 'projects', frozenset()):
                self.projects = frozenset(getattr(self, 'projects', frozenset()) | new)

    def project_tags(self, project):
        """색인에 있는 꼬리표 중 project 와 같은 비교 키(sb_scope.project_key)인 것들 — project 자신 포함."""
        key = _project_key(project)
        tags = {project}
        if key:
            tags |= {t for t in getattr(self, 'projects', ()) if t and _project_key(t) == key}
        return sorted(tags)

    def nouns(self, text):
        ident = [w.lower() for w in re.findall(r'[A-Za-z0-9_]+(?:[._/-][A-Za-z0-9_]+)*', text)]
        kiwi = self.ko._kiwi
        if kiwi is None:
            return list(dict.fromkeys(self.ko.ko_query_tokens(text)))
        toks = ident + [t.form.lower() for t in kiwi.tokenize(text)
                        if (t.tag.startswith('NN') and t.tag != 'NNB') or t.tag in {'SL', 'SN', 'SH'}]   # NNB: 의존명사(거·것·수)
        return list(dict.fromkeys(toks))

    def _search(self, conn, match, project, limit):
        """bm25 상위 limit 건. MATCH·bm25 는 기록 대부분(운영 중앙 13만 건)을 훑어 비싸므로 같은 연결·같은 match 에서는
        한 번만 하고(임시 표), 프로젝트용·전체용 두 번째 호출이 그 번호·점수를 다시 쓴다. 본문은 뽑힌 행만 읽는다."""
        if not conn.in_transaction:
            conn.execute('BEGIN')   # 훑기와 본문 읽기가 같은 시점을 보게 한다(ro 연결 — 닫힐 때 끝난다)
        hits = 'hits_%08x' % zlib.crc32(match.encode('utf-8'))
        conn.execute('CREATE TEMP TABLE IF NOT EXISTS %s AS SELECT rowid AS r, bm25(ko_fts) AS s FROM ko_fts WHERE ko_fts MATCH ?' % hits,
                     (match,))
        sql, params = 'SELECT h.r, h.s FROM temp.%s h' % hits, []
        if project:
            tags = [project] if isinstance(project, str) else list(project)
            sql += ' JOIN ko_docs d ON d.obs_id = h.r WHERE d.project IN (%s)' % ','.join('?' * len(tags))
            params += tags
        top = conn.execute(sql + ' ORDER BY h.s, h.r LIMIT ?', [*params, limit]).fetchall()
        ids = [r for r, _s in top]
        full = {row[0]: row[1:] for row in conn.execute(
            'SELECT rowid, obs_id, project, body FROM ko_fts WHERE rowid IN (%s)' % ','.join('?' * len(ids)), ids)} if ids else {}
        return [(full[r][0], s, full[r][1], full[r][2]) for r, s in top if r in full]

    def recall(self, query, project, limit):
        began, laps = time.time(), [time.perf_counter()]

        def lap():   # 직전 지점부터 걸린 ms
            laps.append(time.perf_counter())
            return (laps[-1] - laps[-2]) * 1000
        self.sync()
        toks = self.nouns(query)
        spent = {'tok': lap()}
        if not toks:
            self._log_timing(query, toks, spent, {}, began, laps, 'none')
            return {'items': [], 'gate': {'matched': 0, 'coverage': 0.0, 'pass': False, 'judge_id': None,
                                          'vectors': self._vectors_state(False), 'rerank': False}, 'tokens': []}
        keep = set(sorted(toks, key=lambda t: self.df.get(t, 0))[:MATCH_TOKENS]) if 0 < MATCH_TOKENS < len(toks) else set(toks)
        match = ' OR '.join('"' + t.replace('"', '""') + '"' for t in toks if t in keep)
        width = max(limit * 2, CANDIDATES) if HYBRID else limit * 2
        if not FTS_SLOTS.acquire(timeout=FTS_WAIT):
            spent['fts'] = lap()
            self._log_timing(query, toks, spent, {}, began, laps, 'busy')
            return {'items': [], 'gate': {'matched': 0, 'coverage': 0.0, 'pass': False, 'judge_id': None,
                                          'vectors': 'busy', 'rerank': False, 'busy': True}, 'tokens': toks}
        try:
            with closing(self.ko.open_index(create=False)) as conn:
                rows = self._search(conn, match, self.project_tags(project), width) if project else []
                seen = {r[0] for r in rows}
                rows += [r for r in self._search(conn, match, None, width) if r[0] not in seen]
        finally:
            FTS_SLOTS.release()
        spent['fts'] = lap()
        lexical = rows
        clf = getattr(self, 'intent', None)
        # 판정기가 켜졌을 때만 질의 임베딩을 미리 만든다 — 벡터 검색도 같은 임베딩을 쓴다(꺼져 있으면 지금처럼 검색이 만든다)
        embed = getattr(self.vectors, 'embed', None) if (clf and getattr(self, 'vectors', None)) else None
        emb = embed(query) if embed else None
        spent['embed'] = lap()
        used = {}   # 계측: 이번 응답에 재순위기가 쓰였는가·단계별 ms(_hybrid 가 채운다)
        ranked = self._hybrid(query, lexical, used, emb, laps[0] + RESPONSE_DEADLINE) if HYBRID else None
        lap()
        if ranked:   # 보여줄 순서만 하이브리드 순서로 바꾸고, 판정은 아래에서 키워드 순서로 한다
            by_id = {r[0]: r for r in lexical}
            rows = [by_id.get(i, (i, 0.0, '', '')) for i in ranked]
        meta = self._meta(list(dict.fromkeys([r[0] for r in rows] + [r[0] for r in lexical])))
        # 판정 전에 거른다: 방금(20분 내) 생긴 실시간 관찰은 '회상'이 아니라 진행 중인 작업이다.
        # 판정 뒤에 거르면 판정은 그 기록으로 통과하고 주입은 무관한 기록이 되는 불일치가 생긴다(DOE S9).
        cutoff = (time.time() - FRESH_MINUTES * 60) * 1000
        dead = superseded_ids()   # 새 판으로 대체된 자동 메모리 옛 관측은 회수하지 않는다(2026-10-05)

        def keep(r):
            m = meta.get(r[0], {})
            return not (m.get('live') and m.get('epoch', 0) > cutoff) and r[0] not in dead
        pool = [r for r in rows if keep(r)]
        if ranked:   # 하이브리드 순서가 떨어뜨린 키워드 후보도 같은 프로젝트 몫을 채울 예비로 뒤에 둔다
            shown = {r[0] for r in pool}
            pool += [r for r in lexical if r[0] not in shown and keep(r)]
        counted = [t for t in toks if t not in TASK_WORDS]   # 판정은 주제 단어로만(검색에는 모두 씀)

        def judge_body(body):
            """이 본문만으로 주입 문턱을 넘는가 — 판정(1위 문서)과 같은 규칙."""
            if not counted:
                return 0, 0.0, False
            words = set((body or '').lower().split())
            hit = [t for t in counted if t in words]
            rare = (sum(1 for t in hit if self.df.get(t, 0) / self.n_docs < RARE_DF)
                    if self.n_docs >= 50 else len(hit))   # 기록이 적으면 빈도 비율이 무의미
            cov = len(hit) / len(counted)
            return len(hit), cov, gate_pass(len(hit), cov, rare)
        own = {}

        def passes(r):
            if r[0] not in own:
                own[r[0]] = judge_body(r[3])[2]
            return own[r[0]]
        pkey = _project_key(project)

        def same(r):
            return bool(pkey) and _project_key(r[2] or meta.get(r[0], {}).get('project', '')) == pkey
        # 2026-11-16 M3-T3: 재정렬이 같은 프로젝트 우선을 깼다(같은 프로젝트 후보 3건 이상인데 다른 프로젝트 주입 31.1%).
        # 몫은 주입되는 앞쪽 구간(share_window)에서 세고, 끌어올리는 기록은 그 자체로 주입 문턱을 넘어야 한다(11-16 검토 P1).
        rows = same_project_share(pool, project, limit, same, window=share_window(limit), eligible=passes)
        alive = [r for r in lexical if keep(r)]
        judge = alive[0] if alive else None
        if judge and not passes(judge) and os.environ.get('SB_RECALLD_GATE_ANY') == '1':
            # M3 Pro 리뷰 P1-3: project 쪽 1위가 약하면 문턱을 넘는 전역 후보가 있어도 gate 가 닫혀 훅이 전부 버렸다.
            # 켜면 실제로 반환되는 기록 중 키워드 순서로 처음 문턱을 넘는 것이 판정한다. 주입률(DOE)이 바뀌므로
            # 기본은 끔 — 그림자 재생으로 전후 gate 통과율·다른 프로젝트 주입률을 비교한 뒤 켠다.
            returned = {r[0] for r in rows}
            judge = next((r for r in alive if r[0] in returned and passes(r)), judge)
        matched, cov, gate = judge_body(judge[3]) if judge else (0, 0.0, False)
        intent, would_block = None, False
        if gate and clf and emb is not None:   # 단어는 겹쳐도 '일 질문'이 아니면(일반 지식·일상 질문) 주입하지 않는다(PR #11)
            try:
                import sb_intent
                intent = round(sb_intent.score(clf, emb), 3)
                would_block = intent < clf['threshold']
                # 기본은 관찰(shadow): 점수와 '막았을지'만 기록하고 주입은 그대로. enforce 일 때만 실제로 막는다.
                # 근거: 끝단 평가에서 무관 주입 0.28→0.03 대신 업무 정답@3 −0.025 — 실사용 로그로 확인한 뒤 켠다(2026-11-16).
                if os.environ.get('SB_RECALLD_INTENT_MODE', 'shadow') == 'enforce':
                    gate = not would_block
            except Exception:  # noqa: BLE001 — 판정기 오류는 기존 문턱 결과를 그대로 둔다
                intent = None
        lex_rank = {r[0]: n for n, r in enumerate(lexical, 1)}   # 계측: 키워드 후보 안 순위(판정은 이 순서의 첫 생존 문서)
        items = []
        for oid, score, proj, _body in rows:
            m = meta.get(oid, {})
            items.append({'id': oid, 'score': round(-score, 3), 'project': proj or m.get('project', ''),
                          'title': m.get('title', ''), 'date': m.get('date', ''),
                          'pass': passes((oid, score, proj, _body)),   # 이 기록 자체가 문턱을 넘는가(훅의 같은 프로젝트 우대 조건)
                          'lex_rank': lex_rank.get(oid)})
        g = {'matched': matched, 'coverage': round(cov, 2), 'pass': gate,
             'judge_id': judge[0] if judge else None,
             'vectors': self._vectors_state(bool(ranked)),
             'rerank': bool(ranked) and bool(used.get('rerank_used'))}
        if intent is not None:
            g['intent'], g['intent_block'] = intent, would_block
        spent['post'] = lap()
        self._log_timing(query, toks, spent, used, began, laps, g['vectors'])
        return {'items': items, 'gate': g, 'tokens': toks}

    @staticmethod
    def _log_timing(query, toks, spent, used, began, laps, vectors):
        """회수 한 번의 단계별 시간을 recalld 로그에 한 줄(질의 원문 없이 길이·토큰 수만). vec 에는 판정기가 꺼져 있을 때
        질의 임베딩이 들어 있다. 느린 회수가 어느 단계에서 시간을 쓰는지 보려고 남긴다(2026-12-01)."""
        ms = lambda key, source=spent: int(round(source.get(key, 0.0)))   # noqa: E731
        sys.stderr.write(
            f'sb_recalld: recall chars={len(query)} toks={len(toks)} tok={ms("tok")} fts={ms("fts")} '
            f'embed={ms("embed")} vec={ms("vec", used)} texts={ms("texts", used)} rerank={ms("rerank", used)} '
            f'post={ms("post")} total={int(round((laps[-1] - laps[0]) * 1000))} vectors={vectors} '
            f'reranked={int(bool(used.get("rerank_used")))} start={began:.1f}\n')

    def _vectors_state(self, used):
        """계측용 벡터 사용 표시 — none: 하이브리드가 꺼져 벡터가 아예 없음, on: 이번 응답 순서에 벡터 결합을 씀,
        off: 벡터가 켜져 있지만 이번 응답에는 못 씀(적재 전·갱신 중·오류·결과 없음 → 키워드 순서)."""
        if not HYBRID or getattr(self, 'vectors', None) is None:
            return 'none'
        return 'on' if used else 'off'

    def _hybrid(self, query, lexical, used=None, emb=None, deadline=None):
        """키워드 후보 + 벡터 후보 → 점수 결합 → 재순위 섞기. 벡터가 아직 없거나 실패하면 None(키워드 순서 유지).
        used(dict)를 주면 재순위기가 순서를 돌려줬는지(rerank — 실패·미적재면 False, 순서가 실제로 달라졌는지는 아님)를 적어 준다 — 계측용, 결과는 같다."""
        used = {} if used is None else used
        mark = time.perf_counter()
        vec = self.vectors.search(query, CANDIDATES, emb) if self.vectors else None
        used['vec'] = (time.perf_counter() - mark) * 1000
        if not vec:
            return None
        order = fuse([(r[0], -r[1]) for r in lexical[:CANDIDATES]], vec)[:CANDIDATES]
        mark = time.perf_counter()
        texts = self._texts(order)
        used['texts'] = (time.perf_counter() - mark) * 1000
        ids = [i for i in order if i in texts]
        mark = time.perf_counter()
        try:
            reordered = self.reranker.order(query, ids, [texts[i] for i in ids], deadline) if self.reranker else None
        except Exception:  # noqa: BLE001
            reordered = None
        used['rerank'] = (time.perf_counter() - mark) * 1000
        used['rerank_used'] = bool(reordered)
        return reordered or ids

    @staticmethod
    def _texts(ids):
        if not ids:
            return {}
        con = sqlite3.connect('file:%s?mode=ro' % Path(os.environ.get('SB_CLAUDE_MEM_DB') or sb_config.claude_mem_db()).as_posix(), uri=True, timeout=2)
        with closing(con):
            q = ('SELECT id, title, subtitle, narrative, facts, concepts FROM observations '
                 'WHERE id IN (%s)') % ','.join('?' * len(ids))
            out = {}
            for oid, title, subtitle, narrative, facts, concepts in con.execute(q, ids):
                fact_strings = _json_strings(facts)
                concept_strings = _json_strings(concepts)
                fields = [title or '', subtitle or '']
                if TEXT_VARIANT == 'B':
                    fields.extend(fact_strings)
                    fields.append(narrative or '')
                elif TEXT_VARIANT == 'C':
                    fields.extend([narrative or '', *fact_strings, *concept_strings])
                else:
                    fields.append(narrative or '')
                out[oid] = '\n'.join(fields)[:TEXT_MAX_CHARS]
            return out

    @staticmethod
    def _meta(ids):
        if not ids:
            return {}
        con = sqlite3.connect('file:%s?mode=ro' % Path(os.environ.get('SB_CLAUDE_MEM_DB') or sb_config.claude_mem_db()).as_posix(), uri=True, timeout=2)
        out = {}
        with closing(con):
            q = ('SELECT id, project, title, created_at, metadata, created_at_epoch FROM observations WHERE id IN (%s)'
                 % ','.join('?' * len(ids)))
            for oid, proj, title, created, md, epoch in con.execute(q, ids):
                sd = re.search(r'"session_date":"(\d{4}-\d{2}-\d{2})"', md or '')
                td = re.match(r'\[(\d{4}-\d{2}-\d{2})', title or '')
                imported = any(k in (md or '') for k in ('"kind":"import"', '"kind":"automemory-sync"', 'backfill'))
                out[oid] = {'project': proj, 'title': title or '', 'epoch': epoch or 0, 'live': not imported,
                            'date': (sd or td).group(1) if (sd or td) else (created or '')[:10]}
        return out


def superseded_ids():
    """automemory_state.json 의 supersedes(옛 판) + 삭제된 메모리 파일의 관측 id."""
    try:
        with open(sb_config.sb_path('index', 'automemory_state.json'), encoding='utf-8') as f:
            st = json.load(f)
    except (OSError, ValueError):
        return set()
    out = set()
    for entry in st.values():
        if isinstance(entry, dict):
            out.update(i for i in entry.get('supersedes', []) if isinstance(i, int))
            if entry.get('deleted_at'):
                out.update(i for i in entry.get('obs_ids', [entry.get('obs_id')]) if isinstance(i, int))
    return out


GATE_BODY_MAX = 32 * 1024 * 1024   # 훅 본문에는 마지막 답변(last_assistant_message)·도구 입력이 통째로 온다 — 넉넉히


def _gate_module():
    """회상 게이트 판정(hooks/recall_gate.py). 못 읽으면 None — 회수 서버는 그대로 돈다."""
    try:
        hooks = str(Path(__file__).resolve().parent.parent / 'hooks')
        if hooks not in sys.path:
            sys.path.append(hooks)   # 맨 뒤 — bin 의 모듈을 가리지 않는다
        import recall_gate
        return recall_gate
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f'sb_recalld: gate hook unavailable: {type(exc).__name__}\n')
        return None


def _env_header(value):
    """훅 설정 headers 의 '$변수' 가 치환된 값. 변수가 없으면 빈 값·헤더 없음·글자 그대로 중 무엇이 와도 '없음'으로 본다."""
    value = (value or '').strip()
    return '' if value.startswith('$') else value


def _same_dir(a, b):
    return os.path.normcase(os.path.realpath(os.path.expanduser(a))) == os.path.normcase(os.path.realpath(b))


class Server(ThreadingHTTPServer):
    request_queue_size = 128   # 기본 5 — 여러 세션의 훅이 한꺼번에 오면 연결이 거절돼 재시도로 0.5~1초씩 밀렸다
    # 윈도우의 SO_REUSEADDR 는 이미 듣고 있는 포트에도 또 붙게 한다(2026-12-25 확인). 그래서 '포트를 먼저 잡은 쪽만 산다'가
    # 통하지 않고 적재 중에 뜬 두 번째 서버(2GB)가 같은 포트를 나눠 가졌다. 맥·리눅스에서는 재기동 때 필요하다.
    allow_reuse_address = os.name != 'nt'


def serve(port, idle_hours):
    global DB
    DB = db_path()
    engine = None              # 포트를 먼저 잡고 나서 적재한다 — 이미 떠 있으면 Kiwi 적재 없이 바로 끝낸다
    started = time.time()
    state = {'last': started}
    ready = threading.Event()  # 적재 끝. 게이트 훅(POST)만 기다리지 않고 답한다
    gate = _gate_module()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # noqa: D401 — 조용히
            pass

        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _abandoned(self):
            """기다리는 동안 상대가 연결을 끊었나."""
            try:
                return bool(select.select([self.connection], [], [], 0)[0]) and not self.connection.recv(1, socket.MSG_PEEK)
            except (OSError, ValueError):
                return True

        def do_POST(self):
            """회상 게이트 HTTP 훅. 명령 훅과 같은 판정(recall_gate.respond)을 돌려준다. 할 말이 없거나 판정이 실패하면 {} —
            명령 훅이 아무것도 안 쓰고 exit 0 하는 것과 같다. 응답에는 판정 문구만 나가고 대화기록 내용·예외 문구는 나가지 않는다.
            브라우저가 남의 페이지에서 부르지 못하게: 전용 헤더가 있어야 하고(교차 출처면 사전 요청 OPTIONS 가 501 로 막힌다),
            이름을 127.0.0.1 로 돌려 놓은 페이지는 같은 출처라 헤더를 붙일 수 있으니 Host 도 본다."""
            host = (self.headers.get('Host') or '').rsplit(':', 1)[0].lower()
            if urllib.parse.urlparse(self.path).path != sb_config.GATE_HOOK_PATH or gate is None:
                return self._send(404, {'error': 'not found'})
            if host not in ('127.0.0.1', 'localhost') or self.headers.get(sb_config.GATE_HOOK_HEADER) != '1':
                return self._send(403, {'error': 'forbidden'})
            size = self.headers.get('Content-Length') or ''
            if not size.isdigit():
                return self._send(411, {'error': 'length required'})
            if int(size) > GATE_BODY_MAX:
                return self._send(413, {'error': 'too large'})
            state['last'] = time.time()   # 훅을 이 서버에 맡겼으니 훅이 오는 동안은 쓰는 중이다. 꺼지면 게이트가 조용히 빠진다
            # 표식(.needs)은 명령 훅 sb_recall 이 세션의 폴더에 쓴다. 폴더가 이 서버와 다르면 엉뚱한 표식을 보고 판정하게 되므로
            # 거절한다. 받은 경로는 견주기만 한다 — 헤더로 판정·정리 폴더를 바꿀 수 없다.
            for name, mine in (('Home', str(sb_config.home())), ('Gate-Dir', sb_config.sb_path('logs', 'recall-gate'))):
                theirs = _env_header(self.headers.get('X-SB-' + name))
                if theirs and not _same_dir(theirs, mine):
                    return self._send(409, {'error': 'different store'})
            try:
                self.connection.settimeout(10)   # 본문을 다 보내지 않는 상대에게 묶이지 않게
                raw = self.rfile.read(int(size)).decode('utf-8', 'replace')
            except OSError:
                return None
            out = None
            try:
                # 서버의 os.environ 은 서버를 띄운 세션의 것이라 넘기지 않는다 — 세션별 끄기는 헤더로만 받는다
                out = gate.respond(raw, {'SB_STOP_GATE': _env_header(self.headers.get('X-SB-Stop-Gate')) or '1'})
            except Exception as exc:  # noqa: BLE001 — 훅은 어떤 이유로도 작업을 막지 않는다
                sys.stderr.write(f'sb_recalld: gate hook failed: {type(exc).__name__}\n')
            return self._send(200, out or {})

        def do_GET(self):
            state['last'] = time.time()
            if not ready.is_set():
                ready.wait()
                if self._abandoned():   # 적재 중에 포기한 요청이 쌓였다가 한꺼번에 검색 자리를 차지하지 않게
                    return None
            url = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(url.query)
            if url.path == '/shutdown':   # 로컬 전용(127.0.0.1 바인드) — sb_recalld.py stop
                self._send(200, {'ok': True, 'pid': os.getpid()})
                threading.Thread(target=httpd.shutdown, daemon=True).start()
                return
            if url.path == '/health':
                # gate_hook·home: 설치기·점검이 이 서버가 게이트 훅을 받을 수 있는지(옛 코드로 떠 있지 않은지) 본다
                v, rr = getattr(engine, 'vectors', None), getattr(engine, 'reranker', None)
                vec = v.health() if v else {'vectors': False, 'vectors_error': None,
                                            'vectors_age_s': None, 'vectors_next_retry_s': None}
                return self._send(200, dict({'ok': True, 'pid': os.getpid(), 'db': DB, 'hybrid': HYBRID, 'started': started,
                                             'gate_hook': gate is not None, 'home': str(sb_config.home())}, **vec,
                                            reranker=bool(rr and rr.model is not None), reranker_error=rr and rr.error,
                                            reranker_backend=rr and rr.backend,
                                            reranker_pair_ms=rr and rr.pair_s and round(rr.pair_s * 1000),
                                            reranker_budget_s=RERANK_BUDGET, response_deadline_s=RESPONSE_DEADLINE))
            if url.path == '/recall':
                try:
                    q = (qs.get('q') or [''])[0][:500]
                    project = (qs.get('project') or [''])[0]
                    limit = max(1, min(20, int((qs.get('limit') or ['5'])[0])))
                    return self._send(200, dict(engine.recall(q, project, limit), db=DB))
                except Exception as exc:  # noqa: BLE001
                    return self._send(500, {'error': str(exc)[:300]})
            if url.path in ('/vectors', '/keywords'):   # sb search 가 빌려 쓴다(borrow)
                try:
                    if (qs.get('db') or [''])[0] != DB or (qs.get('index') or [''])[0] != index_path():
                        return self._send(409, {'error': 'different store'})
                    q, projects = (qs.get('q') or [''])[0], qs.get('project') or None
                    limit = max(1, min(1000, int((qs.get('limit') or ['20'])[0])))
                    if url.path == '/keywords':
                        engine.ko.ensure_current()   # sb search 는 방금 저장·수정한 기록도 보여야 한다(직접 읽을 때와 같은 계약). 원장 지문이 같으면 바로 끝난다
                        return self._send(200, {'items': engine.ko.search_ko(q, limit, projects=projects)})
                    v = getattr(engine, 'vectors', None)
                    if not v or getattr(v, 'source', None) != 'claude-mem':
                        return self._send(404, {'error': 'no native vectors'})
                    return self._send(200, {'items': v.search(q, limit, projects=projects)})
                except Exception as exc:  # noqa: BLE001
                    return self._send(500, {'error': str(exc)[:300]})
            return self._send(404, {'error': 'not found'})

    try:
        httpd = Server(('127.0.0.1', port), Handler)
    except OSError:
        return 0   # 이미 떠 있음(포트 사용 중)
    # 적재(수 초~수십 초) 동안에도 게이트 훅은 바로 답한다 — 연결만 받고 답이 없으면 훅이 제한 시간까지 매달린다.
    # 나머지 요청은 ready 를 기다린다(적재 중에는 is_up() 이 False 인 예전 동작 그대로).
    server = threading.Thread(target=httpd.serve_forever, daemon=True)
    server.start()
    engine = Engine()
    ready.set()
    run = Path(sb_config.sb_path('run'))
    run.mkdir(parents=True, exist_ok=True)
    (run / 'recalld.json').write_text(json.dumps({'pid': os.getpid(), 'port': port, 'started': time.time()}), encoding='utf-8')

    def reaper():
        last_relabel = 0.0
        while True:
            time.sleep(60)
            if time.time() - state['last'] > idle_hours * 3600:
                httpd.shutdown()
                return
            engine.sync()   # 오래 쉰 뒤 첫 질의가 밀린 색인과 겹쳐 시간 초과가 나지 않게 미리 따라간다(2026-12-25)
            if getattr(engine, 'vectors', None):   # 조용한 시간에는 질의가 없으니 질의만 기다리지 않는다
                engine.vectors.maybe_refresh()
            if time.time() - last_relabel >= 3600:   # 한 시간마다: 업무 폴더에 섞인 도구 작업 기록 자동 분리(설정 있을 때만)
                last_relabel = time.time()
                try:
                    import contextlib
                    import io
                    import sb_relabel
                    cfg = sb_relabel.auto_config()
                    if cfg and cfg.get('work_projects'):
                        with contextlib.redirect_stdout(io.StringIO()):
                            sb_relabel.auto_env(cfg['work_projects'], cfg.get('to') or 'secondbrain-kit', since_hours=24,
                                                extra_pattern=cfg.get('extra_env_pattern'))
                except Exception:  # noqa: BLE001
                    pass
                try:   # 실시간 관찰기가 옮겨 적은 실명 가리기(SQLite만 — 벡터는 야간 pii 단계)
                    import sb_memory
                    import sb_pii_sweep
                    mask = sb_memory._pii_masker()
                    if mask is not None and any(sb_pii_sweep.sweep_sqlite(mask).values()):
                        engine.ko.build(full=True)
                except Exception:  # noqa: BLE001
                    pass
    threading.Thread(target=reaper, daemon=True).start()
    while server.is_alive():   # 나눠 기다린다 — 윈도우에서 한 번에 join 하면 Ctrl+C 를 못 받는다
        server.join(1)
    return 0


def query(text, project, limit, as_json, port=None):
    """sb recall — 상주 서버로 0.1초대 조회(없으면 띄우고 최대 15초 기다린다)."""
    if not ensure_running(port):
        deadline = time.time() + 15
        while time.time() < deadline and not is_up(port):
            time.sleep(0.5)
    url = base_url(port) + '/recall?' + urllib.parse.urlencode({'q': text, 'project': project, 'limit': str(limit)})
    try:
        with urllib.request.urlopen(sb_config.fail_fast(url), timeout=10) as r:
            d = json.loads(r.read().decode('utf-8'))
    except (OSError, HTTPException, ValueError) as exc:   # 꺼짐·적재 중·바쁨. 오류 자취 대신 무엇을 하면 되는지 알린다
        print('[recall] 회수 서버가 답하지 않습니다(%s). 방금 띄웠으면 30초쯤 뒤에 다시 실행하고, 계속 이러면 sb health 로 봅니다.\n'
              "         서버 없이 찾기: sb search '<검색어>' --global --no-vector" % str(getattr(exc, 'reason', exc))[:120], file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(d, ensure_ascii=False))
        return 0
    g = d['gate']
    print('[recall] project=%s 일치 명사 %d개·커버리지 %.0f%% → %s  (본문: get_observations([ID]) / 기간: sb timeline)'
          % (project or 'ALL', g['matched'], g['coverage'] * 100, '관련 있음' if g['pass'] else '약함(표현을 바꿔 다시)'))
    # 보여주는 순서: 현재 프로젝트 먼저, 그 안에서 최신판 먼저 — 낡은 판이 맨 위에 오던 문제(2026-10-05).
    # 관련도 판정은 서버가 점수 1위로 이미 끝냈다.
    items = sorted(d['items'], key=lambda it: (bool(project) and it.get('project') == project, it.get('date') or ''),
                   reverse=True)
    for it in items:
        print('- #%d %s %s · %s' % (it['id'], it['date'], it['project'], it['title'][:110]))
    return 0


STAGE_MARGIN = 0.5   # 키워드·벡터 단계가 응답 마감에서 먼저 쓰는 시간(그 PC 평소 0.3~0.5초)


def rerank_bench(timeout=900):
    """설치기·점검용: 재순위기를 이 프로세스에서 적재해 장치·한 쌍 시간·회수 한 번에 재순위할 후보 수를 돌려준다.
    OpenVINO 장치면 이때 모델 변환·컴파일 캐시가 만들어져 회수 서버의 첫 기동이 빨라진다."""
    r = Reranker()
    end = time.time() + timeout
    while r.model is None and r.error is None and time.time() < end:
        time.sleep(0.5)
    r.worker.shutdown(wait=False)
    out = {'ok': r.model is not None, 'backend': r.backend, 'error': r.error, 'budget_s': RERANK_BUDGET,
           'deadline_s': RESPONSE_DEADLINE, 'pair_ms': None, 'candidates': 0, 'all_s': None}
    if r.model is not None and r.pair_s:
        avail = (RESPONSE_DEADLINE - STAGE_MARGIN) / 2   # Reranker.order 의 자동 예산과 같은 식(남은 시간의 절반)
        avail = avail if RERANK_BUDGET is None else min(RERANK_BUDGET, avail)
        out.update(pair_ms=round(r.pair_s * 1000), candidates=max(0, min(CANDIDATES, int(avail / r.pair_s))),
                   all_s=round(CANDIDATES * r.pair_s, 2))
    elif r.model is None and not r.error:
        out['error'] = 'timeout loading reranker'
    return out


def bench_line(out):
    if not out['ok']:
        return '재순위기 적재 실패: %s' % (out.get('error') or '?')
    budget = '자동(응답 마감 %.0f초까지 남은 시간의 절반)' % out['deadline_s'] if out['budget_s'] is None else '%.1f초' % out['budget_s']
    return '%s, 한 쌍 %sms, 후보 %d개 모두 %s초 → 회수 한 번에 상위 %d개 재순위(예산 %s)' % (
        out['backend'], out['pair_ms'], CANDIDATES, out['all_s'], out['candidates'], budget)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=('serve', 'ensure', 'status', 'query', 'stop', 'rerank-bench'))
    ap.add_argument('text', nargs='?', default='')
    ap.add_argument('--project', help='기본: 현재 폴더 이름(claude-mem project). SB_RECALL_ROOT_PROJECT=1 이면 워크스페이스 루트 폴더 이름')
    ap.add_argument('--global', dest='glob', action='store_true')
    ap.add_argument('--limit', type=int, default=8)
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--port', type=int, default=PORT)
    ap.add_argument('--idle-hours', type=float, default=float(os.environ.get('SB_RECALLD_IDLE_HOURS', '6')))
    a = ap.parse_args()
    if a.cmd == 'query':
        if a.glob:
            project = ''
        elif a.project:
            project = a.project
        elif os.environ.get('SB_RECALL_ROOT_PROJECT', '0') == '1':   # 하위 폴더에서도 워크스페이스 루트 이름으로(기본 끔)
            import sb_scope
            project = sb_scope.memory_project(os.getcwd())
        else:
            project = os.path.basename(os.path.normpath(os.getcwd()))
        return query(a.text, project, a.limit, a.json, a.port)
    if a.cmd == 'stop':
        try:
            urllib.request.urlopen(sb_config.local(base_url(a.port) + '/shutdown'), timeout=3).read()
            print('stopped')
        except Exception:  # noqa: BLE001
            print('not running')
        return 0
    if a.cmd == 'rerank-bench':
        out = rerank_bench()
        if a.json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(bench_line(out))
        return 0 if out['ok'] else 1
    if a.cmd == 'serve':
        return serve(a.port, a.idle_hours)
    if a.cmd == 'ensure':
        up = ensure_running(a.port)
        print('up' if up else 'starting')
        return 0
    print('up' if is_up(a.port) else 'down')
    return 0


if __name__ == '__main__':
    sys.exit(main())
