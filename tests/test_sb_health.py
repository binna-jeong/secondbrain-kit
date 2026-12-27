"""sb_health 점검·경고 문구와, 그것을 쓰는 야간 배치 순서·저장 자가복구 계약."""

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.insert(0, str(BIN))
import nightly  # noqa: E402
import sb_health  # noqa: E402
import sb_memory  # noqa: E402


class HealthTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix='sb-health-test-')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, {'SB_HOME': str(self.home), 'SB_WORKER_AUTOSTART': '0',
                                      'SB_OLLAMA_AUTOSTART': '0'})
        env.start()
        self.addCleanup(env.stop)
        (self.home / 'logs').mkdir()

    def status(self, **data) -> None:
        (self.home / 'logs' / 'nightly_status.json').write_text(json.dumps(data), encoding='utf-8')

    def test_nightly_missing_failed_and_stale(self) -> None:
        self.assertFalse(sb_health.check_nightly()['ok'])
        self.status(date=date.today().isoformat(), status='ok')
        self.assertTrue(sb_health.check_nightly()['ok'])
        self.status(date=date.today().isoformat(), status='failed', failed_stages=['automemory'])
        r = sb_health.check_nightly()
        self.assertFalse(r['ok'])
        self.assertIn('automemory', r['msg'])
        self.status(date=(date.today() - timedelta(days=3)).isoformat(), status='ok')
        r = sb_health.check_nightly()
        self.assertFalse(r['ok'])
        self.assertEqual(r['age_days'], 3)
        self.assertIn('3일째 미실행', r['msg'])

    def test_warning_line_lists_only_failures(self) -> None:
        self.assertEqual(sb_health.warning_line({'a': {'ok': True, 'msg': ''}}), '')
        line = sb_health.warning_line({'a': {'ok': False, 'msg': 'Ollama 꺼짐'},
                                       'b': {'ok': True, 'msg': ''},
                                       'c': {'ok': False, 'msg': '벡터 미반영 9건'}})
        self.assertTrue(line.startswith('⚠ 기록층 점검: '))
        self.assertIn('Ollama 꺼짐 · 벡터 미반영 9건', line)

    def test_capture_failures_lead_the_warning(self) -> None:
        # 기록이 아예 안 쌓이는 문제는 판 경고 같은 다른 줄에 묻히지 않게 따로 앞세운다
        line = sb_health.warning_line({'claude-mem-version': {'ok': False, 'msg': '판 범위 밖'},
                                       'capture': {'ok': False, 'msg': '새 기록 1건'}})
        self.assertTrue(line.startswith('🚨 기록이 쌓이지 않음: 새 기록 1건'))
        self.assertIn('그 밖에: 판 범위 밖', line)

    @staticmethod
    def capture_db(prompts_ms, obs_ms):
        import sqlite3
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE user_prompts (created_at_epoch INTEGER)')
        db.execute('CREATE TABLE observations (created_at_epoch INTEGER)')
        db.executemany('INSERT INTO user_prompts VALUES (?)', [(t,) for t in prompts_ms])
        db.executemany('INSERT INTO observations VALUES (?)', [(t,) for t in obs_ms])
        return db

    def test_capture_ratio(self) -> None:
        now = 1_800_000_000_000
        recent = [now - i * 60_000 for i in range(10)]
        old = [now - 13 * 3600_000] * 50
        # 발화 10건에 관측 2건(예전 관측은 창 밖) → 멈춤
        r = sb_health.check_capture(self.capture_db(recent, recent[:2] + old), now_ms=now)
        self.assertFalse(r['ok'])
        self.assertIn('발화 10건에 새 기록 2건', r['msg'])
        self.assertTrue(sb_health.check_capture(self.capture_db(recent, recent * 3), now_ms=now)['ok'])
        self.assertTrue(sb_health.check_capture(self.capture_db(recent[:5], []), now_ms=now)['ok'])   # 발화가 적으면 판정 안 함
        import sqlite3
        self.assertTrue(sb_health.check_capture(sqlite3.connect(':memory:'), now_ms=now)['ok'])   # 표 없음

    def test_observer_failures(self) -> None:
        cm = self.home / 'cm'
        cm.mkdir()
        with patch.dict(os.environ, {'SB_CLAUDE_MEM_DIR': str(cm)}):
            self.assertTrue(sb_health.check_observer()['ok'])   # 파일 없음
            (cm / 'observer-health.json').write_text(json.dumps(
                {'consecutiveFailures': 5, 'lastErrorKind': 'rate_limit'}), encoding='utf-8')
            r = sb_health.check_observer()
            self.assertFalse(r['ok'])
            self.assertIn('연속 실패 5회(rate_limit)', r['msg'])
            (cm / 'observer-health.json').write_text(json.dumps({'consecutiveFailures': 0}), encoding='utf-8')
            self.assertTrue(sb_health.check_observer()['ok'])

    def test_capture_marker_stale_or_active(self) -> None:
        cm = self.home / 'cm'
        cm.mkdir()
        marker = cm / 'CAPTURE_BROKEN'
        marker.write_text('worker could not be launched', encoding='utf-8')
        ms = int(marker.stat().st_mtime * 1000)
        with patch.dict(os.environ, {'SB_CLAUDE_MEM_DIR': str(cm)}):
            r = sb_health.check_capture_marker(self.capture_db([], [ms - 1000]))
            self.assertFalse(r['ok'])   # 표식 뒤로 새 관측 없음
            r = sb_health.check_capture_marker(self.capture_db([], [ms + 1000]))
            self.assertTrue(r['ok'])
            self.assertTrue(r['stale'])
            marker.unlink()
            self.assertEqual(sb_health.check_capture_marker(self.capture_db([], [])), {'ok': True})

    def test_spool_reports_only_new_expirations(self) -> None:
        cm = self.home / 'cm'
        (cm / 'state' / 'hook-spool' / 'expired').mkdir(parents=True)
        for i in range(3):
            (cm / 'state' / 'hook-spool' / 'expired' / ('e%d.json' % i)).write_text('{}')
        with patch.dict(os.environ, {'SB_CLAUDE_MEM_DIR': str(cm)}):
            first = sb_health.check_spool({})
            again = sb_health.check_spool({'spool': {'expired': 3}})
        self.assertEqual(first['new_expired'], 3)
        self.assertFalse(first['ok'])
        self.assertTrue(again['ok'])

    def cm(self) -> Path:
        cm = self.home / 'cm'
        cm.mkdir(exist_ok=True)
        env = patch.dict(os.environ, {'SB_CLAUDE_MEM_DIR': str(cm)})
        env.start()
        self.addCleanup(env.stop)
        return cm

    def vectors(self, docs) -> None:
        """docs: (종류, 번호) 목록. Chroma 가 만드는 표·색인과 같은 꼴로 넣는다. 기록 하나가 조각 여러 개일 수 있다."""
        chroma = self.cm() / 'chroma'
        chroma.mkdir()
        with closing(sqlite3.connect(chroma / 'chroma.sqlite3')) as c, c:
            c.execute('CREATE TABLE embedding_metadata (id INTEGER, key TEXT NOT NULL, string_value TEXT, int_value INTEGER, '
                      'PRIMARY KEY (id, key))')
            c.execute('CREATE INDEX embedding_metadata_int_value ON embedding_metadata (key, int_value) WHERE int_value IS NOT NULL')
            for i, (kind, number) in enumerate(docs):
                c.execute("INSERT INTO embedding_metadata VALUES (?, 'doc_type', ?, NULL)", (i, kind))
                c.execute("INSERT INTO embedding_metadata VALUES (?, 'sqlite_id', NULL, ?)", (i, number))

    def test_vector_missing_is_exact_when_other_records_share_the_numbers(self) -> None:
        # 관측 3번은 색인에 없지만 요약 3번이 있다. 번호만 보면 있는 것으로 잘못 센다. 9번은 어디에도 없다.
        docs = [('observation', n) for n in (1, 2, 2, 4, 5, 6, 7, 7, 8, 10)]
        docs += [('session_summary', n) for n in (1, 2, 3)] + [('user_prompt', n) for n in (1, 2, 3, 4, 5)]
        self.vectors(docs)
        for shared in ((), (5,)):
            r = sb_health.check_vector(range(1, 11), *shared)
            self.assertEqual((r['missing'], r['max_vector_id'], r['ok']), (2, 10, True), shared)

    def test_run_checks_passes_the_highest_number_other_records_use(self) -> None:
        with closing(sqlite3.connect(self.cm() / 'claude-mem.db')) as c, c:
            for table, top in (('observations', 9), ('session_summaries', 4), ('user_prompts', 7)):
                c.execute('CREATE TABLE %s (id INTEGER PRIMARY KEY)' % table)
                c.executemany('INSERT INTO %s VALUES (?)' % table, [(n,) for n in range(1, top + 1)])
        with patch.object(sb_health, 'check_vector', side_effect=lambda ids, shared: {'ok': True, 'seen': (len(ids), shared)}):
            result = sb_health.run_checks(services=False, worker=False, recall=False)
        self.assertEqual(result['vector']['seen'], (9, 7))

    def test_chroma_pending_missing_normal_and_backlog(self) -> None:
        cm = self.cm()
        r = sb_health.check_chroma_pending()
        self.assertTrue(r['ok'])
        self.assertEqual(r['skipped'], 'no sync state')
        state = cm / 'chroma-sync-state.json'
        state.write_text(json.dumps({'a': {'observations': 3, 'pending': {'observations': [1, 2], 'prompts': [5]}},
                                     'b': {'observations': 1}, 'odd': 7}), encoding='utf-8')
        r = sb_health.check_chroma_pending()
        self.assertTrue(r['ok'])
        self.assertEqual((r['pending'], r['kinds']), (3, {'observations': 2, 'prompts': 1}))
        state.write_text(json.dumps({'a': {'pending': {'observations': list(range(150))}},
                                     'b': {'pending': {'summaries': list(range(60))}}}), encoding='utf-8')
        r = sb_health.check_chroma_pending()
        self.assertFalse(r['ok'])
        self.assertIsNone(r['fix'])   # 원인 해소 + 워커 재시작이 필요 — 자동 복구 대상이 아니다
        self.assertIn('Chroma 대기 210건', sb_health.warning_line({'chroma-pending': r}))
        state.write_text('{broken', encoding='utf-8')
        r = sb_health.check_chroma_pending()
        self.assertFalse(r['ok'])
        self.assertIn('판독 실패', r['msg'])

    def test_chroma_log_counts_recent_tagged_lines_only(self) -> None:
        cm = self.cm()
        from datetime import datetime
        now = datetime(2026, 10, 30, 12, 0, 0)
        r = sb_health.check_chroma_log(now)
        self.assertTrue(r['ok'])
        self.assertEqual(r['skipped'], 'no logs')
        logs = cm / 'logs'
        logs.mkdir()
        err = '[{}.123] [ERROR] [CHROMA_SYNC] circuit breaker open, skipping write\n'
        # 어제 장애 30줄(이미 끝난 장애) + 오늘 훅 줄(명령 문자열에 같은 문구) + INFO 줄 — 모두 등급에 안 들어간다
        (logs / 'claude-mem-2026-10-29.log').write_text(err.format('2026-10-29 09:00:00') * 30, encoding='utf-8')
        today = logs / 'claude-mem-2026-10-30.log'
        today.write_text('[2026-10-30 11:00:00.000] [INFO ] [HOOK  ] → PostToolUse: Bash(grep "prewarm failed")\n'
                         '[2026-10-30 11:00:01.000] [ERROR] [HOOK  ] Chroma search failed in command text\n'
                         '[2026-10-30 11:00:02.000] [INFO ] [CHROMA_SYNC] Chroma search failed (info only)\n'
                         + err.format('2026-10-30 05:00:00'), encoding='utf-8')
        r = sb_health.check_chroma_log(now)
        self.assertTrue(r['ok'])
        self.assertEqual((r['recent'], r['total_2d'], r['last']), (0, 31, '2026-10-30 05:00:00'))
        with today.open('a', encoding='utf-8') as f:
            f.write(err.format('2026-10-30 10:30:00') * 15)
            f.write('[2026-10-30 10:31:00.000] [WARN ] [CHROMA_MCP] prewarm failed: spawn error\n' * 5)
        r = sb_health.check_chroma_log(now)
        self.assertFalse(r['ok'])
        self.assertEqual(r['recent'], 20)
        self.assertIsNone(r['fix'])
        self.assertIn('최근 6시간 20건', r['msg'])

    def test_chroma_log_counts_ollama_batch_add_failures(self) -> None:
        # Ollama 가 꺼졌을 때 워커가 남기는 실제 줄 모양. 예전 패턴으로는 하루 수백 줄이 0건으로 보였다.
        cm = self.cm()
        from datetime import datetime
        (cm / 'logs').mkdir()
        line = ('[2026-10-30 11:00:00.000] [ERROR] [CHROMA_SYNC] Batch add failed — watermark will not advance for '
                'this batch {collection=cm__claude-mem, batchSize=6} chroma-mcp tool "chroma_add_documents" returned '
                "error: Failed to add documents to collection 'cm__claude-mem': Failed to connect to Ollama. Please "
                'check that Ollama is downloaded, running and accessible.\n')
        (cm / 'logs' / 'claude-mem-2026-10-30.log').write_text(
            line * 19 + '[2026-10-30 11:01:00.000] [WARN ] [CHROMA_MCP] Failed to connect to Ollama\n',
            encoding='utf-8')
        r = sb_health.check_chroma_log(datetime(2026, 10, 30, 12, 0, 0))
        self.assertFalse(r['ok'])
        self.assertEqual(r['recent'], 20)   # 한 줄에 두 문구가 함께 있어도 한 번만 센다

    def test_restart_worker_respects_test_env(self) -> None:
        with patch.object(sb_health.subprocess, 'run') as run:
            self.assertEqual(sb_health.restart_worker(wait=0), 'fail')
        run.assert_not_called()

    def test_claude_mem_version_out_of_range_is_warning_only(self) -> None:
        import sb_claude_mem
        with patch.object(sb_claude_mem, 'installed_version', return_value='13.39.0'):
            r = sb_health.check_claude_mem_version()
        self.assertFalse(r['ok'])
        self.assertIsNone(r['fix'])   # 고치기 없음 — 경고만
        self.assertIn('13.39.0', sb_health.warning_line({'claude-mem-version': r}))
        with patch.object(sb_claude_mem, 'installed_version', return_value=sb_claude_mem.RECOMMENDED):
            self.assertTrue(sb_health.check_claude_mem_version()['ok'])
        with patch.object(sb_claude_mem, 'installed_version', return_value=None):
            self.assertTrue(sb_health.check_claude_mem_version()['ok'])   # 미설치는 다른 점검(worker)이 잡는다

    def test_session_start_warns_once_per_claude_mem_version(self) -> None:
        # 이슈 #12: 범위 밖 판이라는 경고가 매 세션 떴다 — 판이 바뀐 뒤 첫 세션에만 띄운다
        import importlib.util
        spec = importlib.util.spec_from_file_location('sc_version_notice', str(BIN.parent / 'hooks' / 'session_context.py'))
        sc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sc)

        def session(version):
            r = {'claude-mem-version': {'ok': False, 'version': version, 'msg': 'claude-mem %s 범위 밖' % version},
                 'nightly': {'ok': False, 'msg': '야간 배치 실패'}}
            sc._quiet_seen_version(r, {})
            return sb_health.warning_line(r)

        # 사람이 보지 않는 세션(관찰기·예약 실행 claude -p)에는 판 경고를 넣지 않고, 본 것으로 치지도 않는다
        for env in ({'CLAUDE_MEM_INTERNAL': '1'}, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'}):
            with patch.dict(os.environ, env):
                line = session('17.0.2')
            self.assertNotIn('17.0.2', line)
            self.assertIn('야간 배치 실패', line)
        with patch.dict(os.environ):
            for key in ('CLAUDE_MEM_INTERNAL', 'SB_RECALL', 'CLAUDE_CODE_ENTRYPOINT'):
                os.environ.pop(key, None)
            self.assertIn('17.0.2', session('17.0.2'))
            second = session('17.0.2')
            self.assertNotIn('17.0.2', second)
            self.assertIn('야간 배치 실패', second)   # 다른 경고는 그대로 뜬다
            self.assertIn('17.1.0', session('17.1.0'))   # 판이 바뀌면 다시 한 번

    def restart_with(self, pids, up: bool = True):
        """재시작 전후 /api/health pid 를 pids 순서로 돌려주며 restart_worker 를 부른다."""
        root = self.home / 'plugin'
        (root / 'scripts').mkdir(parents=True, exist_ok=True)
        (root / 'scripts' / 'bun-runner.js').write_text('', encoding='utf-8')
        with patch.dict(os.environ, {'SB_WORKER_AUTOSTART': '1'}), \
                patch.object(sb_health, 'plugin_root', return_value=root), \
                patch.object(sb_health.shutil, 'which', return_value='node'), \
                patch.object(sb_health, '_wait_worker', return_value=up), \
                patch.object(sb_health, 'ensure_worker', return_value=up), \
                patch.object(sb_health, 'worker_pid', side_effect=pids), \
                patch.object(sb_health.subprocess, 'run') as run:
            os.environ.pop('SB_MEM_BASE_URL', None)
            return sb_health.restart_worker(wait=0), run, root

    def test_restart_worker_uses_claude_mem_restart_command(self) -> None:
        result, run, root = self.restart_with([100, 200])
        self.assertEqual(result, 'ok')   # pid 가 바뀌었다 — 새 워커가 기동 백필을 돈다
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], 'node')
        self.assertEqual(cmd[-2:], [str(root / 'scripts' / 'worker-service.cjs'), 'restart'])

    def test_restart_worker_noop_when_pid_unchanged(self) -> None:
        # restart 가 아무것도 안 했는데 원래 워커가 응답하면 ok 가 아니다
        self.assertEqual(self.restart_with([100, 100])[0], 'noop')
        self.assertEqual(self.restart_with([100, None])[0], 'noop')   # pid 를 못 읽으면 바뀐 걸 확인 못 한다
        self.assertEqual(self.restart_with([None, 300])[0], 'ok')
        self.assertEqual(self.restart_with([100], up=False)[0], 'fail')

    def test_worker_pid_reads_health_pid(self) -> None:
        class Resp:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self.body

        with patch.object(sb_health.urllib.request, 'urlopen', return_value=Resp(b'{"status":"ok","pid":4321}')):
            self.assertEqual(sb_health.worker_pid(), 4321)
        with patch.object(sb_health.urllib.request, 'urlopen', return_value=Resp(b'{"status":"ok"}')):
            self.assertIsNone(sb_health.worker_pid())
        with patch.object(sb_health.urllib.request, 'urlopen', side_effect=urllib.error.URLError('down')):
            self.assertIsNone(sb_health.worker_pid())

    def test_run_checks_includes_chroma_items(self) -> None:
        self.cm()
        with patch.dict(os.environ, {'SB_CLAUDE_MEM_DB': str(self.home / 'none.db'), 'SB_HEALTH_OLLAMA': '0'}):
            r = sb_health.run_checks(services=False, recall=False)
        self.assertTrue(r['chroma-pending']['ok'])
        self.assertTrue(r['chroma-log']['ok'])

    def test_ensure_worker_respects_test_env(self) -> None:
        with patch.object(sb_health, 'worker_up', return_value=False), \
                patch.object(sb_health.subprocess, 'run') as run:
            self.assertFalse(sb_health.ensure_worker(wait=0))
        run.assert_not_called()


