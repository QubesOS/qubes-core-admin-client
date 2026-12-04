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

"""Helpers for pytest integration tests that use the Admin API of the qubesd
running in dom0.

To use them, load this module as a pytest plugin, with
``pytest_plugins = ["qubesadmin.tests.integ"]`` in the top conftest.py, and
mark the async tests with ``@pytest.mark.asyncio(loop_scope="session")``.
The module needs pytest and pytest-asyncio 1.3 or later.

The module provides two fixtures:

- ``admin_app``: an :py:class:`AsyncQubes` connected to qubesd. After each
  test, it removes the qubes that the test created and the disposables that
  appeared during the test. If the test changed global properties, it
  restores them and fails the test, unless the test requests the
  ``allow_global_changes`` fixture.
- ``make_vm``: a function that creates a test qube. Its name starts with
  :py:data:`VMPREFIX`.

qubesadmin is not asynchronous: a call such as starting a qube blocks until
the qube has started, and would block the event loop of an async test.
:py:class:`AsyncQubes` and :py:class:`AsyncVM` wrap the qubesadmin app and
qubes, and turn these calls into coroutines that run the qubesadmin call in
a thread. Their method names are those of the qubes-core-admin qube objects,
such as ``await vm.start()`` and ``await vm.run_for_stdio()``, so that tests
written for qubes-core-admin keep working. Other calls, such as reading a
property, are not wrapped. The wrappers are needed until qubesadmin has an
asyncio client (QubesOS/qubes-issues#4719).

All the calls share one qubesadmin app, which is not thread-safe: do not run
several of them at the same time. A cancelled call, for example on a test
timeout, stops waiting, but its thread runs until the qubesadmin call ends.
A cancelled ``run_for_stdio()`` or ``run_service_for_stdio()`` also kills
its processes.
"""

import asyncio
import functools
import logging
import os
import shlex
import subprocess
import time
import typing
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
)

import pytest
import pytest_asyncio

import qubesadmin
import qubesadmin.app
import qubesadmin.base
import qubesadmin.config
import qubesadmin.devices
import qubesadmin.exc
import qubesadmin.features
import qubesadmin.firewall
import qubesadmin.label
import qubesadmin.storage
import qubesadmin.tags
import qubesadmin.vm

#: name prefix of the qubes created by tests
VMPREFIX = "test-inst-"

_T = typing.TypeVar("_T")
_P = typing.ParamSpec("_P")


def _wrap(value: object) -> object:
    """A qubesadmin VM as :py:class:`AsyncVM`, other values as is"""
    if isinstance(value, qubesadmin.vm.QubesVM):
        return AsyncVM(value)
    return value


@typing.overload
def _unwrap(value: "AsyncVM") -> qubesadmin.vm.QubesVM: ...


@typing.overload
def _unwrap(value: _T) -> _T: ...


def _unwrap(value: object) -> object:
    """The qubesadmin VM of an :py:class:`AsyncVM`, other values as is"""
    # not getattr(value, "vm"): on a qubesadmin VM that reads a "vm" property
    return value.vm if isinstance(value, AsyncVM) else value


def _vmshell_input(vm: qubesadmin.vm.QubesVM, command: str) -> bytes:
    """The qubes.VMShell input running *command* like qubes-core-admin's
    ``vm.run()``: exec'd ``$SHELL -c``, so the command reads all of stdin
    and holds the only copy of the pipes (its EOF reaches the caller).
    Windows qubes get *command* as is."""
    if vm.features.check_with_template("os", "Linux") == "Windows":
        return (command.rstrip("\n") + "& exit\n").encode()
    return (
        'exec "${SHELL:-/bin/sh}" -c ' + shlex.quote(command) + "; exit\n"
    ).encode()


