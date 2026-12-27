# -*- encoding: utf8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2017 Marek Marczykowski-Górecki
#                               <marmarek@invisiblethingslab.com>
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

from unittest import mock

import qubesadmin.tests
import qubesadmin.device_protocol
import qubesadmin.devices
import qubesadmin.exc

from qubesadmin.device_protocol import (
    DeviceAssignment, DeviceInfo, UnknownDevice,
    AssignmentMode)
from qubesadmin.events import EventsDispatcher

serialized_test_device = (
    b"0\0dev1 port_id='dev1' devclass='test' vendor='itl' product='test-device'"
    b" manufacturer='itl' backend_domain='test-vm' interfaces='?******' ")


class TC_00_DeviceCollection(qubesadmin.tests.QubesTestCase):
    def setUp(self):
        super().setUp()
        self.app.expected_calls[('dom0', 'admin.vm.List', None, None)] = \
            b'0\0test-vm class=AppVM state=Running\n' \
            b'test-vm2 class=AppVM state=Running\n' \
            b'test-vm3 class=AppVM state=Running\n'
        self.vm = self.app.domains['test-vm']

    def test_000_available(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Available', None, None)] = \
            b'0\0dev1\n'
        devices = list(self.vm.devices['test'].get_exposed_devices())
        self.assertEqual(len(devices), 1)
        dev = devices[0]
        self.assertIsInstance(dev, DeviceInfo)
        self.assertEqual(dev.backend_domain, self.vm)
        self.assertEqual(dev.port_id, 'dev1')
        self.assertEqual(
            dev.description, '?******: unknown vendor unknown test device')
        self.assertEqual(dev.data, {})
        self.assertEqual(str(dev.port), 'test-vm:dev1')
        self.assertAllCalled()

    def test_001_available_desc(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Available', None, None)] = \
            serialized_test_device + b'\n'
        devices = list(self.vm.devices['test'].get_exposed_devices())
        self.assertEqual(len(devices), 1)
        dev = devices[0]
        self.assertIsInstance(dev, DeviceInfo)
        self.assertEqual(dev.backend_domain, self.vm)
        self.assertEqual(dev.port_id, 'dev1')
        self.assertEqual(dev.description, '?******: itl test-device')
        self.assertEqual(dev.data, {})
        self.assertEqual(str(dev.port), 'test-vm:dev1')

    def test_002_available_options(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Available', None, None)] = \
            serialized_test_device + b"_ro='True' _other='123'\n"
        devices = list(self.vm.devices['test'].get_exposed_devices())
        self.assertEqual(len(devices), 1)
        dev = devices[0]
        self.assertIsInstance(dev, DeviceInfo)
        self.assertEqual(dev.backend_domain, self.vm)
        self.assertEqual(dev.port_id, 'dev1')
        self.assertEqual(dev.description, '?******: itl test-device')
        self.assertEqual(dev.data, {'ro': 'True', 'other': '123'})
        self.assertEqual(str(dev.port), 'test-vm:dev1')
        self.assertAllCalled()

    def test_010_getitem(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Available', None, None)] = \
            serialized_test_device + b"\n"
        dev = self.vm.devices['test']['dev1']
        self.assertIsInstance(dev, DeviceInfo)
        self.assertEqual(dev.backend_domain, self.vm)
        self.assertEqual(dev.port_id, 'dev1')
        self.assertEqual(dev.description, '?******: itl test-device')
        self.assertEqual(dev.data, {})
        self.assertEqual(str(dev.port), 'test-vm:dev1')
        self.assertAllCalled()

    def test_011_getitem_missing(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Available', None, None)] = \
            serialized_test_device + b"\n"
        dev = self.vm.devices['test']['dev2']
        self.assertIsInstance(dev, UnknownDevice)
        self.assertEqual(dev.backend_domain, self.vm)
        self.assertEqual(dev.port_id, 'dev2')
        self.assertEqual(dev.description,
                         '?******: unknown vendor unknown test device')
        self.assertEqual(dev.data, {})
        self.assertEqual(str(dev.port), 'test-vm:dev2')
        self.assertAllCalled()

    def test_020_attach(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm'")] = \
            b'0\0'
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign)
        self.assertAllCalled()

    def test_021_attach_options(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm' _ro='True' "
             b"_something='value'")] = b'0\0'
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        assign.options['ro'] = True
        assign.options['something'] = 'value'
        self.vm.devices['test'].attach(assign)
        self.assertAllCalled()

    def test_022_attach_force_detaches_the_current_holder(self):
        self.app._deviceclass_properties_cache = {
            'test': {'exclusive': 'True'}}
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = [
                b"0\0dev1 attachment='test-vm3'\n",
                b"0\0dev1\n"]
        self.app.expected_calls[
            ('test-vm3', 'admin.vm.device.test.Detach',
             'test-vm2+dev1+_', None)] = b'0\0'
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm' _force='yes'")] = b'0\0'

        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign, force=True)
        self.assertAllCalled()

    def test_023_attach_force_detaches_nothing_when_free(self):
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = \
            b'0\0dev1\n'
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm' _force='yes'")] = b'0\0'

        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign, force=True)
        # no Detach call is expected at all
        self.assertAllCalled()

    def test_024_attach_force_does_not_detach_from_the_target(self):
        # already where this attach wants it, nothing to do
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = \
            b"0\0dev1 attachment='test-vm'\n"

        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign, force=True)
        self.assertAllCalled()

    def test_025_attach_force_does_not_leak_into_the_assignment(self):
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = \
            b'0\0dev1\n'
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm' _force='yes'")] = b'0\0'

        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign, force=True)

        self.assertNotIn('force', assign.options)
        self.assertAllCalled()

    def test_026_attach_required(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='required' "
             b"frontend_domain='test-vm'")] = b'0\0'
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test',
            mode='required')
        self.vm.devices['test'].attach(assign)
        self.assertAllCalled()

    def test_027_attach_required_options(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='required' "
             b"frontend_domain='test-vm' _ro='True'")] = b'0\0'
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test',
            mode='required')
        assign.options['ro'] = True
        self.vm.devices['test'].attach(assign)
        self.assertAllCalled()

    def test_028_attach_force_keeps_the_holder_of_shared_class(self):
        # a shared class can be attached to many qubes at once
        self.app._deviceclass_properties_cache = {
            'test': {'exclusive': 'False'}}
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = \
            b"0\0dev1 attachment='test-vm3'\n"
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm' _force='yes'")] = b'0\0'

        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign, force=True)
        # no Detach call is expected
        self.assertAllCalled()

    def test_029_attach_force_detaches_the_holder_of_unknown_class(self):
        self.app._deviceclass_properties_cache = {'test': {}}
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = [
                b"0\0dev1 attachment='test-vm3'\n",
                b"0\0dev1\n"]
        self.app.expected_calls[
            ('test-vm3', 'admin.vm.device.test.Detach',
             'test-vm2+dev1+_', None)] = b'0\0'
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm' _force='yes'")] = b'0\0'

        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign, force=True)
        self.assertAllCalled()

    def test_030_attach_manual_not_supported(self):
        self.app._deviceclass_properties_cache = {
            'test': {'assignment_modes': 'required'}}
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test',
            mode='required')
        with self.assertRaises(qubesadmin.exc.QubesValueError) as exc:
            self.vm.devices['test'].attach(assign)
        self.assertIn('cannot be attached manually', str(exc.exception))

    def test_031_detach(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Detach', 'test-vm2+dev1+_',
             None)] = b'0\0'
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].detach(assign)
        self.assertAllCalled()

    def test_040_dedicated(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attached', None, None)] = \
            (b"0\0test-vm2+dev1 backend_domain='test-vm2' port_id='dev1' "
             b"mode='manual' devclass='test' "
             b"frontend_domain='test-vm'\n")
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Assigned', None, None)] = \
            (b"0\0test-vm3+dev2 backend_domain='test-vm3' devclass='test' "
             b"port_id='dev2' mode='required' "
             b"frontend_domain='test-vm'\n")
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = \
            b"0\0dev1 description='desc'\n"
        self.app.expected_calls[
            ('test-vm3', 'admin.vm.device.test.Available', None, None)] = \
            b"0\0dev2 description='desc'\n"
        dedicated = sorted(list(
            self.vm.devices['test'].get_dedicated_devices()))
        self.assertEqual(len(dedicated), 2)
        self.assertIsInstance(dedicated[0], DeviceAssignment)
        self.assertEqual(dedicated[0].backend_domain,
                         self.app.domains['test-vm2'])
        self.assertEqual(dedicated[0].port_id, 'dev1')
        self.assertEqual(dedicated[0].frontend_domain,
                         self.app.domains['test-vm'])
        self.assertEqual(dedicated[0].options, {})
        self.assertEqual(dedicated[0].devclass, 'test')
        self.assertEqual(dedicated[0].device,
                         self.app.domains['test-vm2'].devices['test']['dev1'])

        self.assertIsInstance(dedicated[1], DeviceAssignment)
        self.assertEqual(dedicated[1].backend_domain,
                         self.app.domains['test-vm3'])
        self.assertEqual(dedicated[1].port_id, 'dev2')
        self.assertEqual(dedicated[1].frontend_domain,
                         self.app.domains['test-vm'])
        self.assertEqual(dedicated[1].options, {})
        self.assertEqual(dedicated[1].devclass, 'test')
        self.assertEqual(dedicated[1].device,
                         self.app.domains['test-vm3'].devices['test']['dev2'])

        self.assertAllCalled()

    def test_041_assignments_options(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attached', None, None)] = \
            (b"0\0test-vm2+dev1 backend_domain='test-vm2' port_id='dev1' "
             b"mode='manual' devclass='test' "
             b"frontend_domain='test-vm' _ro='True'\n")
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Assigned', None, None)] = \
            (b"0\0test-vm3+dev2 backend_domain='test-vm3' devclass='test' "
             b"port_id='dev2' mode='required' "
             b"frontend_domain='test-vm' _ro='False'\n")
        assigns = sorted(list(
            self.vm.devices['test'].get_dedicated_devices()))
        self.assertEqual(len(assigns), 2)
        self.assertIsInstance(assigns[0], DeviceAssignment)
        self.assertEqual(assigns[0].backend_domain,
                         self.app.domains['test-vm2'])
        self.assertEqual(assigns[0].port_id, 'dev1')
        self.assertEqual(assigns[0].frontend_domain,
                         self.app.domains['test-vm'])
        self.assertEqual(assigns[0].options, {'ro': 'True'})
        self.assertEqual(assigns[0].required, False)
        self.assertEqual(assigns[0].devclass, 'test')

        self.assertIsInstance(assigns[1], DeviceAssignment)
        self.assertEqual(assigns[1].backend_domain,
                         self.app.domains['test-vm3'])
        self.assertEqual(assigns[1].port_id, 'dev2')
        self.assertEqual(assigns[1].frontend_domain,
                         self.app.domains['test-vm'])
        self.assertEqual(assigns[1].options, {'ro': 'False'})
        self.assertEqual(assigns[1].required, True)
        self.assertEqual(assigns[1].devclass, 'test')

        self.assertAllCalled()

    def test_042_assignments_cache(self):
        self.app.cache_enabled = True
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attached', None, None)] = \
            (b"0\0test-vm2+dev1 backend_domain='test-vm2' port_id='dev1' "
             b"mode='manual' devclass='test' "
             b"frontend_domain='test-vm' _ro='True'\n")
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Assigned', None, None)] = \
            (b"0\0test-vm3+dev2 backend_domain='test-vm3' devclass='test' "
             b"port_id='dev2' mode='required' "
             b"frontend_domain='test-vm' _ro='False'\n")
        # populate cache
        list(self.vm.devices['test'].get_dedicated_devices())

        self.assertAllCalled()
        self.app.expected_calls.clear()

        # get again, should be cached now
        assigns = sorted(list(
            self.vm.devices['test'].get_dedicated_devices()))

        self.assertEqual(len(assigns), 2)
        self.assertIsInstance(assigns[0], DeviceAssignment)
        self.assertEqual(assigns[0].backend_domain,
                         self.app.domains['test-vm2'])
        self.assertEqual(assigns[0].port_id, 'dev1')
        self.assertEqual(assigns[0].frontend_domain,
                         self.app.domains['test-vm'])
        self.assertEqual(assigns[0].options, {'ro': 'True'})
        self.assertEqual(assigns[0].required, False)
        self.assertEqual(assigns[0].devclass, 'test')

        self.assertIsInstance(assigns[1], DeviceAssignment)
        self.assertEqual(assigns[1].backend_domain,
                         self.app.domains['test-vm3'])
        self.assertEqual(assigns[1].port_id, 'dev2')
        self.assertEqual(assigns[1].frontend_domain,
                         self.app.domains['test-vm'])
        self.assertEqual(assigns[1].options, {'ro': 'False'})
        self.assertEqual(assigns[1].required, True)
        self.assertEqual(assigns[1].devclass, 'test')

    def test_050_required(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Assigned', None, None)] = \
            (b"0\0test-vm2+dev1 backend_domain='test-vm2' port_id='dev1' "
             b"mode='manual'\n"
             b"test-vm3+dev2 backend_domain='test-vm3' "
             b"port_id='dev2' mode='required'\n")
        devs = list(self.vm.devices['test'].get_assigned_devices(
            required_only=True))
        self.assertEqual(len(devs), 1)
        self.assertIsInstance(devs[0], DeviceAssignment)
        self.assertEqual(devs[0].backend_domain, self.app.domains['test-vm3'])
        self.assertEqual(devs[0].port_id, 'dev2')
        self.assertAllCalled()

    def test_060_attached(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attached', None, None)] = \
            (b"0\0test-vm2+dev1 backend_domain='test-vm2' port_id='dev1' "
             b"mode='manual'\n"
             b"test-vm3+dev2 backend_domain='test-vm3' port_id='dev2' "
             b"mode='required'\n")
        devs = list(self.vm.devices['test'].get_attached_devices())
        self.assertEqual(len(devs), 2)
        self.assertIsInstance(devs[0], DeviceAssignment)
        self.assertEqual(devs[0].backend_domain, self.app.domains['test-vm2'])
        self.assertEqual(devs[0].port_id, 'dev1')
        self.assertIsInstance(devs[1], DeviceAssignment)
        self.assertEqual(devs[1].backend_domain, self.app.domains['test-vm3'])
        self.assertEqual(devs[1].port_id, 'dev2')
        self.assertAllCalled()

    def test_061_list_refused(self):
        self.app.cache_enabled = True
        collection = self.vm.devices['test']
        for method, get in (
                ('Available', collection.get_exposed_devices),
                ('Assigned', collection.get_assigned_devices),
                ('Attached', collection.get_attached_devices)):
            with self.subTest(method):
                self.app.expected_calls[
                    ('test-vm', 'admin.vm.device.test.' + method, None,
                     None)] = b''
                self.app.actual_calls.clear()
                self.assertEqual([list(get()) for _ in range(2)], [[], []])
                self.assertEqual(len(self.app.actual_calls), 2)

    _test_class_modes = {
        'test': {'assignment_modes': 'ask-to-attach,auto-attach,required'}}

    def test_070_update_assignment_required(self):
        self.app._deviceclass_properties_cache = dict(self._test_class_modes)
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Set.assignment',
             'test-vm2+dev1+_', b'required')] = b'0\0'
        dev = DeviceAssignment.new(
            self.app.domains['test-vm2'], devclass='test', port_id='dev1')
        self.vm.devices['test'].update_assignment(dev, AssignmentMode.REQUIRED)
        self.assertAllCalled()

    def test_071_update_assignment_ask(self):
        self.app._deviceclass_properties_cache = dict(self._test_class_modes)
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Set.assignment',
             'test-vm2+dev1+_', b'ask-to-attach')] = b'0\0'
        dev = DeviceAssignment.new(
            self.app.domains['test-vm2'], devclass='test', port_id='dev1')
        self.vm.devices['test'].update_assignment(dev, AssignmentMode.ASK)
        self.assertAllCalled()

    def test_072_update_assignment_auto(self):
        self.app._deviceclass_properties_cache = dict(self._test_class_modes)
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Set.assignment',
             'test-vm2+dev1+_', b'auto-attach')] = b'0\0'
        dev = DeviceAssignment.new(
            self.app.domains['test-vm2'], devclass='test', port_id='dev1')
        self.vm.devices['test'].update_assignment(dev, AssignmentMode.AUTO)
        self.assertAllCalled()

    def test_073_list(self):
        self.app.expected_calls[
            ('dom0', 'admin.deviceclass.List', None, None)] = \
            b'0\x00block\nmic\nusb\n'
        seen = set()
        for devclass in self.app.domains['test-vm'].devices:
            self.assertNotIn(devclass, seen)
            seen.add(devclass)
        self.assertEqual(seen, {'block', 'mic', 'usb'})

    def test_074_deviceclass_properties(self):
        # force a fetch
        self.app._deviceclass_properties_cache = None
        self.app.expected_calls[
            ('dom0', 'admin.deviceclass.List', 'details', None)] = (
            b'0\x00pci assignment_modes=required exclusive=True\n'
            b'block assignment_modes=ask-to-attach,auto-attach,required\n'
            b'usb assignment_modes=ask-to-attach,auto-attach\n')
        props = self.app.deviceclass_properties()
        self.assertEqual(
            props['pci'],
            {'assignment_modes': 'required', 'exclusive': 'True'})
        self.assertEqual(
            props['usb'],
            {'assignment_modes': 'ask-to-attach,auto-attach'})
        self.assertEqual(
            props['block'],
            {'assignment_modes': 'ask-to-attach,auto-attach,required'})

    def test_075_deviceclass_properties_none(self):
        # force a fetch
        self.app._deviceclass_properties_cache = None
        self.app.expected_calls[
            ('dom0', 'admin.deviceclass.List', 'details', None)] = (
            b"2\x00ProtocolError\x00\x00unexpected argument\x00\x00")
        self.app.expected_calls[
            ('dom0', 'admin.deviceclass.List', None, None)] = \
            b'0\x00pci\nblock\nusb\n'
        props = self.app.deviceclass_properties()
        # deviceclasses are still listed
        self.assertEqual(props, {'pci': {}, 'block': {}, 'usb': {}})

    def test_076_assign_unsupported_mode_rejected(self):
        self.app._deviceclass_properties_cache = {
            'test': {'assignment_modes': 'ask-to-attach,auto-attach'}}
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test',
            mode='required')
        with self.assertRaises(qubesadmin.exc.QubesValueError) as exc:
            self.vm.devices['test'].assign(assign)
        self.assertIn('required', str(exc.exception))
        self.assertIn('ask-to-attach, auto-attach', str(exc.exception))

    def test_077_assign_supported_mode_passes(self):
        self.app._deviceclass_properties_cache = {
            'test': {
                'assignment_modes': 'ask-to-attach,auto-attach,required'}}
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Assign', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='required' "
             b"frontend_domain='test-vm'")] = b'0\0'
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test',
            mode='required')
        self.vm.devices['test'].assign(assign)
        self.assertAllCalled()

    def test_078_assign_old_backend_skips_validation(self):
        # force a fetch
        self.app._deviceclass_properties_cache = None
        self.app.expected_calls[
            ('dom0', 'admin.deviceclass.List', 'details', None)] = (
            b"2\x00ProtocolError\x00\x00unexpected argument\x00\x00")
        self.app.expected_calls[
            ('dom0', 'admin.deviceclass.List', None, None)] = \
            b'0\x00test\n'
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Assign', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='required' "
             b"frontend_domain='test-vm'")] = b'0\0'
        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test',
            mode='required')
        self.vm.devices['test'].assign(assign)
        self.assertAllCalled()

    def test_079_update_assignment_unsupported_mode_rejected(self):
        self.app._deviceclass_properties_cache = {
            'test': {'assignment_modes': 'ask-to-attach,auto-attach'}}
        dev = DeviceAssignment.new(
            self.app.domains['test-vm2'], devclass='test', port_id='dev1')
        with self.assertRaises(qubesadmin.exc.QubesValueError) as exc:
            self.vm.devices['test'].update_assignment(
                dev, AssignmentMode.REQUIRED)
        self.assertIn('required', str(exc.exception))
        self.assertIn('ask-to-attach, auto-attach', str(exc.exception))

    def test_080_add_denied_device(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.denied.Add', None, b"uabcdef")] = \
            b"0\x00"
        self.app.domains['test-vm'].devices.deny(
            qubesadmin.device_protocol.DeviceInterface("uabcdef"))
        self.assertAllCalled()

    def test_081_add_denied_device_empty(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.denied.Add', None, b'')] = \
            b"0\x00"
        self.app.domains['test-vm'].devices.deny()
        self.assertAllCalled()

    def test_082_add_denied_device_multiple(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.denied.Add', None,
             b"uabcdefm******")] = b"0\x00"
        self.app.domains['test-vm'].devices.deny(
            qubesadmin.device_protocol.DeviceInterface("uabcdef"),
            qubesadmin.device_protocol.DeviceInterface("m******"),
        )
        self.assertAllCalled()

    def test_083_allow_device(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.denied.Remove', None, b"uabcdef")] = \
            b"0\x00"
        self.app.domains['test-vm'].devices.allow(
            qubesadmin.device_protocol.DeviceInterface("uabcdef"))
        self.assertAllCalled()

    def test_084_allow_device_empty(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.denied.Remove', None, b'')] = \
            b"0\x00"
        self.app.domains['test-vm'].devices.allow()
        self.assertAllCalled()

    def test_085_allow_device_multiple(self):
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.denied.Remove', None,
             b"uabcdefm******")] = b"0\x00"
        self.app.domains['test-vm'].devices.allow(
            qubesadmin.device_protocol.DeviceInterface("uabcdef"),
            qubesadmin.device_protocol.DeviceInterface("m******"),
        )
        self.assertAllCalled()

    def test_090_attach_force_detaches_subdevice(self):
        self.app.expected_calls[
            ('dom0', 'admin.deviceclass.List', None, None)] = \
            b'0\0block\ntest\n'
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = \
            b"0\0dev1 busy='True'\n"
        attached = (b"0\0sda parent_port_id='dev1' parent_devclass='test'"
                    b" attachment='test-vm3'\n")
        free = b"0\0sda parent_port_id='dev1' parent_devclass='test'\n"
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.block.Available', None, None)] = [
                attached, attached, free, free]
        self.app.expected_calls[
            ('test-vm3', 'admin.vm.device.block.Detach',
             'test-vm2+sda+_', None)] = b'0\0'
        self.app.expected_calls[
            ('test-vm', 'admin.vm.device.test.Attach', 'test-vm2+dev1+_',
             b"device_id='*' port_id='dev1' devclass='test' "
             b"backend_domain='test-vm2' mode='manual' "
             b"frontend_domain='test-vm' _force='yes'")] = b'0\0'

        assign = DeviceAssignment.new(
            self.app.domains['test-vm2'], 'dev1', devclass='test')
        self.vm.devices['test'].attach(assign, force=True)
        self.assertAllCalled()

    def test_091_wait_until_free(self):
        self.app.expected_calls[
            ('test-vm2', 'admin.vm.device.test.Available', None, None)] = \
            b"0\0dev1 attachment='test-vm3'\n"
        device = self.app.domains['test-vm2'].devices['test']['dev1']
        clock = iter([0, 1, qubesadmin.devices.DETACH_SETTLE_TIMEOUT])
        with mock.patch('time.monotonic', lambda: next(clock)), \
                mock.patch('time.sleep') as sleep:
            self.vm.devices['test']._wait_until_free(device)
        self.assertEqual(sleep.call_count, 1)

    def test_092_exclusive_unknown_on_error(self):
        with mock.patch.object(
                self.app, 'deviceclass_properties',
                side_effect=qubesadmin.exc.QubesException('fail')):
            self.assertTrue(self.vm.devices['test'].exclusive)

    def test_093_all_subdevices_stops_on_cycle(self):
        backend = mock.Mock()
        root = mock.Mock(backend_domain=backend, devclass='test',
                         port_id='dev1')
        child = mock.Mock(devclass='block', port_id='sda')
        # the backend claims the root is a child of its own child
        root.subdevices = [child]
        child.subdevices = [root, child]
        backend.devices = {'block': {'sda': child}}
        self.assertEqual(
            list(qubesadmin.devices._all_subdevices(root)), [child])

    def test_094_all_subdevices_depth_limit(self):
        backend = mock.Mock()
        chain = [mock.Mock(backend_domain=backend, devclass='block',
                           port_id=f'd{i}') for i in range(20)]
        for parent, child in zip(chain, chain[1:]):
            parent.subdevices = [child]
        chain[-1].subdevices = []
        backend.devices = {'block': {dev.port_id: dev for dev in chain}}
        found = list(qubesadmin.devices._all_subdevices(chain[0]))
        self.assertEqual(found, chain[1:qubesadmin.devices.MAX_TREE_DEPTH + 1])

    def test_095_busy_serialize(self):
        device = DeviceInfo(
            qubesadmin.device_protocol.Port(
                self.app.domains['test-vm2'], 'dev1', 'test'),
            busy=True)
        self.assertIn(b"busy='True'", device.serialize())
        device = DeviceInfo(
            qubesadmin.device_protocol.Port(
                self.app.domains['test-vm2'], 'dev1', 'test'))
        self.assertNotIn(b"busy=", device.serialize())

    def test_096_busy_deserialize(self):
        backend = self.app.domains['test-vm2']
        for value, busy in (('True', True), ('yes', True), ('on', True),
                            ('0', False), ('off', False)):
            with self.subTest(value=value):
                device = DeviceInfo.deserialize(
                    f"dev1 busy='{value}'".encode(),
                    expected_backend_domain=backend,
                    expected_devclass='test')
                self.assertNotIsInstance(device, UnknownDevice)
                self.assertEqual(device.busy, busy)

    def test_097_busy_deserialize_invalid(self):
        device = DeviceInfo.deserialize(
            b"dev1 busy='garbage'",
            expected_backend_domain=self.app.domains['test-vm2'],
            expected_devclass='test')
        self.assertIsInstance(device, UnknownDevice)

    def test_100_cache_invalidate(self):
        # this also enables caching
        dispatcher = EventsDispatcher(self.app)
        handler = mock.Mock()
        dispatcher.add_handler("device-added:test", handler)
        self.app.expected_calls[
            ("test-vm", "admin.vm.device.test.Available", None, None)
        ] = (
            serialized_test_device
            + b"device_id='1234:5678:0123456789:?*******'\n"
        )
        vm = self.app.domains.get("test-vm")
        # this also populates cache
        dev = vm.devices["test"]["dev1"]
        self.assertIsInstance(dev, DeviceInfo)
        self.assertNotIsInstance(dev, UnknownDevice)
        self.assertEqual(dev.device_id, "1234:5678:0123456789:?*******")
        dispatcher.handle(
            "test-vm",
            "device-added:test",
            device="test-vm:dev1:1234:5678:0123456789:?*******",
        )
        handler.assert_called_once_with(vm, "device-added:test", device=dev)
        handler.reset_mock()
        dispatcher.handle("test-vm", "device-removed:test", port="test-vm:dev1")
        self.app.expected_calls[
            ("test-vm", "admin.vm.device.test.Available", None, None)
        ] = (
            serialized_test_device
            + b"device_id='8765:4321:0123456789:?*******'\n"
        )
        dispatcher.handle(
            "test-vm",
            "device-added:test",
            device="test-vm:dev1:8765:4321:0123456789:?*******",
        )
        handler.assert_called_once_with(
            vm, "device-added:test", device=mock.ANY
        )
        self.assertIsInstance(
            handler.mock_calls[0].kwargs["device"], DeviceInfo
        )
        self.assertNotIsInstance(
            handler.mock_calls[0].kwargs["device"], UnknownDevice
        )
        self.assertEqual(
            handler.mock_calls[0].kwargs["device"].device_id,
            "8765:4321:0123456789:?*******",
        )
        self.assertAllCalled()