class ChromaOwnerTests(unittest.TestCase):
    """2026-11-09 포트 전환 때 옛 워커가 Chroma 쓰기 잠금을 쥔 채 남아 새 워커를 이틀간 막았다."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix='sb-owner-test-')
        self.addCleanup(tmp.cleanup)
        self.cm = Path(tmp.name)
        (self.cm / 'chroma').mkdir()
        env = patch.dict(os.environ, {'SB_CLAUDE_MEM_DIR': str(self.cm)})
        env.start()
        self.addCleanup(env.stop)
        from datetime import datetime, timezone
        self.now = datetime(2026, 11, 16, 1, 0, 0, tzinfo=timezone.utc)

    def write(self, lock_pid: int, worker_pid: int, started: str = '2026-11-16T00:00:00.000Z') -> None:
        (self.cm / 'chroma' / '.claude-mem-chroma-writer.lock').write_text(json.dumps({'pid': lock_pid}), encoding='utf-8')
        (self.cm / 'worker.pid').write_text(json.dumps({'pid': worker_pid, 'port': 37761, 'startedAt': started}),
                                            encoding='utf-8')

    def check(self, cmdlines):
        with patch.object(sb_health, '_proc_cmdline', side_effect=lambda pid: cmdlines.get(pid)):
            return sb_health.check_chroma_owner(self.now)

    def test_no_files_or_same_pid_is_ok(self) -> None:
        self.assertEqual(self.check({})['skipped'], 'no lock or worker.pid')
        self.write(10, 10)
        self.assertTrue(self.check({})['ok'])

    def test_orphan_worker_holding_lock_is_flagged(self) -> None:
        self.write(47616, 46140)
        w = 'bun.exe worker-service.cjs --daemon'
        r = self.check({47616: w, 46140: w})
        self.assertFalse(r['ok'])
        self.assertEqual((r['fix'], r['lock_pid']), ('chroma-owner', 47616))

    def test_dead_or_foreign_lock_holder_and_fresh_worker_are_not_flagged(self) -> None:
        w = 'bun.exe worker-service.cjs --daemon'
        self.write(47616, 46140)
        self.assertTrue(self.check({46140: w})['ok'])                       # 낡은 잠금 — 워커가 스스로 지운다
        self.assertTrue(self.check({47616: 'notepad.exe', 46140: w})['ok'])  # PID 재사용
        self.write(47616, 46140, started='2026-11-16T00:58:00.000Z')         # 막 뜬 워커(재시작 중 전환기)
        self.assertTrue(self.check({47616: w, 46140: w})['ok'])

    def test_kill_rechecks_worker_before_killing(self) -> None:
        with patch.object(sb_health, '_proc_cmdline', return_value='notepad.exe'), \
                patch.object(sb_health.subprocess, 'run') as run:
            self.assertFalse(sb_health.kill_orphan_worker(123))
        run.assert_not_called()


class VectorBackfillTests(unittest.TestCase):
    """벡터 미반영은 워커 시작 때만 백필된다 — 서비스가 떠 있으면 --fix 가 하루 1회 워커를 재시작한다."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix='sb-backfill-test-')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / 'logs').mkdir()
        (self.home / 'logs' / 'nightly.log').write_text('', encoding='utf-8')   # installed_home() 표식
        env = patch.dict(os.environ, {'SB_HOME': str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('SB_HEALTH_NO_WRITE', None)
        self.addCleanup(patch.stopall)
        self.restart = patch.object(sb_health, 'restart_worker', return_value='ok').start()
        patch.object(sb_health, 'ensure_worker', return_value=True).start()
        patch.object(sb_health, 'worker_up', return_value=True).start()
        patch.object(sb_health, 'uses_ollama', return_value=False).start()
        patch.dict(os.environ, {'SB_NATIVE_VECTORS': '0'}).start()   # Chroma+Ollama 를 쓰는 PC 의 동작을 본다 — 이 PC 의 실제 DB 에 따라 갈리지 않게
        self.state = self.home / 'logs' / 'worker-restart.json'

    @staticmethod
    def backlog(worker_ok: bool = True) -> dict:
        return {'worker': {'ok': worker_ok}, 'vector': {'ok': False, 'missing': 120, 'fix': 'worker'}}

    def test_live_worker_restarted_once_per_day(self) -> None:
        self.assertIn('vector-backfill:ok', sb_health.fix(self.backlog()))
        self.assertIn('vector-backfill:cooldown', sb_health.fix(self.backlog()))
        self.assertEqual(self.restart.call_count, 1)
        self.assertEqual(json.loads(self.state.read_text(encoding='utf-8'))['date'], date.today().isoformat())
        self.state.write_text(json.dumps({'date': (date.today() - timedelta(days=1)).isoformat()}), encoding='utf-8')
        self.assertIn('vector-backfill:ok', sb_health.fix(self.backlog()))   # 다음 날엔 다시 한 번
        self.assertEqual(self.restart.call_count, 2)

    def test_failed_restart_still_uses_the_days_chance(self) -> None:
        self.restart.return_value = 'fail'
        self.assertIn('vector-backfill:fail', sb_health.fix(self.backlog()))
        self.assertIn('vector-backfill:cooldown', sb_health.fix(self.backlog()))
        self.assertEqual(self.restart.call_count, 1)

    def test_noop_restart_recorded_not_ok(self) -> None:
        self.restart.return_value = 'noop'   # 재시작 전후 pid 가 같다 — 원래 워커가 응답했을 뿐
        self.assertIn('vector-backfill:noop', sb_health.fix(self.backlog()))
        state = json.loads(self.state.read_text(encoding='utf-8'))
        self.assertEqual((state['date'], state['result']), (date.today().isoformat(), 'noop'))
        self.assertIn('vector-backfill:cooldown', sb_health.fix(self.backlog()))
        self.assertEqual(self.restart.call_count, 1)

    def test_no_restart_when_not_needed_or_useless(self) -> None:
        def tags(done):
            return [d for d in done if d.startswith('vector-backfill')]
        self.assertEqual(tags(sb_health.fix(self.backlog(worker_ok=False))), [])   # 꺼져 있던 워커는 기동이 백필한다
        with patch.object(sb_health, 'uses_ollama', return_value=True), \
                patch.object(sb_health, 'ensure_ollama', return_value=False), \
                patch.object(sb_health, 'ollama_up', return_value=False):
            self.assertEqual(tags(sb_health.fix(self.backlog())), [])   # 임베딩 서버가 아직 꺼져 있으면 무의미
        ok = {'worker': {'ok': True}, 'vector': {'ok': True, 'missing': 3}, 'ko-index': {'ok': False, 'fix': None}}
        self.assertEqual(tags(sb_health.fix(ok)), [])
        self.restart.assert_not_called()
        self.assertFalse(self.state.exists())   # 하루 1회 기회를 쓰지 않았다

    def test_ollama_started_now_then_restart_backfills(self) -> None:
        with patch.object(sb_health, 'uses_ollama', return_value=True), \
                patch.object(sb_health, 'ensure_ollama', return_value=True), \
                patch.object(sb_health, 'ollama_up', return_value=True):
            backlog = self.backlog()
            backlog['vector']['fix'] = 'ollama'
            done = sb_health.fix(backlog)
        self.assertEqual(done, ['ollama:ok', 'vector-backfill:ok'])
        self.restart.assert_called_once()


class HiddenWindowTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'windows only')
    def test_background_flags_hide_console(self) -> None:
        flags = sb_health._detached()['creationflags']
        self.assertTrue(flags & 0x08000000)    # CREATE_NO_WINDOW
        self.assertFalse(flags & 0x00000008)   # DETACHED_PROCESS 와 같이 주면 NO_WINDOW 가 무시된다


class RecallSelfTestTests(unittest.TestCase):
    def db(self, rows):
        import sqlite3
        con = sqlite3.connect(':memory:')
        con.execute('CREATE TABLE observations (id INTEGER, project TEXT, title TEXT, created_at_epoch INTEGER)')
        con.executemany('INSERT INTO observations VALUES (?,?,?,?)', rows)
        return con

    def test_server_down_is_a_fixable_failure(self) -> None:
        import sb_recalld
        with patch.object(sb_recalld, 'is_up', return_value=False):
            r = sb_health.check_recall(self.db([]))
        self.assertFalse(r['ok'])
        self.assertEqual(r['fix'], 'recalld')

    def test_sample_must_come_back(self) -> None:
        import io
        import sb_recalld
        con = self.db([(10, 'work', '거래처 단가 계약 회신 정리 완료', 1_000_000)])

        def fake(ids):
            body = json.dumps({'items': [{'id': i} for i in ids]}).encode('utf-8')
            return io.BytesIO(body)

        with patch.object(sb_recalld, 'is_up', return_value=True), \
                patch.object(sb_recalld, 'superseded_ids', return_value=set()):
            with patch.object(sb_health.urllib.request, 'urlopen', return_value=fake([10, 3])):
                self.assertTrue(sb_health.check_recall(con)['ok'])
            with patch.object(sb_health.urllib.request, 'urlopen', return_value=fake([3, 4])):
                bad = sb_health.check_recall(con)
        self.assertFalse(bad['ok'])
        self.assertIn('#10', bad['msg'])

    def test_one_timeout_is_retried_not_reported(self) -> None:
        import io
        import sb_recalld
        con = self.db([(10, 'work', '거래처 단가 계약 회신 정리 완료', 1_000_000)])
        ok = io.BytesIO(json.dumps({'items': [{'id': 10}]}).encode('utf-8'))
        with patch.object(sb_recalld, 'is_up', return_value=True),                 patch.object(sb_recalld, 'superseded_ids', return_value=set()),                 patch.object(sb_health.urllib.request, 'urlopen', side_effect=[TimeoutError('timed out'), ok]):
            r = sb_health.check_recall(con)
        self.assertTrue(r['ok'])
        self.assertTrue(r['slow'])

    def test_two_timeouts_fail(self) -> None:
        import sb_recalld
        con = self.db([(10, 'work', '거래처 단가 계약 회신 정리 완료', 1_000_000)])
        with patch.object(sb_recalld, 'is_up', return_value=True),                 patch.object(sb_recalld, 'superseded_ids', return_value=set()),                 patch.object(sb_health.urllib.request, 'urlopen', side_effect=TimeoutError('timed out')):
            r = sb_health.check_recall(con)
        self.assertFalse(r['ok'])
        self.assertEqual(r['fix'], 'recalld')

    def test_reranker_load_failure_is_reported(self) -> None:
        import io
        import sb_recalld

        def health(body):
            return io.BytesIO(json.dumps(body).encode('utf-8'))

        with patch.dict(os.environ, {'SB_RECALLD_RERANK': '1', 'SB_RECALLD_HYBRID': '1'}), \
                patch.object(sb_recalld, 'is_up', return_value=True):
            with patch.object(sb_health.urllib.request, 'urlopen',
                              return_value=health({'reranker': False, 'reranker_error': 'No module named sentence_transformers'})):
                bad = sb_health.check_reranker()
            with patch.object(sb_health.urllib.request, 'urlopen', return_value=health({'reranker': False, 'reranker_error': None})):
                loading = sb_health.check_reranker()
            with patch.object(sb_health.urllib.request, 'urlopen', return_value=health({'reranker': True, 'reranker_error': None})):
                good = sb_health.check_reranker()
        self.assertFalse(bad['ok'])
        self.assertIn('재순위기', bad['msg'])
        self.assertTrue(loading['ok'])   # 적재 중은 판정하지 않는다
        self.assertTrue(good['ok'])
        with patch.dict(os.environ, {'SB_RECALLD_RERANK': '0'}):
            self.assertEqual(sb_health.check_reranker().get('skipped'), 'rerank off by setting')
        with patch.object(sb_recalld, 'is_up', return_value=False):
            self.assertTrue(sb_health.check_reranker()['ok'])

    def test_usage_counts_recent_events_only(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            logs = Path(home) / 'logs'
            logs.mkdir()
            import time as _t
            now = _t.strftime('%Y-%m-%dT%H:%M:%S')
            (logs / 'recall.jsonl').write_text('\n'.join([
                json.dumps({'ts': now, 'ids': [1], 'hint': True}),
                json.dumps({'ts': now, 'ids': []}),
                json.dumps({'ts': '2020-01-01T00:00:00', 'ids': [2]})]), encoding='utf-8')
            (logs / 'recall-gate.jsonl').write_text(json.dumps({'ts': now, 'decision': 'block'}), encoding='utf-8')
            with patch.dict(os.environ, {'SB_HOME': home}):
                u = sb_health.recall_usage(7)
        self.assertEqual((u['injections'], u['empty'], u['history_hints'], u['gate_block']), (2, 1, 1, 1))


class EnvironmentAwareTests(unittest.TestCase):
    def test_ollama_checked_only_when_installed_for_embeddings(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            with patch.object(sb_health.Path, 'home', return_value=Path(home)):
                os.environ.pop('SB_HEALTH_OLLAMA', None)
                self.assertFalse(sb_health.uses_ollama())        # 기본 임베딩 PC — 경고 대상 아님
                (Path(home) / '.chroma_env').write_text('CHROMA_OPENAI_API_KEY=ollama\n', encoding='utf-8')
                self.assertTrue(sb_health.uses_ollama())
                with patch.dict(os.environ, {'SB_HEALTH_OLLAMA': '0'}):
                    self.assertFalse(sb_health.uses_ollama())

    def test_startup_check_skips_worker_and_recall(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            env = {'SB_HOME': home, 'SB_CLAUDE_MEM_DIR': home, 'SB_CLAUDE_MEM_DB': str(Path(home) / 'none.db'),
                   'SB_HEALTH_OLLAMA': '0'}
            with patch.dict(os.environ, env), \
                    patch.object(sb_health, 'worker_up', side_effect=AssertionError('must not probe worker')), \
                    patch.object(sb_health, 'check_recall', side_effect=AssertionError('must not self-test')):
                r = sb_health.run_checks(worker=False, recall=False)
        self.assertNotIn('worker', r)
        self.assertNotIn('ollama', r)


class NightlyOrderTests(unittest.TestCase):
    def test_pii_runs_before_preflight_and_can_be_turned_off(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            mask = Path(d) / 'pii_mask.py'
            mask.write_text('def mask(s):\n    return s\n')
            with patch.dict(os.environ, {'SB_PII_MASK': str(mask)}):
                os.environ.pop('SB_NIGHTLY_PII', None)
                names = [s.name for s in nightly.build_stages()]
                os.environ['SB_NIGHTLY_PII'] = '0'
                try:
                    off = [s.name for s in nightly.build_stages()]
                finally:
                    os.environ.pop('SB_NIGHTLY_PII', None)
            with patch.dict(os.environ, {'SB_PII_MASK': '0'}):
                masked_off = [s.name for s in nightly.build_stages()]
        self.assertNotIn('pii', off)
        self.assertNotIn('pii', masked_off)
        # 마스킹 모듈이 있으면 기존처럼 돈다. 단 워커를 죽이므로 반드시 워커 재기동(preflight) 앞
        self.assertEqual(names[:3], ['pii', 'preflight', 'ko-index'])
        self.assertLess(names.index('preflight'), names.index('automemory'))
        self.assertEqual(names[-1], 'health')


class SaveSelfHealTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix='sb-save-heal-')
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'SB_HOME': tmp.name, 'SB_PII_MASK': '0'})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('SB_MEM_BASE_URL', None)
        patch.object(sb_memory, 'already_saved', return_value=False).start()
        patch.object(sb_memory.time, 'sleep').start()
        self.addCleanup(patch.stopall)

    def prov(self):
        return sb_memory.build_provenance(source='t', kind='manual', origin='t', created_by='t', content_hash='h')

    def test_connection_refused_starts_worker_then_saves(self) -> None:
        refused = urllib.error.URLError(ConnectionRefusedError(10061, 'refused'))
        with patch.object(sb_memory, '_post', side_effect=[refused, (200, '{"success":true,"id":7}')]), \
                patch.object(sb_health, 'ensure_worker', return_value=True) as ensure:
            self.assertEqual(sb_memory.save_memory('본문', '제목', 'proj', self.prov()), 7)
        ensure.assert_called_once()

    def test_explicit_base_url_never_autostarts(self) -> None:
        refused = urllib.error.URLError(ConnectionRefusedError(10061, 'refused'))
        with patch.object(sb_memory, '_post', side_effect=[refused, (200, '{"success":true,"id":8}')]), \
                patch.object(sb_health, 'ensure_worker') as ensure:
            sb_memory.save_memory('본문', '제목', 'proj', self.prov(), base_url='http://127.0.0.1:1')
        ensure.assert_not_called()

    def test_other_errors_do_not_autostart(self) -> None:
        with patch.object(sb_memory, '_post', side_effect=[(500, 'x'), (200, '{"success":true,"id":9}')]), \
                patch.object(sb_health, 'ensure_worker') as ensure:
            sb_memory.save_memory('본문', '제목', 'proj', self.prov())
        ensure.assert_not_called()


class RecallVectorsTests(unittest.TestCase):
    """회수 서버가 벡터 없이 답하고 있으면 경고한다(2026-12-06~24 에 18일간 아무 경고가 없었다)."""

    def check(self, health, states=(), started_ago=3600, native=False):
        import io
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / 'logs'
            logs.mkdir()
            stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now - 60))
            old = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now - 90000))
            rows = [{'ts': old, 'gate': {'vectors': 'off'}}] * 9 + [{'ts': stamp, 'gate': {'vectors': s}} for s in states]
            (logs / 'recall.jsonl').write_text('\n'.join(json.dumps(r) for r in rows), encoding='utf-8')
            body = json.dumps(dict({'started': now - started_ago}, **health)).encode()
            with patch.dict(os.environ, {'SB_HOME': tmp}), patch.object(sb_health, 'native_vectors', return_value=native), \
                    patch.object(sb_health.urllib.request, 'urlopen', return_value=contextlib.closing(io.BytesIO(body))):
                return sb_health.check_recall_vectors()

    def test_load_error_warns(self):
        r = self.check({'vectors': False, 'vectors_error': '[WinError 5] denied'})
        self.assertFalse(r['ok'])
        self.assertIn('WinError 5', r['msg'])

    def test_loading_is_not_a_warning_until_grace_passes(self):
        self.assertTrue(self.check({'vectors': False, 'vectors_error': None}, started_ago=20)['ok'])
        self.assertFalse(self.check({'vectors': False, 'vectors_error': None}, started_ago=3600)['ok'])

    def test_consecutive_off_answers_warn_even_if_server_says_loaded(self):
        self.assertFalse(self.check({'vectors': True, 'vectors_error': None}, ['on'] + ['off'] * 5)['ok'])
        self.assertTrue(self.check({'vectors': True, 'vectors_error': None}, ['off'] * 4 + ['on'])['ok'])

    def test_answers_before_this_server_started_do_not_count(self):
        self.assertTrue(self.check({'vectors': True, 'vectors_error': None}, ['on'])['ok'])

    def test_refresh_error_with_fresh_vectors_waits(self):
        self.assertTrue(self.check({'vectors': True, 'vectors_error': 'locked', 'vectors_age_s': 60})['ok'])
        self.assertFalse(self.check({'vectors': True, 'vectors_error': 'locked', 'vectors_age_s': 5 * 86400})['ok'])

    def test_server_left_on_old_store_warns(self):
        r = self.check({'vectors': True, 'vectors_error': None}, ['on'], native=True)
        self.assertFalse(r['ok'])
        self.assertIn('옛 벡터 저장소', r['msg'])
        self.assertTrue(self.check({'vectors': True, 'vectors_error': None, 'vectors_source': 'claude-mem'}, native=True)['ok'])


