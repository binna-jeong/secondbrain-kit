"""sb_recalld(상주 회수: 형태소 검색 + 주입 문턱)와 sb_relabel(프로젝트 재분류·되돌리기) 계약."""
import contextlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import sb_recalld  # noqa: E402
import sb_relabel  # noqa: E402


class GateTests(unittest.TestCase):
    def test_gate_thresholds(self):
        self.assertTrue(sb_recalld.gate_pass(3, 0.3))       # 명사 3개 일치
        self.assertTrue(sb_recalld.gate_pass(2, 0.67))      # 2개 + 커버리지 60% 이상
        self.assertFalse(sb_recalld.gate_pass(2, 0.4))      # 2개지만 질의의 일부만
        self.assertFalse(sb_recalld.gate_pass(1, 1.0))
        self.assertFalse(sb_recalld.gate_pass(0, 0.0))


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = str(root / 'cm.sqlite')
        self.index = str(root / 'ko.sqlite')
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute('''CREATE TABLE observations (
                id INTEGER PRIMARY KEY, project TEXT, title TEXT, subtitle TEXT, narrative TEXT, text TEXT,
                facts TEXT, concepts TEXT, created_at TEXT, created_at_epoch INTEGER, content_hash TEXT, metadata TEXT)''')
            rows = [
                (1, 'work', '[2026-09-01·완료] 거래처 단가 계약서 회신', '', '거래처 단가 계약서 검토 회신 발송', '',
                 '[]', '[]', '2026-09-26T00:00:00Z', 1, 'h1', '{"extra":{"session_date":"2026-09-01"}}'),
                (2, 'work', '공급사 매입 규모 연도별 요약', '', '공급사 매입 집중도 분석', '', '[]', '[]',
                 '2026-09-21T00:00:00Z', 2, 'h2', '{}'),
                (3, 'work', '회수 훅 디버깅', '', '거래처 단가 검색 결과 확인용 도구 작업', '', '[]', '[]',
                 '2026-09-26T00:00:00Z', 3, 'h3', '{}'),
            ]
            db.executemany('INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', rows)
            db.commit()
        env = patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': self.db, 'SB_KO_INDEX': self.index,
                                      'SB_HOME': str(root / 'sb-home'), 'SB_CLAUDE_MEM_DIR': str(root / 'cm'),
                                      'SB_RECALLD_RERANK': '0'})   # 실제 재순위 모델을 Engine 마다 올리지 않는다
        env.start()
        self.addCleanup(env.stop)


class RecallEngineTests(Fixture):
    def test_recall_returns_items_gate_and_session_date(self):
        engine = sb_recalld.Engine()
        out = engine.recall('거래처 단가 계약서 회신 어떻게 됐지', 'work', 5)
        self.assertTrue(out['gate']['pass'])
        self.assertEqual(out['items'][0]['id'], 1)
        self.assertEqual(out['items'][0]['date'], '2026-09-01')   # 적재일이 아니라 세션 날짜

    def test_unrelated_prompt_fails_gate(self):
        engine = sb_recalld.Engine()
        out = engine.recall('파이썬 리스트 정렬하는 법', 'work', 5)
        self.assertFalse(out['gate']['pass'])

    def test_fresh_live_observation_is_excluded_before_gate(self):
        # 방금 생긴 실시간 관찰(진행 중인 작업)이 판정 1위를 차지해 무관 질문을 통과시키면 안 된다
        import time
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute('INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                       (9, 'work', 'CSV 파일 합치는 파이썬 코드 평가', '', 'CSV 파일 합치는 파이썬 코드 질의로 평가함', '',
                        '[]', '[]', '2026-09-27T00:00:00Z', int(time.time() * 1000), 'h9', '{}'))
            db.commit()
        engine = sb_recalld.Engine()
        out = engine.recall('파이썬으로 CSV 파일 합치는 코드', 'work', 5)
        self.assertNotIn(9, [i['id'] for i in out['items']])
        self.assertFalse(out['gate']['pass'])

    def test_project_first_then_other_projects(self):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE observations SET project='kit' WHERE id=3")
            db.commit()
        engine = sb_recalld.Engine()
        ids = [i['id'] for i in engine.recall('거래처 단가 검색', 'work', 5)['items']]
        self.assertLess(ids.index(1), ids.index(3))


