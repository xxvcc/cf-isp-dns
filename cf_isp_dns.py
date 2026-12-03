"""Synchronize a single Huawei Cloud DNS hostname from a per-ISP IPv4 feed."""
import argparse
from contextlib import contextmanager
import fcntl
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import sys
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cf_dns_alerts import Reporter
from cf_dns_logging import AppLogger, safe_error_fields

LINES = {'default': 'default_view', 'dianxin': 'Dianxin', 'liantong': 'Liantong', 'yidong': 'Yidong'}
SOURCE = 'https://raw.githubusercontent.com/xingpingcn/enhanced-FaaS-in-China/main/Cf.json'
RANGES = 'https://www.cloudflare.com/ips-v4/'
RUN_TIMEOUT = 150
DEFAULT_STATE_DIR = '/var/lib/cf-isp-dns'
SNAPSHOT_KEEP = 100
SNAPSHOT_MAX_FILES = 1024
SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024


class SyncFailure(ValueError):
    """A known failure with a stable, credential-free alert category."""

    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


class UnconfirmedWrite(RuntimeError):
    """A write was submitted but its final DNS state was not confirmed."""


class RunTrace:
    def __init__(self, reporter, logger=None):
        self.reporter = reporter
        self.logger = logger
        self.stage = 'config'
        self.write_started = False
        self.dns_verified = False
        self.checked = set()
        self.lines = []
        self.source_fields = {}
        self.plan = []

    def phase(self, stage, lines=()):
        self.stage = stage
        self.lines = sorted(set(self.lines) | {line for line in lines if line in LINES.values()})
        if stage == 'write':
            self.write_started = True
            self.dns_verified = False
        elif stage == 'verified':
            self.dns_verified = True
            self.checked.update({'auth', 'records', 'network', 'concurrent',
                                 'internal', 'service', 'write_uncertain'})
        elif stage == 'configured':
            self.checked.add('config')
        elif stage == 'source_valid':
            self.checked.update({'source_invalid', 'source_stale'})
        elif stage == 'snapshot_ready':
            self.checked.add('storage')
        self.reporter.phase(stage, lines)
        if self.logger:
            fields = {'stage': stage, 'lines': self.lines, 'write_started': self.write_started,
                      'dns_verified': self.dns_verified}
            if stage == 'write':
                self.logger.event('INFO', 'dns_write_started', **fields)
            elif stage == 'verified' and self.write_started:
                self.logger.event('INFO', 'dns_verified', **fields)
            else:
                self.logger.event('DEBUG', 'sync_stage', **fields)


def categorize_failure(exc, trace):
    """Classify by operation and write boundary, never by an exception's text."""
    if isinstance(exc, UnconfirmedWrite) or (trace.write_started and not trace.dns_verified):
        return 'write_uncertain'
    if isinstance(exc, SyncFailure):
        return exc.category
    if trace.stage.startswith('snapshot'):
        return 'storage'
    if trace.stage == 'lock':
        return 'concurrent' if isinstance(exc, BlockingIOError) else 'storage'
    if trace.stage in {'config', 'cloud_client'}:
        if getattr(exc, 'status_code', None) in (401, 403):
            return 'auth'
        return 'config'
    if trace.stage in {'cloud_read', 'cloud_recheck', 'readback'}:
        if getattr(exc, 'status_code', None) in (401, 403):
            return 'auth'
        return 'network'
    if trace.stage in {'source_fetch', 'ranges_fetch', 'source_parse', 'ranges_parse'}:
        return 'network'
    if trace.stage == 'source_validate':
        return 'source_invalid'
    if isinstance(exc, (DeadlineExceeded, TimeoutError, ConnectionError, HTTPError, URLError)):
        return 'network'
    return 'internal'


class HTTPSOnlyRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme.lower() != 'https':
            raise SyncFailure('source_invalid', 'Upstream redirect must use HTTPS')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class DeadlineExceeded(BaseException):
    """Escape ordinary HTTP/SDK retries when the complete command runs out of time."""


