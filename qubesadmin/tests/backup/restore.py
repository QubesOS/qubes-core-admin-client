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
import gzip
import io
import multiprocessing
import os
import subprocess
import tarfile
import tempfile
from unittest import mock

import qubesadmin.backup.core2
import qubesadmin.backup.core3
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


def tar_dir_archive(dirname, files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w') as archive:
        info = tarfile.TarInfo(dirname + '/.')
        info.type = tarfile.DIRTYPE
        # tar applies this mode to the extracted directory; the default
        # 0o644 leaves it unsearchable when the tests do not run as root
        info.mode = 0o755
        archive.addfile(info)
        for name, data in files:
            info = tarfile.TarInfo(dirname + '/./' + name)
            if isinstance(data, tuple):
                info.type = data[0]
                info.linkname = data[1]
                archive.addfile(info)
            else:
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

    @staticmethod
    def qubes_xml_v4(backup_path):
        return (
            '<qubes><labels>'
            '<label color="0xcc0000" id="label-1">red</label>'
            '</labels><properties/><domains>'
            '<domain id="domain-1" class="AppVM"><properties>'
            '<property name="name">test-vm</property>'
            '<property name="label">label-1</property>'
            '</properties><features>'
            '<feature name="backup-content">True</feature>'
            '<feature name="backup-path">{}</feature>'
            '</features><devices class="pci"/><tags/></domain>'
            '</domains></qubes>'.format(backup_path))

    @staticmethod
    def qubes_xml_v3(backup_path):
        return (
            '<QubesVmCollection default_template="none">'
            '<QubesAppVm backup_content="True" backup_path="{}" '
            'qid="1" label="red" name="test-vm" template_qid="none"/>'
            '</QubesVmCollection>'.format(backup_path))

    def check_invalid_backup_paths(self, xml_builder, parser):
        for backup_path in ('--totals', '--checkpoint-action=exec=true',
                '../foo', '/etc/passwd', 'vm1/../vm2', '', 'vm1\n',
                'dom0-home/..', 'dom0-home/.', 'dom0-home/-dash',
                'appvms/..', 'appvms/.', 'appvms/-dash',
                'servicevms/..', 'vm-templates/..'):
            with tempfile.NamedTemporaryFile('w', encoding='utf-8') \
                    as qubes_xml:
                qubes_xml.write(xml_builder(backup_path))
                qubes_xml.flush()
                with self.assertRaises(qubesadmin.exc.QubesValueError,
                        msg=repr(backup_path)):
                    parser(qubes_xml.name)

    def test_040_invalid_backup_path_v4(self):
        self.check_invalid_backup_paths(
            self.qubes_xml_v4, qubesadmin.backup.core3.Core3Qubes)

    def test_041_invalid_backup_path_v3(self):
        self.check_invalid_backup_paths(
            self.qubes_xml_v3, qubesadmin.backup.core2.Core2Qubes)

    def test_042_valid_backup_path(self):
        for backup_path in ('vm1', 'vm1/', 'dom0-home', 'dom0-home/',
                'dom0-home/user', 'appvms/test-work', 'appvms/_name',
                'servicevms/test-net', 'vm-templates/test-template'):
            with tempfile.NamedTemporaryFile('w', encoding='utf-8') \
                    as qubes_xml:
                qubes_xml.write(self.qubes_xml_v4(backup_path))
                qubes_xml.flush()
                backup_app = qubesadmin.backup.core3.Core3Qubes(
                    qubes_xml.name)
            self.assertEqual(backup_app.domains['test-vm'].backup_path,
                backup_path)

    def test_043_tar1_member_separator(self):
        backup_file = os.path.join(self.restore.tmpdir, 'backup-file')
        with open(backup_file, 'wb') as backup_stream:
            backup_stream.write(b'')
        self.restore.backup_location = backup_file
        with mock.patch('qubesadmin.backup.restore.subprocess.Popen') \
                as mock_popen:
            self.restore._start_retrieval_process(
                ['vm1/', 'vm2/'], '0', 0)
        cmd = mock_popen.call_args[0][0]
        self.assertEqual(cmd[cmd.index('-C') + 2:],
            ['--', 'vm1/', 'vm2/'])

    def save_to(self, path):
        def handler(stream):
            with open(path, 'wb') as output:
                output.write(stream.read())
        return handler

    def run_worker(self, archive_path, archive, *, compressed=False):
        os.makedirs(os.path.dirname(archive_path), exist_ok=True)
        with open(archive_path, 'wb') as archive_file:
            archive_file.write(archive)
        queue = multiprocessing.Queue()
        queue.put(archive_path)
        queue.put(QUEUE_FINISHED)
        output_path = os.path.join(self.restore.tmpdir, 'imported')
        worker = ExtractWorker3(queue, self.restore.tmpdir, '', False,
            progress_callback=None, compressed=compressed,
            compression_filter='gzip',
            handlers={'vm1/notes.txt': self.save_to(output_path)})
        old_cwd = os.getcwd()
        try:
            with mock.patch(
                    'qubesadmin.backup.restore.subprocess.Popen',
                    wraps=subprocess.Popen) as mock_popen:
                worker.__run__()
        finally:
            os.chdir(old_cwd)
        tar_cmds = [call.args[0] for call in mock_popen.call_args_list
            if call.args[0][0] == 'tar']
        imported = None
        if os.path.exists(output_path):
            with open(output_path, 'rb') as output:
                imported = output.read()
        return worker, tar_cmds, imported

    def test_044_tar2_member_separator(self):
        worker, tar_cmds, imported = self.run_worker(
            os.path.join(self.restore.tmpdir, 'vm1', '..000'),
            tar_dir_archive('vm1', [('notes.txt', b'data')]))
        self.assertFalse(worker.extract_failed)
        self.assertEqual(imported, b'data')
        self.assertEqual(tar_cmds, [['tar', '-x', '--', 'vm1/.']])

    def test_045_tar2_compressed(self):
        cases = [
            (os.path.join('vm1', 'notes.txt.000'),
                gzip.compress(tar_archive('vm1/notes.txt', b'data')),
                ['tar', '-xvvO', '--use-compress-program=gzip', '--',
                    'vm1/notes.txt']),
            (os.path.join('vm1', '..000'),
                gzip.compress(tar_dir_archive('vm1',
                    [('notes.txt', b'data')])),
                ['tar', '-x', '--use-compress-program=gzip', '--', 'vm1/.']),
        ]
        for name, archive, expected_cmd in cases:
            with self.subTest(name=name):
                worker, tar_cmds, imported = self.run_worker(
                    os.path.join(self.restore.tmpdir, name), archive,
                    compressed=True)
                self.assertFalse(worker.extract_failed)
                self.assertEqual(imported, b'data')
                self.assertEqual(tar_cmds, [expected_cmd])

    def run_handle_dir(self, dirname, handlers):
        worker = ExtractWorker3(multiprocessing.Queue(), self.restore.tmpdir,
            '', False, progress_callback=None, handlers=handlers)
        old_cwd = os.getcwd()
        try:
            os.chdir(self.restore.tmpdir)
            worker.handle_dir(dirname)
        finally:
            os.chdir(old_cwd)
        return worker

    def test_046_handle_dir_refuses_symlink(self):
        secret = os.path.join(self.restore.tmpdir, 'secret')
        with open(secret, 'wb') as secret_file:
            secret_file.write(b'secret')
        os.mkdir(os.path.join(self.restore.tmpdir, 'vm1'))
        os.symlink(secret, os.path.join(self.restore.tmpdir, 'vm1',
            'notes.txt'))
        imported = []
        worker = self.run_handle_dir('vm1', {
            'vm1/notes.txt': lambda stream: imported.append(stream.read())})
        self.assertEqual(imported, [])
        self.assertTrue(worker.extract_failed)
        with open(secret, 'rb') as secret_file:
            self.assertEqual(secret_file.read(), b'secret')

    def test_047_handle_dir_refuses_dir_symlink(self):
        outside = os.path.join(self.restore.tmpdir, 'outside')
        os.mkdir(outside)
        victim = os.path.join(outside, 'notes.txt')
        with open(victim, 'wb') as victim_file:
            victim_file.write(b'secret')
        os.mkdir(os.path.join(self.restore.tmpdir, 'appvms'))
        os.symlink(outside, os.path.join(self.restore.tmpdir, 'appvms',
            'victim'))
        imported = []
        worker = self.run_handle_dir('appvms', {
            'appvms/victim/notes.txt': lambda stream: imported.append(
                stream.read())})
        self.assertEqual(imported, [])
        self.assertTrue(worker.extract_failed)
        with open(victim, 'rb') as victim_file:
            self.assertEqual(victim_file.read(), b'secret')

    def test_048_handle_dir_refuses_non_regular(self):
        os.makedirs(os.path.join(self.restore.tmpdir, 'vm1', 'notes.txt'))
        os.mkfifo(os.path.join(self.restore.tmpdir, 'vm1', 'private.img'))
        imported = []
        worker = self.run_handle_dir('vm1', {
            'vm1/notes.txt': lambda stream: imported.append(stream.read()),
            'vm1/private.img': lambda stream: imported.append(
                stream.read())})
        self.assertEqual(imported, [])
        self.assertTrue(worker.extract_failed)

    def test_049_handle_dir_refusal_exitcode(self):
        archive_path = os.path.join(self.restore.tmpdir, 'vm1', '..000')
        os.makedirs(os.path.dirname(archive_path), exist_ok=True)
        os.mkfifo(os.path.join(self.restore.tmpdir, 'vm1', 'private.img'))
        queue = multiprocessing.Queue()
        queue.put(archive_path)
        queue.put(QUEUE_FINISHED)
        with open(archive_path, 'wb') as archive:
            archive.write(tar_dir_archive('vm1', [
                ('notes.txt', b'data')]))
        output_path = os.path.join(self.restore.tmpdir, 'imported')
        worker = ExtractWorker3(queue, self.restore.tmpdir, '', False,
            progress_callback=None, handlers={
                'vm1/notes.txt': self.save_to(output_path),
                'vm1/private.img': self.save_to(output_path)})
        worker.start()
        worker.join(60)
        if worker.is_alive():
            worker.terminate()
            worker.join()
            self.fail('extraction worker did not finish')
        self.assertEqual(worker.exitcode, 1)
        with open(output_path, 'rb') as output:
            self.assertEqual(output.read(), b'data')
