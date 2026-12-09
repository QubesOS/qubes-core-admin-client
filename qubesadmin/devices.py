# -*- encoding: utf8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2015-2016  Wojtek Porczyk <woju@invisiblethingslab.com>
# Copyright (C) 2016       Bahtiar `kalkin-` Gadimov <bahtiar@gadimov.de>
# Copyright (C) 2017 Marek Marczykowski-Górecki
#                               <marmarek@invisiblethingslab.com>
# Copyright (C) 2024 Piotr Bartman-Szwarc <prbartman@invisiblethingslab.com>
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

"""API for various types of devices.

Main concept is that some domain main
expose (potentially multiple) devices, which can be attached to other domains.
Devices can be of different classes (like 'pci', 'usb', etc.). Each device
class is implemented by an extension.

Devices are identified by pair of (backend domain, `port_id`), where `port_id`
is :py:class:`str`.
"""
from __future__ import annotations
import itertools
import time
from typing import TYPE_CHECKING
from collections.abc import Iterable, Iterator

import qubesadmin.exc
from qubesadmin.device_protocol import (
    Port,
    DeviceInfo,
    UnknownDevice,
    DeviceAssignment,
    VirtualDevice,
    AssignmentMode, DeviceInterface,
)
if TYPE_CHECKING:
    from qubesadmin.vm import QubesVM

# Parent links come from not fully trusted backend qube, there can be a cycle.
MAX_TREE_DEPTH = 8


def _resolve(
    backend: QubesVM, device: VirtualDevice
) -> DeviceInfo | None:
    """Look *device* up in its backend, to get one with attachment info."""
    try:
        resolved = backend.devices[device.devclass][device.port_id]
    except (LookupError, qubesadmin.exc.QubesException):
        return None
    if isinstance(resolved, UnknownDevice):
        return None
    return resolved


def _all_subdevices(device: DeviceInfo) -> Iterator[DeviceInfo]:
    """
    Descendants of *device*, as reported by its backend.

    The "links" are untrusted input, so a backend could describe a cycle;
    ``seen`` is what keeps that from looping forever here.
    """
    backend = device.backend_domain
    if backend is None:
        return

    def key(dev: VirtualDevice) -> tuple[str, str]:
        return dev.devclass, dev.port_id

    seen = {key(device)}
    stack = [(device, 0)]
    while stack:
        node, depth = stack.pop()
        if depth >= MAX_TREE_DEPTH:
            continue
        for child in node.subdevices:
            if key(child) in seen:
                continue
            seen.add(key(child))
            resolved = _resolve(backend, child)
            if resolved is None:
                continue
            yield resolved
            stack.append((resolved, depth + 1))


DETACH_SETTLE_TIMEOUT = 5.0
DETACH_SETTLE_INTERVAL = 0.1


