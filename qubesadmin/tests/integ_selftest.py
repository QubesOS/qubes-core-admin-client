# -*- encoding: utf-8 -*-
#
# The Qubes OS Project, https://www.qubes-os.org/
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License as published by
# the Free Software Foundation; either version 2.1 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License along
# with this program; if not, see <http://www.gnu.org/licenses/>.

"""Tests of qubesadmin.tests.integ"""

import asyncio
import contextlib
import os
import shlex
import subprocess
import sys
import tempfile
import time
import typing
import unittest.mock
from collections.abc import Callable, Iterable, Mapping

import qubesadmin
import qubesadmin.app
import qubesadmin.exc
import qubesadmin.tests
import qubesadmin.vm
from qubesadmin.tests import integ


class _FakeVMProps(typing.TypedDict, total=False):
    """Keyword arguments of :py:class:`FakeVM`"""

    template: "FakeVM | str | None"
    netvm: "FakeVM | None"
    vanish_on_kill: bool


class FakeVM:
    """Just enough of a qubesadmin VM for _remove_vms()"""

    def __init__(
        self,
        name: str,
        klass: str = "AppVM",
        state: str = "Halted",
        **props: typing.Unpack[_FakeVMProps],
    ) -> None:
        self.name = name
        self.klass = klass
        self.state = state
        self.killed = False
        self.gone = False
        self._template = props.pop("template", None)
        self.netvm = props.pop("netvm", None)
        #: removed by qubesd when killed (like a DispVM)
        self.vanish_on_kill = props.pop("vanish_on_kill", False)
        #: removed by qubesd while the removal is refused
        self.removed_by_qubesd = False

    @property
    def template(self) -> "FakeVM | str | None":
        """The template, like qubesadmin: an error once the qube is gone"""
        if self.gone:
            raise qubesadmin.exc.QubesVMNotFoundError(self.name)
        return self._template

    def __str__(self) -> str:
        return self.name

    def get_power_state(self) -> str:
        """The power state, as qubesadmin VMs give it"""
        return self.state

    def kill(self) -> None:
        """Kill the fake qube"""
        if self.klass == "RemoteVM":
            raise qubesadmin.exc.QubesVMError("Cannot kill a RemoteVM.")
        self.killed = True
        self.state = "Halted"
        self.gone = self.vanish_on_kill


class FakeDispVM(FakeVM):
    """A DispVM, preloaded or not"""

    def __init__(
        self, name: str, template: str, is_preload: bool = False
    ) -> None:
        super().__init__(name, klass="DispVM", template=template)
        self.is_preload = is_preload


class FakeDomains:
    """Records the qubes removed by _remove_vms()"""

    def __init__(self, vms: list[FakeVM], refuse: tuple[str, ...] = ()) -> None:
        self.vms = vms
        self.removed: list[str] = []
        self.refuse = refuse

    def clear_cache(self) -> None:
        """Nothing to clear"""

    def __contains__(self, name: object) -> bool:
        return any(vm.name == name and not vm.gone for vm in self.vms)

    def __delitem__(self, name: str) -> None:
        if name in self.refuse:
            for vm in self.vms:
                # qubesd removing it at the same time
                if vm.name == name and vm.removed_by_qubesd:
                    vm.gone = True
            raise qubesadmin.exc.QubesVMInUseError(name)
        self.removed.append(name)


class FakeApp:
    """A qubesadmin app with only FakeDomains"""

    def __init__(self, vms: list[FakeVM], refuse: tuple[str, ...] = ()) -> None:
        self.domains = FakeDomains(vms, refuse)


def as_vm(vm: FakeVM) -> qubesadmin.vm.QubesVM:
    """The fake *vm*, typed as the qubesadmin VM it stands for"""
    return typing.cast(qubesadmin.vm.QubesVM, vm)


def as_app(app: object) -> qubesadmin.app.QubesBase:
    """The fake *app*, typed as the qubesadmin app it stands for"""
    return typing.cast(qubesadmin.app.QubesBase, app)


