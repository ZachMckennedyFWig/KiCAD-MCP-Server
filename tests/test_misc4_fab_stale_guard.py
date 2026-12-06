"""fab_package per-LCSC rotations and EasyEDA polarity hints (MCP_ISSUES #9), the POFV
fab-option note for via-in-pad leftovers (wishlist), the board-file-changed note (#5n) and
the shared board.Remove guard (#5r/#31/#45)."""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from commands import fab_package as fab  # noqa: E402
from utils import stale_board  # noqa: E402
from utils import via_in_pad as vip  # noqa: E402
from utils.swig_remove_guard import RemoveGuard  # noqa: E402

pytestmark = pytest.mark.unit

POS = (
    "Ref,Val,Package,PosX,PosY,Rot,Side\n"
    '"U2","TPS22918","SOT-23-6",10,-10,0,top\n'
    '"U3","TPS22810","SOT-23-6",20,-10,0,top\n'
    '"U10","USBLC6","SOT-23-6",30,-10,90,bottom\n'
    '"D2","BZT52","D_SOD-123",40,-10,0,top\n'
    '"D4","B5819W","D_SOD-123",50,-10,0,top\n'
    '"D9","1N4148W","D_SOD-123",60,-10,0,top\n'
    '"Q1","AO3400","SOT-23",70,-10,0,top\n'
)
LCSC = {
    "U2": "C131941",
    "U3": "C205990",
    "U10": "C7519",
    "D2": "C19077412",
    "D4": "C7420330",
    "D9": "C81598",
    "Q1": "C20917",
}
PLACED = list(LCSC)


def _rows(**kw):
    rows, corr, _ = fab.build_cpl(
        POS, PLACED, fab.rotation_rules("default"), kw.pop("overrides", {}), **kw
    )
    return {r[0]: float(r[4]) for r in rows}, {c["ref"]: c for c in corr}


def test_known_parts_and_project_lcsc_table_beat_the_footprint_table():
    rot, corr = _rows(lcsc_by_ref=LCSC, known=fab.KNOWN_LCSC_ROTATIONS)
    # MCP_ISSUES #9: three SOT-23-6 parts on one board needed +180, 0 and 0.
    assert rot["U2"] == 180 and corr["U2"]["rule"] == "known C131941"
    assert rot["U3"] == 0 and "U3" not in corr
    # C7519 was 0 on CD_Mainboard; the BC_Player_v3 preview (#137) needed -90 (bottom: +90).
    assert rot["U10"] == 180 and corr["U10"]["rule"] == "known C7519"
    assert rot["D2"] == 180 and rot["D4"] == 180 and rot["D9"] == 0
    assert rot["Q1"] == 180 and corr["Q1"]["rule"] == "^SOT-23"  # unknown part: table
    # The project's own table wins over the built-in one; a ref override over both.
    rot, corr = _rows(
        lcsc_by_ref=LCSC,
        known=fab.KNOWN_LCSC_ROTATIONS,
        lcsc_overrides={"c20917": 90, "C131941": 0},
        overrides={"D4": 0},
    )
    assert rot["Q1"] == 90 and corr["Q1"]["rule"] == "lcsc C20917"
    assert rot["U2"] == 0 and rot["D4"] == 0
    # A known entry only applies on the footprint it was checked on.
    other = POS.replace('"D4","B5819W","D_SOD-123"', '"D4","B5819W","D_SMA"')
    rows, corr, _ = fab.build_cpl(
        other,
        ["D4"],
        fab.rotation_rules("default"),
        {},
        lcsc_by_ref=LCSC,
        known=fab.KNOWN_LCSC_ROTATIONS,
    )
    assert float(rows[0][4]) == 0 and not corr


