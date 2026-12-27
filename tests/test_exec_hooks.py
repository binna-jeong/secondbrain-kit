"""Claude 훅을 셸 없이 기본 파이썬으로 바로 띄우는 형식(exec, 윈도우)의 계약.

셸 문자열로 뜬 훅과 결과가 같으려면: 훅은 표준 라이브러리만으로 돌고, 훅이 낳는 자식은 venv 파이썬으로 뜨며, git 은 Git Bash 가
고르던 것과 같아야 한다. 설치기·doctor·제거는 args 까지 보고 키트 훅을 알아봐야 한다."""
import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
import sb_config  # noqa: E402


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inst = load('sbkit_install_exec', 'installer/install.py')
doctor = load('sbkit_doctor_exec', 'installer/doctor.py')
HOOKS = {'SessionStart': 'session_context', 'UserPromptSubmit': 'sb_recall', 'PostToolUseFailure': 'sb_error_recall',
         'PreToolUse': 'recall_gate', 'Stop': 'recall_gate', 'SubagentStart': 'recall_gate'}
# 훅이 닿는 모듈이 함수 안에서만 부르는 외부 패키지. 대부분 회수 서버·배치에서만 불리고, 없으면 되돌아가는 길이 있다.
LAZY_EXTERNAL = {
    'sb_recalld': {'chromadb', 'huggingface_hub', 'numpy', 'openvino', 'sentence_transformers', 'tokenizers', 'torch', 'transformers'},
    'sb_native_vectors': {'numpy', 'onnxruntime', 'tokenizers'}, 'sb_intent': {'chromadb', 'numpy'},
    'sb_search': {'chromadb', 'numpy', 'sentence_transformers', 'torch'}, 'sb_embedding': {'chromadb', 'sentence_transformers'},
    'sb_pii_sweep': {'chromadb'}, 'sb_fts_ko': {'kiwipiepy'}}


def reachable():
    """훅 스크립트에서 import 로(함수 안의 것까지) 닿는 키트 모듈 {이름: 구문 나무}."""
    files = {p.stem: p for d in ('bin', 'hooks') for p in (ROOT / d).glob('*.py')}
    todo, out = sorted(set(HOOKS.values())), {}
    while todo:
        name = todo.pop()
        if name not in out:
            out[name] = ast.parse(files[name].read_text(encoding='utf-8'))
            todo += [m for m in imported(ast.walk(out[name])) if m in files]
    return out, set(files)


