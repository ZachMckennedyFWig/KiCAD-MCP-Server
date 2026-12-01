"""Board checkpoints for keep-if-better steps: Code Mode ``kicad.checkpoint()`` / ``kicad.revert()``.

A checkpoint is a snapshot (``commands.snapshots``: ``<project>/snapshots/<id>/`` with a
``snapshot.json`` manifest, kind ``checkpoint``) of the board as it is *in memory* plus the
project's ``.kicad_pro`` / ``.kicad_dru`` from disk. ``list_snapshots``, ``diff_snapshots`` and
``restore_snapshot`` see it like any other snapshot.

Public API (stable)::

    create_checkpoint(iface, label=None) -> {"id", "label", "files", "seconds"}
    revert_checkpoint(iface, key=None) -> {"id", "label", "restored": [paths], "boardReloaded",
                                           "seconds"}
    latest_checkpoint(project_dir) -> snapshot info dict or None
    prune_checkpoints(project_dir, keep) -> [removed ids]

Speed on a large board (BC_Player, 6.5k tracks, 6.7 MB): the board is written once with
``SaveBoard(..., aSkipSettings=True)`` (about 0.4 s), no full-folder copy. ``revert`` writes back
only the files that differ from the checkpoint and reloads the board through the dispatcher's
own reload path (``_adopt_board_file_write``: SWIG-dehydration recovery, command handlers, disk
signature), about 1 s; it takes no safety snapshot (the state being discarded is the one the
caller asked to drop). The board is always reloaded, even when the file on disk already equals
the checkpoint, because the in-memory board may hold later edits. Old checkpoints are pruned
(``KICAD_MCP_CHECKPOINT_KEEP``, default 30).
"""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from commands.snapshots import (
    MANIFEST,
    SNAPSHOT_DIR,
    _sha256,
    _slug,
    all_snapshots,
    find_snapshot,
)
from utils.file_io import write_bytes_atomic

KIND = "checkpoint"
KEEP_ENV = "KICAD_MCP_CHECKPOINT_KEEP"
DEFAULT_KEEP = 30


def _keep() -> int:
    try:
        return max(1, int(os.environ.get(KEEP_ENV, DEFAULT_KEEP)))
    except ValueError:
        return DEFAULT_KEEP


def _board_and_path(iface: Any):
    if getattr(iface, "session_backend", None) == "ipc":
        raise ValueError(
            "checkpoints work on the board loaded in the worker (SWIG); this session's board is "
            "owned by the KiCad GUI (IPC)"
        )
    board = getattr(iface, "board", None)
    path = iface._current_board_path() if board is not None else None
    if board is None or not path:
        raise ValueError("no board is loaded (open a project first)")
    return board, Path(path)


def latest_checkpoint(project_dir: Path) -> Optional[Dict[str, Any]]:
    for snap in all_snapshots(Path(project_dir)):
        if snap["kind"] == KIND:
            return snap
    return None


def prune_checkpoints(project_dir: Path, keep: int) -> List[str]:
    snaps = [s for s in all_snapshots(Path(project_dir)) if s["kind"] == KIND]
    removed = []
    for old in snaps[max(0, keep) :]:
        shutil.rmtree(old["path"], ignore_errors=True)
        removed.append(old["id"])
    return removed


def create_checkpoint(iface: Any, label: Optional[str] = None) -> Dict[str, Any]:
    """Snapshot the in-memory board (and the project rules from disk)."""
    from commands.autoroute_pipeline import serialize_board

    t0 = time.time()
    board, board_path = _board_and_path(iface)
    project_dir = board_path.parent
    label = str(label) if label else ""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    snap_id = "_".join(p for p in (KIND, stamp, _slug(label)) if p)
    base = project_dir / SNAPSHOT_DIR
    base.mkdir(parents=True, exist_ok=True)
    unique, n = snap_id, 1
    while True:
        target = base / unique
        try:
            target.mkdir(exist_ok=False)
            break
        except FileExistsError:
            n += 1
            unique = f"{snap_id}_{n}"
    snap_id = unique
    entries = []
    board_dst = target / board_path.name
    if not serialize_board(board, str(board_dst)):
        shutil.rmtree(target, ignore_errors=True)
        raise RuntimeError("could not write the in-memory board into the checkpoint")
    entries.append(
        {"path": board_path.name, "sha256": _sha256(board_dst), "size": board_dst.stat().st_size}
    )
    for ext in (".kicad_pro", ".kicad_dru"):
        src = board_path.with_suffix(ext)
        if src.is_file():
            dst = target / src.name
            shutil.copy2(src, dst)
            entries.append({"path": src.name, "sha256": _sha256(dst), "size": dst.stat().st_size})
    manifest = {
        "version": 1,
        "id": snap_id,
        "label": label,
        "kind": KIND,
        "tool": "kicad.checkpoint",
        "created": datetime.now().isoformat(timespec="seconds"),
        "createdTs": time.time(),
        "projectDir": str(project_dir),
        "files": entries,
    }
    (target / MANIFEST).write_bytes(json.dumps(manifest, indent=2).encode("utf-8"))
    pruned = prune_checkpoints(project_dir, _keep())
    out: Dict[str, Any] = {
        "id": snap_id,
        "label": label,
        "files": [e["path"] for e in entries],
        "seconds": round(time.time() - t0, 2),
    }
    if pruned:
        out["pruned"] = len(pruned)
    return out


def revert_checkpoint(iface: Any, key: Optional[str] = None) -> Dict[str, Any]:
    """Put the board (memory and file) back to a checkpoint: ``key`` is a snapshot id or label
    (any snapshot kind; newest label wins), default the newest checkpoint."""
    t0 = time.time()
    _board, board_path = _board_and_path(iface)
    project_dir = board_path.parent
    found = find_snapshot(project_dir, str(key)) if key else latest_checkpoint(project_dir)
    if found is None:
        raise LookupError("no checkpoint to revert to (take one with kicad.checkpoint())")
    snap: Dict[str, Any] = found
    snap_dir = Path(snap["path"])
    if not (snap_dir / board_path.name).is_file():
        raise LookupError(f"snapshot {snap['id']} holds no {board_path.name}")
    restored = []
    own = {board_path.name, board_path.stem + ".kicad_pro", board_path.stem + ".kicad_dru"}
    for rel in snap["files"]:
        src = snap_dir / rel
        dst = project_dir / rel
        if rel not in own or not src.is_file():
            continue
        if dst.is_file() and _sha256(dst) == _sha256(src):
            continue
        write_bytes_atomic(dst, src.read_bytes())
        restored.append(rel)
    ok = iface._adopt_board_file_write({"mode": "disk", "path": str(board_path)})
    if not ok:
        raise RuntimeError(
            f"the checkpoint was written to {board_path.name} but the board could not be "
            "reloaded; run open_project before further edits"
        )
    return {
        "id": snap["id"],
        "label": snap.get("label") or "",
        "restored": restored,
        "boardReloaded": True,
        "seconds": round(time.time() - t0, 2),
    }
