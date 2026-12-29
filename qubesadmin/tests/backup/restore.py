# -*- encoding: utf8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License as published by
# the Free Software Foundation; either version 2.1 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License along
# with this program; if not, see <http://www.gnu.org/licenses/>.

# pylint: disable=missing-docstring,protected-access

import functools
import io
import multiprocessing
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import qubesadmin.exc
import qubesadmin.tests
from qubesadmin.backup import BackupVM
from qubesadmin.backup.restore import BackupRestore, BackupCanceledError, \
    ExtractWorker3, QUEUE_FINISHED


class StopRestore(Exception):
    pass


def tar_archive(name, data):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w') as archive:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return output.getvalue()


def import_and_fail(stream):
    stream.read()
    raise qubesadmin.exc.QubesException('import failed')


class TC_00_BackupRestore(qubesadmin.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        tmpdir = tempfile.TemporaryDirectory()  # pylint: disable=R1732
        self.addCleanup(tmpdir.cleanup)
        patches = [
            mock.patch.object(BackupRestore, '_retrieve_backup_header'),
            mock.patch.object(BackupRestore, '_process_qubes_xml'),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.restore = BackupRestore(self.app, '/backup/location', None,
            'qubes', tmpdir=tmpdir.name)
        self.restore.header_data.version = 4

    def test_000_size_limits(self):
        with mock.patch.object(self.restore, '_start_retrieval_process',
                side_effect=StopRestore) as mock_retrieve:
            with self.assertRaises(StopRestore):
                self.restore._restore_vm_data(['vm1/', 'vm2/'],
                    300 * 1024 * 1024, 4000 * 1024 * 1024, {})
        # 4000 MiB of volumes, + 10% + 10 MiB per qube
        mock_retrieve.assert_called_once_with(
            ['vm1/', 'vm2/'], '128', 4420 * 1024 * 1024)

    def test_001_size_limits_ignored(self):
        self.restore.options.ignore_size_limit = True
        with mock.patch.object(self.restore, '_start_retrieval_process',
                side_effect=StopRestore) as mock_retrieve:
            with self.assertRaises(StopRestore):
                self.restore._restore_vm_data(['vm1/', 'vm2/'],
                    300 * 1024 * 1024, 4000 * 1024 * 1024, {})
        mock_retrieve.assert_called_once_with(['vm1/', 'vm2/'], '0', 0)

    def test_002_max_size(self):
        vm = BackupVM()
        vm.size = '1000'
        vm.max_size = 5000
        self.assertEqual(BackupRestore.VMToRestore(vm).max_size, 5000)
        # no volume sizes (dom0, old backup format): use the recorded size
        vm.max_size = 0
        self.assertEqual(BackupRestore.VMToRestore(vm).max_size, 1000)

    def restore_do_with_error(self, error):
        patches = [
            mock.patch.object(self.restore, 'check_disk_space'),
            mock.patch.object(self.restore, 'restore_info_verify',
                side_effect=lambda info: info),
            mock.patch.object(self.restore, '_restore_vms_metadata'),
            mock.patch.object(self.restore, '_restore_vm_data',
                side_effect=error),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.restore.restore_do({})

    def test_020_restore_do_extract_error(self):
        with self.assertRaisesRegex(qubesadmin.exc.QubesException,
                'Error extracting data.*retrieved backup exceed'):
            self.restore_do_with_error(qubesadmin.exc.QubesException(
                'retrieved backup exceed size or file count limit'))

    def test_021_restore_do_extract_error_verify_only(self):
        self.restore.options.verify_only = True
        with self.assertRaisesRegex(qubesadmin.exc.QubesException,
                '^some error$'):
            self.restore_do_with_error(
                qubesadmin.exc.QubesException('some error'))

    def test_022_restore_do_canceled(self):
        self.restore.canceled = True
        with self.assertRaises(BackupCanceledError):
            self.restore_do_with_error(
                BackupCanceledError('Restore canceled'))

    def test_023_restore_do_success(self):
        self.restore_do_with_error(None)

    def run_extract_worker(self, files, handlers):
        queue = multiprocessing.Queue()
        for name, data in files:
            path = os.path.join(self.restore.tmpdir, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as archive:
                archive.write(data)
            queue.put(path)
        queue.put(QUEUE_FINISHED)
        worker = ExtractWorker3(queue, self.restore.tmpdir, '', False,
            progress_callback=None, handlers=handlers)
        worker.start()
        worker.join(60)
        if worker.is_alive():
            worker.terminate()
            worker.join()
            self.fail('extraction worker did not finish')
        return worker.exitcode

    def test_030_extract_broken_archive(self):
        imported = os.path.join(self.restore.tmpdir, 'imported')
        save = BackupRestore._save_qubes_xml
        exitcode = self.run_extract_worker([
            ('vm1/private.img.000', b'not a tar archive'),
            ('vm2/private.img.000', tar_archive('vm2/private.img', b'data')),
        ], {'vm1/private.img': functools.partial(save, os.devnull),
            'vm2/private.img': functools.partial(save, imported)})
        self.assertEqual(exitcode, 1)
        # the archive after the broken one is still imported
        with open(imported, 'rb') as imported_file:
            self.assertEqual(imported_file.read(), b'data')

    def test_031_extract_import_failed(self):
        # dom0 home of an uncompressed backup is extracted with "cat"
        exitcode = self.run_extract_worker(
            [('dom0-home/user.000', tar_archive('user/file', b'data'))],
            {'dom0-home/user': import_and_fail})
        self.assertEqual(exitcode, 1)

    def encrypt_chunk(self, chunk, dest):
        """Encrypt a chunk named *chunk* to the file *dest*"""
        tmp, backup_id = self.restore.tmpdir, 'id'
        with open(tmp + '/plain', 'wb') as plain:
            plain.write(tar_archive('vm1/notes', b'new data'))
        subprocess.run(['scrypt', 'enc', '-P', '-t', '0.1', tmp + '/plain',
            dest], input=f'{backup_id}!{chunk}!qubes'.encode(),
            check=True, capture_output=True)
        self.restore.header_data.backup_id = backup_id

    def restore_local_archive(self, verify_only, symlink_to=None):
        """Restore a local v4 backup with one chunk; the archive has a
        symlink to *symlink_to* instead of the decrypted chunk, if given"""
        tmp, chunk = self.restore.tmpdir, 'vm1/notes.000'
        self.encrypt_chunk(chunk, tmp + '/plain.enc')
        with tarfile.open(tmp + '/backup.bin', 'w') as archive:
            archive.add(tmp + '/plain.enc', chunk + '.enc')
            if symlink_to:
                link = tarfile.TarInfo(chunk)
                link.type, link.linkname = tarfile.SYMTYPE, symlink_to
                archive.addfile(link)
        self.restore.backup_location = tmp + '/backup.bin'
        self.restore.header_data.hmac_algorithm = 'scrypt'
        self.restore.header_data.encrypted = True
        self.restore.header_data.compressed = False
        self.restore.header_data.compression_filter = 'gzip'
        self.restore.options.verify_only = verify_only
        real_verify = self.restore._verify_and_decrypt

        def verify_after_extract(*args):
            # let tar create the symlink before the chunk is decrypted
            self.restore.processes_to_kill_on_cancel[-1].wait()
            return real_verify(*args)

        with mock.patch.object(self.restore, '_verify_and_decrypt',
                verify_after_extract):
            self.restore._restore_vm_data(['vm1/'], 0, 0, {'vm1/notes':
                functools.partial(BackupRestore._save_qubes_xml,
                    tmp + '/restored')})

    @unittest.skipUnless(shutil.which('scrypt'), 'scrypt not installed')
    def test_040_local_archive(self):
        self.restore_local_archive(False)
        with open(self.restore.tmpdir + '/restored', 'rb') as restored:
            self.assertEqual(restored.read(), b'new data')

    @unittest.skipUnless(shutil.which('scrypt'), 'scrypt not installed')
    def test_041_local_archive_symlink(self):
        base_tmpdir = self.restore.tmpdir
        for verify_only in (True, False):
            # tar -k keeps files from the previous run, so start afresh
            self.restore.tmpdir = tempfile.mkdtemp(dir=base_tmpdir)
            victim = self.restore.tmpdir + '/victim'
            with open(victim, 'wb') as victim_file:
                victim_file.write(b'original')
            with self.assertRaises(qubesadmin.exc.QubesException):
                self.restore_local_archive(verify_only, victim)
            with open(victim, 'rb') as victim_file:
                self.assertEqual(victim_file.read(), b'original')

    @unittest.skipUnless(shutil.which('scrypt'), 'scrypt not installed')
    def test_042_local_archive_dir_symlink(self):
        tmp = self.restore.tmpdir
        victim_dir = tmp + '/victim-dir'
        os.mkdir(victim_dir)
        self.encrypt_chunk('vm1/notes.000', victim_dir + '/notes.000.enc')
        os.symlink(victim_dir, tmp + '/vm1')
        with self.assertRaises(qubesadmin.exc.QubesException):
            self.restore._verify_and_decrypt('vm1/notes.000.enc')
        self.assertEqual(os.listdir(victim_dir), ['notes.000.enc'])
        # the same chunk in a real directory is decrypted
        os.unlink(tmp + '/vm1')
        os.rename(victim_dir, tmp + '/vm1')
        self.assertEqual(
            self.restore._verify_and_decrypt('vm1/notes.000.enc'),
            'vm1/notes.000')
        self.assertEqual(os.listdir(tmp + '/vm1'), ['notes.000'])

    @unittest.skipUnless(shutil.which('scrypt'), 'scrypt not installed')
    def test_043_invalid_chunk_path(self):
        # a valid chunk, encrypted for the name that is used to reach it
        tmp = self.restore.tmpdir + '/restore'
        os.makedirs(tmp + '/vm1')
        self.restore.tmpdir = tmp
        for name in ('vm1/../notes.000.enc', 'vm1/./notes.000.enc',
                '../notes.000.enc', 'vm1//notes.000.enc', '/notes.000.enc'):
            with self.subTest(name):
                chunk = os.path.normpath(os.path.join(tmp, name.lstrip('/')))
                self.encrypt_chunk(name[:-len('.enc')], chunk)
                with self.assertRaises(qubesadmin.exc.QubesException):
                    self.restore._verify_and_decrypt(name)
                self.assertFalse(os.path.exists(chunk[:-len('.enc')]))
