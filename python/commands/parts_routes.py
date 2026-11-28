"""Command routes for the parts workstream: dividers, EasyEDA import and 3D models,
datasheets.

``assign_lcsc`` is routed by name in ``kicad_interface`` (it writes schematics, and the
open-schematic guard checks those routes literally).

Kept in one place so ``kicad_interface`` needs a single import and a single
``**parts_routes()`` entry. None of these commands touch the in-memory board.
"""

from __future__ import annotations

from typing import Any, Callable, Dict


def parts_routes() -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    from commands.datasheet_pdf import datasheet_find, datasheet_page
    from commands.easyeda_import import import_lcsc_footprint
    from commands.easyeda_symbol import import_lcsc_symbol
    from commands.lcsc_assign import suggest_divider
    from commands.model3d_tools import attach_lcsc_models

    return {
        "suggest_divider": suggest_divider,
        "import_lcsc_footprint": import_lcsc_footprint,
        # Writes a project .kicad_sym and its sym-lib-table entry.
        "import_lcsc_symbol": import_lcsc_symbol,
        # Writes footprint library files (library mode) or only computes (board mode).
        "attach_lcsc_models": attach_lcsc_models,
        "datasheet_find": datasheet_find,
        "datasheet_page": datasheet_page,
    }