@contextmanager
def deadline(seconds=RUN_TIMEOUT):
    if seconds <= 0:
        raise ValueError('Runtime limit must be positive')

    def expired(signum, frame):
        raise DeadlineExceeded('Sync exceeded its total runtime limit; inspect plan before retrying')

    started = time.monotonic()
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, expired)
    limit = min(seconds, previous_timer[0]) if previous_timer[0] else seconds
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            remaining = max(0.000001, previous_timer[0] - (time.monotonic() - started))
            signal.setitimer(signal.ITIMER_REAL, remaining, previous_timer[1])


def fetch(url):
    if urlsplit(url).scheme.lower() != 'https':
        raise SyncFailure('source_invalid', 'Upstream URL must use HTTPS')
    opener = build_opener(HTTPSOnlyRedirectHandler())
    with opener.open(Request(url, headers={'User-Agent': 'cf-isp-dns/0.4.0'}), timeout=15) as response:
        if urlsplit(response.geturl()).scheme.lower() != 'https':
            raise SyncFailure('source_invalid', 'Upstream response must use HTTPS')
        raw = response.read(131073)
    if len(raw) > 131072:
        raise SyncFailure('source_invalid', 'Oversized upstream response')
    return raw.decode('utf-8')


def validate_source(doc, networks, now):
    snapshot = doc['Cf']
    stamp = snapshot['update_time']
    if type(stamp) is not int or not -300 <= now - stamp <= 10800:
        raise SyncFailure('source_stale', 'Feed timestamp is stale or outside clock tolerance')
    desired = {}
    for key, line in LINES.items():
        values = snapshot['result'][key]
        if not isinstance(values, list) or not 1 <= len(values) <= 50:
            raise SyncFailure('source_invalid', f'{key}: expected 1–50 addresses')
        if not all(isinstance(v, str) for v in values):
            raise SyncFailure('source_invalid', f'{key}: invalid address type')
        addresses = {IPv4Address(v) for v in values}
        if not all(any(address in net for net in networks) for address in addresses):
            raise SyncFailure('source_invalid', f'{key}: address outside the published Cloudflare IPv4 ranges')
        desired[line] = [str(a) for a in sorted(addresses)]
    return desired


def target_host(value):
    name = value.lower().rstrip('.')
    labels = name.split('.')
    if len(labels) < 2 or len(name) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', s) for s in labels):
        raise SyncFailure('config', 'DNS_HOST must be a fully qualified hostname')
    return name + '.'


def managed_records(host, desired, current):
    lines = {}
    for row in current:
        if row['name'].lower() != host:
            continue
        if row['type'] == 'CNAME':
            raise SyncFailure('records', f'{host} already has a CNAME')
        line = row['line']
        if row['type'] != 'A' or line not in desired:
            continue
        if line in lines or row['status'] != 'ACTIVE' or row.get('weight') == 0 or row.get('alias_target') or row.get('health_check_id'):
            raise SyncFailure('records', f'{line}: multiple, inactive or special records require review')
        lines[line] = row
    return lines


def record_state(row):
    fields = ('id', 'type', 'line', 'status', 'ttl', 'weight', 'description', 'alias_target', 'health_check_id')
    return {**{key: row.get(key) for key in fields}, 'name': row['name'].lower(),
            'records': sorted(set(row['records']))}


