"""Synchronize a single Huawei Cloud DNS hostname from a per-ISP IPv4 feed."""
import argparse
from contextlib import contextmanager
import fcntl
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.request import Request, urlopen

LINES = {'default': 'default_view', 'dianxin': 'Dianxin', 'liantong': 'Liantong', 'yidong': 'Yidong'}
SOURCE = 'https://raw.githubusercontent.com/xingpingcn/enhanced-FaaS-in-China/main/Cf.json'
RANGES = 'https://www.cloudflare.com/ips-v4/'


def fetch(url):
    with urlopen(Request(url, headers={'User-Agent': 'cf-isp-dns/0.1'}), timeout=15) as response:
        raw = response.read(131073)
    if len(raw) > 131072:
        raise ValueError('Oversized upstream response')
    return raw.decode('utf-8')


def validate_source(doc, networks, now):
    snapshot = doc['Cf']
    stamp = snapshot['update_time']
    if type(stamp) is not int or not -300 <= now - stamp <= 10800:
        raise ValueError('Feed timestamp is stale or outside clock tolerance')
    desired = {}
    for key, line in LINES.items():
        values = snapshot['result'][key]
        if not isinstance(values, list) or not 1 <= len(values) <= 50:
            raise ValueError(f'{key}: expected 1–50 addresses')
        if not all(isinstance(v, str) for v in values):
            raise ValueError(f'{key}: invalid address type')
        addresses = {IPv4Address(v) for v in values}
        if not all(any(address in net for net in networks) for address in addresses):
            raise ValueError(f'{key}: address outside the published Cloudflare IPv4 ranges')
        desired[line] = [str(a) for a in sorted(addresses)]
    return desired


def target_host(value):
    name = value.lower().rstrip('.')
    labels = name.split('.')
    if len(labels) < 2 or len(name) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', s) for s in labels):
        raise ValueError('DNS_HOST must be a fully qualified hostname')
    return name + '.'


def changes(host, ttl, desired, current):
    lines = {}
    for row in current:
        if row['name'].lower() != host:
            continue
        if row['type'] == 'CNAME':
            raise ValueError(f'{host} already has a CNAME')
        line = row['line']
        if row['type'] != 'A' or line not in desired:
            continue
        if line in lines or row['status'] != 'ACTIVE' or row.get('weight') == 0 or row.get('alias_target') or row.get('health_check_id'):
            raise ValueError(f'{line}: multiple, inactive or special records require review')
        lines[line] = row
    result = []
    for line, values in desired.items():
        row = lines.get(line)
        if row is None or row['ttl'] != ttl or set(row['records']) != set(values):
            result.append({'id': row['id'] if row else None, 'name': host, 'line': line,
                           'before': row['records'] if row else [], 'ttl': ttl, 'records': values})
    return result


