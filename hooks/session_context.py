#!/usr/bin/env python3
"""SessionStart 훅 — 이 scope 의 재개 브리핑(채택 사실·미결)을 세션 컨텍스트에 넣는다.

Claude Code 와 Codex 가 같은 스크립트를 쓴다: `session_context.py --harness claude|codex`.
입력: stdin 훅 JSON(cwd 사용). 출력: hookSpecificOutput.additionalContext.
어떤 오류도 세션 시작을 막지 않는다(항상 exit 0). 끄기: SB_SESSION_CONTEXT=0.

계측(2026-11-17): logs/injection.jsonl 한 줄에 층별로 무엇을 실었는지 따로 남긴다 — l2_keys(채택 사실 fact_key, 값 없음)·
l2_total·l1_ids(미결 id)·l1_total·l3_titles(규칙 제목 수)·l3_total·corrections(교정 후보 수). 주입 내용은 그대로.
끄기: SB_RECALL_TRACE=0(회수 훅 계측과 같은 스위치).
"""
import argparse
import datetime as _dt
import json
import os
import sys
from pathlib import Path

# Windows 기본 코드페이지(cp949)로 읽으면 한국어 프롬프트가 깨져 회수가 전부 빗나간다 — 훅 입출력은 UTF-8 고정.
for _s in (sys.stdin, sys.stdout):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'bin'))


LAYERS = {}   # 계측: 이번 브리핑이 실은 층별 내용(키·id 만) — build 가 채우고 main 이 기록한다


def _note_layers(text: str, b: dict) -> None:
    """브리핑 본문에 실제로 실린 L2 fact_key·L1 미결 id 를 적는다(예산으로 잘린 뒤의 본문 기준). 실패해도 브리핑은 그대로."""
    try:
        LAYERS.clear()
        state_keys = [str(i.get('fact_key')) for i in b.get('items', []) if i.get('section') == 'state']
        loop_ids = [str(i.get('loop_id')) for i in b.get('items', []) if i.get('section') == 'track']
        LAYERS['l2_keys'] = [k for k in state_keys if ('  · %s = ' % k) in text]
        LAYERS['l2_total'] = len(state_keys)
        LAYERS['l1_ids'] = [i for i in loop_ids if ('  · [%s] ' % i) in text]
        LAYERS['l1_total'] = len(loop_ids)
    except Exception:  # noqa: BLE001
        LAYERS.clear()


def build(cwd: str):
    import sb_config  # noqa: F401  (경로 기본값 확인용)
    from sb_scope import resolve_scope_id, loop_matches_scope

    scope_id, method, _ = resolve_scope_id(cwd)
    out, shown, omitted, used_briefing = [], 0, 0, False
    LAYERS.clear()
    if scope_id and os.environ.get('SB_STATE_BRIEFING', '1') == '1':
        try:
            import sb_briefing
            b = sb_briefing.briefing(scope_id)
            shown = len(b.get('items', []))
            if b.get('text') and (shown or b.get('waiting')):  # 채택 사실·미결이 하나도 없으면 주입하지 않는다
                out.append(b['text'])
            omitted = b.get('omitted', 0)
            used_briefing = True
            _note_layers(out[0] if out else '', b)
        except Exception:
            used_briefing = False
    if scope_id and not used_briefing:
        import sb_config
        lp = Path(os.environ.get('SB_LOOPS_PATH') or sb_config.sb_path('loops', 'loops.jsonl'))
        loops = []
        if lp.exists():
            for line in lp.read_text(encoding='utf-8').splitlines():
                try:
                    loops.append(json.loads(line))
                except ValueError:
                    pass
        mine = [l for l in loops if l.get('status') in ('open', 'waiting_external')
                and loop_matches_scope(l.get('project'), scope_id)]
        mine.sort(key=lambda l: ({'high': 0, 'medium': 1, 'low': 2}.get(l.get('value'), 3),
                                 not l.get('next_review'), l.get('next_review') or '', l['id']))
        total = len(mine)
        omitted, mine = max(0, len(mine) - 3), mine[:3]
        shown = len(mine)
        LAYERS.clear()
        LAYERS.update(l2_keys=[], l2_total=0, l1_ids=[str(l.get('id')) for l in mine], l1_total=total)
        if mine:
            out.append('📌 이 scope(%s) 미결 %d건:' % (scope_id, len(mine)))
            for l in mine:
                out.append('  · [%s] %s' % (l['id'], l['title'][:70]))
                if l.get('next_action'):
                    out.append('    → 다음 한 수: %s' % l['next_action'][:60])
                if l.get('next_review'):
                    out.append('    ⏰ 다음 노출: %s (갱신: sb loops set-action %s "...")' % (l['next_review'], l['id']))
    return '\n'.join(out).strip(), scope_id, method, shown, omitted, used_briefing