class AsyncVM:
    """A :py:class:`qubesadmin.vm.QubesVM` whose waiting calls are
    coroutines. Other attributes are those of the wrapped :py:attr:`vm`,
    with qubes given as :py:class:`AsyncVM`."""

    vm: qubesadmin.vm.QubesVM
    # attributes of the wrapped qube
    name: str
    log: logging.Logger
    tags: qubesadmin.tags.Tags
    features: qubesadmin.features.Features
    devices: qubesadmin.devices.DeviceManager
    firewall: qubesadmin.firewall.Firewall

    def __init__(self, vm: qubesadmin.vm.QubesVM) -> None:
        object.__setattr__(self, "vm", vm)

    #: blocking qubesadmin methods, and what to use instead
    _BLOCKING = {
        "run_with_args": "run_for_stdio()",
    }

    def __getattr__(self, name: str) -> typing.Any:
        if name in self._BLOCKING:
            raise AttributeError(
                "{} would block the event loop, use {}".format(
                    name, self._BLOCKING[name]
                )
            )
        return _wrap(getattr(self.vm, name))

    def __setattr__(self, name: str, value: object) -> None:
        setattr(self.vm, name, _unwrap(value))

    def __eq__(self, other: object) -> bool:
        return self.vm == _unwrap(other)

    def __str__(self) -> str:
        return str(self.vm)

    def __repr__(self) -> str:
        return "<AsyncVM {}>".format(self.vm.name)

    async def start(self) -> None:
        """Start the qube"""
        await asyncio.to_thread(self.vm.start)

    async def shutdown(self, force: bool = False, wait: bool = False) -> None:
        """Shut the qube down, see :py:meth:`qubesadmin.vm.QubesVM.shutdown`"""
        await asyncio.to_thread(self.vm.shutdown, force=force, wait=wait)

    async def pause(self) -> None:
        """Pause the qube"""
        await asyncio.to_thread(self.vm.pause)

    async def cleanup(self) -> None:
        """Remove the disposable after use (only for a disposable of
        :py:meth:`AsyncQubes.new_disposable`)"""
        await asyncio.to_thread(self.vm.cleanup)

    async def run_service_for_stdio(
        self, service: str, input: bytes | None = None, **kwargs: object
    ) -> tuple[bytes, bytes]:
        # pylint: disable=redefined-builtin
        """Call a qrexec service, return (stdout, stderr); raise
        :py:class:`subprocess.CalledProcessError` if it fails"""
        proc = await self.run_service(service, **kwargs)
        return await proc.checked_communicate(service, input)

    def _run_kwargs(self, kwargs: dict[str, object]) -> dict[str, object]:
        """*kwargs* for run_service(): autostart=False by default, except
        for a new disposable"""
        # a test must not hide a qube that died by starting it again
        if not isinstance(self.vm, qubesadmin.vm.DispVMWrapper):
            kwargs.setdefault("autostart", False)
        return kwargs

    async def run_service(
        self, service: str, **kwargs: object
    ) -> "AsyncProcess":
        """Call a qrexec service; return an :py:class:`AsyncProcess`. The
        arguments are those of :py:meth:`qubesadmin.vm.QubesVM.run_service`
        (but a halted qube is not started unless *autostart* is given, as
        in qubes-core-admin; stdin, stdout and stderr are pipes unless
        given, unlike in qubes-core-admin)."""
        return await AsyncProcess.start(
            self.vm.run_service, service, **self._run_kwargs(kwargs)
        )

    async def run(
        self, command: str, user: str | None = None, **kwargs: object
    ) -> "AsyncProcess":
        """Run the shell *command* in the qube, like qubes-core-admin's
        ``vm.run()``; return an :py:class:`AsyncProcess`, its stdin free for
        the command. As for :py:meth:`run_service`, stdin, stdout and
        stderr are pipes unless given (``stdout=None`` to inherit it). The
        command goes on the qrexec-client command line: it must be shorter
        than 128 KiB."""

        def prepare() -> subprocess.Popen[bytes]:
            service = "qubes.VMShell"
            options: dict[str, object] = {"user": user}
            # like qubesadmin.vm.QubesVM.run()
            if user == "root" and self.vm.features.check_with_template(
                "supported-rpc.qubes.VMRootExec", False
            ):
                service = "qubes.VMRootShell"
                options = {}
            # sent before stdin
            options["prefix_data"] = _vmshell_input(self.vm, command)
            return self.vm.run_service(
                service, **options, **self._run_kwargs(kwargs)
            )

        return await AsyncProcess.start(prepare)

    async def run_for_stdio(
        self,
        command: str,
        user: str | None = None,
        input: bytes | None = None,
        **kwargs: object,
    ) -> tuple[bytes, bytes]:
        # pylint: disable=redefined-builtin
        """Run the shell *command* in the qube (see :py:meth:`run`), return
        (stdout, stderr); raise :py:class:`subprocess.CalledProcessError`
        if it fails"""

        proc = await self.run(command, user=user, **kwargs)
        return await proc.checked_communicate(command, input)