class Huawei:
    def __init__(self, zone, host):
        from huaweicloudsdkcore.auth.credentials import BasicCredentials
        from huaweicloudsdkcore.http.http_config import HttpConfig
        import huaweicloudsdkdns.v2 as dns
        from huaweicloudsdkdns.v2.region.dns_region import DnsRegion
        self.dns = dns
        self.zone = zone
        self.host = host
        region = DnsRegion.value_of(os.environ['HUAWEICLOUD_REGION'])
        auth = BasicCredentials(os.environ['HUAWEICLOUD_ACCESS_KEY'], os.environ['HUAWEICLOUD_SECRET_KEY'], os.environ.get('HUAWEICLOUD_PROJECT_ID'))
        config = HttpConfig.get_default_config()
        config.timeout = (5, 20)
        self.client = dns.DnsClient.new_builder().with_credentials(auth).with_region(region).with_http_config(config).build()

    def read(self):
        request = self.dns.ShowRecordSetByZoneRequest(zone_id=self.zone, name=self.host, limit=500)
        page = self.client.show_record_set_by_zone(request)
        if page.metadata is None or len(page.recordsets) != page.metadata.total_count:
            raise ValueError('Incomplete Huawei Cloud record list')
        return [r.to_dict() for r in page.recordsets if r.name.lower() == self.host]

    def create(self, item):
        body = self.dns.CreateRecordSetWithLineRequestBody(name=self.host, type='A', line=item['line'],
                                                         ttl=item['ttl'], records=item['records'], status='ENABLE', weight=1)
        self.client.create_record_set_with_line(self.dns.CreateRecordSetWithLineRequest(zone_id=self.zone, body=body))

    def batch(self, items):
        # Preserve existing per-record settings while updating only the managed values.
        rows = {r['id']: r for r in self.read()}
        updates = []
        for item in items:
            row = rows[item['id']]
            if row['line'] != item['line'] or row['type'] != 'A' or row['status'] != 'ACTIVE' or set(row['records']) != set(item['before']):
                raise ValueError('Record changed since planning; rerun')
            updates.append(self.dns.BatchUpdateRecordSet(id=row['id'], ttl=item['ttl'], records=item['records'],
                                                         weight=row.get('weight'), description=row.get('description')))
        body = self.dns.BatchUpdateRecordSetWithLineRequestBody(recordsets=updates)
        self.client.batch_update_record_set_with_line(self.dns.BatchUpdateRecordSetWithLineRequest(zone_id=self.zone, body=body))


def sync(backend, host, ttl, desired, mode, save=None):
    current = backend.read()
    plan = changes(host, ttl, desired, current)
    if mode == 'plan' or not plan:
        return plan
    missing = [row for row in plan if row['id'] is None]
    if missing and mode != 'bootstrap':
        raise ValueError('Missing record sets: run plan, then bootstrap once')
    if save:
        save(current)
    for item in missing:
        backend.create(item)
    existing = [item for item in plan if item['id'] is not None]
    if existing:
        backend.batch(existing)
    for attempt in range(10):
        rows = backend.read()
        managed = [r for r in rows if r['type'] == 'A' and r['line'] in desired]
        if all(r['status'] == 'ACTIVE' for r in managed) and not changes(host, ttl, desired, rows):
            return plan
        if attempt < 9:
            time.sleep(2)
    raise RuntimeError('Huawei accepted the write; readback did not converge. Check plan before retrying.')


@contextmanager
def locked_state():
    folder = Path(os.getenv('DNS_STATE_DIR', '.state'))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder/'sync.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield folder


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['feed', 'plan', 'bootstrap', 'apply'], nargs='?', default='plan')
    mode = parser.parse_args().mode
    doc = json.loads(fetch(SOURCE))
    networks = [IPv4Network(v) for v in fetch(RANGES).splitlines() if v.strip()]
    desired = validate_source(doc, networks, time.time())
    if mode == 'feed':
        print(json.dumps({'updated': doc['Cf']['update_time'], 'lines': desired}, indent=2))
        return
    host = target_host(os.environ['DNS_HOST'])
    zone = os.environ['DNS_ZONE_ID']
    ttl = int(os.getenv('DNS_TTL', '300'))
    if not re.fullmatch('[0-9a-fA-F]{32}', zone) or not 1 <= ttl <= 2147483647:
        raise ValueError('Invalid zone ID or TTL')
    backend = Huawei(zone, host)
    if mode == 'plan':
        plan = sync(backend, host, ttl, desired, mode)
    else:
        with locked_state() as folder:
            def save(current):
                target = folder/'last-before.json'
                tmp = folder/'last-before.tmp'
                tmp.write_text(json.dumps({'zone': zone, 'host': host, 'records': current}, indent=2))
                tmp.replace(target)
            plan = sync(backend, host, ttl, desired, mode, save)
    print(json.dumps({'mode': mode, 'host': host, 'changes': plan}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'Error: {exc}', file=sys.stderr)
        sys.exit(1)
