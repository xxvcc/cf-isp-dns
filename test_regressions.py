"""Offline regression tests for mutation safety, recovery and bounded execution."""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

import huaweicloudsdkdns.v2 as sdk

import cf_isp_dns as app


HOST = 'edge.example.com.'
ZONE = '0' * 32


def record(line, addresses=None):
    return {'id': line, 'name': HOST, 'line': line, 'type': 'A', 'status': 'ACTIVE',
            'ttl': 300, 'records': addresses or ['104.16.1.1'], 'weight': 1,
            'description': 'managed example'}


def records():
    return [record(line) for line in app.LINES.values()]


def desired(address='104.16.1.2'):
    return {line: [address] for line in app.LINES.values()}


class Cloud:
    def __init__(self, rows=None):
        self.records = deepcopy(records() if rows is None else rows)
        self.created = []
        self.updated = []

    def read(self):
        return deepcopy(self.records)

    def create(self, item):
        self.created.append(deepcopy(item))
        self.records.append(dict(record(item['line'], item['records']), ttl=item['ttl']))

    def batch(self, items, expected):
        self.updated.append(deepcopy(items))
        for item in items:
            next(row for row in self.records if row['id'] == item['id']).update(
                records=list(item['records']), ttl=item['ttl'])


class SDKRegressionTests(unittest.TestCase):
    def backend(self):
        backend = object.__new__(app.Huawei)
        backend.dns, backend.zone, backend.host = sdk, ZONE, HOST
        backend.client = Mock()
        return backend

    def test_second_read_rejects_concurrent_changes_before_any_write(self):
        def duplicate(rows):
            rows.append(dict(rows[0], id='new-concurrent-record'))

        cases = {
            'backup': lambda rows: rows[0].update(weight=0),
            'health_check': lambda rows: rows[0].update(health_check_id='new-check'),
            'alias': lambda rows: rows[0].update(alias_target={'resource_domain_name': 'other.example.'}),
            'duplicate': duplicate,
            'cname': lambda rows: rows.append(dict(rows[0], id='cname', type='CNAME')),
            'ttl': lambda rows: rows[0].update(ttl=600),
            'weight': lambda rows: rows[0].update(weight=2),
            'description': lambda rows: rows[0].update(description='edited in console'),
            'address': lambda rows: rows[0].update(records=['104.16.1.9']),
            'removed': lambda rows: rows.pop(0),
            'disabled': lambda rows: rows[0].update(status='DISABLE'),
        }
        for label, mutate in cases.items():
            with self.subTest(change=label):
                original = records()
                fresh = deepcopy(original)
                mutate(fresh)
                backend = self.backend()
                backend.read = lambda: deepcopy(fresh)
                plan = app.changes(HOST, 300, desired(), original)
                with self.assertRaises(ValueError):
                    backend.batch(plan, original)
                backend.client.batch_update_record_set_with_line.assert_not_called()

    def test_recheck_covers_lines_that_do_not_need_an_update(self):
        original = records()
        target = {row['line']: list(row['records']) for row in original}
        target[original[0]['line']] = ['104.16.1.2']
        fresh = deepcopy(original)
        fresh.append(dict(fresh[-1], id='duplicate-unchanged-line'))
        backend = self.backend()
        backend.read = lambda: deepcopy(fresh)
        with self.assertRaises(ValueError):
            backend.batch(app.changes(HOST, 300, target, original), original)
        backend.client.batch_update_record_set_with_line.assert_not_called()

    def test_reordered_rows_and_addresses_are_not_concurrent_changes(self):
        original = [record(line, ['104.16.1.1', '104.16.1.2']) for line in app.LINES.values()]
        fresh = list(reversed(deepcopy(original)))
        for row in fresh:
            row['records'].reverse()
        backend = self.backend()
        backend.read = lambda: deepcopy(fresh)
        backend.batch(app.changes(HOST, 600, desired('104.16.1.3'), original), original)
        request = backend.client.batch_update_record_set_with_line.call_args.args[0]
        self.assertEqual(len(request.body.recordsets), 4)
        for row in request.body.recordsets:
            self.assertEqual((row.ttl, row.records, row.weight, row.description),
                             (600, ['104.16.1.3'], 1, 'managed example'))

    def test_exact_query_and_incomplete_results_fail_closed(self):
        backend = self.backend()
        rows = [sdk.ShowRecordSetByZoneResp(**row) for row in records()]
        backend.client.show_record_set_by_zone.return_value = sdk.ShowRecordSetByZoneResponse(
            recordsets=rows, metadata=sdk.Metadata(total_count=len(rows)))
        self.assertEqual(len(backend.read()), 4)
        request = backend.client.show_record_set_by_zone.call_args.args[0]
        self.assertEqual((request.zone_id, request.name, request.search_mode), (ZONE, HOST, 'equal'))
        backend.client.show_record_set_by_zone.return_value.metadata.total_count = 504
        with self.assertRaises(ValueError):
            backend.read()

    def test_create_passes_nondefault_ttl(self):
        backend = self.backend()
        item = app.changes(HOST, 900, desired(), [])[0]
        backend.create(item)
        body = backend.client.create_record_set_with_line.call_args.args[0].body
        self.assertEqual((body.ttl, body.records, body.status), (900, item['records'], 'ENABLE'))


class RecoveryRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cf-dns-test-')
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / 'state'
        self.state.mkdir(mode=0o700)
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)

    def run_main(self, cloud, address='104.16.1.2', mode='apply'):
        doc = {'Cf': {'update_time': int(time.time()),
                      'result': {line: [address] for line in app.LINES}}}
        env = {'DNS_STATE_DIR': str(self.state), 'DNS_HOST': HOST, 'DNS_ZONE_ID': ZONE}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(sys, 'argv', ['cf_isp_dns.py', mode]), \
                patch.object(app, 'fetch', side_effect=[json.dumps(doc), '104.16.0.0/13\n']), \
                patch.object(app, 'Huawei', return_value=cloud), redirect_stdout(io.StringIO()):
            return app.main()

    def snapshots(self):
        return list(self.state.glob('before-*.json')) + list(self.state.glob('confirmed-before-*.json'))

    def test_failed_write_preserves_last_success_and_attempt_preimage(self):
        cloud = Cloud()
        self.run_main(cloud)
        last = self.state / 'last-before.json'
        previous = last.read_bytes()
        self.assertEqual(json.loads(previous)['records'][0]['records'], ['104.16.1.1'])
        self.assertEqual(len(self.snapshots()), 1)
        with patch.object(cloud, 'batch', side_effect=RuntimeError('API rejected before writing')):
            with self.assertRaises(RuntimeError):
                self.run_main(cloud, '104.16.1.3')
        self.assertEqual(last.read_bytes(), previous)
        self.assertEqual(cloud.records[0]['records'], ['104.16.1.2'])
        self.assertEqual(len(self.snapshots()), 2)
        saved = [json.loads(path.read_text())['records'][0]['records'] for path in self.snapshots()]
        self.assertCountEqual(saved, [['104.16.1.1'], ['104.16.1.2']])
        for path in [last, *self.snapshots()]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_preimage_is_saved_before_first_write_and_noop_saves_nothing(self):
        cloud = Cloud()
        batch = cloud.batch

        def guarded_batch(items, expected):
            snapshots = self.snapshots()
            self.assertEqual(len(snapshots), 1)
            self.assertEqual(json.loads(snapshots[0].read_text())['records'], cloud.records)
            self.assertFalse((self.state / 'last-before.json').exists())
            batch(items, expected)

        with patch.object(cloud, 'batch', side_effect=guarded_batch):
            self.run_main(cloud)
        previous = (self.state / 'last-before.json').read_bytes()
        self.run_main(cloud)
        self.assertEqual(len(self.snapshots()), 1)
        self.assertEqual((self.state / 'last-before.json').read_bytes(), previous)

    def test_partial_bootstrap_preserves_attempt_and_prior_success(self):
        last = self.state / 'last-before.json'
        last.write_text('{"previous": "successful operation"}')
        previous = last.read_bytes()
        cloud = Cloud([])
        create = cloud.create

        def partial_create(item):
            if cloud.created:
                raise RuntimeError('second create rejected')
            self.assertEqual(json.loads(self.snapshots()[0].read_text())['records'], [])
            create(item)

        with patch.object(cloud, 'create', side_effect=partial_create):
            with self.assertRaises(RuntimeError):
                self.run_main(cloud, mode='bootstrap')
        self.assertEqual(len(cloud.records), 1)
        self.assertEqual(last.read_bytes(), previous)
        self.assertEqual(len(self.snapshots()), 1)

    def test_unconfirmed_write_keeps_attempt_without_promoting(self):
        cloud = Cloud()
        self.run_main(cloud)
        last = self.state / 'last-before.json'
        previous = last.read_bytes()
        with patch.object(cloud, 'batch'), patch.object(app.time, 'sleep'):
            with self.assertRaises(RuntimeError):
                self.run_main(cloud, '104.16.1.3')
        self.assertEqual(last.read_bytes(), previous)
        self.assertEqual(len(self.snapshots()), 2)

    def test_snapshot_fsync_failure_prevents_cloud_mutation(self):
        cloud = Cloud()
        with patch.object(app.os, 'fsync', side_effect=OSError('disk error')):
            with self.assertRaises(OSError):
                self.run_main(cloud)
        self.assertEqual(cloud.updated, [])
        self.assertEqual(cloud.created, [])
        self.assertFalse((self.state / 'last-before.json').exists())

    def test_snapshot_symlinks_cannot_overwrite_their_target(self):
        victim = Path(self.temp.name) / 'unrelated-file'
        victim.write_text('must remain unchanged')
        victim.chmod(0o600)
        (self.state / 'last-before.tmp').symlink_to(victim)
        last = self.state / 'last-before.json'
        last.symlink_to(victim)
        cloud = Cloud()
        with self.assertRaises(ValueError):
            self.run_main(cloud)
        self.assertEqual(victim.read_text(), 'must remain unchanged')
        self.assertTrue(last.is_symlink())
        self.assertEqual(cloud.updated, [])

    def test_success_history_is_bounded_but_unresolved_attempts_survive(self):
        cloud = Cloud()
        legacy = self.state / ('before-1-' + 'a' * 32 + '.json')
        legacy.write_text('{"legacy": "preserve until reviewed"}')
        with patch.object(app, 'SNAPSHOT_KEEP', 2):
            for number in range(2, 6):
                self.run_main(cloud, f'104.16.1.{number}')
        self.assertEqual(len(list(self.state.glob('confirmed-before-*.json'))), 2)
        self.assertEqual(legacy.read_text(), '{"legacy": "preserve until reviewed"}')
        last = json.loads((self.state / 'last-before.json').read_text())
        self.assertEqual(last['records'][0]['records'], ['104.16.1.4'])
        history = [json.loads(path.read_text())['records'][0]['records']
                   for path in self.state.glob('confirmed-before-*.json')]
        self.assertCountEqual(history, [['104.16.1.3'], ['104.16.1.4']])

    def test_snapshot_quota_blocks_cloud_write_and_preserves_recovery(self):
        cloud = Cloud()
        self.run_main(cloud)
        previous = {path.name: path.read_bytes() for path in self.snapshots()}
        last = (self.state / 'last-before.json').read_bytes()
        for limit, value in [('SNAPSHOT_MAX_FILES', 3), ('SNAPSHOT_MAX_BYTES', 1)]:
            with self.subTest(limit=limit), patch.object(app, limit, value):
                cloud.updated.clear()
                with self.assertRaisesRegex(ValueError, 'archive'):
                    self.run_main(cloud, '104.16.1.3')
                self.assertEqual(cloud.updated, [])
                self.assertEqual(cloud.created, [])
                self.assertEqual((self.state / 'last-before.json').read_bytes(), last)
                self.assertEqual({path.name: path.read_bytes() for path in self.snapshots()}, previous)

    def test_confirm_rename_failure_keeps_attempt_and_latest_recovery(self):
        cloud = Cloud()
        with patch.object(app.os, 'rename', side_effect=OSError('rename failed')):
            with self.assertRaises(OSError):
                self.run_main(cloud)
        self.assertEqual(cloud.records[0]['records'], ['104.16.1.2'])
        attempt = list(self.state.glob('before-*.json'))
        self.assertEqual(len(attempt), 1)
        self.assertEqual(attempt[0].read_bytes(), (self.state / 'last-before.json').read_bytes())
        self.assertEqual(list(self.state.glob('confirmed-before-*.json')), [])

    def test_history_cleanup_failure_preserves_latest_recovery(self):
        cloud = Cloud()
        self.run_main(cloud)
        original_unlink = app.os.unlink

        def fail_cleanup(name, **kwargs):
            if str(name).startswith('confirmed-before-'):
                raise OSError('cleanup failed')
            return original_unlink(name, **kwargs)

        with patch.object(app, 'SNAPSHOT_KEEP', 1), patch.object(app.os, 'unlink', side_effect=fail_cleanup):
            with self.assertRaises(OSError):
                self.run_main(cloud, '104.16.1.3')
        self.assertEqual(cloud.records[0]['records'], ['104.16.1.3'])
        last = (self.state / 'last-before.json').read_bytes()
        self.assertEqual(json.loads(last)['records'][0]['records'], ['104.16.1.2'])
        self.assertTrue(any(path.read_bytes() == last for path in self.snapshots()))

    def test_snapshot_fifo_and_hardlink_are_rejected_before_write(self):
        path = self.state / ('confirmed-before-1-' + 'b' * 32 + '.json')
        victim = Path(self.temp.name) / 'unrelated-file'
        victim.write_text('untouched')
        for kind in ['fifo', 'hardlink']:
            with self.subTest(kind=kind):
                if kind == 'fifo':
                    os.mkfifo(path, mode=0o600)
                else:
                    os.link(victim, path)
                cloud = Cloud()
                with self.assertRaises(ValueError):
                    self.run_main(cloud)
                self.assertEqual(cloud.updated, [])
                self.assertEqual(victim.read_text(), 'untouched')
                path.unlink()

    def test_default_state_path_shares_lock_with_explicit_service_path(self):
        self.assertEqual(app.DEFAULT_STATE_DIR, '/var/lib/cf-isp-dns')
        with patch.dict(os.environ, {}, clear=True), patch.object(app, 'DEFAULT_STATE_DIR', str(self.state)):
            with app.locked_state():
                with patch.dict(os.environ, {'DNS_STATE_DIR': str(self.state)}):
                    with self.assertRaises(BlockingIOError):
                        with app.locked_state():
                            self.fail('default and explicit state paths used different locks')

    def test_blank_or_relative_state_path_is_rejected_before_filesystem_access(self):
        for value in ['', '  ', '.state', 'relative/state']:
            with self.subTest(value=value), patch.dict(os.environ, {'DNS_STATE_DIR': value}), \
                    patch.object(Path, 'mkdir') as mkdir:
                with self.assertRaisesRegex(ValueError, 'absolute path'):
                    with app.locked_state():
                        self.fail('unsafe state path accepted')
                mkdir.assert_not_called()

    def test_lock_symlink_is_refused_without_touching_target(self):
        victim = Path(self.temp.name) / 'unrelated-file'
        victim.write_text('untouched')
        (self.state / 'sync.lock').symlink_to(victim)
        cloud = Cloud()
        with self.assertRaises((OSError, ValueError)):
            self.run_main(cloud)
        self.assertEqual(victim.read_text(), 'untouched')
        self.assertEqual(cloud.updated, [])

    def test_lock_hardlink_is_refused(self):
        victim = Path(self.temp.name) / 'unrelated-file'
        victim.write_text('untouched')
        victim.chmod(0o600)
        os.link(victim, self.state / 'sync.lock')
        with self.assertRaises(ValueError):
            self.run_main(Cloud())
        self.assertEqual(victim.read_text(), 'untouched')

    def test_same_state_directory_excludes_a_second_writer(self):
        with patch.dict(os.environ, {'DNS_STATE_DIR': str(self.state)}):
            with app.locked_state():
                with self.assertRaises((BlockingIOError, ValueError)):
                    with app.locked_state():
                        self.fail('a second writer acquired the same lock')

    def test_fifo_lock_is_refused_without_hanging(self):
        os.mkfifo(self.state / 'sync.lock', 0o600)
        code = (
            'import cf_isp_dns as app\n'
            'try:\n'
            '    with app.locked_state():\n'
            '        raise AssertionError("FIFO accepted")\n'
            'except (OSError, ValueError):\n'
            '    pass\n'
        )
        result = subprocess.run([sys.executable, '-B', '-c', code],
                                cwd=Path(app.__file__).parent,
                                env={**os.environ, 'DNS_STATE_DIR': str(self.state)},
                                capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_namespaced_last_snapshots_count_toward_shared_quota(self):
        (self.state / 'last-before-0123456789abcdef.json').write_text('{}')
        (self.state / 'last-before-fedcba9876543210.json').write_text('{}')
        fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            journal = app.SnapshotJournal(fd, ZONE, HOST, '0123456789abcdef')
            self.assertEqual({name for name, _ in journal._snapshots()}, {
                'last-before-0123456789abcdef.json', 'last-before-fedcba9876543210.json'})
        finally:
            os.close(fd)


class BootstrapRaceTests(unittest.TestCase):
    def test_created_elsewhere_since_plan_is_rejected_before_create(self):
        for conflict in ['matching_line', 'cname', 'inactive', 'duplicate']:
            with self.subTest(conflict=conflict):
                cloud = Cloud([])
                reads = 0

                def racing_read():
                    nonlocal reads
                    reads += 1
                    if reads == 2:
                        row = record('default_view')
                        if conflict == 'cname':
                            row.update(type='CNAME', records=['other.example.com.'])
                        elif conflict == 'inactive':
                            row.update(line='Dianxin', status='DISABLE')
                        cloud.records.append(row)
                        if conflict == 'duplicate':
                            cloud.records.append(dict(row, id='duplicate'))
                    return deepcopy(cloud.records)

                cloud.read = racing_read
                with self.assertRaises(ValueError):
                    app.sync(cloud, HOST, 300, desired(), 'bootstrap')
                self.assertEqual(cloud.created, [])
                self.assertEqual(cloud.updated, [])

    def test_rechecks_before_each_create(self):
        cloud = Cloud([])
        create = cloud.create

        def racing_create(item):
            create(item)
            if len(cloud.created) == 1:
                cloud.records.append(record('Dianxin'))

        cloud.create = racing_create
        with self.assertRaisesRegex(ValueError, 'appeared'):
            app.sync(cloud, HOST, 300, desired(), 'bootstrap')
        self.assertEqual(len(cloud.created), 1)
        self.assertEqual(len(cloud.records), 2)

    def test_pending_previous_create_stops_further_writes_until_retry(self):
        cloud = Cloud([])
        create = cloud.create

        def pending_create(item):
            create(item)
            cloud.records[-1]['status'] = 'PENDING_CREATE'

        cloud.create = pending_create
        with self.assertRaises(ValueError):
            app.sync(cloud, HOST, 300, desired(), 'bootstrap')
        self.assertEqual(len(cloud.created), 1)
        cloud.records[-1]['status'] = 'ACTIVE'
        cloud.create = create
        app.sync(cloud, HOST, 300, desired(), 'bootstrap')
        self.assertEqual(len(cloud.records), 4)


class NetworkRegressionTests(unittest.TestCase):
    def test_source_parsing_failures_are_not_reported_as_network(self):
        trace = app.RunTrace(Mock())
        trace.phase('source_parse')
        self.assertEqual(app.categorize_failure(json.JSONDecodeError('bad', '{', 1), trace),
                         'source_invalid')
        trace.phase('ranges_parse')
        self.assertEqual(app.categorize_failure(ValueError('bad range'), trace),
                         'source_invalid')

    def test_redirects_cannot_downgrade_https(self):
        handler = app.HTTPSOnlyRedirectHandler()
        request = Request('https://example.com/list.json')
        for url in ['http://example.com/list.json', 'ftp://example.com/list.json',
                    'https://other.example.com/list.json', 'https://example.com:444/list.json']:
            with self.subTest(url=url), self.assertRaises((HTTPError, ValueError)):
                handler.redirect_request(request, None, 302, 'redirect', {}, url)
        redirected = handler.redirect_request(request, None, 302, 'redirect', {},
                                              'https://example.com/list.json?next=1')
        self.assertEqual(redirected.full_url, 'https://example.com/list.json?next=1')

    def test_fetch_rejects_plain_http_before_network_access(self):
        with patch.object(app, 'build_opener') as opener:
            with self.assertRaises(ValueError):
                app.fetch('http://example.com/list.json')
        opener.assert_not_called()

    def test_fetch_rejects_userinfo_before_network_access(self):
        with patch.object(app, 'build_opener') as opener:
            with self.assertRaises(ValueError):
                app.fetch('https://user:secret@example.com/list.json')
        opener.assert_not_called()

    def test_fetch_enforces_size_limit(self):
        for size in [131072, 131073]:
            with self.subTest(size=size):
                response = io.BytesIO(b'x' * size)
                response.geturl = lambda: 'https://example.com/list.json'
                opener = Mock()
                opener.open.return_value = response
                with patch.object(app, 'build_opener', return_value=opener):
                    if size == 131072:
                        self.assertEqual(len(app.fetch('https://example.com/list.json')), size)
                    else:
                        with self.assertRaises(ValueError):
                            app.fetch('https://example.com/list.json')

    def test_fetch_rejects_non_utf8_response_as_source_invalid(self):
        response = io.BytesIO(b'\xff')
        response.geturl = lambda: 'https://example.com/list.json'
        opener = Mock()
        opener.open.return_value = response
        with patch.object(app, 'build_opener', return_value=opener), \
                self.assertRaises(app.SyncFailure) as caught:
            app.fetch('https://example.com/list.json')
        self.assertEqual(caught.exception.category, 'source_invalid')

    def test_fetch_rejects_unexpected_plain_http_final_response(self):
        for final_url in ('http://example.com/list.json', 'https://other.example.com/list.json'):
            with self.subTest(final_url=final_url):
                response = io.BytesIO(b'{}')
                response.geturl = lambda final_url=final_url: final_url
                opener = Mock()
                opener.open.return_value = response
                with patch.object(app, 'build_opener', return_value=opener):
                    with self.assertRaises(ValueError):
                        app.fetch('https://example.com/list.json')

    def test_deadline_interrupts_and_restores_previous_alarm(self):
        code = (
            'import signal, time\n'
            'import cf_isp_dns as app\n'
            'def previous(signum, frame):\n'
            '    raise AssertionError("previous alarm unexpectedly fired")\n'
            'signal.signal(signal.SIGALRM, previous)\n'
            'signal.setitimer(signal.ITIMER_REAL, 2)\n'
            'try:\n'
            '    with app.deadline(0.05):\n'
            '        try:\n'
            '            time.sleep(1)\n'
            '        except Exception:\n'
            '            raise AssertionError("ordinary SDK exception handling caught the deadline")\n'
            'except app.DeadlineExceeded:\n'
            '    pass\n'
            'else:\n'
            '    raise AssertionError("deadline did not interrupt")\n'
            'assert signal.getsignal(signal.SIGALRM) is previous\n'
            'remaining, interval = signal.getitimer(signal.ITIMER_REAL)\n'
            'signal.setitimer(signal.ITIMER_REAL, 0)\n'
            'assert 0 < remaining <= 2 and interval == 0, (remaining, interval)\n'
        )
        result = subprocess.run([sys.executable, '-B', '-c', code],
                                cwd=Path(app.__file__).parent,
                                capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