class TC_00_AsyncQubes(qubesadmin.tests.QubesTestCase):
    """AsyncQubes and AsyncVM"""

    def setUp(self) -> None:
        super().setUp()
        self.async_app = integ.AsyncQubes(self.app)

    def expect_list(self) -> None:
        """Expect admin.vm.List, with two qubes"""
        self.app.expected_calls[("dom0", "admin.vm.List", None, None)] = (
            b"0\x00test-vm class=AppVM state=Halted\n"
            b"test-tpl class=TemplateVM state=Halted\n"
        )

    def test_000_vm_start(self) -> None:
        """AsyncVM.start() is a coroutine calling admin.vm.Start"""
        self.expect_list()
        self.app.expected_calls[("test-vm", "admin.vm.Start", None, None)] = (
            b"0\x00"
        )
        vm = self.async_app.domains["test-vm"]
        asyncio.run(vm.start())
        self.assertAllCalled()

    def test_001_domains(self) -> None:
        """domains works like qubesadmin's, giving AsyncVM"""
        self.expect_list()
        vm = self.async_app.domains["test-vm"]
        self.assertIsInstance(vm, integ.AsyncVM)
        self.assertEqual(vm.name, "test-vm")
        self.assertEqual(vm, self.app.domains["test-vm"])
        self.assertEqual(str(vm), "test-vm")
        self.assertIn("test-vm", self.async_app.domains)
        self.assertIn(vm, self.async_app.domains)
        self.assertNotIn("no-such-vm", self.async_app.domains)
        with self.assertRaises(KeyError):
            _ = self.async_app.domains["no-such-vm"]

    def test_002_vm_property(self) -> None:
        """qubes in properties are AsyncVM too, and can be set as such"""
        self.expect_list()
        self.app.expected_calls[
            ("test-vm", "admin.vm.property.Get", "template", None)
        ] = b"0\x00default=False type=vm test-tpl"
        self.app.expected_calls[
            ("test-vm", "admin.vm.property.Set", "template", b"test-tpl")
        ] = b"0\x00"
        vm = self.async_app.domains["test-vm"]
        self.assertIsInstance(vm.template, integ.AsyncVM)
        vm.template = self.async_app.domains["test-tpl"]
        self.assertAllCalled()

    def test_004_add_new_vm(self) -> None:
        """add_new_vm() is a coroutine giving an AsyncVM"""
        self.app.expected_calls[
            (
                "dom0",
                "admin.vm.Create.AppVM",
                "test-tpl",
                b"name=new-vm label=red",
            )
        ] = b"0\x00"
        self.app.expected_calls[("dom0", "admin.vm.List", None, None)] = (
            b"0\x00new-vm class=AppVM state=Halted\n"
        )
        vm = asyncio.run(
            self.async_app.add_new_vm(
                "AppVM", "new-vm", "red", template="test-tpl"
            )
        )
        self.assertIsInstance(vm, integ.AsyncVM)
        self.assertEqual(vm.name, "new-vm")
        self.assertAllCalled()

    def test_005_new_disposable(self) -> None:
        """new_disposable() wraps a DispVM wrapper of the given template, or
        of the default one"""
        dispvm = self.async_app.new_disposable(
            integ.AsyncVM(as_vm(FakeVM("dvm")))
        )
        self.assertIsInstance(dispvm.vm, qubesadmin.vm.DispVMWrapper)
        # pylint: disable=protected-access
        self.assertEqual(dispvm.vm._method_dest, "@dispvm:dvm")
        dispvm = self.async_app.new_disposable()
        self.assertEqual(dispvm.vm._method_dest, "@dispvm")

    def test_006_fresh_object(self) -> None:
        """each lookup gives a new qubesadmin object (no stale caches)"""
        self.expect_list()
        first = self.async_app.domains["test-vm"]
        second = self.async_app.domains["test-vm"]
        self.assertIsNot(first.vm, second.vm)
        self.assertEqual(first, second)

    def test_007_clone_vm(self) -> None:
        """clone_vm() clones in a thread and keeps the clone's logs"""
        calls = []

        class Clone:
            """The new qube"""

            features: dict[str, object] = {}

        def clone_vm(
            src: object, name: str, new_cls: str | None = None, **kwargs: object
        ) -> Clone:
            calls.append((src, name, new_cls, kwargs))
            return Clone()

        self.app.clone_vm = clone_vm
        tpl = FakeVM("tpl")
        clone = asyncio.run(
            self.async_app.clone_vm(
                integ.AsyncVM(as_vm(tpl)),
                "test-inst-std",
                new_cls="StandaloneVM",
            )
        )
        self.assertEqual(calls, [(tpl, "test-inst-std", "StandaloneVM", {})])
        self.assertEqual(clone.vm.features, {"no-logs-cleanup": True})