CORRECTION_DAYS = 7
CORRECTION_MAX = 3


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def correction_lines(cwd: str) -> list:
    """세션 중 알림을 못 받고 끝난 교정 후보(hooks/sb_correction.py 대기열)를 다음 세션 시작에 한 번 보여 준다(2026-10-21).
    판정은 백그라운드라 세션이 먼저 끝나면 같은 세션 다음 프롬프트 알림(sb_recall)을 못 받는다.
    같은 폴더·최근 7일·최대 3건, 세션 중 이미 알린 것(*.corr.json notified)과 이미 브리핑한 것은 뺀다."""
    import glob
    import time
    import sb_config
    queue = os.environ.get('SB_CORRECTION_QUEUE') or sb_config.sb_path('index', 'correction_candidates.jsonl')
    if not os.path.exists(queue):
        return []
    state_dir = os.environ.get('SB_RECALL_STATE_DIR') or sb_config.sb_path('index', 'sb-recall-state')
    briefed_path = os.path.join(state_dir, 'corrections.briefed.json')
    try:
        with open(briefed_path, encoding='utf-8') as fh:
            briefed = set(json.load(fh))
    except Exception:
        briefed = set()
    cut = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - CORRECTION_DAYS * 86400))  # 대기열 ts 와 같은 지역 시각
    with open(queue, encoding='utf-8', errors='replace') as fh:
        tail = fh.read().splitlines()[-500:]
    cands = []
    for line in tail:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or not r.get('cwd') or not r.get('rule'):   # 빈 cwd 는 realpath('')=현재 폴더라 오매칭된다
            continue
        key = r.get('ts', '') + '|' + r['rule'][:40]   # sb_recall.pending_corrections 와 같은 키
        if r.get('ts', '') >= cut and key not in briefed and _same_dir(r['cwd'], cwd):
            cands.append((key, r['rule']))
    if not cands:
        return []
    # 세션마다 하나씩 쌓이는 알림 기록은 보여 줄 후보가 있을 때만, 그 후보를 담을 수 있는 것만 읽는다.
    # 후보는 최근 CORRECTION_DAYS 일 것이고 알림은 후보보다 뒤에 적히므로, 더 오래된 파일은 결과를 바꾸지 않는다(여유 하루).
    oldest, seen = time.time() - (CORRECTION_DAYS + 1) * 86400, set()
    for fp in glob.glob(os.path.join(state_dir, '*.corr.json')):
        try:
            if os.stat(fp).st_mtime >= oldest:
                with open(fp, encoding='utf-8') as fh:
                    seen |= set(json.load(fh).get('notified', []))
        except Exception:
            pass
    cands = [c for c in cands if c[0] not in seen]
    if not cands:
        return []
    shown = cands[-CORRECTION_MAX:]
    out = ['📝 지난 세션에서 규칙으로 저장되지 않은 사용자 교정 %d건 — 맞으면 지금 규칙·메모리에 저장하고 아니면 무시:' % len(cands)]
    out += ['  · %s' % rule[:120] for _, rule in shown]
    try:
        import sb_lock
        os.makedirs(state_dir, exist_ok=True)
        # 같은 폴더 세션 둘이 동시에 시작하면 읽기·합치기·교체가 엇갈려 한쪽 키가 사라진다 — *.corr.json 과 같은 방식(<파일>.lock)으로 잠근다.
        # 훅이라 오래 기다리지 않는다: 못 잡으면(TimeoutError 도 OSError) 이번 기록만 건너뛴다 — 다음 세션에 같은 후보가 한 번 더 뜰 뿐.
        with open(briefed_path + '.lock', 'a') as lk:   # 닫으면 잠금도 풀린다
            sb_lock.lock_with_timeout(lk, sb_lock.LOCK_EX, 0.5)
            try:   # 잠근 뒤 다시 읽어 합친다 — 앞서 읽은 뒤 다른 세션이 써 넣은 키를 덮지 않게
                with open(briefed_path, encoding='utf-8') as fh:
                    briefed = set(json.load(fh))
            except Exception:
                pass
            # sb_recall 도 이 파일을 읽어 같은 세션 다음 프롬프트의 [교정 감지]에서 뺀다(resume·compact 이중 표시 방지) —
            # 쓰다 만 파일을 읽지 않게 임시 파일에 쓰고 통째로 바꾼다(교체 실패로 남은 .tmp 는 sb_recall 의 오래된 상태 파일 정리가 지운다).
            tmp = briefed_path + '.%d.tmp' % os.getpid()
            with open(tmp, 'w', encoding='utf-8') as fh:
                # 7일 창을 지난 키는 다시 뜰 일이 없으니 버린다(파일이 계속 커지지 않게)
                json.dump(sorted({k for k in briefed if k[:19] >= cut} | {k for k, _ in shown}), fh)
            try:
                os.replace(tmp, briefed_path)
            except PermissionError:   # 윈도우: sb_recall 이 마침 읽는 중이면 교체가 거부된다 — 잠깐 뒤 한 번만 더
                time.sleep(0.05)
                os.replace(tmp, briefed_path)
    except OSError:
        pass
    return out


