"""sb_config.fail_fast — 윈도우에서 꺼진 로컬 서버에 연결할 때 약 2초 기다리던 것을 바로 거절받는다(2026-12-26).
빠르기로 판정하지 않는다: 0.5초 제한에서 예전 코드는 '시간 초과', 지금은 '거절'이 나온다."""
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parent.parent
for _d in ('bin', 'hooks'):
    sys.path.insert(0, str(KIT / _d))
import sb_config  # noqa: E402

WINDOWS = os.name == 'nt'


class Base(unittest.TestCase):
    def setUp(self):
        # 다른 시험이 바꿔 끼운 opener 와 섞이지 않게 하고, 끝나면 되돌린다
        for target, name, value in ((sb_config, '_FAIL_FAST', set()), (urllib.request, '_opener', None)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def listening(self, backlog=1):
        """받지는 않고 듣기만 하는 서버. (소켓, URL)"""
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(('127.0.0.1', 0))
        s.listen(backlog)
        return s, 'http://127.0.0.1:%d/x' % s.getsockname()[1]

    def closed_url(self, host='127.0.0.1'):
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            return 'http://%s:%d/x' % (host, s.getsockname()[1])

    def serve(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, *args):
                pass
        httpd = HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return seen, httpd.server_port

    def failure(self, url, timeout=0.5, data=None):
        """실패한 이유의 예외."""
        try:
            urllib.request.urlopen(urllib.request.Request(sb_config.fail_fast(url), data=data), timeout=timeout).close()
        except urllib.error.URLError as exc:
            return exc.reason
        except OSError as exc:
            return exc
        self.fail('연결되면 안 된다')


@unittest.skipUnless(WINDOWS, '닫힌 포트에서 기다리는 것은 윈도우뿐이다')
class ClosedPortTests(Base):
    def test_closed_port_is_refused_not_timed_out(self):
        for host in ('127.0.0.1', 'localhost'):
            with self.subTest(host=host):
                self.assertIsInstance(self.failure(self.closed_url(host)), ConnectionRefusedError)

    def test_live_but_slow_server_still_times_out(self):
        """적재 중(듣지만 받지 않음)인 서버와 대기열이 찬 서버를 꺼짐으로 보면 회수 서버를 한 벌 더 띄운다."""
        s, url = self.listening()
        self.assertIsInstance(self.failure(url), socket.timeout)
        for _ in range(8):   # 대기열을 채운다
            c = socket.socket()
            self.addCleanup(c.close)
            c.settimeout(0.05)
            try:
                c.connect(s.getsockname())
            except OSError:
                break
        else:
            self.fail('대기열이 차지 않았다')
        self.assertIsInstance(self.failure(url), socket.timeout)

    def test_unknown_listener_state_waits_like_before(self):
        import ctypes
        url = self.closed_url()
        with mock.patch.object(ctypes, 'WinDLL', side_effect=OSError('no dll')):
            self.assertIsInstance(self.failure(url), socket.timeout)

    def test_just_launched_server_is_waited_for(self):
        """띄운 직후에는 아직 포트를 안 잡았을 수 있다. 바로 거절받으면 회수 서버를 한 벌 더 띄운다."""
        import sb_recalld
        url = self.closed_url()
        port = int(url.split(':')[2].split('/')[0])
        env = {k: v for k, v in os.environ.items() if k not in ('SB_CLAUDE_MEM_DB', 'SB_KO_INDEX', 'SB_RECALLD_AUTOSTART')}
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {**env, 'SB_HOME': home}, clear=True):
            with mock.patch.object(sb_recalld.subprocess, 'Popen') as popen, \
                    mock.patch.object(sb_recalld, '_open_log', return_value=None):
                self.assertFalse(sb_recalld.ensure_running(port))
            popen.assert_called_once()
            self.assertIsInstance(self.failure(url), socket.timeout)
            self.assertIsInstance(self.failure(self.closed_url()), ConnectionRefusedError)   # 다른 포트는 그대로
            old = time.time() - sb_config._LAUNCH_WAIT - 1
            os.utime(sb_config._launch_mark(port), (old, old))
            self.assertIsInstance(self.failure(url), ConnectionRefusedError)

    def test_listener_table(self):
        s, _url = self.listening()
        port = s.getsockname()[1]
        self.assertTrue(sb_config._has_listener(port, False))
        self.assertFalse(sb_config._has_listener(port, True))   # ::1 로는 아무도 듣지 않는다
        s.close()
        self.assertFalse(sb_config._has_listener(port, False))

    def test_localhost_reaches_ipv4_only_server(self):
        seen, port = self.serve()
        url = sb_config.fail_fast('http://localhost:%d/x' % port)
        with mock.patch.object(sb_config, '_no_resend', wraps=sb_config._no_resend) as quick:
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual(r.read(), b'ok')
        if socket.getaddrinfo('localhost', port, 0, socket.SOCK_STREAM)[0][0] == socket.AF_INET6:
            self.assertEqual(quick.call_count, 1)   # 닫힌 ::1 한 번만 바로 거절받고 127.0.0.1 로 넘어갔다

    def test_save_post_keeps_waiting(self):
        """저장이 재시작 중인 워커를 기다려 주는 시간은 그대로다."""
        self.assertIsInstance(self.failure(self.closed_url(), data=b'{}'), socket.timeout)


