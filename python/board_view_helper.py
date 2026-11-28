"""Render a board file for get_board_2d_view in a short-lived process, not the worker.

The TypeScript bridge (src/board-view-helper.ts) starts this script, hidden, when the
KiCad worker cannot answer get_board_2d_view: it is down, still starting, restarting,
wedged on a timed-out command, or its SWIG state is corrupted (MCP_ISSUES #45; the
wishlist asked for a view that does not depend on the worker). It runs the worker's own
renderer (``BoardViewCommands.get_board_2d_view``) on the file named by ``pcbPath``:
kicad-cli for whole-board views, pcbnew loaded fresh in this process for region /
highlight renders. Being a new process, it cannot inherit the worker's damage.

Protocol: the tool's parameters as one JSON object on stdin (``pcbPath`` required), the
result as one JSON line on stdout, the same shape the worker returns. Everything else
(pcbnew's C++ noise, logging) goes to stderr.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Dict


def _render(params: Dict[str, Any]) -> Dict[str, Any]:
    if not params.get("pcbPath"):
        return {"success": False, "message": "pcbPath is required"}
    # pymupdf before pcbnew, as in the worker (both are SWIG modules, #479).
    from utils.swig_compat import preload_pymupdf

    preload_pymupdf()
    from commands.board.view import BoardViewCommands

    return BoardViewCommands(None).get_board_2d_view(params)


def main() -> int:
    # Keep stdout for the one JSON reply: C-level writes from pcbnew go to stderr.
    response_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    if sys.platform == "win32":
        from utils.kicad_roots import ensure_cairo_on_path

        ensure_cairo_on_path([os.environ.get("PYTHONPATH", ""), str(Path(sys.executable).parent)])
    # kicad-cli and any converter this process starts get no console window.
    from utils.hidden_windows import install as hide_console_windows

    hide_console_windows()

    try:
        params = json.loads(sys.stdin.read() or "{}")
        if not isinstance(params, dict):
            raise ValueError("expected a JSON object")
        result = _render(params)
    except Exception as exc:
        result = {
            "success": False,
            "message": f"Board view helper failed: {type(exc).__name__}: {exc}",
            "errorDetails": traceback.format_exc()[-2000:],
        }
    os.write(response_fd, (json.dumps(result) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
