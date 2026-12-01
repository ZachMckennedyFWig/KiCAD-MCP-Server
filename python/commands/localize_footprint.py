"""``localize_footprint``: a stock footprint copied into the project library with its
EasyEDA 3D model (wishlist "localize_footprint {libId, toLibrary, lcsc?}").

KiCad 10 ships no STEP model for some stock footprints (on BC_Player: QFN-48 6x6 P0.4,
Texas DSG0008A, WSON-12 3x2, the ASE 3.2x2.5 oscillator, Texas UQFN-10, RNR0011A,
X2QFN-12). ``check_3d_models`` lists them as ``missing`` and names this tool in
``missing[].fix``. In one call:

1. copy ``libId``'s ``.kicad_mod`` into ``toLibrary`` (a project library nickname or a
   ``.pretty`` path; registered in the project's fp-lib-table when new), optionally under
   ``newName``;
2. attach the LCSC part's EasyEDA STEP with ``attach_lcsc_models`` (pad-matched XY,
   bounding-box recentring and STEP-measured seating; the stock model reference that does
   not resolve is replaced). The LCSC number comes from ``lcsc``, else from the board
   footprints or schematic symbols that use ``libId``;
3. repoint the board: every footprint whose lib id is ``libId`` gets the new lib id and
   the new 3D model block (the pads are the same copy, so nothing else changes). The file
   is edited as text and the loaded board is reloaded from it; refused while the loaded
   board has unsaved edits;
4. repoint the schematics: the ``Footprint`` field of every placed symbol (not the
   ``lib_symbols`` cache) that names ``libId``, in every sheet of the project.

``dryRun`` reports the plan without writing.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils.paren_match import match_paren
from utils.sexpr_format import escape_sexpr_string, iter_child_offsets, unescape_sexpr_string

_FOOTPRINT_PROP = re.compile(r'\(property\s+"Footprint"\s+"((?:[^"\\]|\\.)*)"')
_LCSC_PROP = re.compile(r'\(property\s+"([^"]*)"\s+"\s*(C\d{1,10})\s*"', re.I)
_SKIP_DIRS = (".history", "-backups", ".mcp-backups", ".kicad-mcp")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, path)


def _project_dir(params: Dict[str, Any], loaded_board: Optional[str]) -> Optional[Path]:
    for key in ("projectPath", "boardPath", "schematicPath"):
        raw = params.get(key)
        if raw:
            p = Path(str(raw)).expanduser()
            return p if p.is_dir() else p.parent
    return Path(loaded_board).parent if loaded_board else None


def _board_path(
    params: Dict[str, Any], project_dir: Optional[Path], loaded_board: Optional[str]
) -> Optional[Path]:
    if params.get("boardPath"):
        return Path(str(params["boardPath"])).expanduser()
    if params.get("projectPath"):
        from commands.project_status import resolve_project_files

        board = resolve_project_files(str(params["projectPath"]), None).get("board")
        if board:
            return Path(board)
    if loaded_board and (project_dir is None or Path(loaded_board).parent == project_dir):
        return Path(loaded_board)
    if project_dir is not None:
        boards = sorted(project_dir.glob("*.kicad_pcb"))
        if len(boards) == 1:
            return boards[0]
    return None


def schematic_files(project_dir: Optional[Path], params: Dict[str, Any]) -> List[Path]:
    """Every sheet of the project: ``schematicPath``'s folder or the project folder,
    recursively, backups excluded."""
    root = project_dir
    if params.get("schematicPath"):
        root = Path(str(params["schematicPath"])).expanduser().parent
    if root is None or not root.is_dir():
        return []
    out = []
    for p in sorted(root.rglob("*.kicad_sch")):
        if any(part.endswith(_SKIP_DIRS) or part in _SKIP_DIRS for part in p.parts):
            continue
        out.append(p)
    return out


def _symbol_instances(text: str) -> List[Tuple[int, int]]:
    """Spans of the placed ``(symbol ...)`` blocks of a schematic (not lib_symbols)."""
    out = []
    for off in iter_child_offsets(text):
        if not text.startswith("(symbol", off):
            continue
        end = match_paren(text, off)
        if end != -1:
            out.append((off, end + 1))
    return out


def repoint_schematic_text(text: str, old: str, new: str) -> Tuple[str, List[str]]:
    """*text* with the Footprint field of placed symbols naming *old* set to *new*;
    the references of the symbols changed."""
    refs: List[str] = []
    pieces: List[str] = []
    last = 0
    for a, b in _symbol_instances(text):
        block = text[a:b]
        m = _FOOTPRINT_PROP.search(block)
        if not m or unescape_sexpr_string(m.group(1)) != old:
            continue
        ref = re.search(r'\(property\s+"Reference"\s+"((?:[^"\\]|\\.)*)"', block)
        refs.append(unescape_sexpr_string(ref.group(1)) if ref else "?")
        new_block = block[: m.start(1)] + escape_sexpr_string(new) + block[m.end(1) :]
        pieces.append(text[last:a])
        pieces.append(new_block)
        last = b
    pieces.append(text[last:])
    return "".join(pieces), refs


def _model_blocks(footprint_text: str) -> List[str]:
    """The ``(model ...)`` blocks of a .kicad_mod, verbatim."""
    from utils.board_footprints import iter_footprints

    fp = iter_footprints(footprint_text)[0]
    start = footprint_text.index("(")
    return [footprint_text[start + a : start + b] for a, b in (m["span"] for m in fp["models"])]


def repoint_board_text(
    text: str, old: str, new: str, models: Optional[List[str]]
) -> Tuple[str, List[str]]:
    """*text* with footprints whose lib id is *old* renamed to *new* and, when *models*
    is given, their model blocks replaced by *models*; the references changed."""
    from utils.board_footprints import iter_footprints

    refs: List[str] = []
    edits: List[Tuple[int, int, str]] = []
    for fp in iter_footprints(text):
        if fp["libId"] != old:
            continue
        a, b = fp["span"]
        block = text[a:b]
        head = re.match(r'\(footprint\s+(?:"((?:[^"\\]|\\.)*)"|([^\s()]+))', block)
        if not head:
            continue
        hs, he = head.span(1) if head.group(1) is not None else head.span(2)
        new_block = block[:hs] + escape_sexpr_string(new) + block[he:]
        if head.group(1) is None:  # an unquoted lib id: quote the new one
            new_block = block[:hs] + '"' + escape_sexpr_string(new) + '"' + block[he:]
        if models is not None:
            new_block = _replace_models(new_block, models)
        edits.append((a, b, new_block))
        refs.append(fp["ref"])
    for a, b, new_block in sorted(edits, reverse=True):
        text = text[:a] + new_block + text[b:]
    return text, refs


def _replace_models(block: str, models: List[str]) -> str:
    """A footprint block with its model children replaced by *models*."""
    spans = []
    for off in iter_child_offsets(block):
        if block.startswith("(model", off):
            end = match_paren(block, off)
            if end != -1:
                spans.append((off, end + 1))
    indent = "\t\t"
    m = re.search(r"\n([ \t]+)\(", block)
    if m:
        indent = m.group(1)
    for a, b in sorted(spans, reverse=True):
        while a > 0 and block[a - 1] in " \t":
            a -= 1
        if b < len(block) and block[b] == "\n":
            b += 1
        block = block[:a] + block[b:]
    if not models:
        return block
    # Library model blocks sit one level deep; the board's footprint children one deeper.
    extra = indent[:-1] if indent.endswith("\t") else ""
    body = "".join(indent + mb.strip().replace("\n", "\n" + extra) + "\n" for mb in models)
    end = block.rstrip().rfind(")")
    line_start = block.rfind("\n", 0, end) + 1
    if line_start and not block[line_start:end].strip():
        # The closing paren on its own line: keep its indentation.
        return block[:line_start] + body + block[line_start:]
    return block[:end].rstrip(" \t") + "\n" + body + block[end:]


def _lcsc_from_board(text: str, lib_id: str) -> Optional[Tuple[str, str]]:
    from utils.board_footprints import iter_footprints, lcsc_of

    for fp in iter_footprints(text):
        if fp["libId"] == lib_id:
            lcsc = lcsc_of(fp)
            if lcsc:
                return lcsc, f"board footprint {fp['ref']}"
    return None


def _lcsc_from_schematics(files: List[Path], lib_id: str) -> Optional[Tuple[str, str]]:
    from commands.bom_tools import is_lcsc_field

    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        for a, b in _symbol_instances(text):
            block = text[a:b]
            m = _FOOTPRINT_PROP.search(block)
            if not m or unescape_sexpr_string(m.group(1)) != lib_id:
                continue
            for name, value in _LCSC_PROP.findall(block):
                if is_lcsc_field(name):
                    return value.upper(), f"schematic {f.name}"
    return None


def localize_footprint(
    params: Dict[str, Any],
    fetch: Optional[Callable[..., Any]] = None,
    getter: Optional[Callable[[str], bytes]] = None,
    loaded_board: Optional[str] = None,
    unsaved: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """See the module docstring. *unsaved* returns the loaded board's unsaved-edit
    record (``utils.stale_board.unsaved_edits``) or None."""
    from commands import easyeda_import as ee
    from commands.library import LibraryManager

    lib_id = str(params.get("libId") or "").strip()
    if ":" not in lib_id:
        return _fail("libId must be 'Library:Footprint'")
    if not params.get("toLibrary"):
        return _fail("toLibrary is required (a project library nickname or a .pretty path)")
    src_lib, src_name = lib_id.split(":", 1)
    project_dir = _project_dir(params, loaded_board)
    dry = bool(params.get("dryRun", False))
    warnings: List[str] = []

    # 1. Source and target.
    src_dir = LibraryManager(project_path=project_dir).get_library_path(src_lib)
    src_file = Path(src_dir) / f"{src_name}.kicad_mod" if src_dir else None
    if src_file is None or not src_file.is_file():
        return _fail(
            f"Footprint {lib_id} not found"
            + (
                f" ({src_file} missing)"
                if src_file
                else f" (library {src_lib} is not in fp-lib-table)"
            )
        )
    try:
        pretty, nickname, registered = ee.resolve_library(str(params["toLibrary"]), project_dir)
    except ee.EasyEdaError as exc:
        return _fail(str(exc))
    new_name = ee.sanitize_name(str(params.get("newName") or src_name))
    new_id = f"{nickname}:{new_name}"
    if new_id == lib_id:
        return _fail(f"{lib_id} is already in {nickname}")
    dest = pretty / f"{new_name}.kicad_mod"
    if dest.exists() and not params.get("overwrite", False) and not dry:
        return _fail(f"{dest} exists; pass overwrite=true to replace it", footprint=new_id)

    # 2. Where it is used, and the LCSC number.
    update_board = params.get("updateBoard", True) is not False
    update_sch = params.get("updateSchematic", True) is not False
    board = _board_path(params, project_dir, loaded_board)
    board_text = board.read_text(encoding="utf-8") if board and board.is_file() else None
    sch_files = schematic_files(project_dir, params)
    lcsc = str(params["lcsc"]).strip().upper() if params.get("lcsc") else None
    lcsc_from = "lcsc parameter" if lcsc else None
    if not lcsc and board_text:
        found = _lcsc_from_board(board_text, lib_id)
        if found:
            lcsc, lcsc_from = found
    if not lcsc:
        found = _lcsc_from_schematics(sch_files, lib_id)
        if found:
            lcsc, lcsc_from = found

    board_refs: List[str] = []
    if board_text is not None:
        _t, board_refs = repoint_board_text(board_text, lib_id, new_id, None)
    sch_plan: List[Tuple[Path, str, List[str]]] = []
    for f in sch_files:
        try:
            text = f.read_text(encoding="utf-8")
        except OSError as exc:
            warnings.append(f"{f.name} not read: {exc}")
            continue
        new_text, refs = repoint_schematic_text(text, lib_id, new_id)
        if refs:
            sch_plan.append((f, new_text, refs))

    if update_board and board_refs and loaded_board and board is not None and unsaved:
        same = os.path.normcase(str(board.resolve())) == os.path.normcase(
            str(Path(loaded_board).resolve())
        )
        pending = unsaved() if same else None
        if pending:
            return _fail(
                "localize_footprint not started: the loaded board has unsaved edits and this "
                "tool rewrites the board file",
                errorDetails=f"{pending.get('reason')}. Save them (save_board) or drop them "
                "(discard_or_reload) first, or pass updateBoard:false.",
                staleBoard=pending,
            )

    out: Dict[str, Any] = {
        "success": True,
        "footprint": new_id,
        "source": str(src_file),
        "path": str(dest),
        "lcsc": lcsc,
    }
    if lcsc_from:
        out["lcscFrom"] = lcsc_from
    out["board"] = {
        "path": str(board) if board else None,
        "footprints": len(board_refs),
        "refs": board_refs[:20],
    }
    out["schematic"] = {
        "files": len(sch_plan),
        "symbols": sum(len(r) for _f, _t, r in sch_plan),
        "refs": [r for _f, _t, rs in sch_plan for r in rs][:20],
    }
    if dry:
        out["dryRun"] = True
        out["message"] = (
            f"Would copy {lib_id} to {new_id}"
            + (f", attach the EasyEDA model of {lcsc}" if lcsc else ", no LCSC number: no model")
            + f", repoint {len(board_refs)} board footprint(s) and "
            f"{out['schematic']['symbols']} schematic symbol(s)"
        )
        if warnings:
            out["warnings"] = warnings
        return out

    # 3. Copy (renamed) and register.
    text = src_file.read_text(encoding="utf-8")
    if new_name != src_name:
        text = re.sub(
            r'^(\s*\((?:footprint|module)\s+)(?:"(?:[^"\\]|\\.)*"|[^\s()]+)',
            lambda m: m.group(1) + '"' + escape_sexpr_string(new_name) + '"',
            text,
            count=1,
        )
    pretty.mkdir(parents=True, exist_ok=True)
    _write_text(dest, text)
    register = params.get("register")
    if register is None:
        register = project_dir is not None and not registered
    if register and not registered:
        try:
            from commands.footprint import FootprintCreator

            reg = FootprintCreator().register_footprint_library(
                library_path=str(pretty),
                library_name=nickname,
                description="Footprints localized by kicad-mcp",
                scope="project",
                project_path=str(project_dir) if project_dir else None,
            )
            out["registration"] = {
                "success": bool(reg.get("success")),
                "table": reg.get("table_path"),
                "alreadyRegistered": bool(reg.get("already_registered")),
            }
            if not reg.get("success"):
                warnings.append(f"library not registered: {reg.get('error') or reg.get('message')}")
        except Exception as exc:  # pragma: no cover - defensive
            warnings.append(f"library not registered: {exc}")

    # 4. EasyEDA model.
    models: Optional[List[str]] = None
    if lcsc and params.get("attachModel", True) is not False:
        from commands.model3d_tools import attach_lcsc_models

        attach_params = {
            "footprintPath": str(dest),
            "lcsc": lcsc,
            "onlyMissing": False,
            "replaceExisting": True,
            "refresh": bool(params.get("refresh", False)),
        }
        if project_dir is not None:
            attach_params["projectPath"] = str(project_dir)
        if params.get("maxWaitSeconds") is not None:
            attach_params["maxWaitSeconds"] = params["maxWaitSeconds"]
        res = attach_lcsc_models(attach_params, fetch=fetch, getter=getter)
        item = (res.get("results") or [{}])[0]
        out["model"] = {
            k: item[k]
            for k in (
                "status",
                "model",
                "offset",
                "rotate",
                "seat",
                "recentred",
                "match",
                "error",
                "modelFile",
            )
            if k in item
        }
        if item.get("status") == "attached":
            models = _model_blocks(dest.read_text(encoding="utf-8"))
        elif item.get("model") == "none":
            warnings.append(
                f"EasyEDA has no 3D model for {lcsc}: the copy keeps the stock model reference"
            )
        else:
            warnings.append(
                f"3D model not attached ({item.get('status')}: {item.get('error', '')})"
            )
    elif not lcsc:
        warnings.append(
            "No LCSC number (lcsc parameter, board footprint or schematic symbol): copied "
            "without a model; run attach_lcsc_models on it later"
        )

    # 5. Board.
    if update_board and board_text is not None and board_refs:
        new_board, refs = repoint_board_text(board_text, lib_id, new_id, models)
        _write_text(board, new_board)
        out["board"]["updated"] = True
        out["_boardFileWritten"] = {"mode": "disk", "path": str(board)}
    # 6. Schematics.
    if update_sch and sch_plan:
        for f, new_text, _refs in sch_plan:
            _write_text(f, new_text)
        out["schematic"]["updated"] = True

    model_txt = (out.get("model") or {}).get("status") or "no model"
    out["message"] = (
        f"Copied {lib_id} to {new_id} ({model_txt}); "
        f"{len(board_refs) if update_board else 0} board footprint(s) and "
        f"{out['schematic']['symbols'] if update_sch else 0} schematic symbol(s) repointed"
    )
    if warnings:
        out["warnings"] = warnings
    return out
