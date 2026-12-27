import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import xml.dom.minidom
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inst = load('sbkit_install', 'installer/install.py')
trust = load('sbkit_codex_trust', 'installer/codex_trust.py')
doctor = load('sbkit_doctor', 'installer/doctor.py')
sys.path.insert(0, str(ROOT / 'hooks'))
import codex_hook  # noqa: E402


class StripOursTest(unittest.TestCase):
    def test_strips_current_and_moved_kit_keeps_others(self):
        vpy = inst.posix(inst.VPY)
        hooks = {'SessionStart': [
            {'hooks': [{'type': 'command', 'command': inst.py_cmd('hooks/session_context.py')}]},
            # 키트 폴더를 옮기기 전의 옛 항목
            {'hooks': [{'type': 'command', 'command': '"%s" "/old/place/kit/hooks/sb_recall.py"' % vpy}]},
            {'hooks': [{'type': 'command', 'command': 'node /somewhere/else/hooks/sb_recall.py'}]},
            {'matcher': 'x', 'hooks': [{'type': 'command', 'command': 'echo user-hook'}]},
        ]}
        out = inst._strip_ours(hooks)
        cmds = [h['command'] for g in out['SessionStart'] for h in g['hooks']]
        self.assertEqual(cmds, ['node /somewhere/else/hooks/sb_recall.py', 'echo user-hook'])

    def test_reinstall_is_idempotent(self):
        hooks = {}
        for _ in range(2):
            hooks = inst._strip_ours(hooks)
            inst._codex_add(hooks, 'Stop', None, 'hooks/codex_hook.py', ['summarize'], 60)
        self.assertEqual(len(hooks['Stop']), 1)


class ClaudeHooksTest(unittest.TestCase):
    def _install(self, version, existing=None):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / '.claude').mkdir()
            (home / '.claude' / 'settings.json').write_text(json.dumps(existing or {}), encoding='utf-8')
            with mock.patch.object(inst, 'HOME', home), mock.patch.object(inst, 'DRY', False), \
                    mock.patch.object(inst, 'claude_version', return_value=version):
                inst.claude_hooks(None)
            return json.loads((home / '.claude' / 'settings.json').read_text(encoding='utf-8'))['hooks']

    def test_failure_hook_only_on_supported_claude(self):
        # 2.1.101 이전은 모르는 훅 이벤트 하나로 settings.json 전체를 무시한다
        self.assertNotIn('PostToolUseFailure', self._install((2, 1, 90)))
        self.assertNotIn('PostToolUseFailure', self._install((0,)))
        self.assertIn('PostToolUseFailure', self._install((2, 1, 306)))

    def test_user_hook_with_same_role_is_not_duplicated(self):
        user = {'hooks': {'UserPromptSubmit': [{'hooks': [{'type': 'command', 'command': 'python3 /x/hooks/sb-recall.py'}]}]}}
        cmds = [h['command'] for g in self._install((2, 1, 306), user)['UserPromptSubmit'] for h in g['hooks']]
        self.assertEqual(cmds, ['python3 /x/hooks/sb-recall.py'])


class HasEquivalentTest(unittest.TestCase):
    def _hooks(self, event, command):
        return {event: [{'hooks': [{'type': 'command', 'command': command}]}]}

    def test_user_hook_with_arguments_is_same_role(self):
        # 마지막 토큰('claude')만 보던 옛 판별은 인자가 붙은 명령을 다른 훅으로 봤다
        ours = inst.py_cmd('hooks/session_context.py', '--harness', 'claude')
        self.assertTrue(inst._has_equivalent(
            self._hooks('SessionStart', 'python3 /x/hooks/session_context.py claude'), 'SessionStart', ours))

    def test_sh_wrapper_is_same_role(self):
        self.assertTrue(inst._has_equivalent(
            self._hooks('Stop', 'bash "/x/hooks/recall_gate.sh"'), 'Stop', inst.py_cmd('hooks/recall_gate.py')))
        self.assertTrue(inst._has_equivalent(
            self._hooks('SessionStart', '/x/session_context.sh claude'), 'SessionStart',
            inst.py_cmd('hooks/session_context.py', '--harness', 'claude')))

    def test_hyphen_name_and_windows_path(self):
        ours = inst.py_cmd('hooks/sb_recall.py')
        self.assertTrue(inst._has_equivalent(self._hooks('UserPromptSubmit', 'python3 /x/sb-recall.py'),
                                             'UserPromptSubmit', ours))
        self.assertTrue(inst._has_equivalent(self._hooks('UserPromptSubmit', '"C:\\Users\\Jo Doe\\h\\sb_recall.py" codex'),
                                             'UserPromptSubmit', ours))

    def test_other_scripts_and_other_events_are_not_same_role(self):
        ours = inst.py_cmd('hooks/session_context.py', '--harness', 'claude')
        # 옛 판별은 우리 명령의 마지막 인자 'claude' 를 스크립트 이름으로 착각했다
        self.assertFalse(inst._has_equivalent(self._hooks('SessionStart', 'python3 /x/claude.py'), 'SessionStart', ours))
        self.assertFalse(inst._has_equivalent(self._hooks('SessionStart', 'node /x/session_context.py.js'),
                                              'SessionStart', ours))
        self.assertFalse(inst._has_equivalent(self._hooks('Stop', 'python3 /x/session_context.py'), 'SessionStart', ours))

    def test_install_does_not_double_register(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / '.claude').mkdir()
            user = {'hooks': {'SessionStart': [{'hooks': [{'type': 'command',
                                                           'command': 'python3 /x/hooks/session_context.py claude'}]}],
                              'Stop': [{'hooks': [{'type': 'command', 'command': 'bash /x/hooks/recall_gate.sh'}]}]}}
            (home / '.claude' / 'settings.json').write_text(json.dumps(user), encoding='utf-8')
            with mock.patch.object(inst, 'HOME', home), mock.patch.object(inst, 'DRY', False), \
                    mock.patch.object(inst, 'claude_version', return_value=(2, 1, 306)):
                for _ in range(2):   # 재설치해도 같다
                    inst.claude_hooks(None)
            hooks = json.loads((home / '.claude' / 'settings.json').read_text(encoding='utf-8'))['hooks']
        self.assertEqual(len(hooks['SessionStart']), 1)
        self.assertEqual(len(hooks['Stop']), 1)
        self.assertEqual(len(hooks['PreToolUse']), 1)   # 사용자 훅이 없는 이벤트엔 키트 훅을 건다
        self.assertTrue(inst._is_ours(hooks['PreToolUse'][0]['hooks'][0]['command']))

    def test_same_script_is_kit_old_form_but_name_only_match_is_loose(self):
        # 같은 .py 이름(경로·인자만 다름)은 키트의 예전 형식, .sh 래퍼 등 이름만 겹치면 다른 도구의 것일 수 있다
        ours = inst.py_cmd('hooks/session_context.py', '--harness', 'claude')
        old = 'python3 /old/hooks/session_context.py claude'
        self.assertEqual(inst._find_equivalent(self._hooks('SessionStart', old), 'SessionStart', ours), (old, True))
        self.assertEqual(inst._find_equivalent(self._hooks('UserPromptSubmit', 'python3 /x/sb-recall.py'),
                                               'UserPromptSubmit', inst.py_cmd('hooks/sb_recall.py')),
                         ('python3 /x/sb-recall.py', True))
        sh = 'bash ~/tool/session_context.sh'
        self.assertEqual(inst._find_equivalent(self._hooks('SessionStart', sh), 'SessionStart', ours), (sh, False))
        both = {'SessionStart': [{'hooks': [{'command': sh}]}, {'hooks': [{'command': old}]}]}
        self.assertEqual(inst._find_equivalent(both, 'SessionStart', ours), (old, True))   # 같은 .py 를 먼저
        self.assertIsNone(inst._find_equivalent({}, 'SessionStart', ours))

    def test_install_log_names_the_loose_user_hook(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / '.claude').mkdir()
            user = {'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'bash ~/tool/session_context.sh'}]}],
                              'UserPromptSubmit': [{'hooks': [{'type': 'command', 'command': 'python3 /x/sb-recall.py'}]}]}}
            (home / '.claude' / 'settings.json').write_text(json.dumps(user), encoding='utf-8')
            with mock.patch.object(inst, 'HOME', home), mock.patch.object(inst, 'DRY', False), \
                    mock.patch.object(inst, 'LOG', []) as log, mock.patch('sys.stdout'), \
                    mock.patch.object(inst, 'claude_version', return_value=(2, 1, 306)):
                inst.claude_hooks(None)
        warned = [m for m in log if '⚠' in m]
        self.assertEqual(len(warned), 1, log)
        self.assertIn('⚠ 사용자 훅 bash ~/tool/session_context.sh 을 같은 역할로 보고 건너뜀', warned[0])
        self.assertIn('SessionStart', warned[0])
        # 키트의 예전 형식(같은 .py)은 기존처럼 ⚠ 없이 건너뛴다
        self.assertTrue(any('건너뜀: UserPromptSubmit' in m for m in log), log)


