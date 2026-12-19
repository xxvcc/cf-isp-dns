"""Release tests use isolated temporary repositories and never real credentials."""
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tools import build_release as release
from tools.build_release import build_release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='cf-dns-release-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo, self.output = self.root / 'source', self.root / 'output'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Release Test')
        self.git('config', 'user.email', 'release@example.invalid')
        (self.repo / 'VERSION').write_text('0.2.0\n')
        (self.repo / 'program.py').write_text('print("example")\n')
        (self.repo / '.gitignore').write_text('.env\n.state/\n.venv/\n')
        (self.repo / '.env.example').write_text(
            'HUAWEICLOUD_ACCESS_KEY=\nHUAWEICLOUD_SECRET_KEY=\n'
            'TG_ENABLED=false\nTG_BOT_TOKEN=\nTG_CHAT_ID=\nTG_MESSAGE_THREAD_ID=\n')
        for name in release.REQUIRED_FILES - {
                '.env.example', '.gitignore', 'VERSION'}:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('release fixture\n')
        self.commit()
        self.git('tag', 'v0.2.0')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'test fixture')

    def test_packages_match_manifest_and_exclude_ignored_local_data(self):
        (self.repo / '.env').write_text('FAKE_TEST_SECRET=must-not-be-packaged\n')
        (self.repo / '.state').mkdir()
        (self.repo / '.state' / 'before.json').write_text('private state')
        (self.repo / '.venv').mkdir()
        (self.repo / '.venv' / 'python').write_text('machine specific')
        paths = build_release(self.repo, self.output)
        with zipfile.ZipFile(paths[0]) as archive:
            self.assertEqual(archive.comment.decode('ascii'), self.git('rev-parse', 'HEAD'))
            zipped = {name: archive.read(name) for name in archive.namelist()}
        with tarfile.open(paths[1]) as archive:
            tarred = {item.name: archive.extractfile(item).read() for item in archive}
        self.assertEqual(zipped, tarred)
        manifest = json.loads(zipped.pop('cf-isp-dns/RELEASE.json'))
        self.assertEqual(manifest['version'], '0.2.0')
        self.assertEqual(manifest['git_commit'], self.git('rev-parse', 'HEAD'))
        self.assertEqual(manifest['files'], {
            name.removeprefix('cf-isp-dns/'): hashlib.sha256(data).hexdigest()
            for name, data in zipped.items()})
        self.assertIn('cf-isp-dns/.env.example', zipped)
        self.assertNotIn('cf-isp-dns/.env', zipped)
        self.assertFalse(any('/.state/' in name or '/.venv/' in name for name in zipped))
        for line in paths[2].read_text().splitlines():
            digest, name = line.split('  ')
            self.assertEqual(digest, hashlib.sha256((self.output / name).read_bytes()).hexdigest())
        second = build_release(self.repo, self.root / 'second-output')
        self.assertEqual([path.read_bytes() for path in paths], [path.read_bytes() for path in second])

    def test_dirty_or_untracked_source_is_rejected(self):
        for filename in ['program.py', 'new-fix.py']:
            with self.subTest(filename=filename):
                path = self.repo / filename
                original = path.read_bytes() if path.exists() else None
                path.write_text('uncommitted fix')
                with self.assertRaisesRegex(ValueError, 'Commit all source changes'):
                    build_release(self.repo, self.output)
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
        self.assertFalse(self.output.exists())

    def test_project_rules_keep_local_logs_and_directory_alias_out_of_releases(self):
        source = Path(__file__).resolve().parent
        for name in ['.gitignore', '.gitattributes']:
            (self.repo / name).write_bytes((source / name).read_bytes())
        (self.repo / 'deploy').mkdir(exist_ok=True)
        (self.repo / 'deploy' / 'cf-isp-dns.logrotate').write_bytes(
            (source / 'deploy' / 'cf-isp-dns.logrotate').read_bytes())
        self.commit()
        self.git('tag', '-f', 'v0.2.0')
        log_names = ['sync.log', 'notify.log.1', 'sync.log.2.gz', 'notify.log-20261203.gz']
        for name in log_names:
            (self.repo / name).write_text('private runtime event\n')
        for kind in ['directory', 'symlink']:
            with self.subTest(kind=kind):
                logs = self.repo / 'logs'
                if kind == 'directory':
                    logs.mkdir()
                    (logs / 'sync.log').write_text('private runtime event\n')
                else:
                    target = self.root / 'server-logs'
                    target.mkdir()
                    (target / 'notify.log').write_text('private runtime event\n')
                    logs.symlink_to(target, target_is_directory=True)
                self.assertEqual(self.git('check-ignore', 'logs'), 'logs')
                self.assertEqual(self.git('status', '--porcelain', '--untracked-files=all'), '')
                paths = build_release(self.repo, self.root / kind)
                with zipfile.ZipFile(paths[0]) as archive:
                    names = archive.namelist()
                self.assertIn('cf-isp-dns/deploy/cf-isp-dns.logrotate', names)
                self.assertFalse(any('/logs/' in name or name.endswith('/logs') for name in names))
                for name in log_names:
                    self.assertNotIn('cf-isp-dns/' + name, names)
                if kind == 'directory':
                    (logs / 'sync.log').unlink()
                    logs.rmdir()
                else:
                    logs.unlink()

    def test_export_rules_exclude_force_added_logs(self):
        source = Path(__file__).resolve().parent
        for name in ['.gitignore', '.gitattributes']:
            (self.repo / name).write_bytes((source / name).read_bytes())
        for name in ['logs/private.txt', 'sync.log', 'notify.log.1.gz', 'sync.log-20261203.gz']:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('private runtime event\n')
            self.git('add', '-f', name)
        self.commit()
        self.git('tag', '-f', 'v0.2.0')
        paths = build_release(self.repo, self.output)
        with zipfile.ZipFile(paths[0]) as archive:
            self.assertFalse(any('private runtime event' in archive.read(name).decode()
                                 for name in archive.namelist()))

    def test_export_ignore_cannot_remove_required_runtime_file(self):
        (self.repo / '.gitattributes').write_text('cf_isp_dns.py export-ignore\n')
        self.commit()
        self.git('tag', '-f', 'v0.2.0')
        with self.assertRaisesRegex(ValueError, 'missing required files.*cf_isp_dns.py'):
            build_release(self.repo, self.output)
        self.assertFalse(self.output.exists())

    def test_windows_separator_path_is_rejected(self):
        path = self.repo / '..\\..\\outside.txt'
        path.write_text('must not be packaged')
        self.commit()
        self.git('tag', '-f', 'v0.2.0')
        with self.assertRaises(ValueError):
            build_release(self.repo, self.output)
        self.assertFalse(self.output.exists())

    def test_stale_or_missing_tag_is_rejected(self):
        (self.repo / 'program.py').write_text('print("fixed")\n')
        self.commit()
        with self.assertRaisesRegex(ValueError, 'tag must point to HEAD'):
            build_release(self.repo, self.output)
        self.git('tag', '-d', 'v0.2.0')
        with self.assertRaises(ValueError):
            build_release(self.repo, self.output)
        self.assertFalse(self.output.exists())

    def test_tracked_secret_symlink_and_populated_template_are_rejected(self):
        for kind in ['secret', 'symlink', 'template', 'before-1-test.json',
                     'confirmed-before-1-test.json', '.confirmed-1-test.json',
                     'last-before.json', 'sync.lock', 'alerts.json', 'alerts.lock', 'delivery.lock',
                     '.alerts-test.tmp', '.alert-state/private.json', 'cf-isp-dns-alerts/private.json',
                     'logs/sync.log', 'nested/logs/private.json', 'sync.log', 'notify.log.1',
                     'sync.log.2.gz', 'notify.log-20261203.gz']:
            with self.subTest(kind=kind):
                if kind == 'secret':
                    path = self.repo / 'credentials.csv'
                    path.write_text('FAKE_TEST_SECRET\n')
                elif kind == 'symlink':
                    path = self.repo / 'link.py'
                    path.symlink_to('program.py')
                elif kind == 'template':
                    path = self.repo / '.env.example'
                    path.write_text('HUAWEICLOUD_SECRET_KEY=FAKE_TEST_SECRET\n')
                else:
                    path = self.repo / kind
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('runtime state')
                self.commit()
                self.git('tag', '-f', 'v0.2.0')
                with self.assertRaises(ValueError):
                    build_release(self.repo, self.output)
                self.git('reset', '--hard', 'HEAD^')
                self.git('tag', '-f', 'v0.2.0')
        self.assertFalse(self.output.exists())

    def test_telegram_credentials_and_destination_must_be_empty_in_template(self):
        for field, value in [('TG_BOT_TOKEN', '123456:FAKE_TEST_TOKEN'),
                             ('TG_CHAT_ID', '-1001234567890'), ('TG_MESSAGE_THREAD_ID', '42')]:
            with self.subTest(field=field):
                (self.repo / '.env.example').write_text(f'{field}={value}\n')
                self.commit()
                self.git('tag', '-f', 'v0.2.0')
                with self.assertRaisesRegex(ValueError, 'must be empty'):
                    build_release(self.repo, self.output)
                self.git('reset', '--hard', 'HEAD^')
                self.git('tag', '-f', 'v0.2.0')
        self.assertFalse(self.output.exists())

    def test_clean_reference_changes_during_build_are_rejected(self):
        original_commit = self.git('rev-parse', 'HEAD')
        source_files = release.source_files
        for changed in ['HEAD', 'tag']:
            with self.subTest(changed=changed):
                def concurrent_change(repo, commit):
                    files = source_files(repo, commit)
                    if changed == 'HEAD':
                        (self.repo / 'program.py').write_text('newly committed fix\n')
                        self.commit()
                    else:
                        other = self.git('commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'concurrent commit')
                        self.git('tag', '-f', 'v0.2.0', other)
                    return files

                with patch.object(release, 'source_files', side_effect=concurrent_change):
                    with self.assertRaisesRegex(ValueError, 'changed during'):
                        build_release(self.repo, self.output)
                self.assertEqual(self.git('status', '--porcelain'), '')
                self.assertEqual(list(self.output.iterdir()), [])
                self.git('reset', '--hard', original_commit)
                self.git('tag', '-f', 'v0.2.0', original_commit)

    def test_existing_release_and_output_inside_repository_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'outside'):
            build_release(self.repo, self.repo / 'dist')
        paths = build_release(self.repo, self.output)
        previous = {path: path.read_bytes() for path in paths}
        with self.assertRaisesRegex(ValueError, 'refusing to overwrite'):
            build_release(self.repo, self.output)
        self.assertEqual(previous, {path: path.read_bytes() for path in paths})


if __name__ == '__main__':
    unittest.main()