def test_issue_137_parts_in_the_known_table():
    pos = "\n".join(
        [
            "Ref,Val,Package,PosX,PosY,Rot,Side",
            '"U101","BQ25890","Texas_RTW_WQFN-24-1EP_4x4mm_P0.5mm_EP2.7x2.7mm",1,-1,0,top',
            '"U501","PCM5242","Texas_RHB0032E_VQFN-32-1EP_5x5mm_P0.5mm_EP3.45x3.45mm",2,-1,0,top',
            '"U401","TUSB9261","TUSB9261_HTQFP-64_7x7mm_P0.4mm_EP3.9mm",3,-1,0,top',
            '"U303","TS3USB221A","Texas_UQFN-10_1.5x2mm_P0.5mm",4,-1,0,top',
            '"U108","LM27762","WSON-12-1EP_3x2mm_P0.5mm_EP1x2.65_ThermalVias",5,-1,0,top',
            '"U901","IS31FL3733","QFN-48-1EP_6x6mm_P0.4mm_EP4.6x4.6mm",6,-1,0,top',
            '"U902","OTHER","QFN-48-1EP_6x6mm_P0.4mm_EP4.6x4.6mm",7,-1,0,top',
        ]
    )
    lcsc = {
        "U101": "C130451",
        "U501": "C471871",
        "U401": "C140577",
        "U303": "C128396",
        "U108": "C473398",
        "U901": "C506251",
        "U902": "C1",
    }
    rows, corr, _ = fab.build_cpl(
        pos,
        list(lcsc),
        fab.rotation_rules("default"),
        {},
        lcsc_by_ref=lcsc,
        known=fab.KNOWN_LCSC_ROTATIONS,
    )
    rot = {r[0]: float(r[4]) for r in rows}
    for ref in ("U101", "U501", "U401", "U303", "U108"):
        assert rot[ref] == 270, ref  # -90
    assert rot["U901"] == 0  # the "^QFN-" +270 rule no longer turns it
    assert rot["U902"] == 270 and {c["ref"]: c["rule"] for c in corr}["U902"] == "^QFN-"


def _pin(num, name, y):
    return (
        f"P~show~0~{num}~350~{y}~180~gge{num}~0^^350~{y}^^M 350 {y} h 10~#880000^^"
        f"1~363.7~{y}~0~{name}~start~~~#0000FF^^1~359.5~{y}~0~{num}~end~~"
    )


def _diode(cathode_number):
    pins = [("1", "A"), ("2", "K")] if cathode_number == "2" else [("1", "K"), ("2", "A")]
    return {
        "dataStr": {
            "head": {"x": "400", "y": "300", "c_para": {"pre": "D?"}},
            "shape": [_pin(n, name, 290 + 10 * i) for i, (n, name) in enumerate(pins)],
        }
    }


def test_easyeda_polarity_from_cached_symbols_only():
    cache = {"C81598": _diode("2"), "C19077412": _diode("1")}
    sugg = fab.easyeda_polarity(PLACED, POS, LCSC, load=cache.get)
    assert set(sugg) == {"D9"} and sugg["D9"]["suggest"] == 180
    assert "C81598" in sugg["D9"]["why"]
    # EasyEDA footprints are already in JLC orientation: no hint.
    assert fab.easyeda_polarity(PLACED, POS, LCSC, {"D9": "marker"}, load=cache.get) == {}
    # Applied only on request; then it beats the footprint table.
    rot, corr = _rows(lcsc_by_ref=LCSC, polarity={"D9": 180.0})
    assert rot["D9"] == 180 and corr["D9"]["rule"] == "easyeda polarity"


