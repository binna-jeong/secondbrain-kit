"""2026-10-05 감사 반영: 기간 질문 판정 정밀화, 회수 주입 잡음 제거, Stop 게이트 오탐 보정,
상태층 cross-scope 검증, 수집 제외 프로젝트 저장 차단, 메모리 폴더 project 기본값."""

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
sys.path.insert(0, str(ROOT / 'hooks'))
import recall_gate  # noqa: E402
import sb  # noqa: E402
import sb_config  # noqa: E402
import sb_memory  # noqa: E402
import sb_recall  # noqa: E402


class HistoryQuestionTests(unittest.TestCase):
    CASES = [
        ("<pasted_content id='x'>일정 7/16 회의</pasted_content> 이거 정리해줘", False),
        ("<pasted_content id='x'>잘린 붙여넣기 9/28 회의 했던 거", False),
        ("판매계획 9~12월에 반영 탭으로 연결 바꿔줘", False),
        ("최근 추세 기준으로 가정 다시 잡아줘", False),
        ("요청했던 안으로 정리해서 시트 만들어줘", False),
        ("이 시트에서 C열에 9/22 이후 수정된것만 조건부 서식으로 걸어서 확인할 수 있어?", False),
        ("A부터 순차적으로 진행해줘", False),
        ("단가는 왜 내려가는 가정이었지?! 그냥 목표였나?", True),
        ("저번주에 정리 도구 만들어놓고 쓰는 중인데 잘 되었는지", True),
        ("이번달에 한것들 정리해줘봐", True),
        ("거래처 계약 건 어떻게 됐어?", True),
        ("9/28에 보낸 메일 회신 왔나?", True),
        ("그거 어디까지 했지?", True),
    ]

    def test_cases(self) -> None:
        for prompt, expected in self.CASES:
            with self.subTest(prompt=prompt):
                self.assertEqual(sb_recall.is_history_question(prompt), expected)


class RefineTests(unittest.TestCase):
    def items(self):
        return [
            {'id': 1, 'title': '[automemory] 거래처 단가 계약 옛 판', 'project': 'work', '_d': '2026-09-26'},
            {'id': 2, 'title': '거래처 단가 계약 9/28 갱신', 'project': 'work', '_d': '2026-09-29'},
            {'id': 3, 'title': 'Daily 브리핑 9/30 매출', 'project': 'work', '_d': '2026-09-30'},
            {'id': 4, 'title': '운동 일정 정리', 'project': 'life', '_d': '2026-10-01'},
            {'id': 5, 'title': '거래처 단가 계약 메모', 'project': 'other', '_d': '2026-08-01'},
        ]

    def test_drops_superseded_brief_and_unrelated_cross_project_then_newest_first(self) -> None:
        with patch.object(sb_recall, 'superseded_ids', return_value={1}):
            out = sb_recall.refine(self.items(), '거래처 단가 계약 어떻게 됐어?', 'work')
        self.assertEqual([it['id'] for it in out], [2, 5])

    def test_brief_kept_when_asked(self) -> None:
        with patch.object(sb_recall, 'superseded_ids', return_value=set()):
            out = sb_recall.refine(self.items(), 'Daily 브리핑 매출 어제 어땠어', 'work')
        self.assertIn(3, [it['id'] for it in out])


class GateTests(unittest.TestCase):
    def write(self, events) -> str:
        fd, path = tempfile.mkstemp(suffix='.jsonl')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False) + '\n')
        self.addCleanup(os.unlink, path)
        return path

    def test_agent_with_recall_prompt_counts_as_recall(self) -> None:
        path = self.write([
            {'type': 'user', 'message': {'content': '지난주 한 일 정리해줘'}},
            {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'name': 'Agent', 'input': {'prompt': '`sb timeline --since 2026-09-26` 로 정리'}}]}},
        ])
        self.assertTrue(recall_gate.transcript_recall(path))

    def test_notification_turn_is_not_gated(self) -> None:
        path = self.write([
            {'type': 'user', 'message': {'content': '지난주 한 일 정리해줘'}},
            {'type': 'user', 'message': {'content': [{'type': 'text', 'text': '<task-notification>\n<task-id>x</task-id>'}]}},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '결과 전달'}]}},
        ])
        self.assertEqual(recall_gate.transcript_recall(path), 'notification')


