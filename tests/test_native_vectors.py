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