def _quiet_seen_version(result: dict, raw: dict) -> None:
    """claude-mem 판이 키트 검증 범위 밖이라는 경고는 그 판으로 바뀐 뒤 첫 세션에만 띄운다. 판은 세션마다 그대로라
    같은 줄이 매번 뜨면 같은 줄에 새로 생긴 경고가 묻힌다(이슈 #12: 17.0.2 자동 업그레이드 뒤 매 세션 경고).
    doctor 와 `sb health` 는 계속 보여 준다. 본 판은 logs/claude-mem-version-noticed 에 남기되, 사람이 보지 않는 세션
    (claude -p·SDK·관찰기·자동화)은 본 것으로 치지 않는다 — 업그레이드 직후 그런 세션이 먼저 돌면 사람은 경고를 못 본다.
    그런 세션에는 판 경고를 넣지도 않는다(윈도우 실측: 이 수정 뒤에도 매일 도는 예약 실행이 매번 판 경고를 받아,
    반복 경고 13건 중 9건이 그런 세션이었다 — 고칠 사람이 없는 곳에서 맥락만 차지한다)."""
    v = result.get('claude-mem-version') or {}
    if v.get('ok') is not False or not v.get('version'):
        return
    if exposure_skip_reason(raw):
        del result['claude-mem-version']
        return
    import sb_config
    path = Path(sb_config.sb_path('logs', 'claude-mem-version-noticed'))
    try:
        if path.read_text(encoding='utf-8').strip() == v['version']:
            del result['claude-mem-version']
            return
    except OSError:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(v['version'], encoding='utf-8')
    except OSError:
        pass


