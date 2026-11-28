"""Command routes for the placement, DRC-exclusion and panel tools.

Registered in ``kicad_interface.py`` with one ``**placement_routes(lambda: self.board)``
entry; the handlers read the live board through the provider.
"""

from typing import Any, Callable, Dict

from commands.drc_exclusions import DrcExclusionCommands
from commands.panelize import PanelCommands
from commands.placement import PlacementCommands
from commands.restore_region import restore_region

# Tools here that change the board in memory (auto-saved by the dispatcher; a dry run or
# no-op reply carries dryRun / _skipAutoSave and is not saved).
BOARD_MUTATING = (
    "transform_group",
    "place_supporting_parts",
    "resolve_overlaps",
    "restore_region",
)


def placement_routes(board_provider: Callable[[], Any]) -> Dict[str, Callable]:
    placement = PlacementCommands(board_provider)
    exclusions = DrcExclusionCommands(board_provider)
    panel = PanelCommands(board_provider)

    def restore(params: Dict[str, Any]) -> Dict[str, Any]:
        board = board_provider()
        return restore_region(board, params or {})

    return {
        "transform_group": placement.transform_group,
        "place_supporting_parts": placement.place_supporting_parts,
        "resolve_overlaps": placement.resolve_overlaps,
        "check_support_proximity": placement.check_support_proximity,
        "decap_coverage": placement.decap_coverage,
        "restore_region": restore,
        "find_free_space": placement.find_free_space,
        "footprint_orientation": placement.footprint_orientation,
        "check_mechanical": placement.check_mechanical,
        "add_drc_exclusion": exclusions.add_drc_exclusion,
        "list_drc_exclusions": exclusions.list_drc_exclusions,
        "panelize": panel.panelize,
        "find_panel_tabs": panel.find_panel_tabs,
    }