def changes(host, ttl, desired, current):
    lines = managed_records(host, desired, current)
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
        request = self.dns.ShowRecordSetByZoneRequest(zone_id=self.zone, name=self.host, search_mode='equal', limit=500)
        page = self.client.show_record_set_by_zone(request)
        if page.metadata is None or len(page.recordsets) != page.metadata.total_count:
            raise ValueError('Incomplete Huawei Cloud record list')
        return [r.to_dict() for r in page.recordsets if r.name.lower() == self.host]

    def create(self, item):
        body = self.dns.CreateRecordSetWithLineRequestBody(name=self.host, type='A', line=item['line'],
                                                         ttl=item['ttl'], records=item['records'], status='ENABLE', weight=1)
        getattr(self, 'progress', lambda *args: None)('write', [item['line']])
        self.client.create_record_set_with_line(self.dns.CreateRecordSetWithLineRequest(zone_id=self.zone, body=body))

    def batch(self, items, expected):
        # Recheck the complete managed set, including unchanged lines, before writing.
        before = managed_records(self.host, LINES.values(), expected)
        fresh = managed_records(self.host, LINES.values(), self.read())
        if ({line: record_state(row) for line, row in before.items()} !=
                {line: record_state(row) for line, row in fresh.items()}):
            raise SyncFailure('concurrent', 'Record changed since planning; rerun')
        rows = {r['id']: r for r in fresh.values()}
        updates = []
        for item in items:
            row = rows[item['id']]
            if row['line'] != item['line'] or row['type'] != 'A' or row['status'] != 'ACTIVE' or set(row['records']) != set(item['before']):
                raise SyncFailure('concurrent', 'Record changed since planning; rerun')
            updates.append(self.dns.BatchUpdateRecordSet(id=row['id'], ttl=item['ttl'], records=item['records'],
                                                         weight=row.get('weight'), description=row.get('description')))
        body = self.dns.BatchUpdateRecordSetWithLineRequestBody(recordsets=updates)
        getattr(self, 'progress', lambda *args: None)('write', [item['line'] for item in items])
        self.client.batch_update_record_set_with_line(self.dns.BatchUpdateRecordSetWithLineRequest(zone_id=self.zone, body=body))


def logged_changes(plan):
    """Expose only useful DNS changes, never record/zone IDs or provider metadata."""
    return [{'line': item['line'], 'before': item['before'], 'after': item['records'],
             'ttl': item['ttl']} for item in plan]


def sync(backend, host, ttl, desired, mode, journal=None, progress=None, logger=None):
    progress = progress or (lambda *args: None)
    progress('cloud_read')
    current = backend.read()
    progress('record_validation')
    plan = changes(host, ttl, desired, current)
    if logger and plan:
        logger.event('INFO', 'dns_change_planned', changes=logged_changes(plan),
                     lines=[item['line'] for item in plan])
    if mode == 'plan':
        return plan
    if not plan:
        progress('verified')
        if journal:
            progress('snapshot_check')
            journal.check_health(current)
            progress('snapshot_ready')
        return plan
    missing = [row for row in plan if row['id'] is None]
    if missing and mode != 'bootstrap':
        raise SyncFailure('records', 'Missing record sets: run plan, then bootstrap once')
    if journal:
        progress('snapshot_before', [item['line'] for item in plan])
        journal.save_before(current)
        if logger:
            logger.event('DEBUG', 'snapshot_saved', snapshot_file=journal.attempt)
    existing = [item for item in plan if item['id'] is not None]
    if existing:
        progress('cloud_recheck', [item['line'] for item in existing])
        backend.batch(existing, current)
    for item in missing:
        # This narrows the race, but the API offers no cross-writer compare-and-set.
        progress('cloud_recheck', [item['line']])
        fresh = managed_records(host, desired, backend.read())
        if item['line'] in fresh:
            raise SyncFailure('concurrent', 'Record appeared since planning; inspect plan before retrying bootstrap')
        backend.create(item)
    progress('readback')
    for attempt in range(10):
        rows = backend.read()
        managed = [r for r in rows if r['type'] == 'A' and r['line'] in desired]
        if all(r['status'] == 'ACTIVE' for r in managed) and not changes(host, ttl, desired, rows):
            progress('verified')
            if journal:
                progress('snapshot_confirm')
                journal.confirm()
                progress('snapshot_ready')
            return plan
        if attempt < 9:
            time.sleep(2)
    raise UnconfirmedWrite('Huawei accepted the write; readback did not converge. Check plan before retrying.')


