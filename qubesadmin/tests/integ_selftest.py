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
import os
import subprocess
import sys
import tempfile
import typing
from collections.abc import Callable, Iterable, Mapping

import qubesadmin
import qubesadmin.app
import qubesadmin.exc
import qubesadmin.tests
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

    def test_003_run_for_stdio(self) -> None:
        """run_for_stdio() runs the command through qubes.VMShell"""
        self.expect_list()
        self.app.expected_service_calls[("test-vm", "qubes.VMShell")] = b"out"
        self.app.expected_calls[
            ("test-vm", "admin.vm.feature.CheckWithTemplate", "os", None)
        ] = b"2\x00QubesFeatureNotFoundError\x00\x00Feature not set\x00"
        vm = self.async_app.domains["test-vm"]
        stdout, _ = asyncio.run(vm.run_for_stdio("echo out"))
        self.assertEqual(stdout, b"out")
        self.assertEqual(self.app.service_calls[0][0], "test-vm")
        self.assertEqual(self.app.service_calls[0][1], "qubes.VMShell")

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
                integ.finish_test(typing.cast(integ.AsyncQubes, App()), {}, {})
            )
        finally:
            integ.restore_global_properties, integ.remove_vms = orig
        return problems, removed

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


class TC_50_AsyncVMMethods(qubesadmin.tests.QubesTestCase):
    """blocking qubesadmin methods are not reachable"""

    def test_000_run_blocked(self) -> None:
        """vm.run() points to run_for_stdio()"""
        vm = integ.AsyncVM(as_vm(FakeVM("test-vm")))
        with self.assertRaisesRegex(AttributeError, "run_for_stdio"):
            vm.run("true")  # pylint: disable=not-callable


SAMPLE_TEST = """\
import pytest

class FakeVM:
    pass

class FakeApp:
    async def add_new_vm(self, cls, name, label, template):
        vm = FakeVM()
        vm.args = (cls, name, label, template)
        return vm

@pytest.fixture
def admin_app():
    return FakeApp()

@pytest.mark.asyncio(loop_scope="session")
async def test_make_vm(make_vm):
    vm = await make_vm("vm", template="tpl", netvm=None)
    assert vm.args == ("AppVM", "test-inst-vm", "red", "tpl")
    assert vm.netvm is None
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
    admin_app.app.default_kernel = "6.2"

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
        """make_vm adds the prefix, passes the template, sets properties"""
        proc = self.run_pytest(
            {
                "conftest.py": "pytest_plugins = ['qubesadmin.tests.integ']\n",
                "test_sample.py": SAMPLE_TEST,
            },
            "-q",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_001_admin_app(self) -> None:
        """admin_app restores changed global properties, and fails the
        test"""
        proc = self.run_pytest(
            {
                "conftest.py": ADMIN_APP_CONFTEST,
                "test_sample.py": ADMIN_APP_TEST,
            },
            "-rA",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("ERROR test_sample.py::test_000_changed", proc.stdout)
        self.assertIn("PASSED test_sample.py::test_002_restored", proc.stdout)