class TC_10_RemoveVMs(qubesadmin.tests.QubesTestCase):
    """_remove_vms()"""

    def test_000_order(self) -> None:
        """running qubes are killed, references between them dropped, and
        qubes are removed before their template"""
        template = FakeVM("test-inst-tpl")
        netvm = FakeVM("test-inst-net", state="Running")
        appvm = FakeVM(
            "test-inst-app", state="Paused", template=template, netvm=netvm
        )
        app = FakeApp([template, netvm, appvm])
        # pylint: disable=protected-access
        errors = integ._remove_vms(
            as_app(app), [as_vm(template), as_vm(netvm), as_vm(appvm)]
        )
        self.assertEqual(errors, [])
        self.assertTrue(netvm.killed)
        self.assertTrue(appvm.killed)
        self.assertIsNone(appvm.netvm)
        self.assertLess(
            app.domains.removed.index("test-inst-app"),
            app.domains.removed.index("test-inst-tpl"),
        )
        self.assertEqual(len(app.domains.removed), 3)

    def test_001_external_template(self) -> None:
        """a template not removed does not block its children"""
        appvm = FakeVM("test-inst-app", template=FakeVM("debian-13"))
        app = FakeApp([appvm])
        # pylint: disable=protected-access
        self.assertEqual(integ._remove_vms(as_app(app), [as_vm(appvm)]), [])
        self.assertEqual(app.domains.removed, ["test-inst-app"])

    def test_002_remote_vm(self) -> None:
        """RemoteVMs (always "Running") are removed without killing them"""
        remote = FakeVM("test-inst-remote", klass="RemoteVM", state="Running")
        app = FakeApp([remote])
        # pylint: disable=protected-access
        self.assertEqual(integ._remove_vms(as_app(app), [as_vm(remote)]), [])
        self.assertEqual(app.domains.removed, ["test-inst-remote"])

    def test_003_vanishing_dispvm(self) -> None:
        """a DispVM removed by qubesd when killed is skipped, the other
        qubes are removed"""
        disp = FakeDispVM("disp12", "test-inst-dvm")
        disp.state = "Running"
        disp.vanish_on_kill = True
        dvm = FakeVM("test-inst-dvm")
        app = FakeApp([disp, dvm])
        # pylint: disable=protected-access
        self.assertEqual(
            integ._remove_vms(as_app(app), [as_vm(disp), as_vm(dvm)]), []
        )
        self.assertEqual(app.domains.removed, ["test-inst-dvm"])

    def test_004_removal_fails(self) -> None:
        """a qube that cannot be removed is reported, the others removed"""
        vms = [FakeVM("test-inst-a"), FakeVM("test-inst-b")]
        app = FakeApp(vms, refuse=("test-inst-a",))
        # pylint: disable=protected-access
        errors = integ._remove_vms(as_app(app), [as_vm(vm) for vm in vms])
        self.assertEqual(app.domains.removed, ["test-inst-b"])
        self.assertEqual(len(errors), 1)
        self.assertIn("test-inst-a", errors[0])

    def test_005_kill_race(self) -> None:
        """a qube halting by itself before the kill is not an error"""

        class Halting(FakeVM):
            """Halts just before the kill"""

            def kill(self) -> None:
                raise qubesadmin.exc.QubesVMNotStartedError("halted")

        vm = Halting("test-inst-a", state="Halting")
        app = FakeApp([vm])
        # pylint: disable=protected-access
        self.assertEqual(integ._remove_vms(as_app(app), [as_vm(vm)]), [])
        self.assertEqual(app.domains.removed, ["test-inst-a"])

    def test_006_removed_meanwhile(self) -> None:
        """a DispVM whose removal fails because qubesd removes it is not an
        error"""
        disp = FakeDispVM("disp13", "default-dvm")
        disp.removed_by_qubesd = True
        app = FakeApp([disp], refuse=("disp13",))
        # pylint: disable=protected-access
        self.assertEqual(integ._remove_vms(as_app(app), [as_vm(disp)]), [])


class TC_15_RemoveTestVMs(qubesadmin.tests.QubesTestCase):
    """remove_test_vms(), at the start of a session"""

    def test_000_global_property_uses_test_qube(self) -> None:
        """a global property left on a test qube stops the run, with the
        property named"""

        class Domains(list):
            """A list of qubes with qubesadmin's clear_cache()"""

            def clear_cache(self) -> None:
                """Nothing to clear"""

        class QApp:
            """A qubesadmin app with a leftover test qube"""

            domains = Domains([FakeVM("test-inst-vm1"), FakeVM("sys-net")])

        orig = integ.global_properties, integ.remove_vms
        integ.global_properties = lambda app: {
            "clockvm": ("test-inst-vm1", False),
            "default_netvm": ("sys-firewall", False),
        }
        # must not be reached
        integ.remove_vms = None  # type: ignore[assignment]
        try:
            with self.assertRaisesRegex(
                RuntimeError, "clockvm is test-inst-vm1"
            ):
                asyncio.run(
                    integ.remove_test_vms(integ.AsyncQubes(as_app(QApp())))
                )
        finally:
            integ.global_properties, integ.remove_vms = orig


class TC_20_FinishTest(qubesadmin.tests.QubesTestCase):
    """global_properties() and finish_test()"""

    def setUp(self) -> None:
        super().setUp()
        self.app.expected_calls[("dom0", "admin.property.List", None, None)] = (
            b"0\x00default_netvm\ndefault_template\n"
        )

    def expect_get(self, prop: str, value: str, is_default: bool) -> None:
        """Expect admin.property.Get of *prop*"""
        self.app.expected_calls[("dom0", "admin.property.Get", prop, None)] = (
            "0\x00default={} type=vm {}".format(
                "True" if is_default else "False", value
            ).encode()
        )

    def test_000_unchanged(self) -> None:
        """nothing is restored when the properties did not change"""
        self.expect_get("default_netvm", "sys-firewall", True)
        self.expect_get("default_template", "fedora", False)
        saved = integ.global_properties(self.app)
        self.assertEqual(
            saved,
            {
                "default_netvm": ("sys-firewall", True),
                "default_template": ("fedora", False),
            },
        )
        self.assertEqual(
            integ.restore_global_properties(self.app, saved), ({}, [])
        )

    def test_001_finish_test(self) -> None:
        """after a test, changed properties are restored (a default one is
        reset), then the qubes it added are removed"""
        saved = {
            "default_netvm": ("sys-firewall", True),
            "default_template": ("fedora", False),
        }
        self.expect_get("default_netvm", "test-inst-net", False)
        self.expect_get("default_template", "debian", False)
        self.app.expected_calls[
            ("dom0", "admin.property.Reset", "default_netvm", None)
        ] = b"0\x00"
        self.app.expected_calls[
            ("dom0", "admin.property.Set", "default_template", b"fedora")
        ] = b"0\x00"
        self.app.expected_calls[("dom0", "admin.vm.List", None, None)] = (
            b"0\x00sys-firewall class=AppVM state=Running\n"
            b"test-inst-net class=AppVM state=Halted\n"
        )
        self.app.expected_calls[
            ("test-inst-net", "admin.vm.List", None, None)
        ] = b"0\x00test-inst-net class=AppVM state=Halted\n"
        self.app.expected_calls[
            ("test-inst-net", "admin.vm.CurrentState", None, None)
        ] = b"0\x00power_state=Halted"
        for prop in (
            "netvm",
            "default_dispvm",
            "management_dispvm",
            "guivm",
            "audiovm",
            "relayvm",
            "template",
        ):
            self.app.expected_calls[
                ("test-inst-net", "admin.vm.property.Get", prop, None)
            ] = b"0\x00default=True type=vm "
        self.app.expected_calls[
            ("test-inst-net", "admin.vm.Remove", None, None)
        ] = b"0\x00"
        problems = asyncio.run(
            integ.finish_test(
                integ.AsyncQubes(self.app), {"sys-firewall": False}, saved
            )
        )
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "default_netvm: sys-firewall -> test-inst-net", problems[0]
        )
        # the qubes are removed after the properties are restored
        calls = [call[1] for call in self.app.actual_calls]
        self.assertLess(
            calls.index("admin.property.Reset"), calls.index("admin.vm.Remove")
        )
        self.assertAllCalled()