class ScopeTests(Base):
    def test_only_windows_loopback_http(self):
        with mock.patch.object(sb_config, 'IS_WINDOWS', False), mock.patch.object(sb_config, 'local'):   # 프록시 건너뛰기는 test_local_requests 가 본다
            self.assertEqual(sb_config.fail_fast('http://127.0.0.1:9/x'), 'http://127.0.0.1:9/x')
            with mock.patch.object(Path, 'write_bytes') as write:
                sb_config.mark_launch(9)
            write.assert_not_called()
        with mock.patch.object(sb_config, 'IS_WINDOWS', True):
            for url in ('http://example.invalid:9/x', 'http://192.0.2.1:9/x'):
                self.assertEqual(sb_config.fail_fast(url), url)
            self.assertIsNone(urllib.request._opener)
            self.assertEqual(sb_config.fail_fast('https://127.0.0.1:9/x'), 'https://127.0.0.1:9/x')
        self.assertEqual(sb_config._FAIL_FAST, set())

    def test_other_addresses_use_the_standard_connect(self):
        with mock.patch.object(socket, 'create_connection', return_value='sock') as standard:
            self.assertEqual(sb_config._connect(('192.0.2.1', 80), 5), 'sock')
        standard.assert_called_once_with(('192.0.2.1', 80), 5, None)

    def test_a_proxy_does_not_hide_that_the_server_is_off(self):
        """HTTP_PROXY 가 있어도 로컬 요청은 프록시로 가지 않는다. NO_PROXY 가 있든 없든 꺼진 서버는 꺼진 것으로 나온다."""
        seen, port = self.serve()
        url = self.closed_url()
        clean = {k: v for k, v in os.environ.items() if not k.lower().endswith('_proxy')}
        proxy = {**clean, 'HTTP_PROXY': 'http://127.0.0.1:%d' % port}
        for windows in (False, True) if WINDOWS else (False,):
            with self.subTest(windows=windows), mock.patch.object(sb_config, 'IS_WINDOWS', windows), \
                    mock.patch.object(urllib.request, '_opener', None), mock.patch.object(sb_config, '_FAIL_FAST', set()):
                del seen[:]
                with mock.patch.dict(os.environ, proxy, clear=True):
                    self.assertIsInstance(self.failure(url), OSError)
                self.assertEqual(seen, [])
                urllib.request._opener = None
                sb_config._FAIL_FAST.clear()
                with mock.patch.dict(os.environ, {**proxy, 'NO_PROXY': '127.0.0.1'}, clear=True):
                    self.assertIsInstance(self.failure(url), OSError)
                self.assertEqual(seen, [])

    def test_every_waiting_call_uses_it(self):
        """서버가 꺼졌을 때 사람이나 훅이 기다리는 곳은 모두 fail_fast 를 거친다. 저장은 거치지 않는다."""
        import sb_context
        import sb_error_recall
        import sb_meeting
        import sb_memory
        import sb_recall
        import sb_recalld
        down = urllib.error.URLError(ConnectionRefusedError(10061, 'refused'))
        seen = []
        calls = [(lambda: sb_recalld.is_up(9), '/health'), (lambda: sb_recalld.borrow('/keywords', 'q', 3), '/keywords'),
                 (lambda: sb_recalld.query('q', '', 3, True, 9), '/recall'), (lambda: sb_recall.recalld_search('q', ''), '/recall'),
                 (lambda: sb_recall._get('/api/search/observations', {}), '/api/search/observations'),
                 (lambda: sb_error_recall.recall('q'), '/recall'), (lambda: sb_context.recall('q'), '/recall'),
                 (lambda: sb_meeting.ollama_ready(), '/api/tags')]
        with mock.patch.object(sb_config, 'fail_fast', side_effect=lambda u: seen.append(u) or u), \
                mock.patch.object(urllib.request, 'urlopen', side_effect=down), \
                mock.patch.object(sb_recalld, 'ensure_running', return_value=True):
            for call, path in calls:
                del seen[:]
                try:
                    call()
                except OSError:
                    pass
                with self.subTest(path=path):
                    self.assertEqual([urllib.request.Request(u).selector.split('?')[0] for u in seen], [path])
            del seen[:]
            with self.assertRaises(OSError):
                sb_memory._http_post('http://127.0.0.1:9/api/memory/save', {}, 1)
            self.assertEqual(seen, [])


if __name__ == '__main__':
    unittest.main()
