"""Start the server's Python helper processes with the server's own ``sys.path`` (MCP_ISSUES #68).

Several tools run Python in a child process: ``autoroute``'s DSN export / SES import
worker (``commands/autoroute_worker.py``), the ``run_pcbnew_script`` child, the isolated
zone refill, the Python design-file loader and the ``run_parallel`` worker pool
(``utils/worker_pool.py``). They used to rely on ``PYTHONPATH`` to find the server's
packages. KiCad 10's bundled ``python.exe`` ignores ``PYTHONPATH``, so when the backend
is hosted under it (with the venv's site-packages added to ``sys.path`` at run time) the
child could not import ``sexpdata`` and the like; ``autoroute`` failed only at the SES
import, after the whole Freerouting run.

Every such child is now started through :func:`python_command`: ``python -c <bootstrap>``
where the bootstrap puts the parent's ``sys.path`` entries in front of the child's own
before it runs the script (``runpy``, as ``__main__``) or the given code. ``PYTHONPATH``
is still set (:func:`python_env`) for interpreters that honour it.

The parent's whole ``sys.path`` is only handed to a child running the *same* interpreter;
a different interpreter (``KICAD_MCP_SCRIPT_PYTHON``) gets the server's package root
only, since another Python's site-packages would not load there.
"""

from __future__ import annotations

import os
import sys
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

#: The server's package root (``python/``): ``commands``, ``utils``, ... import from it.
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def same_interpreter(python: Optional[str]) -> bool:
    """Whether ``python`` (None: this one) is the interpreter running the server."""
    if not python:
        return True
    try:
        return os.path.samefile(python, sys.executable)
    except OSError:
        return _norm(python) == _norm(sys.executable)


def child_sys_path(
    python: Optional[str] = None, extra: Optional[Iterable[str]] = None
) -> List[str]:
    """``sys.path`` entries a helper child needs: the package root, ``extra``, and (same
    interpreter only) every existing absolute directory on the parent's ``sys.path``."""
    out: List[str] = []
    seen = set()

    def add(entry: str) -> None:
        if not entry or not os.path.isabs(entry):
            return
        key = _norm(entry)
        if key in seen or not os.path.exists(entry):
            return
        seen.add(key)
        out.append(entry)

    add(PACKAGE_ROOT)
    for entry in extra or ():
        add(str(entry))
    if same_interpreter(python):
        # The pcbnew this process loaded comes before the rest: KiCad path discovery can
        # put another KiCad's site-packages first on sys.path (one whose DLLs do not load
        # in this interpreter), and the child must load the same pcbnew as the server.
        loaded = loaded_module_dir("pcbnew")
        if loaded:
            add(loaded)
        # A process that never loaded pcbnew (IPC backend, test stub) cannot name the right
        # one: another install's pcbnew goes last, behind this interpreter's own.
        foreign = [e for e in sys.path if _foreign_pcbnew_dir(e, loaded)]
        for entry in sys.path:
            if entry not in foreign:
                add(entry)
        for entry in foreign:
            add(entry)
    return out


def _foreign_pcbnew_dir(entry: str, loaded: Optional[str]) -> bool:
    """Whether ``entry`` holds a pcbnew that is neither the loaded one nor this interpreter's."""
    if not entry or not os.path.isfile(os.path.join(entry, "pcbnew.py")):
        return False
    if loaded and _norm(entry) == _norm(loaded):
        return False
    base = _norm(sys.base_prefix).rstrip("/\\") + os.sep
    return not (_norm(entry) + os.sep).startswith(base)


def loaded_module_dir(name: str) -> Optional[str]:
    """Directory of module ``name`` as this process imported it, if it is a real file."""
    module = sys.modules.get(name)
    path = getattr(module, "__file__", None)
    if isinstance(path, str) and os.path.isfile(path):
        return os.path.dirname(os.path.abspath(path))
    return None


def bootstrap_code(paths: Sequence[str], body: str) -> str:
    """``-c`` source: put ``paths`` on ``sys.path`` (after the script dir / cwd entry the
    interpreter put first, before everything else), then run ``body``."""
    return (
        "import sys as _s\n"
        f"_p = {list(paths)!r}\n"
        "_h = _s.path[:1] if _s.path and _s.path[0] in ('', '.') else []\n"
        "_s.path[:] = _h + [x for x in _p if x not in _h]"
        " + [x for x in _s.path[1:] if x not in _p]\n"
        "del _p, _h, _s\n" + body
    )


_RUN_SCRIPT = (
    "import os as _o, runpy as _r, sys as _y\n"
    "_y.argv = _y.argv[1:]\n"
    "_d = _o.path.dirname(_o.path.abspath(_y.argv[0]))\n"
    "if _y.path and _y.path[0] in ('', '.'):\n"
    "    _y.path[0] = _d\n"
    "else:\n"
    "    _y.path.insert(0, _d)\n"
    "del _d\n"
    "_r.run_path(_y.argv[0], run_name='__main__')\n"
)


def python_command(
    script: Optional[str] = None,
    args: Sequence[str] = (),
    *,
    code: Optional[str] = None,
    python: Optional[str] = None,
    extra_paths: Optional[Iterable[str]] = None,
) -> List[str]:
    """argv that runs ``script`` (a .py path, as ``__main__``) or ``code`` with ``args``.

    The child gets the parent's ``sys.path`` through a ``-c`` bootstrap (see the module
    docstring), not through ``PYTHONPATH`` alone. ``sys.argv`` in the child is
    ``[script, *args]`` for a script and ``['-c', *args]`` for code, as with a plain run.
    """
    if (script is None) == (code is None):
        raise ValueError("pass exactly one of script or code")
    interpreter = python or sys.executable
    paths = child_sys_path(interpreter, extra_paths)
    if script is not None:
        return [interpreter, "-c", bootstrap_code(paths, _RUN_SCRIPT), str(script), *map(str, args)]
    return [interpreter, "-c", bootstrap_code(paths, str(code)), *map(str, args)]


def python_env(
    base: Optional[Mapping[str, str]] = None,
    *,
    python: Optional[str] = None,
    extra: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Environment for a helper child: ``base`` (default ``os.environ``) with the package
    root first on ``PYTHONPATH``, UTF-8 stdio and ``extra`` on top."""
    env = dict(os.environ if base is None else base)
    parts = [PACKAGE_ROOT] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    seen: List[str] = []
    for part in parts:
        if _norm(part) not in [_norm(s) for s in seen]:
            seen.append(part)
    env["PYTHONPATH"] = os.pathsep.join(seen)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env
