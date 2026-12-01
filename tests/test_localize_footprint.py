"""localize_footprint (wishlist): stock footprint -> project library + EasyEDA model,
board and schematic repointed. No network: the EasyEDA answer is a fixture and the STEP a
synthetic B-rep (tests/test_model_alignment.py's builder)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from commands import easyeda_import as ee  # noqa: E402
from commands import localize_footprint as lf  # noqa: E402
from commands import model3d_tools as m3  # noqa: E402
from test_model_alignment import _fixture_fetch, _switch_step  # noqa: E402
from utils.board_footprints import iter_footprints  # noqa: E402

pytestmark = pytest.mark.unit

STOCK_ID = "Stock:Sw_4P"


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "cache_dir", lambda: tmp_path / "cache" / "easyeda")
    ee.reset_rate_limit()
    monkeypatch.setattr(
        ee, "http_get", lambda url: (_ for _ in ()).throw(AssertionError(f"network: {url}"))
    )
    monkeypatch.setattr(m3, "default_3dmodel_dir", lambda: str(tmp_path / "kicad3d"))
    result, _ = _fixture_fetch("C318884")
    conv, _i, _w = ee.convert(result["packageDetail"]["dataStr"])
    stock = tmp_path / "stock" / "Stock.pretty"
    stock.mkdir(parents=True)
    pads = "".join(
        f'\t(pad "{p["number"]}" smd rect (at {p["x"]} {p["y"]}) (size 0.8 0.8) (layers "F.Cu"))\n'
        for p in conv.pads
    )
    (stock / "Sw_4P.kicad_mod").write_text(
        '(footprint "Sw_4P"\n\t(layer "F.Cu")\n'
        '\t(fp_rect (start -4 -3) (end 4 3) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))\n'
        + pads
        + '\t(model "${KICAD10_3DMODEL_DIR}/Button_Switch_SMD.3dshapes/Sw_4P.step"\n'
        "\t\t(offset (xyz 0 0 0))\n\t\t(scale (xyz 1 1 1))\n\t\t(rotate (xyz 0 0 0))\n\t)\n)\n",
        encoding="utf-8",
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "fp-lib-table").write_text(
        "(fp_lib_table\n  (version 7)\n"
        f'  (lib (name "Stock")(type "KiCad")(uri "{stock.as_posix()}")(options "")(descr ""))\n)\n',
        encoding="utf-8",
    )
    (proj / "proj.kicad_pro").write_text("{}", encoding="utf-8")
    board_fp = (
        f'\t(footprint "{STOCK_ID}"\n\t\t(layer "F.Cu")\n\t\t(at 10 10 90)\n'
        '\t\t(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS"))\n'
        '\t\t(property "LCSC" "C318884" (at 0 0 0) (layer "F.Fab"))\n'
        + pads.replace("\t(pad", "\t\t(pad")
        + '\t\t(model "${KICAD10_3DMODEL_DIR}/Button_Switch_SMD.3dshapes/Sw_4P.step"\n'
        "\t\t\t(offset (xyz 0 0 0))\n\t\t)\n\t)\n"
    )
    (proj / "proj.kicad_pcb").write_text(
        '(kicad_pcb\n\t(version 20240108)\n\t(generator "pcbnew")\n'
        + board_fp.replace("{ref}", "SW1")
        + board_fp.replace("{ref}", "SW2")
        + '\t(footprint "Other:Thing"\n\t\t(layer "F.Cu")\n'
        '\t\t(property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))\n\t)\n)\n',
        encoding="utf-8",
    )

    def symbol(ref, fp):
        return (
            '\t(symbol\n\t\t(lib_id "Switch:SW_Push")\n\t\t(at 50 50 0)\n'
            f'\t\t(property "Reference" "{ref}"\n\t\t\t(at 0 0 0)\n\t\t)\n'
            f'\t\t(property "Footprint" "{fp}"\n\t\t\t(at 0 0 0)\n\t\t)\n\t)\n'
        )

    (proj / "proj.kicad_sch").write_text(
        '(kicad_sch\n\t(version 20250114)\n\t(lib_symbols\n\t\t(symbol "Switch:SW_Push"\n'
        f'\t\t\t(property "Footprint" "{STOCK_ID}"\n\t\t\t\t(at 0 0 0)\n\t\t\t)\n\t\t)\n\t)\n'
        + symbol("SW1", STOCK_ID)
        + symbol("R1", "Resistor_SMD:R_0603")
        + ")\n",
        encoding="utf-8",
    )
    sub = proj / "sheets"
    sub.mkdir()
    (sub / "io.kicad_sch").write_text(
        "(kicad_sch\n\t(version 20250114)\n" + symbol("SW2", STOCK_ID) + ")\n", encoding="utf-8"
    )
    yield proj
    ee.reset_rate_limit()


def _run(proj, **params):
    step, _pads = _switch_step(5.0)
    base = {"libId": STOCK_ID, "toLibrary": "Local", "projectPath": str(proj / "proj.kicad_pro")}
    return lf.localize_footprint(dict(base, **params), fetch=_fixture_fetch, getter=lambda u: step)


def test_dry_run_reports_the_plan_and_writes_nothing(project):
    before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    res = _run(project, dryRun=True)
    assert res["success"] and res["dryRun"], res
    assert res["footprint"] == "Local:Sw_4P" and res["lcsc"] == "C318884"
    assert res["lcscFrom"] == "board footprint SW1"
    assert res["board"]["footprints"] == 2 and res["schematic"]["symbols"] == 2
    assert {p: p.read_bytes() for p in project.rglob("*") if p.is_file()} == before


def test_localize_copies_attaches_and_repoints(project):
    res = _run(project)
    assert res["success"], res
    dest = project / "Local.pretty" / "Sw_4P.kicad_mod"
    assert res["path"] == str(dest) and dest.is_file()
    assert res["model"]["status"] == "attached" and res["model"]["seat"]["zFrom"] == "step"
    (fp,) = iter_footprints(dest.read_text(encoding="utf-8"))
    (model,) = fp["models"]  # the stock reference that does not resolve is gone
    assert model["path"].startswith("${KIPRJMOD}/Local.3dshapes/")
    assert model["offset"] == pytest.approx((-5.0, 0.0, -0.3))
    assert res["registration"]["success"]
    assert '(name "Local")' in (project / "fp-lib-table").read_text(encoding="utf-8")
    # Board: both footprints repointed, with the new model block; R1 untouched.
    board_text = (project / "proj.kicad_pcb").read_text(encoding="utf-8")
    assert res["_boardFileWritten"] == {"mode": "disk", "path": str(project / "proj.kicad_pcb")}
    assert board_text.count("(") == board_text.count(")")
    fps = {f["ref"]: f for f in iter_footprints(board_text)}
    for ref in ("SW1", "SW2"):
        assert fps[ref]["libId"] == "Local:Sw_4P"
        (bm,) = fps[ref]["models"]
        assert bm["path"] == model["path"] and bm["offset"] == pytest.approx(model["offset"])
        assert len(fps[ref]["pads"]) == 4
    assert fps["R1"]["libId"] == "Other:Thing"
    # Schematics: placed symbols in every sheet; the lib_symbols cache is left alone.
    root = (project / "proj.kicad_sch").read_text(encoding="utf-8")
    assert root.count('"Local:Sw_4P"') == 1 and root.count(f'"{STOCK_ID}"') == 1
    assert '"Resistor_SMD:R_0603"' in root
    sub = (project / "sheets" / "io.kicad_sch").read_text(encoding="utf-8")
    assert '"Local:Sw_4P"' in sub and STOCK_ID not in sub
    assert sorted(res["schematic"]["refs"]) == ["SW1", "SW2"]
    # A second run without overwrite refuses; the source is now unused.
    again = _run(project)
    assert not again["success"] and "exists" in again["message"]


def test_refuses_board_rewrite_over_unsaved_edits_and_bad_input(project):
    board = str(project / "proj.kicad_pcb")
    step, _ = _switch_step(5.0)
    res = lf.localize_footprint(
        {"libId": STOCK_ID, "toLibrary": "Local", "projectPath": str(project)},
        fetch=_fixture_fetch,
        getter=lambda u: step,
        loaded_board=board,
        unsaved=lambda: {"reason": "kicad_execute save=false"},
    )
    assert not res["success"] and res["staleBoard"]["reason"] == "kicad_execute save=false"
    assert not (project / "Local.pretty").exists()
    # updateBoard:false goes ahead without touching the board.
    before = (project / "proj.kicad_pcb").read_bytes()
    res = lf.localize_footprint(
        {
            "libId": STOCK_ID,
            "toLibrary": "Local",
            "projectPath": str(project),
            "updateBoard": False,
        },
        fetch=_fixture_fetch,
        getter=lambda u: step,
        loaded_board=board,
        unsaved=lambda: {"reason": "x"},
    )
    assert res["success"] and "_boardFileWritten" not in res
    assert (project / "proj.kicad_pcb").read_bytes() == before
    assert not lf.localize_footprint({"libId": "nolib", "toLibrary": "X"})["success"]
    missing = lf.localize_footprint(
        {"libId": "Stock:Nope", "toLibrary": "Local", "projectPath": str(project)}
    )
    assert not missing["success"] and "not found" in missing["message"]


def test_no_lcsc_copies_without_a_model(project):
    for p in (project / "proj.kicad_pcb",):
        p.write_text(
            p.read_text(encoding="utf-8").replace('"LCSC" "C318884"', '"Note" "x"'),
            encoding="utf-8",
        )
    res = _run(project, newName="Sw_4P_local")
    assert res["success"] and res["lcsc"] is None, res
    assert res["footprint"] == "Local:Sw_4P_local"
    assert any("No LCSC number" in w for w in res["warnings"])
    text = (project / "Local.pretty" / "Sw_4P_local.kicad_mod").read_text(encoding="utf-8")
    assert text.startswith('(footprint "Sw_4P_local"')
    # The board still gets the new lib id (its own model block is kept).
    fps = {f["ref"]: f for f in iter_footprints((project / "proj.kicad_pcb").read_text("utf-8"))}
    assert fps["SW1"]["libId"] == "Local:Sw_4P_local"
    assert "Button_Switch_SMD" in fps["SW1"]["models"][0]["path"]
    json.dumps({k: v for k, v in res.items() if not k.startswith("_")})  # serialisable