class SnapshotJournal:
    def __init__(self, directory_fd, zone, host):
        self.directory_fd = directory_fd
        self.zone, self.host = zone, host
        self.payload = None
        self.attempt = None

    def _snapshots(self):
        snapshots = []
        with os.scandir(self.directory_fd) as entries:
            for entry in entries:
                if entry.name != 'last-before.json' and not (
                        entry.name.startswith(('before-', 'confirmed-before-', '.confirmed-'))
                        and entry.name.endswith('.json')):
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
                    raise ValueError('Recovery snapshots must be private regular files with one link')
                snapshots.append((entry.name, info))
        return snapshots

    def _prune_confirmed(self, preserve=None):
        # Only names produced after successful readback are eligible for deletion.
        confirmed = [item for item in self._snapshots()
                     if re.fullmatch(r'confirmed-before-[0-9]+-[0-9a-f]{32}\.json', item[0])]
        confirmed.sort(key=lambda item: (item[0] == preserve, item[1].st_mtime_ns, item[0]), reverse=True)
        for name, _ in confirmed[SNAPSHOT_KEEP:]:
            os.unlink(name, dir_fd=self.directory_fd)
        if len(confirmed) > SNAPSHOT_KEEP:
            os.fsync(self.directory_fd)

    def _write_new(self, prefix, payload):
        name = f'{prefix}-{time.time_ns()}-{secrets.token_hex(16)}.json'
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(name, flags, 0o600, dir_fd=self.directory_fd)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.fsync(self.directory_fd)
        return name

    def _prepare(self, current):
        payload = json.dumps({'zone': self.zone, 'host': self.host, 'saved_at': time.time(),
                              'records': current}, indent=2)
        self._prune_confirmed()
        snapshots = self._snapshots()
        # Reserve both the attempt and the temporary last-before replacement.
        if (len(snapshots) + 2 > SNAPSHOT_MAX_FILES or
                sum(info.st_size for _, info in snapshots) + 2 * len(payload.encode('utf-8')) > SNAPSHOT_MAX_BYTES):
            raise ValueError('Recovery snapshot limit reached; archive old unresolved snapshots before retrying')
        return payload

    def check_health(self, current):
        # A no-op is healthy only if recovery storage is usable too. This temporary
        # preimage is never promoted and never replaces the last successful backup.
        payload = self._prepare(current)
        name = self._write_new('.confirmed', payload)
        os.unlink(name, dir_fd=self.directory_fd)
        os.fsync(self.directory_fd)

    def save_before(self, current):
        payload = self._prepare(current)
        self.attempt = self._write_new('before', payload)
        self.payload = payload

    def confirm(self):
        if self.payload is None:
            raise RuntimeError('No prepared recovery snapshot')
        name = self._write_new('.confirmed', self.payload)
        try:
            os.replace(name, 'last-before.json', src_dir_fd=self.directory_fd, dst_dir_fd=self.directory_fd)
            os.fsync(self.directory_fd)
        finally:
            try:
                os.unlink(name, dir_fd=self.directory_fd)
            except FileNotFoundError:
                pass
        confirmed = f'confirmed-{self.attempt}'
        os.rename(self.attempt, confirmed, src_dir_fd=self.directory_fd, dst_dir_fd=self.directory_fd)
        os.fsync(self.directory_fd)
        self._prune_confirmed(preserve=confirmed)