class SaveGuardTests(unittest.TestCase):
    def test_excluded_projects(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / 'config').mkdir()
            (Path(home) / 'config' / 'automemory_exclude.txt').write_text('Workspace-private-notes\n', encoding='utf-8')
            settings = {'CLAUDE_MEM_EXCLUDED_PROJECTS': 'C:\\Users\\u\\.codex\\memories,C:/w/_sbeval/**'}
            with patch.dict(os.environ, {'SB_HOME': home}), \
                    patch.object(sb_memory.sb_config, 'claude_mem_settings', return_value=settings):
                os.environ.pop('SB_SAVE_ALLOW_EXCLUDED', None)
                self.assertTrue(sb_memory.is_excluded_project('private-notes'))
                self.assertTrue(sb_memory.is_excluded_project('_sbeval'))
                self.assertFalse(sb_memory.is_excluded_project('memories'))
                self.assertFalse(sb_memory.is_excluded_project('work'))
                with patch.dict(os.environ, {'SB_SAVE_ALLOW_EXCLUDED': '1'}):
                    self.assertFalse(sb_memory.is_excluded_project('private-notes'))

    def test_save_refuses_excluded_without_posting(self) -> None:
        with patch.object(sb_memory, 'is_excluded_project', return_value=True), \
                patch.object(sb_memory, '_post') as post, patch.object(sb_memory, 'journal'):
            with self.assertRaises(RuntimeError):
                sb_memory.save_memory('본문', '제목', 'private-notes',
                                      sb_memory.build_provenance(source='t', kind='manual', origin='t',
                                                                 created_by='t', content_hash='h'))
        post.assert_not_called()

    def test_default_project_from_memory_folder(self) -> None:
        path = os.path.join('C:' + os.sep, 'u', '.claude', 'projects', 'C--Users-u-Workspace-work', 'memory')
        with patch('sync_automemory.project_from_slug', return_value='Workspace-work'), \
                patch('sync_automemory.project_map', return_value={'Workspace-work': 'work'}):
            self.assertEqual(sb._default_project(path), 'work')
        self.assertEqual(sb._default_project(os.path.join('C:' + os.sep, 'w', 'work')), 'work')

    def test_default_project_uses_workspace_root_only_when_flag_on(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ):
            ws = Path(td) / 'demo-ws'
            sub = ws / '60-work'
            sub.mkdir(parents=True)
            (ws / 'CLAUDE.md').write_text('x', encoding='utf-8')
            os.environ.pop('SB_RECALL_ROOT_PROJECT', None)
            self.assertEqual(sb._default_project(str(sub)), '60-work')   # 기본은 지금 규칙(폴더 이름)
            os.environ['SB_RECALL_ROOT_PROJECT'] = '1'
            self.assertEqual(sb._default_project(str(sub)), 'demo-ws')


