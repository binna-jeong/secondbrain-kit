"""claude-mem 17+ 내장 벡터(search_vectors) 읽기·점검."""
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import sb_claude_mem  # noqa: E402
import sb_health  # noqa: E402
import sb_native_vectors as nv  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None
MODEL = 'granite-embedding-97m-multilingual-r2:x64-precise'


class NativeVectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'claude-mem.db'
        with closing(sqlite3.connect(self.db)) as c:
            c.execute('CREATE TABLE observations (id INTEGER PRIMARY KEY, project TEXT)')
            c.executemany('INSERT INTO observations VALUES (?,?)', [(1, 'a'), (2, 'b'), (3, 'a')])
            c.commit()
        env = mock.patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': str(self.db)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('SB_CHROMA_PATH', None)

    def add_vectors(self, rows, model=MODEL):
        with closing(sqlite3.connect(self.db)) as c:
            c.execute('CREATE TABLE IF NOT EXISTS search_vectors (doc_kind TEXT, doc_id INTEGER, chunk INTEGER, model TEXT, '
                      'dims INTEGER, scale REAL, vector BLOB, text_hash TEXT, created_at_epoch INTEGER)')
            for doc, chunk, vec in rows:
                c.execute("INSERT INTO search_vectors VALUES ('observation',?,?,?,2,0.01,?,'',1)",
                          (doc, chunk, model, bytes(x & 255 for x in vec)))
            c.commit()

    def test_inactive_without_table_or_when_empty(self):
        self.assertFalse(nv.active())
        self.add_vectors([])
        self.assertFalse(nv.active())

    def test_active_unless_chroma_path_given(self):
        self.add_vectors([(1, 0, (100, 0))])
        self.assertTrue(nv.active())
        with mock.patch.dict(os.environ, {'SB_CHROMA_PATH': self.tmp.name}):
            self.assertFalse(nv.active())

    def test_brief_read_failure_does_not_select_old_store(self):
        self.add_vectors([(1, 0, (100, 0))])
        real, calls = nv._ro, []

        def flaky(path):
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError('database is locked')
            return real(path)
        with mock.patch.object(nv, '_ro', flaky), mock.patch.object(nv.time, 'sleep'):
            self.assertTrue(nv.active())

    @unittest.skipIf(np is None, 'numpy 없음')
    def test_recheck_without_new_records_counts_as_fresh(self):
        self.add_vectors([(1, 0, (100, 0))])
        with mock.patch.object(nv, 'Embedder', lambda model: None):
            v = nv.NativeVectors(background=False)
            v.refresh()
            v.opened = 1.0
            v.refresh()
        self.assertGreater(v.opened, 1.0)

    def test_missing_counts_current_model_only(self):
        self.add_vectors([(1, 0, (100, 0))], model='old')
        self.add_vectors([(2, 0, (100, 0)), (2, 1, (0, 100))])
        with closing(nv._ro(self.db)) as db:
            self.assertEqual(nv.missing(db), (2, 2))
            with mock.patch.object(sb_health, 'VECTOR_WARN', 1):
                r = sb_health.check_native_vector(db)
        self.assertFalse(r['ok'])
        self.assertIn('2건', r['msg'])

    @unittest.skipIf(np is None, 'numpy 없음')
    def test_search_best_chunk_negative_values_and_project(self):
        self.add_vectors([(1, 0, (-100, 0)), (1, 1, (60, 80)), (2, 0, (100, 0)), (3, 0, (0, 100))])
        with mock.patch.object(nv, 'Embedder', lambda model: (lambda q: np.array([1.0, 0.0], dtype=np.float32))):
            v = nv.NativeVectors(background=False)
            v.refresh()
        self.assertIsNone(v.error)
        self.assertEqual([i for i, _ in v.search('q', 3)], [2, 1, 3])
        self.assertAlmostEqual(dict(v.search('q', 3))[1], 0.6, places=5)
        self.assertEqual([i for i, _ in v.search('q', 3, projects=['a'])], [1, 3])

    def test_unknown_model_is_error_not_crash(self):
        self.add_vectors([(1, 0, (100, 0))], model='brand-new-model')
        v = nv.NativeVectors(background=False)
        v.refresh()
        self.assertIsNone(v.search('q', 3))
        self.assertTrue(v.error)

    def test_version_warning_returns_at_next_major(self):
        self.add_vectors([(1, 0, (100, 0))])
        with mock.patch.object(sb_claude_mem, 'installed_version', return_value='17.20.1'):
            self.assertTrue(sb_health.check_claude_mem_version()['ok'])
        with mock.patch.object(sb_claude_mem, 'installed_version', return_value='18.0.0'):
            self.assertFalse(sb_health.check_claude_mem_version()['ok'])

    @unittest.skipIf(np is None, 'numpy 없음')
    def test_passing_error_clears_when_next_check_reads_again(self):
        self.add_vectors([(1, 0, (100, 0))])
        with mock.patch.object(nv, 'Embedder', lambda model: None):
            v = nv.NativeVectors(background=False)
            v.refresh()
            v.error = 'OperationalError: database is locked'
            v.refresh()
        self.assertIsNone(v.error)

    @unittest.skipIf(np is None, 'numpy 없음')
    def test_embed_is_reused_by_search(self):
        self.add_vectors([(1, 0, (100, 0)), (2, 0, (0, 100))])
        calls = []

        def embedder(q):
            calls.append(q)
            return np.array([1.0, 0.0], dtype=np.float32)
        with mock.patch.object(nv, 'Embedder', lambda model: embedder):
            v = nv.NativeVectors(background=False)
            self.assertIsNone(v.embed('q'))   # 적재 전
            v.refresh()
        emb = v.embed('q')
        self.assertEqual([i for i, _ in v.search('q', 1, emb)], [1])
        self.assertEqual(len(calls), 1)

    @unittest.skipIf(np is None, 'numpy 없음')
    def test_shared_search_borrows_or_loads_once(self):
        import io
        import json
        import urllib.request
        self.add_vectors([(1, 0, (100, 0)), (2, 0, (0, 100))])
        made = []

        def factory(model):
            made.append(model)
            return lambda q: np.array([1.0, 0.0], dtype=np.float32)
        nv._LOCAL.clear()
        self.addCleanup(nv._LOCAL.clear)

        import sb_recalld
        with mock.patch.object(nv, 'Embedder', factory):
            with mock.patch.object(sb_recalld, 'borrow', return_value=None):
                self.assertEqual(nv.search_shared('q', 1)[0][0][0], 1)
                nv.search_shared('q', 2)
            with mock.patch.object(urllib.request, 'urlopen', lambda *a, **k: io.BytesIO(json.dumps({'items': [[9, 0.5]]}).encode())):
                self.assertEqual(nv.search_shared('q', 1)[0], [(9, 0.5)])
        self.assertEqual(len(made), 1)

    @unittest.skipIf(np is None, 'numpy 없음')
    def test_intent_trains_from_native_prompt_vectors(self):
        import json
        import sb_intent
        self.add_vectors([(1, 0, (100, 0))])
        with closing(sqlite3.connect(self.db)) as c:
            c.execute('ALTER TABLE observations ADD COLUMN title TEXT')
            c.execute('CREATE TABLE user_prompts (id INTEGER PRIMARY KEY, prompt_text TEXT)')
            for i in range(1, 231):
                c.execute('INSERT INTO user_prompts VALUES (?,?)', (i, '업무 질문 %d' % i))
                c.execute("INSERT INTO search_vectors VALUES ('prompt',?,0,?,2,0.01,?,'',1)", (i, MODEL, bytes([100, i % 9])))
            c.commit()
        out = Path(self.tmp.name) / 'clf.json'
        with mock.patch.object(nv, 'Embedder', lambda model: (lambda q: np.array([0.0, 1.0], dtype=np.float32))):
            r = sb_intent.run_train(exclude=['업무 질문 1'], out=str(out))
        self.assertEqual((r['status'], r['n_pos']), ('ok', 229))
        m = json.loads(out.read_text(encoding='utf-8'))
        self.assertEqual((m['dim'], m['embedder']), (2, MODEL))
        self.assertGreater(sb_intent.score(m, [1.0, 0.0]), m['threshold'])
        self.assertLess(sb_intent.score(m, [0.0, 1.0]), m['threshold'])