class TC_21_FinishTestFake(qubesadmin.tests.QubesTestCase):
    """finish_test() with fake restore and removal"""

    def run_finish(
        self,
        restore: Callable[
            [
                qubesadmin.app.QubesBase,
                Mapping[str, tuple[object, bool | None]],
            ],
            tuple[dict[str, tuple[object, object]], list[str]],
        ],
        allow_changes: bool = False,
    ) -> tuple[list[str], list[str]]:
        """Run finish_test() with *restore* as restore_global_properties();
        return (problems, removed qubes)"""
        removed: list[str] = []

        class Domains(list):
            """A list of qubes with qubesadmin's clear_cache()"""

            def clear_cache(self) -> None:
                """Nothing to clear"""

        class QApp:
            """A qubesadmin app with a test qube"""

            domains = Domains([FakeVM("test-inst-a")])

        class App:
            """An AsyncQubes of QApp"""

            app = QApp()

        async def remove_vms(
            _app: integ.AsyncQubes,
            vms: Iterable[integ.AsyncVM | qubesadmin.vm.QubesVM],
        ) -> None:
            removed.extend(vm.name for vm in vms)

        orig = integ.restore_global_properties, integ.remove_vms
        # fakes with other parameter names
        integ.restore_global_properties, integ.remove_vms = (
            restore,  # type: ignore[assignment]
            remove_vms,  # type: ignore[assignment]
        )
        try:
            problems = asyncio.run(
                integ.finish_test(
                    typing.cast(integ.AsyncQubes, App()), {}, {}, allow_changes
                )
            )
        finally:
            integ.restore_global_properties, integ.remove_vms = orig
        return problems, removed

    def test_000_allowed_changes(self) -> None:
        """with allow_changes, restored properties are not a problem"""
        problems, removed = self.run_finish(
            lambda app, saved: ({"default_dispvm": ("a", "b")}, []),
            allow_changes=True,
        )
        self.assertEqual(problems, [])
        self.assertEqual(removed, ["test-inst-a"])

    def test_001_restore_fails(self) -> None:
        """when restoring fails, the qubes are still removed"""

        def restore(
            app: qubesadmin.app.QubesBase,
            saved: Mapping[str, tuple[object, bool | None]],
        ) -> typing.NoReturn:
            raise qubesadmin.exc.QubesException("no")

        problems, removed = self.run_finish(restore)
        self.assertEqual(len(problems), 1)
        self.assertIn("cannot restore", problems[0])
        self.assertEqual(removed, ["test-inst-a"])


class TC_22_RestoreErrors(qubesadmin.tests.QubesTestCase):
    """restore_global_properties() when a property cannot be set back"""

    def test_000_go_on(self) -> None:
        """a failing property is reported, the others are restored"""
        self.app.expected_calls[("dom0", "admin.property.List", None, None)] = (
            b"0\x00default_netvm\ndefault_template\n"
        )
        for prop, value in (
            ("default_netvm", "test-inst-net"),
            ("default_template", "debian"),
        ):
            self.app.expected_calls[
                ("dom0", "admin.property.Get", prop, None)
            ] = "0\x00default=False type=vm {}".format(value).encode()
        self.app.expected_calls[
            ("dom0", "admin.property.Set", "default_netvm", b"sys-firewall")
        ] = b"2\x00QubesException\x00\x00refused\x00"
        self.app.expected_calls[
            ("dom0", "admin.property.Set", "default_template", b"fedora")
        ] = b"0\x00"
        changed, errors = integ.restore_global_properties(
            self.app,
            {
                "default_netvm": ("sys-firewall", False),
                "default_template": ("fedora", False),
            },
        )
        self.assertEqual(len(changed), 2)
        self.assertEqual(len(errors), 1)
        self.assertIn("default_netvm", errors[0])
        self.assertAllCalled()

    def test_001_default_moved(self) -> None:
        """a default value changed by something else is not reported"""
        self.app.expected_calls[("dom0", "admin.property.List", None, None)] = (
            b"0\x00default_pool\n"
        )
        self.app.expected_calls[
            ("dom0", "admin.property.Get", "default_pool", None)
        ] = b"0\x00default=True type=str test-pool"
        self.assertEqual(
            integ.restore_global_properties(
                self.app, {"default_pool": ("lvm", True)}
            ),
            ({}, []),
        )
        self.assertAllCalled()

    def test_002_unreadable(self) -> None:
        """a property that could not be read before the test is left as
        it is"""
        self.app.expected_calls[("dom0", "admin.property.List", None, None)] = (
            b"0\x00default_kernel\n"
        )
        self.app.expected_calls[
            ("dom0", "admin.property.Get", "default_kernel", None)
        ] = b"0\x00default=False type=str 6.1"
        self.assertEqual(
            integ.restore_global_properties(
                self.app, {"default_kernel": (integ.UNREADABLE, None)}
            ),
            ({}, []),
        )
        self.assertAllCalled()