def test_verify_list_names_table_corrected_parts_with_what_was_applied():
    rows, corr, _ = fab.build_cpl(POS, PLACED, fab.rotation_rules("default"), {})
    verify = fab.rotation_verify_list(
        PLACED, POS, None, corr, {"D9": {"suggest": 180.0, "why": "w"}}
    )
    by_ref = {v["ref"]: v for v in verify}
    assert by_ref["Q1"]["reason"].startswith("rotation from the footprint-name table")
    assert by_ref["Q1"]["applied"] == {"degrees": 180.0, "rule": "^SOT-23"}
    assert by_ref["U10"]["applied"]["degrees"] == 180.0  # bottom side: -180
    assert by_ref["D9"]["suggest"] == 180.0 and "diode" in by_ref["D9"]["reason"]
    # A per-part rule is not a table guess.
    _, corr, _ = fab.build_cpl(
        POS,
        PLACED,
        fab.rotation_rules("default"),
        {},
        lcsc_by_ref=LCSC,
        known=fab.KNOWN_LCSC_ROTATIONS,
    )
    refs = {v["ref"] for v in fab.rotation_verify_list(PLACED, POS, None, corr)}
    assert "U2" not in refs and "Q1" in refs


def test_lcsc_overrides_are_persisted(tmp_path):
    board = tmp_path / "demo.kicad_pcb"
    board.write_text("(kicad_pcb)\n", encoding="utf-8")
    _ov, opts, written, errors = fab.merged_settings(
        board, {"lcscRotationOverrides": {"c7420330": 180, "C1": 90}}, persist=True
    )
    assert not errors and opts["lcscRotationOverrides"] == {"C1": 90.0, "C7420330": 180.0}
    data = json.loads(Path(written).read_text(encoding="utf-8"))
    assert data[fab.SETTINGS_LCSC_ROTATION_KEY] == {"C1": 90.0, "C7420330": 180.0}
    assert "lcscRotationOverrides" not in data.get(fab.SETTINGS_FAB_KEY, {})
    _ov, opts, _w, _e = fab.merged_settings(
        board, {"lcscRotationOverrides": {"C1": None}}, persist=True
    )
    assert opts["lcscRotationOverrides"] == {"C7420330": 180.0}
    assert fab.merged_settings(board, {}, persist=False)[1]["lcscRotationOverrides"] == {
        "C7420330": 180.0
    }
    errors = fab.merged_settings(board, {"lcscRotationOverrides": ["C1"]}, persist=True)[3]
    assert errors


def test_write_assembly_files_warns_about_polarity_and_table_parts(tmp_path, monkeypatch):
    parts = [
        {
            "ref": r,
            "value": "v",
            "footprint": "X:" + r,
            "lcsc": c,
            "dnp": False,
            "in_bom": True,
            "on_board": True,
        }
        for r, c in LCSC.items()
    ]
    monkeypatch.setattr(fab, "_cached_easyeda", {"C81598": _diode("2")}.get)
    asm = fab.write_assembly_files(
        parts,
        POS,
        {},
        [],
        [],
        fab.rotation_rules("default"),
        {},
        tmp_path,
        "b",
        known=fab.KNOWN_LCSC_ROTATIONS,
    )
    text = " ".join(asm["warnings"])
    assert "look turned 180 deg" in text and "D9" in text
    assert "turned by the footprint table: Q1" in text
    cpl = (tmp_path / "b_CPL_JLCPCB.csv").read_text(encoding="utf-8")
    assert '"D9","60mm","-10mm","Top","0.000000"' in cpl.replace("'", '"') or "D9,60mm" in cpl
    asm = fab.write_assembly_files(
        parts,
        POS,
        {},
        [],
        [],
        fab.rotation_rules("default"),
        {},
        tmp_path,
        "b",
        polarity_mode="apply",
    )
    assert {c["ref"]: c["rule"] for c in asm["corrections"]}["D9"] == "easyeda polarity"


# --------------------------------------------------------------------------- #
# POFV fab-option note
# --------------------------------------------------------------------------- #