class AsyncVMCollection:
    """The qubes of an :py:class:`AsyncQubes`, as :py:class:`AsyncVM`"""

    def __init__(self, app: qubesadmin.app.QubesBase) -> None:
        self._app = app

    def _domains(self) -> qubesadmin.app.VMCollection:
        """The qubesadmin collection, with a fresh list of qubes"""
        # qubesadmin keeps the list once loaded, but qubes come and go
        # (DispVMs, qvm-* tools run by tests...)
        self._app.domains.clear_cache()
        return self._app.domains

    def __getitem__(
        self, name: str | AsyncVM | qubesadmin.vm.QubesVM
    ) -> AsyncVM:
        name = str(name)
        domains = self._domains()
        # a new object: qubesadmin keeps one per qube, with cached volumes
        domains.clear_cache(invalidate_name=name)
        return AsyncVM(domains[name])

    def __contains__(self, name: object) -> bool:
        return str(name) in self._domains()


def _discard(popen: subprocess.Popen[bytes]) -> None:
    """Kill the process of *popen*, close its pipes, reap it"""
    popen.kill()
    for pipe in (popen.stdin, popen.stdout, popen.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:  # unflushed data
                pass
    popen.wait()


class AsyncProcess:
    """A :py:class:`subprocess.Popen` used like an
    :py:class:`asyncio.subprocess.Process`: :py:attr:`stdin` is an
    :py:class:`asyncio.StreamWriter`, :py:attr:`stdout` and
    :py:attr:`stderr` are :py:class:`asyncio.StreamReader` (or None, as
    the pipes of the process)."""

    popen: subprocess.Popen[bytes]
    stdin: asyncio.StreamWriter | None
    stdout: asyncio.StreamReader | None
    stderr: asyncio.StreamReader | None
    _transports: list[asyncio.BaseTransport]

    def __init__(self, popen: subprocess.Popen[bytes]) -> None:
        self.popen = popen
        self.stdin = self.stdout = self.stderr = None
        self._transports = []

    @classmethod
    async def start(
        cls,
        func: Callable[_P, subprocess.Popen[bytes]],
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> "AsyncProcess":
        """Call *func* (giving a :py:class:`subprocess.Popen`) in a thread,
        and :py:meth:`adopt` its process. If cancelled, the process is
        killed."""
        # not a task: nothing cancels it, so the callback below gets the
        # process
        future = asyncio.get_running_loop().run_in_executor(
            None, functools.partial(func, *args, **kwargs)
        )
        try:
            popen = await asyncio.shield(future)
        except asyncio.CancelledError:

            def discard_started(
                started: asyncio.Future[subprocess.Popen[bytes]],
            ) -> None:
                if not started.cancelled() and started.exception() is None:
                    _discard(started.result())

            future.add_done_callback(discard_started)
            raise
        return await cls.adopt(popen)

    @classmethod
    async def adopt(cls, popen: subprocess.Popen[bytes]) -> "AsyncProcess":
        """Make an :py:class:`AsyncProcess` of *popen*, on the running loop.
        If that fails (or is cancelled), the process is killed."""
        self = cls(popen)
        try:
            await self._connect()
        except BaseException:
            self._close_transports()
            _discard(popen)
            raise
        return self

    async def _connect(self) -> None:
        """Put asyncio streams on the pipes of the process"""
        loop = asyncio.get_running_loop()
        for name in ("stdout", "stderr"):
            pipe = getattr(self.popen, name)
            if pipe is not None:
                reader = asyncio.StreamReader()
                transport, _ = await loop.connect_read_pipe(
                    functools.partial(asyncio.StreamReaderProtocol, reader),
                    pipe,
                )
                self._transports.append(transport)
                setattr(self, name, reader)
        if self.popen.stdin is not None:
            # qubesadmin may have written prefix data to it
            self.popen.stdin.flush()
            # a protocol with a reader, for StreamWriter.wait_closed()
            write_transport, protocol = await loop.connect_write_pipe(
                lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()),
                self.popen.stdin,
            )
            self._transports.append(write_transport)
            self.stdin = asyncio.StreamWriter(
                write_transport, protocol, None, loop
            )

    def _close_transports(self) -> None:
        """Close the streams of the pipes now (also before EOF, dropping
        unsent input)"""
        for transport in self._transports:
            if not isinstance(transport, asyncio.WriteTransport):
                transport.close()
            # close() would wait to send the buffer; abort() fails once closed
            elif (
                not transport.is_closing() or transport.get_write_buffer_size()
            ):
                transport.abort()

    @property
    def returncode(self) -> int | None:
        """The exit code, None while it runs"""
        return self.popen.poll()

    async def wait(self) -> int:
        """Wait for the process to end (not for its pipes to close), return
        its exit code. Not in a thread: cancelling the wait stops it."""
        pidfd_open = getattr(os, "pidfd_open", None)
        pidfd = None
        if pidfd_open is not None and self.popen.poll() is None:
            try:
                # pylint: disable-next=not-callable
                pidfd = pidfd_open(self.popen.pid)
            except OSError:  # reaped meanwhile
                pass
        if pidfd is not None:
            loop = asyncio.get_running_loop()
            exited = loop.create_future()

            def set_exited() -> None:
                if not exited.done():
                    exited.set_result(None)

            loop.add_reader(pidfd, set_exited)
            try:
                await exited
            finally:
                loop.remove_reader(pidfd)
                os.close(pidfd)
        while self.popen.poll() is None:  # without pidfd
            await asyncio.sleep(0.1)
        return self.popen.wait()

    async def communicate(
        self, input: bytes | None = None
    ) -> tuple[bytes, bytes]:
        # pylint: disable=redefined-builtin
        """Send *input*, close stdin, read stdout and stderr until EOF, wait
        for the process to end; return (stdout, stderr)"""

        async def feed() -> None:
            if self.stdin is None:
                return
            try:
                if input:
                    self.stdin.write(input)
                    await self.stdin.drain()
                self.stdin.close()
                await self.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the process does not read it all

        async def read(stream: asyncio.StreamReader | None) -> bytes | None:
            return None if stream is None else await stream.read()

        _, stdout, stderr = await asyncio.gather(
            feed(), read(self.stdout), read(self.stderr)
        )
        await self.wait()
        # None only for a pipe not asked for, as in asyncio's communicate()
        return typing.cast(tuple[bytes, bytes], (stdout, stderr))

    async def checked_communicate(
        self, cmd: str, input: bytes | None = None
    ) -> tuple[bytes, bytes]:
        # pylint: disable=redefined-builtin
        """:py:meth:`communicate`; raise
        :py:class:`subprocess.CalledProcessError` (for *cmd*) if the
        process fails. If cancelled, the process is killed (and its pipes
        closed: a child of it may still hold them)."""
        try:
            stdout, stderr = await self.communicate(input)
        except BaseException:
            self.kill()
            self._close_transports()
            await self.wait()
            raise
        if self.returncode:
            raise subprocess.CalledProcessError(
                self.returncode, cmd, stdout, stderr
            )
        return stdout, stderr

    def terminate(self) -> None:
        """Terminate the process"""
        self.popen.terminate()

    def kill(self) -> None:
        """Kill the process"""
        self.popen.kill()


class _CloneOptions(typing.TypedDict, total=False):
    """Keyword arguments of :py:meth:`qubesadmin.Qubes.clone_vm`"""

    pool: str | None
    pools: dict | None
    ignore_errors: bool
    ignore_volumes: list | None
    ignore_devices: bool


class _NewVMOptions(typing.TypedDict, total=False):
    """Keyword arguments of :py:meth:`qubesadmin.Qubes.add_new_vm`"""

    pool: str | None
    pools: dict | None


class AsyncQubes:
    """A :py:class:`qubesadmin.Qubes` with coroutines to add and remove
    qubes. Global properties are read and set directly on this object."""

    app: qubesadmin.app.QubesBase
    # attributes of the wrapped app
    labels: qubesadmin.base.WrapperObjectsCollection[qubesadmin.label.Label]
    pools: qubesadmin.base.WrapperObjectsCollection[qubesadmin.storage.Pool]

    def __init__(self, app: qubesadmin.app.QubesBase | None = None) -> None:
        object.__setattr__(
            self, "app", qubesadmin.Qubes() if app is None else app
        )

    def __getattr__(self, name: str) -> typing.Any:
        if name == "run_service":
            raise AttributeError(
                "run_service would block the event loop, use"
                " vm.run_service() or vm.run_service_for_stdio()"
            )
        return _wrap(getattr(self.app, name))

    def __setattr__(self, name: str, value: object) -> None:
        setattr(self.app, name, _unwrap(value))

    @property
    def domains(self) -> AsyncVMCollection:
        """The qubes, see :py:class:`AsyncVMCollection`"""
        return AsyncVMCollection(self.app)

    async def clone_vm(
        self,
        src: str | AsyncVM | qubesadmin.vm.QubesVM,
        name: str,
        new_cls: str | None = None,
        **kwargs: typing.Unpack[_CloneOptions],
    ) -> AsyncVM:
        """Clone the qube *src* (its properties, features, tags and
        volumes) as *name*, see :py:meth:`qubesadmin.Qubes.clone_vm`; keep
        the logs of the clone after its removal, like ``make_vm``"""

        def clone() -> qubesadmin.vm.QubesVM:
            vm = self.app.clone_vm(
                _unwrap(src), name, new_cls=new_cls, **kwargs
            )
            vm.features["no-logs-cleanup"] = True
            return vm

        return AsyncVM(await asyncio.to_thread(clone))

    def new_disposable(
        self, appvm: str | AsyncVM | qubesadmin.vm.QubesVM | None = None
    ) -> AsyncVM:
        """A new disposable of *appvm* (default: the default disposable
        template), created when started or first called, see
        :py:meth:`qubesadmin.vm.DispVM.from_appvm`"""
        return AsyncVM(
            qubesadmin.vm.DispVM.from_appvm(
                self.app, None if appvm is None else str(appvm)
            )
        )

    async def add_new_vm(
        self,
        cls: str | type[qubesadmin.vm.QubesVM],
        name: str,
        label: str,
        template: str | AsyncVM | qubesadmin.vm.QubesVM | None = None,
        **kwargs: typing.Unpack[_NewVMOptions],
    ) -> AsyncVM:
        """Create a qube, see :py:meth:`qubesadmin.Qubes.add_new_vm`"""
        vm = await asyncio.to_thread(
            self.app.add_new_vm,
            cls,
            name,
            label,
            template=None if template is None else str(template),
            **kwargs,
        )
        return AsyncVM(vm)


def _template_name(vm: "AsyncVM | qubesadmin.vm.QubesVM") -> str | None:
    """Name of the template of *vm*, None if none (or if *vm* is gone)"""
    try:
        template = vm.template
    except (AttributeError, qubesadmin.exc.QubesException):
        return None
    return None if template is None else str(template)


def _remove_vms(
    app: qubesadmin.app.QubesBase,
    vms: Iterable[AsyncVM | qubesadmin.vm.QubesVM],
) -> list[str]:
    """Kill and remove *vms* of the qubesadmin *app*, after dropping the
    references between them; qubes based on another one of *vms* (as
    template) go first. Qubes that disappear meanwhile (a DispVM removed
    when killed) are skipped. Return the errors, as strings."""
    vms = [_unwrap(vm) for vm in vms]
    errors = []
    for vm in vms:
        try:
            if vm.klass != "RemoteVM" and vm.get_power_state() not in (
                "Halted",
                "NA",
            ):
                vm.kill()
        except (
            qubesadmin.exc.QubesVMNotStartedError,
            qubesadmin.exc.QubesVMNotFoundError,
        ):
            pass  # halted or gone meanwhile
        except qubesadmin.exc.QubesException as e:
            errors.append("{}: kill: {}".format(vm.name, e))
    app.domains.clear_cache()
    vms = [vm for vm in vms if vm.name in app.domains]
    names = {vm.name for vm in vms}
    for vm in vms:
        # the qube properties that can point at another qube being removed
        for prop in (
            "netvm",
            "default_dispvm",
            "management_dispvm",
            "guivm",
            "audiovm",
            "relayvm",
        ):
            try:
                if str(getattr(vm, prop, None)) in names:
                    setattr(vm, prop, None)
            except qubesadmin.exc.QubesException:
                pass
    templates = {vm.name: _template_name(vm) for vm in vms}
    remaining = list(vms)
    while remaining:
        used = {templates[vm.name] for vm in remaining}
        removable = [vm for vm in remaining if vm.name not in used]
        if not removable:
            errors.extend(
                "{}: not removed, template of another qube".format(vm.name)
                for vm in remaining
            )
            break
        for vm in removable:
            remaining.remove(vm)
            try:
                del app.domains[vm.name]
            except KeyError:
                pass  # already gone, e.g. a DispVM removed when killed
            except qubesadmin.exc.QubesException as e:
                # qubesd may be removing a killed DispVM itself
                if vm.klass != "DispVM" or not _gone_soon(app, vm.name):
                    errors.append("{}: remove: {}".format(vm.name, e))
    return errors


def _gone_soon(
    app: qubesadmin.app.QubesBase, name: str, timeout: float = 10
) -> bool:
    """Whether the qube *name* disappears within *timeout* seconds"""
    deadline = time.monotonic() + timeout
    while True:
        app.domains.clear_cache()
        if name not in app.domains:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.5)