class TC_23_FinishTestFreshList(qubesadmin.tests.QubesTestCase):
    """finish_test() lists the qubes again"""

    def test_000_dispvm_started_by_another_process(self) -> None:
        """a DispVM appearing after the list was loaded is removed"""
        self.app.expected_calls[("dom0", "admin.vm.List", None, None)] = [
            b"0\x00sys-net class=AppVM state=Running\n",
            b"0\x00sys-net class=AppVM state=Running\n"
            b"disp7 class=DispVM state=Running\n",
        ]
        list(self.app.domains)  # loads (and keeps) the first list
        self.app.expected_calls[
            ("disp7", "admin.vm.property.Get", "template", None)
        ] = b"0\x00default=False type=vm default-dvm"
        self.app.expected_calls[
            ("disp7", "admin.vm.property.Get", "is_preload", None)
        ] = b"0\x00default=True type=bool False"
        removed: list[str] = []

        async def remove_vms(
            _app: integ.AsyncQubes,
            vms: Iterable[integ.AsyncVM | qubesadmin.vm.QubesVM],
        ) -> None:
            removed.extend(vm.name for vm in vms)

        orig = integ.restore_global_properties, integ.remove_vms
        integ.restore_global_properties = lambda app, saved: ({}, [])
        # a fake with other parameter names
        integ.remove_vms = remove_vms  # type: ignore[assignment]
        try:
            asyncio.run(
                integ.finish_test(
                    integ.AsyncQubes(self.app), {"sys-net": False}, {}
                )
            )
        finally:
            integ.restore_global_properties, integ.remove_vms = orig
        self.assertEqual(removed, ["disp7"])


class TC_30_Refresh(qubesadmin.tests.QubesTestCase):
    """the list of qubes is not kept between lookups"""

    def test_000_new_qube_seen(self) -> None:
        """a qube created behind qubesadmin's back is found"""
        async_app = integ.AsyncQubes(self.app)
        self.app.expected_calls[("dom0", "admin.vm.List", None, None)] = [
            b"0\x00test-vm class=AppVM state=Halted\n",
            b"0\x00test-vm class=AppVM state=Halted\n"
            b"disp123 class=DispVM state=Running\n",
        ]
        self.assertEqual(async_app.domains["test-vm"].name, "test-vm")
        self.assertEqual(async_app.domains["disp123"].name, "disp123")
        self.assertAllCalled()


class TC_40_AddedByTest(qubesadmin.tests.QubesTestCase):
    """_added_by_test()"""

    # pylint: disable=protected-access
    def test_000_cases(self) -> None:
        """test qubes, their DispVMs, new non-preloaded DispVMs"""
        before = {"sys-net": False, "disp1": False, "disp5": True}
        cases = [
            (FakeVM("test-inst-vm"), True),
            (FakeVM("sys-net"), False),
            (FakeVM("new-qube"), False),
            (FakeDispVM("disp1", "default-dvm"), False),
            (FakeDispVM("disp2", "default-dvm"), True),
            (FakeDispVM("disp3", "default-dvm", is_preload=True), False),
            (FakeDispVM("disp4", "test-inst-dvm", is_preload=True), True),
            # preloaded before the test, used by it
            (FakeDispVM("disp5", "default-dvm"), True),
        ]
        for vm, expected in cases:
            self.assertEqual(
                integ._added_by_test(as_vm(vm), before), expected, vm.name
            )


class ShellVM(FakeVM):
    """A qube whose run_service() runs the shell locally, and records how"""

    def __init__(
        self, name: str, root_exec: bool = False, os_name: str = "Linux"
    ) -> None:
        super().__init__(name)
        self.calls: list[tuple[str, object]] = []
        self.prefixes: list[bytes | None] = []
        self.features = self
        self.root_exec = root_exec
        self.os_name = os_name

    def check_with_template(self, feature: str, default: object) -> object:
        """The features, as qubesadmin features"""
        if feature == "supported-rpc.qubes.VMRootExec":
            return self.root_exec
        if feature == "os":
            return self.os_name
        return default

    def run_service(
        self,
        service: str,
        prefix_data: bytes | None = None,
        **kwargs: typing.Any,
    ) -> subprocess.Popen[bytes]:
        """Run bash with *prefix_data* then stdin as its input"""
        self.calls.append((service, kwargs.get("user")))
        # pylint: disable=consider-using-with
        proc = subprocess.Popen(
            ["bash"],
            stdin=subprocess.PIPE,
            stdout=kwargs.pop("stdout", subprocess.PIPE),
            stderr=kwargs.pop("stderr", subprocess.PIPE),
            # a shell without startup files
            env={"PATH": os.environ["PATH"], "SHELL": "/bin/sh"},
        )
        self.prefixes.append(prefix_data)
        if prefix_data:
            assert proc.stdin is not None
            # like qubesadmin for dom0: written to stdin, not flushed
            proc.stdin.write(prefix_data)
        return proc


