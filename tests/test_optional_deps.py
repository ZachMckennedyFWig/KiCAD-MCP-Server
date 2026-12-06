"""Tools that need shapely refuse up front, with an install hint, when it is missing."""

import sys
import types

from kicad_interface import KiCADInterface
from utils.optional_deps import NEEDS_SHAPELY, refuse_missing_package


def test_missing_shapely_is_a_clear_refusal(monkeypatch):
    monkeypatch.setitem(sys.modules, "shapely", None)  # import raises ImportError
    for command in NEEDS_SHAPELY:
        assert "pip install shapely" in refuse_missing_package(command)["message"]
    assert refuse_missing_package("route_connection") is None


def test_nothing_is_refused_when_shapely_is_there(monkeypatch):
    monkeypatch.setitem(sys.modules, "shapely", types.ModuleType("shapely"))
    assert all(refuse_missing_package(c) is None for c in NEEDS_SHAPELY)


def test_the_dispatcher_refuses_before_the_handler_runs(monkeypatch):
    monkeypatch.setitem(sys.modules, "shapely", None)
    iface = KiCADInterface()
    calls = []
    assert NEEDS_SHAPELY <= set(iface.command_routes)
    iface.command_routes["complete_opens"] = lambda p: calls.append(p) or {"success": True}
    reply = iface.handle_command("complete_opens", {})
    assert reply["success"] is False and "pip install shapely" in reply["message"]
    assert calls == []


def test_audit_jlc_preview_needs_pillow_and_numpy(monkeypatch):
    from utils.optional_deps import NEEDS_PACKAGES

    assert set(NEEDS_PACKAGES) <= set(KiCADInterface().command_routes)
    monkeypatch.setitem(sys.modules, "PIL", None)
    reply = refuse_missing_package("audit_jlc_preview")
    assert reply and "pip install Pillow" in reply["message"]
    monkeypatch.setitem(sys.modules, "PIL", types.ModuleType("PIL"))
    monkeypatch.setitem(sys.modules, "numpy", types.ModuleType("numpy"))
    assert refuse_missing_package("audit_jlc_preview") is None