class RelabelTests(Fixture):
    def project(self, oid):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            return db.execute('SELECT project FROM observations WHERE id=?', (oid,)).fetchone()[0]

    def test_apply_and_undo_with_backup_and_ko_sync(self):
        sb_recalld.Engine()   # ko 색인 생성
        with contextlib.redirect_stdout(open(os.devnull, 'w', encoding='utf-8')):
            journal = sb_relabel.apply({3: 'kit'}, note='test')
        self.assertEqual(self.project(3), 'kit')
        self.assertEqual(self.project(1), 'work')
        j = json.loads(Path(journal).read_text(encoding='utf-8'))
        self.assertTrue(Path(j['backup']).exists())
        with contextlib.closing(sqlite3.connect(self.index)) as ko:
            self.assertEqual(ko.execute('SELECT project FROM ko_fts WHERE obs_id=3').fetchone()[0], 'kit')
        with contextlib.redirect_stdout(open(os.devnull, 'w', encoding='utf-8')):
            sb_relabel.undo(str(journal))
        self.assertEqual(self.project(3), 'work')

    def test_auto_env_moves_only_tool_live_observations(self):
        import time
        now = int(time.time() * 1000)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.executemany('INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', [
                (20, 'work', 'sb_recall.py 훅 수정', '', '회수 훅 코드 변경', '', '[]', '[]', '', now, 'a', '{}'),
                (21, 'work', '월 마감 손익 검토', '', '매출·원가 대사', '', '[]', '[]', '', now, 'b', '{}'),
                (22, 'work', 'claude-mem 백필', '', '과거 세션', '', '[]', '[]', '', now, 'c', '{"kind":"import"}'),
            ])
            db.commit()
        with contextlib.redirect_stdout(open(os.devnull, 'w', encoding='utf-8')):
            n = sb_relabel.auto_env(['work'], 'kit', since_hours=1)
        self.assertEqual(n, 1)
        self.assertEqual((self.project(20), self.project(21), self.project(22)), ('kit', 'work', 'work'))

    def test_dry_run_changes_nothing(self):
        with contextlib.redirect_stdout(open(os.devnull, 'w', encoding='utf-8')):
            self.assertIsNone(sb_relabel.apply({3: 'kit'}, dry_run=True))
        self.assertEqual(self.project(3), 'work')

    def relabel(self, mapping):
        with contextlib.redirect_stdout(open(os.devnull, 'w', encoding='utf-8')):
            return sb_relabel.apply(mapping)

    def index_rows(self):
        with contextlib.closing(sqlite3.connect(self.index)) as ko:   # 만든 시각(indexed_at)만 빼고 전부
            return (ko.execute('SELECT obs_id, project, content_hash, tokenizer FROM ko_docs ORDER BY obs_id').fetchall(),
                    ko.execute('SELECT rowid, obs_id, project, body FROM ko_fts ORDER BY rowid').fetchall())

    def test_ko_sync_finds_rows_by_rowid_not_by_full_scan(self):
        # obs_id 는 fts5 UNINDEXED 열이라 조건으로 쓰면 행마다 색인 전체를 훑는다(2만 건 색인에서 한 행 0.2초)
        import sb_fts_ko
        sb_fts_ko.build()
        real, seen = sb_fts_ko.open_index, []

        def traced(*args, **kwargs):
            conn = real(*args, **kwargs)
            conn.set_trace_callback(seen.append)
            return conn
        with patch.object(sb_fts_ko, 'open_index', traced):
            self.relabel({2: 'kit', 3: 'kit'})
        used = [sql for sql in seen if sql.startswith(('SELECT', 'DELETE')) and ' ko_fts ' in sql]
        self.assertEqual(len(used), 4)   # 두 행 × (읽기 + 지우기)
        with contextlib.closing(sqlite3.connect(self.index)) as ko:
            def plan(sql):
                return [row[3] for row in ko.execute('EXPLAIN QUERY PLAN ' + sql)]
            one_row, full_scan = plan('SELECT body FROM ko_fts WHERE rowid=1'), plan('SELECT body FROM ko_fts WHERE obs_id=1')
            self.assertNotEqual(one_row, full_scan)
            for sql in used:
                self.assertEqual(plan(sql), one_row, sql)

    def test_next_index_build_skips_moved_rows(self):
        # content_hash 에 project 가 들어 있어, 함께 고치지 않으면 다음 매시간 색인이 옮긴 행을 모두 다시 분석한다
        import sb_fts_ko
        sb_fts_ko.build()
        journal = self.relabel({2: 'kit', 3: 'kit'})
        moved = self.index_rows()
        self.assertEqual(sb_fts_ko.build()['indexed'], 0)
        sb_fts_ko.build(full=True)
        self.assertEqual(self.index_rows(), moved)   # 처음부터 다시 만든 색인과 같다
        with contextlib.redirect_stdout(open(os.devnull, 'w', encoding='utf-8')):
            sb_relabel.undo(str(journal))
        self.assertEqual(sb_fts_ko.build()['indexed'], 0)

    def test_index_recovers_after_undo_that_could_not_sync(self):
        # 되돌리기의 색인 단계가 잠금으로 실패한 경우. 해시가 옮기기 전 값으로 남아 있으면 다음 색인이 '변경 없음'으로 보고
        # 꼬리표가 틀린 채 굳는다
        import sb_fts_ko
        sb_fts_ko.build()
        journal = self.relabel({3: 'kit'})
        with patch.object(sb_relabel, '_sync_ko'), contextlib.redirect_stdout(open(os.devnull, 'w', encoding='utf-8')):
            sb_relabel.undo(str(journal))
        sb_fts_ko.build()
        self.assertEqual(self.index_rows()[1][-1][:3], (3, 3, 'work'))

    def test_row_edited_before_move_is_still_reindexed(self):
        import sb_fts_ko
        sb_fts_ko.build()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE observations SET narrative='오로라 관측 일지' WHERE id=3")
            db.commit()
        self.relabel({2: 'kit', 3: 'kit'})
        self.assertEqual(sb_fts_ko.search_ko('오로라', 5), [])
        self.assertEqual(sb_fts_ko.build()['indexed'], 1)   # 본문이 바뀐 3번만
        self.assertEqual([oid for oid, _score in sb_fts_ko.search_ko('오로라', 5, projects=['kit'])], [3])

    def test_row_missing_from_fts_is_still_repaired(self):
        # 본문 행을 못 찾았는데 해시만 새것으로 바꾸면 다음 색인이 '변경 없음'으로 보고 영영 고치지 않는다
        import sb_fts_ko
        sb_fts_ko.build()
        with contextlib.closing(sqlite3.connect(self.index)) as ko:
            ko.execute('DELETE FROM ko_fts WHERE rowid=3')
            ko.commit()
        self.relabel({3: 'kit'})
        self.assertEqual(sb_fts_ko.build()['indexed'], 1)
        self.assertEqual(self.index_rows()[1][-1][:3], (3, 3, 'kit'))


if __name__ == '__main__':
    unittest.main()