class TC_50_AsyncVMMethods(qubesadmin.tests.QubesTestCase):
    """the asyncio methods of AsyncVM"""

    def test_000_run_with_args_blocked(self) -> None:
        """vm.run_with_args() points to run_for_stdio()"""
        vm = integ.AsyncVM(as_vm(FakeVM("test-vm")))
        with self.assertRaisesRegex(AttributeError, "run_for_stdio"):
            vm.run_with_args("true")  # pylint: disable=not-callable

    def test_001_run_streams(self) -> None:
        """vm.run() gives a process with asyncio streams, the command sent
        before the stdin data"""
        vm = ShellVM("test-vm")

        async def run() -> tuple[bytes, int]:
            proc = await integ.AsyncVM(as_vm(vm)).run(
                "read line; echo got $line"
            )
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(b"data\n")
            await proc.stdin.drain()
            proc.stdin.close()
            stdout = await proc.stdout.read()
            return stdout, await proc.wait()

        stdout, returncode = asyncio.run(run())
        self.assertEqual(stdout, b"got data\n")
        self.assertEqual(returncode, 0)
        self.assertEqual(vm.calls, [("qubes.VMShell", None)])

    def test_002_communicate(self) -> None:
        """communicate() sends the input, gives the output and exit code"""
        vm = ShellVM("test-vm")

        async def run() -> tuple[tuple[bytes, bytes], int | None]:
            proc = await integ.AsyncVM(as_vm(vm)).run(
                "cat; echo err >&2; exit 3"
            )
            return await proc.communicate(b"x" * 100000), proc.returncode

        (stdout, stderr), returncode = asyncio.run(run())
        self.assertEqual(stdout, b"x" * 100000)
        self.assertEqual(stderr, b"err\n")
        self.assertEqual(returncode, 3)

    def test_003_root(self) -> None:
        """user="root" uses qubes.VMRootShell when the qube has it"""
        vm = ShellVM("test-vm", root_exec=True)

        async def run() -> None:
            proc = await integ.AsyncVM(as_vm(vm)).run("true", user="root")
            await proc.communicate()

        asyncio.run(run())
        self.assertEqual(vm.calls, [("qubes.VMRootShell", None)])
        vm = ShellVM("test-vm")
        asyncio.run(run())
        self.assertEqual(vm.calls, [("qubes.VMShell", "root")])

    def test_004_multiline(self) -> None:
        """a command of several lines does not read its own end, and a last
        blank line is fine"""
        vm = ShellVM("test-vm")

        async def run() -> tuple[bytes, bytes]:
            proc = await integ.AsyncVM(as_vm(vm)).run("cat\necho $?\n   \n")
            return await proc.communicate(b"in")

        self.assertEqual(asyncio.run(run()), (b"in0\n", b""))

    def test_005_eof(self) -> None:
        """the caller gets EOF when the command closes stdout, while it
        still runs"""
        vm = ShellVM("test-vm")

        async def run() -> bytes:
            proc = await integ.AsyncVM(as_vm(vm)).run(
                "echo x; exec >&-; exec sleep 5"
            )
            assert proc.stdout is not None
            stdout = await asyncio.wait_for(proc.stdout.read(), timeout=3)
            proc.kill()
            await proc.communicate()
            return stdout

        self.assertEqual(asyncio.run(run()), b"x\n")

    def test_006_run_for_stdio(self) -> None:
        """run_for_stdio() runs a command of several lines with input, and
        gives the command itself in the error"""
        vm = integ.AsyncVM(as_vm(ShellVM("test-vm")))
        command = "cat\necho $?\n"
        self.assertEqual(
            asyncio.run(vm.run_for_stdio(command, input=b"in")), (b"in0\n", b"")
        )
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            asyncio.run(vm.run_for_stdio("exit 4"))
        self.assertEqual(ctx.exception.cmd, "exit 4")
        self.assertEqual(ctx.exception.returncode, 4)

    def test_007_windows(self) -> None:
        """the command is passed as is to a Windows qube"""
        shell_vm = ShellVM("test-vm", os_name="Windows")
        # the fake shell is not cmd.exe: only what is sent matters
        with contextlib.suppress(subprocess.CalledProcessError):
            asyncio.run(
                integ.AsyncVM(as_vm(shell_vm)).run_for_stdio("dir\nver")
            )
        self.assertEqual(shell_vm.prefixes, [b"dir\nver& exit\n"])

    def test_008_run_service_no_stdin(self) -> None:
        """run_service() with only stdout piped"""

        class EchoVM(FakeVM):
            """run_service() runs echo"""

            @staticmethod
            def run_service(
                service: str, **kwargs: typing.Any
            ) -> subprocess.Popen[bytes]:
                """Run echo, with the pipes asked for"""
                kwargs.pop("autostart")
                # pylint: disable=consider-using-with
                return subprocess.Popen(["echo", service], **kwargs)

        async def run() -> tuple[tuple[bytes, bytes], int | None]:
            proc = await integ.AsyncVM(as_vm(EchoVM("test-vm"))).run_service(
                "test.Echo", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE
            )
            self.assertIsNone(proc.stdin)
            self.assertIsNone(proc.stderr)
            return await proc.communicate(), proc.returncode

        self.assertEqual(asyncio.run(run()), ((b"test.Echo\n", None), 0))

    def test_009_wait_cancelled(self) -> None:
        """a timed-out wait() does not keep waiting in a thread"""
        vm = ShellVM("test-vm")

        async def run() -> tuple[tuple[bytes, bytes], int | None]:
            proc = await integ.AsyncVM(as_vm(vm)).run("exec sleep 5")
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=0.3)
            proc.kill()
            return await proc.communicate(), proc.returncode

        start = time.monotonic()
        self.assertEqual(asyncio.run(run())[1], -9)
        self.assertLess(time.monotonic() - start, 3)

    def test_010_cancelled_for_stdio(self) -> None:
        """the process of a cancelled run_for_stdio() is killed"""
        vm = ShellVM("test-vm")
        procs: list[subprocess.Popen[bytes]] = []
        run_service = vm.run_service

        def recorded(
            *args: typing.Any, **kwargs: typing.Any
        ) -> subprocess.Popen[bytes]:
            procs.append(run_service(*args, **kwargs))
            return procs[-1]

        vm.run_service = recorded  # type: ignore[method-assign]

        async def run() -> None:
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(
                    integ.AsyncVM(as_vm(vm)).run_for_stdio("exec sleep 5"), 0.3
                )

        asyncio.run(run())
        self.assertEqual(procs[0].poll(), -9)

    def test_011_run_service_for_stdio(self) -> None:
        """run_service_for_stdio() gives the output, and the service name in
        the error"""
        vm = integ.AsyncVM(as_vm(ShellVM("test-vm")))
        self.assertEqual(
            asyncio.run(vm.run_service_for_stdio("test.Sh", input=b"echo hi")),
            (b"hi\n", b""),
        )
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            asyncio.run(vm.run_service_for_stdio("test.Sh", input=b"exit 2"))
        self.assertEqual(ctx.exception.cmd, "test.Sh")

    def test_012_cancelled_while_starting(self) -> None:
        """a call cancelled while qubesadmin starts the process (and the
        qube) does not leave the process running"""
        vm = ShellVM("test-vm")
        procs: list[subprocess.Popen[bytes]] = []
        run_service = vm.run_service

        def slow(
            *args: typing.Any, **kwargs: typing.Any
        ) -> subprocess.Popen[bytes]:
            time.sleep(0.5)
            procs.append(run_service(*args, **kwargs))
            return procs[-1]

        vm.run_service = slow  # type: ignore[method-assign]

        async def run() -> None:
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(
                    integ.AsyncVM(as_vm(vm)).run_for_stdio("exec sleep 30"), 0.1
                )

        asyncio.run(run())  # waits for the thread
        self.assertEqual(procs[0].poll(), -9)

    def test_013_cancelled_with_child(self) -> None:
        """a cancelled call returns at once, also when a child of the killed
        process holds its pipes"""
        vm = integ.AsyncVM(as_vm(ShellVM("test-vm")))

        async def run() -> None:
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(vm.run_for_stdio("sleep 3 & wait"), 0.3)

        start = time.monotonic()
        asyncio.run(run())
        self.assertLess(time.monotonic() - start, 2)

    def test_014_qubesadmin_vm(self) -> None:
        """run() gives qubesadmin the command for qubes.VMShell"""
        app = qubesadmin.tests.QubesTest()
        assert app.expected_calls is not None
        app.expected_calls[
            ("test-vm", "admin.vm.feature.CheckWithTemplate", "os", None)
        ] = b"2\x00QubesFeatureNotFoundError\x00\x00Feature not set\x00"
        calls = []

        def run_service(
            dest: str, service: str, **kwargs: typing.Any
        ) -> subprocess.Popen[bytes]:
            calls.append(
                (
                    dest,
                    service,
                    kwargs.pop("prefix_data"),
                    kwargs.pop("autostart"),
                )
            )
            # pylint: disable=consider-using-with
            return subprocess.Popen(["true"], **kwargs)

        app.run_service = run_service
        vm = integ.AsyncVM(qubesadmin.vm.QubesVM(app, "test-vm"))

        async def run() -> None:
            proc = await vm.run("echo 'x'")
            await proc.communicate()

        asyncio.run(run())
        expected = (
            b'exec "${SHELL:-/bin/sh}" -c '
            + shlex.quote("echo 'x'").encode()
            + b"; exit\n"
        )
        self.assertEqual(calls, [("test-vm", "qubes.VMShell", expected, False)])

    def test_015_cancelled_with_input(self) -> None:
        """a cancelled call drops its unsent input, also when a child holds
        stdin"""
        vm = integ.AsyncVM(as_vm(ShellVM("test-vm")))

        async def run() -> int:
            proc = await vm.run("exec 3<&0; sleep 3 <&3 & exec 3<&-; wait")
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(
                    proc.checked_communicate("x", b"x" * 1000000), 0.3
                )
            assert proc.stdin is not None
            return proc.stdin.transport.get_write_buffer_size()

        self.assertEqual(asyncio.run(run()), 0)

    def test_016_no_autostart(self) -> None:
        """run() and run_service() default to autostart=False"""

        class RecordingVM(FakeVM):
            """run_service() records its autostart"""

            def __init__(self, name: str) -> None:
                super().__init__(name)
                self.autostart: list[object] = []
                self.features = self

            @staticmethod
            def check_with_template(_feature: str, default: object) -> object:
                """No features"""
                return default

            def run_service(
                self, _service: str, **kwargs: object
            ) -> subprocess.Popen[bytes]:
                """Record autostart, run true"""
                self.autostart.append(kwargs.pop("autostart", "unset"))
                # pylint: disable=consider-using-with
                return subprocess.Popen(["true"], stdin=subprocess.PIPE)

        class RecordingDispVM(RecordingVM):
            """A new disposable"""

        vm, dispvm = RecordingVM("test-vm"), RecordingDispVM("disp1")

        async def run() -> None:
            for target in (vm, dispvm):
                await (await integ.AsyncVM(as_vm(target)).run("true")).wait()
                await (
                    await integ.AsyncVM(as_vm(target)).run_service(
                        "test.Service"
                    )
                ).wait()
            await (
                await integ.AsyncVM(as_vm(vm)).run_service(
                    "test.S", autostart=True
                )
            ).wait()

        with unittest.mock.patch.object(
            qubesadmin.vm, "DispVMWrapper", RecordingDispVM
        ):
            asyncio.run(run())
        self.assertEqual(vm.autostart, [False, False, True])
        self.assertEqual(dispvm.autostart, ["unset", "unset"])


