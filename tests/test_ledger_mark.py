"""원장 지문(sb_fts_ko._ledger_mark): 같으면 전수 대조를 건너뛰고, 색인에 드는 열이 하나라도 바뀌면 반드시 다시 대조한다.

기존 시험 원장에는 claude-mem 의 FTS 트리거가 다 있지 않아 지문 경로를 타지 않는다. 여기서는 실제 claude-mem 스키마(픽스처)로 만든다."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    import kiwipiepy
except ImportError:
    kiwipiepy = None

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import sb_fts_ko as ko  # noqa: E402
import sb_relabel  # noqa: E402

FIXTURES = ROOT / 'tests' / 'fixtures' / 'claude-mem'
# claude-mem 17.x 의 묶음별 관측 쓰기 횟수(픽스처 판에는 아직 없다)
PAGES = '''CREATE TABLE search_index_pages(kind TEXT NOT NULL, page INTEGER NOT NULL, documents INTEGER NOT NULL,
             vectors INTEGER NOT NULL, PRIMARY KEY(kind, page)) WITHOUT ROWID;
           INSERT INTO search_index_pages VALUES('observation', 0, 0, 0);
           CREATE TRIGGER search_index_page_observation_UPDATE
             AFTER UPDATE OF id, title, subtitle, narrative, text, facts ON observations
             BEGIN UPDATE search_index_pages SET documents = documents + 1 WHERE kind = 'observation'; END;'''
AU = "SELECT sql FROM sqlite_master WHERE name = 'observations_au'"
REBUILD = "INSERT INTO observations_fts(observations_fts) VALUES('rebuild')"


class Ledger(unittest.TestCase):
    SCHEMA = 'schema-17.2.2.sql'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source, self.index = self.root / 'claude-mem.db', self.root / 'ko.sqlite'
        env = patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': str(self.source), 'SB_KO_INDEX': str(self.index),
                                      'SB_HOME': str(self.root / 'home'), 'SB_CLAUDE_MEM_DIR': str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.connect()
        self.db.executescript((FIXTURES / self.SCHEMA).read_text(encoding='utf-8'))
        self.db.execute("INSERT INTO sdk_sessions(content_session_id, memory_session_id, project, platform_source, started_at, "
                        "started_at_epoch, status) VALUES('cs-1', 'ms-1', 'demo', 'claude', 'x', 0, 'completed')")
        for obs_id in range(1, 6):
            self.insert(obs_id, '사과 %d' % obs_id)
        ko.build()

    def connect(self):
        self.db = sqlite3.connect(self.source, isolation_level=None)
        self.addCleanup(self.db.close)

    def insert(self, obs_id, title):
        self.db.execute('INSERT INTO observations(id, memory_session_id, project, type, title, subtitle, narrative, facts, concepts, '
                        "created_at, created_at_epoch) VALUES(?, 'ms-1', 'demo', 'x', ?, '부제', '서술 본문', ?, ?, 'x', 0)",
                        (obs_id, title, json.dumps(['사실']), json.dumps(['gotcha'])))

    def compared(self, call=ko.ensure_current, **kwargs):
        """(결과, 대조한 행 수) — 0이면 지문만 보고 끝난 것이다."""
        with patch.object(ko, '_digest', wraps=ko._digest) as digest:
            return call(**kwargs), digest.call_count

    def assert_current(self, message=None):
        """지문을 믿지 않는 전수 대조가 더 고칠 것이 없다."""
        result = ko.build(verify=True)
        self.assertEqual((result['indexed'], result['removed']), (0, 0), message)


class UnchangedTests(Ledger):
    def test_unchanged_ledger_is_not_read_again(self):
        before = self.index.read_bytes()
        for call in (ko.ensure_current, ko.build):
            result, rows = self.compared(call)
            self.assertEqual((rows, result['mark']), (0, 'same'))
            self.assertEqual((result['indexed'], result['skipped'], result['removed'], result['max_id']), (0, 5, 0, 5))
        self.assertEqual(self.index.read_bytes(), before)

    def test_columns_outside_the_index_and_checkpoints_keep_the_mark(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute("UPDATE observations SET type = 'y', relevance_count = 3 WHERE id = 2")
        self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
        self.assertEqual(self.compared()[1], 0)

    def test_uncommitted_and_rolled_back_writes_are_not_seen(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('BEGIN')
        self.db.execute("UPDATE observations SET title = '바나나' WHERE id = 2")
        self.assertEqual(self.compared()[1], 0)
        self.db.execute('ROLLBACK')
        self.assertEqual(self.compared()[1], 0)

    @unittest.skipIf(kiwipiepy is None, 'kiwipiepy is required')
    def test_unchanged_build_does_not_load_the_analyzer(self):
        with patch.object(ko, '_loaded', False), patch.object(ko, '_kiwi', None), \
                patch('kiwipiepy.Kiwi', side_effect=AssertionError('analyzer loaded')):
            self.assertEqual(ko.build()['mark'], 'same')
            self.assertEqual(ko.build(verify=True)['indexed'], 0)


class Unchanged15Tests(UnchangedTests):
    SCHEMA = 'schema-15.18.3.sql'


class ChangeTests(Ledger):
    def setUp(self):
        super().setUp()
        for obs_id in range(101, 211):   # 고치는 1~5번이 '끝 100행' 밖에 있어야 다른 성분이 저마다 제 몫을 하는지 드러난다
            self.insert(obs_id, '배 %d' % obs_id)
        ko.build()

    def test_every_indexed_column_insert_and_delete_is_seen(self):
        changes = [("UPDATE observations SET %s = '바나나' WHERE id = 2" % column) for column in
                   ('title', 'subtitle', 'narrative', 'text', 'facts', 'concepts', 'project')]
        changes += ['UPDATE observations SET subtitle = NULL WHERE id = 2', "UPDATE observations SET id = 40 WHERE id = 3",
                    "INSERT INTO observations(memory_session_id, project, type, created_at, created_at_epoch) VALUES('ms-1', 'demo', 'x', 'x', 0)",
                    'DELETE FROM observations WHERE id = 1']
        for sql in changes:
            with self.subTest(sql=sql):
                self.assertEqual(self.compared()[1], 0)
                self.db.execute(sql)
                result, rows = self.compared()
                self.assertGreater(rows, 0)
                self.assertEqual(result['indexed'] + result['removed'], 2 if 'SET id' in sql else 1)
                self.assert_current()
        self.assertEqual({row[0] for row in ko.search_ko('바나나', 10, ['바나나'])}, {2})

    def test_fts_rebuild_that_repeats_the_structure_record_is_seen(self):
        # rebuild 는 FTS5 구조 레코드의 쓰기 횟수를 처음으로 되돌려, 크기가 비슷한 수정 뒤에는 레코드가 옛것과 똑같아진다
        block = 'SELECT block FROM observations_fts_data WHERE id = 10'
        for sql, pages in (("UPDATE observations SET title = '바나나 둘 셋' WHERE id = 2", False),   # 토큰 수가 다름
                           ("UPDATE observations SET title = '포도 둘 셋' WHERE id = 2", True)):     # 바로 앞과 토큰 수까지 같음
            with self.subTest(sql=sql):
                if pages:
                    self.db.executescript(PAGES)
                self.db.execute(REBUILD)
                ko.ensure_current()
                before = self.db.execute(block).fetchone()
                self.db.execute(sql)
                self.db.execute(REBUILD)
                self.assertEqual(self.db.execute(block).fetchone(), before)
                self.assertEqual(self.compared()[0]['indexed'], 1)

    def test_restored_backup_that_grew_the_same_way_is_seen(self):
        backup = self.root / 'backup.db'
        shutil.copy(self.source, backup)
        self.insert(300, '포도 하나')
        ko.ensure_current()
        self.db.close()
        shutil.copy(backup, self.source)
        self.connect()
        self.assertEqual(self.compared()[0]['removed'], 1)
        self.insert(300, '포도 하나')
        ko.ensure_current()
        self.db.close()
        shutil.copy(backup, self.source)
        self.connect()
        self.insert(300, '참외 하나')   # 번호·프로젝트·토큰 수·쓰기 횟수가 모두 같고 내용만 다르다
        self.assertEqual(self.compared()[0]['indexed'], 1)
        self.assertEqual([row[0] for row in ko.search_ko('참외', 10)], [300])

    def test_edit_while_the_trigger_was_dropped_is_seen(self):
        trigger = self.db.execute(AU).fetchone()[0]
        self.db.execute('DROP TRIGGER observations_au')
        self.db.execute("UPDATE observations SET narrative = '바나나' WHERE id = 2")
        self.db.execute(trigger)
        self.assertEqual(self.compared()[0]['indexed'], 1)


class UntrustedLedgerTests(Ledger):
    def check(self, *setup):
        for sql in setup:
            self.db.execute(sql)
        for title in ('바나나', '참외'):   # 두 번째는 이 원장에 지문이 남아 있지 않은지 본다
            ko.ensure_current()
            self.db.execute('UPDATE observations SET narrative = ? WHERE id = 2', (title,))
            result, rows = self.compared()
            self.assertEqual((result['mark'], rows, result['indexed']), ('none', 5, 1))
            self.assertEqual([row[0] for row in ko.search_ko(title, 10)], [2])

    def retrigger(self, old, new):
        trigger = self.db.execute(AU).fetchone()[0]
        self.assertIn(old, trigger)
        self.check('DROP TRIGGER observations_au', trigger.replace(old, new))

    def test_missing_update_trigger(self):
        self.check('DROP TRIGGER observations_au')

    def test_update_trigger_that_skips_a_column(self):
        self.retrigger('OF title, subtitle, narrative,', 'OF title, subtitle,')

    def test_conditional_update_trigger(self):
        self.retrigger('ON observations BEGIN', 'ON observations WHEN old.title IS NOT new.title BEGIN')

    def test_update_trigger_that_copies_another_column(self):
        self.retrigger('new.narrative', 'new.title')

    def test_other_fts_definition(self):
        self.check('DROP TABLE observations_fts', "CREATE VIRTUAL TABLE observations_fts USING fts5(title, subtitle, narrative, "
                   "text, facts, concepts, content='observations', content_rowid='id', detail=none)", REBUILD)

    def test_changed_fts_settings(self):
        self.check("INSERT INTO observations_fts(observations_fts, rank) VALUES('automerge', 0)")


class ChangedPagesTableTests(Ledger):
    """claude-mem 이 관측 쓰기 횟수 표의 모양을 바꿔도 색인과 검색은 실패하지 않는다 — 지문만 꺼지고 늘 대조한다."""

    def test_renamed_columns_fall_back_to_comparing(self):
        self.db.execute('CREATE TABLE search_index_pages(source TEXT, page INTEGER, revision INTEGER)')
        self.insert(6, '포도 6')
        for call in (ko.ensure_current, ko.build):
            result, rows = self.compared(call)
            self.assertEqual((result['mark'], rows), ('none', 6))
        self.assertEqual([row[0] for row in ko.search_ko('포도', 5)], [6])


class IndexSideTests(Ledger):
    def mark(self):
        with contextlib.closing(sqlite3.connect(self.index)) as db:
            return dict(db.execute('SELECT key, value FROM ko_meta')).get('ledger_mark')

    def test_mark_is_dropped_whoever_writes_the_index(self):
        for sql in ("UPDATE ko_docs SET project = 'kit' WHERE obs_id = 2", 'DELETE FROM ko_docs WHERE obs_id = 2'):
            with self.subTest(sql=sql):
                ko.build(full=True)
                self.assertIsNotNone(self.mark())
                with contextlib.closing(sqlite3.connect(self.index)) as db, db:
                    db.execute(sql)
                self.assertIsNone(self.mark())

    def test_index_written_by_another_process_during_the_comparison_gets_no_mark(self):
        self.insert(6, '포도')
        real = ko._digest

        def digest(row):
            if row['id'] == 1:   # 재분류의 _sync_ko 는 색인 잠금 파일을 쓰지 않는다
                with contextlib.closing(sqlite3.connect(self.index)) as db, db:
                    db.execute("UPDATE ko_docs SET project = 'kit' WHERE obs_id = 2")
            return real(row)
        with patch.object(ko, '_digest', side_effect=digest):
            result = ko.ensure_current()
        self.assertEqual((result['indexed'], result['mark']), (1, 'none'))
        self.assertIsNone(self.mark())

    def test_index_being_written_elsewhere_does_not_fail_an_unchanged_search(self):
        self.db.execute('UPDATE observations SET title = title WHERE id = 2')   # 지문만 달라지고 고칠 행은 없다
        with contextlib.closing(sqlite3.connect(self.index, isolation_level=None)) as other:
            other.execute('BEGIN IMMEDIATE')
            result = ko.ensure_current()
            other.execute('ROLLBACK')
        self.assertEqual((result['indexed'], result['skipped'], result['mark']), (0, 5, 'none'))
        self.assertEqual(ko.ensure_current()['mark'], 'stored')
        self.assertEqual(ko.ensure_current()['mark'], 'same')

    def test_append_new_leaves_the_comparison_to_the_next_search(self):
        self.insert(6, '포도')
        self.db.execute("UPDATE observations SET title = '바나나' WHERE id = 2")
        self.assertEqual(ko.append_new()['indexed'], 1)
        self.assertIsNone(self.mark())
        self.assertEqual(ko.ensure_current()['indexed'], 1)
        self.assert_current()

    def test_undone_relabel_with_a_failed_index_step_is_compared_again(self):
        # 되돌리면 원장은 지문을 적을 때와 똑같아진다. 색인만 옮겨진 채 남았으므로 지문을 믿으면 틀린 꼬리표가 굳는다
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            journal = sb_relabel.apply({2: 'kit'})
            with patch.object(ko, 'open_index', side_effect=sqlite3.OperationalError('database is locked')):
                sb_relabel.undo(str(journal))
        self.assertEqual(self.db.execute('SELECT project FROM observations WHERE id = 2').fetchone()[0], 'demo')
        self.assertEqual(self.compared()[1], 5)

    def test_interrupted_refresh_keeps_the_old_mark_with_the_old_index(self):
        before = self.mark()
        self.insert(6, '포도')
        with patch.object(ko, '_body', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            ko.ensure_current()
        self.assertEqual(self.mark(), before)
        self.assertEqual(ko.ensure_current()['indexed'], 1)
        self.assertNotEqual(self.mark(), before)


class DailyVerificationTests(Ledger):
    def test_old_mark_is_not_trusted(self):
        for age, rows in ((ko.VERIFY_EVERY - 600, 0), (ko.VERIFY_EVERY + 600, 5), (-3600, 5)):   # 시계가 뒤로 간 경우도 다시 본다
            with self.subTest(age=age):
                with contextlib.closing(sqlite3.connect(self.index)) as db, db:
                    db.execute("UPDATE ko_meta SET value = CAST(strftime('%s', 'now') - ? AS TEXT) WHERE key = 'verified_at'", (int(age),))
                self.assertEqual(self.compared(ko.build)[1], rows)
                self.assertEqual(self.compared(ko.build)[1], 0)   # 대조하고 나면 시각이 새로 적힌다

    def test_verify_repairs_and_reports_what_the_mark_missed(self):
        with patch.object(ko, '_ledger_mark', return_value='같은 지문'):   # 지문이 변경을 못 알아본 상황
            ko.build()
            self.db.execute("UPDATE observations SET title = '바나나' WHERE id = 2")
            self.assertEqual(ko.ensure_current()['mark'], 'same')
            with contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertEqual(ko.build(verify=True)['indexed'], 1)
            self.assertIn('놓친 기록 1건', log.getvalue())
            with contextlib.redirect_stderr(io.StringIO()) as log:
                ko.build(verify=True)
            self.assertEqual(log.getvalue(), '')
        self.assertEqual([row[0] for row in ko.search_ko('바나나', 10)], [2])


class SearchQueryTests(Ledger):
    OLD = 'SELECT obs_id, bm25(ko_fts) FROM ko_fts WHERE ko_fts MATCH ?{} ORDER BY bm25(ko_fts), obs_id LIMIT ?'

    def test_same_results_without_opening_the_matched_rows(self):
        for obs_id in range(6, 40):   # 제목이 같은 묶음 — 점수가 같은 기록을 limit 이 가른다
            self.insert(obs_id, '사과 배' if obs_id % 3 else '사과')
            self.db.execute('UPDATE observations SET project = ? WHERE id = ?', ('kit' if obs_id % 2 else 'demo', obs_id))
        ko.build()
        match = '"사과" OR "배"'
        reads, real_open = set(), ko.open_index

        def traced(*args, **kwargs):
            def record(action, table, column, *_):
                if action == sqlite3.SQLITE_READ:
                    reads.add((table, column))
                return sqlite3.SQLITE_OK
            conn = real_open(*args, **kwargs)
            conn.set_authorizer(record)
            return conn
        for projects, where in ((None, ''), (['kit'], ' AND project IN (?)'), (['kit', 'demo', '없음'], ' AND project IN (?,?,?)')):
            for limit in (1, 3, 7, 100):
                with self.subTest(projects=projects, limit=limit), patch.object(ko, 'ko_query_tokens', return_value=['사과', '배']):
                    with contextlib.closing(real_open(create=False)) as conn:
                        old = conn.execute(self.OLD.format(where), [match, *(projects or []), limit]).fetchall()
                    with patch.object(ko, 'open_index', side_effect=traced):
                        self.assertEqual(ko.search_ko('q', limit, projects), old)
        self.assertFalse({column for table, column in reads if table == 'ko_fts'} & {'obs_id', 'project', 'body'}, reads)


if __name__ == '__main__':
    unittest.main()