async def remove_vms(
    app: AsyncQubes, vms: Iterable[AsyncVM | qubesadmin.vm.QubesVM]
) -> None:
    """Kill and remove *vms* (see :py:func:`_remove_vms`); raise
    :py:exc:`RuntimeError` listing the qubes that could not be removed"""
    try:
        errors = await asyncio.to_thread(_remove_vms, app.app, list(vms))
    except qubesadmin.exc.QubesException as e:
        errors = [str(e)]
    if errors:
        raise RuntimeError("; ".join(errors))


async def remove_test_vms(app: AsyncQubes) -> None:
    """Remove all the qubes named with :py:data:`VMPREFIX`, and their
    DispVMs"""

    def select() -> list[qubesadmin.vm.QubesVM]:
        app.app.domains.clear_cache()
        return [
            vm
            for vm in app.app.domains
            if vm.name.startswith(VMPREFIX)
            or vm.klass == "DispVM"
            and (_template_name(vm) or "").startswith(VMPREFIX)
        ]

    vms = await asyncio.to_thread(select)
    names = {vm.name for vm in vms}
    # a killed test may have left one: the qube cannot be removed then
    used = [
        "{} is {}".format(prop, value)
        for prop, (value, _) in (
            await asyncio.to_thread(global_properties, app.app)
        ).items()
        if value in names
    ]
    if used:
        raise RuntimeError(
            "global properties use test qubes ({}): set them back, for example"
            " with qubes-prefs".format(", ".join(used))
        )
    await remove_vms(app, vms)


