"""sb 실행 파일(설치기 9단계). 윈도우 Git Bash 에서는 venv 껍데기와 sh.exe 를 거치지 않고, 결과는 껍데기를 거친 것과 같아야 한다."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parent.parent
IS_WIN = os.name == 'nt'
WHO = ('import json, os, sys\n'
       'print(json.dumps([sys.executable, sys.prefix, sys.base_prefix, sys.path, sys.argv[1:], "__PYVENV_LAUNCHER__" in os.environ,\n'
       '                  sorted(k for k in os.environ if k.startswith("sbkit")), sys.stdin.read()]))\n'
       'sys.exit(7)\n')


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, KIT / 'installer' / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git_bash():
    git = shutil.which('git')
    for root in (Path(git).parents[1], Path(git).parents[2]) if git else ():
        if (root / 'bin' / 'bash.exe').is_file():
            return str(root / 'bin' / 'bash.exe')
    return None


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.inst = load('sbkit_install_launcher', 'install.py')
        temporary = tempfile.TemporaryDirectory(prefix="sb o'q (a&b) ", ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.kit = self.root / 'kit'
        (self.kit / 'bin').mkdir(parents=True)
        (self.kit / 'bin' / 'sb.py').write_text(WHO, encoding='utf-8')
        self.inst.KIT = self.kit

    def test_mac_launcher_is_unchanged(self):
        """맥·리눅스의 venv 파이썬은 링크라 껍데기가 없다 — 글자까지 그대로 둔다"""
        inst, home = self.inst, self.root / 'home'
        inst.IS_WIN, inst.HOME, inst.SB_HOME, inst.VPY = False, home, home / '.secondbrain', home / '.secondbrain/.venv/bin/python'
        with mock.patch.object(Path, 'symlink_to'), mock.patch.object(inst, 'venv_without_shim', side_effect=AssertionError('맥에서는 부르지 않는다')), \
                contextlib.redirect_stdout(io.StringIO()):
            inst.sb_launcher()
        self.assertEqual((home / '.secondbrain/bin/sb').read_text(encoding='utf-8'),
                         '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (inst.VPY, self.kit / 'bin' / 'sb.py'))

    def test_falls_back_to_old_launchers_when_the_trick_does_not_work(self):
        text = self.inst.win_launchers(False)
        self.assertNotIn('__PYVENV_LAUNCHER__', ''.join(text.values()))
        self.assertTrue(text['sb'].startswith('#!/bin/sh\n'))
        self.assertEqual(self.inst.win_launchers(True)['sb.cmd'], text['sb.cmd'])   # PowerShell·cmd 쪽은 바꾸지 않는다
        self.inst.VPY = self.root / 'none' / 'Scripts' / 'python.exe'
        self.assertFalse(self.inst.venv_without_shim())


@unittest.skipUnless(IS_WIN and git_bash(), '윈도우 Git Bash 실행 파일')
class WindowsLauncherTest(LauncherTest):
    def setUp(self):
        super().setUp()
        self.venv = self.root / 'v env'
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(self.venv)], check=True, capture_output=True, timeout=120)
        self.inst.VPY = self.venv / 'Scripts' / 'python.exe'
        self.bin = self.root / 'bin'
        self.bin.mkdir()

    def write(self, direct=True):
        for name, text in self.inst.win_launchers(direct).items():
            (self.bin / name).write_text(text, encoding='utf-8', newline='')

    def test_korean_paths_in_cmd_and_powershell(self):
        """cmd.exe 는 .cmd 를 콘솔 코드페이지로 읽는다. 한글 사용자 폴더에서는 어느 코드페이지에서도 sb 가 뜨지 않았다"""
        home = self.root / '한글 사용자' / '.secondbrain'
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(home / '.venv')], check=True, capture_output=True, timeout=120)
        self.inst.SB_HOME, self.inst.VPY, self.inst.KIT = home, home / '.venv' / 'Scripts' / 'python.exe', self.root / '한글 키트'
        shutil.copytree(self.kit, self.inst.KIT)
        self.bin = home / 'bin'
        self.bin.mkdir()
        self.write()
        self.assertTrue((self.bin / 'sb.cmd').read_bytes().isascii())
        env = {k: v for k, v in os.environ.items() if k.upper() not in ('PYTHONHOME', 'PYTHONPATH', '__PYVENV_LAUNCHER__')}
        env.update(SB_TEST_BIN=str(self.bin), PYTHONUTF8='1')
        runs = {'cmd %d' % page: 'cmd /d /c "chcp %d >nul & "%%SB_TEST_BIN%%\\sb.cmd" a "b c""' % page for page in (437, 949, 65001)}
        runs['powershell'] = ['powershell', '-NoProfile', '-Command', '& "$env:SB_TEST_BIN\\sb.cmd" a "b c"; exit $LASTEXITCODE']
        for name, cmd in runs.items():
            with self.subTest(name):
                r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=120)
                self.assertEqual(r.returncode, 7, r.stderr)
                who = json.loads(r.stdout)
                self.assertEqual((Path(who[0]), who[3][0], who[4]), (self.inst.VPY, str(self.inst.KIT / 'bin'), ['a', 'b c']))

    def test_ascii_paths_keep_the_same_sb_cmd(self):
        files = self.inst.win_launchers(True)
        self.assertEqual(files['sb.cmd'], '@echo off\r\n"%s" "%s" %%*\r\n' % (self.inst.VPY, self.kit / 'bin' / 'sb.py'))
        self.assertEqual(set(files), {'sb', 'sb.cmd'})

    def shells(self):
        return {'cmd': 'cmd /d /c ""%s" %%s"' % (self.bin / 'sb.cmd'), 'bash': [git_bash(), '--noprofile', '--norc', '-c']}

    def run_in(self, shell, args='a "b c"'):
        env = {k: v for k, v in os.environ.items() if k.upper() not in ('PYTHONHOME', 'PYTHONPATH', '__PYVENV_LAUNCHER__')}
        cmd = self.shells()[shell]
        cmd = cmd % args if shell == 'cmd' else cmd + ['PATH="$(cygpath -u "$SB_TEST_BIN"):$PATH"; sb ' + args]
        return subprocess.run(cmd, input='들어온 글'.encode(), capture_output=True, env=dict(env, SB_TEST_BIN=str(self.bin), PYTHONUTF8='1'), timeout=120)

    def test_same_as_going_through_the_venv_shim(self):
        self.assertTrue(self.inst.venv_without_shim())
        for shell in self.shells():
            self.write(direct=False)
            old = self.run_in(shell)
            self.write(direct=True)
            new = self.run_in(shell)
            self.assertEqual((new.returncode, new.stdout, new.stderr), (old.returncode, old.stdout, old.stderr), shell)
            who = json.loads(new.stdout)
            self.assertEqual((new.returncode, Path(who[0]), who[4:]), (7, self.inst.VPY, [['a', 'b c'], False, [], '들어온 글']), shell)

    def test_does_not_start_the_shim(self):
        """venv 의 python.exe 를 못 쓰게 바꿔도 돈다 = 껍데기를 거치지 않았다"""
        self.write()
        self.inst.VPY.write_bytes(b'not a program')
        r = self.run_in('bash')
        self.assertEqual(r.returncode, 7, r.stderr)

    def test_korean_paths_in_git_bash(self):
        """윈도우 사용자 폴더 이름이 한글이면 venv·키트 경로에 한글이 든다. 껍데기를 거친 것과 같고, 껍데기 없이 떠야 한다"""
        venv = self.root / '한글 폴더' / 'v'
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True, capture_output=True, timeout=120)
        self.inst.VPY, self.inst.KIT = venv / 'Scripts' / 'python.exe', self.root / '한글 키트'
        shutil.copytree(self.kit, self.inst.KIT)
        self.write(direct=False)
        old = self.run_in('bash')
        self.write(direct=True)
        self.assertEqual(json.loads(old.stdout)[0], str(self.inst.VPY))
        self.assertEqual(self.run_in('bash').stdout, old.stdout)
        self.inst.VPY.write_bytes(b'not a program')
        self.assertEqual(self.run_in('bash').returncode, 7)

    def test_goes_to_the_venv_when_base_python_is_gone_or_unknown(self):
        """home 이 가리키는 파이썬이 없거나 home 을 못 읽으면 지금까지와 같은 길로 간다(그 결과까지 같다)"""
        cfg = self.venv / 'pyvenv.cfg'
        good = cfg.read_text(encoding='utf-8')
        gone = '\n'.join('home = %s' % (self.root / 'gone') if l.startswith('home') else l for l in good.splitlines()) + '\n'
        for text in (gone, 'include-system-site-packages = false\n'):
            cfg.write_text(text, encoding='utf-8')
            for shell in self.shells():
                self.write(direct=False)
                old = self.run_in(shell)
                self.write(direct=True)
                new = self.run_in(shell)
                self.assertEqual((new.returncode, new.stdout, new.stderr), (old.returncode, old.stdout, old.stderr), shell)

    def test_follows_the_venv_to_another_python(self):
        """venv 가 기대는 파이썬이 바뀌면(uv 교체) 다시 설치하지 않아도 그쪽을 띄운다 — 옛 실행 파일과 새 라이브러리를 섞지 않는다"""
        self.write()
        other = self.root / 'other'
        other.mkdir()
        shutil.copy2(sys.executable if sys.prefix == sys.base_prefix else sys._base_executable, other / 'python.exe')
        cfg = self.venv / 'pyvenv.cfg'
        cfg.write_text('\n'.join('home = %s' % other if l.startswith('home') else l for l in cfg.read_text(encoding='utf-8').splitlines()) + '\n',
                       encoding='utf-8')
        (other / 'python.exe').write_bytes(b'not a program')   # 이 파일을 고르면 실패한다
        for shell in self.shells():
            r = self.run_in(shell)
            self.assertNotEqual(r.returncode, 7, shell)

    def test_doctor_reports_old_launchers_only(self):
        doctor = load('sbkit_doctor_launcher', 'doctor.py')
        home = self.root / 'sbhome'
        (home / 'bin').mkdir(parents=True)
        for direct in (True, False):
            for d in (self.bin, home / 'bin'):
                for name, text in self.inst.win_launchers(direct).items():
                    (d / name).write_text(text, encoding='utf-8', newline='')
            with mock.patch.object(doctor.sb_config, 'home', return_value=home):
                self.assertEqual(len(doctor._old_sb_launchers(str(self.bin / 'sb.CMD'))), 0 if direct else 2)
        (self.bin / 'sb').write_text('#!/bin/sh\necho 남의 도구\n', encoding='utf-8')
        with mock.patch.object(doctor.sb_config, 'home', return_value=self.root / 'none'):
            self.assertEqual(doctor._old_sb_launchers(str(self.bin / 'sb.CMD')), [])


if __name__ == '__main__':
    unittest.main()
