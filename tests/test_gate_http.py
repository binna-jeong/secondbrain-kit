"""회상 게이트 HTTP 훅(2026-12-25): 회수 서버의 POST /hook/gate, 설치기 등록·제거, 점검."""
import hashlib
import http.client
import http.server
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT / 'bin'))
import sb_config  # noqa: E402
import sb_health  # noqa: E402
import sb_recalld  # noqa: E402


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, KIT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


inst = load('sbkit_install_gate', 'installer/install.py')
doctor = load('sbkit_doctor_gate', 'installer/doctor.py')


def clean_env(**extra):
    """이 PC 의 SB_*·프록시 설정이 판정에 새지 않게 한 환경."""
    keep = {k: v for k, v in os.environ.items() if not k.upper().startswith(('SB_', 'CLAUDE')) and 'PROXY' not in k.upper()}
    return mock.patch.dict(os.environ, {**keep, **extra}, clear=True)


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class GateServerTest(unittest.TestCase):
    """실제 serve() 를 스레드로 돌린다. Engine 만 가짜 — loaded 를 켜기 전까지 '적재 중'이다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.gate_dir = self.home / 'logs' / 'recall-gate'
        self.gate_dir.mkdir(parents=True)
        # 서버를 띄운 세션의 환경에 게이트 변수가 들어 있어도 다른 세션의 판정에 쓰이면 안 된다
        env = clean_env(SB_HOME=str(self.home), SB_CLAUDE_MEM_DIR=self.tmp.name, SB_RECALLD_AUTOSTART='0', SB_STOP_GATE='0',
                        CLAUDE_SESSION_ID='session-of-the-starter', SB_RECALL_GATE_DIR=str(Path(self.tmp.name) / 'elsewhere'))
        env.start()
        self.addCleanup(env.stop)
        self.loaded, self.engines, self.recalls = threading.Event(), [], []
        test = self

        class FakeEngine:
            vectors = reranker = None

            def __init__(self):
                test.engines.append(self)
                test.loaded.wait(30)

            def recall(self, q, project, limit):
                test.recalls.append(q)
                return {'items': [], 'gate': {}}

            def sync(self):   # 유휴 감시 스레드가 1분마다 부른다
                pass

        patch = mock.patch.object(sb_recalld, 'Engine', FakeEngine)
        patch.start()
        self.addCleanup(patch.stop)
        self.port = free_port()
        self.server = threading.Thread(target=sb_recalld.serve, args=(self.port, 6), daemon=True)
        self.server.start()
        self.addCleanup(self.stop)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                socket.create_connection(('127.0.0.1', self.port), 1).close()
                return
            except OSError:
                time.sleep(0.02)
        self.fail('서버가 포트를 못 잡음')

    def stop(self):
        self.loaded.set()
        self.call('GET', '/shutdown')
        self.server.join(20)

    def call(self, method, path, body=None, headers=None, timeout=10):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
        try:
            c.request(method, path, body, headers or {})
            r = c.getresponse()
            return r.status, r.read().decode('utf-8')
        finally:
            c.close()

    def gate(self, job, **headers):
        """설치기가 만드는 헤더 그대로 — '$변수' 는 Claude Code 처럼 치환하고, 없는 변수는 빈 값이 된다."""
        env = {'SB_HOME': str(self.home), **headers.pop('env', {})}
        built = {k: env.get(v[1:], '') if v.startswith('$') else v for k, v in inst.gate_http_hook(self.port, 'C:/ascii')['headers'].items()}
        built.update(headers)
        body = job if isinstance(job, bytes) else json.dumps(job, ensure_ascii=False).encode('utf-8')
        status, text = self.call('POST', sb_config.GATE_HOOK_PATH, body, {k: v for k, v in built.items() if v is not None})
        return status, json.loads(text)

    def needs(self, sid='s1'):
        p = self.gate_dir / (hashlib.sha256(sid.encode()).hexdigest() + '.needs')
        p.touch()
        return p

    STOP = {'hook_event_name': 'Stop', 'session_id': 's1', 'stop_hook_active': False}

    def test_answers_while_the_engine_is_still_loading(self):
        status, out = self.gate({'hook_event_name': 'SubagentStart', 'session_id': 's1'})
        self.assertEqual(status, 200)
        self.assertIn('sb timeline', out['hookSpecificOutput']['additionalContext'])
        self.assertFalse(sb_recalld.is_up(self.port))   # 다른 요청은 예전처럼 적재가 끝나야 답한다
        self.loaded.set()
        health = json.loads(self.call('GET', '/health')[1])
        self.assertIs(health['gate_hook'], True)
        self.assertEqual(sb_health.gate_server_state(self.port, self.home), 'ready')
        self.assertEqual(sb_health.gate_server_state(self.port, self.tmp.name), 'other')

    def test_requests_given_up_during_loading_are_not_run(self):
        with self.assertRaises(OSError):
            self.call('GET', '/recall?q=given-up', timeout=0.3)
        self.loaded.set()
        self.assertEqual(self.call('GET', '/recall?q=live')[0], 200)
        time.sleep(0.3)   # 버려진 요청의 스레드가 돌았다면 여기서 드러난다
        self.assertEqual(self.recalls, ['live'])

    def test_second_server_on_the_same_port_ends_without_loading(self):
        # 윈도우의 SO_REUSEADDR 는 듣고 있는 포트에 또 붙게 해, 적재 중에 뜬 두 번째 서버가 함께 살아남았다
        second = threading.Thread(target=sb_recalld.serve, args=(self.port, 6), daemon=True)
        second.start()
        second.join(20)
        self.assertFalse(second.is_alive())
        self.assertEqual(len(self.engines), 1)

    def test_stop_blocks_once_and_logs_like_the_command_hook(self):
        marker = self.needs()
        status, out = self.gate(self.STOP)
        self.assertEqual((status, out['decision']), (200, 'block'))
        self.assertFalse(marker.exists())
        self.assertEqual(self.gate(self.STOP), (200, {}))
        rows = [json.loads(x) for x in (self.home / 'logs' / 'recall-gate.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([(r['event'], r['decision']) for r in rows], [('stop', 'block')])

    def test_stop_gate_switch_comes_only_from_the_request(self):
        self.needs()
        self.assertEqual(self.gate(self.STOP, env={'SB_STOP_GATE': '0'}), (200, {}))
        # 변수가 없을 때 빈 값·헤더 없음·글자 그대로 중 무엇이 와도 게이트는 켜져 있다(서버 자신의 SB_STOP_GATE=0 과 무관)
        for value in ('', None, '$SB_STOP_GATE'):
            self.needs()
            self.assertEqual(self.gate(self.STOP, **{'X-SB-Stop-Gate': value})[1].get('decision'), 'block', value)

    def test_no_session_id_does_not_borrow_the_starters_session(self):
        marker = self.needs('session-of-the-starter')
        self.assertEqual(self.gate({'hook_event_name': 'Stop'}), (200, {}))
        self.assertTrue(marker.exists())

    def test_requests_without_the_hook_header_or_for_another_store_are_refused(self):
        marker = self.needs()
        for status, headers in ((403, {'X-SB-Gate': None}), (403, {'Host': 'evil.example'}),
                                (409, {'env': {'SB_HOME': self.tmp.name}}),
                                (409, {'env': {'SB_RECALL_GATE_DIR': self.tmp.name}})):
            self.assertEqual(self.gate(self.STOP, **headers)[0], status, headers)
        self.assertEqual(self.call('OPTIONS', sb_config.GATE_HOOK_PATH)[0], 501)   # 브라우저의 교차 출처 사전 요청
        self.assertEqual(self.gate(self.STOP, **{'Content-Length': str(sb_recalld.GATE_BODY_MAX + 1)})[0], 413)
        self.assertTrue(marker.exists())
        self.assertEqual(self.gate(self.STOP, env={'SB_RECALL_GATE_DIR': str(self.gate_dir)})[1].get('decision'), 'block')

    def test_broken_input_passes_and_nothing_from_the_transcript_leaks(self):
        for body in (b'', b'  ', b'{"hook_event_name": "Stop"', b'[1]', b'null', '한글🙂'.encode('utf-8')):
            self.assertEqual(self.gate(body), (200, {}), body)
        transcript = Path(self.tmp.name) / 't.jsonl'
        transcript.write_text('["dict 가 아닌 줄 SECRET-LINE"]\n', encoding='utf-8')   # 판정이 예외로 끝나는 입력
        self.needs()
        self.assertEqual(self.gate({**self.STOP, 'transcript_path': str(transcript)}), (200, {}))
        transcript.write_text(json.dumps({'type': 'user', 'message': {'content': 'SECRET-LINE'}}) + '\n', encoding='utf-8')
        self.needs()
        out = self.gate({**self.STOP, 'transcript_path': str(transcript)})[1]
        self.assertEqual(sorted(out), ['decision', 'reason'])
        self.assertNotIn('SECRET-LINE', json.dumps(out))


class InstallGateHttpTest(unittest.TestCase):
    EVENTS = ('PreToolUse', 'Stop', 'SubagentStart')
    NEW = inst.MIN_CLAUDE_FOR_HTTP_HOOK

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / '.claude' / 'settings.json'
        self.path.parent.mkdir()

    def install(self, version=NEW, state='off', settings=None, **env):
        if settings is not None:
            self.path.write_text(json.dumps(settings), encoding='utf-8')
        with clean_env(**env), mock.patch.object(inst, 'HOME', Path(self.tmp.name)), mock.patch.object(inst, 'DRY', False), \
                mock.patch.object(inst, 'SB_HOME', Path('/sbhome')), mock.patch.object(inst, 'claude_version', return_value=version), \
                mock.patch.object(sb_health, 'gate_server_state', return_value=state) as self.probe, \
                mock.patch.object(inst, 'WARNINGS', []) as self.warnings, mock.patch('sys.stdout'):
            inst.claude_hooks(None)
        return json.loads(self.path.read_text(encoding='utf-8'))['hooks']

    def kinds(self, hooks):
        return {e: [h['type'] for g in hooks.get(e, []) for h in g['hooks']] for e in self.EVENTS}

    ALL_HTTP = {e: ['http'] for e in EVENTS}
    ALL_COMMAND = {e: ['command'] for e in EVENTS}

    def test_registers_http_only_for_the_three_gate_events(self):
        hooks = self.install(settings={})
        self.assertEqual(self.kinds(hooks), self.ALL_HTTP)
        self.assertEqual(hooks['PreToolUse'][0]['matcher'], 'AskUserQuestion')
        self.assertEqual({h['url'] for e in self.EVENTS for h in hooks[e][0]['hooks']}, {'http://127.0.0.1:37791/hook/gate'})
        self.assertEqual({hooks[e][0]['hooks'][0]['type'] for e in ('SessionStart', 'UserPromptSubmit', 'PostToolUseFailure')}, {'command'})

    def test_old_or_unknown_claude_keeps_the_command_hooks(self):
        for version in ((2, 1, 339), (0,)):
            hooks = self.install(version, settings={}, SB_HOOK_EXEC='0')
            self.assertEqual(self.kinds(hooks), self.ALL_COMMAND)
            self.assertEqual(hooks['Stop'][0]['hooks'][0]['command'], inst.stop_gate_cmd().replace(
                inst.posix(inst.SB_HOME / 'logs'), inst.posix(Path('/sbhome/logs'))))
            self.probe.assert_not_called()

    def test_reinstall_replaces_instead_of_piling_up(self):
        self.install((2, 1, 306), settings={})                              # 예전 명령 훅
        self.assertEqual(self.kinds(self.install()), self.ALL_HTTP)
        hooks = self.install(SB_RECALLD_PORT='40001')                       # 포트를 바꿔 다시 설치
        self.assertEqual(self.kinds(hooks), self.ALL_HTTP)
        self.assertIn(':40001/', hooks['Stop'][0]['hooks'][0]['url'])
        self.assertEqual(self.kinds(self.install(SB_GATE_HTTP='0')), self.ALL_COMMAND)   # 끄면 명령 훅으로 돌아온다

    def test_uninstall_filter_takes_ours_and_leaves_user_http_hooks(self):
        mine = [{'type': 'http', 'url': 'http://127.0.0.1:9/hook/gate'}, {'type': 'http', 'url': 'http://[broken'},
                {'type': 'http', 'url': 'https://hooks.example.com/hook/gate', 'headers': {'X-SB-Gate': '1'}}]
        hooks = self.install(settings={'hooks': {'Stop': [{'hooks': mine}]}})
        self.assertEqual(len(hooks['Stop']), 2)
        left = inst._strip_ours(hooks)
        self.assertEqual([h for g in left['Stop'] for h in g['hooks']], mine)
        self.assertNotIn('SubagentStart', left)

    def test_user_hook_with_the_same_role_still_wins(self):
        user = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'bash /x/recall_gate.sh'}]}]}}
        hooks = self.install(settings=user)
        self.assertEqual(hooks['Stop'], user['hooks']['Stop'])
        self.assertEqual(self.kinds(hooks)['SubagentStart'], ['http'])

    def test_stays_on_command_hooks_when_the_server_or_the_url_may_not_answer(self):
        for name, value in (('SB_GATE_HTTP', '0'), ('SB_RECALLD_AUTOSTART', '0'), ('SB_SESSION_CONTEXT', '0'), ('SB_RECALL_BACKEND', 'worker'),
                            ('SB_CLAUDE_MEM_DB', '/x.db'), ('SB_KO_INDEX', '/x'), ('SB_RECALL_GATE_DIR', '/x'), ('SB_RECALLD_PORT', 'abc'),
                            ('HTTP_PROXY', 'http://proxy.example.com:8080')):
            self.assertEqual(self.kinds(self.install(settings={}, **{name: value})), self.ALL_COMMAND, name)
            self.assertEqual(self.kinds(self.install(settings={'env': {name: value}})), self.ALL_COMMAND, name)
        for extra in ({'allowedHttpHookUrls': ['https://hooks.example.com/*']}, {'httpHookAllowedEnvVars': ['MY_TOKEN']},
                      {'sandbox': {'enabled': True}},
                      {'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'bash /x/session_context.sh'}]}]}}):
            self.assertEqual(self.kinds(self.install(settings=extra)), self.ALL_COMMAND, extra)
        for extra in ({'allowedHttpHookUrls': ['http://127.0.0.1:*']},
                      {'env': {'HTTP_PROXY': 'http://proxy.example.com:8080', 'NO_PROXY': 'localhost,127.0.0.1'}}):
            self.assertEqual(self.kinds(self.install(settings=extra)), self.ALL_HTTP, extra)

    def test_running_server_that_cannot_take_the_hook(self):
        for state in ('old', 'other', 'unknown'):
            self.assertEqual(self.kinds(self.install(state=state, settings={})), self.ALL_COMMAND, state)
            self.assertEqual(len(self.warnings), 1 if state == 'old' else 0)
        self.assertEqual(self.kinds(self.install(state='ready', settings={})), self.ALL_HTTP)

    def test_home_is_sent_only_when_a_header_can_carry_it(self):
        self.assertIn('SB_HOME', inst.gate_http_hook(1, '/home/demo')['allowedEnvVars'])
        hook = inst.gate_http_hook(1, '/home/데모')
        self.assertNotIn('SB_HOME', hook['allowedEnvVars'])
        self.assertNotIn('X-SB-Home', hook['headers'])


class GateHookCheckTest(unittest.TestCase):
    def settings(self, port=37791, **env):
        f = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8')
        self.addCleanup(os.unlink, f.name)
        with f:
            json.dump({'env': env, 'hooks': {e: [{'hooks': [inst.gate_http_hook(port, '/h')]}] for e in ('Stop', 'SubagentStart')}}, f)
        return Path(f.name)

    def check(self, state, path=None):
        with clean_env(), mock.patch.object(sb_health, 'gate_server_state', return_value=state):
            return sb_health.check_gate_hook(path or self.settings())

    def test_states(self):
        self.assertEqual(self.check('ready'), {'ok': True, 'msg': ''})
        for state in ('old', 'other'):
            r = self.check(state)
            self.assertFalse(r['ok'])
            self.assertNotIn('fix', r)   # 서버를 대신 멈추지 않는다 — 알리기만 한다
        for state in ('off', 'unknown'):
            self.assertTrue(self.check(state)['ok'])
        self.assertEqual(self.check('old', Path('/no/such/settings.json'))['skipped'], 'command hook')

    def test_port_is_read_from_the_same_settings(self):
        self.assertTrue(self.check('ready', self.settings(40001, SB_RECALLD_PORT='40001'))['ok'])
        self.assertIn('포트', self.check('ready', self.settings(40001))['msg'])

    def test_server_running_old_code_is_recognised(self):
        class Old(http.server.BaseHTTPRequestHandler):   # 엔드포인트가 없던 판의 /health
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true, "db": "x"}')

        srv = http.server.HTTPServer(('127.0.0.1', 0), Old)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertEqual(sb_health.gate_server_state(srv.server_address[1], '/h'), 'old')
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(sb_health.gate_server_state(free_port(), '/h'), 'off')

    def test_doctor_counts_http_hooks_as_registered(self):
        path = self.settings()
        self.assertTrue(doctor._has_kit_hook(path, 'Stop'))
        self.assertFalse(doctor._has_kit_hook(path, 'SessionStart'))
        for state, level in (('ready', '✅'), ('old', '❌'), ('off', '⚠')):
            with clean_env(), mock.patch.object(sb_health, 'gate_server_state', return_value=state), mock.patch.object(doctor, 'rows', []) as rows, \
                    mock.patch.object(doctor.install, 'claude_version', return_value=(2, 1, 358)):
                doctor.check_gate_hook(path)
            self.assertEqual([r[0] for r in rows], [level])


if __name__ == '__main__':
    unittest.main()