class SessionStartHealthTests(unittest.TestCase):
    """세션 시작 훅의 점검: 금방 끝나는 것만 직접 하고 나머지는 직전 결과를 알린 뒤, 백그라운드 점검을 한 번만 띄운다."""

    @classmethod
    def setUpClass(cls) -> None:
        import importlib.util
        spec = importlib.util.spec_from_file_location('sc_health_line', str(BIN.parent / 'hooks' / 'session_context.py'))
        cls.sc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.sc)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix='sb-health-start-')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / 'logs').mkdir()
        env = patch.dict(os.environ, {'SB_HOME': tmp.name, 'SB_CLAUDE_MEM_DIR': tmp.name,
                                      'SB_KO_INDEX': str(self.home / 'ko.sqlite')})
        env.start()
        self.addCleanup(env.stop)
        for key in ('CLAUDE_MEM_INTERNAL', 'SB_RECALL', 'CLAUDE_CODE_ENTRYPOINT', 'SB_HEALTH', 'SB_HEALTH_AUTOFIX'):
            os.environ.pop(key, None)
        with contextlib.closing(sqlite3.connect(str(self.home / 'claude-mem.db'))) as db, db:
            db.execute('CREATE TABLE observations (id INTEGER PRIMARY KEY, title TEXT, created_at TEXT, created_at_epoch INTEGER)')
            db.execute('CREATE TABLE user_prompts (id INTEGER PRIMARY KEY, created_at_epoch INTEGER)')
        with contextlib.closing(sqlite3.connect(str(self.home / 'ko.sqlite'))) as db, db:
            db.execute('CREATE TABLE ko_meta (key TEXT, value TEXT)')
            db.execute("INSERT INTO ko_meta VALUES ('max_id', '0')")
        (self.home / 'logs' / 'nightly_status.json').write_text(json.dumps({'date': date.today().isoformat(), 'status': 'ok'}))
        (self.home / 'logs' / 'nightly.log').write_text('')
        import sb_claude_mem
        popen = patch.object(sb_health.subprocess, 'Popen')
        for p in (popen, patch.object(sb_claude_mem, 'installed_version', return_value=None),   # 이 PC 에 깔린 판과 무관하게
                  patch.object(self.sc, 'exposure_skip_reason', side_effect=lambda raw: raw.get('skip', ''))):
            mock = p.start()
            self.addCleanup(p.stop)
            if p is popen:
                self.popen, self.popen_patch = mock, popen

    def last(self, minutes_ago=60, **checks) -> None:
        at = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        (self.home / 'logs' / 'health.json').write_text(
            json.dumps(dict({'checked_at': at.isoformat(timespec='seconds')}, **checks)), encoding='utf-8')

    def commands(self) -> list:
        return [c.args[0][2:] for c in self.popen.call_args_list]

    def test_slow_checks_are_not_run_in_the_hook(self) -> None:
        slow = ('worker_up', 'proxy_up', 'ollama_up', 'check_automemory', 'check_native_vector', 'check_vector', 'check_decisions',
                'check_recall', 'check_reranker', 'check_recall_vectors', 'check_chroma_pending', 'check_chroma_log',
                'check_chroma_owner', 'recall_usage')
        with contextlib.ExitStack() as stack:
            for name in slow:
                stack.enter_context(patch.object(sb_health, name, side_effect=AssertionError(name + ' must not run in the hook')))
            self.assertEqual(self.sc.health_line({}), '')

    def test_last_failure_is_shown_with_its_time_and_repair_starts(self) -> None:
        self.last(**{'observer-proxy': {'ok': False, 'msg': '프록시 꺼짐', 'fix': 'proxy'}})
        line = self.sc.health_line({})
        self.assertRegex(line, r'프록시 꺼짐 \(직전 점검 \d\d-\d\d \d\d:\d\d\)')
        self.assertTrue(line.endswith('(자동 복구 시작)'))
        self.assertEqual(self.commands(), [['--fix', '--quiet', '--startup']])

    def test_stale_worker_db_and_version_results_are_not_carried(self) -> None:
        bad = {'ok': False, 'msg': '낡은 결과', 'fix': None}
        self.last(worker=dict(bad, fix='worker'), db=bad, nightly=bad, capture=bad, **{'claude-mem-version': bad})
        self.assertEqual(self.sc.health_line({}), '')

    def test_live_capture_stop_still_leads_the_line(self) -> None:
        self.last(automemory={'ok': False, 'msg': '메모리 대기 1건', 'fix': 'automemory'})
        (self.home / 'observer-health.json').write_text(json.dumps({'consecutiveFailures': 9}), encoding='utf-8')
        line = self.sc.health_line({})
        self.assertTrue(line.startswith('🚨 기록이 쌓이지 않음: 관찰기 연속 실패 9회'), line)
        self.assertIn('메모리 대기 1건', line)

    def test_loss_counted_by_the_background_check_is_still_told(self) -> None:
        spool = self.home / 'state' / 'hook-spool' / 'expired'
        spool.mkdir(parents=True)
        for i in range(2):
            (spool / ('%d.json' % i)).write_text('{}')
        self.last(spool={'ok': False, 'msg': '세션 기록 만료(유실) 2건', 'expired': 2, 'new_expired': 2, 'fix': None})
        self.assertIn('유실) 2건 (직전 점검', self.sc.health_line({}))
        self.last(spool={'ok': True, 'msg': '', 'expired': 2, 'new_expired': 0, 'fix': None})
        self.assertEqual(self.sc.health_line({}), '')

    def test_healthy_or_missing_result_still_refreshes_in_background(self) -> None:
        self.assertEqual(self.sc.health_line({}), '')   # health.json 없음
        self.assertEqual(len(self.commands()), 1)
        self.assertEqual(self.sc.health_line({}), '')   # 방금 띄웠으니 또 띄우지 않는다
        self.assertEqual(len(self.commands()), 1)

    def test_recent_check_is_not_repeated(self) -> None:
        self.last(minutes_ago=2, automemory={'ok': False, 'msg': '메모리 대기 1건', 'fix': 'automemory'})
        line = self.sc.health_line({})
        self.assertIn('메모리 대기 1건', line)
        self.assertNotIn('자동 복구 시작', line)   # 띄우지 않았으면 띄웠다고 말하지 않는다
        self.assertEqual(self.commands(), [])

    def test_unattended_session_refreshes_only_when_there_is_something_to_fix(self) -> None:
        self.sc.health_line({'skip': 'noninteractive'})
        self.assertEqual(self.commands(), [])
        self.last(automemory={'ok': False, 'msg': '메모리 대기 1건', 'fix': 'automemory'})
        self.assertIn('자동 복구 시작', self.sc.health_line({'skip': 'noninteractive'}))
        self.assertEqual(len(self.commands()), 1)

    def test_autofix_off_checks_without_repair_and_uninstalled_home_spawns_nothing(self) -> None:
        self.last(automemory={'ok': False, 'msg': '메모리 대기 1건', 'fix': 'automemory'})
        with patch.dict(os.environ, {'SB_HEALTH_AUTOFIX': '0'}):
            self.assertNotIn('자동 복구 시작', self.sc.health_line({}))
        self.assertEqual(self.commands(), [['--quiet', '--startup']])
        (self.home / 'logs' / 'health-refresh.stamp').unlink()
        (self.home / 'logs' / 'nightly.log').unlink()
        self.sc.health_line({})
        self.assertEqual(len(self.commands()), 1)

    def test_sessions_starting_together_claim_one_refresh(self) -> None:
        self.popen_patch.stop()   # 진짜 프로세스 여섯 개로 본다(SB_HOME 은 계속 임시 폴더)
        self.assertEqual(os.environ['SB_HOME'], str(self.home))
        go = self.home / 'go'
        code = ('import os,sys,time\nsys.path.insert(0, sys.argv[1])\nimport sb_health\n'
                'open(sys.argv[2] + "." + str(os.getpid()), "w").close()\n'
                'while not os.path.exists(sys.argv[2]): time.sleep(0.005)\nprint(sb_health.claim_refresh({}))')
        ps = [subprocess.Popen([sys.executable, '-c', code, str(BIN), str(go)], stdout=subprocess.PIPE, text=True) for _ in range(6)]
        deadline = time.time() + 60
        while len(list(self.home.glob('go.*'))) < 6 and time.time() < deadline:
            time.sleep(0.05)
        go.write_text('')
        out = [p.communicate(timeout=60)[0].strip() for p in ps]
        self.assertEqual(sorted(out), ['False'] * 5 + ['True'])
        self.assertTrue((self.home / 'logs' / 'health-refresh.stamp').is_file())