def health_line(raw: dict) -> str:
    """기록층 건강 점검 — 문제가 있으면 경고 한 줄. 금방 끝나는 점검만 여기서 하고, 나머지는 직전 점검 결과를 읽은 뒤
    백그라운드로 새로 점검·복구를 띄운다(sb_health --fix). 그래서 오래 걸리는 항목의 새 문제는 다음 세션부터 보인다."""
    if os.environ.get('SB_HEALTH', '1') == '0':
        return ''
    import sb_health
    import sb_config
    # 훅은 health.json 을 읽기만 한다(백그라운드 점검·CLI·야간 배치가 쓴다).
    last = sb_health.load_last()
    result = sb_health.quick_checks(last)
    _quiet_seen_version(result, raw)
    line = sb_health.warning_line(result)
    fixable = any(isinstance(v, dict) and v.get('fix') for v in result.values())
    installed = Path(sb_config.sb_path('logs', 'nightly.log')).exists()   # 임시·테스트 SB_HOME 에서는 복구를 띄우지 않는다
    autofix = os.environ.get('SB_HEALTH_AUTOFIX', '1') != '0'
    # 고칠 것이 보이면 어느 세션이든, 아니면 사람이 보는 세션만 새 점검을 띄운다(관찰기·claude -p 가 점검을 몰아 띄우지 않게).
    # claim_refresh 는 차례를 차지하므로 맨 뒤에 본다.
    if installed and ((fixable and autofix) or not exposure_skip_reason(raw)) and sb_health.claim_refresh(last) \
            and sb_health.spawn_refresh(fix=autofix) and line and fixable and autofix:
        line += ' (자동 복구 시작)'
    return line


def exposure_skip_reason(raw: dict) -> str:
    """사람이 보지 않는 세션이면 그 이유(노출로 세지 않는다). 회수 훅(sb_recall.automation_reason)과 같은 판정에
    비대화형 실행(claude -p·SDK: CLAUDE_CODE_ENTRYPOINT 가 sdk-*)을 더한다. 이유 문자열에 경로를 담지 않는다."""
    if os.environ.get('CLAUDE_MEM_INTERNAL') == '1':
        return 'internal'
    if os.environ.get('SB_RECALL', '1') == '0':
        return 'sb_recall_off'
    if (os.environ.get('CLAUDE_CODE_ENTRYPOINT') or '').startswith('sdk'):
        return 'noninteractive'
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import sb_recall
        return sb_recall.automation_reason(raw if isinstance(raw, dict) else {}, '')
    except Exception:  # noqa: BLE001 — 판정을 못 하면 세지 않는다(원장을 바꾸는 쪽이 보수적이어야 한다)
        return 'unknown'


TRACK_LINE = None


def record_exposure(text: str, raw: dict = None) -> list:
    """브리핑이 실제로 보여 준 미결 ID를 노출로 기록한다(2026-11-16 M3 T4) — 백오프·stale 퇴장이 다시 돈다.
    loops.py exposed-ids 와 같은 판정: 열린 미결 중 재노출일이 됐고 오늘 아직 안 센 것만, 하루 한 번.
    트랙 줄('  · [L…] …')만 센다 — 상태 본문·주의 줄에 지나가듯 나온 다른 scope 미결 ID는 노출로 치지 않는다.
    빼는 것(11-16 검토 P1):
      - 자동화 세션(관찰기·SB_RECALL=0·임시 폴더·건너뛸 프로젝트·claude -p/SDK) — 사람이 보지 않은 노출이 백오프를 돌리면 안 된다
      - 아침 문자 대상(high 가치·2일 안 마감) — 세션 시작이 next_review 를 미루면 같은 날 `loops.py brief` 에서 빠진다.
        이들은 발송 뒤 record-exposure 가 센다
    잘린 브리핑은 남은 본문에 나온 ID만 센다. 끄기: SB_LOOPS_EXPOSURE=0. 실패해도 세션 시작은 막지 않는다."""
    global TRACK_LINE
    if os.environ.get('SB_LOOPS_EXPOSURE', '1') == '0' or not text:
        return []
    if exposure_skip_reason(raw or {}):
        return []
    try:
        import re
        import datetime
        import loops
        if TRACK_LINE is None:
            TRACK_LINE = re.compile(r'^\s*· \[(' + loops.LOOP_ID_RE.pattern + r')\]', re.M)
        ids = TRACK_LINE.findall(text)
        if not ids:
            return []
        soon = loops.iso(loops.today() + datetime.timedelta(days=2))
        brief_targets = {i['id'] for i in loops.load_loops()
                         if i.get('value') == 'high' or (i.get('due') and i['due'] <= soon)}
        ids = [i for i in ids if i not in brief_targets]
        return loops.record_shown(ids, timeout=0.5) if ids else []
    except Exception:  # noqa: BLE001 — 잠금 시간 초과·원장 손상이면 이번 기록만 건너뛴다
        return []


