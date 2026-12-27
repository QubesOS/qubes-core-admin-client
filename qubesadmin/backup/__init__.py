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

'''Qubes backup'''
import collections
import io
import re

from qubesadmin.exc import QubesValueError
from qubesadmin.vm import QubesVM

# backup-path is a relative directory name inside the backup archive, as
# written by Qubes backup: vm<qid>, dom0-home, or the legacy R2/R3 layout.
# Reject anything else (leading dash, absolute path, '..', control chars).
# A subcomponent must start with an alphanumeric or '_' so '.' and '..'
# and names starting with '-' are rejected.
_subcomponent = r'[A-Za-z0-9_][A-Za-z0-9_.-]*'
_backup_path_re = re.compile(
    r'(?:vm[0-9]+|dom0-home(?:/' + _subcomponent + r')?|'
    r'(?:appvms|servicevms|vm-templates)/' + _subcomponent + r')/?')


def validate_backup_path(backup_path: str | None) -> str | None:
    '''Validate *backup_path* from qubes.xml, raise QubesValueError if bad'''
    if backup_path is None:
        return None
    if not isinstance(backup_path, str) or not _backup_path_re.fullmatch(
            backup_path):
        raise QubesValueError('Invalid backup-path: {!r}'.format(backup_path))
    return backup_path


class BackupApp:
    '''Interface for backup collection'''
    def __init__(self, qubes_xml: str):
        '''Initialize BackupApp object and load qubes.xml into it'''
        self.store = qubes_xml
        self.domains = {}
        self.globals = {}
        self.load()

    def load(self) -> None:
        '''Load qubes.xml'''
        raise NotImplementedError

class BackupVM:
    '''Interface for a single VM in the backup'''
    def __init__(self) -> None:
        '''Initialize empty BackupVM object'''
        #: VM class
        self.klass = 'AppVM'
        #: VM name
        self.name = None
        #: VM template
        self.template = None
        #: VM label
        self.label = None
        #: VM properties
        self.properties = {}
        #: VM features (key/value), aka services in core2
        self.features = {}
        #: VM tags
        self.tags = set()
        #: VM devices - dict with key=devtype, value=dict of devices (
        # key=ident, value=options)
        self.devices = collections.defaultdict(dict)
        #: VM path in the backup
        self.backup_path = None
        #: size of the VM
        self.size = 0
        #: upper bound of the VM data size in the backup, 0 if unknown
        self.max_size = 0

    @property
    def included_in_backup(self) -> bool:
        '''Report whether a VM is included in the backup'''
        return False

    def handle_firewall_xml(self, vm: QubesVM, stream: io.BytesIO) -> None:
        '''Import appropriate format of firewall.xml'''
        raise NotImplementedError

    def handle_notes_txt(self, vm: QubesVM, stream: io.BytesIO) -> None:
        '''Import qubes notes.txt'''
        raise NotImplementedError  # pragma: no cover