class OllamaNotNeededTest(unittest.TestCase):
    def test_ensure_does_not_start_ollama_with_native_vectors(self):
        for native, calls in ((True, 0), (False, 1)):
            with mock.patch.object(sb_health, 'uses_ollama', return_value=True), \
                    mock.patch.object(sb_health, 'native_vectors', return_value=native), \
                    mock.patch.object(sb_health, 'observer_proxy', return_value=None), \
                    mock.patch.object(sb_health, 'ensure_worker', return_value=True), \
                    mock.patch.object(sb_health, 'ensure_ollama', return_value=True) as ollama, \
                    mock.patch('builtins.print'):
                sb_health.main(['ensure'])
            self.assertEqual(ollama.call_count, calls)


class KeywordSearchTest(unittest.TestCase):
    """본문을 나중에 읽는 키워드 검색이 예전 한 줄 질의와 같은 결과를 낸다."""

    OLD = 'SELECT obs_id, bm25(ko_fts), project, body FROM ko_fts WHERE ko_fts MATCH ?{} ORDER BY bm25(ko_fts), obs_id LIMIT ?'

    def test_same_rows_as_single_query(self):
        import random
        import sb_recalld
        rng = random.Random(3)
        with closing(sqlite3.connect(':memory:')) as c:
            c.execute('CREATE TABLE ko_docs (obs_id INTEGER PRIMARY KEY, project TEXT)')
            c.execute('CREATE VIRTUAL TABLE ko_fts USING fts5(obs_id UNINDEXED, project UNINDEXED, body)')
            for i in range(1, 400):
                p = rng.choice(['a', 'A', 'b'])
                c.execute('INSERT INTO ko_docs VALUES (?,?)', (i, p))
                c.execute('INSERT INTO ko_fts(rowid,obs_id,project,body) VALUES (?,?,?,?)',
                          (i, i, p, ' '.join(rng.choice('가 나 다 라 마'.split()) for _ in range(rng.randint(1, 6)))))
            for match in ('"가"', '"가" OR "나"', '"없음"'):
                for tags in (['a', 'A'], None):
                    want = c.execute(self.OLD.format(' AND project IN (?,?)'), (match, *tags, 30)).fetchall() if tags else []
                    seen = {r[0] for r in want}
                    want += [r for r in c.execute(self.OLD.format(''), (match, 30)) if r[0] not in seen]
                    search = sb_recalld.Engine.__new__(sb_recalld.Engine)._search
                    got = search(c, match, tags, 30) if tags else []
                    first = {r[0] for r in got}
                    got += [r for r in search(c, match, None, 30) if r[0] not in first]
                    self.assertEqual(got, want)


class StagingDirTest(unittest.TestCase):
    """스냅샷 자리로 옮겨질 폴더는 부모 권한을 물려받아야 한다 — 관리자 권한으로 만든 칸을 일반 권한 서버가 못 열던 원인."""

    @unittest.skipUnless(os.name == 'nt', '윈도우 권한')
    def test_inherits_parent_acl(self):
        import subprocess
        import sb_search
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / 'index'
            parent.mkdir()
            subprocess.run(['icacls', str(parent), '/grant', '*S-1-5-32-545:(OI)(CI)RX'], capture_output=True, check=True)
            made = sb_search._staging_dir(parent / 'slot')
            acl = subprocess.run(['icacls', str(made)], capture_output=True, check=True).stdout
        self.assertIn(b'(I)(OI)(CI)(RX)', acl)


if __name__ == '__main__':
    unittest.main()
