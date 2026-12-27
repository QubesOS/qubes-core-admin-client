.. program:: qvm-kill

:program:`qvm-kill` -- immediately stop a qube
====================================================

Synopsis
--------

:command:`qvm-kill` [-h] [--verbose] [--quiet] [--all] [--exclude *EXCLUDE*] [*VMNAME* [*VMNAME* ...]]

Description
-----------

:command:`qvm-kill` stops a qube immediately, even if the guest OS is
unresponsive. Pending disk writes may be lost. Use
:manpage:`qvm-shutdown(1)` to let the guest OS shut down gracefully.

Options
-------

.. option:: --all

   Kill all qubes. You can use :option:`--exclude` to limit the
   qubes set. dom0 is not killed.

.. option:: --exclude

   Exclude the qube from :option:`--all`.

.. option:: --help, -h

   show this help message and exit

.. option:: --verbose, -v

   increase verbosity

.. option:: --quiet, -q

   decrease verbosity

.. option:: --version

   Show program's version number and exit


Authors
-------

| Joanna Rutkowska <joanna at invisiblethingslab dot com>
| Rafal Wojtczuk <rafal at invisiblethingslab dot com>
| Marek Marczykowski <marmarek at invisiblethingslab dot com>
| Wojtek Porczyk <woju at invisiblethingslab dot com>

| For complete author list see: https://github.com/QubesOS/qubes-core-admin-client.git

.. vim: ts=3 sw=3 et tw=80