SAMPLE_TEST = """\
import pytest

class FakeVM:
    pass

class FakeApp:
    async def add_new_vm(self, cls, name, label, template):
        vm = FakeVM()
        vm.args = (cls, name, label, template)
        vm.features = {}
        return vm

@pytest.fixture
def admin_app():
    return FakeApp()

@pytest.mark.asyncio(loop_scope="session")
async def test_make_vm(make_vm):
    vm = await make_vm("vm", template="tpl", netvm=None)
    assert vm.args == ("AppVM", "test-inst-vm", "red", "tpl")
    assert vm.netvm is None
    assert vm.features == {"no-logs-cleanup": True}
"""


ADMIN_APP_CONFTEST = """\
import qubesadmin

class Domains(list):
    def clear_cache(self):
        pass

class FakeQubes:
    def __init__(self):
        object.__setattr__(self, "domains", Domains())
        object.__setattr__(self, "props", {"default_kernel": ["6.1", False]})

    def property_list(self):
        return list(self.props)

    def property_is_default(self, prop):
        return self.props[prop][1]

    def __getattr__(self, prop):
        try:
            return self.props[prop][0]
        except KeyError:
            raise AttributeError(prop)

    def __setattr__(self, prop, value):
        self.props[prop] = [value, False]

APP = FakeQubes()
qubesadmin.Qubes = lambda: APP
pytest_plugins = ["qubesadmin.tests.integ"]
"""