class EmbedNumBatchTest(unittest.TestCase):
    # Ollama 는 bge-m3 를 -b 2048 -ub 2048 로 띄워 2048토큰 뒤를 조용히 버린다 → 모델에 num_batch 8192 를 넣는다
    def test_create_after_pull_with_num_batch(self):
        seen = {}

        def fake_run(cmd, check=True, capture=False, env=None, cwd=None):
            seen['argv'] = [str(c) for c in cmd]
            seen['modelfile'] = Path(cmd[-1]).read_text(encoding='utf-8')
            return subprocess.CompletedProcess(cmd, 0, '', '')
        with mock.patch.object(inst, 'run', side_effect=fake_run), mock.patch.object(inst, 'DRY', False):
            inst.ensure_embed_num_batch('ollama')
        self.assertEqual(seen['argv'][:3], ['ollama', 'create', 'bge-m3'])
        self.assertIn('FROM bge-m3\n', seen['modelfile'])
        self.assertIn('PARAMETER num_batch 8192', seen['modelfile'])

    def test_create_failure_is_reported_not_raised(self):
        with mock.patch.object(inst, 'run', return_value=subprocess.CompletedProcess([], 1, '', 'boom')), \
                mock.patch.object(inst, 'DRY', False), mock.patch.object(inst, 'say') as say:
            inst.ensure_embed_num_batch('ollama')
        self.assertIn('num_batch 설정 실패', say.call_args[0][0])

    def test_num_batch_uses_given_model(self):
        seen = {}

        def fake_run(cmd, check=True, capture=False, env=None, cwd=None):
            seen['argv'] = [str(c) for c in cmd]
            seen['modelfile'] = Path(cmd[-1]).read_text(encoding='utf-8')
            return subprocess.CompletedProcess(cmd, 0, '', '')
        with mock.patch.object(inst, 'run', side_effect=fake_run), mock.patch.object(inst, 'DRY', False):
            inst.ensure_embed_num_batch('ollama', 'bge-m3-ko')
        self.assertEqual(seen['argv'][:3], ['ollama', 'create', 'bge-m3-ko'])
        self.assertIn('FROM bge-m3-ko\n', seen['modelfile'])

    def test_doctor_parses_num_batch(self):
        self.assertEqual(doctor.parse_num_batch('num_batch                      8192'), 8192)
        self.assertEqual(doctor.parse_num_batch('num_ctx 4096\nnum_batch 512\n'), 512)
        self.assertEqual(doctor.parse_num_batch(''), 0)
        self.assertEqual(doctor.parse_num_batch('stop "x"'), 0)


