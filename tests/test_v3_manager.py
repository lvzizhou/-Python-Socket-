"""V3 workflow checks using real temporary Socket services and files."""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from socketlab.manager import Manager, ACTIVE_STATES
from socketlab.transfer import digest
from socketlab.web import handler_for


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / '含空格 的文件.bin'
        self.source.write_bytes(bytes(range(256)) * 8192)
        self.manager = Manager(self.root / 'runtime')
        self.meta = self.manager.catalog.import_file(self.source)

    def tearDown(self):
        self.manager.close()
        self.temp.cleanup()

    def wait(self, ident, predicate=None, timeout=12):
        predicate = predicate or (lambda j: j['state'] not in ACTIVE_STATES)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            job = next(j for j in self.manager.snapshot()['jobs'] if j['id'] == ident)
            if predicate(job):
                return job
            time.sleep(.01)
        self.fail('任务未到达预期状态: ' + repr(job))

    def launch(self, **options):
        return self.manager.launch('pull', dict(file_id=self.meta['id'], **options))['job_id']

    def test_interrupt_automatically_resumes_same_task_and_records_evidence(self):
        with patch('socketlab.manager.RETRY_DELAYS', (.02, .04, .08)):
            ident = self.launch(profile='interrupt', auto_retry=True)
            job = self.wait(ident)
        self.assertEqual(job['state'], 'done', job)
        self.assertEqual(job['attempts'], 2)
        self.assertEqual(job['retry_count'], 1)
        self.assertGreater(job['result']['resumed_bytes'], 0)
        self.assertEqual(job['metrics']['total_received_bytes'], self.meta['size'])
        self.assertGreater(job['metrics']['recovery_ms'], 0)
        self.assertEqual(digest(self.manager.downloads / job['result']['saved_as']), digest(self.source))
        types = [e['type'] for e in job['events']]
        self.assertIn('retry_wait', types)
        self.assertEqual(types[-1], 'done')
        self.assertEqual(len(self.manager.snapshot()['jobs']), 1)
        history = self.manager.history.read_text(encoding='utf-8')
        self.assertNotIn(self.manager.token, history)
        self.assertIn('retry_wait', history)

    def test_cancel_during_retry_wait_never_restarts(self):
        ident = self.launch(profile='interrupt', auto_retry=True)
        self.wait(ident, lambda j: j['state'] == 'retry_wait')
        self.manager.cancel(ident)
        job = self.wait(ident)
        self.assertEqual(job['state'], 'cancelled')
        self.assertEqual(job['attempts'], 1)
        self.assertTrue(list(self.manager.downloads.glob('*.part')))
        self.assertFalse(self.manager.snapshot()['received'])

    def test_corruption_and_bad_auth_are_not_retried(self):
        ident = self.launch(profile='corrupt', auto_retry=True)
        job = self.wait(ident)
        self.assertEqual(job['error_code'], 'INTEGRITY_FAILED')
        self.assertEqual(job['attempts'], 1)
        self.assertFalse(self.manager.snapshot()['received'])
        self.assertEqual(digest(self.source), self.meta['sha256'])
        diagnosis = self.manager.diagnose(ident)
        self.assertEqual(diagnosis['severity'], 'bad')
        self.assertEqual(diagnosis['checks'][0]['status'], 'pass')
        self.manager.token = 'invalid-session-token'
        ident = self.launch(auto_retry=True)
        job = self.wait(ident)
        self.assertEqual(job['error_code'], 'AUTH_FAILED')
        self.assertEqual(job['attempts'], 1)

    def test_service_stop_diagnose_restart_and_resume(self):
        # The browser/control API stays alive; only the actual file listener closes.
        address = self.manager.address
        self.manager.service_action('stop')
        ident = self.launch(auto_retry=False)
        job = self.wait(ident)
        self.assertEqual(job['state'], 'error')
        diagnosis = self.manager.diagnose(ident)
        self.assertEqual(diagnosis['checks'][0]['status'], 'fail')
        self.manager.service_action('start')
        self.assertEqual(self.manager.address, address)
        diagnosis = self.manager.diagnose(ident)
        self.assertEqual(diagnosis['checks'][0]['status'], 'pass')
        self.assertEqual(diagnosis['severity'], 'warn')
        recovered = self.wait(self.launch())
        self.assertEqual(recovered['state'], 'done')

    def test_stopped_service_has_bounded_retries(self):
        self.manager.service_action('stop')
        with patch('socketlab.manager.RETRY_DELAYS', (.01, .02, .04)):
            job = self.wait(self.launch(auto_retry=True))
        self.assertEqual(job['state'], 'error')
        self.assertEqual(job['attempts'], 4)
        self.assertEqual(job['retry_count'], 3)

    def test_current_diagnosis_rechecks_completed_output(self):
        job = self.wait(self.launch())
        self.assertEqual(self.manager.diagnose(job['id'])['severity'], 'good')
        (self.manager.downloads / job['result']['saved_as']).write_bytes(b'changed after success')
        diagnosis = self.manager.diagnose(job['id'])
        self.assertEqual(diagnosis['severity'], 'bad')
        self.assertEqual(diagnosis['checks'][-1]['status'], 'fail')


class RequestIdentityTests(unittest.TestCase):
    def test_concurrent_duplicate_http_requests_reuse_job_and_conflict_is_rejected(self):
        import concurrent.futures
        with tempfile.TemporaryDirectory() as tmp:
            manager = Manager(tmp)
            source = Path(tmp) / 'source.txt'
            source.write_text('真实请求去重', encoding='utf-8')
            meta = manager.catalog.import_file(source)
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(manager))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = 'http://127.0.0.1:' + str(server.server_port)

            def post(path, body):
                req = urllib.request.Request(base + '/api/' + path,
                    data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=10) as response:
                    return json.load(response)
            body = {'kind': 'pull', 'file_id': meta['id'], 'request_id': 'same-request-1'}
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                    replies = list(pool.map(lambda _: post('jobs', body), range(6)))
                self.assertEqual(len({r['job_id'] for r in replies}), 1)
                self.assertEqual(sum(not r['reused'] for r in replies), 1)
                self.assertEqual(len(manager.snapshot()['jobs']), 1)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    post('jobs', dict(body, profile='interrupt'))
                self.assertEqual(ctx.exception.code, 400)
                self.assertIn('REQUEST_CONFLICT', ctx.exception.read().decode())
                ctx.exception.close()
                self.assertFalse(post('service', {'action': 'stop'})['service']['running'])
                self.assertTrue(post('service', {'action': 'start'})['service']['running'])
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    post('jobs', {'kind': 'pull', 'file_id': meta['id'], 'auto_retry': 'true'})
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                manager.close()


if __name__ == '__main__':
    unittest.main()
