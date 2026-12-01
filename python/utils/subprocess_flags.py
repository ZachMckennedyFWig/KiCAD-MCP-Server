"""creationflags for subprocess calls so no console window flashes on Windows.

On Windows, a console program started by a process that owns no console gets
a new, visible console window of its own. The server is started by an MCP
client with piped stdio, so neither the Node process nor the Python worker
owns one, and every ``kicad-cli`` call flashed a console window (issue #577).

The main guard is ``utils.hidden_windows.install()``, which every Python
process the server starts calls at startup: it patches ``subprocess.Popen`` so
that every child, including those started by third-party code, gets
``CREATE_NO_WINDOW``. This helper is the per-call second layer: each
``subprocess`` call site in ``python/`` passes
``creationflags=windows_no_console_flags(...)``, so a module that runs in a
process that never called ``install()`` (a standalone script, a test) still
starts its children hidden. It follows the same rules as the patch:
``KICAD_MCP_HIDE_CONSOLE_WINDOWS=0`` (or false/no/off) turns it off, flags
that ask for a console of the child's own (``CREATE_NEW_CONSOLE``,
``DETACHED_PROCESS``) are honoured as given, and anywhere other than Windows
it only returns ``extra``. ``tests/test_subprocess_flags.py`` checks every call
site by reading the source, so the guard runs on every OS.
"""

import sys
from typing import Mapping, Optional

from utils import hidden_windows


def windows_no_console_flags(extra: int = 0, env: Optional[Mapping[str, str]] = None) -> int:
    """Return ``creationflags`` that keep a child console hidden on Windows.

    On win32 (with hiding enabled) this is ``CREATE_NO_WINDOW`` ORed with
    ``extra``, so a caller that already passes flags (for example
    ``subprocess.CREATE_NEW_PROCESS_GROUP``) keeps them. ``extra`` that asks
    for a console of the child's own is returned unchanged, and so is ``extra``
    when ``KICAD_MCP_HIDE_CONSOLE_WINDOWS`` is off or off Windows (0 by default,
    so the call is a no-op there).
    """
    if sys.platform != "win32" or not hidden_windows.enabled(env):
        return extra
    return hidden_windows.creationflags_for(extra)