@contextmanager
def locked_state():
    configured = os.getenv('DNS_STATE_DIR', DEFAULT_STATE_DIR)
    folder = Path(configured)
    if not configured.strip() or not folder.is_absolute():
        raise ValueError('DNS_STATE_DIR must be a nonempty absolute path')
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # systemd's StateDirectory may be reached through its /var/lib/private symlink.
    directory_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if stat.S_IMODE(os.fstat(directory_fd).st_mode) & 0o077:
            raise ValueError('State directory must have mode 0700')
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open('sync.lock', flags, 0o600, dir_fd=directory_fd)
        with os.fdopen(fd, 'r+') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError('State lock must be a private regular file with one link')
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield directory_fd
    finally:
        os.close(directory_fd)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['feed', 'plan', 'bootstrap', 'apply'], nargs='?', default='plan')
    mode = parser.parse_args().mode
    reporter = Reporter(mode)
    logger = AppLogger('sync', mode=mode, run_id=reporter.run_id)
    trace = RunTrace(reporter, logger)
    started = time.monotonic()
    logger.event('INFO', 'sync_started')
    reporter.start()
    try:
        _execute(mode, trace)
    except (Exception, DeadlineExceeded) as exc:
        category = categorize_failure(exc, trace)
        reporter.failure(category)
        logger.event('ERROR', 'sync_failed', result='failed', category=category,
                     stage=trace.stage, lines=trace.lines,
                     duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                     write_started=trace.write_started, dns_verified=trace.dns_verified,
                     **trace.source_fields, **safe_error_fields(exc))
        # Leave the original exception type intact for callers and tests, while
        # supplying the CLI a safe category rather than exposing SDK responses.
        try:
            exc.alert_category = category
        except Exception:
            pass
        raise
    else:
        reporter.success(checked=trace.checked)
        result = ('validated' if mode == 'feed' else 'preview' if mode == 'plan'
                  else 'updated' if trace.plan else 'no_change')
        logger.event('INFO', 'sync_finished', result=result,
                     duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                     changes=logged_changes(trace.plan), lines=trace.lines,
                     write_started=trace.write_started, dns_verified=trace.dns_verified,
                     **trace.source_fields)


def _execute(mode, trace):
    trace.phase('source_fetch')
    raw = fetch(SOURCE)
    trace.phase('source_parse')
    doc = json.loads(raw)
    trace.phase('ranges_fetch')
    raw_ranges = fetch(RANGES)
    trace.phase('ranges_parse')
    networks = [IPv4Network(v) for v in raw_ranges.splitlines() if v.strip()]
    trace.phase('source_validate')
    desired = validate_source(doc, networks, time.time())
    trace.source_fields = {'source_time': doc['Cf']['update_time'],
                           'source_age_seconds': int(time.time() - doc['Cf']['update_time']),
                           'address_counts': {line: len(values) for line, values in desired.items()}}
    trace.phase('source_valid')
    trace.logger.event('DEBUG', 'source_validated', **trace.source_fields)
    if mode == 'feed':
        print(json.dumps({'updated': doc['Cf']['update_time'], 'lines': desired}, indent=2))
        return
    trace.phase('config')
    host = target_host(os.environ['DNS_HOST'])
    zone = os.environ['DNS_ZONE_ID']
    ttl = int(os.getenv('DNS_TTL', '300'))
    if not re.fullmatch('[0-9a-fA-F]{32}', zone) or not 1 <= ttl <= 2147483647:
        raise SyncFailure('config', 'Invalid zone ID or TTL')
    trace.phase('cloud_client')
    backend = Huawei(zone, host)
    backend.progress = trace.phase
    trace.phase('configured')
    if mode == 'plan':
        plan = sync(backend, host, ttl, desired, mode, progress=trace.phase, logger=trace.logger)
    else:
        trace.phase('lock')
        with locked_state() as directory_fd:
            journal = SnapshotJournal(directory_fd, zone, host)
            plan = sync(backend, host, ttl, desired, mode, journal, progress=trace.phase,
                        logger=trace.logger)
    trace.plan = plan
    print(json.dumps({'mode': mode, 'host': host, 'changes': plan}, indent=2))


if __name__ == '__main__':
    try:
        with deadline():
            main()
    except (Exception, DeadlineExceeded) as exc:
        category = getattr(exc, 'alert_category', 'internal')
        print(f'Error: {category}; {type(exc).__name__}. See README troubleshooting and alert state.', file=sys.stderr)
        sys.exit(1)
