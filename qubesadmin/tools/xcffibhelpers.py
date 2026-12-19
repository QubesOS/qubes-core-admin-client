# -*- encoding: utf8 -*-
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2020 Marek Marczykowski-Górecki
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
"""
This is a set of helper classes, designed to facilitate importing an X extension
that's not supported by default by xcffib.
"""
import io
import struct
import xcffib


class XkbUseExtensionReply(xcffib.Reply):
    """Helper class to parse XkbUseExtensionReply
    Contains hardcoded values based on X11/XKBproto.h"""
    def __init__(self, unpacker):
        if isinstance(unpacker, xcffib.Protobj):
            unpacker = xcffib.MemoryUnpacker(unpacker.pack())
        xcffib.Reply.__init__(self, unpacker)
        base = unpacker.offset
        self.major_version, self.minor_version = unpacker.unpack(
            "xx2x4xHH4x4x4x4x")
        self.bufsize = unpacker.offset - base


class XkbUseExtensionCookie(xcffib.Cookie):
    """Helper class for use in loading Xkb extension"""
    reply_type = XkbUseExtensionReply


class XkbGetStateReply(xcffib.Reply):
    """Helper class to parse XkbGetState; copy&paste from X11/XKBproto.h"""
    _typedef = """
        BYTE    type;
        BYTE    deviceID;
        CARD16  sequenceNumber B16;
        CARD32  length B32;
        CARD8   mods;
        CARD8   baseMods;
        CARD8   latchedMods;
        CARD8   lockedMods;
        CARD8   group;
        CARD8   lockedGroup;
        INT16   baseGroup B16;
        INT16   latchedGroup B16;
        CARD8   compatState;
        CARD8   grabMods;
        CARD8   compatGrabMods;
        CARD8   lookupMods;
        CARD8   compatLookupMods;
        CARD8   pad1;
        CARD16  ptrBtnState B16;
        CARD16  pad2 B16;
        CARD32  pad3 B32;"""
    _type_mapping = {
        "BYTE": "B",
        "CARD16": "H",
        "CARD8": "B",
        "CARD32": "I",
        "INT16": "h",
    }

    def __init__(self, unpacker):
        if isinstance(unpacker, xcffib.Protobj):
            unpacker = xcffib.MemoryUnpacker(unpacker.pack())
        xcffib.Reply.__init__(self, unpacker)
        base = unpacker.offset

        # dynamic parse of copy&pasted struct content, for easy re-usability
        for line in self._typedef.splitlines():
            line = line.strip()
            line = line.rstrip(';')
            if not line:
                continue
            typename, name = line.split()[:2]  # ignore optional third part
            setattr(self, name, unpacker.unpack(self._type_mapping[typename]))

        self.bufsize = unpacker.offset - base


class XkbGetStateCookie(xcffib.Cookie):
    """Helper class for use in parsing Xkb GetState"""
    reply_type = XkbGetStateReply


# XKB event sub-types (xkbType field), see X11/extensions/XKB.h
XkbStateNotify = 2
# XKB event masks and state component masks, see X11/extensions/XKB.h
XkbStateNotifyMask = 1 << 2
XkbGroupLockMask = 1 << 7
XkbUseCoreKbd = 0x100


class XkbEvent(xcffib.Event):
    """Helper class to parse XKB events.

    All XKB events share a single X event code (the extension's first_event);
    the actual event type is in the second byte (xkbType). Only the common
    header is parsed for all of them; StateNotify is parsed in full, based
    on xkbStateNotify from X11/extensions/XKBproto.h.

    Formats passed to unpack() must not start with a byte order character:
    older xcffib (e.g. 1.5) prepends "=" itself. All fields are naturally
    aligned, so native and standard layouts are the same."""
    # pylint: disable=too-many-instance-attributes,invalid-name
    xge = False

    def __init__(self, unpacker):
        if isinstance(unpacker, xcffib.Protobj):
            unpacker = xcffib.MemoryUnpacker(unpacker.pack())
        xcffib.Event.__init__(self, unpacker)
        base = unpacker.offset
        self.xkbType, self.time, self.deviceID = unpacker.unpack(
            "xB2xIB", increment=False)
        if self.xkbType == XkbStateNotify:
            (
                self.xkbType,
                self.time,
                self.deviceID,
                self.mods,
                self.baseMods,
                self.latchedMods,
                self.lockedMods,
                self.group,
                self.baseGroup,
                self.latchedGroup,
                self.lockedGroup,
                self.compatState,
                self.grabMods,
                self.compatGrabMods,
                self.lookupMods,
                self.compatLookupMods,
                self.ptrBtnState,
                self.changed,
                self.keycode,
                self.eventType,
                self.requestMajor,
                self.requestMinor,
            ) = unpacker.unpack("xB2xIBBBBBBhhBBBBBBHHBBBB")
        else:
            # all X events are 32 bytes long
            unpacker.unpack("32x")
        self.bufsize = unpacker.offset - base


class XkbExtension(xcffib.Extension):
    """Helper class to load and use Xkb xcffib extension; needed
    because there is not XKB support in xcffib."""
    # pylint: disable=invalid-name,missing-function-docstring
    def UseExtension(self, is_checked=True):
        buf = io.BytesIO()
        buf.write(struct.pack("=xx2xHH", 1, 0))
        return self.send_request(0, buf, XkbGetStateCookie,
                                 is_checked=is_checked)

    def GetState(self, deviceSpec=0x100, is_checked=True):
        buf = io.BytesIO()
        buf.write(struct.pack("=xx2xHxx", deviceSpec))
        return self.send_request(4, buf, XkbGetStateCookie,
                                 is_checked=is_checked)

    def SelectStateEvents(self, affectState, stateDetails,
                          deviceSpec=XkbUseCoreKbd, is_checked=False):
        """Select StateNotify events for the given state components.

        This is xkbSelectEvents (X11/extensions/XKBproto.h) limited to
        StateNotify. Equivalent of XkbSelectEventDetails(dpy, deviceSpec,
        XkbStateNotify, affectState, stateDetails). Note that selectAll
        must not include StateNotify, otherwise the server ignores (and
        rejects with BadLength) the explicit details."""
        buf = io.BytesIO()
        buf.write(struct.pack(
            "=xx2xHHHHHHHH",
            deviceSpec,
            XkbStateNotifyMask,  # affectWhich
            0,  # clear
            0,  # selectAll
            0,  # affectMap
            0,  # map
            affectState,
            stateDetails,
        ))
        return self.send_request(1, buf, is_checked=is_checked)


key = xcffib.ExtensionKey("XKEYBOARD")
# All XKB events share the first event code, see XkbEvent.
_events = {0: XkbEvent}
# XKB error types are not registered.
_errors = {}

# pylint: disable=protected-access
xcffib._add_ext(key, XkbExtension, _events, _errors)
