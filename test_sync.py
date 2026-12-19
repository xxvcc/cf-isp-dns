import unittest
from copy import deepcopy
from ipaddress import ip_network
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cf_isp_dns as app
from cf_isp_dns import Huawei, LINES, validate_source, changes, sync, target_host, configured_hosts

HOST = 'edge.example.com.'
NOW = 1900000000
DOC = {'Cf': {'update_time': NOW, 'result': {k: ['104.16.1.2', '104.16.1.1'] for k in LINES}}}
NETWORKS = [ip_network('104.16.0.0/13')]
CFHUB_DOC = {
    'updated_at': NOW,
    'quorum': 2,
    'pools': [
        {'isp': isp, 'family': 4, 'published': True,
         'ips': [{'ip': address} for address in ('104.16.1.2', '104.16.1.1')]}
        for isp in ('national', 'chinanet', 'unicom', 'cmcc')
    ]
}


def source():
    return validate_source(DOC, NETWORKS, NOW)


def record(line, values):
    return {'name': HOST, 'type': 'A', 'line': line, 'status': 'ACTIVE', 'records': values,
            'ttl': 300, 'id': line, 'weight': 1}


class FakeCloud:
    def __init__(self, records=()):
        self.records = list(records)
        self.created = []
        self.updated = []

    def read(self):
        return deepcopy(self.records)

    def create(self, item):
        self.created.append(item)
        self.records.append(dict(record(item['line'], item['records']), ttl=item['ttl']))

    def batch(self, items, expected):
        self.updated.append(items)
        for item in items:
            next(r for r in self.records if r['id'] == item['id']).update(records=item['records'], ttl=item['ttl'])


