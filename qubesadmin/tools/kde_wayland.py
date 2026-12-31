# -*- encoding: utf-8 -*-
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

"""Keyboard layout tracking for KDE Plasma Wayland sessions."""

import configparser
import logging
import os
import threading

# GLib/Gio is needed only to follow the keyboard layout in a KDE Plasma
# Wayland session, see KdeWaylandWatcher
try:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
except (ImportError, ValueError):
    Gio = GLib = None

log = logging.getLogger("qvm-start-daemon")


def read_kde_config(name, group, environ=None):
    """Read one group of a KDE (KConfig) file the way KDE merges it: files
    in XDG_CONFIG_DIRS first (most important one last), then the user's
    file in XDG_CONFIG_HOME. Return a dict of the group's keys."""
    if environ is None:
        environ = os.environ
    config_home = environ.get("XDG_CONFIG_HOME") or os.path.join(
        environ.get("HOME") or os.path.expanduser("~"), ".config"
    )
    config_dirs = (environ.get("XDG_CONFIG_DIRS") or "/etc/xdg").split(":")
    paths = [os.path.join(d, name) for d in reversed(config_dirs) if d]
    paths.append(os.path.join(config_home, name))

    result = {}
    for path in paths:
        config = configparser.ConfigParser(
            interpolation=None,
            strict=False,
            delimiters=("=",),
            comment_prefixes=("#",),
            allow_no_value=True,
        )
        config.optionxform = str  # KConfig keys are case-sensitive
        try:
            if not config.read(path, encoding="utf-8"):
                continue
        except (configparser.Error, UnicodeDecodeError) as e:
            log.warning("Failed to parse %s: %s", path, e)
            continue
        if config.has_section(group):
            for key, value in config.items(group):
                # skip localized and $-flagged variants, like Key[de]
                if "[" not in key:
                    result[key] = value or ""
    return result


def kde_keyboard_layout_property(short_names, index, config, environ=None):
    """Return the keyboard_layout property value (layout+variant+options)
    for the layout KWin uses now.

    :param short_names: layout names from KWin's getLayoutsList()
    :param index: current layout index from KWin's getLayout()
    :param config: [Layout] group of kxkbrc, from read_kde_config()

    KWin reports layout names, but not variants or options, over D-Bus.
    Take those from kxkbrc, as KWin does (Xkb::loadKeymapFromConfig()):
    LayoutList and VariantList, falling back to XKB_DEFAULT_LAYOUT and
    XKB_DEFAULT_VARIANT; Options only if ResetOldOptions is true, otherwise
    XKB_DEFAULT_OPTIONS.
    """
    if environ is None:
        environ = os.environ
    if not 0 <= index < len(short_names):
        return None

    def split(value):
        return value.split(",") if value else []

    layouts = split(config.get("LayoutList"))
    variants = split(config.get("VariantList"))
    if not layouts:
        layouts = split(environ.get("XKB_DEFAULT_LAYOUT"))
        variants = split(environ.get("XKB_DEFAULT_VARIANT"))
    if layouts != list(short_names):
        # kxkbrc changed, but KWin did not load it yet; it will signal
        # layoutListChanged when it does
        variants = []

    if config.get("ResetOldOptions", "").lower() == "true":
        options = config.get("Options", "")
    else:
        options = environ.get("XKB_DEFAULT_OPTIONS", "")
    options = ",".join(
        opt for opt in options.split(",") if opt and not opt.startswith("grp:")
    )

    # empty layout means libxkbcommon's default
    layout = short_names[index] or "us"
    variant = variants[index] if index < len(variants) else ""
    return "+".join([layout, variant, options])


class KdeWaylandWatcher:
    """Follow the keyboard layout in a KDE Plasma Wayland session.

    XWatcher cannot be used there: Xwayland does not update _XKB_RULES_NAMES
    when the compositor changes the keymap, and sends no X event when the
    user switches layouts. KWin announces both on D-Bus instead.

    D-Bus signals arrive on a GLib main loop in a separate thread; the
    keyboard_layout property is updated from the asyncio loop.
    """

    BUS_NAME = "org.kde.keyboard"
    OBJECT_PATH = "/Layouts"
    INTERFACE = "org.kde.KeyboardLayouts"

    def __init__(self, app, loop):
        self.app = app
        self.current_vm = self.app.domains[self.app.local_name]
        self.loop = loop
        self.current_layout = None
        self.bus = None
        self._glib_loop = None
        self._thread = None

    @staticmethod
    def is_supported(environ=None):
        """Whether this is a KDE Plasma Wayland session we can watch"""
        if environ is None:
            environ = os.environ
        desktops = environ.get("XDG_CURRENT_DESKTOP", "").split(":")
        return (
            Gio is not None
            and bool(environ.get("WAYLAND_DISPLAY"))
            and "KDE" in desktops
        )

    def start(self):
        """Connect to the session bus and start watching for changes"""
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run_glib_loop,
            args=(ready,),
            name="kde-keyboard-layout",
            daemon=True,
        )
        self._thread.start()
        ready.wait()

    def stop(self):
        """Stop the GLib loop thread"""
        if self._glib_loop is not None:
            self._glib_loop.quit()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run_glib_loop(self, ready):
        """Subscribe to KWin's signals and dispatch them, in own thread"""
        context = GLib.MainContext.new()
        context.push_thread_default()
        try:
            self._glib_loop = GLib.MainLoop.new(context, False)
            # both are dispatched in this thread's context
            self.bus.signal_subscribe(
                self.BUS_NAME,
                self.INTERFACE,
                None,  # layoutChanged and layoutListChanged
                self.OBJECT_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._schedule_update,
            )
            # also fires when KWin is already running
            Gio.bus_watch_name_on_connection(
                self.bus,
                self.BUS_NAME,
                Gio.BusNameWatcherFlags.NONE,
                self._schedule_update,
                None,
            )
        finally:
            ready.set()
        self._glib_loop.run()
        context.pop_thread_default()

    def _schedule_update(self, *_args):
        """D-Bus callback: update the layout from the asyncio loop"""
        self.loop.call_soon_threadsafe(self.update_keyboard_layout)

    def _call(self, method, reply_type):
        """Call a method of KWin's keyboard layout D-Bus interface"""
        return self.bus.call_sync(
            self.BUS_NAME,
            self.OBJECT_PATH,
            self.INTERFACE,
            method,
            None,
            GLib.VariantType.new(reply_type),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        ).unpack()[0]

    def get_layouts(self):
        """Return KWin's layout short names and the current layout index"""
        short_names = [
            names[0] for names in self._call("getLayoutsList", "(a(sss))")
        ]
        return short_names, self._call("getLayout", "(u)")

    def update_keyboard_layout(self):
        """Update current vm's keyboard_layout property"""
        try:
            short_names, index = self.get_layouts()
        except GLib.Error as e:
            # KWin is not there (yet)
            log.debug("Cannot get keyboard layout from KWin: %s", e)
            return
        new_property = kde_keyboard_layout_property(
            short_names, index, read_kde_config("kxkbrc", "Layout")
        )
        if new_property is None:
            log.warning(
                "Invalid keyboard layout %d of %r from KWin",
                index,
                short_names,
            )
            return
        if new_property != self.current_layout:
            log.debug("Setting keyboard layout to %s", new_property)
            self.current_vm.keyboard_layout = new_property
            self.current_layout = new_property