class ProxyAndWriteTests(unittest.TestCase):
    def test_localhost_proxy_is_tried_on_ipv4_first(self) -> None:
        tried = []

        def connect(addr, timeout):
            tried.append(addr[0])
            if addr[0] != '::1':
                raise OSError('refused')
            return contextlib.nullcontext()

        with patch('socket.create_connection', side_effect=connect):
            self.assertTrue(sb_health.proxy_up('http://localhost:3456/x'))   # ::1 에만 열린 프록시도 찾는다
            self.assertEqual(tried, ['127.0.0.1', '::1'])
            tried.clear()
            self.assertFalse(sb_health.proxy_up('http://10.0.0.1:1'))
            self.assertEqual(tried, ['10.0.0.1'])

    def test_busy_worker_gets_a_second_longer_look(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {'SB_HOME': home, 'SB_CLAUDE_MEM_DIR': home, 'SB_CLAUDE_MEM_DB': str(Path(home) / 'none.db')}), \
                    patch.object(sb_health, 'needs_ollama', return_value=False), \
                    patch.object(sb_health, 'worker_up', side_effect=[False, True]) as up:
                self.assertTrue(sb_health.run_checks(recall=False, deep=False)['worker']['ok'])
        self.assertGreater(up.call_args_list[1].args[0], 5)   # 두 번째는 5초 넘게 기다린다

    def test_write_survives_a_reader_holding_the_file(self) -> None:
        real, calls = os.replace, []

        def replace(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError(5, 'in use')
            real(a, b)

        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {'SB_HOME': home}):
            with patch.object(sb_health.os, 'replace', side_effect=replace):
                sb_health.write({'ok': True})
            self.assertEqual(sb_health.load_last(), {'ok': True})
            self.assertEqual([p.name for p in (Path(home) / 'logs').iterdir()], ['health.json'])   # 임시 파일이 남지 않는다


if __name__ == '__main__':
    unittest.main()
