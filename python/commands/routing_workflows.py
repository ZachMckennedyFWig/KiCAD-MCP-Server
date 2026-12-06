"""Command routes for the routing-workflow tools and the job tools.

Kept in one place so ``kicad_interface.py`` registers them with a single
``**routing_workflow_routes(lambda: self.board)`` entry. The handlers read the
live board through the provider, so board reloads (open_board, the autoroute
apply step, ...) need no ``_update_command_handlers`` bookkeeping.
"""

from typing import Any, Callable, Dict

from commands.astar_router import RouterCommands
from commands.diff_pair_router import DiffPairRouter
from commands.fanout import FanoutCommands
from commands.job_commands import JobCommands
from commands.length_tuning import LengthTuner
from commands.route_nets import NetsRouter
from commands.via_site import ViaSiteCommands

# Tools here that change the board in memory (auto-saved by the dispatcher).
BOARD_MUTATING = (
    "fanout_to_planes",
    "route_connection",
    "route_bus",
    "tune_length",
    "route_nets",
    "route_diff_pair",
)


def routing_workflow_routes(
    board_provider: Callable[[], Any], iface: Any = None
) -> Dict[str, Callable]:
    """``iface`` (the dispatcher) lets route_connection {rerouteWith: 'freerouting'} call
    checkpoints, fanout_to_planes and autoroute."""
    router = RouterCommands(board_provider=board_provider, iface=iface)
    fanout = FanoutCommands(board_provider=board_provider)
    jobs = JobCommands()
    tuner = LengthTuner(board_provider=board_provider)
    return {
        "fanout_to_planes": fanout.fanout_to_planes,
        "route_connection": router.route_connection,
        "route_bus": router.route_bus,
        "route_nets": NetsRouter(router).route_nets,
        "route_diff_pair": DiffPairRouter(router).route_diff_pair,
        "length_match": router.length_match,
        "find_via_site": ViaSiteCommands(board_provider=board_provider).find_via_site,
        "tune_length": tuner.tune_length,
        "job_status": jobs.job_status,
        "job_list": jobs.job_list,
        "job_cancel": jobs.job_cancel,
        "job_discard": jobs.job_discard,
        "job_apply": jobs.job_apply,
    }