RULES_BRIEF_MAX = 5


def rules_lines(scope_id: str) -> list:
    """현재 scope 규칙(L3, rules/<scope>.md — sb_rules 생성물 또는 손으로 쓴 파일)의 제목을 최신순 최대 N줄(2026-11-16 M3 T6).
    제목은 '출처' 블록 단위로 뽑는다(본문 안 '## …' 줄은 제목이 아니다). 파일이 없거나 제목이 없으면 아무것도 넣지 않는다.
    줄 수: SB_RULES_BRIEF_MAX(기본 5), 0이면 끈다."""
    try:
        limit = int(os.environ.get('SB_RULES_BRIEF_MAX', RULES_BRIEF_MAX))
    except ValueError:
        limit = RULES_BRIEF_MAX
    if limit <= 0 or not scope_id:
        return []
    import sb_config
    # sb_rules.rules_dir·scope_file 과 같은 규칙. sb_rules 는 무거운 모듈을 끌어오므로 파일이 있을 때만 부른다
    base = Path(os.environ.get('SB_RULES_DIR') or sb_config.sb_path('rules')).expanduser().resolve()
    name = scope_id.replace('/', '__').replace('\\', '__').replace('..', '_') + '.md'
    path = (base / name).resolve()
    if path.parent != base or not path.is_file():   # rules 폴더 밖을 가리키는 이름(sb_search 와 같은 거부)·없는 파일
        return []
    import sb_rules
    titles = sb_rules.titles(path.read_bytes().decode('utf-8', errors='replace'))
    if not titles:
        return []
    out = ['📏 이 scope(%s) 규칙 %d건 — 제목만, 최신순(본문: sb search --mode rules):' % (scope_id, len(titles))]
    out += ['  · %s' % t[:100] for t in titles[:limit]]
    if len(titles) > limit:
        out.append('  · …외 %d건' % (len(titles) - limit))
    return out


def layer_fields(rules: list, corr: list) -> dict:
    """주입량 기록에 붙일 층별 내용(키·id·건수만 — 값·본문 없음). 꺼져 있거나 실패하면 빈 dict."""
    if os.environ.get('SB_RECALL_TRACE', '1') == '0':
        return {}
    try:
        import re
        shown = sum(1 for l in rules[1:] if not l.startswith('  · …외 '))
        more = re.match(r'\s*· …외 (\d+)건', rules[-1]) if len(rules) > 1 else None
        return {'l2_keys': list(LAYERS.get('l2_keys', [])), 'l2_total': LAYERS.get('l2_total', 0),
                'l1_ids': list(LAYERS.get('l1_ids', [])), 'l1_total': LAYERS.get('l1_total', 0),
                'l3_titles': shown, 'l3_total': shown + (int(more.group(1)) if more else 0),
                'corrections': max(0, len(corr) - 1)}
    except Exception:  # noqa: BLE001
        return {}