def test_pofv_note_by_layer_count():
    hits = [
        {"via": "aaaaaaaa-1", "pad": "U1.3", "net": "GND", "class": "drillInside", "sameNet": True},
        {"via": "aaaaaaaa-1", "pad": "U1.4", "net": "GND", "class": "touching", "sameNet": True},
        {"via": "bbbbbbbb-2", "pad": "R1.1", "net": "A", "class": "touching", "sameNet": False},
    ]
    c = vip.counts(hits)
    note = vip.fab_option(c, 4, hits)
    assert note["vias"] == 1 and note["leftovers"] == [
        {"via": "aaaaaaaa", "pad": "U1.3", "net": "GND", "class": "drillInside"}
    ]
    assert "Epoxy Filled & Capped" in note["option"] and "charges extra" in note["cost"]
    assert "no extra charge" in vip.pofv_cost_note(6)
    assert "1-2 layer" in vip.pofv_cost_note(2)
    assert vip.fab_option({"sameNet": 0}, 4, []) is None


def test_fab_package_via_check_carries_the_fab_option(monkeypatch, tmp_path):
    hits = [
        {"via": "cccccccc-3", "pad": "C1.1", "net": "+3V3", "class": "drillInside", "sameNet": True}
    ]
    monkeypatch.setattr(
        vip,
        "scan_board_file",
        lambda path, include_exposed=False: {
            "hits": hits,
            "vias": 9,
            "exposedSkipped": 0,
            "copperLayers": 4,
        },
    )
    res = fab.via_in_pad_check(tmp_path / "b.kicad_pcb")
    assert res["fabOption"]["vias"] == 1 and res["fabOption"]["copperLayers"] == 4
    assert "POFV" in res["warning"] and "4-layer" in res["warning"]


# --------------------------------------------------------------------------- #
# Board file changed on disk (#5n)
# --------------------------------------------------------------------------- #


class DiskIface:
    _BOARD_MUTATING_COMMANDS = {"move_component"}

    def __init__(self, path: Path):
        self.path = path
        self.session_backend = "swig"
        self._board_disk_signature = self._disk_signature(str(path))
        self.hashes = 0

    def _current_board_path(self):
        return str(self.path)

    def _disk_signature(self, path):
        import hashlib

        self.hashes = getattr(self, "hashes", 0) + 1
        st = os.stat(path)
        return (st.st_mtime_ns, hashlib.sha256(Path(path).read_bytes()).hexdigest())