class SyncTests(unittest.TestCase):
    def test_target_host_accepts_single_leftmost_wildcard(self):
        self.assertEqual(target_host('*.CF.FF.CD.'), '*.cf.ff.cd.')
        for invalid in ('*foo.cf.ff.cd', 'cf.*.ff.cd', '*.*.cf.ff.cd', '*.cf', '*'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                target_host(invalid)

    def test_configured_hosts_supports_an_exact_cname_anchor(self):
        with patch.dict('os.environ', {'DNS_HOST': '*.cf.ff.cd', 'DNS_ALIAS_HOST': 'cf.ff.cd'}, clear=True):
            self.assertEqual(configured_hosts(), ['*.cf.ff.cd.', 'cf.ff.cd.'])
        with patch.dict('os.environ', {'DNS_HOST': '*.cf.ff.cd'}, clear=True):
            with self.assertRaises(ValueError):
                configured_hosts()

    def test_client_construction_failure_is_bound_to_the_failing_host(self):
        trace = app.RunTrace(Mock(), Mock())
        with tempfile.TemporaryDirectory(prefix='cf-dns-client-host-') as directory, \
                patch.dict(os.environ, {'DNS_HOST': '*.cf.ff.cd', 'DNS_ALIAS_HOST': 'cf.ff.cd',
                                        'DNS_ZONE_ID': '0' * 32, 'DNS_STATE_DIR': directory}, clear=True), \
                patch.object(app, 'Huawei', side_effect=[object(), ValueError('client failure')]), \
                patch.object(app, 'fetch', side_effect=[json.dumps({**DOC, 'Cf': {**DOC['Cf'],
                                                                                     'update_time': int(time.time())}}),
                                                         '104.16.0.0/13\n']):
            with self.assertRaises(ValueError):
                app._execute('apply', trace)
        self.assertEqual(trace.host, 'cf.ff.cd.')
        self.assertEqual(trace.stage, 'cloud_client')
        with patch.dict('os.environ', {'DNS_HOST': '*.cf.ff.cd', 'DNS_ALIAS_HOST': 'unrelated.example.com'}, clear=True):
            with self.assertRaises(ValueError):
                configured_hosts()
        with patch.dict('os.environ', {'DNS_HOST': '*.cf.ff.cd', 'DNS_ALIAS_HOST': '*.anchor.cf.ff.cd'}, clear=True):
            with self.assertRaises(ValueError):
                configured_hosts()

    def test_cfhub_published_ipv4_pools_map_to_huawei_lines(self):
        self.assertEqual(validate_source(CFHUB_DOC, NETWORKS, NOW),
                         {line: ['104.16.1.1', '104.16.1.2'] for line in LINES.values()})

    def test_cfhub_requires_all_published_ipv4_pools(self):
        for change in ({'published': False}, {'isp': 'cmcc'}):
            doc = deepcopy(CFHUB_DOC)
            if 'isp' in change:
                doc['pools'] = [pool for pool in doc['pools'] if pool['isp'] != change['isp']]
            else:
                next(pool for pool in doc['pools'] if pool['isp'] == 'cmcc').update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_source(doc, NETWORKS, NOW)

    def test_invalid_snapshot(self):
        for bad in ([], ['127.0.0.1'], ['8.8.8.8'], ['::1']):
            doc = deepcopy(DOC)
            doc['Cf']['result']['liantong'] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_source(doc, NETWORKS, NOW)
        with self.assertRaises(ValueError):
            validate_source(DOC, NETWORKS, NOW + 86400)

    def test_reordered_values_are_noop(self):
        plan = source()
        self.assertEqual(changes(HOST, 300, plan, [record(k, list(reversed(v))) for k, v in plan.items()]), [])

    def test_refuses_conflict(self):
        rec = record('Dianxin', ['104.16.1.1'])
        for rows in ([dict(rec, type='CNAME')], [dict(rec, status='DISABLE')], [rec, rec],
                     [dict(rec, weight=0)], [dict(rec, weight=2)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                changes(HOST, 300, source(), rows)

    def test_preview_bootstrap_and_second_run(self):
        backend = FakeCloud()
        self.assertEqual(len(sync(backend, HOST, 300, source(), 'plan')), 4)
        self.assertFalse(backend.created)
        with self.assertRaises(ValueError):
            sync(backend, HOST, 300, source(), 'apply')
        self.assertEqual(len(sync(backend, HOST, 300, source(), 'bootstrap')), 4)
        self.assertEqual(sync(backend, HOST, 300, source(), 'apply'), [])

    def test_batch_only_changed_lines(self):
        backend = FakeCloud([record(k, v) for k, v in source().items()])
        backend.records[0]['records'] = ['104.16.1.17']
        sync(backend, HOST, 300, source(), 'apply')
        self.assertEqual(len(backend.updated), 1)
        self.assertEqual(len(backend.updated[0]), 1)

    def test_write_receipt_without_matching_readback_fails(self):
        backend = FakeCloud()
        backend.create = Mock()
        with patch('cf_isp_dns.time.sleep'), self.assertRaises(RuntimeError):
            sync(backend, HOST, 300, source(), 'bootstrap')

    def test_sdk_write_requests(self):
        import huaweicloudsdkdns.v2 as sdk
        backend = object.__new__(Huawei)
        backend.dns, backend.zone, backend.host = sdk, 'test-zone', HOST
        backend.client = Mock()
        before = record('Dianxin', ['104.16.1.10'])
        backend.read = lambda: [before]
        plan = changes(HOST, 600, source(), [before])
        creating = next(item for item in plan if item['line'] == 'default_view')
        backend.create(creating)
        create = backend.client.create_record_set_with_line.call_args.args[0]
        self.assertEqual((create.zone_id, create.body.name, create.body.line, create.body.records, create.body.ttl),
                         ('test-zone', HOST, 'default_view', creating['records'], 600))
        changing = next(item for item in plan if item['line'] == 'Dianxin')
        backend.batch([changing], [before])
        edit = backend.client.batch_update_record_set_with_line.call_args.args[0].body.recordsets[0]
        self.assertEqual((edit.id, edit.ttl, edit.records, edit.weight), ('Dianxin', 600, changing['records'], 1))

    def test_apply_preflight_rejects_second_host_before_first_write(self):
        class Backend(FakeCloud):
            pass

        first, second = Backend([record(k, v) for k, v in source().items()]), Backend([])
        with tempfile.TemporaryDirectory(prefix='cf-dns-preflight-') as directory, \
                patch.dict(os.environ, {'DNS_HOST': '*.cf.ff.cd', 'DNS_ALIAS_HOST': 'cf.ff.cd',
                                        'DNS_ZONE_ID': '0' * 32, 'DNS_STATE_DIR': directory}, clear=True), \
                patch.object(app, 'Huawei', side_effect=[first, second]), \
                patch.object(app, 'fetch', side_effect=[json.dumps({**DOC, 'Cf': {**DOC['Cf'],
                                                                                     'update_time': int(time.time())}}),
                                                         '104.16.0.0/13\n']):
            reporter = Mock()
            trace = app.RunTrace(reporter, Mock())
            with self.assertRaises(ValueError):
                app._execute('apply', trace)
        self.assertFalse(first.updated)
        self.assertFalse(first.created)

    def test_preflight_checks_snapshot_health_for_no_change_hosts(self):
        """A no-change alias must not defer its storage failure until after writes."""
        first = FakeCloud([dict(record(k, v), name='*.cf.ff.cd.') for k, v in source().items()])
        second = FakeCloud([dict(record(k, v), name='cf.ff.cd.') for k, v in source().items()])
        with tempfile.TemporaryDirectory(prefix='cf-dns-preflight-storage-') as directory, \
                patch.dict(os.environ, {'DNS_HOST': '*.cf.ff.cd', 'DNS_ALIAS_HOST': 'cf.ff.cd',
                                        'DNS_ZONE_ID': '0' * 32, 'DNS_STATE_DIR': directory}, clear=True), \
                patch.object(app, 'Huawei', side_effect=[first, second]), \
                patch.object(app, 'fetch', side_effect=[json.dumps({**DOC, 'Cf': {**DOC['Cf'],
                                                                                     'update_time': int(time.time())}}),
                                                         '104.16.0.0/13\n']):

            def fail_on_second_host(journal, current):
                if journal.host == 'cf.ff.cd.':
                    raise OSError('snapshot storage unavailable')

            with patch.object(app.SnapshotJournal, 'check_health', new=fail_on_second_host), \
                    self.assertRaises(OSError):
                app._execute('apply', app.RunTrace(Mock(), Mock()))
        self.assertFalse(first.updated)
        self.assertFalse(first.created)

    def test_snapshot_capacity_reserves_all_planned_hosts(self):
        journal = app.SnapshotJournal(-1, '0' * 32, HOST)
        fake_snapshots = [('confirmed-before-x.json', SimpleNamespace(st_size=1))] * 1023
        with patch.object(journal, '_snapshots', return_value=fake_snapshots), \
                self.assertRaises(ValueError):
            journal.check_capacity(['{}', '{}'])

    def test_preflight_failure_attributes_notification_to_failing_host(self):
        class TraceReporter:
            def __init__(self):
                self.host = '*.cf.ff.cd'
                self.run_id = 'a' * 32
                self.started, self.failed, self.succeeded = [], [], []

            def set_host(self, host):
                if host == self.host:
                    return False
                self.host = host
                self.run_id = 'b' * 32
                return True

            def start(self):
                self.started.append(self.host)

            def phase(self, stage, lines=()):
                pass

            def failure(self, category):
                self.failed.append((self.host, category))

            def success(self, checked=None):
                self.succeeded.append(self.host)

        first = FakeCloud([dict(record(k, v), name='*.cf.ff.cd.') for k, v in source().items()])
        second = FakeCloud([])
        reporter = TraceReporter()
        with tempfile.TemporaryDirectory(prefix='cf-dns-preflight-alert-') as directory, \
                patch.dict(os.environ, {'DNS_HOST': '*.cf.ff.cd', 'DNS_ALIAS_HOST': 'cf.ff.cd',
                                        'DNS_ZONE_ID': '0' * 32, 'DNS_STATE_DIR': directory}, clear=True), \
                patch.object(app, 'Huawei', side_effect=[first, second]), \
                patch.object(app, 'fetch', side_effect=[json.dumps({**DOC, 'Cf': {**DOC['Cf'],
                                                                                     'update_time': int(time.time())}}),
                                                         '104.16.0.0/13\n']):
            trace = app.RunTrace(reporter, Mock())
            with self.assertRaises(ValueError) as caught:
                app._execute('apply', trace)
            trace._notify_host()
            reporter.failure(app.categorize_failure(caught.exception, trace))
        self.assertEqual(reporter.failed, [('cf.ff.cd.', 'records')])
        self.assertEqual(reporter.succeeded, [])


if __name__ == '__main__':
    unittest.main()