class RelabelHygieneTests(unittest.TestCase):
    def test_prune_keeps_newest_relabel_backups_only(self) -> None:
        import sb_relabel
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / 'claude-mem.db'
            db.write_text('x')
            other = Path(d) / 'claude-mem.bak-20260101-000000-dupfix.db'
            other.write_text('x')
            for i in range(8):
                p = Path(d) / ('claude-mem.bak-2026010%d-000000-relabel.db' % i)
                p.write_text('x')
                os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
            self.assertEqual(sb_relabel.prune_backups(db, keep=3), 5)
            left = sorted(p.name for p in Path(d).glob('*.bak-*'))
        self.assertIn(other.name, left)          # 재분류 백업이 아닌 것은 건드리지 않는다
        self.assertEqual(len([n for n in left if n.endswith('-relabel.db')]), 3)
        self.assertIn('claude-mem.bak-20260107-000000-relabel.db', left)

    @contextlib.contextmanager
    def _ledger(self, hours=None):
        """합성 원장 하나. (폴더, 원장, 기록 폴더)를 준다."""
        import sb_relabel
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ):
            for name in ('SB_RELABEL_BACKUP_HOURS', 'SB_KO_INDEX'):
                os.environ.pop(name, None)
            os.environ.update(SB_CLAUDE_MEM_DB=str(Path(d) / 'claude-mem.db'), SB_HOME=str(Path(d) / 'sb-home'))
            if hours is not None:
                os.environ['SB_RELABEL_BACKUP_HOURS'] = hours
            with contextlib.closing(sqlite3.connect(os.environ['SB_CLAUDE_MEM_DB'])) as db:
                db.execute('CREATE TABLE observations (id INTEGER PRIMARY KEY, project TEXT)')
                db.executemany('INSERT INTO observations VALUES (?, ?)', [(i, 'work') for i in range(1, 6)])
                db.commit()
            with patch.object(sb_relabel, 'RELABEL_KEEP', 5), contextlib.redirect_stdout(io.StringIO()):
                yield Path(d), Path(os.environ['SB_CLAUDE_MEM_DB']), Path(os.environ['SB_HOME']) / 'logs' / 'relabel'

    @staticmethod
    def _projects(db):
        with contextlib.closing(sqlite3.connect(str(db))) as con:
            return dict(con.execute('SELECT id, project FROM observations'))

    @staticmethod
    def _backup_of(journal):
        return Path(json.loads(Path(journal).read_text(encoding='utf-8'))['backup'])

    @staticmethod
    def _old_copy(root, logs, age, journal=True, mtime_age=None):
        """age 초 전에 뜬 재분류 사본. journal=False 면 예전 키트가 뜨다 죽은 반쪽."""
        stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(time.time() - age))
        copy = root / ('claude-mem.bak-%s-relabel.db' % stamp)
        copy.write_bytes(b'copy')
        at = time.time() - (age if mtime_age is None else mtime_age)
        os.utime(copy, (at, at))
        logs.mkdir(parents=True, exist_ok=True)
        if journal:
            (logs / ('relabel-%s.json' % stamp)).write_text('{}', encoding='utf-8')
        return copy

    def test_second_relabel_reuses_recent_copy_and_undo_still_works(self) -> None:
        import sb_relabel
        with self._ledger() as (root, db, _logs):
            first = sb_relabel.apply({1: 'kit'})
            second = sb_relabel.apply({2: 'kit', 3: 'kit'})
            self.assertEqual(len(list(root.glob('*.bak-*'))), 1)
            self.assertEqual(self._backup_of(first), self._backup_of(second))
            self.assertEqual(self._projects(self._backup_of(first)), {i: 'work' for i in range(1, 6)})   # 온전한 사본
            self.assertNotEqual(first, second)   # 같은 초에 돌아도 되돌리기 기록을 덮어쓰지 않는다
            sb_relabel.undo(str(second))
            self.assertEqual(self._projects(db), {1: 'kit', 2: 'work', 3: 'work', 4: 'work', 5: 'work'})
            sb_relabel.undo(str(first))
            self.assertEqual(self._projects(db), {i: 'work' for i in range(1, 6)})

    def test_zero_hours_copies_every_time(self) -> None:
        import sb_relabel
        with self._ledger(hours='0') as (root, _db, logs):
            old = self._old_copy(root, logs, 60)
            self.assertNotEqual(self._backup_of(sb_relabel.apply({1: 'kit'})), old)

    def test_only_a_finished_copy_inside_the_window_is_reused(self) -> None:
        import sb_relabel
        hour = 3600
        for label, reused, made in (
                ('23시간 전', True, dict(age=23 * hour)),
                ('25시간 전', False, dict(age=25 * hour)),
                ('journal 없음(뜨다 죽음)', False, dict(age=hour, journal=False)),
                ('시계가 뒤로 가 미래로 보임', False, dict(age=-2 * hour)),
                ('파일을 복사해 수정 시각만 새것', False, dict(age=40 * hour, mtime_age=hour)),
                ('시간대가 바뀌어 이름만 새것', False, dict(age=hour, mtime_age=30 * hour))):
            with self.subTest(label), self._ledger() as (root, db, logs):
                copy = self._old_copy(root, logs, **made)
                used = self._backup_of(sb_relabel.apply({1: 'kit'}))
                self.assertEqual(used == copy, reused)
                if not reused:
                    self.assertEqual(self._projects(used)[1], 'work')
                self.assertEqual(self._projects(db)[1], 'kit')

    def test_copy_killed_halfway_is_neither_reused_nor_counted(self) -> None:
        import sb_relabel
        with self._ledger() as (root, db, _logs):
            code = ('import os, sys; sys.path.insert(0, sys.argv[1]); import sb_relabel, sb_store; '
                    'sb_store.os.replace = lambda *a: os._exit(9); sb_relabel.apply({1: "kit"})')
            done = subprocess.run([sys.executable, '-c', code, str(Path(sb_relabel.__file__).parent)], capture_output=True)
            self.assertEqual(done.returncode, 9)
            left = list(root.glob('*.bak-*'))
            self.assertEqual(len(left), 1)
            self.assertFalse(left[0].name.endswith('.db'))
            self.assertEqual(self._projects(db)[1], 'work')          # 원장은 아직 그대로
            self.assertEqual(sb_relabel.prune_backups(db, keep=1), 0)
            with patch.object(sb_config, 'claude_mem_dir', return_value=root):   # 남은 용량은 doctor 가 센다
                spec = importlib.util.spec_from_file_location('sbkit_doctor_relabel', str(ROOT / 'installer' / 'doctor.py'))
                doctor = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(doctor)
                self.assertEqual(doctor._claude_mem_backups(), left)
            os.environ['SB_RELABEL_BACKUP_HOURS'] = '0'
            sb_relabel.apply({1: 'kit'})
            self.assertTrue(left[0].exists())                        # 방금 것은 다른 실행이 뜨는 중일 수 있다
            os.utime(left[0], (time.time() - 7200, time.time() - 7200))
            sb_relabel.apply({2: 'kit'})
            self.assertFalse(left[0].exists())

    def test_failed_rename_stops_before_ledger_change(self) -> None:
        import sb_relabel
        import sb_store
        with self._ledger() as (root, db, logs):
            with patch.object(sb_store, '_replace', side_effect=PermissionError('locked')):
                with self.assertRaises(PermissionError):
                    sb_relabel.apply({1: 'kit'})
            self.assertEqual(self._projects(db)[1], 'work')
            self.assertEqual(list(root.glob('*.bak-*')) + list(logs.glob('*.json')), [])

    def test_prune_never_removes_the_copy_just_written_to_journal(self) -> None:
        import sb_relabel
        with self._ledger() as (root, _db, logs), patch.object(sb_relabel, 'RELABEL_KEEP', 1):
            good = self._old_copy(root, logs, 7200)
            self._old_copy(root, logs, 3600, journal=False)          # 더 새롭지만 뜨다 죽은 것
            self._old_copy(root, logs, -86400)                       # 시계가 앞서 있던 때의 것
            self.assertEqual(self._backup_of(sb_relabel.apply({1: 'kit'})), good)
            self.assertEqual(list(root.glob('*.bak-*')), [good])

    def test_extra_env_pattern_from_config(self) -> None:
        import re
        import sb_relabel
        base = re.compile(sb_relabel.ENV_PATTERN, re.I)
        self.assertFalse(base.search('사내 보안 에이전트 제거'))
        self.assertTrue(re.compile(sb_relabel.ENV_PATTERN + '|보안 에이전트', re.I).search('사내 보안 에이전트 제거'))


if __name__ == '__main__':
    unittest.main()