class EmbedModelTest(unittest.TestCase):
    # 기본 임베딩은 BGE-m3-ko(공개 GGUF, 리비전·sha256 고정) — 받지 못하면 bge-m3 로 내려간다
    def test_sources_are_pinned(self):
        self.assertEqual(inst.EMBED_MODEL, 'bge-m3-ko')
        self.assertGreaterEqual(len(inst.EMBED_GGUF), 2)
        for url, sha in inst.EMBED_GGUF:
            self.assertRegex(url, r'/resolve/[0-9a-f]{40}/')
            self.assertRegex(sha, r'^[0-9a-f]{64}$')

    def test_precreate_takes_model_argument(self):
        self.assertIn('model_name=sys.argv[2]', inst.PRECREATE)

    def test_download_skips_bad_checksum_and_uses_next_source(self):
        import hashlib
        import io
        good = b'gguf-bytes'
        sources = [('https://example/a', '0' * 64), ('https://example/b', hashlib.sha256(good).hexdigest())]

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(inst, 'EMBED_GGUF', sources), \
                mock.patch.object(inst, 'say'), mock.patch('urllib.request.urlopen', side_effect=lambda req, timeout=0: Resp(good)):
            out = inst.download_gguf(Path(tmp) / 'm.gguf')
            self.assertIsNotNone(out)
            self.assertEqual(out.read_bytes(), good)
            self.assertFalse((Path(tmp) / 'm.part').exists())

    def test_existing_model_is_reused_without_download(self):
        with mock.patch.object(inst, 'DRY', False), mock.patch.object(inst, 'ollama_num_batch', return_value=8192), \
                mock.patch.object(inst, 'download_gguf') as dl, mock.patch.object(inst, 'say'):
            self.assertEqual(inst.ensure_embed_model('ollama'), 'bge-m3-ko')
        dl.assert_not_called()

    def test_falls_back_to_bge_m3_when_download_fails(self):
        calls = []
        with mock.patch.object(inst, 'DRY', False), mock.patch.object(inst, 'ollama_num_batch', return_value=None), \
                mock.patch.object(inst, 'download_gguf', return_value=None), mock.patch.object(inst, 'say'), \
                mock.patch.object(inst, 'WARNINGS', []) as warnings, \
                mock.patch.object(inst, 'run', side_effect=lambda cmd, **k: calls.append([str(c) for c in cmd]) or subprocess.CompletedProcess(cmd, 0, '', '')):
            self.assertEqual(inst.ensure_embed_model('ollama'), 'bge-m3')
        self.assertIn(['ollama', 'pull', 'bge-m3'], calls)
        self.assertEqual(len(warnings), 1)

    def test_collection_model_reads_schema(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            con = sqlite3.connect(Path(tmp) / 'chroma.sqlite3')
            con.execute('CREATE TABLE collections (name TEXT, schema_str TEXT)')
            con.execute("INSERT INTO collections VALUES ('cm__claude-mem', ?)",
                        ('{"embedding_function":{"type":"known","name":"openai","config":{"model_name":"bge-m3-ko"}}}',))
            con.commit(); con.close()
            self.assertEqual(inst.collection_model(Path(tmp)), 'bge-m3-ko')
            self.assertEqual(inst.chroma_ef_name(Path(tmp)), 'openai')
        self.assertEqual(inst.collection_model(Path('/nonexistent-dir')), '')


class ChromaPinTest(unittest.TestCase):
    def _with_fixture(self, version):
        """플러그인 캐시를 tests/fixtures/claude-mem/<version>.cjs 조각으로 흉내 낸다."""
        tmp = Path(tempfile.mkdtemp())
        root = tmp / 'plugins' / 'cache' / 'thedotmack' / 'claude-mem' / version / 'scripts'
        root.mkdir(parents=True)
        (root / 'worker-service.cjs').write_text(
            (Path(__file__).parent / 'fixtures' / 'claude-mem' / (version + '.cjs')).read_text(encoding='utf-8'), encoding='utf-8')
        return mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(tmp)})

    def test_chroma_uvx_pins_pydantic(self):
        with self._with_fixture('13.34.2'):
            args, ok = inst.chroma_uvx_args(settings={})
        self.assertTrue(ok)
        i = args.index('pydantic<2.14')
        self.assertEqual(args[i - 1], '--with')
        self.assertEqual(args[:2], ['--python', '3.13'])
        self.assertEqual(args[-2:], ['--from', 'chroma-mcp==0.2.6'])

    def test_worker_path_gets_pinned_tool(self):
        # 워커는 자기 인자로 uvx 를 부르므로 같은 요구를 만족하는 고정 도구를 깔아 둔다
        with self._with_fixture('13.34.2'), \
                mock.patch.object(inst, 'read_json', return_value={}), \
                mock.patch.object(inst, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            inst.pin_chroma_mcp({'uv': 'uv'})
        argv = run.call_args[0][0]
        self.assertEqual(argv[:3], ['uv', 'tool', 'install'])
        self.assertIn('pydantic<2.14', argv)
        self.assertIn('chromadb==1.5.9', argv)   # 13.29+ 워커 요구 — 빠지면 chromadb 새 판에서 재사용이 끊긴다
        self.assertEqual(argv[-1], 'chroma-mcp==0.2.6')
        self.assertNotIn('--from', argv)

    def test_pinned_tool_is_superset_of_worker_args(self):
        # uvx 는 도구가 워커의 --python·모든 --with 를 만족할 때만 재사용한다(2026-11-15 격리 실측)
        for version in ('13.24.23', '13.34.2', '13.39.0'):
            with self._with_fixture(version):
                args, ok = inst.chroma_uvx_args(settings={})
                withs, ver, parsed = inst.sb_claude_mem.worker_chroma_spec()
            self.assertTrue(ok and parsed, version)
            tool_with = [args[i + 1] for i, a in enumerate(args) if a == '--with']
            self.assertTrue(set(withs) <= set(tool_with), version)
            self.assertEqual(sum(1 for w in tool_with if w.startswith('pydantic')), 1, version)
            self.assertEqual(args[-1], 'chroma-mcp==' + ver, version)

    def test_pin_uses_recommended_defaults_before_first_plugin_install(self):
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': tempfile.mkdtemp()}), \
                mock.patch.object(inst, 'read_json', return_value={}), \
                mock.patch.object(inst, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                mock.patch.object(inst, 'WARNINGS', []) as warnings:
            inst.pin_chroma_mcp({'uv': 'uv'})
        argv = run.call_args[0][0]
        self.assertIn('chromadb==1.5.9', argv)   # 기본값 = 권장판 워커 인자
        self.assertEqual(warnings, [])

    def test_pin_skips_when_plugin_dir_is_broken(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / 'plugins' / 'cache' / 'thedotmack' / 'claude-mem' / '13.99.0').mkdir(parents=True)   # scripts 없음
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(tmp)}), \
                mock.patch.object(inst, 'read_json', return_value={}), \
                mock.patch.object(inst, 'run') as run, mock.patch.object(inst, 'WARNINGS', []) as warnings:
            inst.pin_chroma_mcp({'uv': 'uv'})
        run.assert_not_called()
        self.assertEqual(len(warnings), 1)

    def test_write_json_keeps_symlink_and_mode(self):
        tmp = Path(tempfile.mkdtemp())
        real = tmp / 'dot' / 'settings.json'
        real.parent.mkdir()
        real.write_text('{}', encoding='utf-8')
        os.chmod(real, 0o600)
        link = tmp / 'settings.json'
        try:
            link.symlink_to(real)
        except OSError:   # 윈도우 일반 사용자는 심볼릭 링크 권한이 없다(WinError 1314)
            self.skipTest('심볼릭 링크를 만들 수 없는 환경')
        with mock.patch.object(inst, 'DRY', False), mock.patch.object(inst, 'backup'):
            inst.write_json(link, {'a': 1})
        self.assertTrue(link.is_symlink())
        self.assertEqual(json.loads(real.read_text()), {'a': 1})
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)

    def test_pin_skips_when_installed_worker_unreadable(self):
        tmp = Path(tempfile.mkdtemp())
        root = tmp / 'plugins' / 'cache' / 'thedotmack' / 'claude-mem' / '13.99.0' / 'scripts'
        root.mkdir(parents=True)
        (root / 'worker-service.cjs').write_text('class A{static somethingElse(){}}', encoding='utf-8')
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(tmp)}), \
                mock.patch.object(inst, 'read_json', return_value={}), \
                mock.patch.object(inst, 'run') as run, \
                mock.patch.object(inst, 'WARNINGS', []) as warnings:
            inst.pin_chroma_mcp({'uv': 'uv'})
        run.assert_not_called()   # 어긋난 고정 도구를 깔지 않는다
        self.assertEqual(len(warnings), 1)

    def test_default_claude_mem_is_recommended(self):
        self.assertEqual(inst.sb_claude_mem.RECOMMENDED, '13.34.2')
        if not os.environ.get('SBKIT_CLAUDE_MEM_VERSION'):
            self.assertEqual(inst.CLAUDE_MEM_VERSION, inst.sb_claude_mem.RECOMMENDED)

    def test_pin_failure_is_warned(self):
        with mock.patch.object(inst, 'run', return_value=subprocess.CompletedProcess([], 2)), \
                mock.patch.object(inst, 'WARNINGS', []) as warnings:
            inst.pin_chroma_mcp({'uv': 'uv'})
        self.assertEqual(len(warnings), 1)

    def test_doctor_uses_installed_worker_args(self):
        with self._with_fixture('13.34.2'):
            (level, _, _), call = self._doctor_chroma(0, '')
        self.assertEqual(level, '✅')
        argv = call[0][0]
        self.assertIn('chromadb==1.5.9', argv)
        self.assertNotIn('pydantic<2.14', argv)   # 워커와 같은 인자여야 고정 도구 재사용 여부를 그대로 본다
        self.assertEqual(argv[-2:], ['chroma-mcp', '--help'])

    def test_doctor_warns_when_worker_args_unreadable(self):
        (level, _, detail), _ = self._doctor_chroma(0, '', parsed=False)
        self.assertEqual(level, '⚠')
        self.assertIn('워커 인자', detail)

    def _doctor_version(self, version, venv_chromadb):
        with self._with_fixture(version), \
                mock.patch.object(doctor, 'rows', []) as rows, \
                mock.patch.object(doctor, 'venv_chromadb', return_value=venv_chromadb):
            doctor.check_claude_mem_version()
        return {name: (level, detail) for level, name, detail in rows}

    def test_doctor_version_in_range(self):
        r = self._doctor_version('13.34.2', '1.5.9')
        self.assertEqual(r['claude-mem 버전'][0], '✅')
        self.assertEqual(r['chromadb 판 일치'][0], '✅')

    def test_doctor_version_out_of_range_warns_only(self):
        r = self._doctor_version('13.39.0', '1.5.9')
        self.assertEqual(r['claude-mem 버전'][0], '⚠')
        self.assertNotIn('❌', [lv for lv, _ in r.values()])

    def test_doctor_version_read_checked_says_scope(self):
        # 15.18.3 은 읽기 경로만 확인한 판 — 검증 범위는 넓히지 않고 ⚠ 문구로 범위를 밝힌다
        r = self._doctor_version('15.18.3', '1.5.9')
        self.assertEqual(r['claude-mem 버전'][0], '⚠')
        self.assertIn('읽기 경로만', r['claude-mem 버전'][1])
        self.assertEqual(r['chromadb 판 일치'][0], '✅')

    def test_doctor_flags_broken_plugin_cache(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / 'plugins' / 'cache' / 'thedotmack' / 'claude-mem' / '13.34.2').mkdir(parents=True)
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(tmp)}), mock.patch.object(doctor, 'rows', []) as rows:
            doctor.check_claude_mem_version()
        self.assertEqual(rows[0][0], '❌')

    def test_doctor_flags_chromadb_mismatch(self):
        r = self._doctor_version('13.34.2', '1.5.8')
        self.assertEqual(r['chromadb 판 일치'][0], '⚠')
        self.assertIn('1.5.8', r['chromadb 판 일치'][1])

    def _doctor_chroma(self, rc, stderr, parsed=True):
        res = subprocess.CompletedProcess([], rc, '', stderr)
        with mock.patch.object(doctor, 'rows', []) as rows, \
                mock.patch.object(doctor.sb_config, 'claude_mem_settings', return_value={}), \
                mock.patch.object(doctor.shutil, 'which', return_value='/bin/uvx'), \
                mock.patch.object(doctor.sb_claude_mem, 'worker_chroma_spec',
                                  return_value=(list(doctor.sb_claude_mem.FALLBACK_WITH), '0.2.6', parsed)), \
                mock.patch.object(doctor.subprocess, 'run', return_value=res) as sp:
            doctor.check_chroma_mcp()   # 이 기계에 claude-mem 이 깔렸는지와 무관하게(CI 에는 없다)
        return rows[0], sp.call_args

    def test_doctor_flags_pydantic_import_error(self):
        err = ("ImportError: cannot import name 'eval_type_backport' from 'pydantic._internal._typing_extra'")
        (level, name, detail), call = self._doctor_chroma(1, err)
        self.assertEqual(level, '❌')
        self.assertIn('pydantic', detail)
        argv = call[0][0]
        self.assertEqual(argv[:3], ['/bin/uvx', '--python', '3.13'])
        self.assertEqual(argv[-2:], ['chroma-mcp', '--help'])
        self.assertNotIn('VIRTUAL_ENV', call[1]['env'])

    def test_doctor_ok_when_chroma_mcp_starts(self):
        (level, _, _), _ = self._doctor_chroma(0, '')
        self.assertEqual(level, '✅')