# the value of a property that could not be read
UNREADABLE = object()


def global_properties(
    app: qubesadmin.app.QubesBase,
) -> dict[str, tuple[object, bool | None]]:
    """{property: (value, is default)} of the qubesadmin *app*; the value
    is :py:data:`UNREADABLE` if reading it failed"""
    result: dict[str, tuple[object, bool | None]] = {}
    for prop in app.property_list():
        try:
            value = getattr(app, prop)
            result[prop] = (
                None if value is None else str(value),
                app.property_is_default(prop),
            )
        except (AttributeError, qubesadmin.exc.QubesException):
            result[prop] = (UNREADABLE, None)
    return result


def restore_global_properties(
    app: qubesadmin.app.QubesBase,
    saved: Mapping[str, tuple[object, bool | None]],
) -> tuple[dict[str, tuple[object, object]], list[str]]:
    """Set back the properties of the qubesadmin *app* that changed since
    *saved* (see :py:func:`global_properties`); return them as
    {property: (old value, new value)}, and the errors (as strings)"""
    changed: dict[str, tuple[object, object]] = {}
    errors: list[str] = []
    for prop, (value, is_default) in global_properties(app).items():
        old_value, old_is_default = saved.get(prop, (value, is_default))
        # a default may follow another property, or the system
        if (
            (value, is_default) == (old_value, old_is_default)
            or (is_default and old_is_default)
            or UNREADABLE in (value, old_value)
        ):
            continue
        changed[prop] = (old_value, value)
        try:
            if old_is_default:
                delattr(app, prop)
            else:
                setattr(app, prop, old_value)
        except qubesadmin.exc.QubesException as e:
            errors.append("{}: {}".format(prop, e))
    return changed, errors


