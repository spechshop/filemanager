#!/usr/bin/env python3
"""Synthetic filesystem regressions. All objects are in a private temporary tree."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import zipfile
import hashlib
from pathlib import Path
import tempfile
import time
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('broker', Path(__file__).with_name('fs-broker.py'))
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)


class FilesystemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='fm-descriptors-')
        self.base = Path(self.temp.name)
        self.a = self.base / 'projects'
        self.b = self.base / 'independent-logs'
        self.outside = self.base / 'outside'
        for directory in (self.a, self.b, self.outside):
            directory.mkdir()
            (directory / 'keep').write_text('sentinel')
        self.store = self.base / 'tokens.json'
        self.records = {'restricted': {'expire': int(time.time()) + 60, 'allowedRoots': [str(self.a), str(self.b)]},
                        'admin': {'expire': int(time.time()) + 60}}
        self.save()
        self.handles = []

    def save(self):
        self.store.write_text(json.dumps(self.records))

    def files(self, owner='restricted'):
        files = broker.Files(dict(token=owner, tokenFile=str(self.store), base=str(self.base)))
        self.handles.append(files)
        return files

    def tearDown(self):
        for handle in self.handles:
            handle.close()
        self.temp.cleanup()

    def download(self, path, range_header='', if_range='', head=False, owner='restricted'):
        request = dict(op='download', path=str(path), token=owner,
                       tokenFile=str(self.store), base=str(self.base),
                       range=range_header, ifRange=if_range, head=head)
        result = subprocess.run(
            [sys.executable, '-I', broker.__file__],
            input=json.dumps(request).encode() + b'\n', capture_output=True, timeout=10)
        metadata, _, body = result.stdout.partition(b'\n')
        return result.returncode, json.loads(metadata), body

    def test_download_range_and_descriptor_metadata(self):
        fixture = self.a / 'backup.gz'
        fixture.write_bytes(b'0123456789')
        code, metadata, body = self.download(fixture)
        self.assertEqual((code, metadata['size'], body), (0, 10, b'0123456789'))
        etag = metadata['result']['etag']
        for header, expected, start in [('bytes=3-', b'3456789', 3),
                                        ('bytes=-3', b'789', 7),
                                        ('bytes=8-999', b'89', 8)]:
            code, meta, body = self.download(fixture, header, etag)
            self.assertEqual((code, meta['result']['status'], meta['result']['start'], body),
                             (0, 206, start, expected))
        for header in ['bytes=10-', 'bytes=-0', 'bytes=3-1', 'bytes=0-1,2-3', 'bytes=999999999999999999999999-']:
            code, meta, body = self.download(fixture, header)
            self.assertEqual((code, meta['result']['status'], body), (0, 416, b''))
        code, meta, body = self.download(fixture, 'bytes=3-', '"obsolete"')
        self.assertEqual((code, meta['result']['status'], body), (0, 200, b'0123456789'))
        code, meta, body = self.download(fixture, 'bytes=3-', head=True)
        self.assertEqual((code, meta['result']['status'], meta['result']['length'], body), (0, 200, 10, b''))
        fixture.write_bytes(b'')
        code, meta, body = self.download(fixture, 'bytes=0-')
        self.assertEqual((code, meta['result']['status'], body), (0, 416, b''))
        code, meta, body = self.download(self.outside / 'keep')
        self.assertEqual((code, meta['ok'], body), (1, False, b''))

    def test_download_range_above_2_gib(self):
        fixture = self.a / 'large-backup.gz'
        with fixture.open('wb') as stream:
            stream.seek(3 * 1024 ** 3)
            stream.write(b'large-tail')
        code, meta, body = self.download(fixture, 'bytes=3221225472-')
        self.assertEqual((code, meta['size'], meta['result']['start'], body),
                         (0, 3 * 1024 ** 3 + 10, 3 * 1024 ** 3, b'large-tail'))

    def test_download_revocation_and_scope_change(self):
        fixture = self.a / 'large-backup.gz'
        with fixture.open('wb') as stream:
            stream.truncate(32 * 1024 ** 2)
        for change in ('revoked', 'scope'):
            self.records['restricted'] = {'expire': int(time.time()) + 60, 'allowedRoots': [str(self.a), str(self.b)]}
            self.save()
            request = dict(op='download', path=str(fixture), token='restricted',
                           tokenFile=str(self.store), base=str(self.base))
            with subprocess.Popen([sys.executable, '-I', broker.__file__],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                child.stdin.write(json.dumps(request).encode() + b'\n')
                child.stdin.close()
                self.assertTrue(json.loads(child.stdout.readline())['ok'])
                self.assertTrue(child.stdout.read(8192))
                if change == 'revoked':
                    self.records['restricted']['revoked'] = True
                else:
                    self.records['restricted']['allowedRoots'] = [str(self.b)]
                self.save()
                remaining = child.stdout.read()
                self.assertNotEqual(child.wait(timeout=5), 0)
                self.assertLess(len(remaining), 4 * 1024 ** 2)

    def archive_request(self, op, path, **options):
        request = dict(op=op, token='restricted', tokenFile=str(self.store), base=str(self.base), path=str(path), **options)
        result = subprocess.run([sys.executable, '-I', broker.__file__],
                                input=json.dumps(request).encode() + b'\n', capture_output=True, timeout=30)
        return result

    def test_zip_direct_fast_roundtrip_and_already_compressed_members(self):
        folder = self.a / 'backup'
        folder.mkdir()
        (folder / 'empty').mkdir()
        (folder / 'nested').mkdir()
        source = folder / 'nested' / 'backup.dump'
        source.write_bytes(os.urandom(8 * 1024 * 1024))
        (folder / 'readme.txt').write_text('fast zip\n' * 32768)
        (folder / 'nested' / 'link.txt').symlink_to(folder / 'readme.txt')
        # Creating a ZIP inside the selected source must not archive the ZIP
        # itself or its temporary staging file.
        archive = folder / 'generated.zip'
        result = self.archive_request('zip-create', archive, paths=[str(folder)], level=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(z.getinfo('backup/nested/backup.dump').compress_type, zipfile.ZIP_STORED)
            self.assertEqual(z.getinfo('backup/readme.txt').compress_type, zipfile.ZIP_DEFLATED)
            self.assertIn('backup/empty/', z.namelist())
            self.assertFalse(any('generated.zip' in name or '.fm-archive-' in name for name in z.namelist()))
            self.assertEqual(z.read('backup/nested/link.txt'), (folder / 'readme.txt').read_bytes())
        output = self.b / 'extracted'
        result = self.archive_request('zip-extract', archive, target=str(output), maximum=24*1024**2, entryLimit=100)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(hashlib.sha256((output / 'backup/nested/backup.dump').read_bytes()).digest(),
                         hashlib.sha256(source.read_bytes()).digest())
        self.assertEqual((output / 'backup/nested/link.txt').read_text(), (folder / 'readme.txt').read_text())
        self.assertTrue((output / 'backup/empty').is_dir())
        self.assertFalse(any(self.a.rglob('.fm-archive-*')))
        self.assertFalse(any(self.b.rglob('.fm-archive-*')))

    def test_zip_rejects_unsafe_sources_without_replacing_existing_output(self):
        folder = self.a / 'folder'
        folder.mkdir()
        (folder / 'one').write_bytes(b'hello')
        (folder / 'escape').symlink_to(self.outside / 'keep')
        destination = self.a / 'existing.zip'
        destination.write_bytes(b'old complete archive')
        result = self.archive_request('zip-create', destination, paths=[str(folder)], level=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(destination.read_bytes(), b'old complete archive')
        self.assertEqual((self.outside / 'keep').read_text(), 'sentinel')
        self.assertFalse(any(self.a.rglob('.fm-archive-*')))
        (folder / 'escape').unlink()
        hidden = folder / 'private-trash'
        hidden.mkdir()
        (hidden / 'secret').write_text('private')
        result = self.archive_request('zip-create', destination, paths=[str(folder)], level=1, trashDirectory=str(hidden))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(destination.read_bytes(), b'old complete archive')

    def test_zip_validates_all_members_before_writing(self):
        archive = self.a / 'bad.zip'
        target = self.b / 'output'
        for bad in ('../outside/pwned', '/absolute-pwned', 'dir\\file', 'a/../../escape', 'pwned-link', 'first-safe/child'):
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr('first-safe', b'safe')
                member = zipfile.ZipInfo(bad)
                if bad == 'pwned-link':
                    member.create_system = 3
                    member.external_attr = 0o120777 << 16
                z.writestr(member, b'evil')
            result = self.archive_request('zip-extract', archive, target=str(target), maximum=100000, entryLimit=30)
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertFalse(target.exists(), bad)
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('valid', b'12345')
        for maximum, count in [(4, 30), (100, 0)]:
            result = self.archive_request('zip-extract', archive, target=str(target), maximum=maximum, entryLimit=count)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(target.exists())

    def test_zip_rejects_target_symlink_and_corrupt_member_atomically(self):
        destination = self.b / 'output'
        destination.mkdir()
        (destination / 'link').symlink_to(self.outside)
        archive = self.a / 'bad.zip'
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('first-safe', b'good')
            z.writestr('link/keep', b'evil')
        result = self.archive_request('zip-extract', archive, target=str(destination), maximum=100000, entryLimit=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((destination / 'first-safe').exists())
        self.assertEqual((self.outside / 'keep').read_text(), 'sentinel')
        # Corrupt a stored member without changing its metadata/CRC.
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED) as z:
            z.writestr('existing', b'CORRUPT-ME')
        archive.write_bytes(archive.read_bytes().replace(b'CORRUPT-ME', b'CORRUPT-NO'))
        (destination / 'existing').write_text('keep original')
        result = self.archive_request('zip-extract', archive, target=str(destination), maximum=100000, entryLimit=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((destination / 'existing').read_text(), 'keep original')
        self.assertFalse(any(destination.rglob('.fm-archive-*')))
        (destination / 'existing').chmod(0o644)
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('existing', b'valid replacement')
        result = self.archive_request('zip-extract', archive, target=str(destination), maximum=100000, entryLimit=20)
        self.assertEqual(result.returncode, 0)
        self.assertEqual((destination / 'existing').read_bytes(), b'valid replacement')
        self.assertEqual((destination / 'existing').stat().st_mode & 0o777, 0o644)

    def test_admin_absolute_external_paths_and_root(self):
        files = self.files('admin')
        self.assertEqual(os.read(files.open(str(self.outside / 'keep')), 100), b'sentinel')
        files.write(str(self.outside / 'new'), io.BytesIO(b'authorized'))
        self.assertEqual((self.outside / 'new').read_bytes(), b'authorized')
        if os.access('/', os.R_OK | os.X_OK):
            self.assertTrue(files.entries('/'))
        else:
            # App administrators do not bypass host permissions (e.g. / 711).
            with self.assertRaises(PermissionError):
                files.entries('/')

    def test_non_utf8_names_do_not_break_listing_json(self):
        files = self.files()
        with open(os.path.join(os.fsencode(str(self.a)), b'bad\xffname'), 'wb') as handle:
            handle.write(b'sentinel')
        entries = files.entries(str(self.a))
        reply = json.dumps({'ok': True, 'entries': entries}, ensure_ascii=True)
        self.assertNotIn('\\udc', reply)
        odd = [entry for entry in entries if entry.get('name') == 'bad\\xffname']
        self.assertEqual(len(odd), 1)
        self.assertFalse(odd[0].get('denied'))
        self.assertTrue(any(entry.get('name') == 'keep' for entry in entries if not entry.get('denied')))

    def test_multiple_independent_roots_and_compatible_links(self):
        files = self.files()
        os.symlink(self.b, self.a / 'logs')
        os.symlink('keep', self.a / 'local-link')
        for path in (self.a / 'keep', self.b / 'keep', self.a / 'logs/keep', self.a / 'local-link'):
            self.assertEqual(os.read(files.open(str(path)), 100), b'sentinel')
        files.write(str(self.a / 'logs/new'), io.BytesIO(b'logs'))
        self.assertEqual((self.b / 'new').read_bytes(), b'logs')
        files.copy(str(self.a / 'keep'), str(self.b / 'copied'))
        files.move(str(self.b / 'copied'), str(self.a / 'moved'))
        self.assertEqual((self.a / 'moved').read_bytes(), b'sentinel')
        files.remove(str(self.a / 'moved'))
        self.assertFalse((self.a / 'moved').exists())

    def test_copy_supports_legitimate_source_and_destination_links(self):
        files = self.files()
        os.symlink(self.b / 'keep', self.a / 'destination-link')
        (self.a / 'source').write_bytes(b'copy-through-authorized-link')
        files.copy(str(self.a / 'source'), str(self.a / 'destination-link'))
        self.assertEqual((self.b / 'keep').read_bytes(), b'copy-through-authorized-link')
        (self.a / 'tree').mkdir()
        os.symlink(self.b / 'keep', self.a / 'tree/linked-file')
        files.copy(str(self.a / 'tree'), str(self.b / 'copied-tree'))
        self.assertEqual((self.b / 'copied-tree/linked-file').read_bytes(), b'copy-through-authorized-link')

    def test_scope_escape_and_changed_scope_are_denied(self):
        files = self.files()
        os.symlink(self.outside, self.a / 'escape')
        for path in (self.outside / 'keep', self.a / '../outside/keep', self.a / 'escape/keep'):
            with self.assertRaises(OSError):
                files.open(str(path))
        self.records['restricted']['allowedRoots'] = [str(self.a)]
        self.save()
        with self.assertRaises(OSError):
            files.write(str(self.b / 'keep'), io.BytesIO(b'changed'))
        self.assertEqual((self.b / 'keep').read_bytes(), b'sentinel')
        self.assertEqual((self.outside / 'keep').read_bytes(), b'sentinel')

    def test_final_symlink_swap_at_actual_open_cannot_escape(self):
        files = self.files()
        native = broker.openat2
        def racing_open(fd, name, flags, mode=0, resolve=broker.BENEATH | broker.NO_MAGICLINKS):
            if name == 'keep':
                (self.a / 'keep').rename(self.a / 'original')
                os.symlink(self.outside / 'keep', self.a / 'keep')
            return native(fd, name, flags, mode, resolve)
        broker.openat2 = racing_open
        try:
            with self.assertRaises(OSError):
                files.write(str(self.a / 'keep'), io.BytesIO(b'changed'))
        finally:
            broker.openat2 = native
        self.assertEqual((self.outside / 'keep').read_bytes(), b'sentinel')
        self.assertEqual((self.a / 'original').read_bytes(), b'sentinel')

    def test_parent_swap_between_resolution_and_kernel_lookup(self):
        for operation in ('read', 'write', 'mkdir', 'move', 'remove', 'copy', 'list'):
            with self.subTest(operation=operation):
                files = self.files()
                sub = self.a / operation
                sub.mkdir()
                (sub / 'keep').write_text('sentinel')
                native = broker.openat2
                raced = False
                def racing_open(fd, name, flags, mode=0, resolve=broker.BENEATH | broker.NO_MAGICLINKS):
                    nonlocal raced
                    if not raced and (name == operation or name.startswith(operation + '/')):
                        raced = True
                        sub.rename(self.a / (operation + '-old'))
                        os.symlink(self.outside, sub)
                    return native(fd, name, flags, mode, resolve)
                broker.openat2 = racing_open
                try:
                    with self.assertRaises(OSError):
                        if operation == 'read': files.open(str(sub / 'keep'))
                        elif operation == 'write': files.write(str(sub / 'keep'), io.BytesIO(b'changed'))
                        elif operation == 'mkdir': files.mkdir(str(sub / 'new'))
                        elif operation == 'move': files.move(str(sub / 'keep'), str(self.b / 'moved'))
                        elif operation == 'remove': files.remove(str(sub / 'keep'))
                        elif operation == 'copy': files.copy(str(sub / 'keep'), str(self.b / 'copied'))
                        else: files.entries(str(sub))
                finally:
                    broker.openat2 = native
                self.assertTrue(raced)
                self.assertEqual((self.outside / 'keep').read_text(), 'sentinel')
                self.assertFalse((self.outside / 'new').exists())

    def test_open_file_remains_original_object_after_rename(self):
        files = self.files()
        fd = files.open(str(self.a / 'keep'))
        (self.a / 'keep').rename(self.a / 'original')
        os.symlink(self.outside / 'keep', self.a / 'keep')
        self.assertEqual(os.read(fd, 100), b'sentinel')
        self.assertEqual((self.outside / 'keep').read_text(), 'sentinel')

    def test_revocation_between_stream_chunks_stops_writes(self):
        files = self.files()
        owner = self
        class Input:
            calls = 0
            def read(self, _):
                self.calls += 1
                owner.records['restricted']['revoked'] = True
                owner.save()
                return b'not-authorized'
        with self.assertRaises(OSError):
            files.write(str(self.a / 'new'), Input())
        self.assertEqual((self.a / 'new').read_bytes(), b'')

    def test_real_concurrent_parent_replacements_never_write_external_sentinel(self):
        directory = self.a / 'racing'
        old = self.a / 'racing-old'
        directory.mkdir()
        (directory / 'keep').write_text('inside')
        stop = threading.Event()
        def replace():
            while not stop.is_set():
                try:
                    directory.rename(old)
                    os.symlink(self.outside, directory)
                    directory.unlink()
                    old.rename(directory)
                except OSError:
                    pass
        thread = threading.Thread(target=replace)
        files = self.files()
        thread.start()
        try:
            for _ in range(200):
                try:
                    files.write(str(directory / 'keep'), io.BytesIO(b'fixture'))
                except OSError:
                    pass
        finally:
            stop.set(); thread.join()
        self.assertEqual((self.outside / 'keep').read_text(), 'sentinel')

    def test_execute_only_parent_preserves_os_file_access(self):
        if os.geteuid() == 0:
            self.skipTest('root bypasses Unix directory permissions')
        self.a.chmod(0o100)
        try:
            files = self.files()
            self.assertEqual(os.read(files.open(str(self.a / 'keep')), 100), b'sentinel')
            with self.assertRaises(OSError):
                files.entries(str(self.a))
        finally:
            self.a.chmod(0o700)

    def upload_fixture(self):
        private = self.base / 'upload-tmp'
        private.mkdir()
        source = private / 'incoming'
        source.write_bytes(bytes(range(256)) * 4096)
        files = self.files()
        files.request['uploadDirectory'] = str(private)
        return files, source

    def test_upload_batch_contents_overwrite_empty_and_bounded_descriptors(self):
        files, source = self.upload_fixture()
        (self.a / 'uploaded').write_bytes(b'old' * 1000000)
        initial = len(files.fds)
        files.upload_many([{'source': str(source), 'target': str(self.a / 'uploaded')}] * 100)
        self.assertEqual((self.a / 'uploaded').read_bytes(), source.read_bytes())
        self.assertEqual(len(files.fds), initial)
        source.write_bytes(b'')
        files.upload_many([{'source': str(source), 'target': str(self.a / 'uploaded')}])
        self.assertEqual((self.a / 'uploaded').read_bytes(), b'')

    def test_upload_fallback_after_partial_kernel_copy(self):
        files, source = self.upload_fixture()
        native = os.copy_file_range
        calls = 0
        def copy(source_fd, target_fd, count):
            nonlocal calls
            calls += 1
            if calls == 1:
                return native(source_fd, target_fd, 123)
            raise OSError(broker.errno.EXDEV, 'different filesystem')
        with patch.object(os, 'copy_file_range', copy):
            files.upload(str(source), str(self.a / 'uploaded'))
        self.assertEqual((self.a / 'uploaded').read_bytes(), source.read_bytes())

    def test_upload_zero_copy_result_falls_back_without_losing_data(self):
        files, source = self.upload_fixture()
        with patch.object(os, 'copy_file_range', return_value=0):
            files.upload(str(source), str(self.a / 'uploaded'))
        self.assertEqual((self.a / 'uploaded').read_bytes(), source.read_bytes())

    def test_upload_revocation_between_kernel_chunks_and_batch_files(self):
        files, source = self.upload_fixture()
        native = os.copy_file_range
        def copy(source_fd, target_fd, count):
            result = native(source_fd, target_fd, count)
            self.records['restricted']['revoked'] = True
            self.save()
            return result
        initial = len(files.fds)
        with patch.object(os, 'copy_file_range', copy), self.assertRaises(PermissionError):
            files.upload_many([{'source': str(source), 'target': str(self.a / name)} for name in ('first', 'second')])
        self.assertEqual((self.a / 'first').stat().st_size, 262144)
        self.assertFalse((self.a / 'second').exists())
        self.assertEqual(len(files.fds), initial)

    def test_upload_rejects_outside_and_substituted_source(self):
        files, source = self.upload_fixture()
        with self.assertRaises(PermissionError):
            files.upload(str(source), str(self.outside / 'keep'))
        source.unlink()
        source.symlink_to(self.outside / 'keep')
        with self.assertRaises(OSError):
            files.upload(str(source), str(self.a / 'uploaded'))
        self.assertEqual((self.outside / 'keep').read_bytes(), b'sentinel')
        self.assertFalse((self.a / 'uploaded').exists())

    def test_upload_directory_creation_is_confined_and_reuses_existing_folders(self):
        files = self.files()
        initial = len(files.fds)
        files.upload_directories(str(self.a), ['project/nested/empty', 'project/nested', 'project/other'])
        self.assertTrue((self.a / 'project/nested/empty').is_dir())
        self.assertEqual(len(files.fds), initial)
        os.symlink(self.outside, self.a / 'escape')
        with self.assertRaises(OSError):
            files.upload_directories(str(self.a), ['escape/new'])
        self.assertFalse((self.outside / 'new').exists())
        self.assertEqual(len(files.fds), initial)
        for path in ('../outside/new', '/absolute', 'project//empty'):
            with self.assertRaises(OSError):
                files.upload_directories(str(self.a), [path])

    def test_upload_provenance_is_private_and_never_follows_substituted_links(self):
        private = self.base / 'upload-tmp'
        private.mkdir(mode=0o700)
        source = private / 'synthetic-upload'
        source.write_bytes(b'upload')
        files = self.files()
        files.request['uploadDirectory'] = str(private)
        fd = files.open_upload(str(source))
        source.rename(private / 'original')
        os.symlink(self.outside / 'keep', source)
        self.assertEqual(os.read(fd, 100), b'upload')
        with self.assertRaises(OSError):
            files.open_upload(str(source))
        source.unlink()
        private.rename(self.base / 'upload-old')
        os.symlink(self.outside, private)
        with self.assertRaises(OSError):
            files.open_upload(str(private / 'keep'))
        self.assertEqual((self.outside / 'keep').read_text(), 'sentinel')

    def test_cross_volume_move(self):
        if not Path('/dev/shm').is_dir() or os.stat('/dev/shm').st_dev == os.stat(self.a).st_dev:
            self.skipTest('second writable volume unavailable')
        with tempfile.TemporaryDirectory(prefix='fm-volume-', dir='/dev/shm') as volume:
            self.records['restricted']['allowedRoots'].append(volume)
            self.save()
            files = self.files()
            files.move(str(self.a / 'keep'), volume + '/moved')
            self.assertEqual(Path(volume + '/moved').read_bytes(), b'sentinel')
            self.assertFalse((self.a / 'keep').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)