def imported(nodes):
    for n in nodes:
        if isinstance(n, ast.Import):
            yield from (a.name.split('.')[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            yield n.module.split('.')[0]


def module_level(tree):
    """import 할 때 바로 도는 문장들(함수 본문은 빼고 if·try 안은 넣는다)."""
    todo = list(tree.body)
    while todo:
        n = todo.pop()
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            yield n
            todo += list(ast.iter_child_nodes(n))


class HookCodeContractTest(unittest.TestCase):
    """앞으로 누가 훅이 닿는 코드에 외부 패키지나 sys.executable 을 넣으면 여기서 걸린다."""

    @unittest.skipUnless(hasattr(sys, 'stdlib_module_names'), '파이썬 3.10+')
    def test_reachable_modules_use_only_known_external_packages(self):
        trees, kit = reachable()
        self.assertGreater(len(trees), 10)
        for name, tree in trees.items():
            top = set(imported(module_level(tree))) - set(sys.stdlib_module_names) - kit
            self.assertEqual(top, set(), '%s 가 import 하자마자 외부 패키지를 읽는다 — 훅은 기본 파이썬(-S)으로 뜬다' % name)
            lazy = set(imported(ast.walk(tree))) - set(sys.stdlib_module_names) - kit
            self.assertLessEqual(lazy, LAZY_EXTERNAL.get(name, set()),
                                 '%s 의 새 외부 패키지 — 훅이 도는 길에서 불리는지 확인하고, 아니면 LAZY_EXTERNAL 에 더한다' % name)

    def test_children_are_not_spawned_with_sys_executable(self):
        # 기본 파이썬으로 뜬 훅에서 sys.executable 은 venv 가 아니다. sb_pii_sweep 은 제 프로세스 이름을 읽을 뿐이다
        for name, tree in reachable()[0].items():
            used = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == 'executable'
                    and isinstance(n.value, ast.Name) and n.value.id == 'sys']
            if name not in ('sb_config', 'sb_pii_sweep'):
                self.assertEqual(used, [], '%s: 자식은 sb_config.python_exe() 로 띄운다' % name)


# 훅 하나를 등록된 형식과 같은 조건(-S, -X sb_python)으로 돌리며, 찾으려 한 모듈과 띄우려 한 자식을 적는다(자식은 실제로 띄우지 않는다)
DRIVER = textwrap.dedent('''
    import json, os, runpy, subprocess, sys
    out, script = sys.argv[1], sys.argv[2]
    sys.argv = sys.argv[2:]
    tried, spawned = [], []
    class Rec:
        def find_spec(self, name, path=None, target=None):
            tried.append(name.split('.')[0])
    class Child:
        stdin = None
        def __init__(self, cmd, *a, **k): spawned.append([str(c) for c in cmd])
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def communicate(self, *a, **k): return ('', '')
        def poll(self): return 1
        def wait(self, *a, **k): return 1
        def kill(self): pass
        returncode, args, pid = 1, [], 0
    sys.meta_path.insert(0, Rec())
    subprocess.Popen = Child
    sys.path[0] = os.path.dirname(script)
    try:
        runpy.run_path(script, run_name='__main__')
    except SystemExit:
        pass
    json.dump({'tried': sorted(set(tried)), 'spawned': spawned, 'path': sys.path}, open(out, 'w', encoding='utf-8'))
''')


class HookRunTest(unittest.TestCase):
    VENV_PY = str(Path(tempfile.gettempdir()).resolve() / 'no such venv' / 'Scripts' / 'python.exe')

    def run_hook(self, event, extra_env=None, payload=None, home=None, args=()):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            home = home or d / 'home'
            home.mkdir(exist_ok=True)
            (d / 'driver.py').write_text(DRIVER, encoding='utf-8')
            (d / 'work').mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith(('SB_', 'CLAUDE'))}
            env.update(SB_HOME=str(home), SB_CLAUDE_MEM_DIR=str(d / 'cm'), SB_RECALLD_PORT='9', SB_MEM_BASE_URL='http://127.0.0.1:9',
                       SB_RECALLD_TIMEOUT='0.2', SB_RECALL_WORKER='http://127.0.0.1:9', PYTHONUTF8='1', **(extra_env or {}))
            body = {'hook_event_name': event, 'session_id': 's1', 'cwd': str(d / 'work'), 'transcript_path': '',
                    'prompt': '지난주에 배포 설정을 어떻게 바꿨지, 그렇게 하지 말고 다시 확인해', 'tool_name': 'AskUserQuestion' if event == 'PreToolUse' else 'Bash',
                    'error': 'Traceback: something failed in the build step 42', **(payload or {})}
            r = subprocess.run([sys.executable, '-S', '-X', 'sb_python=' + self.VENV_PY, str(d / 'driver.py'), str(d / 'out.json'),
                                str(ROOT / 'hooks' / (HOOKS[event] + '.py')), *args],
                               input=json.dumps(body, ensure_ascii=False).encode('utf-8'), capture_output=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr.decode('utf-8', 'replace'))
            return json.loads((d / 'out.json').read_text(encoding='utf-8')), r.stdout

    @unittest.skipUnless(hasattr(sys, 'stdlib_module_names'), '파이썬 3.10+')
    def test_hooks_never_look_for_an_external_package(self):
        # 못 찾고 되돌아가는(try/except) import 도 결과를 바꾸므로, 성공 여부가 아니라 찾으려 했는지를 본다
        kit = {p.stem for d in ('bin', 'hooks') for p in (ROOT / d).glob('*.py')}
        for event in HOOKS:
            with self.subTest(event):
                got, _ = self.run_hook(event)
                self.assertIn('sb_config', got['tried'])
                self.assertEqual(set(got['tried']) - set(sys.stdlib_module_names) - kit - {'sitecustomize', 'usercustomize'}, set())

    def test_session_start_spawns_recall_server_with_venv_python(self):
        got, _ = self.run_hook('SessionStart')
        servers = [c for c in got['spawned'] if 'serve' in c]
        self.assertEqual([c[0] for c in servers], [self.VENV_PY])

    def test_python_exe_and_site_packages_follow_the_option(self):
        got, _ = self.run_hook('Stop')
        if sys.prefix == sys.base_prefix:
            self.assertEqual(got['path'][-1], str(Path(self.VENV_PY).parent.parent / 'Lib' / 'site-packages'))
        self.assertEqual(sb_config.python_exe(), sys.executable)   # 옵션 없이 뜬 프로세스(venv 의 CLI·배치·Codex 훅)는 그대로


