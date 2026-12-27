#!/usr/bin/env python3
"""sb — secondbrain-kit 단일 진입점. 에이전트 규칙(CLAUDE.md/AGENTS.md)은 이 명령만 안내한다.

  sb search '<질의>' [--global] [--limit N] [--no-vector]   과거 경위 검색(L0)
  sb search --mode current|next|rules|history [--scope S]    확정 사실·미결·규칙(L1~L3)
  sb recall '<질의>' [--global] [--json]                     빠른 회수(상주 서버, ~0.3초) + 관련도 판정
  sb timeline --since YYYY-MM-DD [--until D] [--days N] [--global]  기간별 과거 작업(세션 날짜 기준)
  sb state propose|verify|accept|head|history ...             상태층(사실 채택)
  sb save --title T --text X [--project P]                    기억 1건 저장(claude-mem 관측)
  sb loops add|list|close|snooze|drop|reopen|set-action ...   미결
  sb scope [경로]                                             이 폴더의 scope 확인
  sb prompt-id '<발화 일부>'                                  상태층 검증용 user_prompts.id 찾기
  sb health [--fix] [--json]                                  기록층 건강 점검(워커·Ollama·야간 배치·동기화·벡터)
  sb index                                                    한국어 색인 증분 갱신
  sb nightly [--with-consolidate]                             야간 배치 수동 실행
  sb consolidate ...                                          주간 통합 수동 실행
  sb rules [--dry-run] [--json]                               규칙층 갱신(feedback 자동 메모리 → rules/<scope>.md)
  sb context [--query '<작업 설명>'] [--scope S] [--project P] [--max-bytes N]
                                                              외부 작업자에게 넘길 맥락 블록(사실·다음 행동·규칙·관련 기록)
  sb setup [run|status|accept N --reason R|approve HASH|judge|answer]  다섯 단계 셋업(설치 점검→등록→분류→레이어→검증)
  sb sources ...                                              자료 등록·분류(세션·폴더·회의·링크)
"""
import os
import runpy
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))

ROUTES = {
    'search': 'sb_search.py', 'state': 'sb_state.py', 'loops': 'loops.py',
    'nightly': 'nightly.py', 'consolidate': 'consolidate.py', 'audit': 'sb_audit.py',
    'automemory': 'sync_automemory.py', 'timeline': 'sb_timeline.py', 'relabel': 'sb_relabel.py', 'pii-sweep': 'sb_pii_sweep.py',
    'health': 'sb_health.py', 'rules': 'sb_rules.py', 'context': 'sb_context.py', 'vault': 'sb_vault.py',
    'setup': 'sb_setup.py', 'sources': 'sb_sources.py', 'meeting': 'sb_meeting.py',
}


def _default_project(cwd):
    """claude-mem project 이름 — cwd 폴더 이름(SB_RECALL_ROOT_PROJECT=1 이면 회수와 같이 워크스페이스 루트). 단 ~/.claude/projects/<slug>/memory 에서 실행하면 'memory' 가 되던 문제를
    슬러그→프로젝트 매핑(automemory_project_map.json)으로 바로잡는다."""
    path = os.path.normpath(cwd)
    if os.path.basename(path) == 'memory' and os.path.basename(os.path.dirname(os.path.dirname(path))) == 'projects':
        try:
            import sync_automemory
            name = sync_automemory.project_from_slug(os.path.basename(os.path.dirname(path)))
            return sync_automemory.project_map().get(name, name)
        except Exception:  # noqa: BLE001
            pass
    if os.environ.get('SB_RECALL_ROOT_PROJECT', '0') == '1':   # 회수와 같은 기준(기본 끔): 하위 폴더도 워크스페이스 루트 이름으로
        try:
            import sb_scope
            return sb_scope.memory_project(path)
        except Exception:  # noqa: BLE001
            pass
    return os.path.basename(path)


def _save(argv):
    import argparse
    import json
    import sb_memory
    from sb_scope import resolve_scope_id
    ap = argparse.ArgumentParser(prog='sb save')
    ap.add_argument('--title', required=True)
    ap.add_argument('--text', required=True)
    ap.add_argument('--project', help='claude-mem project (기본: 워크스페이스 루트 폴더 이름)')
    ap.add_argument('--kind', default='manual')
    a = ap.parse_args(argv)
    project = a.project or _default_project(os.getcwd())
    prov = sb_memory.build_provenance(source='sb-cli', kind=a.kind, origin='sb save',
                                      created_by='agent', content_hash=sb_memory.content_hash(a.text, a.title))
    try:
        obs_id = sb_memory.save_memory(a.text, a.title, project, prov)
    except RuntimeError as exc:
        sys.exit('sb save: %s%s' % (exc, ' — %s' % exc.__cause__ if exc.__cause__ else ''))
    out = {'status': 'ok' if obs_id and obs_id > 0 else 'duplicate', 'id': obs_id,
           'project': project, 'scope': resolve_scope_id(os.getcwd())[0]}
    if '·결정]' in a.title or '결정]' in a.title[:16]:
        # 결정 기록은 상태층에도 올려야 다음 세션 브리핑·--mode current 에 뜬다(실사용에서 sb save 만 하고 상태층을 빠뜨리는 일이 반복됨)
        out['next'] = ('상태층 등록: sb prompt-id "<발화 일부>" → sb state propose --file <json> → '
                       'sb state verify --method user_utterance_check --target prompt:<id> [--cross-scope] → sb state accept')
    print(json.dumps(out, ensure_ascii=False))


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ('-h', '--help', 'help'):
        print(__doc__)
        return 0
    cmd, argv = sys.argv[1], sys.argv[2:]
    if cmd == 'save':
        _save(argv)
        return 0
    if cmd == 'scope':
        import json
        from sb_scope import resolve_scope_id
        sid, method, real = resolve_scope_id(argv[0] if argv else os.getcwd())
        print(json.dumps({'scope_id': sid, 'method': method, 'path': real}, ensure_ascii=False))
        return 0
    if cmd == 'prompt-id':
        import json
        import sqlite3
        import sb_config
        if not argv:
            sys.stderr.write('usage: sb prompt-id "<발화 일부>"\n')
            return 2
        con = sqlite3.connect('file:%s?mode=ro' % Path(sb_config.claude_mem_db()).as_posix(), uri=True)
        rows = con.execute('SELECT id, created_at, substr(prompt_text,1,120) FROM user_prompts '
                           'WHERE prompt_text LIKE ? ORDER BY id DESC LIMIT 5', ('%' + argv[0] + '%',)).fetchall()
        print(json.dumps([{'id': r[0], 'created_at': r[1], 'text': r[2]} for r in rows], ensure_ascii=False))
        return 0
    if cmd == 'recall':   # 상주 서버 경유 빠른 회수 (sb_recalld.py query)
        sys.argv = [str(BIN / 'sb_recalld.py'), 'query'] + argv
        runpy.run_path(str(BIN / 'sb_recalld.py'), run_name='__main__')
        return 0
    if cmd == 'index':
        cmd, argv = 'sb_fts_ko.py', ['build'] + argv
        script = cmd
    else:
        script = ROUTES.get(cmd)
    if not script:
        sys.stderr.write('unknown command: %s\n' % cmd)
        return 2
    if not (BIN / script).is_file():
        sys.stderr.write('sb %s: 이 키트 판에 아직 없습니다(%s)\n' % (cmd, script))
        return 2
    sys.argv = [str(BIN / script)] + argv
    runpy.run_path(str(BIN / script), run_name='__main__')
    return 0


if __name__ == '__main__':
    sys.exit(main())