def emit(harness: str, text: str) -> str:
    payload = {'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': text}}
    if harness == 'claude':
        if os.environ.get('SB_SESSION_SHOW', '1') != '0':   # 0 이면 화면에는 띄우지 않고 에이전트에게만 넣는다
            payload['systemMessage'] = '🗂 세컨브레인\n' + text
    return json.dumps(payload)  # ASCII 이스케이프: 윈도우 cp949 파이프에서도 인코딩 오류 없음


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--harness', choices=('claude', 'codex'), default='claude')
    args = ap.parse_args()
    if os.environ.get('SB_SESSION_CONTEXT', '1') == '0':
        return
    try:
        raw = json.loads(sys.stdin.read() or '{}')
    except ValueError:
        raw = {}
    if args.harness == 'codex':  # exec 자동화 세션에는 브리핑을 넣지 않는다
        try:
            sys.path.insert(0, str(HERE))
            from codex_hook import is_automation
            if is_automation(raw):
                return
        except Exception:
            pass
    cwd = str(raw.get('cwd') or os.getcwd())
    try:   # 회수 상주 서버를 미리 띄운다 — 첫 프롬프트부터 형태소 회수가 바로 되게(떠 있으면 확인만)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'bin'))
        import sb_recalld
        sb_recalld.ensure_running()
    except Exception:  # noqa: BLE001
        pass
    try:
        text, scope_id, method, shown, omitted, used = build(cwd)
        briefed = text   # 노출 기록은 미결 브리핑 부분만 본다(교정·건강 줄은 빼고)
    except Exception:
        if os.environ.get('SB_HOOK_DEBUG') == '1':   # 조용한 실패 진단용
            import traceback
            traceback.print_exc()
        return
    try:
        rules = rules_lines(scope_id)
    except Exception:  # noqa: BLE001 — 규칙 표시 실패가 세션 시작을 막으면 안 된다
        rules = []
    if rules:
        text = (text + '\n\n' + '\n'.join(rules)).strip()
    try:
        corr = correction_lines(cwd)
    except Exception:  # noqa: BLE001 — 교정 후보 표시 실패가 세션 시작을 막으면 안 된다
        corr = []
    if corr:
        text = (text + '\n\n' + '\n'.join(corr)).strip()
    try:
        warn = health_line(raw)
    except Exception:  # noqa: BLE001 — 점검 실패가 세션 시작을 막으면 안 된다
        warn = ''
    if warn:
        text = (text + '\n' + warn).strip()
    try:   # 볼트 재분석 알림(하루 1회 이하, SB_VAULT_NUDGE=0 으로 끔)
        import sb_vault
        nudge = sb_vault.nudge_line()
    except Exception:  # noqa: BLE001 — 알림 실패가 세션 시작을 막으면 안 된다
        nudge = ''
    if nudge:
        text = (text + '\n' + nudge).strip()
    if not text:
        return
    payload = emit(args.harness, text)
    sys.stdout.write(payload + '\n')
    sys.stdout.flush()
    record_exposure(briefed, dict(raw if isinstance(raw, dict) else {}, cwd=cwd))
    try:  # 주입량 계측(본문은 남기지 않는다)
        import sb_config
        log = Path(os.environ.get('SB_INJECTION_LOG') or sb_config.sb_path('logs', 'injection.jsonl'))
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open('a', encoding='utf-8') as sink:
            sink.write(json.dumps({
                'ts': _dt.datetime.now(_dt.timezone.utc).isoformat(timespec='seconds'),
                'harness': args.harness, 'scope_id': scope_id, 'scope_method': method,
                'context_chars': len(text), 'items': shown, 'omitted': omitted,
                'briefing': int(used), 'rules': sum(1 for l in rules[1:] if not l.startswith('  · …외 ')),
                **layer_fields(rules, corr)}, ensure_ascii=False) + '\n')
    except Exception:
        pass


if __name__ == '__main__':
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