def _is_preload(vm: qubesadmin.vm.QubesVM) -> bool:
    """Whether *vm* is a preloaded DispVM"""
    try:
        return vm.klass == "DispVM" and bool(vm.is_preload)
    except (AttributeError, qubesadmin.exc.QubesException):
        return False


def list_vms(app: qubesadmin.app.QubesBase) -> dict[str, bool]:
    """{name: whether it is a preloaded DispVM} of the qubes of the
    qubesadmin *app*, for :py:func:`finish_test`"""
    app.domains.clear_cache()
    return {vm.name: _is_preload(vm) for vm in app.domains}


def _added_by_test(vm: qubesadmin.vm.QubesVM, before: dict[str, bool]) -> bool:
    """Whether *vm* is to be removed after a test: a test qube, a DispVM of
    a test qube (preloaded ones too), or a DispVM the test started or used
    (preloaded ones are started by qubesd itself). *before*: see
    :py:func:`list_vms`"""
    if vm.name.startswith(VMPREFIX):
        return True
    if vm.klass != "DispVM":
        return False
    if (_template_name(vm) or "").startswith(VMPREFIX):
        return True
    if vm.name not in before:
        return not _is_preload(vm)
    # a preloaded DispVM used by the test is not preloaded anymore
    return before[vm.name] and not _is_preload(vm)