class DeviceCollection:
    """Bag for devices.

    Used as default value for :py:meth:`DeviceManager.__missing__` factory.

    :param vm: VM for which we manage devices
    :param class_: device class

    """

    def __init__(self, vm: QubesVM, class_: str):
        self._vm = vm
        self._class = class_
        self._dev_cache = {}
        #: attachments cache, `None` means "not cached (yet)",
        #: in contrast to empty list which means "cached empty list"
        self._attachment_cache = None
        #: assignments cache, `None` means "not cached (yet)",
        #: in contrast to empty list which means "cached empty list"
        self._assignment_cache = None

    def attach(self, assignment: DeviceAssignment, force: bool = False) -> None:
        """
        Attach (add) device to domain.

        :param DeviceAssignment assignment: device object
        :param bool force: the best effort to attach.

        Conflicts that can be resolved are resolved here, as detach calls:
        the device of an exclusive class is detached from the current qube,
        and so is any subdevice of it attached elsewhere. A device already
        attached to this qube is left as it is.
        """
        supported = self._supported_assignment_modes()
        if supported is not None and AssignmentMode.MANUAL not in supported:
            raise qubesadmin.exc.QubesValueError(
                f"{assignment.devclass} devices cannot be attached manually, "
                f"did you mean `qvm-device {assignment.devclass} assign ...`"
            )
        if force:
            if self._detach_conflicting(assignment):
                return
            assignment = assignment.clone(
                options={**assignment.options, "force": "yes"}
            )
        self._add(assignment, "attach")
        # clear the whole cache instead of saving provided assignment, it might
        # get modified before actually attaching
        self._attachment_cache = None

    def _wait_until_free(self, device: DeviceInfo) -> None:
        """
        Wait for the backend to update device state.

        A detach returns before the backend has finished releasing the
        device: we need to wait for the update of the backend's QubesDB.
        There is no event to await.
        """
        backend = device.backend_domain
        if backend is None:
            return
        deadline = time.monotonic() + DETACH_SETTLE_TIMEOUT
        while True:
            backend.devices.clear_cache()
            if backend.devices[device.devclass][
                    device.port_id].attachment is None:
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(DETACH_SETTLE_INTERVAL)

    def _detach_conflicting(self, assignment: DeviceAssignment) -> bool:
        """
        Detach whatever would make attaching *assignment* fail.

        Returns True when the device is already attached to this qube.
        """
        backend = assignment.backend_domain
        if backend is None:
            return False

        backend.devices.clear_cache()

        device = assignment.device
        if isinstance(device, UnknownDevice):
            return False

        holder = device.attachment
        if holder == self._vm:
            return True
        if holder is not None and self.exclusive:
            holder.devices[device.devclass].detach(DeviceAssignment(device))
            self._wait_until_free(device)

        if not device.busy:
            # nothing else to free
            return False

        for subdevice in _all_subdevices(device):
            subdevice_holder = subdevice.attachment
            if subdevice_holder is None:
                continue
            subdevice_holder.devices[subdevice.devclass].detach(
                DeviceAssignment(subdevice)
            )
            self._wait_until_free(subdevice)
        return False

    def detach(self, assignment: DeviceAssignment) -> None:
        """
        Detach (remove) device from domain.

        :param DeviceAssignment assignment: device to detach
            (obtained from :py:meth:`assignments`)
        """
        self._remove(assignment, "detach")
        self._assignment_cache = None

    def _supported_assignment_modes(
        self,
    ) -> "frozenset[AssignmentMode] | None":
        """
        Assignment modes allowed for this `deviceclass`.

        Returns `None` when the information cannot be obtained;
         the caller must then rely on backend-side validation.
        """
        try:
            props = self._vm.app.deviceclass_properties().get(self._class, {})
        except (qubesadmin.exc.QubesException, qubesadmin.exc.ProtocolError):
            return None
        raw = props.get("assignment_modes")
        if not raw:
            return None
        try:
            return frozenset(
                AssignmentMode(value) for value in raw.split(",") if value
            )
        except ValueError:
            return None

    @property
    def exclusive(self) -> bool:
        """
        Can a device of this `deviceclass` be attached to only one qube?

        Unknown means yes.
        """
        try:
            props = self._vm.app.deviceclass_properties().get(self._class, {})
        except (qubesadmin.exc.QubesException, qubesadmin.exc.ProtocolError):
            return True
        return props.get("exclusive") != "False"

    def _validate_assignment_mode(self, mode: AssignmentMode) -> None:
        """
        Raise a error if *mode* is not a valid one for this `deviceclass`.
        """
        supported = self._supported_assignment_modes()
        if supported is None or mode in supported:
            return
        allowed = ", ".join(sorted(m.value for m in supported))
        raise qubesadmin.exc.QubesValueError(
            f"{self._class} devices do not support being assigned in "
            f"'{mode.value}' mode; supported assignment mode(s): {allowed}."
        )

    def assign(self, assignment: DeviceAssignment) -> None:
        """
        Assign device to domain (add to :file:`qubes.xml`).

        :param DeviceAssignment assignment: device object
        """
        self._validate_assignment_mode(assignment.mode)
        self._add(assignment, "assign")
        # clear the whole cache instead of saving provided assignment, it might
        # get modified before actually assigning
        self._assignment_cache = None

    def unassign(self, assignment: DeviceAssignment) -> None:
        """
        Unassign device from domain (remove from :file:`qubes.xml`).

        :param DeviceAssignment assignment: device to unassign
            (obtained from :py:meth:`assignments`)
        """
        self._remove(assignment, "unassign")
        self._assignment_cache = None

    def _add(self, assignment: DeviceAssignment, action: str) -> None:
        """
        Helper for attaching/assigning device.
        """
        if not assignment.frontend_domain:
            assignment.frontend_domain = self._vm
        if assignment.frontend_domain != self._vm:
            raise qubesadmin.exc.QubesValueError(
                f"Trying to {action} device belonging to other domain:"
                f" {assignment.frontend_domain}"
            )
        if assignment.devclass != self._class:
            raise qubesadmin.exc.QubesValueError(
                f"Device class does not match to expected: "
                f"{assignment.devclass=}!={self._class=}"
            )

        self._vm.qubesd_call(
            None,
            f"admin.vm.device.{self._class}.{action.capitalize()}",
            assignment.repr_for_qarg,
            assignment.serialize(),
        )

    def _remove(self, assignment: DeviceAssignment, action: str) -> None:
        """
        Helper for detaching/unassigning device.
        """
        if (
            assignment.frontend_domain
            and assignment.frontend_domain != self._vm
        ):
            raise qubesadmin.exc.QubesValueError(
                f"Trying to {action} device belonging to other domain:"
                f" {assignment.frontend_domain}"
            )
        if assignment.devclass != self._class:
            raise qubesadmin.exc.QubesValueError(
                f"Device class does not match to expected: "
                f"{assignment.devclass=}!={self._class=}"
            )

        self._vm.qubesd_call(
            None,
            f"admin.vm.device.{self._class}.{action.capitalize()}",
            assignment.repr_for_qarg,
        )

    def get_dedicated_devices(self) -> Iterable[DeviceAssignment]:
        """
        List devices which are attached or assigned to this vm.
        """
        dedicated = set(
            itertools.chain(
                self.get_attached_devices(), self.get_assigned_devices()
            )
        )
        yield from dedicated

    def get_attached_devices(self) -> Iterable[DeviceAssignment]:
        """
        List devices which are attached to this vm.
        """
        if self._attachment_cache is not None:
            yield from self._attachment_cache
            return
        new_cache = []
        try:
            assignments_str = self._vm.qubesd_call(
                None, "admin.vm.device.{}.Attached".format(self._class)
            ).decode()
        except qubesadmin.exc.QubesDaemonAccessError:
            return
        for assignment_str in assignments_str.splitlines():
            head, _, untrusted_rest = assignment_str.partition(" ")
            device = VirtualDevice.from_qarg(
                head, self._class, self._vm.app.domains, blind=True
            )

            assignment = DeviceAssignment.deserialize(
                untrusted_rest.encode("ascii"), expected_device=device
            )
            new_cache.append(assignment)
            yield assignment

        if self._vm.app.cache_enabled:
            self._attachment_cache = new_cache

    def get_assigned_devices(
        self, required_only: bool = False
    ) -> Iterable[DeviceAssignment]:
        """
        Devices assigned to this vm (included in :file:`qubes.xml`).

        Safe to access before libvirt bootstrap.
        """
        if self._assignment_cache is not None:
            for assignment in self._assignment_cache:
                if not required_only or assignment.required:
                    yield assignment
            return
        new_cache = []
        try:
            assignments_str = self._vm.qubesd_call(
                None, "admin.vm.device.{}.Assigned".format(self._class)
            ).decode()
        except qubesadmin.exc.QubesDaemonAccessError:
            return
        for assignment_str in assignments_str.splitlines():
            head, _, untrusted_rest = assignment_str.partition(" ")
            device = VirtualDevice.from_qarg(
                head, self._class, self._vm.app.domains, blind=True
            )

            assignment = DeviceAssignment.deserialize(
                untrusted_rest.encode("ascii"), expected_device=device
            )
            new_cache.append(assignment)
            if not required_only or assignment.required:
                yield assignment

        if self._vm.app.cache_enabled:
            self._assignment_cache = new_cache

    def get_exposed_devices(self) -> Iterable[DeviceInfo]:
        """
        List devices exposed by this vm.
        """
        try:
            devices: bytes = self._vm.qubesd_call(
                None, "admin.vm.device.{}.Available".format(self._class)
            )
        except qubesadmin.exc.QubesDaemonAccessError:
            return
        for dev_serialized in devices.splitlines():
            yield DeviceInfo.deserialize(
                serialization=dev_serialized,
                expected_backend_domain=self._vm,
                expected_devclass=self._class,
            )

    def update_assignment(
            self, device: VirtualDevice, required: AssignmentMode
    ) -> None:
        """
        Update assignment of already attached device.

        :param VirtualDevice device: device for which change required flag
        :param bool required: new assignment:
                              `None` -> unassign device from qube
                              `False` -> device will be auto-attached to qube
                              `True` -> device is required to start qube
        """
        self._validate_assignment_mode(required)
        self._vm.qubesd_call(
            None,
            "admin.vm.device.{}.Set.assignment".format(self._class),
            device.repr_for_qarg,
            required.value.encode("utf-8"),
        )
        self._assignment_cache = None

    __iter__ = get_exposed_devices

    def clear_cache(self) -> None:
        """
        Clear cache of available devices.
        """
        self._dev_cache.clear()
        self._assignment_cache = None
        self._attachment_cache = None

    def __getitem__(self, item: object) -> DeviceInfo:
        """Get device object with given port_id.

        :returns: py:class:`DeviceInfo`

        If domain isn't running, it is impossible to check device validity,
        so return UnknownDevice object. Also do the same for non-existing
        devices - otherwise it will be impossible to detach already
        disconnected device.
        """
        # fist, check if we have cached device info
        if item in self._dev_cache:
            return self._dev_cache[item]
        # then look for available devices
        for dev in self.get_exposed_devices():
            if dev.port_id == item:
                self._dev_cache[item] = dev
                return dev
        # if still nothing, return UnknownDevice instance for the reason
        # explained in docstring, but don't cache it
        if not isinstance(item, str | None):
            raise NotImplementedError
        return UnknownDevice(Port(self._vm, item, devclass=self._class))


class DeviceManager(dict):
    """Device manager that hold all devices by their classes.

    :param vm: VM for which we manage devices
    """

    def __init__(self, vm: QubesVM):
        super().__init__()
        self._vm = vm

    def __missing__(self, key: str) -> DeviceCollection:
        self[key] = DeviceCollection(self._vm, key)
        return self[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._vm.app.list_deviceclass())


    def keys(self) -> list[str]: # type: ignore[override]
        return self._vm.app.list_deviceclass()

    def deny(self, *interfaces: Iterable[DeviceInterface]) -> None:
        """
        Deny a device with any of the given interfaces from attaching to the VM.
        """
        self._vm.qubesd_call(
            None,
            "admin.vm.device.denied.Add",
            None,
            "".join(repr(ifc) for ifc in interfaces).encode('ascii'),
        )

    def allow(self, *interfaces: Iterable[DeviceInterface]) -> None:
        """
        Remove given interfaces from denied list.
        """
        self._vm.qubesd_call(
            None,
            "admin.vm.device.denied.Remove",
            None,
            "".join(repr(ifc) for ifc in interfaces).encode('ascii'),
        )

    def clear_cache(self) -> None:
        """Clear cache of all available device classes"""
        for devclass in self.values():
            devclass.clear_cache()