class GitExeTest(unittest.TestCase):
    """Git Bash 없이 뜬 훅도 bash 가 고르던 git 을 쓴다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.git = Path(tmp.name).resolve() / 'My Git'
        for rel in ('cmd/git.exe', 'mingw64/bin/git.exe', 'bin/bash.exe', 'usr/bin/bash.exe'):
            (self.git / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.git / rel).write_text('')
        self.real = str(self.git / 'mingw64' / 'bin' / 'git.exe')

    def find(self, found, windows=True, **env):
        with mock.patch.object(sb_config, 'IS_WINDOWS', windows), mock.patch.object(sb_config.shutil, 'which', return_value=found), \
                mock.patch.dict(os.environ, env, clear=True):
            return sb_config.git_exe()

    def test_skips_the_cmd_wrapper(self):
        self.assertEqual(self.find(str(self.git / 'cmd' / 'git.exe')), self.real)
        self.assertEqual(self.find(self.real), self.real)   # Git Bash 를 거친 프로세스

    def test_git_only_inside_git_bash(self):
        for bash in ('bin/bash.exe', 'usr/bin/bash.exe'):
            self.assertEqual(self.find(None, CLAUDE_CODE_GIT_BASH_PATH=str(self.git / bash)), self.real)
        shutil.copytree(self.git, self.git.parent / 'pf' / 'Git')
        self.assertEqual(self.find(None, ProgramFiles=str(self.git.parent / 'pf')),
                         str(self.git.parent / 'pf' / 'Git' / 'mingw64' / 'bin' / 'git.exe'))

    def test_other_layouts_and_platforms_keep_what_was_used(self):
        other = str(self.git.parent / 'scoop' / 'shims' / 'git.exe')
        self.assertEqual(self.find(other), other)
        self.assertEqual(self.find(None), 'git')
        self.assertEqual(self.find('.\\git.exe'), 'git')   # 작업 폴더에 놓인 git.exe 를 고르지 않는다
        self.assertEqual(self.find('/usr/bin/git', windows=False), 'git')


class ExecInstallTest(unittest.TestCase):
    """설치기: 지원 판에서만 exec 형식, 아니면 지금의 셸 문자열."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name).resolve()
        self.home, self.venv, self.base = self.d / 'home 한글', self.d / 'sb home' / '.venv', self.d / 'Python 312'
        for f in (self.venv / 'Scripts' / 'python.exe', self.base / 'python.exe', self.home / '.claude' / 'x'):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text('')
        self.settings = self.home / '.claude' / 'settings.json'
        self.cfg(self.base)
        self.version, self.probe = (2, 1, 358), 0
        real = subprocess.run
        for p in (mock.patch.multiple(inst, HOME=self.home, VENV=self.venv, VPY=self.venv / 'Scripts' / 'python.exe', IS_WIN=True, DRY=False,
                                      claude_version=lambda: self.version, say=lambda m: None),
                  mock.patch.object(inst.subprocess, 'run', side_effect=lambda cmd, **k: subprocess.CompletedProcess(cmd, self.probe)
                                    if '-c' in cmd and str(cmd[0]).startswith(str(self.d)) else real(cmd, **k)),
                  mock.patch.dict(os.environ, {})):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop('SB_HOOK_EXEC', None)
        os.environ['SB_GATE_HTTP'] = '0'   # 여기서는 명령 훅의 형식만 본다 — 켜 두면 회수 서버가 떠 있는지에 따라 세 이벤트가 HTTP 훅이 된다

    def cfg(self, home):
        (self.venv / 'pyvenv.cfg').write_text('home = %s\nimplementation = CPython\nversion_info = 3.12.1\n' % home, encoding='utf-8')

    def install(self, existing=None):
        if existing is not None:
            self.settings.write_text(json.dumps(existing, ensure_ascii=False), encoding='utf-8')
        elif not self.settings.exists():
            self.settings.write_text('{}', encoding='utf-8')
        inst.claude_hooks(None)
        return json.loads(self.settings.read_text(encoding='utf-8'))['hooks']

    @staticmethod
    def flat(hooks):
        return [(e, h) for e, groups in hooks.items() for g in groups for h in g['hooks']]

    def shell_form(self):
        with mock.patch.object(inst, 'exec_hook_python', return_value=[]):
            return self.install({})

    def test_every_hook_runs_base_python_directly(self):
        got = dict(self.flat(self.install()))
        self.assertEqual(set(got), set(HOOKS))
        for event, h in got.items():
            tail = ['--harness', 'claude'] if event == 'SessionStart' else []
            self.assertEqual((h['type'], h['command']), ('command', str(self.base / 'python.exe')))
            self.assertEqual(h['args'], ['-S', '-X', 'sb_python=%s' % (self.venv / 'Scripts' / 'python.exe'),
                                         str(ROOT / 'hooks' / (HOOKS[event] + '.py'))] + tail)
        self.assertEqual({e: h['timeout'] for e, h in got.items()}, {e: h['timeout'] for e, h in self.flat(self.shell_form())})

    def test_unsupported_or_unknown_version_mac_and_switch_keep_shell_strings(self):
        want = self.shell_form()
        self.assertTrue(all('args' not in h for _, h in self.flat(want)))
        for self.version in ((2, 1, 138), (2, 1, 119)):
            self.assertEqual(self.install({}), want)
        self.version = (0,)
        self.assertEqual(self.install({}), {e: g for e, g in want.items() if e != 'PostToolUseFailure'})
        self.version = (2, 1, 139)
        self.assertNotEqual(self.install({}), want)
        self.assertEqual(self.install({'env': {'SB_HOOK_EXEC': '0'}}), want)
        with mock.patch.object(inst, 'IS_WIN', False):
            self.assertEqual(self.install({}), want)
        (self.venv / 'Scripts' / 'python.exe').unlink()
        self.assertEqual(self.install({}), want)

    def test_http_gate_and_exec_form_together(self):
        # 새 설치의 기본 모습: 게이트 세 이벤트는 HTTP 훅, 나머지는 exec 형식. 다시 설치해도 쌓이지 않고, 제거하면 둘 다 없어진다
        gate = {'PreToolUse', 'Stop', 'SubagentStart'}
        shell, user = self.shell_form(), {'type': 'command', 'command': 'node', 'args': ['mine.js']}
        shell['UserPromptSubmit'][0]['hooks'][0].update({'timeout': 60, 'async': True})
        shell['Stop'].append({'hooks': [user]})
        self.version = max(inst.MIN_CLAUDE_FOR_HTTP_HOOK, inst.MIN_CLAUDE_FOR_EXEC_HOOK, self.version)
        import sb_health
        keep = {k: v for k, v in os.environ.items() if not k.upper().startswith('SB_') and 'PROXY' not in k.upper()}
        with mock.patch.dict(os.environ, keep, clear=True), mock.patch.object(sb_health, 'gate_server_state', return_value='off'):
            hooks = self.install({'hooks': shell})
            self.assertEqual(self.install(), hooks)
        self.assertIn(('Stop', user), self.flat(hooks))
        got = [(e, h) for e, h in self.flat(hooks) if h != user]
        self.assertEqual(sorted(e for e, _ in got), sorted(HOOKS))
        for event, h in got:
            if event in gate:
                self.assertTrue(inst._is_our_gate_url(h), event)
                self.assertNotIn('args', h)
            else:
                self.assertEqual((h['type'], h['command']), ('command', str(self.base / 'python.exe')), event)
        self.assertEqual({k: dict(got)['UserPromptSubmit'].get(k) for k in ('timeout', 'async')}, {'timeout': 60, 'async': True})
        self.assertEqual(inst._strip_ours(hooks), {'Stop': [{'hooks': [user]}]})

    def test_unusable_base_python_falls_back_to_venv_python(self):
        vpy = str(self.venv / 'Scripts' / 'python.exe')
        store = self.d / 'WindowsApps' / 'Python.3.12'
        store.mkdir(parents=True)
        (store / 'python.exe').write_text('')
        for why, home, self.probe in (('실행이 안 됨', self.base, 1), ('없는 폴더', self.d / 'gone', 0), ('스토어 별칭', store, 0)):
            with self.subTest(why):
                self.cfg(home)
                h = dict(self.flat(self.install({})))['UserPromptSubmit']
                self.assertEqual((h['command'], h['args']), (vpy, [str(ROOT / 'hooks' / 'sb_recall.py')]))

    def test_base_python_keeps_the_spelling_of_pyvenv_cfg(self):
        # uv 가 관리하는 파이썬의 home 은 마이너 판 링크다. 풀어서 적으면 uv 가 파이썬을 올릴 때 훅만 죽는다
        link = self.d / 'cpython-3.12-link'
        try:
            os.symlink(self.base, link, target_is_directory=True)
        except OSError:
            self.skipTest('링크를 만들 수 없음')
        self.cfg(link)
        self.assertEqual(inst.base_python(), str(link / 'python.exe'))

    def test_reinstall_replaces_both_forms_and_moved_kit_once(self):
        shell, once = self.shell_form(), self.install({})
        with mock.patch.object(inst, 'KIT', self.d / 'old kit'):
            moved = self.install({})
        user = {'type': 'command', 'command': 'node', 'args': ['C:\\x\\mine.js']}
        old = {e: shell[e] + moved[e] + once[e] + [{'hooks': [user]}] for e in shell}
        again = self.install({'hooks': old})
        self.assertEqual(self.flat(again), [x for e in once for x in [(e, user), (e, once[e][0]['hooks'][0])]])
        self.assertEqual(self.install(), again)

    def test_reinstall_keeps_async_and_longer_timeout_of_kit_hooks(self):
        # 재설치 전 형식(셸 문자열·exec)과 재설치 뒤 형식이 무엇이든 같다
        for before in (self.shell_form, lambda: self.install({})):
            for off in ({}, {'env': {'SB_HOOK_EXEC': '0'}}):
                hooks, plain = before(), dict(self.flat(self.install(dict(off))))
                hooks['UserPromptSubmit'][0]['hooks'][0].update({'timeout': 60, 'async': True})
                hooks['Stop'][0]['hooks'][0]['timeout'] = 2                                      # 키트 값보다 짧다
                hooks['SubagentStart'][0]['hooks'][0].update({'timeout': True, 'async': 'yes'})   # 뜻을 알 수 없는 값
                hooks['PreToolUse'].append({'hooks': [{'type': 'command', 'command': 'node mine.js', 'timeout': 900, 'async': True}]})
                got = self.install(dict(off, hooks=hooks))
                self.assertEqual(got.pop('PreToolUse')[0], hooks['PreToolUse'][1])   # 사용자 훅은 그대로
                got = dict(self.flat(got))
                self.assertEqual(got.pop('UserPromptSubmit'), dict(plain['UserPromptSubmit'], timeout=60, **{'async': True}))
                self.assertEqual(got, {e: h for e, h in plain.items() if e in got})
                again = self.install()
                self.assertEqual(self.install(), again)
                self.assertEqual(dict(self.flat(again))['UserPromptSubmit']['timeout'], 60)

    def test_uninstall_removes_exec_hooks_only(self):
        user = {'type': 'command', 'command': 'node', 'args': ['mine.js']}
        self.install({'hooks': {'Stop': [{'hooks': [user]}]}})
        with mock.patch.object(inst, 'which', return_value=None), mock.patch.object(inst, 'SB_HOME', self.d / 'sb home'), \
                mock.patch.object(inst.subprocess, 'run'):
            inst.uninstall()
        self.assertEqual(json.loads(self.settings.read_text(encoding='utf-8'))['hooks'], {'Stop': [{'hooks': [user]}]})

    def test_users_own_exec_hook_with_same_script_is_not_doubled(self):
        mine = {'type': 'command', 'command': 'python3', 'args': ['/x y/sb-recall.py', 'z']}
        got = self.install({'hooks': {'UserPromptSubmit': [{'hooks': [mine]}]}})
        self.assertEqual(got['UserPromptSubmit'], [{'hooks': [mine]}])

    def test_codex_command_strings_do_not_change(self):
        hooks = {}
        inst._codex_add(hooks, 'UserPromptSubmit', None, 'hooks/sb_recall.py', ['codex'], 30)
        h = hooks['UserPromptSubmit'][0]['hooks'][0]
        self.assertEqual(h['command'], '"%s" "%s" codex' % (inst.posix(inst.VPY), inst.posix(ROOT / 'hooks/sb_recall.py')))
        self.assertNotIn('args', h)

    @unittest.skipUnless(shutil.which('sh'), 'sh 없음')
    def test_old_claude_code_that_ignores_args_fails_fast(self):
        # args 를 모르는 판은 command 만 셸로 돌린다. 파이썬이 떠서 훅 입력(JSON)을 프로그램으로 읽거나 기다리면 안 된다
        for base in ('C:\\Python312\\python.exe', 'C:\\Program Files\\Python312\\python.exe'):
            r = subprocess.run(['sh', '-c', base], input=b'{"a": 1}', capture_output=True, timeout=60)
            self.assertEqual(r.returncode, 127, r.stderr)

    def check(self, hooks, version=(2, 1, 358)):
        self.settings.write_text(json.dumps({'hooks': hooks}), encoding='utf-8')
        names = ('HOME', 'VENV', 'VPY', 'IS_WIN')
        with mock.patch.multiple(doctor.install, claude_version=lambda: version, **{n: getattr(inst, n) for n in names}), \
                mock.patch.object(doctor, 'VPY', inst.VPY), mock.patch.object(doctor, 'rows', []) as rows, \
                mock.patch.object(doctor, 'HOME', self.home), mock.patch.object(doctor.shutil, 'which', return_value='/bin/claude'), \
                mock.patch.object(doctor, 'check_recall_smoke'):
            doctor.check_claude()
        return {name: (level, detail) for level, name, detail in rows}

    def test_doctor_sees_exec_hooks_and_a_vanished_python(self):
        hooks = self.install({})
        rows = self.check(hooks)
        self.assertEqual(rows['Claude 훅'], ('✅', '6종 등록'))
        self.assertEqual(rows['Claude 훅 실행 파일'], ('✅', str(self.base / 'python.exe')))
        self.assertEqual(self.check(hooks, (2, 1, 138))['Claude 훅 실행 파일'][0], '❌')
        self.assertEqual(self.check(self.shell_form())['Claude 훅 실행 파일'][0], '⚠')   # 다시 설치하면 빨라진다는 안내
        # venv 를 다른 파이썬으로 다시 만든 뒤: 옛 파이썬이 남아 있으면 ⚠, 없어졌으면 ❌
        new = self.d / 'Python 312b'
        shutil.copytree(self.base, new)
        self.cfg(new)
        self.assertEqual(self.check(hooks)['Claude 훅 실행 파일'][0], '⚠')
        (self.base / 'python.exe').unlink()
        level, detail = self.check(hooks)['Claude 훅 실행 파일']
        self.assertEqual((level, 'install.py 재실행' in detail, '지우고' in detail), ('❌', True, False))
        self.cfg(self.base)   # venv 도 같은 파이썬에 기대고 있었다 — venv 부터 다시 만들어야 한다
        self.assertIn('지우고', self.check(hooks)['Claude 훅 실행 파일'][1])

    def test_doctor_smoke_runs_the_registered_command_line(self):
        self.install({})
        h = json.loads(self.settings.read_text(encoding='utf-8'))['hooks']['UserPromptSubmit'][0]['hooks'][0]
        seen = []

        def fake(cmd, **k):
            seen.append(cmd)
            raise FileNotFoundError(cmd[0])
        with mock.patch.object(doctor, 'HOME', self.home), mock.patch.object(doctor, 'rows', []) as rows, \
                mock.patch.object(doctor.install, 'VENV', self.venv), mock.patch.object(doctor.subprocess, 'run', side_effect=fake):
            doctor.check_recall_smoke()
        self.assertEqual(seen, [[h['command']] + h['args']])
        self.assertEqual(rows[0][0], '❌')


if __name__ == '__main__':
    unittest.main()