async def finish_test(
    app: AsyncQubes,
    before: dict[str, bool],
    saved: Mapping[str, tuple[object, bool | None]],
    allow_changes: bool = False,
) -> list[str]:
    """Clean up after a test: restore the global properties *saved* before
    it, then remove the qubes it added (*before*: :py:func:`list_vms`
    before it). Return the problems found, as strings; changed properties
    are a problem unless *allow_changes*."""
    problems: list[str] = []
    try:
        changed, errors = await asyncio.to_thread(
            restore_global_properties, app.app, saved
        )
    except qubesadmin.exc.QubesException as e:
        changed, errors = {}, [str(e)]
    problems.extend(
        "cannot restore global properties: {}".format(e) for e in errors
    )
    if changed and not allow_changes:
        problems.append(
            "the test changed global properties (restored now): {}".format(
                ", ".join(
                    "{}: {} -> {}".format(prop, old, new)
                    for prop, (old, new) in changed.items()
                )
            )
        )

    def select() -> list[qubesadmin.vm.QubesVM]:
        # a fresh list: qubes may have been started by other processes
        app.app.domains.clear_cache()
        return [vm for vm in app.app.domains if _added_by_test(vm, before)]

    added = await asyncio.to_thread(select)
    try:
        await remove_vms(app, added)
    except RuntimeError as e:
        problems.append("cannot remove test qubes: {}".format(e))
    return problems


