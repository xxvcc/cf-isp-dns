import unittest
from copy import deepcopy
from ipaddress import ip_network
from unittest.mock import Mock, patch

from cf_isp_dns import Huawei, LINES, validate_source, changes, sync

HOST = 'edge.example.com.'
NOW = 1900000000
DOC = {'Cf': {'update_time': NOW, 'result': {k: ['104.16.1.2', '104.16.1.1'] for k in LINES}}}
NETWORKS = [ip_network('104.16.0.0/13')]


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
        for rows in ([dict(rec, type='CNAME')], [dict(rec, status='DISABLE')], [rec, rec], [dict(rec, weight=0)]):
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


if __name__ == '__main__':
    unittest.main()