class DoctorClaudeEventsTest(unittest.TestCase):
    def test_failure_hook_checked_only_on_supported_claude(self):
        with mock.patch.object(doctor.install, 'claude_version', return_value=(2, 1, 119)):
            self.assertIn('PostToolUseFailure', doctor.claude_events())
        with mock.patch.object(doctor.install, 'claude_version', return_value=(2, 1, 118)):
            self.assertNotIn('PostToolUseFailure', doctor.claude_events())
        with mock.patch.object(doctor.install, 'claude_version', return_value=(0,)):
            self.assertNotIn('PostToolUseFailure', doctor.claude_events())
        self.assertEqual(set(doctor.CLAUDE_HOOK_SCRIPTS), set(doctor.claude_events()) | {'PostToolUseFailure'})

    def test_hook_ok_for_kit_or_user_equivalent(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'settings.json'
            p.write_text(json.dumps({'hooks': {
                'PostToolUseFailure': [{'hooks': [{'command': doctor.install.py_cmd('hooks/sb_error_recall.py')}]}],
                'UserPromptSubmit': [{'hooks': [{'command': 'python3 /x/sb-recall.py'}]}]}}), encoding='utf-8')
            self.assertEqual(doctor._claude_hook_status(p, 'PostToolUseFailure'), ('✅', ''))
            # 설치기가 키트의 예전 형식(같은 .py)으로 보고 건너뛴 경우
            self.assertEqual(doctor._claude_hook_status(p, 'UserPromptSubmit'), ('✅', 'python3 /x/sb-recall.py'))
            self.assertEqual(doctor._claude_hook_status(p, 'SessionStart')[0], '❌')

    def _check_claude(self, hooks):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / '.claude').mkdir()
            (home / '.claude' / 'settings.json').write_text(json.dumps({'hooks': hooks}), encoding='utf-8')
            with mock.patch.object(doctor, 'rows', []) as rows, mock.patch.object(doctor, 'HOME', home), \
                    mock.patch.object(doctor.shutil, 'which', return_value='/bin/claude'), \
                    mock.patch.object(doctor, 'check_recall_smoke'), \
                    mock.patch.object(doctor.install, 'claude_version', return_value=(2, 1, 306)):
                doctor.check_claude()
        return next(r for r in rows if r[1] == 'Claude 훅')

    def _kit_hooks(self, **override):
        hooks = {e: [{'hooks': [{'command': doctor.install.py_cmd(s)}]}] for e, s in doctor.CLAUDE_HOOK_SCRIPTS.items()}
        hooks.update({e: [{'hooks': [{'command': c}]}] for e, c in override.items()})
        return hooks

    def test_check_claude_warns_when_only_a_name_alike_user_hook_fills_in(self):
        self.assertEqual(self._check_claude(self._kit_hooks())[0], '✅')
        # 키트의 예전 형식(같은 .py, 경로·인자만 다름)은 기존처럼 ✅
        self.assertEqual(self._check_claude(self._kit_hooks(UserPromptSubmit='python3 /x/sb-recall.py'))[0], '✅')
        # 다른 도구의 같은 이름 훅(.sh)으로만 채워지면 ⚠ 와 그 명령
        level, _, detail = self._check_claude(self._kit_hooks(SessionStart='bash ~/tool/session_context.sh'))
        self.assertEqual(level, '⚠')
        self.assertIn('SessionStart(bash ~/tool/session_context.sh)', detail)
        # 누락이 섞이면 ❌ 가 우선, ⚠ 내용도 함께
        hooks = self._kit_hooks(SessionStart='bash ~/tool/session_context.sh')
        hooks.pop('Stop')
        level, _, detail = self._check_claude(hooks)
        self.assertEqual(level, '❌')
        self.assertIn('누락: Stop', detail)
        self.assertIn('session_context.sh', detail)