def test_disk_change_note_is_cheap_and_only_on_board_tools(tmp_path):
    board = tmp_path / "b.kicad_pcb"
    board.write_bytes(b"(kicad_pcb (version 1))\n")
    iface = DiskIface(board)
    iface.hashes = 0
    result: dict = {"success": True}
    stale_board.add_disk_change_note(iface, "move_component", result)
    assert "boardFileChanged" not in result and iface.hashes == 0  # a stat, no hash
    # Touched, same content: no note, the record follows the new mtime.
    st = os.stat(board)
    os.utime(board, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    stale_board.add_disk_change_note(iface, "query_region", result)
    assert "boardFileChanged" not in result and iface.hashes == 1
    stale_board.add_disk_change_note(iface, "query_region", result)
    assert iface.hashes == 1
    # Real change: the note, once hashed; later calls reuse the verdict.
    board.write_bytes(b"(kicad_pcb (version 2))\n")
    os.utime(board, ns=(st.st_atime_ns, st.st_mtime_ns + 9_000_000_000))
    r1: dict = {"success": True, "warnings": ["w"]}
    stale_board.add_disk_change_note(iface, "move_component", r1)
    assert r1["boardFileChanged"]["boardPath"] == str(board)
    assert "changed on disk since it was loaded" in r1["warnings"][-1]
    r2: dict = {}
    stale_board.add_disk_change_note(iface, "query_region", r2)
    assert "boardFileChanged" in r2 and iface.hashes == 2
    # Not on schematic tools, loads/saves, nested Code Mode calls or a refused auto-save.
    for cmd in ("add_schematic_wire", "open_project", "save_board", "export_sch_pdf"):
        r: dict = {}
        stale_board.add_disk_change_note(iface, cmd, r)
        assert "boardFileChanged" not in r, cmd
    r3: dict = {"autoSave": {"diskChangedExternally": True}}
    stale_board.add_disk_change_note(iface, "move_component", r3)
    assert "boardFileChanged" not in r3
    iface._in_code_mode = True
    r4: dict = {}
    stale_board.add_disk_change_note(iface, "move_component", r4)
    assert "boardFileChanged" not in r4
    iface._in_code_mode = False
    stale_board.add_disk_change_note(iface, "kicad_execute", r4)
    assert "boardFileChanged" in r4
    # An IPC session is KiCad's to manage.
    iface.session_backend = "ipc"
    r5: dict = {}
    stale_board.add_disk_change_note(iface, "move_component", r5)
    assert "boardFileChanged" not in r5


def test_board_categories_cover_board_tools():
    assert stale_board.is_board_command("route_connection")
    assert stale_board.is_board_command("run_drc")
    assert stale_board.is_board_command("get_board_info")
    assert stale_board.is_board_command("move_component", {"move_component"})
    assert not stale_board.is_board_command("list_schematic_components")
    assert not stale_board.is_board_command("search_symbols")


# --------------------------------------------------------------------------- #
# board.Remove guard (shared by kicad_execute and the run_pcbnew_script child)
# --------------------------------------------------------------------------- #


def test_remove_guard_detaches_without_handing_ownership(monkeypatch):
    class Container:
        def __init__(self):
            self.native = []

        def RemoveNative(self, item):  # noqa: N802 - pcbnew name
            self.native.append(item)

        def Remove(self, item):  # noqa: N802 - KiCad's wrapper
            self.RemoveNative(item)
            item.thisown = 1

    class Board(Container):
        pass

    class Footprint(Container):
        pass

    mod = types.SimpleNamespace(BOARD_ITEM_CONTAINER=Container)
    monkeypatch.setitem(sys.modules, "pcbnew", mod)
    item = types.SimpleNamespace(thisown=0)
    guard = RemoveGuard().install()
    Board().Remove(item)
    Footprint().Remove(item)  # pads/graphics of a footprint: same wrapper
    assert item.thisown == 0 and guard.count == 2
    guard.pause()
    Board().Remove(item)
    assert item.thisown == 1 and guard.count == 2
    guard.resume()
    assert "detached 2 item(s)" in guard.warning()
    guard.uninstall()
    item.thisown = 0
    Board().Remove(item)
    assert item.thisown == 1  # KiCad's own Remove is back
    assert RemoveGuard().warning() == ""


def test_dispatcher_adds_the_note_to_board_tool_replies(tmp_path):
    from unittest.mock import MagicMock, patch

    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        iface = KiCADInterface.__new__(KiCADInterface)
    board_file = tmp_path / "b.kicad_pcb"
    board_file.write_bytes(b"(kicad_pcb (version 1))\n")
    iface.board = MagicMock()
    iface.board.GetFileName.return_value = str(board_file)
    iface.use_ipc = False
    iface.ipc_board_api = None
    iface.session_backend = "swig"
    iface._board_disk_signature = iface._disk_signature(str(board_file))
    iface._last_auto_save_status = None
    iface.command_routes = {
        "query_region": lambda p: {"success": True},
        "list_schematic_components": lambda p: {"success": True},
    }
    iface._is_board_healthy = lambda board=None: True
    assert "boardFileChanged" not in iface.handle_command("query_region", {})
    st = os.stat(board_file)
    board_file.write_bytes(b"(kicad_pcb (version 2) (changed by KiCad))\n")
    os.utime(board_file, ns=(st.st_atime_ns, st.st_mtime_ns + 3_000_000_000))
    reply = iface.handle_command("query_region", {})
    assert reply["boardFileChanged"]["boardPath"] == str(board_file.resolve())
    assert any("changed on disk" in w for w in reply["warnings"])
    assert "boardFileChanged" not in iface.handle_command("list_schematic_components", {})
