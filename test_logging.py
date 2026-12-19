"""Offline checks for private, bounded JSONL logging and external rotation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import cf_dns_logging as logs


class LoggingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='cf-dns-log-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / 'logs'
        env = patch.dict(os.environ, {'DNS_LOG_DIR': str(self.directory),
                                     'DNS_HOST': 'edge.example.com',
                                     'INVOCATION_ID': 'b' * 32}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        previous = set(logs._WARNED)
        logs._WARNED.clear()
        self.addCleanup(lambda: logs._WARNED.update(previous))
        self.addCleanup(logs._WARNED.clear)

    def emit(self, logger=None, level='INFO', event='sync_finished', **fields):
        stderr, stdout = io.StringIO(), io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(stdout):
            result = (logger or logs.AppLogger('sync', 'apply')).event(level, event, **fields)
        self.assertEqual(stdout.getvalue(), '')
        return result, stderr.getvalue()

    def rows(self, filename='sync.log'):
        return [json.loads(line) for line in (self.directory / filename).read_text().splitlines()]

    def test_jsonl_matches_journal_and_contains_run_identity(self):
        result, text = self.emit(logs.AppLogger('sync', 'apply', 'a' * 32),
                                 result='no_change', duration_ms=2800)
        self.assertTrue(result)
        record = json.loads(text)
        self.assertEqual(self.rows(), [record])
        self.assertEqual(record['run_id'], 'a' * 32)
        self.assertEqual(record['invocation_id'], 'b' * 32)
        self.assertEqual(record['host'], 'edge.example.com')
        self.assertEqual(record['mode'], 'apply')
        self.assertEqual(record['result'], 'no_change')
        self.assertTrue(record['time'].endswith('+08:00'))
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.directory / 'sync.log').stat().st_mode), 0o600)

    def test_sensitive_fields_and_nested_provider_data_are_dropped(self):
        secret = 'SECRET_MARKER_DO_NOT_PERSIST'
        result, text = self.emit(token=secret, password=secret, chat_id=secret,
                                url='https://example.invalid/'+secret, error=RuntimeError(secret),
                                raw_response=secret, changes=[{
                                    'line': 'Dianxin', 'before': ['104.16.1.1'],
                                    'after': ['104.16.1.2'], 'ttl': 300,
                                    'id': secret, 'name': secret, 'authorization': secret}],
                                error_location={'file': '/secret/path/cf_isp_dns.py',
                                                'function': 'main', 'line': 100,
                                                'locals': secret})
        self.assertTrue(result)
        self.assertNotIn(secret, text + (self.directory / 'sync.log').read_text())
        record = self.rows()[0]
        self.assertEqual(set(record['changes'][0]), {'line', 'before', 'after', 'ttl'})
        self.assertEqual(record['error_location'], {'file': 'cf_isp_dns.py', 'function': 'main', 'line': 100})

    def test_invalid_shapes_are_omitted_without_losing_event(self):
        result, text = self.emit(duration_ms=float('nan'), source_time=True,
                                http_status='403 TOKEN', attempt=-1, source_run_id='invalid',
                                stage='raw SECRET message', reason='raw SECRET message',
                                write_started='yes', dns_verified=1,
                                changes=[{'line': [], 'before': [], 'after': [], 'ttl': 300}],
                                address_counts={'Dianxin': True, 'Liantong': 3, 'unknown': 99},
                                lines=['Dianxin', 'not_a_line'])
        self.assertTrue(result)
        record = json.loads(text)
        for field in ('duration_ms', 'source_time', 'http_status', 'attempt', 'source_run_id',
                      'stage', 'reason', 'write_started', 'dns_verified'):
            self.assertNotIn(field, record)
        self.assertEqual(record['changes'], [])
        self.assertEqual(record['address_counts'], {'Liantong': 3})
        self.assertEqual(record['lines'], ['Dianxin'])

    def test_safe_error_fields_never_format_exception(self):
        class UnsafeError(Exception):
            status_code = '403'

            def __str__(self):
                raise AssertionError('Exception text must never be formatted')

        try:
            raise UnsafeError('TOKEN_IN_ERROR')
        except UnsafeError as error:
            fields = logs.safe_error_fields(error)
        self.assertEqual(fields['error_type'], 'UnsafeError')
        self.assertEqual(fields['http_status'], 403)
        self.assertEqual(fields['error_location']['file'], 'test_logging.py')
        self.assertNotIn('TOKEN_IN_ERROR', json.dumps(fields))
        http = HTTPError('https://secret.invalid/TOKEN', 429, 'TOKEN', {}, None)
        self.assertEqual(logs.safe_error_fields(http)['http_status'], 429)

    def test_invalid_run_identity_is_replaced_and_host_can_be_safely_overridden(self):
        logger = logs.AppLogger('notify', 'watchdog', object())
        self.assertRegex(logger.run_id, r'^[0-9a-f]{32}$')
        result, _ = self.emit(logger, event='telegram_accepted', host='previous.example.com',
                              source_run_id='c' * 32, incident_id='d' * 32, event_id='e' * 32)
        self.assertTrue(result)
        record = self.rows('notify.log')[0]
        self.assertEqual(record['host'], 'previous.example.com')
        self.assertEqual(record['source_run_id'], 'c' * 32)

    def test_wildcard_host_is_safe_in_logs(self):
        with patch.dict(os.environ, {'DNS_HOST': '*.cf.ff.cd'}):
            logger = logs.AppLogger('sync', 'plan', 'f' * 32)
            result, text = self.emit(logger, result='preview')
        self.assertTrue(result)
        self.assertEqual(json.loads(text)['host'], '*.cf.ff.cd')

    def test_namespaced_snapshot_file_is_safe_in_logs(self):
        snapshot = 'before-a05fe586728750ad-1797658943852389886-eb2b19f3bbc1bc3554d6067d49bb4ced.json'
        result, text = self.emit(snapshot_file=snapshot)
        self.assertTrue(result)
        self.assertEqual(json.loads(text)['snapshot_file'], snapshot)

    def test_multiple_hosts_are_safely_represented_in_logs(self):
        result, text = self.emit(hosts=['cf.ff.cd.', '*.cf.ff.cd.'])
        self.assertTrue(result)
        self.assertEqual(json.loads(text)['hosts'], ['*.cf.ff.cd', 'cf.ff.cd'])

    def test_host_changes_are_safely_represented_in_logs(self):
        result, text = self.emit(host_changes=[
            {'host': '*.cf.ff.cd.', 'changes': []},
            {'host': 'cf.ff.cd.', 'changes': [
                {'line': 'Dianxin', 'before': ['104.16.1.1'],
                 'after': ['104.16.1.2'], 'ttl': 300}]},
        ])
        self.assertTrue(result)
        record = json.loads(text)
        self.assertEqual(record['host_changes'][0]['host'], '*.cf.ff.cd')
        self.assertEqual(record['host_changes'][1]['changes'][0]['line'], 'Dianxin')

    def test_level_filter_and_manual_stderr_only_do_not_create_files(self):
        result, text = self.emit(level='DEBUG', event='sync_stage', stage='source_fetch')
        self.assertFalse(result)
        self.assertEqual(text, '')
        self.assertFalse(self.directory.exists())
        with patch.dict(os.environ, {'DNS_LOG_DIR': '', 'LOGS_DIRECTORY': ''}):
            result, text = self.emit(result='no_change')
        self.assertTrue(result)
        self.assertEqual(json.loads(text)['result'], 'no_change')
        self.assertFalse(self.directory.exists())

    def test_systemd_directory_and_debug_level_are_supported(self):
        with patch.dict(os.environ, {'DNS_LOG_DIR': '', 'LOGS_DIRECTORY': str(self.directory),
                                    'LOG_LEVEL': 'DEBUG'}):
            result, _ = self.emit(level='DEBUG', event='sync_stage', stage='source_fetch')
        self.assertTrue(result)
        self.assertEqual(self.rows()[0]['level'], 'DEBUG')

    def test_invalid_level_warns_once_and_uses_info(self):
        output = io.StringIO()
        with patch.dict(os.environ, {'LOG_LEVEL': 'INVALID_SECRET'}), redirect_stderr(output):
            first = logs.AppLogger('sync')
            logs.AppLogger('sync')
        self.assertEqual(output.getvalue().count('Invalid logging configuration'), 1)
        self.assertNotIn('INVALID_SECRET', output.getvalue())
        self.assertEqual(first.level, 'INFO')

    def test_invalid_event_names_do_not_emit(self):
        for event in ('token:value', 'line\ninjection', '', 'UPPER_EVENT', 'a' * 65, None):
            with self.subTest(event=event):
                result, text = self.emit(event=event)
                self.assertFalse(result)
                self.assertEqual(text, '')
        self.assertFalse(self.directory.exists())

    def test_large_details_are_bounded_and_summary_remains(self):
        change = {'line': 'Dianxin', 'before': [f'104.16.1.{i}' for i in range(50)],
                  'after': [f'104.16.2.{i}' for i in range(50)], 'ttl': 300}
        with patch.object(logs, 'MAX_RECORD_BYTES', 600):
            result, text = self.emit(changes=[change], result='updated')
        self.assertTrue(result)
        self.assertLessEqual(len(text.encode()), 600)
        record = json.loads(text)
        self.assertTrue(record['details_omitted'])
        self.assertEqual(record['result'], 'updated')
        self.assertNotIn('changes', record)

    def test_private_directory_symlink_supports_systemd_layout(self):
        target = self.root / 'private-logs'
        target.mkdir(mode=0o700)
        self.directory.symlink_to(target, target_is_directory=True)
        result, _ = self.emit()
        self.assertTrue(result)
        self.assertTrue((target / 'sync.log').is_file())

    def test_insecure_directory_degrades_to_journal_without_exposing_path(self):
        self.directory.mkdir(mode=0o700)
        self.directory.chmod(0o755)
        result, text = self.emit()
        self.assertFalse(result)
        self.assertIn('"event":"sync_finished"', text)
        self.assertIn('File logging unavailable', text)
        self.assertNotIn(str(self.directory), text)
        self.assertFalse((self.directory / 'sync.log').exists())

    def test_symlinks_hardlinks_and_fifos_are_refused(self):
        self.directory.mkdir(mode=0o700)
        target = self.root / 'target.txt'
        target.write_text('unchanged')
        target.chmod(0o600)
        log = self.directory / 'sync.log'
        for kind in ('symlink', 'hardlink', 'fifo'):
            with self.subTest(kind=kind):
                if kind == 'symlink':
                    log.symlink_to(target)
                elif kind == 'hardlink':
                    os.link(target, log)
                else:
                    os.mkfifo(log, 0o600)
                result, text = self.emit()
                self.assertFalse(result)
                self.assertEqual(json.loads(text.splitlines()[0])['event'], 'sync_finished')
                self.assertEqual(target.read_text(), 'unchanged')
                log.unlink()

    def test_file_failure_is_nonfatal_and_warns_once(self):
        output = io.StringIO()
        with patch.object(logs, '_append', side_effect=OSError('SENSITIVE_DEVICE_ERROR')), redirect_stderr(output):
            logger = logs.AppLogger('sync')
            self.assertFalse(logger.info('sync_finished', result='no_change'))
            self.assertFalse(logger.error('sync_failed', category='network'))
        self.assertEqual(output.getvalue().count('File logging unavailable'), 1)
        self.assertNotIn('SENSITIVE_DEVICE_ERROR', output.getvalue())
        self.assertEqual(len([line for line in output.getvalue().splitlines() if line.startswith('{')]), 2)

    def test_short_append_preserves_previous_complete_lines(self):
        self.emit(result='no_change')
        before = (self.directory / 'sync.log').read_bytes()
        original = os.write

        def short_write(fd, data):
            return original(fd, data[:17])

        with patch.object(logs.os, 'write', side_effect=short_write):
            result, _ = self.emit(result='updated')
        self.assertFalse(result)
        self.assertEqual((self.directory / 'sync.log').read_bytes(), before)

    def test_rename_rotation_is_followed_without_retaining_old_descriptor(self):
        logger = logs.AppLogger('sync')
        self.emit(logger, result='no_change')
        active = self.directory / 'sync.log'
        rotated = self.directory / 'sync.log.1'
        active.rename(rotated)
        self.emit(logger, result='updated')
        self.assertEqual(json.loads(rotated.read_text())['result'], 'no_change')
        self.assertEqual(json.loads(active.read_text())['result'], 'updated')
        self.assertEqual(stat.S_IMODE(active.stat().st_mode), 0o600)
        self.assertNotEqual(active.stat().st_ino, rotated.stat().st_ino)

    def test_busy_file_lock_falls_back_without_waiting(self):
        self.directory.mkdir(mode=0o700)
        fd = os.open(self.directory / 'sync.log', os.O_WRONLY | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = 'from cf_dns_logging import AppLogger; print(AppLogger("sync").info("sync_finished"))'
        run = subprocess.run([sys.executable, '-c', code], cwd=Path(logs.__file__).parent,
                             env=dict(os.environ), capture_output=True, text=True, timeout=3)
        self.assertEqual(run.returncode, 0)
        self.assertEqual(run.stdout.strip(), 'False')
        self.assertIn('"event":"sync_finished"', run.stderr)

    def test_parallel_writers_produce_complete_noninterleaved_jsonl(self):
        self.directory.mkdir(mode=0o700)
        code = '''
import sys
from cf_dns_logging import AppLogger
logger = AppLogger('notify', 'watchdog', format(int(sys.argv[1]), '032x'))
accepted = 0
for i in range(60):
    accepted += logger.info('telegram_accepted', event_id=format(i, '032x'), result='accepted')
print(accepted)
'''

        def writer(number):
            return subprocess.run([sys.executable, '-c', code, str(number)],
                                  cwd=Path(logs.__file__).parent, env=dict(os.environ),
                                  capture_output=True, text=True, timeout=10)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(writer, range(1, 5)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.rows('notify.log')
        self.assertEqual(len(rows), sum(int(result.stdout.strip()) for result in results))
        self.assertGreater(len(rows), 0)
        identities = {(row['run_id'], row['event_id']) for row in rows}
        self.assertEqual(len(identities), len(rows))
        self.assertTrue(all(row['event'] == 'telegram_accepted' for row in rows))


if __name__ == '__main__':
    unittest.main()
