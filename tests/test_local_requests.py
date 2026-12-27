"""이 PC 의 서버(claude-mem 워커·회수 서버·Ollama)로 가는 요청은 프록시 설정이 있어도 PC 밖으로 나가지 않는다."""
import ast
import http.server
import io
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(KIT / 'bin'), str(KIT / 'hooks')]
import sb_config  # noqa: E402
import sb_memory  # noqa: E402
import sb_recalld  # noqa: E402


class LocalRequestTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(urllib.request, '_opener', None), mock.patch.object(sb_config, '_FAIL_FAST', set()),
                  mock.patch.object(sb_config, '_LOCAL_OPENER', [])):
            p.start()
            self.addCleanup(p.stop)
        self.proxy, self.server = self.serve(), self.serve()
        clean = {k: v for k, v in os.environ.items() if not k.lower().endswith('_proxy')}
        address = 'http://127.0.0.1:%d' % self.proxy.server_port
        env = mock.patch.dict(os.environ, {**clean, 'HTTP_PROXY': address, 'HTTPS_PROXY': address}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def serve(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.server.seen.append(self.path)
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            do_POST = do_GET
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_local_requests_never_reach_the_proxy(self):
        port = self.server.server_port
        for windows in {os.name == 'nt', False}:
            with mock.patch.object(sb_config, 'IS_WINDOWS', windows):
                for host in ('127.0.0.1', 'localhost'):
                    url = 'http://%s:%d/x' % (host, port)
                    for target in (sb_config.local(url), sb_config.fail_fast(url), sb_config.local(urllib.request.Request(url, data=b'secret'))):
                        with urllib.request.urlopen(target, timeout=10) as r:
                            self.assertEqual(r.read(), b'{"ok": true}')
        self.assertEqual(self.proxy.seen, [])
        self.assertEqual(set(self.server.seen), {'/x'})

    def test_saved_text_and_prompts_stay_on_this_pc(self):
        port = self.server.server_port
        self.assertEqual(sb_memory._http_post('http://127.0.0.1:%d/api/memory/save' % port, {'text': '저장할 글'}, 10)[0], 200)
        self.assertTrue(sb_recalld.is_up(port, timeout=10))
        self.assertEqual((self.proxy.seen, self.server.seen), ([], ['/api/memory/save', '/health']))

    def test_other_hosts_still_use_the_proxy(self):
        """회사망에서 바깥으로 나가는 요청은 프록시가 있어야 한다. 로컬 요청을 먼저 한 뒤에도 같다"""
        sb_config.local('http://127.0.0.1:%d/x' % self.server.server_port)
        for url in ('http://example.invalid/a', 'http://127.example.invalid/b'):
            with urllib.request.urlopen(sb_config.local(url), timeout=10) as r:
                r.read()
        self.assertEqual(self.proxy.seen, ['http://example.invalid/a', 'http://127.example.invalid/b'])

    def test_every_request_in_the_kit_says_whether_it_is_local(self):
        """urlopen 에 local·fail_fast 를 거치지 않은 주소를 주면 프록시로 샌다. 바깥 주소만 부르는 곳은 여기에 적는다."""
        outside = {('installer/install.py', 'req, timeout=60')}   # 임베딩 모델 내려받기
        bare = set()
        for path in sorted(p for d in ('bin', 'hooks', 'installer') for p in (KIT / d).glob('*.py')):
            source = path.read_text(encoding='utf-8')
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Call) and getattr(node.func, 'attr', getattr(node.func, 'id', '')) == 'urlopen':
                    call = ast.get_source_segment(source, node)
                    if 'sb_config.local(' not in call and 'sb_config.fail_fast(' not in call:
                        bare.add((path.relative_to(KIT).as_posix(), call.split('urlopen(', 1)[1][:-1]))
        self.assertEqual(bare, outside)


class EmbeddingClientTest(unittest.TestCase):
    """chromadb 의 임베딩 클라이언트는 urllib 이 아니라 환경변수를 직접 읽는다."""

    def env(self, proxies):
        clean = {k: v for k, v in os.environ.items() if not k.lower().endswith('_proxy')}
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(urllib.request, 'getproxies', return_value=proxies):
            sb_config.local_env()
            return {k.lower(): v for k, v in os.environ.items() if k.lower().endswith('_proxy')}

    def test_loopback_is_excluded_only_when_there_is_a_proxy(self):
        self.assertEqual(self.env({}), {})
        self.assertEqual(self.env({'no': '*', 'http': 'http://p:1'}), {})
        self.assertEqual(self.env({'http': 'http://p:1', 'no': 'corp.example, 127.0.0.1'}),
                         {'http_proxy': 'http://p:1', 'no_proxy': 'corp.example,127.0.0.1,localhost,::1'})
        self.assertEqual(self.env({'http': 'http://p:1', 'https': 'http://p:1'}),   # 시스템 프록시 설정: 바깥 주소는 계속 프록시로
                         {'http_proxy': 'http://p:1', 'https_proxy': 'http://p:1', 'no_proxy': '127.0.0.1,localhost,::1'})

    def test_every_chroma_client_in_the_kit_uses_it(self):
        for path in sorted((KIT / 'bin').glob('*.py')):
            source = path.read_text(encoding='utf-8')
            self.assertEqual(source.count('chromadb.PersistentClient('), source.count('sb_config.local_env()'), path.name)


class RecallMessageTest(unittest.TestCase):
    def test_recall_says_what_to_do_when_the_server_does_not_answer(self):
        """예전에는 파이썬 오류 자취 수십 줄이 그대로 나왔다"""
        for exc in (urllib.error.URLError(ConnectionRefusedError(10061, 'refused')), TimeoutError('timed out'),
                    urllib.error.HTTPError('http://127.0.0.1', 503, 'loading', {}, io.BytesIO(b''))):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sb_recalld, 'ensure_running', return_value=True), \
                    mock.patch.object(urllib.request, 'urlopen', side_effect=exc), redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(sb_recalld.query('q', '', 3, True, 9), 1)
            self.assertEqual(out.getvalue(), '')
            self.assertIn('sb search', err.getvalue())
            self.assertNotIn('Traceback', err.getvalue())


if __name__ == '__main__':
    unittest.main()