@unittest.skipIf(os.name == 'nt' or not shutil.which('git') or not shutil.which('sh'), 'POSIX sh·git 필요')
class BootstrapUpdateTest(unittest.TestCase):
    """bootstrap.sh 갱신 경로를 임시 원격(bare)·클론으로 실측한다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = dict(os.environ, HOME=str(self.d), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                        GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
                        GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')
        self.pub, self.remote, self.kit = self.d / 'pub', self.d / 'remote.git', self.d / 'kit'
        self.git(None, 'init', '-q', '-b', 'main', str(self.pub))
        (self.pub / 'install.sh').write_text('#!/bin/sh\necho INSTALL-RAN\n', encoding='utf-8')
        (self.pub / 'install.sh').chmod(0o755)   # 실제 저장소처럼 100755 — 아니면 bootstrap 의 chmod 가 변경으로 잡힌다
        (self.pub / 'a.txt').write_text('v1\n', encoding='utf-8')
        self.git(self.pub, 'add', '-A')
        self.git(self.pub, 'commit', '-q', '-m', 'c1')
        self.git(None, 'clone', '-q', '--bare', str(self.pub), str(self.remote))
        self.git(self.pub, 'remote', 'add', 'origin', str(self.remote))

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, cwd, *args):
        cmd = ['git'] + (['-C', str(cwd)] if cwd else []) + list(args)
        return subprocess.run(cmd, env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def bootstrap(self, fail_status=False):
        env = dict(self.env, SBKIT_REPO=self.remote.as_uri(), SBKIT_DIR=str(self.kit))
        if fail_status:   # 'git status' 만 실패하는 git 을 PATH 앞에 둔다 — 나머지 명령은 진짜 git 으로
            fake = self.d / 'fakebin'
            fake.mkdir(exist_ok=True)
            (fake / 'git').write_text('#!/bin/sh\nfor a in "$@"; do [ "$a" = status ] && { echo "fatal: simulated" >&2; '
                                      'exit 128; }; done\nexec "%s" "$@"\n' % shutil.which('git'), encoding='utf-8')
            (fake / 'git').chmod(0o755)
            env['PATH'] = str(fake) + os.pathsep + env.get('PATH', '')
        return subprocess.run(['sh', str(ROOT / 'bootstrap.sh')], env=env, capture_output=True, text=True)

    def publish(self, amend=False, name='b.txt'):
        (self.pub / name).write_text(name + '\n', encoding='utf-8')
        self.git(self.pub, 'add', '-A')
        self.git(self.pub, 'commit', '-q', '-m', 'rewrite' if amend else 'next', *(['--amend'] if amend else []))
        self.git(self.pub, 'push', '-q', '-f', 'origin', 'main')

    def backups(self):
        return [b for b in self.git(self.kit, 'branch', '--format=%(refname:short)').split() if b.startswith('sbkit-backup-')]

    def test_revlist_failure_changes_nothing(self):
        # 로컬 커밋 판정(rev-list)이 실패하면 백업 없이 reset --hard 하지 말고 그대로 멈춘다(ps1 의 throw 와 같게).
        # 작업 트리의 'origin/main' 파일이 rev-list 만 모호성으로 실패시킨다 — merge 는 경로를 안 보고,
        # 예전 코드는 그 파일을 stash 로 치운 뒤 reset 이 성공해 로컬 커밋이 어느 브랜치에도 남지 않았다.
        self.assertEqual(self.bootstrap().returncode, 0)
        (self.kit / 'local.txt').write_text('local\n', encoding='utf-8')
        self.git(self.kit, 'add', 'local.txt')
        self.git(self.kit, 'commit', '-q', '-m', 'my-local-commit')
        local = self.git(self.kit, 'rev-parse', 'HEAD')
        self.publish(amend=True, name='c.txt')
        (self.kit / 'origin').mkdir()
        (self.kit / 'origin' / 'main').write_text('note\n', encoding='utf-8')
        r = self.bootstrap()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('아무것도 바꾸지 않고 멈춥니다', r.stderr)
        self.assertNotIn('INSTALL-RAN', r.stdout)
        self.assertEqual(self.git(self.kit, 'rev-parse', 'HEAD'), local)
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.git(self.kit, 'stash', 'list'), '')
        self.assertEqual((self.kit / 'origin' / 'main').read_text(encoding='utf-8'), 'note\n')

    def test_status_failure_changes_nothing(self):
        # 미커밋 변경 판정(git status)이 실패해도 '변경 없음'으로 읽어 stash 없이 reset --hard 하지 말고 멈춘다.
        self.assertEqual(self.bootstrap().returncode, 0)
        head = self.git(self.kit, 'rev-parse', 'HEAD')
        (self.kit / 'a.txt').write_text('mine\n', encoding='utf-8')
        self.publish(amend=True, name='c.txt')   # 빨리감기가 안 되게 원격 이력을 다시 쓴다
        r = self.bootstrap(fail_status=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('git status 실패', r.stderr)
        self.assertNotIn('INSTALL-RAN', r.stdout)
        self.assertEqual((self.kit / 'a.txt').read_text(encoding='utf-8'), 'mine\n')
        self.assertEqual(self.git(self.kit, 'rev-parse', 'HEAD'), head)
        self.assertEqual(self.git(self.kit, 'stash', 'list'), '')

    def test_update_paths(self):
        r = self.bootstrap()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('INSTALL-RAN', r.stdout)
        # 정상 빨리감기
        self.publish(name='b.txt')
        r = self.bootstrap()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.git(self.kit, 'rev-parse', 'HEAD'), self.git(self.remote, 'rev-parse', 'main'))
        self.assertEqual(self.backups(), [])
        # (a) 받기 실패(네트워크) — 로컬 변경을 stash 하거나 reset 하지 않고 지금 체크아웃으로 설치
        (self.kit / 'a.txt').write_text('mine\n', encoding='utf-8')
        self.git(self.kit, 'remote', 'set-url', 'origin', (self.d / 'missing.git').as_uri())
        r = self.bootstrap()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('최신본을 받지 못했습니다', r.stderr)
        self.assertIn('INSTALL-RAN', r.stdout)
        self.assertEqual((self.kit / 'a.txt').read_text(encoding='utf-8'), 'mine\n')
        self.assertEqual(self.git(self.kit, 'stash', 'list'), '')
        # (b) 로컬 커밋 + 원격 이력 다시 쓰기 — 로컬 커밋은 백업 브랜치, 미커밋 변경은 stash, 그 뒤 origin/main
        self.git(self.kit, 'remote', 'set-url', 'origin', self.remote.as_uri())
        (self.kit / 'local.txt').write_text('local\n', encoding='utf-8')
        self.git(self.kit, 'add', 'local.txt')
        self.git(self.kit, 'commit', '-q', '-m', 'my-local-commit')
        self.publish(amend=True, name='c.txt')
        r = self.bootstrap()
        self.assertEqual(r.returncode, 0, r.stderr)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertIn(backups[0], r.stdout)   # 안내에 실제 브랜치 이름
        self.assertIn('my-local-commit', self.git(self.kit, 'log', '--format=%s', backups[0]))
        self.assertEqual(self.git(self.kit, 'rev-parse', 'HEAD'), self.git(self.remote, 'rev-parse', 'main'))
        self.assertIn('sbkit-update-', self.git(self.kit, 'stash', 'list'))
        self.assertEqual(self.git(self.kit, 'status', '--porcelain'), '')
        # 로컬 커밋 없이 이력만 다시 쓰이면 백업 브랜치를 만들지 않는다
        self.publish(amend=True, name='d.txt')
        r = self.bootstrap()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.backups()), 1)
        self.assertNotIn('sbkit-backup-', r.stdout)
        self.assertEqual(self.git(self.kit, 'rev-parse', 'HEAD'), self.git(self.remote, 'rev-parse', 'main'))


class SafetyTest(unittest.TestCase):
    def test_sibling_folder_is_not_ours(self):
        other = inst.posix(inst.KIT) + '-archive/hooks/sb_recall.py'
        self.assertFalse(inst._is_ours('python "%s"' % other))

    def test_corrupt_json_aborts_instead_of_overwriting(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'settings.json'
            f.write_text('{"hooks": {', encoding='utf-8')
            with self.assertRaises(SystemExit):
                inst.read_json(f)
            self.assertEqual(f.read_text(encoding='utf-8'), '{"hooks": {')
            self.assertEqual(inst.read_json(Path(d) / 'missing.json'), {})

    def test_write_json_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(inst, 'DRY', False):
            f = Path(d) / 'settings.json'
            inst.write_json(f, {'a': '한글'})
            self.assertEqual(json.loads(f.read_text(encoding='utf-8')), {'a': '한글'})
            self.assertEqual([x.name for x in Path(d).iterdir()], ['settings.json'])

    def _write_while_locked(self, folder, refusals):
        """윈도우에서 다른 프로그램이 파일을 잡아 교체가 refusals 번 거부되는 상황."""
        f = Path(folder) / 'settings.json'
        f.write_text('{"old": 1}', encoding='utf-8')
        real, left = os.replace, [refusals]

        def replace(src, dst):
            if left[0]:
                left[0] -= 1
                raise PermissionError(13, 'access denied', str(dst))
            real(src, dst)
        with mock.patch.object(inst, 'DRY', False), mock.patch.object(inst, 'backup'), \
                mock.patch.object(inst.sb_store.sb_config, 'IS_WINDOWS', True), \
                mock.patch.object(inst.sb_store.time, 'sleep'), mock.patch.object(os, 'replace', replace):
            inst.write_json(f, {'new': 2})
        return f

    def test_write_json_retries_while_another_program_holds_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            f = self._write_while_locked(d, 5)
            self.assertEqual(json.loads(f.read_text(encoding='utf-8')), {'new': 2})
            self.assertEqual([x.name for x in Path(d).iterdir()], ['settings.json'])

    def test_write_json_gives_up_without_touching_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(PermissionError):
                self._write_while_locked(d, 10 ** 6)
            self.assertEqual((Path(d) / 'settings.json').read_text(encoding='utf-8'), '{"old": 1}')
            self.assertEqual([x.name for x in Path(d).iterdir()], ['settings.json'])   # 임시 파일도 남기지 않는다

    def test_sb_cmd_keeps_plain_paths_and_stays_ascii(self):
        with mock.patch.object(inst, 'SB_HOME', Path('/h')), mock.patch.object(inst, 'VPY', Path('/h/.venv/python')), mock.patch.object(inst, 'KIT', Path('/k')):
            self.assertEqual(inst.win_cmd_files(), {'sb.cmd': '@echo off\r\n"%s" "%s" %%*\r\n' % (inst.VPY, Path('/k/bin/sb.py'))})
        with mock.patch.object(inst, 'SB_HOME', Path('/한글')), mock.patch.object(inst, 'VPY', Path('/한글/.venv/python')), mock.patch.object(inst, 'KIT', Path('/키트')):
            files = inst.win_cmd_files()
            self.assertEqual(sorted(files), ['sb.cmd', 'sb_run.py'])
            self.assertTrue(all(text.isascii() for text in files.values()))

    @unittest.skipUnless(os.name == 'nt', '윈도우 sb.cmd')
    def test_sb_cmd_runs_from_korean_paths(self):
        """cmd.exe 는 .cmd 를 콘솔 코드페이지로 읽는다. 한글 사용자 폴더에서는 949·437 콘솔에서 sb 가 뜨지 않았다"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            root = Path(d).resolve()
            home, kit = root / '한글 사용자' / '.secondbrain', root / '한글 키트'
            subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(home / '.venv')], check=True, capture_output=True, timeout=120)
            (kit / 'bin').mkdir(parents=True)
            (kit / 'bin' / 'sb.py').write_text('import json, sys\nprint(json.dumps([sys.executable, sys.path[0], sys.argv]))\nsys.exit(7)\n', encoding='utf-8')
            (home / 'bin').mkdir()
            with mock.patch.object(inst, 'SB_HOME', home), mock.patch.object(inst, 'VPY', home / '.venv' / 'Scripts' / 'python.exe'), \
                    mock.patch.object(inst, 'KIT', kit):
                want = [str(inst.VPY), str(kit / 'bin'), [str(kit / 'bin' / 'sb.py'), 'a', 'b c']]
                for name, text in inst.win_cmd_files().items():
                    (home / 'bin' / name).write_text(text, encoding='utf-8', newline='')
            env = {k: v for k, v in os.environ.items() if k.upper() not in ('PYTHONHOME', 'PYTHONPATH', '__PYVENV_LAUNCHER__')}
            env.update(SB_TEST_BIN=str(home / 'bin'), PYTHONUTF8='1')
            runs = {'cmd %d' % page: 'cmd /d /c "chcp %d >nul & "%%SB_TEST_BIN%%\\sb.cmd" a "b c""' % page for page in (437, 949, 65001)}
            runs['powershell'] = ['powershell', '-NoProfile', '-Command', '& "$env:SB_TEST_BIN\\sb.cmd" a "b c"; exit $LASTEXITCODE']
            for name, cmd in runs.items():
                with self.subTest(name):
                    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=120)
                    self.assertEqual(r.returncode, 7, r.stderr)
                    self.assertEqual(json.loads(r.stdout), want)

    def test_dry_run_uninstall_runs_no_commands(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(inst, 'HOME', Path(d)), mock.patch.object(inst, 'DRY', True), \
                mock.patch.object(inst.subprocess, 'run') as sp:
            inst.uninstall()
        sp.assert_not_called()


class CodexAutomationCacheTest(unittest.TestCase):
    def test_missing_transcript_is_retried_not_cached(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(codex_hook, 'CACHE', Path(d) / 'cache'), \
                mock.patch.dict(codex_hook.os.environ, {}, clear=False):
            for k in ('SB_CODEX_CAPTURE_EXEC', 'CLAUDE_MEM_INTERNAL', 'SB_CODEX_SKIP'):
                codex_hook.os.environ.pop(k, None)
            tp = Path(d) / 'rollout.jsonl'
            payload = {'session_id': 's1', 'transcript_path': str(tp)}
            self.assertFalse(codex_hook.is_automation(payload))  # 아직 로그 없음
            tp.write_text(json.dumps({'type': 'session_meta', 'payload': {'originator': 'codex_exec'}}) + '\n')
            self.assertTrue(codex_hook.is_automation(payload))   # 다음 이벤트에서 재판정
            tp.write_text('')
            self.assertTrue(codex_hook.is_automation(payload))   # 확정 판정은 캐시


class HookOutputEncodingTest(unittest.TestCase):
    def test_session_context_output_is_ascii(self):
        sc = load('sbkit_session_context', 'hooks/session_context.py')
        out = sc.emit('claude', '한글 🗂 브리핑')
        out.encode('ascii')
        self.assertEqual(json.loads(out)['hookSpecificOutput']['additionalContext'], '한글 🗂 브리핑')


class CodexWindowsCommandTest(unittest.TestCase):
    def test_backslash_unquoted_without_spaces(self):
        with mock.patch.object(inst, 'VPY', Path('C:/Users/me/.secondbrain/.venv/Scripts/python.exe')), \
                mock.patch.object(inst, 'KIT', Path('C:/Users/me/secondbrain-kit')):
            hooks = {}
            inst._codex_add(hooks, 'Stop', None, 'hooks/codex_hook.py', ['summarize'], 60)
        win = hooks['Stop'][0]['hooks'][0]['commandWindows']
        self.assertNotIn('/', win)
        self.assertNotIn('"', win)
        self.assertTrue(win.endswith('codex_hook.py summarize'))

    def test_quoted_when_path_has_space(self):
        with mock.patch.object(inst, 'VPY', Path('C:/Users/John Doe/.secondbrain/.venv/Scripts/python.exe')), \
                mock.patch.object(inst, 'KIT', Path('C:/Users/John Doe/secondbrain-kit')):
            hooks = {}
            inst._codex_add(hooks, 'Stop', None, 'hooks/codex_hook.py', ['summarize'], 60)
        win = hooks['Stop'][0]['hooks'][0]['commandWindows']
        self.assertTrue(win.startswith('"C:\\Users\\John Doe\\'))
        self.assertEqual(win.count('"'), 4)


class LaunchdPlistTest(unittest.TestCase):
    def test_plist_escapes_paths(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            with mock.patch.object(inst, 'HOME', home), \
                    mock.patch.object(inst, 'KIT', home / 'a&b <kit>'), \
                    mock.patch.object(inst, 'SB_HOME', home / 'sb&home'), \
                    mock.patch.object(inst, 'DRY', False), \
                    mock.patch.object(inst, 'run'), \
                    mock.patch.object(inst.subprocess, 'run'), \
                    mock.patch.object(inst.os, 'getuid', return_value=501, create=True):
                inst._launchd('nightly', ['bin/nightly.py'], {'hour': 5, 'minute': 7})
            plist = home / 'Library/LaunchAgents/com.secondbrain-kit.nightly.plist'
            doc = xml.dom.minidom.parse(str(plist))  # 잘못된 XML 이면 예외
            strings = [n.firstChild.data for n in doc.getElementsByTagName('string') if n.firstChild]
            self.assertIn(str(home / 'a&b <kit>' / 'bin/nightly.py'), strings)


class SchtasksCommandTest(unittest.TestCase):
    def _tr(self, scripts: Path, kit: Path) -> str:
        calls = []
        with mock.patch.object(inst, 'VPY', scripts / 'python.exe'), mock.patch.object(inst, 'KIT', kit), \
                mock.patch.object(inst, 'DRY', False), \
                mock.patch.object(inst, 'run', side_effect=lambda argv, **kw: calls.append(argv)):
            inst._schtasks('koindex', ['bin/sb_fts_ko.py', 'build'], {'interval': 3600})
        return calls[0][calls[0].index('/TR') + 1]

    def test_runs_through_windowless_launcher(self):
        # 이슈 #12: python.exe 를 직접 걸면 실행마다 콘솔 창이 떴다 — pythonw.exe 로 sb_task.py 를 거쳐 돈다
        with tempfile.TemporaryDirectory() as d:
            scripts, kit = Path(d) / 'Scripts', Path(d) / 'kit'
            scripts.mkdir()
            (scripts / 'pythonw.exe').write_text('')
            tr = self._tr(scripts, kit)
        self.assertEqual(tr, '"%s" "%s" koindex bin/sb_fts_ko.py build'
                         % (scripts / 'pythonw.exe', kit / 'bin' / 'sb_task.py'))

    def test_without_pythonw_keeps_console_python_and_warns(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(inst, 'WARNINGS', []):
            scripts, kit = Path(d) / 'Scripts', Path(d) / 'kit'
            tr = self._tr(scripts, kit)
            self.assertTrue(any('pythonw.exe' in w for w in inst.WARNINGS))
        self.assertEqual(tr, '"%s" "%s" build' % (scripts / 'python.exe', kit / 'bin/sb_fts_ko.py'))


class AppServerTimeoutTest(unittest.TestCase):
    def test_call_times_out_when_server_is_silent(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / 'fake_codex.py'
            fake.write_text(textwrap.dedent('''
                import sys, json, time
                line = sys.stdin.readline()
                rid = json.loads(line)['id']
                print(json.dumps({'id': rid, 'result': {}}), flush=True)
                time.sleep(30)
            '''))
            real_popen = subprocess.Popen
            with mock.patch.object(trust.subprocess, 'Popen',
                                   side_effect=lambda argv, **kw: real_popen(
                                       [sys.executable, str(fake)], **kw)):
                srv = trust.AppServer('codex')
            try:
                import time
                t = time.time()
                with self.assertRaises(RuntimeError):
                    srv.call('hooks/list', {}, timeout=1)
                self.assertLess(time.time() - t, 5)
            finally:
                srv.close()


class StopGateCommandTest(unittest.TestCase):
    """Stop 훅은 과거 맥락 표식(.needs)이 있을 때만 파이썬을 띄운다(표식 없으면 셸 내장 명령만)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.gate_dir = Path(self.tmp.name) / 'logs' / 'recall-gate'
        self.gate_dir.mkdir(parents=True)

    def cmd(self) -> str:
        with mock.patch.object(inst, 'SB_HOME', Path(self.tmp.name)), \
                mock.patch.object(inst, 'py_cmd', return_value='echo RAN'):
            return inst.stop_gate_cmd()

    def run_cmd(self, **env) -> str:
        base = {k: v for k, v in os.environ.items() if k not in ('SB_RECALL_GATE_DIR', 'SB_STOP_GATE')}
        r = subprocess.run(['sh', '-c', self.cmd()], env={**base, **env}, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0)
        return r.stdout.strip()

    def test_registered_command_still_names_the_gate_script(self):
        c = inst.stop_gate_cmd()
        self.assertIn('hooks/recall_gate.py', c)
        self.assertIn('*.needs', c)
        self.assertTrue(inst._is_ours(c))

    @unittest.skipUnless(shutil.which('sh'), 'sh 없음')
    def test_no_marker_skips_python(self):
        self.assertEqual(self.run_cmd(), '')

    @unittest.skipUnless(shutil.which('sh'), 'sh 없음')
    def test_marker_runs_gate(self):
        (self.gate_dir / ('a' * 64 + '.needs')).touch()
        self.assertEqual(self.run_cmd(), 'RAN')

    @unittest.skipUnless(shutil.which('sh'), 'sh 없음')
    def test_gate_off_and_custom_dir(self):
        (self.gate_dir / ('a' * 64 + '.needs')).touch()
        self.assertEqual(self.run_cmd(SB_STOP_GATE='0'), '')
        (self.gate_dir / ('a' * 64 + '.needs')).unlink()
        self.assertEqual(self.run_cmd(SB_RECALL_GATE_DIR='/elsewhere'), 'RAN')   # 폴더를 바꿨으면 판정을 파이썬에 맡긴다


class SetupRerankTest(unittest.TestCase):
    """2b단계: 패키지·모델·(윈도우 인텔 그래픽) openvino 준비 → 측정 → 떠 있는 회수 서버 내리기. 실패는 경고만."""

    BENCH = {'ok': True, 'backend': 'openvino-GPU', 'error': None, 'budget_s': None, 'deadline_s': 4.0,
             'pair_ms': 45, 'candidates': 30, 'all_s': 1.35}

    def go(self, results, *, win=False, gpu_names='', no_rerank=False, env=None):
        calls = []

        def fake_run(cmd, check=True, capture=False, env=None, cwd=None):
            cmd = [str(c) for c in cmd]
            calls.append(cmd)
            if cmd[0] == 'powershell':
                return subprocess.CompletedProcess(cmd, 0, gpu_names, '')
            for key, res in results.items():
                if key in ' '.join(cmd):
                    return res
            return subprocess.CompletedProcess(cmd, 0, '', '')
        args = mock.Mock(no_rerank=no_rerank)
        with mock.patch.object(inst, 'run', side_effect=fake_run), mock.patch.object(inst, 'IS_WIN', win), \
                mock.patch.object(inst, 'which', return_value='powershell' if win else None), \
                mock.patch.object(inst, 'WARNINGS', []) as warnings, mock.patch.object(inst, 'DRY', False), \
                mock.patch.dict(os.environ, env or {}), mock.patch.object(inst, 'say') as said:
            inst.setup_rerank(args, {'uv': 'uv'})
        return calls, warnings, ' '.join(str(c.args[0]) for c in said.call_args_list)

    def bench(self, out):
        return {'rerank-bench': subprocess.CompletedProcess([], 0, 'noise\n' + json.dumps(out) + '\n', '')}

    def test_mac_installs_package_downloads_model_measures_and_restarts_server(self):
        calls, warnings, said = self.go(self.bench(self.BENCH))
        pip = next(c for c in calls if 'pip' in c)
        self.assertIn('sentence-transformers', pip)
        self.assertNotIn('openvino', pip)
        self.assertTrue(any('snapshot_download' in ' '.join(c) and inst.RERANK_MODEL in c for c in calls))
        self.assertTrue(any('rerank-bench' in c for c in calls))
        self.assertEqual(calls[-1][-1], 'stop')
        self.assertIn('openvino-GPU', said)
        self.assertIn('상위 30개', said)
        self.assertEqual(warnings, [])

    def test_windows_intel_graphics_adds_openvino(self):
        calls, _w, _s = self.go(self.bench(self.BENCH), win=True, gpu_names='Intel(R) Graphics|Microsoft Basic Display')
        self.assertIn('openvino', next(c for c in calls if 'pip' in c))
        calls, _w, _s = self.go(self.bench(self.BENCH), win=True, gpu_names='NVIDIA GeForce')
        self.assertNotIn('openvino', next(c for c in calls if 'pip' in c))

    def test_skip_flag_and_setting(self):
        for kw in ({'no_rerank': True}, {'env': {'SB_RECALLD_RERANK': '0'}}):
            calls, warnings, _s = self.go({}, **kw)
            self.assertEqual((calls, warnings), ([], []))

    def test_failures_warn_and_stop_without_raising(self):
        fail = subprocess.CompletedProcess([], 1, '', 'network down')
        calls, warnings, _s = self.go({'pip': fail})
        self.assertFalse(any('snapshot_download' in ' '.join(c) for c in calls))
        self.assertIn('설치 실패', warnings[0])
        calls, warnings, _s = self.go({'snapshot_download': fail})
        self.assertFalse(any('rerank-bench' in c for c in calls))
        self.assertIn('network down', warnings[0])
        _c, warnings, _s = self.go(self.bench(dict(self.BENCH, ok=False, error='No module named torch')))
        self.assertIn('No module named torch', warnings[0])
        _c, warnings, _s = self.go(self.bench(dict(self.BENCH, pair_ms=2500, candidates=1)))
        self.assertIn('너무 느려', warnings[0])

    def test_slow_but_usable_pc_gets_latency_warning_only_on_auto_budget(self):
        slow = dict(self.BENCH, pair_ms=150, candidates=11, all_s=4.5)
        _c, warnings, _s = self.go(self.bench(slow))
        self.assertEqual(len(warnings), 1)
        self.assertIn('SB_RECALLD_RERANK_BUDGET=1.5', warnings[0])
        _c, warnings, _s = self.go(self.bench(dict(slow, budget_s=1.5)))
        self.assertEqual(warnings, [])                     # 사용자가 상한을 정했으면 경고하지 않는다

    def test_windows_without_powershell_skips_openvino(self):
        calls = []
        with mock.patch.object(inst, 'IS_WIN', True), mock.patch.object(inst, 'which', return_value=None), \
                mock.patch.object(inst, 'run', side_effect=lambda *a, **k: calls.append(a)):
            self.assertFalse(inst.intel_gpu())
        self.assertEqual(calls, [])

    def test_doctor_rerank_row(self):
        level, _name, detail = doctor.rerank_row({'reranker': True, 'reranker_backend': 'torch-mps', 'reranker_pair_ms': 13,
                                                  'reranker_budget_s': None})
        self.assertEqual(level, '✅')
        self.assertIn('torch-mps', detail)
        self.assertIn('자동', detail)
        self.assertIn('0.4초', detail)
        self.assertIn('1.5초', doctor.rerank_row({'reranker': True, 'reranker_pair_ms': 40, 'reranker_budget_s': 1.5})[2])
        self.assertEqual(doctor.rerank_row({'reranker': False, 'reranker_error': 'No module'})[0], '⚠')
        self.assertEqual(doctor.rerank_row({'reranker': False, 'reranker_error': None})[0], '⚠')
        with mock.patch.dict(os.environ, {'SB_RECALLD_RERANK': '0'}):
            level, _n, detail = doctor.rerank_row({'reranker': False, 'reranker_error': None})
        self.assertEqual(level, '✅')
        self.assertIn('SB_RECALLD_RERANK=0', detail)


if __name__ == '__main__':
    unittest.main()