class MakeVM(typing.Protocol):
    """The ``make_vm`` fixture"""

    def __call__(
        self,
        name: str,
        cls: str = "AppVM",
        label: str = "red",
        template: str | AsyncVM | qubesadmin.vm.QubesVM | None = None,
        **props: object,
    ) -> Awaitable[AsyncVM]: ...


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _admin_app_session() -> AsyncIterator[AsyncQubes]:
    """The :py:class:`AsyncQubes` of the session, without leftover test
    qubes before and after it"""
    app = AsyncQubes()
    await remove_test_vms(app)
    yield app
    # each test removed its qubes already, this is only a safety net;
    # qubesd may be stopped by now (for tests running their own)
    if os.path.exists(qubesadmin.config.QUBESD_SOCKET):
        try:
            await remove_test_vms(app)
        except qubesadmin.exc.QubesDaemonCommunicationError:
            pass


@pytest.fixture
def allow_global_changes() -> None:
    """Request it in a test that changes global properties on purpose:
    they are still restored after it, without failing it"""


@pytest_asyncio.fixture(loop_scope="session")
async def admin_app(
    _admin_app_session: AsyncQubes, request: pytest.FixtureRequest
) -> AsyncIterator[AsyncQubes]:
    """:py:class:`AsyncQubes` on the running qubesd.

    After the test, the global properties must be as before (they are
    restored if not, see ``allow_global_changes``), and the qubes it
    added are removed. dom0 features are not checked.
    """
    # pylint: disable=redefined-outer-name
    app = _admin_app_session
    before = await asyncio.to_thread(list_vms, app.app)
    saved = await asyncio.to_thread(global_properties, app.app)
    yield app
    problems = await finish_test(
        app,
        before,
        saved,
        allow_changes="allow_global_changes" in request.fixturenames,
    )
    if problems:
        pytest.fail("\n".join(problems))


@pytest.fixture
def make_vm(admin_app: AsyncQubes) -> MakeVM:
    """Create a test qube: ``await make_vm(name, cls="AppVM",
    label="red", template=None, **properties)``. The name gets the
    :py:data:`VMPREFIX` prefix; the qube is removed after the test."""
    # pylint: disable=redefined-outer-name

    async def make(
        name: str,
        cls: str = "AppVM",
        label: str = "red",
        template: str | AsyncVM | qubesadmin.vm.QubesVM | None = None,
        **props: object,
    ) -> AsyncVM:
        vm = await admin_app.add_new_vm(
            cls, VMPREFIX + name, label, template=template
        )
        # keep its dom0 logs (guid, qrexec, console) after its removal,
        # for failed tests; also for the DispVMs based on it
        vm.features["no-logs-cleanup"] = True
        for prop, value in props.items():
            setattr(vm, prop, value)
        return vm

    return make