ADMIN_APP_TEST = """\
import pytest
from conftest import APP

@pytest.mark.asyncio(loop_scope="session")
async def test_000_changed(admin_app):
    admin_app.default_kernel = "6.2"

@pytest.mark.asyncio(loop_scope="session")
async def test_001_allowed(admin_app, allow_global_changes):
    assert admin_app.default_kernel == "6.1"
    admin_app.default_kernel = "6.2"

def test_002_restored():
    assert APP.default_kernel == "6.1"
"""


class TC_60_Fixtures(qubesadmin.tests.QubesTestCase):
    """the pytest fixtures, run by pytest in a subprocess"""

    def run_pytest(
        self, files: dict[str, str], *args: str
    ) -> subprocess.CompletedProcess[str]:
        """Run pytest on *files* ({name: content}) in a new directory"""
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in files.items():
                with open(
                    os.path.join(tmp, name), "w", encoding="utf-8"
                ) as file:
                    file.write(content)
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                [tmp, os.path.dirname(os.path.dirname(qubesadmin.__file__))]
                + sys.path[1:]
            )
            return subprocess.run(
                [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
                + list(args)
                + [tmp],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_000_make_vm(self) -> None:
        """make_vm adds the prefix, passes the template, sets properties, and
        keeps the logs of the qube"""
        proc = self.run_pytest(
            {
                "conftest.py": "pytest_plugins = ['qubesadmin.tests.integ']\n",
                "test_sample.py": SAMPLE_TEST,
            },
            "-q",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_001_admin_app(self) -> None:
        """admin_app restores changed global properties, and fails the test
        unless it requests allow_global_changes"""
        proc = self.run_pytest(
            {
                "conftest.py": ADMIN_APP_CONFTEST,
                "test_sample.py": ADMIN_APP_TEST,
            },
            "-rA",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("ERROR test_sample.py::test_000_changed", proc.stdout)
        self.assertIn("PASSED test_sample.py::test_001_allowed", proc.stdout)
        self.assertIn("PASSED test_sample.py::test_002_restored", proc.stdout)
