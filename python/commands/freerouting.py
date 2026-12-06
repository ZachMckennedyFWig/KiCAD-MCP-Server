"""
Freerouting autoroute integration for KiCAD MCP Server.

Exports the board to Specctra DSN format, runs Freerouting CLI,
and imports the routed SES file back into the board.

Supports two execution modes:
  - Direct: java -jar freerouting.jar (Java version read from the JAR; 2.x needs 21+)
  - Docker: docker run eclipse-temurin:<that version>-jre (requires Docker)
"""

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from utils import freerouting_install
from utils.project_netclasses import apply_net_classes_to_board, load_project_net_classes
from utils.project_settings_guard import preserve_project_settings
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

# Default Freerouting JAR location
DEFAULT_FREEROUTING_JAR = os.environ.get(
    "FREEROUTING_JAR",
    os.path.join(os.path.expanduser("~"), ".kicad-mcp", "freerouting.jar"),
)

# Java release a Freerouting 2.x JAR needs when it cannot be read from the JAR itself
DEFAULT_REQUIRED_JAVA = 21

# Default schedule of `-mp` (max passes) values used when ``attempts`` > 1.
# Cycles through a range that empirically produces enough variation between
# runs to surface a better result than any single fixed value. Ported from
# morningfire-pcb-automation/scripts/routing/freeroute_runner.py.
DEFAULT_PASS_SCHEDULE = [50, 60, 65, 70, 75, 80, 85, 90, 55, 95]

# Best-of-N attempts run side by side: Freerouting's routing stage uses one
# thread ("the autorouter stage currently runs single-threaded"), so N
# sequential attempts leave every other core idle. ``parallelAttempts`` on the
# call, else this variable, else one attempt per physical core.
AUTOROUTE_PARALLEL_ENV = "KICAD_MCP_AUTOROUTE_PARALLEL"
# Seconds between the starts of the first wave of parallel attempts.
PARALLEL_START_STAGGER_S = 1.0


def default_parallel_attempts() -> int:
    """One attempt per physical core (logical processors / 2 on an SMT CPU)."""
    return max(1, (os.cpu_count() or 2) // 2)


def resolve_parallel_attempts(requested: Any = None) -> int:
    """``parallelAttempts`` as a positive int; ``None``/``"auto"`` reads the env var.

    Raises ValueError for anything that is not a positive integer.
    """
    if requested is None or (isinstance(requested, str) and requested.strip().lower() == "auto"):
        env = os.environ.get(AUTOROUTE_PARALLEL_ENV, "").strip()
        if not env or env.lower() == "auto":
            return default_parallel_attempts()
        requested = env
    if isinstance(requested, bool):
        raise ValueError(
            f"parallelAttempts must be a positive integer or 'auto'; got {requested!r}"
        )
    try:
        n = int(requested)
    except (TypeError, ValueError):
        raise ValueError(
            f"parallelAttempts must be a positive integer or 'auto'; got {requested!r}"
        ) from None
    if n < 1:
        raise ValueError(f"parallelAttempts must be >= 1; got {n}")
    return n


def optimizer_thread_count() -> int:
    """Freerouting's own default optimizer pool: logical processors minus one.

    Inside a ``run_parallel`` pool worker, ``KICAD_MCP_WORKER_THREADS`` (the worker's share
    of the cores) is used instead, so N parallel routes do not each claim every core.
    """
    try:
        share = int(os.environ.get("KICAD_MCP_WORKER_THREADS", ""))
    except ValueError:
        share = 0
    if share > 0:
        return share
    return max(1, (os.cpu_count() or 2) - 1)


def _jar_required_java(jar_path: str) -> int:
    """Java release the Freerouting JAR was compiled for.

    Read from the class-file major version of the JAR's Main-Class (Java release =
    major - 44). Freerouting 2.4.x targets Java 25 (major 69), so a fixed "21+"
    check passes a JRE that then dies with UnsupportedClassVersionError.
    Falls back to DEFAULT_REQUIRED_JAVA when the JAR cannot be read.
    """
    try:
        with zipfile.ZipFile(jar_path) as jar:
            manifest = jar.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
            main = next(
                line.split(":", 1)[1].strip()
                for line in manifest.splitlines()
                if line.startswith("Main-Class:")
            )
            header = jar.read(main.replace(".", "/") + ".class")[:8]
        if header[:4] == b"\xca\xfe\xba\xbe":
            return max(DEFAULT_REQUIRED_JAVA, int.from_bytes(header[6:8], "big") - 44)
    except Exception:
        pass
    return DEFAULT_REQUIRED_JAVA


def _docker_image(required_java: int) -> str:
    """Temurin JRE image for the Java release the Freerouting JAR needs (never below 21)."""
    return f"eclipse-temurin:{max(required_java, DEFAULT_REQUIRED_JAVA)}-jre"


def _registry_java_homes() -> List[str]:
    """JDK/JRE homes the Oracle and OpenJDK installers record, current version first."""
    try:
        import winreg
    except ImportError:
        return []
    homes: List[str] = []
    for base in (r"SOFTWARE\JavaSoft\JDK", r"SOFTWARE\JavaSoft\Java Runtime Environment"):
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
        except OSError:
            continue
        versions: List[str] = []
        i = 0
        while True:
            try:
                versions.append(winreg.EnumKey(key, i))
            except OSError:
                break
            i += 1
        try:
            current = str(winreg.QueryValueEx(key, "CurrentVersion")[0])
        except OSError:
            current = ""

        def _ver(v: str) -> Tuple[int, ...]:
            return tuple(int(p) for p in re.findall(r"\d+", v))

        ordered = sorted(versions, key=lambda v: (v != current, tuple(-n for n in _ver(v))))
        for v in ordered:
            try:
                homes.append(str(winreg.QueryValueEx(winreg.OpenKey(key, v), "JavaHome")[0]))
            except OSError:
                continue
    return homes


def _is_java_launcher_shim(path: str) -> bool:
    """The Oracle installer's ``Common Files\\Oracle\\Java\\javapath\\java.exe``.

    It is not Java but a small launcher that starts the real ``java.exe`` as a
    child. Started without a console window (the server's default), the shim
    has no console, so that child gets a console window of its own: one window
    per Freerouting attempt, flashing up while the user works.
    """
    low = os.path.normcase(os.path.abspath(path)).replace("/", "\\")
    return "\\oracle\\java\\javapath" in low


def _real_java(path: str) -> str:
    """``path``, or for the Oracle launcher shim the ``java.exe`` it would start.

    Read from the registry rather than by running the shim, which would itself
    open a window. Falls back to ``path`` when no installed JDK is recorded.
    """
    if os.name != "nt" or not path or not _is_java_launcher_shim(path):
        return path
    for home in _registry_java_homes():
        exe = os.path.join(home, "bin", "java.exe")
        if os.path.isfile(exe):
            return exe
    return path


def _find_java(required: int = DEFAULT_REQUIRED_JAVA) -> Optional[str]:
    """Find a java executable, preferring one that runs Java ``required``+.

    The first hit is often unusable: on macOS ``/usr/bin/java`` is a stub that
    exists with no JRE installed, and a Homebrew JDK is keg-only (not on PATH).
    Falls back to the first executable found so callers can report its version.
    """
    candidates: List[str] = []
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        # shutil.which resolves java.exe on Windows through PATHEXT; a bare
        # os.path.join(JAVA_HOME, "bin", "java") never exists there.
        home_java = shutil.which("java", path=os.path.join(java_home, "bin"))
        if home_java:
            candidates.append(home_java)
    which = shutil.which("java")
    if which:
        candidates.append(which)
    candidates += [
        "/opt/homebrew/opt/openjdk/bin/java",
        "/usr/local/opt/openjdk/bin/java",
        "/usr/bin/java",
        "/usr/local/bin/java",
    ]
    if os.name == "nt":
        # Never the Oracle launcher shim (see _is_java_launcher_shim); and a JDK
        # the installer recorded counts even when it is not on PATH.
        candidates = [_real_java(c) for c in candidates]
        candidates += [os.path.join(h, "bin", "java.exe") for h in _registry_java_homes()]
        if which and _is_java_launcher_shim(which):
            which = _real_java(which)
    found = [c for c in dict.fromkeys(candidates) if c == which or os.path.isfile(c)]
    if os.name == "nt":
        real = [c for c in found if not _is_java_launcher_shim(c)]
        found = real + [c for c in found if c not in real]
    for candidate in found:
        if _java_version_ok(candidate, required):
            return candidate
    return found[0] if found else None


def on_disk_name(path: str) -> str:
    """``path`` with its file name in the letter case the existing file has on disk.

    On a case-insensitive file system ``Board.kicad_pcb`` and ``board.kicad_pcb`` name one file.
    A save through the other spelling makes KiCad rename the board and its ``.kicad_pro`` to it
    (Windows 11, KiCad 10.0.1). Returns ``path`` unchanged when no such file exists, when the
    name already matches, or when the directory cannot be listed.
    """
    p = Path(path)
    try:
        if not p.exists():
            return path
        if p.name in os.listdir(p.parent):
            return path
        for entry in os.listdir(p.parent):
            if entry.lower() == p.name.lower() and os.path.samefile(p.parent / entry, p):
                return str(p.parent / entry)
    except OSError:
        pass
    return path


def _mark_dedupe(result: Any, params: Dict[str, Any]) -> Any:
    """Tell the interface whether to merge the SES import's duplicate / collinear track
    fragments once the routed board is in memory (``dedupeTracks``, default true; the
    interface runs ``dedupe_tracks`` and pops this private key)."""
    if isinstance(result, dict):
        result["_dedupeAfterImport"] = params.get("dedupeTracks", True) is not False
    return result


def _api_ok(result: Any) -> bool:
    """True when a pcbnew Specctra export/import call reports success.

    ``ExportSpecctraDSN``/``ImportSpecctraSES`` return a bool (``0`` on some older
    builds). Because ``False == 0`` in Python, the previous
    ``result is not True and result != 0`` check read a failed call as success.
    """
    return result is True or (type(result) is int and result == 0)


def _sexpr_end(text: str, start: int) -> int:
    """Index just past the parenthesised expression that opens at ``text[start]``.

    Parentheses inside double-quoted strings are ignored (Specctra files quote
    names with ``"``, and a component or net name may contain a paren). Returns
    -1 when the expression never closes.
    """
    depth = 0
    in_string = False
    for i in range(start, len(text)):
        ch = text[i]
        if ch == '"':
            in_string = not in_string
        elif in_string:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


# One DSN name token: quoted (as KiCad writes names that need it) or bare.
DSN_NAME = r'"[^"]*"|[^\s()"]+'
_DSN_NEEDS_QUOTE_RE = re.compile(r"[\t ()%{}]")


def dsn_unquote(token: str) -> str:
    """The name a DSN token stands for: the surrounding quotes removed, if any."""
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return token[1:-1]
    return token


def dsn_quote(name: str) -> str:
    """Write ``name`` the way KiCad's Specctra export does: in quotes when it has to be.

    KiCad (``OUTPUTFORMATTER::GetQuoteChar``) quotes an empty name, a name starting with
    ``#``, one containing a tab, a space, a parenthesis, ``%``, ``{`` or ``}``, and one
    with ``-`` anywhere but first. So ``F.Cu`` and ``In1.Cu`` stay bare, while
    ``"Bottom side"``, ``"GND-plane"`` and ``"Net-(C5-Pad1)"`` are quoted; the Specctra
    parser would otherwise read ``Bottom side`` as the layer ``Bottom`` plus a stray
    token. Checked against KiCad 10.0.8's export.
    """
    if not name or name[0] == "#" or _DSN_NEEDS_QUOTE_RE.search(name) or "-" in name[1:]:
        return f'"{name}"'
    return name


_DSN_NAME_RE = re.compile(DSN_NAME)


def net_selector(route_nets: Iterable[str], exclude_nets: Iterable[str]):
    """A predicate for net names from include and exclude glob lists.

    Empty ``route_nets`` means every net; ``exclude_nets`` then removes some.
    """
    import fnmatch

    include = [str(p) for p in route_nets or []]
    exclude = [str(p) for p in exclude_nets or []]

    def keep(name: str) -> bool:
        if include and not any(fnmatch.fnmatchcase(name, p) for p in include):
            return False
        return not any(fnmatch.fnmatchcase(name, p) for p in exclude)

    return keep


def filter_dsn_nets(dsn_text: str, keep) -> Tuple[str, List[str]]:
    """Drop the nets ``keep`` rejects from a Specctra DSN's (network) section.

    Freerouting routes every net in (network). Removing a net's (net ...) block leaves
    its pads and existing copper on the board as obstacles but gives the router nothing
    to connect for it. So a board can be routed one domain at a time: the pack-side nets
    first, inside their own region, then the logic nets, without either crossing the
    other's isolation gap. The (class ...) lists are left alone: Freerouting's
    ``Network.insert_net_class`` looks each member up with ``nets.get(name)`` and skips a
    name it does not know, and KiCad's auto-generated names such as ``"Net-(C5-Pad1)"``
    contain parentheses that a rewrite would have to parse. Returns the new text and the
    names removed.
    """
    m = re.search(r"\(network(?=[\s)])", dsn_text)
    if not m:
        return dsn_text, []
    start = m.start()
    end = _sexpr_end(dsn_text, start)
    if end < 0:
        return dsn_text, []
    body = dsn_text[start:end]
    out: List[str] = []
    removed: List[str] = []
    i = len("(network")
    out.append(body[:i])
    while i < len(body):
        j = body.find("(", i)
        if j < 0:
            out.append(body[i:])
            break
        out.append(body[i:j])
        k = _sexpr_end(body, j)
        if k < 0:
            out.append(body[j:])
            break
        child = body[j:k]
        head = re.match(r"\(net\s+", child)
        if head:
            name = dsn_unquote(_DSN_NAME_RE.match(child, head.end()).group(0))
            if not keep(name):
                removed.append(name)
                i = k
                # Drop the line break and indent the block leaves behind.
                while i < len(body) and body[i] in " \t":
                    i += 1
                if i < len(body) and body[i] == "\n":
                    i += 1
                continue
        out.append(child)
        i = k
    text = dsn_text[:start] + "".join(out) + dsn_text[end:]
    return _wiring_of_removed_nets_as_keepouts(text, set(removed)), removed


def _wiring_of_removed_nets_as_keepouts(dsn_text: str, removed) -> str:
    """Turn the existing wires and vias of left-out nets into keepouts.

    A wire whose (net ...) is no longer in (network) is dropped by Freerouting, so the
    copper of a left-out net was invisible to the router: a logic pass routed straight
    through the pack nets' tracks (79 shorts on a real board). Each such wire becomes a
    (keepout "" (path LAYER WIDTH ...)) and each via a circle keepout on every copper
    layer, in the (structure) section; their pads were already obstacles. Layer names
    are taken as the DSN writes them (quoted when KiCad quotes them, see
    :func:`dsn_quote`). KiCad exports an arc as its straight chord, so the keepout of an
    arc misses the bulge; the board keeps the arc itself (see
    :func:`_lock_tracks_of_nets`).
    """
    if not removed:
        return dsn_text
    w = re.search(r"\(wiring(?=[\s)])", dsn_text)
    st = re.search(r"\(structure(?=[\s)])", dsn_text)
    if not w or not st:
        return dsn_text
    w_end = _sexpr_end(dsn_text, w.start())
    if w_end < 0 or _sexpr_end(dsn_text, st.start()) < 0:
        return dsn_text
    layers = [dsn_quote(name) for name in _dsn_layer_names(dsn_text)]
    diam = {}
    for m in re.finditer(r"\(padstack\s+(" + DSN_NAME + ")", dsn_text):
        e = _sexpr_end(dsn_text, m.start())
        c = re.search(r"\(circle\s+(?:" + DSN_NAME + r")\s+([\d.]+)", dsn_text[m.start() : e])
        if c:
            diam[dsn_unquote(m.group(1))] = c.group(1)
    body = dsn_text[w.start() : w_end]
    kept, keepouts = [], []
    i = len("(wiring")
    kept.append(body[:i])
    while i < len(body):
        j = body.find("(", i)
        if j < 0:
            kept.append(body[i:])
            break
        kept.append(body[i:j])
        k = _sexpr_end(body, j)
        if k < 0:
            kept.append(body[j:])
            break
        child = body[j:k]
        net = re.search(r"\(net\s+(" + DSN_NAME + r")\)", child)
        if net and dsn_unquote(net.group(1)) in removed:
            path = re.search(r"\(path\s+(" + DSN_NAME + r")\s+([\d.]+)\s+([^()]*)\)", child)
            via = re.match(r"\(via\s+(" + DSN_NAME + r")\s+([-\d.]+)\s+([-\d.]+)", child)
            if path:
                keepouts.append(
                    f'    (keepout "" (path {path.group(1)} {path.group(2)} '
                    f"{path.group(3).strip()}))"
                )
            elif via and dsn_unquote(via.group(1)) in diam:
                d = diam[dsn_unquote(via.group(1))]
                for layer in layers:
                    keepouts.append(
                        f'    (keepout "" (circle {layer} {d} {via.group(2)} {via.group(3)}))'
                    )
            i = k
            while i < len(body) and body[i] in " \t":
                i += 1
            if i < len(body) and body[i] == "\n":
                i += 1
            continue
        kept.append(child)
        i = k
    text = dsn_text[: w.start()] + "".join(kept) + dsn_text[w_end:]
    return _append_to_structure(text, keepouts)


_PLACEMENT_RE = re.compile(r"\(placement(?=[\s)])")
_PLACE_RE = re.compile(r'\(place\s+("[^"]*"|[^\s()]+)')


def _strip_ses_placement(ses_text: str) -> str:
    """Drop the SES ``(placement ...)`` block before import.

    ``ImportSpecctraSES`` looks up every placed component by reference and aborts
    the whole import (returning False) when one is missing, for example when the
    DSN export renamed duplicate ``REF**`` references to ``REF**_1``,
    ``REF**_2``. Used by ``autoroute``, whose headless Freerouting run never moves
    parts, so the block carries nothing the import needs. ``import_ses`` handles
    SES files that may come from Freerouting's GUI, where parts can be moved, and
    uses :func:`_prune_ses_placement` instead.
    """
    m = _PLACEMENT_RE.search(ses_text)
    if not m:
        return ses_text
    end = _sexpr_end(ses_text, m.start())
    if end < 0:
        return ses_text
    return ses_text[: m.start()] + ses_text[end:]


def _prune_ses_placement(ses_text: str, board_refs: Iterable[str]) -> Tuple[str, List[str]]:
    """Drop only the placement entries KiCad cannot resolve.

    Keeps every ``(place <ref> ...)`` whose reference occurs exactly once on the
    board, so a part moved or flipped in Freerouting's GUI is still applied, and
    drops the entries naming a reference that is missing from the board or not
    unique on it (either would abort the whole import). A ``(component ...)``
    group left without entries is dropped too. Returns the text and the dropped
    references.
    """
    m = _PLACEMENT_RE.search(ses_text)
    if not m:
        return ses_text, []
    block_end = _sexpr_end(ses_text, m.start())
    if block_end < 0:
        return ses_text, []

    counts: Dict[str, int] = {}
    for ref in board_refs:
        counts[ref] = counts.get(ref, 0) + 1

    block = ses_text[m.start() : block_end]
    dropped: List[str] = []
    out: List[str] = []
    pos = 0
    for comp in re.finditer(r"\(component(?=[\s)])", block):
        if comp.start() < pos:
            continue  # nested inside a component group already handled
        comp_end = _sexpr_end(block, comp.start())
        if comp_end < 0:
            break
        group = block[comp.start() : comp_end]
        kept_parts: List[str] = []
        gpos = 0
        kept_any = False
        for place in _PLACE_RE.finditer(group):
            if place.start() < gpos:
                continue
            place_end = _sexpr_end(group, place.start())
            if place_end < 0:
                break
            ref = place.group(1).strip('"')
            kept_parts.append(group[gpos : place.start()])
            if counts.get(ref, 0) == 1:
                kept_parts.append(group[place.start() : place_end])
                kept_any = True
            else:
                dropped.append(ref)
            gpos = place_end
        kept_parts.append(group[gpos:])
        out.append(block[pos : comp.start()])
        if kept_any:
            out.append("".join(kept_parts))
        pos = comp_end
    out.append(block[pos:])
    if not dropped:
        return ses_text, []
    return ses_text[: m.start()] + "".join(out) + ses_text[block_end:], dropped


def _lock_tracks_of_nets(board, nets) -> List[Tuple[Any, bool]]:
    """Lock every track, arc and via of ``nets``; returns (item, lock state before) pairs.

    ImportSpecctraSES removes the board's unlocked tracks and adds the session's wires,
    but keeps locked ones (checked on KiCad 10.0.8: tracks, vias and arcs stay, with
    their UUIDs). A session from a DSN with nets left out (routeNets / excludeNets)
    holds none of their wires, so importing it erased their routing: routing in passes
    (logic first, then the pack nets) kept only the last pass (600 tracks to 66 on a
    real board). Locking them for the import keeps them exactly as they were, arcs,
    UUIDs and group membership included; :func:`_restore_lock_states` puts the lock
    flags back afterwards.
    """
    nets = set(nets)
    locked: List[Tuple[Any, bool]] = []
    for t in board.GetTracks():
        if t.GetNetname() in nets:
            locked.append((t, bool(t.IsLocked())))
            t.SetLocked(True)
    return locked


def _restore_lock_states(locked: Iterable[Tuple[Any, bool]]) -> int:
    """Put back the lock flags recorded by _lock_tracks_of_nets; returns how many."""
    n = 0
    for item, was_locked in locked:
        item.SetLocked(was_locked)
        n += 1
    return n


# KiCad names the via padstacks it exports by size: "Via[0-5]_800:400_um" is an 800 um via with a
# 400 um drill. ImportSpecctraSES keeps the padstack's drill, except when it equals the Default
# netclass's via drill: makeVIA (specctra_import.cpp) compares the drill against aViaDrillDefault,
# the Default class's, and stores a match as undefined, which then resolves through the via's net's
# own class. So a 500:300 via on a board whose Default drill is 300 um, on a net whose class asks
# for 800:400, comes back as 0.5 mm with a 0.4 mm drill, a 0.05 mm annular ring (KiCad 10.0.8).
# Only that case changes anything; _restore_via_drills puts back the drill the padstack's name
# gives. If KiCad starts comparing against the net's own class, the restore becomes a no-op.
_VIA_PADSTACK_RE = re.compile(
    r'\(padstack\s+"?(Via\[[^\]]*\]_(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)_um)"?'
)


def _ses_via_drills(ses_text: str) -> Dict[int, Optional[int]]:
    """Diameter -> drill (both nm) from the via padstack names in an SES (or DSN).

    A diameter that two padstacks give different drills maps to None (ambiguous: left alone).
    """
    out: Dict[int, Optional[int]] = {}
    for _name, dia, drill in _VIA_PADSTACK_RE.findall(ses_text or ""):
        d_nm, h_nm = int(round(float(dia) * 1000)), int(round(float(drill) * 1000))
        if d_nm in out and out[d_nm] != h_nm:
            out[d_nm] = None
        else:
            out[d_nm] = h_nm
    return out


def _via_ids(board) -> Optional[set]:
    """UUIDs of the board's vias (taken before an import, to tell imported vias from kept ones).

    None when they cannot be read: the drill restore is then skipped rather than risk touching
    a via the import kept.
    """
    try:
        return {t.m_Uuid.AsString() for t in board.GetTracks() if t.GetClass() == "PCB_VIA"}
    except Exception as e:  # a stub or an unexpected binding: never fail the import over it
        logger.warning(f"Via drill restore skipped: cannot read via ids ({e})")
        return None


def _via_diameter(via, pcbnew_mod) -> int:
    try:
        return int(via.GetWidth(pcbnew_mod.F_Cu))  # KiCad 9+: per-layer padstack
    except TypeError:
        return int(via.GetWidth())


def _restore_via_drills(
    board, ses_text: str, before_ids: Optional[set], pcbnew_mod
) -> Dict[str, Any]:
    """Give every via the import created the drill its padstack's name gives.

    Only vias that were not on the board before the import are touched (kept/locked copper keeps
    its own drill), and only when the padstack name is KiCad's ``Via[..]_<dia>:<drill>_um`` and
    unambiguous for that diameter. Returns a small report for the reply.
    """
    drills = _ses_via_drills(ses_text)
    restored: Dict[str, int] = {}
    if before_ids is None or not drills:
        return {"count": 0, "changes": restored}
    try:
        for t in board.GetTracks():
            if t.GetClass() != "PCB_VIA" or t.m_Uuid.AsString() in before_ids:
                continue
            dia = _via_diameter(t, pcbnew_mod)
            want = drills.get(dia)
            have = int(t.GetDrillValue())
            if want and want != have and want < dia:
                t.SetDrill(want)
                key = f"{dia / 1e6:g}/{have / 1e6:g} -> {dia / 1e6:g}/{want / 1e6:g} mm"
                restored[key] = restored.get(key, 0) + 1
    except Exception as e:  # never fail an import that succeeded
        logger.warning(f"Via drill restore stopped: {e}")
        return {"count": sum(restored.values()), "changes": restored, "error": str(e)}
    return {"count": sum(restored.values()), "changes": restored}


_TRACKS_CLEARED_NOTE = (
    "An SES import that fails after parsing has usually already removed the "
    "board's unlocked tracks, so the board in memory may have lost them; nothing "
    "was saved. Reopen the board from disk before saving or routing again."
)


_DSN_KEEPOUT_RE = re.compile(r'(\(keepout "[^"]*" \(polygon signal 0\s+)([-\d.\s]+?)(\))')
_DSN_LAYER_RE = re.compile(r"\(layer\s+(" + DSN_NAME + r")\s*\(type\s+(\w+)\)")


def _dsn_layer_names(dsn_text: str) -> List[str]:
    """The layers of the DSN's (structure), in order, by the names KiCad wrote (unquoted).

    The DSN uses the board's own layer names (``Top`` for a renamed F.Cu), quoted when
    they need it (``"GND plane"``).
    """
    st = re.search(r"\(structure(?=[\s)])", dsn_text)
    if not st:
        return []
    end = _sexpr_end(dsn_text, st.start())
    block = dsn_text[st.start() : end if end > 0 else len(dsn_text)]
    return [dsn_unquote(m.group(1)) for m in _DSN_LAYER_RE.finditer(block)]


def _board_layer_names(board, names: Iterable[Any]) -> List[str]:
    """Translate layer names (canonical ``F.Cu`` or the board's own) to the board's names.

    The DSN carries the board's names, so a canonical name has to go through the board:
    with F.Cu renamed to ``Top``, ``"F.Cu"`` must restrict ``Top``, not silently nothing.
    Raises ValueError for a name that is not an enabled copper layer of the board.
    """
    import pcbnew

    enabled = [board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()]
    out: List[str] = []
    for name in names:
        lid = board.GetLayerID(str(name))
        board_name = board.GetLayerName(lid) if lid >= 0 and pcbnew.IsCopperLayer(lid) else None
        if board_name is None or board_name not in enabled:
            raise ValueError(
                f"{name!r} is not a copper layer of this board (its copper layers: {enabled})"
            )
        out.append(board_name)
    return out


def _signal_layer_rules(
    dsn_text: str,
    signal_layers: List[str],
    trace_costs: Optional[Dict[str, float]] = None,
    design_name: str = "kicad-mcp",
) -> Tuple[Optional[str], List[str]]:
    """Freerouting rules text that keeps tracks off every copper layer not in ``signal_layers``.

    KiCad exports every copper layer as ``(type signal)``, so Freerouting runs tracks across
    inner plane layers and cuts them into islands (found on a 4-layer board: In2 in 7 pieces,
    26 plane pads open). The rules file's ``autoroute_settings`` carries a ``layer_rule`` per
    restricted layer with ``(active off)``: an inactive layer gets no traces, vias still pass.

    A board-sized ``wire_keepout`` looks equivalent but is not: Freerouting 2.5's fanout
    stage still runs, but ``DrillPage`` excludes the keepout area from its via candidates,
    so no via can be placed anywhere on the board (A/B on the same DSN: 0 vias, 111 unrouted
    with the keepout; fanout 244/304 pins without it). ``(type power)`` keeps vias but
    switches on power-plane validation of the layer.

    ``trace_costs`` (layer -> factor, e.g. {"In1.Cu": 5}) keeps a layer usable but makes
    traces there cost more, for a plane layer that may carry the odd track where nothing
    else fits: that layer's trace costs are written as the factor along its preferred
    direction and twice that against it (Freerouting's own defaults are 1 along and 1 plus
    the board's aspect ratio against, plus 0.2 per signal layer on the outer layers of a
    board with more than two).

    The file holds only what was asked for. Freerouting reads each ``layer_rule`` key on
    its own, and an explicit value replaces the per-layer default it would otherwise
    compute (``RouterSettings.applyBoardSpecificOptimizations``: preferred directions from
    the board's aspect ratio, the outer-layer surcharge); a layer that is neither
    restricted nor costed therefore gets no rule, and there are no top-level cost settings.

    Both lists must use the names the DSN uses (the board's own; see
    :func:`_board_layer_names`). Raises ValueError for a name that is not a layer of the
    DSN, so a typo cannot silently restrict the wrong layers. Returns (rules text,
    restricted layers); (None, []) when nothing would be restricted or costed.
    """
    costs = {str(k): float(v) for k, v in (trace_costs or {}).items()}
    wanted = [str(n) for n in signal_layers or []]
    if not (wanted or costs):
        return None, []
    layers = _dsn_layer_names(dsn_text)
    unknown = [n for n in wanted + list(costs) if n not in layers]
    if unknown:
        raise ValueError(f"not a layer of this board's DSN: {unknown} (DSN layers: {layers})")
    restricted = [name for name in layers if wanted and name not in wanted]
    rules = []
    for name in layers:
        if name in restricted:
            rules.append(f"    (layer_rule {dsn_quote(name)} (active off))\n")
        elif name in costs:
            k = costs[name]
            rules.append(
                f"    (layer_rule {dsn_quote(name)} (preferred_direction_trace_costs {k:g})"
                f" (against_preferred_direction_trace_costs {2 * k:g}))\n"
            )
    if not rules:
        return None, []
    # Freerouting checks the header's name against the DSN file's stem (a mismatch is
    # only logged).
    text = f"(rules PCB {dsn_quote(design_name)}\n  (autoroute_settings\n" + "".join(rules)
    return text + "  )\n)\n", restricted


def _grow_hole_keepouts(dsn_text: str, grow_um: float) -> str:
    """Enlarge circular board-level keepouts (Edge.Cuts holes) by ``grow_um``.

    KiCad exports internal Edge.Cuts circles (mounting holes, cut-outs) as plain
    keepouts, which Freerouting clears by the ordinary track clearance only — so
    routes land well inside the board's copper-to-edge clearance. Non-circular
    keepouts are left untouched.
    """
    if grow_um <= 0:
        return dsn_text

    def _repl(m: "re.Match[str]") -> str:
        nums = [float(v) for v in m.group(2).split()]
        pts = list(zip(nums[0::2], nums[1::2]))
        if len(set(pts)) < 12:  # KiCad polygonises circles finely; rectangles are 4-5 points
            return m.group(0)
        # bbox centre: vertex averages are skewed by uneven arc steps and the closing point
        cx = (min(p[0] for p in pts) + max(p[0] for p in pts)) / 2
        cy = (min(p[1] for p in pts) + max(p[1] for p in pts)) / 2
        radii = [((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 for x, y in pts]
        if min(radii) <= 0 or max(radii) / min(radii) > 1.05:
            return m.group(0)
        r = sum(radii) / len(radii)
        n = len(set(pts))
        # a polygon's edges sit inside its vertices: size it so the apothem clears r + grow
        k = (r + grow_um) / math.cos(math.pi / n) / r
        grown = "  ".join(f"{cx + (x - cx) * k:.1f} {cy + (y - cy) * k:.1f}" for x, y in pts)
        return f"{m.group(1)}{grown}{m.group(3)}"

    return _DSN_KEEPOUT_RE.sub(_repl, dsn_text)


_DSN_BOUNDARY_RE = re.compile(r"(\(boundary\s*\(path pcb 0\s+)([-\d.\s]+?)(\))")


def _inset_convex_ring(
    pts: List[Tuple[float, float]], d: float
) -> Optional[List[Tuple[float, float]]]:
    """Move every edge of a closed convex ring inward by ``d``; None if not convex."""
    ring = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring = ring[:-1]
    n = len(ring)
    if n < 3:
        return None
    area2 = sum(
        ring[i][0] * ring[(i + 1) % n][1] - ring[(i + 1) % n][0] * ring[i][1] for i in range(n)
    )
    if area2 == 0:
        return None
    sign = 1.0 if area2 > 0 else -1.0  # +1: counter-clockwise in the DSN's y-up frame
    lines = []
    for i in range(n):
        (x1, y1), (x2, y2) = ring[i], ring[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        # convex: every turn has the ring's orientation (straight runs are fine)
        x3, y3 = ring[(i + 2) % n]
        if sign * (dx * (y3 - y2) - dy * (x3 - x2)) < -1e-6 * length * length:
            return None
        nx, ny = -dy * sign / length, dx * sign / length  # inward normal
        lines.append((x1 + nx * d, y1 + ny * d, dx, dy))
    out = []
    for i in range(n):
        ax, ay, adx, ady = lines[i - 1]
        bx, by, bdx, bdy = lines[i]
        den = adx * bdy - ady * bdx
        if abs(den) < 1e-9 * math.hypot(adx, ady) * math.hypot(bdx, bdy):
            out.append((bx, by))  # collinear neighbours: the offset start point is the vertex
            continue
        s = ((bx - ax) * bdy - (by - ay) * bdx) / den
        out.append((ax + adx * s, ay + ady * s))
    return out


def _inside_convex_ring(pt: Tuple[float, float], ring: List[Tuple[float, float]]) -> bool:
    """Whether ``pt`` lies inside (or on) a convex ring of either winding."""
    n = len(ring)
    side = 0.0
    for i in range(n):
        (x1, y1), (x2, y2) = ring[i], ring[(i + 1) % n]
        cross = (x2 - x1) * (pt[1] - y1) - (y2 - y1) * (pt[0] - x1)
        if abs(cross) < 1e-6:
            continue
        if side == 0.0:
            side = cross
        elif (cross > 0) != (side > 0):
            return False
    return True


def _inset_board_boundary(
    dsn_text: str,
    inset_um: float,
    keep_inside: Optional[List[Tuple[float, float]]] = None,
) -> str:
    """Shrink a convex outer board boundary by ``inset_um``.

    Freerouting clears the outline by the ordinary track clearance only, so
    autorouted tracks along the board edge break the copper-to-edge clearance
    (0.5 mm by default). Insetting the boundary by the difference keeps them out.
    Concave outlines are left unchanged.

    ``keep_inside`` lists points (DSN coordinates: um, y up) that must stay inside
    the boundary, the corners of every pad. When a pad sits in the band the inset
    would cut off (card-edge fingers, castellated holes, a part placed at the
    edge) the boundary is left as is: Freerouting 2.5 still reaches such a pad,
    but squeezes its exit tracks and vias closer to the edge than the uninset
    boundary does.
    """
    if inset_um <= 0:
        return dsn_text

    def _repl(m: "re.Match[str]") -> str:
        nums = [float(v) for v in m.group(2).split()]
        pts = list(zip(nums[0::2], nums[1::2]))
        inset = _inset_convex_ring(pts, inset_um)
        if inset is None:
            logger.info("Board outline is not convex; edge clearance left to the DRC")
            return m.group(0)
        if keep_inside and not all(_inside_convex_ring(p, inset) for p in keep_inside):
            logger.info("Pads sit within the copper-to-edge band; outline left to the DRC")
            return m.group(0)
        inset.append(inset[0])
        body = "  ".join(f"{x:.1f} {y:.1f}" for x, y in inset)
        return f"{m.group(1)}{body}{m.group(3)}"

    return _DSN_BOUNDARY_RE.sub(_repl, dsn_text, count=1)


def _find_docker() -> Optional[str]:
    """Find docker executable on the system."""
    return shutil.which("docker") or shutil.which("podman")


def _docker_available() -> bool:
    """Check if Docker/Podman is available and running."""
    docker = _find_docker()
    if not docker:
        return False
    try:
        proc = subprocess.run(
            [docker, "info"],
            capture_output=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
        return proc.returncode == 0
    except Exception:
        return False


def _java_version_ok(java_exe: str, required: int = DEFAULT_REQUIRED_JAVA) -> bool:
    """Check if local Java is version ``required``+."""
    try:
        proc = subprocess.run(
            [java_exe, "-version"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
        output = proc.stderr or proc.stdout
        # Parse version like: openjdk version "17.0.18"
        for line in output.split("\n"):
            if "version" in line:
                ver = line.split('"')[1] if '"' in line else ""
                major = int(ver.split(".")[0])
                _JAVA_MAJOR_CACHE[java_exe] = major
                return major >= required
    except Exception:
        pass
    return False


# Freerouting reads a KiCad custom-rules file (.kicad_dru) and project file (.kicad_pro, for the
# minimum track width) given in -de since master after 2.5.0 (freerouting #1121, #1130). 2.2.0 to
# 2.5.0 log "Unknown file type in -de argument: <file>" and route on; 2.0.x and 2.1.0 read only
# the argument after -de and skip the rest without a word.
_KICAD_RULE_EXTENSIONS = (".kicad_dru", ".kicad_pro")
_KICAD_RULES_APPLIED_RE = re.compile(r"Using the KiCad (?:design rules of|project) '([^']+)'")
_KICAD_RULES_IGNORED_RE = re.compile(
    r"Unknown file type in -de argument: (\S+?\.kicad_(?:dru|pro))\b"
)
_KICAD_RULES_WARNING_RE = re.compile(r"KiCad design rules: (.+)")
_KICAD_RULES_WARNINGS_SHOWN = 20


def _strip_staged_neck_rules(files: List[str]) -> Tuple[str, List[str]]:
    """Drop the ``mcp_neckdown_*`` rules from a staged ``.kicad_dru`` copy (the one only
    Freerouting reads). Returns (its new text, the rules dropped)."""
    from commands.autoroute_quality import strip_neckdown_rules

    for path in files:
        if not path.endswith(".kicad_dru"):
            continue
        try:
            with open(path, "r", encoding="utf-8", newline="") as fh:
                text, removed = strip_neckdown_rules(fh.read())
            if removed:
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(text)
            return text, removed
        except OSError:
            return "", []
    return "", []


def _stage_kicad_rule_files(board_path: str, staging_dir: str, board_stem: str) -> List[str]:
    """Copy the board's ``.kicad_dru`` and ``.kicad_pro`` beside the staged DSN.

    The DSN is written to a fresh temp directory (#249), so Freerouting's own lookup of a
    ``<board>.kicad_dru`` next to the DSN finds nothing; the copies are also what a Docker
    run can see under /work. Returns the staged paths (only for files that exist).
    """
    staged: List[str] = []
    stem = os.path.splitext(board_path)[0]
    for ext in _KICAD_RULE_EXTENSIONS:
        src = stem + ext
        if os.path.isfile(src):
            dest = os.path.join(staging_dir, board_stem + ext)
            shutil.copy2(src, dest)
            staged.append(dest)
    return staged


def _kicad_rules_report(output: str, files: List[str]) -> Dict[str, Any]:
    """What Freerouting did with the KiCad rule files, read from its log.

    ``applied``: files it reported using. ``ignored``: files it logged as unknown (2.2.0 to
    2.5.0). ``unconfirmed``: files it said nothing about (2.0.x and 2.1.0 skip them silently):
    with no "Using the KiCad ..." line the router did not use them. ``warnings``: the rule
    translations it reported as inexact (creepage applied as its clearance, a condition it
    cannot evaluate applied wherever it may match, a constraint type it does not translate), at
    most 20.
    """
    names = [os.path.basename(f) for f in files]
    out = output or ""
    applied = {os.path.basename(m) for m in _KICAD_RULES_APPLIED_RE.findall(out)}
    ignored = {os.path.basename(m) for m in _KICAD_RULES_IGNORED_RE.findall(out)}
    warnings = list(dict.fromkeys(w.strip() for w in _KICAD_RULES_WARNING_RE.findall(out)))
    report: Dict[str, Any] = {
        "files": names,
        "applied": [n for n in names if n in applied],
        "ignored": [n for n in names if n in ignored],
        "unconfirmed": [n for n in names if n not in applied and n not in ignored],
        "warningCount": len(warnings),
        "warnings": warnings[:_KICAD_RULES_WARNINGS_SHOWN],
    }
    if report["ignored"] or report["unconfirmed"]:
        report["note"] = (
            "This Freerouting did not report reading the KiCad rule files (support is on its "
            "master after 2.5.0; 2.2.0 to 2.5.0 log them as unknown, 2.0.x and 2.1.0 skip them "
            "silently). It routed with the DSN's net-class clearances only: custom rules in the "
            ".kicad_dru (isolation, per-area clearances) were not applied. Check the result "
            "with KiCad's DRC."
        )
    return report


def _rules_log_line(output: str, files: List[str]) -> Optional[str]:
    """The first log line that names one of the KiCad rule files (by name, or any ``.kicad_dru`` /
    ``.kicad_pro``), so a failed attempt's reply shows what the hint asks the caller to look for.
    Freerouting logs to stdout; a failed attempt otherwise keeps only the start of stderr."""
    names = [os.path.basename(f) for f in files] + [".kicad_dru", ".kicad_pro"]
    for line in (output or "").splitlines():
        if any(n in line for n in names):
            return line.strip()[:300]
    return None


def _kicad_rules_hint(files: List[str]) -> str:
    """The hint added to a failed run when KiCad rule files were passed: a master jar stops
    when a ``.kicad_dru`` given to it cannot be read, rather than route a board that would fail
    the KiCad DRC, and with best-of-N every attempt fails the same way."""
    return (
        "The board's KiCad rule files were passed to Freerouting "
        f"({', '.join(os.path.basename(f) for f in files)}). If the log blames one of them, "
        "fix it, or set kicadRules: false to route with the net-class clearances only."
    )


def _hms(seconds: int) -> str:
    """Seconds as HH:MM:SS, the form Freerouting's time settings take."""
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


# Wall-clock time Freerouting needs after its own time budget ends: up to its
# GRACE_PERIOD of 30 s for the router to stop (RoutingJobSchedulerActionThread,
# 2.4.1 and later), writing the session file, plus the JVM start and DSN load
# before the budget begins to count (measured 11-13 s past the budget).
_JOB_TIMEOUT_MARGIN_MIN = 60
_JOB_TIMEOUT_MARGIN_MAX = 120
# Freerouting logs this when a stage ended because the job's time was up.
_TIME_BUDGET_MARKER = "completed with timeout"
# Freerouting does not refuse a router setting it cannot apply: it logs one of
# these and keeps routing (master 842ad835, 2.5.0 CliSettings.applyRouterSetting):
#   WARN   Unknown settings property: router.bogus_setting
#   WARN   Failed to apply CLI router setting: router.bogus_setting: No field found ...
_REJECTED_SETTING_RE = re.compile(
    r"(?:Unknown settings property|Failed to apply CLI router setting): router\.([A-Za-z0-9_.]+)"
)


def _rejected_router_settings(output: str, router_args: Optional[List[str]]) -> List[str]:
    """The routerSettings keys Freerouting reported it could not apply, in the order passed.

    Only keys this call passed are reported (``--router.<key>=...`` in ``router_args``), so a
    warning about one of autoroute's own options cannot show up as the caller's mistake.
    """
    passed = []
    for arg in router_args or []:
        key = arg.split("=", 1)[0][len("--router.") :]
        if key and key not in passed:
            passed.append(key)
    named = set(_REJECTED_SETTING_RE.findall(output or ""))
    return [k for k in passed if k in named]


def _router_time_budget(timeout: Any, requested: Any) -> Optional[int]:
    """The time, in seconds, Freerouting is given to route (``--router.job_timeout``).

    ``timeout`` is how long the caller waits for the process. When that wait
    ends, the process is killed and nothing it routed is kept, because
    Freerouting writes the session file only at the end. So the router is told
    to stop earlier by itself: by default at ``timeout`` minus a margin of a
    tenth of it (at least 60 s, at most 120 s). No default budget is passed
    when it would be shorter than the margin itself (a ``timeout`` under
    120 s): it would cut off runs that finish within the wait, and be too
    short to give a useful partial result.

    ``requested`` is the caller's ``jobTimeout``: a number of seconds to use
    instead (capped below ``timeout`` by the same margin), or 0 to pass no
    time budget at all. Returns None when no budget is to be passed.
    """
    try:
        wait = float(timeout)
    except (TypeError, ValueError):
        return None
    if requested is not None:
        try:
            asked = float(requested)
        except (TypeError, ValueError):
            asked = -1.0
        if asked == 0:
            return None
    else:
        asked = -1.0
    margin = min(_JOB_TIMEOUT_MARGIN_MAX, max(_JOB_TIMEOUT_MARGIN_MIN, wait * 0.1))
    ceiling = wait - margin
    if asked > 0:
        budget = min(asked, ceiling)
    elif ceiling >= margin:
        budget = ceiling
    else:
        return None
    return int(budget) if budget >= 1 else None


# A Freerouting setting key: lower-case words joined by dots, as in its docs/settings.md
# ("autorouter.priority_net_classes"). Nothing else, so a key cannot smuggle in another option.
# Used with fullmatch: "$" would also accept a key ending in a newline.
_ROUTER_SETTING_KEY = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*")
# Settings autoroute sets itself; a caller's value would silently fight it.
_ROUTER_SETTINGS_OWNED = {
    "job_timeout": "jobTimeout",
    "max_passes": "maxPasses",
    "autorouter.max_passes": "maxPasses",
}
# The thread count, in each spelling Freerouting master reads (docs/settings.md: the global
# ceiling, and the autorouter and optimizer stages). With attempts > 1 autoroute forces -mt 1:
# the attempts are compared, and the multi-threaded optimiser is the one known to leave
# clearance violations, so a caller's value must not undo it.
_ROUTER_THREAD_SETTINGS = ("max_threads", "autorouter.max_threads", "optimizer.max_threads")


def _router_setting_args(settings: Any, single_thread: bool = False) -> List[str]:
    """``routerSettings`` as Freerouting command-line options.

    ``{"autorouter.priority_net_classes": ["DIFF", "ANALOG"], "autorouter.plane_as_priority": True}``
    becomes ``--router.autorouter.priority_net_classes=DIFF,ANALOG`` and
    ``--router.autorouter.plane_as_priority=true``. Keys are the names in Freerouting's
    docs/settings.md under ``router``. Raises ValueError for anything that is not a plain
    setting: a key of another shape, a value that is not a string, number, boolean or a list
    of those, or a setting that autoroute has a parameter of its own for. With
    ``single_thread`` (best-of-N attempts) the thread count is refused too.
    """
    if settings is None:
        return []
    if not isinstance(settings, dict):
        raise ValueError("routerSettings must be an object of setting name to value")
    args: List[str] = []
    for key, value in settings.items():
        if not isinstance(key, str) or not _ROUTER_SETTING_KEY.fullmatch(key):
            raise ValueError(
                f"routerSettings key {key!r} is not a Freerouting setting name "
                "(lower-case words joined by dots, e.g. autorouter.priority_net_classes)"
            )
        if key in _ROUTER_SETTINGS_OWNED:
            raise ValueError(
                f"routerSettings key {key!r}: use autoroute's {_ROUTER_SETTINGS_OWNED[key]} parameter"
            )
        if single_thread and key in _ROUTER_THREAD_SETTINGS:
            raise ValueError(
                f"routerSettings key {key!r}: with attempts above 1 autoroute runs Freerouting "
                "single-threaded (-mt 1) so the attempts are comparable; leave the thread count "
                "out, or use attempts: 1"
            )
        items = value if isinstance(value, (list, tuple)) else [value]
        if not items:
            raise ValueError(f"routerSettings {key!r}: empty list")
        parts = []
        for item in items:
            if isinstance(item, bool):
                parts.append("true" if item else "false")
            elif isinstance(item, (int, float)):
                parts.append(str(item))
            elif isinstance(item, str) and item and "\n" not in item:
                parts.append(item)
            else:
                raise ValueError(
                    f"routerSettings {key!r}: value {item!r} is not a string, number or boolean"
                )
        args.append(f"--router.{key}={','.join(parts)}")
    return args


def _no_budget_reason(timeout: Any, requested: Any) -> str:
    """Why no time budget was passed, for the message when the wait runs out."""
    try:
        asked = float(requested) if requested is not None else None
    except (TypeError, ValueError):
        asked = None
    if asked == 0:
        return "No time budget was passed to it (jobTimeout: 0)."
    if asked is not None and asked > 0:
        return (
            f"The jobTimeout of {requested}s was not passed: a timeout of {timeout}s is too "
            f"short to leave room for a budget (Freerouting needs at least "
            f"{_JOB_TIMEOUT_MARGIN_MIN}s after its budget ends to stop and write its result)."
        )
    return (
        f"No time budget was passed to it: a timeout under {2 * _JOB_TIMEOUT_MARGIN_MIN}s "
        "leaves no room for a useful one. A longer timeout gets a time budget, and with it "
        "a partial result."
    )


def _java_major_version(java_exe: str) -> int:
    """Major version of a Java runtime, as ``_java_version_ok`` read it when ``_find_java`` chose
    it (0 if unknown: then only version-independent JVM options are used)."""
    return _JAVA_MAJOR_CACHE.get(java_exe, 0)


_JAVA_MAJOR_CACHE: Dict[str, int] = {}


def extra_router_args(params: Dict[str, Any], board_path: Optional[str]) -> List[str]:
    """Router options derived from MCP-level parameters and project settings.

    - ``stopWhenUnroutedStallsFor: N``: stop the routing stage after N passes without a better
      score (``autorouter.stagnation_pass_limit``); the best board seen is kept.
    - neck-down: when the project's ``<project>.kicad_mcp.json`` gives net classes a ``neckDown``
      width (set with create_netclass), Freerouting may narrow tracks to the smallest such width
      near pads that the class width cannot reach (``neck_width_um``) instead of skipping them.
    Keys the caller sets in ``routerSettings`` are not overridden.
    """
    given = set()
    for key in params.get("routerSettings") or {}:
        # "autorouter.x" contains "router." too: strip only a leading "router."
        given.add(str(key)[7:] if str(key).startswith("router.") else str(key))
    args: List[str] = []
    stall = params.get("stopWhenUnroutedStallsFor")
    if stall not in (None, "", 0) and "autorouter.stagnation_pass_limit" not in given:
        args.append(f"--router.autorouter.stagnation_pass_limit={int(stall)}")
    if board_path and "neck_width_um" not in given:
        try:
            from utils.mcp_project_settings import neck_down

            widths = [
                float(v.get("width"))
                for v in neck_down(board_path).values()
                if isinstance(v, dict) and v.get("width")
            ]
        except Exception:
            widths = []
        if widths:
            args.append(f"--router.neck_width_um={min(widths) * 1000:.0f}")
    return args


def quality_router_args(
    params: Dict[str, Any], board_path: Optional[str], jar_path: str
) -> Tuple[List[str], Dict[str, Any], List[str]]:
    """The routing-quality defaults autoroute passes the fast build (spec 2.1, 2.3).

    ``autorouter.start_necked=false``, ``autorouter.via_in_pad=false`` /
    ``via_touching_pad=false`` and, from 2.6.1-fast.2, ``neck_width_by_class`` (each class its
    own neck width; see ``commands.autoroute_quality``). The caller's ``routerSettings`` keys
    win. Returns (options, ``{setting: value}`` for the reply, notes).
    """
    from commands import autoroute_quality as aq

    version = freerouting_install.jar_version(jar_path)
    given = list((params.get("routerSettings") or {}).keys())
    notes: List[str] = []
    neck: Dict[str, int] = {}
    if board_path:
        try:
            from utils.mcp_project_settings import neck_down

            settings = load_project_net_classes(os.path.splitext(board_path)[0] + ".kicad_pro")
            min_track = None
            if settings is not None:
                try:
                    with open(
                        os.path.splitext(board_path)[0] + ".kicad_pro", "r", encoding="utf-8"
                    ) as fh:
                        rules = json.load(fh).get("board", {}).get("design_settings", {})
                    min_track = (rules.get("rules") or {}).get("min_track_width")
                except (OSError, ValueError):
                    min_track = None
                neck = aq.neck_widths_by_class(
                    settings.get("classes") or [], neck_down(board_path), min_track
                )
        except Exception as exc:  # a default must never stop the run
            notes.append(f"per-class neck widths not computed: {exc}")
    args, applied = aq.router_defaults(version, given, neck)
    level = aq.fast_level(version)
    if level and level < 2 and neck and "neck_width_by_class" not in given:
        notes.append(
            f"Freerouting {version} has no per-class neck width (neck_width_by_class needs "
            "2.6.1-fast.2): necking uses one width for every class"
        )
    if not level:
        notes.append(
            f"Freerouting {version or '(unknown version)'} is not the fast build: the routing "
            "quality defaults (start_necked off, no vias in SMD pads, per-class neck width) "
            "were not passed"
        )
    return args, applied, notes


def nets_in_region(board: Any, polygon_mm: List[Tuple[float, float]], partial: bool) -> List[str]:
    """Nets with at least two pads, all of them (``partial``: at least two) inside the polygon."""
    from commands.autoroute_pipeline import point_in_polygon

    inside: Dict[str, int] = {}
    total: Dict[str, int] = {}
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            name = pad.GetNetname()
            if not name:
                continue
            pos = pad.GetPosition()
            total[name] = total.get(name, 0) + 1
            if point_in_polygon(pos.x / 1e6, pos.y / 1e6, polygon_mm):
                inside[name] = inside.get(name, 0) + 1
    return sorted(n for n, k in inside.items() if k >= 2 and (partial or k == total.get(n, 0)))


def freerouting_violation_summary(result_json: str, limit: int = 10) -> Optional[Dict[str, Any]]:
    """The clearance violations Freerouting reports in ``--router.result_json`` (fast build), in
    KiCad coordinates: counts per category plus the most severe ``limit``. None when the file is
    missing or has no list (older builds)."""
    try:
        with open(result_json, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    items = data.get("clearance_violation_list")
    if not isinstance(items, list):
        return None
    by_category: Dict[str, int] = {}
    for v in items:
        by_category[v.get("category", "?")] = by_category.get(v.get("category", "?"), 0) + 1
    listed = []
    for v in items[:limit]:
        listed.append(
            {
                "category": v.get("category"),
                "layer": v.get("layer"),
                # The DSN frame has y up; KiCad's has y down.
                "x": round(float(v.get("x_mm", 0.0)), 3),
                "y": round(-float(v.get("y_mm", 0.0)), 3),
                "clearanceMm": round(float(v.get("actual_clearance_mm", 0.0)), 3),
                "requiredMm": round(float(v.get("expected_clearance_mm", 0.0)), 3),
                "between": [v.get("first"), v.get("second")],
            }
        )
    stats = (data.get("board_statistics") or {}).get("clearance_violations") or {}
    return {
        "total": stats.get("total_count", len(items)),
        "listed": len(items),
        "listedByCategory": by_category,
        "mostSevere": listed,
        "note": (
            "FIXED_ROUTE / PIN_TO_PIN / PIN_TO_OUTLINE_OR_KEEPOUT involve only items Freerouting "
            "may not move (pre-existing locked copper, pads, keepouts); POTENTIALLY_FIXABLE ones "
            "involve copper it routed."
        ),
    }


def freerouting_run_env(run_dir: str, name: str = "fr-userdata") -> Dict[str, str]:
    """Environment for one Freerouting process: its own user-data directory.

    Freerouting rewrites ``<user data>/freerouting.json`` on every start and later runs read it
    back (one best-of-N run's ``-mt 1`` used to leak into every later run), and parallel runs race
    on that file. A directory per run under the staging directory avoids both.
    """
    env = dict(os.environ)
    env["FREEROUTING__USER_DATA_PATH"] = os.path.join(run_dir, name)
    return env


def _build_freerouting_cmd(
    jar_path: str,
    dsn_path: str,
    ses_path: str,
    passes: int,
    use_docker: bool,
    single_thread: bool = False,
    rules_path: Optional[str] = None,
    design_files: Optional[List[str]] = None,
    job_timeout: Optional[int] = None,
    router_args: Optional[List[str]] = None,
    stop_file: Optional[str] = None,
    result_json: Optional[str] = None,
    user_data_dir: Optional[str] = None,
    threads: Optional[int] = None,
) -> List[str]:
    """Build the command to run Freerouting.

    ``design_files`` go into ``-de`` after the DSN (the board's ``.kicad_dru`` and
    ``.kicad_pro``, staged beside it). Freerouting tells the files apart by extension.

    ``job_timeout`` (seconds) is passed as ``--router.job_timeout=HH:MM:SS``:
    Freerouting then stops routing by itself when the time is up and still
    writes the session file with what it has routed.

    Freerouting 2.6+ gets the long-form options (``--router.autorouter.max_passes``,
    ``--router.max_threads``), analytics and the API server turned off; older builds the short
    flags (``-mp``, ``-mt``). With the fast build (``-fast`` in its version) the optimizer gives the
    same result on any thread count, so ``single_thread`` is ignored;
    ``stop_file`` (stop like a timeout, keep the best result) and ``result_json`` (statistics and
    the clearance violation list) are passed. Direct Java runs get ParallelGC, compact object
    headers and the AOT cache (JDK 25+, see ``utils.freerouting_install.jvm_options``).

    ``single_thread`` forces one thread on builds other than the fast one: their multi-threaded
    optimiser could produce clearance violations, and best-of-N scores need a valid board.

    ``threads``: the thread count of this run (best-of-N: the thread budget shared out between
    the attempts running side by side); default :func:`optimizer_thread_count`. A thread count
    the caller names in ``router_args`` wins.

    ``user_data_dir``: in Docker the per-run user-data directory must be passed into the
    container (direct runs set ``FREEROUTING__USER_DATA_PATH`` in the process environment, see
    :func:`freerouting_run_env`).
    """
    version = freerouting_install.jar_version(jar_path)
    long_options = freerouting_install.supports_long_options(version)
    fast = freerouting_install.is_fast_build(version)
    if fast:
        single_thread = False
    names_threads = any("max_threads" in a.split("=", 1)[0] for a in (router_args or []))
    if long_options:
        extra = [
            f"--router.autorouter.max_passes={passes}",
            "--api_server.enabled=false",
            "--usage_and_diagnostic_data.disable_analytics=true",
        ]
        if single_thread:
            extra += ["--router.max_threads=1", "--router.optimizer.max_threads=1"]
        elif not names_threads:
            # Name the count every time: Freerouting otherwise reads the last run's value back
            # from its user settings file.
            n = threads or optimizer_thread_count()
            extra += [f"--router.max_threads={n}", f"--router.optimizer.max_threads={n}"]
    else:
        extra = ["-mp", str(passes)]
        if single_thread:
            extra += ["-mt", "1"]
        elif not names_threads:
            n = threads or optimizer_thread_count()
            extra += ["-mt", str(n), f"--router.optimizer.max_threads={n}"]
    if rules_path:
        extra += ["-dr", rules_path]
    if job_timeout:
        extra.append(f"--router.job_timeout={_hms(job_timeout)}")
    if fast and result_json:
        extra.append(f"--router.result_json={result_json}")
    extra += list(router_args or [])
    required_java = _jar_required_java(jar_path)
    if use_docker:
        docker_exe = _find_docker()
        if docker_exe is None:
            raise RuntimeError("Docker/Podman executable not found")
        board_dir = os.path.dirname(dsn_path)
        dsn_name = os.path.basename(dsn_path)
        ses_name = os.path.basename(ses_path)
        jar_name = os.path.basename(jar_path)

        def in_container(path: str) -> str:
            return f"/work/{os.path.relpath(path, board_dir).replace(os.sep, '/')}"

        if rules_path:
            extra = [a if a != rules_path else in_container(rules_path) for a in extra]
        if fast and result_json:
            extra = [
                (
                    a
                    if a != f"--router.result_json={result_json}"
                    else f"--router.result_json={in_container(result_json)}"
                )
                for a in extra
            ]
        work_design = [in_container(f) for f in design_files or []]
        jvm = ["-XX:+UseParallelGC"]
        if fast and stop_file:
            jvm.append(f"-Dfreerouting.stop_file={in_container(stop_file)}")
        env_args: List[str] = []
        if user_data_dir:
            env_args = ["-e", f"FREEROUTING__USER_DATA_PATH={in_container(user_data_dir)}"]
        return [
            docker_exe,
            "run",
            "--rm",
            *env_args,
            "-v",
            f"{jar_path}:/app/{jar_name}:ro",
            "-v",
            f"{board_dir}:/work",
            _docker_image(required_java),
            "java",
            *jvm,
            "-jar",
            f"/app/{jar_name}",
            "-de",
            f"/work/{dsn_name}",
            *work_design,
            "-do",
            f"/work/{ses_name}",
            "--gui.enabled=false",
            *extra,
        ]
    java_exe = _find_java(required_java)
    if java_exe is None:
        raise RuntimeError("Java executable not found")
    jvm = freerouting_install.jvm_options(_java_major_version(java_exe), jar_path)
    if fast and stop_file:
        jvm.append(f"-Dfreerouting.stop_file={stop_file}")
    return [
        java_exe,
        *jvm,
        "-jar",
        jar_path,
        "-de",
        dsn_path,
        *(design_files or []),
        "-do",
        ses_path,
        "--gui.enabled=false",
        *extra,
    ]


# ---------------------------------------------------------------------------
# Best-of-N scoring helpers (ported from morningfire-pcb-automation)
# ---------------------------------------------------------------------------
#
# Approach lifted from
#   https://github.com/NiNjA-CodE/morningfire-pcb-automation
#   scripts/routing/freeroute_runner.py::score_ses
#
# Single-shot Freerouting on dense boards routinely leaves 1–7 nets
# unrouted. Re-running with varied --max-passes values surfaces a better
# solution most of the time; the scoring function below picks the best
# SES across attempts.
# ---------------------------------------------------------------------------

_SES_NET_RE = re.compile(r"\(net\s+(\S+)\s*\n\s*\(wire")


def _describe_exit(code: Any) -> str:
    """Human-readable suffix for a Freerouting exit code (#249).

    A user cancelling the run (or an OOM killer, or a console close) surfaces
    as a raw process exit code -- on Windows a force-killed JVM reports
    4294967295 (0xFFFFFFFF), which reads like a Java failure rather than
    "someone stopped it". Decode the known shapes so the error message says
    what actually happened; return "" when the code carries no extra meaning.
    """
    if not isinstance(code, int):
        return ""
    # Windows NTSTATUS-shaped codes and POSIX negative-signal codes cannot
    # collide (POSIX exit codes are 0..255 or small negatives), so decode
    # both unconditionally rather than gating on os.name -- that also lets
    # the Linux CI exercise the Windows decodings.
    known_nt = {
        0xFFFFFFFF: "process was terminated externally (force-kill)",
        0xC000013A: "process was interrupted (Ctrl+C or console closed)",
        0xC0000005: "JVM crashed with an access violation",
    }
    desc = known_nt.get(code & 0xFFFFFFFF)
    if desc:
        return f" -- {desc}"
    if code < 0:
        import signal

        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = str(-code)
        return f" -- process was killed by signal {name}"
    return ""


def _trim_shared_freerouting_log(max_bytes: int = 5 * 1024 * 1024) -> None:
    """Best-effort cap on Freerouting's own shared DEBUG log (#249).

    Freerouting 2.x writes an unbounded DEBUG log to a fixed path shared by
    every run (observed growing to 9+ MB in three runs). We cannot pass it a
    log level across all bundled JAR versions, so truncate the file when it
    exceeds the cap after a run. Failures (file locked, absent) are ignored.
    """
    try:
        log_path = Path(tempfile.gettempdir()) / "freerouting" / "freerouting.log"
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            with open(log_path, "w", encoding="utf-8", newline=""):
                pass
    except OSError:
        pass


def _score_ses(ses_text: str, target_nets: Iterable[str]) -> Dict[str, Any]:
    """Score a Specctra SES file by routing completeness.

    Score = (nets_routed * 1000) + segments + 50000_if_all_targets_routed

    The ``nets_routed * 1000`` term dominates segment count so an attempt
    that routes one more net always beats an attempt with marginally more
    segments. The target-net bonus is huge so any attempt that routes all
    critical nets wins, regardless of segment count.

    Returns: ``{"score": int, "nets": int, "segments": int, "vias": int,
                "targets_found": [...], "targets_missing": [...]}``
    """
    nets = set(_SES_NET_RE.findall(ses_text))
    # Strip wrapping quotes if Freerouting emits them.
    clean_nets = {n.strip('"') for n in nets}
    segments = len(re.findall(r"\(wire", ses_text))
    vias = len(re.findall(r"\(via ", ses_text))

    targets = set(target_nets) if target_nets else set()
    found = sorted(targets & clean_nets)
    missing = sorted(targets - clean_nets)

    score = len(clean_nets) * 1000 + segments
    if targets and not missing:
        score += 50_000

    return {
        "score": score,
        "nets": len(clean_nets),
        "segments": segments,
        "vias": vias,
        "targets_found": found,
        "targets_missing": missing,
    }


# SES net-name tokens are written as ``(net "NAME" ...`` (quoted), the same form
# the DSN carries; capture the three parts so only the quoted name is rewritten
# and surrounding whitespace is preserved.
_SES_NET_TOKEN_RE = re.compile(r'(\(net\s+")([^"]*)(")')


def _reconcile_ses_net_names(
    ses_text: str, board_net_names: Iterable[str]
) -> Tuple[str, List[str]]:
    """Re-add a leading ``/`` to SES net names that lost it on the DSN round-trip.

    KiCad's global-label nets are named with a leading ``/`` (e.g. ``/GND``). A
    Specctra DSN round-trip through Freerouting can drop that prefix, so
    ``ImportSpecctraSES`` fails the exact-string net lookup and creates a *new*
    slashless net, leaving the original unconnected (issue #246).

    For each ``(net "NAME" ...`` token, if ``NAME`` is not itself a board net but
    ``/NAME`` is, rewrite it to ``/NAME``. Names that already match a board net
    (slashed or not) are left untouched, so this is idempotent and only touches
    genuinely-orphaned names. Returns ``(rewritten_text, remapped_names)``.
    """
    board = set(board_net_names)

    remapped: List[str] = []

    def _repl(match: "re.Match[str]") -> str:
        name = match.group(2)
        if name and name not in board and ("/" + name) in board:
            remapped.append(name)
            return f"{match.group(1)}/{name}{match.group(3)}"
        return match.group(0)

    return _SES_NET_TOKEN_RE.sub(_repl, ses_text), remapped


def _dsn_failure_diagnostics(board: Any, output_path: str) -> List[str]:
    """Likely reasons for a silent ``ExportSpecctraDSN`` failure.

    KiCad catches the exporter's exception and returns ``False``, so the
    reason is lost; these are the causes that can be checked from Python.
    Verified on KiCad 10.0.8: a missing directory or a file name with a
    character Windows forbids (``<>:"|?*``) makes the export return False.
    """
    hints: List[str] = []
    out_dir = os.path.dirname(os.path.abspath(output_path))
    name = os.path.basename(output_path)
    bad_chars = sorted(set(c for c in name if c in '<>:"|?*' or ord(c) < 32))
    if os.name == "nt" and bad_chars:
        hints.append(f"output file name contains characters Windows does not allow: {bad_chars}")
    elif not os.path.isdir(out_dir):
        hints.append(f"output directory does not exist: {out_dir}")
    elif not os.access(out_dir, os.W_OK):
        hints.append(f"output directory is not writable: {out_dir}")
    elif os.path.exists(output_path):
        try:
            with open(output_path, "a", encoding="utf-8", newline=""):
                pass
        except OSError as exc:
            hints.append(f"output file is locked or read-only ({exc})")
    try:
        refs: Dict[str, int] = {}
        for fp in board.GetFootprints():
            ref = fp.GetReference()
            refs[ref] = refs.get(ref, 0) + 1
        if refs.get("", 0):
            hints.append(f"{refs['']} footprint(s) have an empty reference")
        dups = sorted(r for r, n in refs.items() if r and n > 1)
        if dups:
            hints.append("duplicate references: " + ", ".join(dups[:20]))
    except Exception:
        pass
    return hints


def _missing_keepout_lines(board) -> List[str]:
    """The rule-area outlines KiCad's Specctra export leaves out, as DSN keepout lines.

    ExportSpecctraDSN writes only the first outline of a rule area. A keepout area drawn
    as several polygons (or one built from a union of halos) silently routes as if only
    its first piece existed. Each further outline is written in the same form KiCad
    writes the first: (keepout|wire_keepout|via_keepout "" (polygon LAYER 0 x y ...)),
    in micrometres with y negated. Holes are not exported (KiCad drops them too), which
    errs on the side of keeping copper out.
    """
    lines: List[str] = []
    for z in board.Zones():
        if not z.GetIsRuleArea():
            continue
        tracks, vias = z.GetDoNotAllowTracks(), z.GetDoNotAllowVias()
        if not (tracks or vias):
            continue
        kind = "keepout" if tracks and vias else ("wire_keepout" if tracks else "via_keepout")
        outline = z.Outline()
        if outline.OutlineCount() < 2:
            continue
        for layer in z.GetLayerSet().CuStack():
            name = dsn_quote(board.GetLayerName(layer))
            for i in range(1, outline.OutlineCount()):
                chain = outline.COutline(i)
                pts = " ".join(
                    f"{chain.CPoint(k).x / 1000:g} {-chain.CPoint(k).y / 1000:g}"
                    for k in range(chain.PointCount())
                )
                lines.append(f'    ({kind} "" (polygon {name} 0 {pts}))')
    return lines


def _append_to_structure(dsn_text: str, lines: Iterable[str]) -> str:
    """Insert ``lines`` (without line endings) at the end of the DSN's (structure) block.

    The block's end is found by parsing, not by its indentation, and the file's own line
    ending is used, so the text is otherwise left exactly as KiCad wrote it.
    """
    lines = list(lines)
    m = re.search(r"\(structure(?=[\s)])", dsn_text)
    if not lines or not m:
        return dsn_text
    end = _sexpr_end(dsn_text, m.start())
    if end < 0:
        return dsn_text
    nl = "\r\n" if "\r\n" in dsn_text else "\n"
    close = end - 1  # the ")" that closes (structure
    line_start = dsn_text.rfind("\n", 0, close) + 1
    block = nl.join(lines) + nl
    if dsn_text[line_start:close].strip():
        # the closing paren shares a line with content: start a new line for the block
        return dsn_text[:close] + nl + block + dsn_text[close:]
    return dsn_text[:line_start] + block + dsn_text[line_start:]


def _append_missing_keepouts(board, dsn_path) -> int:
    """Add the rule-area outlines the DSN export left out to the file; returns how many."""
    lines = _missing_keepout_lines(board)
    if not lines:
        return 0
    # newline="" keeps the file's line endings as KiCad wrote them (no CRLF on Windows).
    with open(dsn_path, "r", encoding="utf-8", newline="") as fh:
        text = fh.read()
    patched = _append_to_structure(text, lines)
    if patched == text:
        return 0
    with open(dsn_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(patched)
    return len(lines)


class FreeroutingCommands:
    """Handles Freerouting autoroute operations."""

    def __init__(
        self,
        board: Any = None,
        on_board_saved: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.board = board
        # Nets left out of the last autoroute's DSN (routeNets / excludeNets), or None.
        self._nets_left_out: Optional[List[str]] = None
        # Told the path after each successful save of self.board, so the
        # interface can record the file's new signature. Without that, its
        # next auto-save takes this save for an external change and refuses.
        self.on_board_saved = on_board_saved

    def _save_board(self, board_path: str, after: str) -> None:
        """Save self.board to board_path; report a successful save."""
        # On a case-insensitive file system (Windows, macOS) a boardPath in another letter case
        # names the same file, but KiCad's save would rename the board and its .kicad_pro to
        # that case. Save under the name the file already has.
        board_path = on_disk_name(board_path)
        try:
            with preserve_project_settings(board_path):
                self.board.Save(board_path)
        except Exception as e:
            logger.warning(f"Board save after {after} failed: {e}")
            return
        on_board_saved = getattr(self, "on_board_saved", None)
        if on_board_saved is not None:
            on_board_saved(board_path)

    def _apply_project_net_classes(
        self, board_path: Optional[str], board: Any = None
    ) -> Dict[str, Any]:
        """Push the project's net classes into the loaded board before DSN
        export (#302).

        Net-class definitions live in ``.kicad_pro``, which the headless
        ``LoadBoard()`` path never reads, so without this every net is
        exported under ``kicad_default`` at Default width — a power net
        reaches Freerouting at signal width with no warning. Applying the
        classes to the board's NET_SETTINGS makes ``ExportSpecctraDSN``
        natively emit per-class rules and via padstacks.

        Best-effort: never raises. The returned report goes into the tool
        response so a dropped class is loud, not silent.
        """
        pro_path = os.path.splitext(board_path)[0] + ".kicad_pro" if board_path else ""
        try:
            settings = load_project_net_classes(pro_path)
        except ValueError as exc:
            return {
                "applied": [],
                "warning": f"{exc}; DSN exported with Default-class rules only",
            }
        if settings is None:
            return {
                "applied": [],
                "warning": (
                    "no .kicad_pro found next to the board; net-class rules are "
                    "unknown, so every net is exported at Default width/clearance"
                ),
            }
        custom = [c["name"] for c in settings["classes"] if c.get("name") != "Default"]
        try:
            report = apply_net_classes_to_board(
                board if board is not None else self.board, settings
            )
        except Exception as exc:
            detail = (
                f"project defines net classes {custom} but they could not be "
                f"applied ({exc}); DSN exported with Default-class rules only"
                if custom
                else f"could not apply project net settings ({exc})"
            )
            return {"applied": [], "warning": detail}
        report["projectFile"] = pro_path
        if report["applied"]:
            logger.info(f"Applied project net classes to board: {report['applied']}")
        return report

    def _export_dsn_robust(self, output_path: str, board_path: Optional[str]) -> Dict[str, Any]:
        """Export a DSN, falling back to a fresh disk load of the saved board (#5l).

        ``ExportSpecctraDSN`` swallows the exporter's exception and returns
        ``False``. The in-memory board is tried first (project net classes
        already applied by the caller). On failure, a path problem is reported
        straight away; otherwise the saved ``.kicad_pcb`` is loaded fresh,
        given the project classes, and exported.

        On success the rule-area outlines KiCad's exporter leaves out are
        appended (``_append_missing_keepouts``), so every caller -- autoroute,
        export_dsn, the orchestrated pipeline -- sends Freerouting the same
        keepouts.

        Returns ``{"ok": True, "source": "memory"|"disk", "warnings": [...],
        "keepoutsAdded": int}`` or ``{"ok": False, "errorDetails": str}``.
        """
        import pcbnew

        attempts: List[str] = []

        def _try(board: Any, label: str) -> bool:
            try:
                result = pcbnew.ExportSpecctraDSN(board, output_path)
            except Exception as exc:
                attempts.append(f"{label}: {exc}")
                return False
            if _api_ok(result) and os.path.isfile(output_path):
                return True
            if _api_ok(result):
                attempts.append(f"{label}: exporter reported success but wrote no file")
            else:
                attempts.append(f"{label}: ExportSpecctraDSN returned: {result}")
            return False

        def _keepouts(board: Any) -> int:
            try:
                added = _append_missing_keepouts(board, output_path)
            except Exception as exc:  # never fail an export over the patch-up
                logger.warning(f"Could not append missing keepout outlines: {exc}")
                return 0
            if added:
                logger.info(f"Added {added} rule-area outline(s) the DSN export left out")
            return added

        if _try(self.board, "in-memory board"):
            return {
                "ok": True,
                "source": "memory",
                "warnings": [],
                "keepoutsAdded": _keepouts(self.board),
            }

        hints = _dsn_failure_diagnostics(self.board, output_path)
        output_problem = any(h.startswith("output") for h in hints)
        if output_problem:
            # A path problem fails the same way for any board: report it now.
            return {
                "ok": False,
                "errorDetails": "; ".join(attempts) + ". Likely cause: " + "; ".join(hints),
            }
        can_reload = bool(board_path) and os.path.isfile(str(board_path))
        if can_reload:
            try:
                disk_board = pcbnew.LoadBoard(board_path)
            except Exception as exc:
                disk_board = None
                attempts.append(f"reload of {board_path} failed: {exc}")
            if disk_board is not None:
                self._apply_project_net_classes(board_path, board=disk_board)
                if _try(disk_board, "saved board reloaded from disk"):
                    return {
                        "ok": True,
                        "source": "disk",
                        "keepoutsAdded": _keepouts(disk_board),
                        "warnings": [
                            "The in-memory board could not be exported "
                            f"({attempts[0]}); the DSN was exported from the saved file "
                            f"{board_path} instead. Changes not yet saved are not in it."
                        ],
                    }
        else:
            attempts.append("no saved board file to fall back to")

        detail = "; ".join(attempts)
        if hints:
            detail += ". Likely cause: " + "; ".join(hints)
        else:
            detail += (
                ". KiCad does not report the exporter's reason; check the output path, "
                "run DRC, and check the board outline and footprint references."
            )
        return {"ok": False, "errorDetails": detail}

    def _pad_corners_um(self) -> List[Tuple[float, float]]:
        """Bounding-box corners of every pad, in the DSN frame (um, y negated)."""
        corners: List[Tuple[float, float]] = []
        try:
            for fp in self.board.GetFootprints():
                for pad in fp.Pads():
                    bb = pad.GetBoundingBox()
                    xs = (bb.GetLeft(), bb.GetRight())
                    ys = (bb.GetTop(), bb.GetBottom())
                    if not all(isinstance(v, (int, float)) for v in xs + ys):
                        continue  # test doubles
                    corners.extend((x / 1000.0, -y / 1000.0) for x in xs for y in ys)
        except Exception as e:
            logger.debug(f"pad positions unavailable for the edge-clearance inset: {e}")
        return corners

    def _apply_edge_clearance(self, dsn_path: str) -> None:
        """Apply the board's copper-to-edge clearance to the exported DSN (holes and outline)."""
        try:
            ds = self.board.GetDesignSettings()
            edge_um = ds.m_CopperEdgeClearance / 1000.0
            with open(dsn_path, "r", encoding="utf-8") as fh:
                text = fh.read()
            if not re.search(r"\(unit um\)", text):  # KiCad writes um; anything else: leave it
                return
            m = re.search(r"\(rule\s*\(width [\d.]+\)\s*\(clearance ([\d.]+)\)", text)
            track_um = float(m.group(1)) if m else 0.0
            grown = _grow_hole_keepouts(text, edge_um - track_um)
            grown = _inset_board_boundary(grown, edge_um - track_um, self._pad_corners_um())
            if grown != text:
                with open(dsn_path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(grown)
        except Exception as e:
            logger.warning(f"Edge-clearance keepout adjustment skipped: {e}")

    def _resolve_execution_mode(self, jar_path: str) -> Dict[str, Any]:
        """Determine how to run Freerouting: direct or docker.

        Returns dict with 'mode', 'use_docker', or 'error'.
        """
        required = _jar_required_java(jar_path)
        java_exe = _find_java(required)
        if java_exe and _java_version_ok(java_exe, required):
            return {"mode": "direct", "use_docker": False}

        if _docker_available():
            return {"mode": "docker", "use_docker": True}

        if java_exe:
            return {
                "mode": "error",
                "error": (
                    f"Java found at {java_exe} but version < {required}. "
                    f"{os.path.basename(jar_path)} requires Java {required}+. "
                    f"Install Java {required}+ (or set JAVA_HOME to it) or Docker."
                ),
            }
        return {
            "mode": "error",
            "error": (
                f"Neither Java {required}+ nor Docker found. "
                "Install one of them to use Freerouting."
            ),
        }

    def autoroute(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Run Freerouting autorouter on the current board.

        Single-attempt flow (default):
            1. Export board to Specctra DSN
            2. Run Freerouting CLI on DSN -> SES (one pass with ``maxPasses``)
            3. Import SES back into the board
            4. Save the board

        Best-of-N flow (``attempts > 1``):
            1. Export DSN once
            2. Run Freerouting ``attempts`` times, varying ``--max-passes``
               per the ``passSchedule`` (defaults to a built-in schedule
               of 10 spread-out values).
            3. Score each SES by (nets_routed * 1000) + segments, plus a
               50,000-point bonus when every ``targetNets`` entry routed.
            4. Keep the highest-scoring SES; import that one into the board.

        Single-attempt behaviour is unchanged when ``attempts`` is omitted
        or set to 1, so existing callers do not need updates.

        The best-of-N scoring approach is ported from
        morningfire-pcb-automation
        (https://github.com/NiNjA-CodE/morningfire-pcb-automation,
        scripts/routing/freeroute_runner.py). On dense boards a single
        run regularly leaves 1–7 nets unrouted; cycling through a few
        ``-mp`` values typically gets the count to zero.
        """
        try:
            import pcbnew
        except ImportError:
            return {
                "success": False,
                "message": "pcbnew not available",
                "errorDetails": "KiCAD Python API is required",
            }

        if not self.board:
            return {
                "success": False,
                "message": "No board is loaded",
                "errorDetails": "Load or create a board first",
            }

        board_path = params.get("boardPath")
        if not board_path:
            board_path = self.board.GetFileName()

        if not board_path:
            return {
                "success": False,
                "message": "No board file path available",
                "errorDetails": ("Provide boardPath or open a project first"),
            }

        from commands.autoroute_pipeline import wants_orchestration

        if wants_orchestration(params):
            return _mark_dedupe(self._autoroute_orchestrated(params, board_path), params)

        jar_path = params.get("freeroutingJar", DEFAULT_FREEROUTING_JAR)
        timeout = params.get("timeout", 300)
        passes = params.get("maxPasses", 20)

        # Best-of-N parameters
        attempts_raw = params.get("attempts", 1)
        try:
            attempts = int(attempts_raw) if attempts_raw is not None else 1
        except (TypeError, ValueError):
            return {
                "success": False,
                "message": "Invalid attempts value",
                "errorDetails": f"attempts must be a positive integer; got {attempts_raw!r}",
            }
        if attempts < 1:
            return {
                "success": False,
                "message": "Invalid attempts value",
                "errorDetails": "attempts must be >= 1",
            }
        try:
            parallel_attempts = resolve_parallel_attempts(params.get("parallelAttempts"))
        except ValueError as e:
            return {
                "success": False,
                "message": "Invalid parallelAttempts value",
                "errorDetails": str(e),
            }
        target_nets = list(params.get("targetNets") or [])

        # A first run installs the recommended Freerouting build (unless the user manages it).
        if not os.path.isfile(jar_path) and jar_path == DEFAULT_FREEROUTING_JAR:
            freerouting_install.ensure_installed()
        # Best-of-N runs N real Freerouting processes (#71). The fast build's passes are
        # deterministic, so its attempts all get maxPasses and differ through their time
        # limits; older builds cycle the pass schedule (single-threaded, as before).
        from commands.autoroute_quality import fast_level

        fast = fast_level(freerouting_install.jar_version(jar_path)) > 0
        pass_schedule = list(params.get("passSchedule") or [])
        if not pass_schedule:
            pass_schedule = [passes] if fast else list(DEFAULT_PASS_SCHEDULE)

        # Validate Freerouting JAR
        if not os.path.isfile(jar_path):
            return {
                "success": False,
                "message": "Freerouting JAR not found",
                "errorDetails": (
                    f"Expected at: {jar_path}. Download from "
                    "https://github.com/freerouting/freerouting/"
                    "releases or set FREEROUTING_JAR env var."
                ),
            }

        # Determine execution mode
        exec_mode = self._resolve_execution_mode(jar_path)
        if exec_mode["mode"] == "error":
            return {
                "success": False,
                "message": "No suitable Java runtime",
                "errorDetails": exec_mode["error"],
            }

        use_docker = exec_mode["use_docker"]

        # Set up file paths. Artifacts are staged in a fresh per-run temp
        # directory instead of the user's project directory (#249): every
        # failure exit used to leave .dsn/.ses/_best.ses litter next to the
        # board, and a stale .ses from an earlier run could satisfy the
        # exists-check below and be imported as if it were this run's output.
        # A fresh directory makes cross-run staleness structurally impossible;
        # keepArtifacts=true copies the files back out for debugging.
        keep_artifacts = bool(params.get("keepArtifacts", False))
        board_dir = os.path.dirname(board_path)
        board_stem = Path(board_path).stem
        staging_dir = tempfile.mkdtemp(prefix="kicad-mcp-autoroute-")
        dsn_path = os.path.join(staging_dir, f"{board_stem}.dsn")
        ses_path = os.path.join(staging_dir, f"{board_stem}.ses")
        best_ses_path = os.path.join(staging_dir, f"{board_stem}_best.ses")
        kept_paths: Dict[str, str] = {}

        try:
            self._nets_left_out = None
            staged = self._autoroute_staged(
                params,
                board_path=board_path,
                board_dir=board_dir,
                board_stem=board_stem,
                dsn_path=dsn_path,
                ses_path=ses_path,
                best_ses_path=best_ses_path,
                keep_artifacts=keep_artifacts,
                kept_paths=kept_paths,
                jar_path=jar_path,
                timeout=timeout,
                passes=passes,
                attempts=attempts,
                parallel_attempts=parallel_attempts,
                target_nets=target_nets,
                pass_schedule=pass_schedule,
                use_docker=use_docker,
            )
            if self._nets_left_out is not None and isinstance(staged, dict):
                staged["netsLeftOut"] = self._nets_left_out
                staged["netsLeftOutCount"] = len(self._nets_left_out)
            return _mark_dedupe(staged, params)
        finally:
            # Runs on every exit -- success, failure return, or exception --
            # so no artefact can outlive the run unless explicitly kept.
            if keep_artifacts:
                for src in (dsn_path, ses_path, best_ses_path):
                    try:
                        if os.path.isfile(src):
                            dest = os.path.join(board_dir, os.path.basename(src))
                            shutil.copy2(src, dest)
                            kept_paths[os.path.basename(src)] = dest
                    except OSError as copy_err:
                        logger.warning(f"Could not keep artifact {src}: {copy_err}")
            shutil.rmtree(staging_dir, ignore_errors=True)
            _trim_shared_freerouting_log()

    def _autoroute_orchestrated(self, params: Dict[str, Any], board_path: str) -> Dict[str, Any]:
        """Orchestrated autoroute (R2): see ``commands/autoroute_pipeline.py``.

        Validates options and stages the board on this (main) thread, then runs
        the routing as a background job. ``async: true`` returns the jobId at
        once; otherwise this waits for the job and applies an accepted result.
        """
        from commands import autoroute_pipeline as ap
        from utils.jobs import JOBS
        from utils.kicad_cli import resolve_kicad_cli

        def bad(msg: str) -> Dict[str, Any]:
            return {"success": False, "message": "Invalid autoroute option", "errorDetails": msg}

        # Options of the direct (single-run) path that the pipeline does not
        # implement. Refused rather than ignored, so a caller never believes a
        # layer restriction or net selection was applied when it was not.
        direct_only = [
            k
            for k in (
                "routeNets",
                "excludeNets",
            )
            if params.get(k) not in (None, [], {})
        ]
        if direct_only:
            return bad(
                f"{', '.join(direct_only)} {'is' if len(direct_only) == 1 else 'are'} not "
                "supported with the orchestrated options (async, nets, lockExisting, "
                "stripRuleAreas, forbidRegionsForNets, region, passes, stallTimeout, "
                "importMode, evaluate, lockRouted). Use nets instead of routeNets (and list the "
                "nets to keep instead of excludeNets)."
            )
        board_path = os.path.abspath(board_path)
        if not os.path.isfile(board_path):
            return bad(f"board file not found: {board_path} (save the board first)")
        loaded = self.board.GetFileName()
        if loaded and os.path.normcase(os.path.abspath(loaded)) != os.path.normcase(board_path):
            return bad(
                f"boardPath {board_path} is not the loaded board ({loaded}); the orchestrated "
                "autoroute routes the loaded board, so open that board first"
            )
        jar_path = params.get("freeroutingJar", DEFAULT_FREEROUTING_JAR)
        if not os.path.isfile(jar_path) and jar_path == DEFAULT_FREEROUTING_JAR:
            freerouting_install.ensure_installed()
        if not os.path.isfile(jar_path):
            return {
                "success": False,
                "message": "Freerouting JAR not found",
                "errorDetails": (
                    f"Expected at: {jar_path}. Run check_freerouting with update: true to "
                    "install it, or set FREEROUTING_JAR."
                ),
            }
        strip = params.get("stripRuleAreas") or "pour_only"
        if strip not in ap.STRIP_POLICIES:
            return bad(f"stripRuleAreas must be one of {ap.STRIP_POLICIES}")
        import_mode = params.get("importMode") or "if_better"
        if import_mode not in ap.IMPORT_MODES:
            return bad(f"importMode must be one of {ap.IMPORT_MODES}")
        try:
            attempts = int(params.get("attempts") or 1)
            passes_given = (params.get("passes") or params.get("maxPasses")) is not None
            max_passes = int(params.get("passes") or params.get("maxPasses") or 20)
            timeout = float(params.get("timeout") or 300)
            stall = params.get("stallTimeout")
            stall = float(stall) if stall not in (None, "", 0) else None
        except (TypeError, ValueError) as exc:
            return bad(str(exc))
        if attempts < 1 or max_passes < 1 or timeout <= 0 or (stall is not None and stall <= 0):
            return bad("attempts, passes, timeout and stallTimeout must be positive")
        try:
            parallel_attempts = resolve_parallel_attempts(params.get("parallelAttempts"))
        except ValueError as exc:
            return bad(str(exc))
        nets = params.get("nets")
        if nets is not None and (
            not isinstance(nets, list) or not all(isinstance(n, str) for n in nets) or not nets
        ):
            return bad("nets must be a non-empty list of net names")
        board_nets = set(self._board_net_names())
        unknown = sorted(set(nets or []) - board_nets)
        if unknown:
            return bad(f"unknown nets: {unknown[:20]}")
        copper_layers = [
            self.board.GetLayerName(lid) for lid in self.board.GetEnabledLayers().CuStack()
        ]
        forbid = []
        for i, entry in enumerate(params.get("forbidRegionsForNets") or []):
            try:
                polygon = ap.normalize_region(entry.get("region") or entry.get("polygon"))
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                return bad(f"forbidRegionsForNets[{i}]: {exc}")
            e_nets = entry.get("nets") or []
            if not e_nets:
                return bad(f"forbidRegionsForNets[{i}]: nets is required")
            layers = entry.get("layers")
            if layers and set(layers) - set(copper_layers):
                return bad(f"forbidRegionsForNets[{i}]: unknown layers {layers}")
            forbid.append({"nets": list(e_nets), "polygon": polygon, "layers": layers})

        region = None
        if params.get("region") is not None:
            try:
                region = ap.normalize_region(params["region"])
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                return bad(f"region: {exc}")
            in_region = nets_in_region(
                self.board, region, bool(params.get("includePartialNets", False))
            )
            if nets is not None:
                in_region = [n for n in in_region if n in set(nets)]
            if not in_region:
                return bad(
                    "no net has its pads inside the region (set includePartialNets to route "
                    "nets that leave it)"
                )
            nets = in_region
        rip_nets = params.get("ripUpNets")
        if rip_nets is not None and (
            not isinstance(rip_nets, list)
            or not rip_nets
            or not all(isinstance(n, str) and n for n in rip_nets)
        ):
            return bad("ripUpNets must be a non-empty list of net names or globs")
        rip_region = None
        if params.get("ripUpRegion") is not None:
            try:
                rip_region = ap.normalize_region(params["ripUpRegion"])
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                return bad(f"ripUpRegion: {exc}")
        post_import = params.get("postImport") or []
        if isinstance(post_import, str):
            post_import = [post_import]
        if not isinstance(post_import, list) or set(post_import) - set(ap.POST_IMPORT_STEPS):
            return bad(f"postImport must list steps of {list(ap.POST_IMPORT_STEPS)}")
        try:
            repair_seconds = float(params.get("repairSeconds") or 300)
        except (TypeError, ValueError):
            return bad("repairSeconds must be a number of seconds")
        try:
            keep_boards = int(params.get("keepAttemptBoards") or 0)
        except (TypeError, ValueError):
            return bad("keepAttemptBoards must be a non-negative integer")
        if keep_boards < 0:
            return bad("keepAttemptBoards must be a non-negative integer")
        signal_layers = list(params.get("signalLayers") or [])
        trace_costs = dict(params.get("layerTraceCosts") or {})
        try:
            signal_layers = _board_layer_names(self.board, signal_layers)
            trace_costs = dict(
                zip(_board_layer_names(self.board, trace_costs), trace_costs.values())
            )
        except ValueError as exc:
            return bad(f"signalLayers / layerTraceCosts: {exc}")
        quality_args, quality_applied, quality_notes = quality_router_args(
            params, board_path, jar_path
        )
        try:
            router_args = (
                _router_setting_args(params.get("routerSettings"))
                + extra_router_args(params, board_path)
                + quality_args
            )
        except ValueError as exc:
            return bad(f"routerSettings: {exc}")
        # Best-of-N runs N real Freerouting processes side by side, each with its share of
        # the cores (spec 2.5, #71). Default N: a quarter of the thread budget (at most 4) for
        # a whole-board run, fewer for a region / net subset.
        from commands import autoroute_quality as aq

        fast = aq.fast_level(freerouting_install.jar_version(jar_path)) > 0
        budget = aq.thread_budget()
        if params.get("attempts") is None:
            attempts = aq.default_attempts(bool(region or nets), budget)
        parallel = max(1, min(parallel_attempts, attempts))
        threads = aq.attempt_threads(budget, parallel) if fast else None
        schedule = list(params.get("passSchedule") or [])
        attempt_notes: List[str] = []
        if not schedule:
            if (
                attempts > 1
                and fast
                and not passes_given
                and _router_time_budget(timeout, params.get("jobTimeout"))
            ):
                # Passes are deterministic; time-bounded runs are what differ (#71).
                max_passes = max(max_passes, 1000)
                attempt_notes.append(
                    f"{attempts} attempts, each bounded by the time budget (pass limit lifted "
                    "to 1000): Freerouting's passes are deterministic, the runs differ through "
                    "their time limits"
                )
            schedule = [max_passes] if fast else list(DEFAULT_PASS_SCHEDULE)
        bbox = self.board.GetBoardEdgesBoundingBox()
        board_box = (
            bbox.GetX() / 1e6,
            bbox.GetY() / 1e6,
            (bbox.GetX() + bbox.GetWidth()) / 1e6,
            (bbox.GetY() + bbox.GetHeight()) / 1e6,
        )

        exec_mode = self._resolve_execution_mode(jar_path)
        if exec_mode["mode"] == "error":
            return {
                "success": False,
                "message": "No suitable Java runtime",
                "errorDetails": exec_mode["error"],
            }

        stage_dir = tempfile.mkdtemp(prefix="kicad-mcp-autoroute-")
        try:
            staged = ap.stage_project(self.board, board_path, stage_dir)
        except Exception as exc:
            shutil.rmtree(stage_dir, ignore_errors=True)
            return {
                "success": False,
                "message": "Could not stage a copy of the board",
                "errorDetails": str(exc),
            }
        options = {
            "nets": nets,
            "lockExisting": bool(params.get("lockExisting", False)),
            "stripRuleAreas": strip,
            "forbidRegionsForNets": len(forbid),
            "passes": max_passes,
            "attempts": attempts,
            "timeout": timeout,
            "stallTimeout": stall,
            "importMode": import_mode,
            "evaluate": bool(params.get("evaluate", True)),
            "lockRouted": bool(params.get("lockRouted", False)),
            "kicadRules": params.get("kicadRules", True) is not False,
            "parallelAttempts": parallel,
            "threadsPerAttempt": threads,
            "routerDefaults": quality_applied,
            **({"ripUpNets": rip_nets} if rip_nets else {}),
            **({"ripUpRegion": "copper touching the region ripped first"} if rip_region else {}),
            **({"postImport": post_import} if post_import else {}),
            **({"repairDrc": True} if params.get("repairDrc") else {}),
            **({"keepAttemptBoards": keep_boards} if keep_boards else {}),
            **(
                {"region": "routing limited to the region", "regionNets": len(nets or [])}
                if region
                else {}
            ),
        }
        warnings = list(quality_notes)
        if staged["source"] == "disk":
            warnings.append(
                "The in-memory board could not be serialised; routing used the saved file."
            )
        if import_mode == "if_better" and not options["evaluate"]:
            warnings.append("importMode=if_better needs evaluate=true; it was enabled")
            options["evaluate"] = True
        cfg = {
            "boardPath": board_path,
            "stageDir": stage_dir,
            "stem": staged["stem"],
            "staged": staged["staged"],
            "baselineSource": staged["source"],
            "baselineHash": staged["baselineHash"],
            "diskHash": staged["diskHash"],
            "jar": jar_path,
            "useDocker": exec_mode["use_docker"],
            "kicadCli": resolve_kicad_cli(),
            "copperLayers": copper_layers,
            "forbid": forbid,
            "targetNets": list(params.get("targetNets") or []),
            "passSchedule": schedule,
            "maxPasses": max_passes,
            "keepArtifacts": bool(params.get("keepArtifacts", False)),
            "warnings": warnings,
            "notes": attempt_notes,
            "threadsPerAttempt": threads,
            # Builds other than the fast one: their multi-threaded optimiser could leave
            # clearance violations, so best-of-N runs them single-threaded (as before).
            "singleThread": attempts > 1 and not fast,
            "ripUpNets": rip_nets,
            "ripUpRegion": rip_region,
            "keepPlaneFanout": params.get("keepPlaneFanout", True) is not False,
            "postImport": post_import,
            "repairDrc": bool(params.get("repairDrc")),
            "repairSeconds": repair_seconds,
            "keepAttemptBoards": keep_boards,
            "autoSignalLayers": params.get("autoSignalLayers", True) is not False,
            "viaAtSmd": aq.via_in_pad_allowed(params.get("routerSettings")),
            "options": options,
            **{k: options[k] for k in ("lockExisting", "stripRuleAreas", "attempts")},
            **{k: options[k] for k in ("timeout", "importMode", "evaluate", "lockRouted")},
            "kicadRules": options["kicadRules"],
            "parallelAttempts": options["parallelAttempts"],
            "nets": nets,
            "stallTimeout": stall,
            "region": region,
            "lockOutside": params.get("lockOutside", True) is not False,
            "boardBoxMm": board_box,
            "signalLayers": signal_layers,
            "layerTraceCosts": trace_costs,
            "routerArgs": router_args,
            "jobTimeout": _router_time_budget(timeout, params.get("jobTimeout")),
        }
        job = JOBS.start(
            "autoroute",
            lambda ctx: ap.autoroute_job(ctx, cfg),
            params={"boardPath": board_path, **options},
            stall_timeout=stall,
            apply_fn=ap.make_apply_fn(self, cfg),
            cleanup_fn=ap.cleanup_fn(cfg),
        )
        if params.get("async"):
            return {
                "success": True,
                "async": True,
                "jobId": job.id,
                "state": job.state,
                "message": (
                    "Autoroute started in the background. Poll job_status(jobId); when it has "
                    "succeeded and result.decision.import is true, call job_apply(jobId) to "
                    "write the routed board. The board is not changed until then."
                ),
                "options": options,
                **({"warnings": warnings} if warnings else {}),
            }

        JOBS.wait(job.id)
        snap = job.snapshot(log_lines=0)
        result = dict(snap.get("result") or {})
        if not result:
            result = {"success": False, "message": snap.get("error") or "autoroute job failed"}
        result["jobId"] = job.id
        if job.state != "succeeded" or not result.get("success"):
            result["success"] = False
            shutil.rmtree(stage_dir, ignore_errors=True)
            return result
        if not (result.get("decision") or {}).get("import"):
            result["applied"] = False
            shutil.rmtree(stage_dir, ignore_errors=True)
            return result
        applied = JOBS.apply(job.id, {})
        result["applied"] = bool(applied.get("success"))
        if applied.get("success"):
            result["_boardFileWritten"] = applied["_boardFileWritten"]
            result["message"] = (result.get("message") or "") + "; applied to the board"
        else:
            result["success"] = False
            result["message"] = applied.get("message")
            shutil.rmtree(stage_dir, ignore_errors=True)
        return result

    def _autoroute_staged(
        self,
        params: Dict[str, Any],
        *,
        board_path: str,
        board_dir: str,
        board_stem: str,
        dsn_path: str,
        ses_path: str,
        best_ses_path: str,
        keep_artifacts: bool,
        kept_paths: Dict[str, str],
        jar_path: str,
        timeout: Any,
        passes: Any,
        attempts: int,
        target_nets: List[Any],
        pass_schedule: List[Any],
        use_docker: bool,
        parallel_attempts: int = 1,
    ) -> Dict[str, Any]:
        """Body of autoroute, running against a staged artifact directory."""
        import pcbnew

        # Apply the project's net classes so the DSN carries per-class
        # width/clearance rules instead of routing everything at Default (#302)
        netclass_report = self._apply_project_net_classes(board_path)
        if netclass_report.get("warning"):
            logger.warning(f"Net-class application: {netclass_report['warning']}")

        # Step 1: Export DSN (once, regardless of attempt count)
        logger.info(f"Exporting DSN to {dsn_path}")
        export = self._export_dsn_robust(dsn_path, board_path)
        if not export["ok"]:
            return {
                "success": False,
                "message": "DSN export failed",
                "errorDetails": export["errorDetails"],
                "netClasses": netclass_report,
            }
        export_warnings: List[str] = list(export["warnings"])

        if not os.path.isfile(dsn_path):
            return {
                "success": False,
                "message": "DSN file was not created",
                "errorDetails": f"Expected at: {dsn_path}",
            }

        self._apply_edge_clearance(dsn_path)
        route_nets = list(params.get("routeNets") or [])
        exclude_nets = list(params.get("excludeNets") or [])
        if route_nets or exclude_nets:
            with open(dsn_path, "r", encoding="utf-8", newline="") as f:
                dsn_text = f.read()
            dsn_text, left_out = filter_dsn_nets(dsn_text, net_selector(route_nets, exclude_nets))
            with open(dsn_path, "w", encoding="utf-8", newline="") as f:
                f.write(dsn_text)
            self._nets_left_out = left_out
            logger.info(f"Net selection: {len(left_out)} net(s) left out of the DSN")
        # The board's custom rules (.kicad_dru) and minimum track width (.kicad_pro) do not
        # reach the DSN; Freerouting reads the files themselves. kicadRules: false leaves them
        # out. The copy Freerouting reads has no neck-down rules (they reach it as per-class
        # neck widths; it applied their minimums everywhere, #56).
        kicad_rule_files: List[str] = []
        fr_dru_text, neck_rules = "", []
        if params.get("kicadRules", True) is not False:
            kicad_rule_files = _stage_kicad_rule_files(
                board_path, os.path.dirname(dsn_path), board_stem
            )
            fr_dru_text, neck_rules = _strip_staged_neck_rules(kicad_rule_files)
        # Routing-quality rewrites (spec 2.3, 2.7, 2.9, #74): via_at_smd off, hole clearance,
        # custom pads, cable nets split per board.
        from commands import autoroute_quality as aq

        quality: Dict[str, Any] = {}
        fixups: Dict[str, Any] = {}
        routing: Dict[str, Any] = {}
        try:
            routing = aq.board_routing_info(self.board, board_path)
            with open(dsn_path, "r", encoding="utf-8", newline="") as fh:
                dsn_text, quality, fixups = aq.prepare_dsn(
                    fh.read(),
                    routing,
                    via_at_smd_allowed=aq.via_in_pad_allowed(params.get("routerSettings")),
                    dru_text=fr_dru_text,
                )
            with open(dsn_path, "w", encoding="utf-8", newline="") as fh:
                fh.write(dsn_text)
        except Exception as e:  # never fail a run over the quality rewrites
            logger.warning(f"Routing-quality DSN rewrites skipped: {e}")
            quality = {"error": str(e)}
        if neck_rules:
            quality["neckDownRulesNotPassed"] = neck_rules
        restricted_layers: List[str] = []
        rules_path: Optional[str] = None
        signal_layers = list(params.get("signalLayers") or [])
        trace_costs = dict(params.get("layerTraceCosts") or {})
        layers_report: Dict[str, Any] = {}
        if not signal_layers and params.get("autoSignalLayers", True) is not False and routing:
            # 2.2: inner layers mostly covered by pours are planes; keep tracks off them.
            auto, off = aq.auto_signal_layers(
                routing.get("copperLayers") or [], routing.get("coverage") or {}
            )
            if off:
                signal_layers = auto
                layers_report = {
                    "signalLayers": auto,
                    "leftOff": off,
                    "reason": f"inner layers whose pours cover >= "
                    f"{int(aq.PLANE_COVERAGE * 100)} % of the board (autoSignalLayers: false "
                    "keeps every layer)",
                }
        if signal_layers or trace_costs:
            try:
                # Canonical names (F.Cu) become the board's own names, which the DSN uses.
                signal_layers = _board_layer_names(self.board, signal_layers)
                cost_layers = _board_layer_names(self.board, trace_costs)
                trace_costs = dict(zip(cost_layers, trace_costs.values()))
                with open(dsn_path, "r", encoding="utf-8", newline="") as fh:
                    rules_text, restricted_layers = _signal_layer_rules(
                        fh.read(),
                        signal_layers,
                        trace_costs,
                        design_name=os.path.splitext(os.path.basename(dsn_path))[0],
                    )
            except ValueError as e:
                return {
                    "success": False,
                    "message": "signalLayers / layerTraceCosts name a layer this board lacks",
                    "errorDetails": str(e),
                }
            if rules_text:
                rules_path = os.path.splitext(dsn_path)[0] + ".rules"
                with open(rules_path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(rules_text)
            else:
                logger.info(f"signalLayers {signal_layers}: nothing to restrict or cost")
        dsn_size = os.path.getsize(dsn_path)
        logger.info(f"DSN exported: {dsn_size} bytes")
        kicad_rules: Optional[Dict[str, Any]] = None

        # Step 2: Run Freerouting (single or multiple attempts)
        mode_label = "docker" if use_docker else "direct"
        job_timeout = _router_time_budget(timeout, params.get("jobTimeout"))
        try:
            fast = aq.fast_level(freerouting_install.jar_version(jar_path)) > 0
            quality_args, quality_applied, quality_notes = quality_router_args(
                params, board_path, jar_path
            )
            router_args = (
                _router_setting_args(
                    params.get("routerSettings"), single_thread=attempts > 1 and not fast
                )
                + extra_router_args(params, board_path)
                + quality_args
            )
        except ValueError as e:
            return {
                "success": False,
                "message": "Invalid routerSettings",
                "errorDetails": str(e),
            }
        best_budget_reached = False
        total_start = time.time()
        attempt_results: List[Dict[str, Any]] = []
        best_score = -1
        best_attempt_idx = -1
        best_proc_stdout = ""
        rejected_settings: List[str] = []

        # If only one attempt, use the legacy maxPasses value (preserves
        # exact backward-compatible behaviour). Otherwise cycle through
        # passSchedule. Always run single-threaded when scoring multiple
        # attempts so the optimiser doesn't introduce clearance violations
        # that would distort the comparison.
        #
        # Freerouting's routing stage is single-threaded, so best-of-N attempts
        # run side by side (parallelAttempts, default one per physical core).
        # Each attempt writes its own SES, so none can read another's output
        # (#249); results are still processed in attempt order.
        parallel = min(parallel_attempts, attempts)
        # Each attempt gets its share of the thread budget (cores / N; a pool job's share).
        threads = aq.attempt_threads(aq.thread_budget(), parallel) if fast else None

        def _attempt_ses(idx: int) -> str:
            if attempts == 1:
                return ses_path
            stem, ext = os.path.splitext(ses_path)
            return f"{stem}.attempt{idx + 1}{ext}"

        def _run_attempt(idx: int) -> Dict[str, Any]:
            attempt_passes = passes if attempts == 1 else pass_schedule[idx % len(pass_schedule)]
            out: Dict[str, Any] = {"idx": idx, "passes": attempt_passes, "ses": _attempt_ses(idx)}
            if parallel > 1 and idx < parallel:
                # Each Freerouting start rewrites its user settings file; do not
                # start the first wave in the same instant.
                time.sleep(idx * PARALLEL_START_STAGGER_S)
            try:
                run_dir = os.path.dirname(dsn_path)
                out["resultJson"] = os.path.splitext(out["ses"])[0] + ".result.json"
                cmd = _build_freerouting_cmd(
                    jar_path,
                    dsn_path,
                    out["ses"],
                    attempt_passes,
                    use_docker,
                    single_thread=attempts > 1 and not fast,
                    rules_path=rules_path,
                    design_files=kicad_rule_files,
                    job_timeout=job_timeout,
                    router_args=router_args,
                    result_json=out["resultJson"],
                    user_data_dir=os.path.join(run_dir, f"fr-userdata-{idx + 1}"),
                    threads=threads,
                )
                logger.info(
                    f"Freerouting attempt {idx + 1}/{attempts} "
                    f"(mp={attempt_passes}, mode={mode_label})"
                )
                # An attempt that exits 0 without writing output must read as
                # "no SES", never as a stale file (#249).
                try:
                    os.remove(out["ses"])
                except FileNotFoundError:
                    pass
                attempt_start = time.time()
                out["proc"] = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    cwd=os.path.dirname(dsn_path),
                    stdin=subprocess.DEVNULL,
                    env=freerouting_run_env(run_dir, f"fr-userdata-{idx + 1}"),
                    creationflags=windows_no_console_flags(),
                )
                out["elapsed"] = round(time.time() - attempt_start, 1)
            except subprocess.TimeoutExpired:
                out["timeout"] = True
            except Exception as e:
                out["error"] = str(e)
            return out

        if parallel > 1:
            logger.info(f"Running {attempts} Freerouting attempts, {parallel} at a time")
        executor = ThreadPoolExecutor(max_workers=parallel) if parallel > 1 else None
        outcomes = (
            executor.map(_run_attempt, range(attempts))
            if executor is not None
            else (_run_attempt(i) for i in range(attempts))
        )
        try:
            result_or_none = self._collect_attempts(
                outcomes,
                attempts,
                timeout,
                job_timeout,
                params,
                kicad_rule_files,
                router_args,
                target_nets,
                best_ses_path,
                mode_label,
            )
        finally:
            if executor is not None:
                executor.shutdown(wait=True)
        if "early_return" in result_or_none:
            return result_or_none["early_return"]
        attempt_results = result_or_none["attempt_results"]
        best_score = result_or_none["best_score"]
        best_attempt_idx = result_or_none["best_attempt_idx"]
        best_proc_stdout = result_or_none["best_proc_stdout"]
        best_budget_reached = result_or_none["best_budget_reached"]
        rejected_settings = result_or_none["rejected_settings"]
        kicad_rules = result_or_none["kicad_rules"]
        elapsed = round(time.time() - total_start, 1)

        if best_attempt_idx == -1:
            all_failed: Dict[str, Any] = {
                "success": False,
                "message": "All Freerouting attempts failed",
                "errorDetails": "No attempt produced a usable SES file",
                "elapsed_seconds": elapsed,
                "attempts": attempt_results,
            }
            if kicad_rule_files:
                all_failed["kicad_rules"] = kicad_rules
                all_failed["hint"] = _kicad_rules_hint(kicad_rule_files)
            return all_failed
        if parallel > 1:
            attempt_seconds = sum(a.get("elapsed_seconds") or 0 for a in attempt_results)
            logger.info(
                f"{attempts} attempts took {elapsed}s wall time "
                f"({attempt_seconds:.1f}s of routing, {parallel} at a time)"
            )

        # Restore the winning SES as the canonical output file. Write to a
        # sibling path and rename over ses_path instead of truncating it in
        # place: with rootful Docker and no -u, ses_path is still owned by
        # the container, and an in-place overwrite needs write permission
        # on that file itself. Rename only needs write permission on the
        # containing directory, which the host always has.
        if attempts > 1:
            restore_tmp = ses_path + ".tmp"
            shutil.copy2(best_ses_path, restore_tmp)
            os.replace(restore_tmp, ses_path)

        ses_size = os.path.getsize(ses_path)
        logger.info(
            f"Best SES: attempt {best_attempt_idx + 1}, score={best_score}, "
            f"{ses_size} bytes (total {elapsed}s)"
        )

        # Step 3: Import the winning SES. The placement block is stripped from a
        # copy (a headless run never moves parts, and an unresolvable reference in
        # the block aborts the whole import); the SES itself stays as Freerouting
        # wrote it, which matters when keepArtifacts keeps it.
        logger.info(f"Importing SES from {ses_path}")
        import_copy = ses_path + ".import.ses"
        try:
            with open(ses_path, "r", encoding="utf-8", errors="replace") as fh:
                routed = _strip_ses_placement(fh.read())
            from commands.autoroute_quality import fix_ses

            routed, ses_fix = fix_ses(routed, fixups)
            with open(import_copy, "w", encoding="utf-8", newline="") as fh:
                fh.write(routed)
            # The left-out nets' copper is not in the session; lock it so the import
            # keeps it (unlocked tracks are cleared), then put the lock flags back.
            kept = _lock_tracks_of_nets(self.board, self._nets_left_out or [])
            vias_before = _via_ids(self.board)
            try:
                result = pcbnew.ImportSpecctraSES(self.board, import_copy)
            finally:
                if kept:
                    _restore_lock_states(kept)
                    logger.info(f"Kept {len(kept)} track(s)/via(s) of the nets left out of the DSN")
            if not _api_ok(result):
                return {
                    "success": False,
                    "message": "SES import failed",
                    "errorDetails": f"ImportSpecctraSES returned: {result}. {_TRACKS_CLEARED_NOTE}",
                    "elapsed_seconds": elapsed,
                    "attempts": attempt_results,
                }
            via_drills = _restore_via_drills(self.board, routed, vias_before, pcbnew)
            if via_drills["count"]:
                logger.info(f"Restored the padstack drill of {via_drills['count']} imported via(s)")
        except Exception as e:
            return {
                "success": False,
                "message": "SES import failed",
                "errorDetails": f"{e}. {_TRACKS_CLEARED_NOTE}",
                "elapsed_seconds": elapsed,
                "attempts": attempt_results,
            }
        finally:
            try:
                os.remove(import_copy)
            except OSError:
                pass

        # Step 4: Save board
        saved = False
        try:
            with preserve_project_settings(board_path):
                self.board.Save(board_path)
            saved = True
        except Exception as e:
            logger.warning(f"Board save after autoroute failed: {e}")
            export_warnings.append(
                f"Routes were imported into the in-memory board but saving {board_path} "
                f"failed ({e}); call save_project."
            )

        # Collect stats
        tracks = self.board.GetTracks()
        track_count = 0
        via_count = 0
        for t in tracks:
            if t.GetClass() == "PCB_VIA":
                via_count += 1
            else:
                track_count += 1

        response: Dict[str, Any] = {
            "success": True,
            "message": f"Autoroute completed in {elapsed}s",
            "mode": mode_label,
            # By the board's own layer names (what the DSN and the rules file use).
            "tracksKeptOffLayers": restricted_layers,
            "layerTraceCosts": trace_costs,
            # Artifacts are staged in a temp dir and removed after the run
            # (#249); with keepArtifacts=true they are copied next to the
            # board and these fields point at the kept copies.
            "artifacts_kept": keep_artifacts,
            "dsn_path": (
                os.path.join(board_dir, os.path.basename(dsn_path)) if keep_artifacts else None
            ),
            "ses_path": (
                os.path.join(board_dir, os.path.basename(ses_path)) if keep_artifacts else None
            ),
            "elapsed_seconds": elapsed,
            "board_stats": {
                "tracks": track_count,
                "vias": via_count,
            },
            "netClasses": netclass_report,
            # Vias whose padstack drill the import reset to their net's class drill, put back:
            # {"count", "changes"} (see _VIA_PADSTACK_RE).
            "viaDrillsRestored": via_drills,
            # None when the board has no .kicad_dru / .kicad_pro or kicadRules is false.
            "kicad_rules": kicad_rules,
            "freerouting_stdout": best_proc_stdout[:1000],
            "job_timeout_seconds": job_timeout,
            "router_settings": router_args,
            "router_settings_rejected": rejected_settings,
            "time_budget_reached": best_budget_reached,
        }
        if netclass_report.get("warning"):
            export_warnings.append(netclass_report["warning"])
        if saved:
            # Saved from the in-memory board: tell the dispatcher so the
            # auto-save guard treats it as ours, not an external edit (#5n).
            response["_boardFileWritten"] = {"mode": "memory", "path": board_path}
        # Every attempt's score, also for a single attempt (#71: never None).
        response["attempts"] = attempt_results
        if threads:
            response["threadsPerAttempt"] = threads
        if quality_applied:
            response["routerDefaults"] = quality_applied
        if quality:
            response["dsnQuality"] = quality
        if layers_report:
            response["layers"] = layers_report
        if fixups.get("subnets") and ses_fix:
            response["cableNetsSplit"] = sorted(set(fixups["subnets"].values()))
        export_warnings.extend(quality_notes)
        response["audit"] = self._direct_audit(board_path, routing)
        export_warnings.extend(response["audit"].pop("_warnings", []))
        if export_warnings:
            response["warnings"] = export_warnings
        if attempts > 1:
            response["best_attempt"] = best_attempt_idx + 1
            response["best_score"] = best_score
            response["best_ses_path"] = (
                os.path.join(board_dir, os.path.basename(best_ses_path)) if keep_artifacts else None
            )
        best_ses = (
            ses_path
            if attempts == 1
            else f"{os.path.splitext(ses_path)[0]}.attempt{best_attempt_idx + 1}.ses"
        )
        violations = freerouting_violation_summary(os.path.splitext(best_ses)[0] + ".result.json")
        if violations:
            response["freeroutingViolations"] = violations
        return response

    def _direct_audit(self, board_path: str, routing: Dict[str, Any]) -> Dict[str, Any]:
        """The compact post-route audit of the routed board in memory (spec 2.8): under-width
        power copper, vias in SMD pads, track per layer, and real opens from a kicad-cli DRC of
        a staged copy (zones refilled, cable gaps left out). Never raises."""
        from commands import autoroute_quality as aq
        from utils import route_audit

        out: Dict[str, Any] = {}
        if type(self.board).__name__ != "BOARD":  # not a pcbnew board (a test double)
            return out
        violations = None
        try:
            report, info = route_audit.drc_report_for_board(self.board, board_path)
            if report is not None:
                violations = route_audit.report_violations(report)
            elif info.get("error"):
                out["drcError"] = info["error"]
        except Exception as e:
            out["drcError"] = str(e)
        try:
            out.update(route_audit.audit(self.board, violations=violations, board_path=board_path))
        except Exception as e:
            out["error"] = str(e)
        if routing:
            out["_warnings"] = aq.pour_track_warnings(
                routing.get("coverage") or {},
                out.get("trackPerLayer") or {},
                routing.get("copperLayers") or [],
            )
        return out

    def _collect_attempts(
        self,
        outcomes: Iterable[Dict[str, Any]],
        attempts: int,
        timeout: Any,
        job_timeout: Optional[int],
        params: Dict[str, Any],
        kicad_rule_files: List[str],
        router_args: List[str],
        target_nets: List[str],
        best_ses_path: str,
        mode_label: str,
    ) -> Dict[str, Any]:
        """Score each attempt's outcome, in attempt order.

        Returns ``{"early_return": reply}`` when a single attempt fails (the
        legacy replies), otherwise the best attempt and the per-attempt rows.
        """
        attempt_results: List[Dict[str, Any]] = []
        best_score = -1
        best_attempt_idx = -1
        best_proc_stdout = ""
        best_budget_reached = False
        rejected_settings: List[str] = []
        kicad_rules: Optional[Dict[str, Any]] = None
        for outcome in outcomes:
            idx = outcome["idx"]
            attempt_passes = outcome["passes"]
            ses_path = outcome["ses"]
            if outcome.get("timeout"):
                if attempts == 1:
                    return {
                        "early_return": {
                            "success": False,
                            "message": f"Freerouting timed out after {timeout}s",
                            "errorDetails": (
                                "Increase timeout or reduce board complexity. Nothing it "
                                "routed was kept: Freerouting writes its result only when it "
                                "ends"
                                + (
                                    f", and no session file came out of its own time budget "
                                    f"of {job_timeout}s (--router.job_timeout). Freerouting "
                                    "before 2.4 stops at the budget but writes nothing; use "
                                    "2.4 or later."
                                    if job_timeout
                                    else ". " + _no_budget_reason(timeout, params.get("jobTimeout"))
                                )
                            ),
                            "attempts_completed": idx,
                        }
                    }
                # Best-of-N: a timed-out attempt is one failed attempt; the
                # others (possibly run alongside it) still count.
                attempt_results.append(
                    {
                        "attempt": idx + 1,
                        "max_passes": attempt_passes,
                        "elapsed_seconds": timeout,
                        "ok": False,
                        "error": f"timed out after {timeout}s",
                    }
                )
                continue
            if "error" in outcome:
                if attempts == 1:
                    return {
                        "early_return": {
                            "success": False,
                            "message": "Failed to run Freerouting",
                            "errorDetails": outcome["error"],
                            "attempts_completed": idx,
                        }
                    }
                attempt_results.append(
                    {
                        "attempt": idx + 1,
                        "max_passes": attempt_passes,
                        "ok": False,
                        "error": outcome["error"],
                    }
                )
                continue
            proc = outcome["proc"]
            attempt_elapsed = outcome["elapsed"]
            if kicad_rule_files and kicad_rules is None:
                kicad_rules = _kicad_rules_report(
                    (proc.stdout or "") + (proc.stderr or ""), kicad_rule_files
                )

            if proc.returncode != 0:
                # Don't abort the whole best-of-N just because one attempt
                # exits nonzero — record it and move on.
                exit_note = _describe_exit(proc.returncode)
                attempt_results.append(
                    {
                        "attempt": idx + 1,
                        "max_passes": attempt_passes,
                        "elapsed_seconds": attempt_elapsed,
                        "ok": False,
                        "exit_code": proc.returncode,
                        "exit_reason": exit_note.lstrip(" -") or "nonzero exit",
                        "stderr": (proc.stderr or "")[:200],
                    }
                )
                if kicad_rule_files:
                    attempt_results[-1]["rules_log"] = _rules_log_line(
                        (proc.stdout or "") + "\n" + (proc.stderr or ""), kicad_rule_files
                    )
                if attempts == 1:
                    failed: Dict[str, Any] = {
                        "success": False,
                        "message": (f"Freerouting exited with code {proc.returncode}{exit_note}"),
                        "errorDetails": proc.stderr or proc.stdout,
                        "elapsed_seconds": attempt_elapsed,
                        "mode": mode_label,
                    }
                    if kicad_rule_files:
                        failed["kicad_rules"] = kicad_rules
                        failed["hint"] = _kicad_rules_hint(kicad_rule_files)
                    return {"early_return": failed}
                continue

            if not os.path.isfile(ses_path):
                attempt_results.append(
                    {
                        "attempt": idx + 1,
                        "max_passes": attempt_passes,
                        "elapsed_seconds": attempt_elapsed,
                        "ok": False,
                        "error": "no SES produced",
                    }
                )
                if attempts == 1:
                    return {
                        "early_return": {
                            "success": False,
                            "message": "Freerouting did not produce SES output",
                            "errorDetails": (
                                f"Expected at: {ses_path}. Stdout: {proc.stdout[:500]}"
                            ),
                            "elapsed_seconds": attempt_elapsed,
                        }
                    }
                continue

            # Score this attempt
            with open(ses_path, "r", encoding="utf-8", errors="replace") as fh:
                ses_text = fh.read()
            score_info = _score_ses(ses_text, target_nets)
            score = score_info["score"]
            budget_reached = _TIME_BUDGET_MARKER in ((proc.stdout or "") + (proc.stderr or ""))
            for key in _rejected_router_settings(
                (proc.stdout or "") + (proc.stderr or ""), router_args
            ):
                if key not in rejected_settings:
                    rejected_settings.append(key)
            attempt_results.append(
                {
                    "attempt": idx + 1,
                    "max_passes": attempt_passes,
                    "elapsed_seconds": attempt_elapsed,
                    "ok": True,
                    "time_budget_reached": budget_reached,
                    **score_info,
                }
            )
            logger.info(
                f"  attempt {idx + 1}: score={score} "
                f"({score_info['nets']} nets, {score_info['segments']} segs, "
                f"{score_info['vias']} vias)"
            )

            if score > best_score:
                best_score = score
                best_attempt_idx = idx
                best_proc_stdout = proc.stdout or ""
                best_budget_reached = budget_reached
                # Snapshot the SES that produced this score so later
                # attempts (which overwrite ses_path) don't clobber it.
                shutil.copy2(ses_path, best_ses_path)

        return {
            "attempt_results": attempt_results,
            "best_score": best_score,
            "best_attempt_idx": best_attempt_idx,
            "best_proc_stdout": best_proc_stdout,
            "best_budget_reached": best_budget_reached,
            "rejected_settings": rejected_settings,
            "kicad_rules": kicad_rules,
        }

    def export_dsn(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Export the board to Specctra DSN format only."""
        try:
            import pcbnew
        except ImportError:
            return {
                "success": False,
                "message": "pcbnew not available",
                "errorDetails": "KiCAD Python API is required",
            }

        if not self.board:
            return {
                "success": False,
                "message": "No board is loaded",
                "errorDetails": "Load or create a board first",
            }

        board_path = params.get("boardPath") or self.board.GetFileName()
        output_path = params.get("outputPath")

        if not output_path:
            if board_path:
                output_path = os.path.splitext(board_path)[0] + ".dsn"
            else:
                return {
                    "success": False,
                    "message": "No output path",
                    "errorDetails": ("Provide outputPath or have a board open"),
                }

        # Apply the project's net classes so the DSN carries per-class
        # width/clearance rules instead of routing everything at Default (#302)
        netclass_report = self._apply_project_net_classes(board_path)
        if netclass_report.get("warning"):
            logger.warning(f"Net-class application: {netclass_report['warning']}")

        export = self._export_dsn_robust(output_path, board_path)
        if not export["ok"]:
            return {
                "success": False,
                "message": "DSN export failed",
                "errorDetails": export["errorDetails"],
                "netClasses": netclass_report,
            }

        if os.path.isfile(output_path):
            self._apply_edge_clearance(output_path)
        file_size = os.path.getsize(output_path) if os.path.isfile(output_path) else 0
        response: Dict[str, Any] = {
            "success": True,
            "message": f"Exported DSN to {output_path}",
            "path": output_path,
            "size_bytes": file_size,
            "source": export["source"],
            "netClasses": netclass_report,
            "keepoutOutlinesAdded": export.get("keepoutsAdded", 0),
        }
        warnings = list(export["warnings"])
        if netclass_report.get("warning"):
            warnings.append(netclass_report["warning"])
        if warnings:
            response["warnings"] = warnings
        return response

    def _board_net_names(self) -> List[str]:
        """All net names currently on the loaded board (same enumeration as
        ``get_nets_list``). Returns ``[]`` if no board or on any read error."""
        names: List[str] = []
        if not self.board:
            return names
        try:
            netinfo = self.board.GetNetInfo()
            for code in range(netinfo.GetNetCount()):
                net = netinfo.GetNetItem(code)
                if net:
                    names.append(net.GetNetname())
        except Exception as e:
            logger.warning(f"Could not enumerate board net names: {e}")
        return names

    def import_ses(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Import a Specctra SES file into the board."""
        try:
            import pcbnew
        except ImportError:
            return {
                "success": False,
                "message": "pcbnew not available",
                "errorDetails": "KiCAD Python API is required",
            }

        if not self.board:
            return {
                "success": False,
                "message": "No board is loaded",
                "errorDetails": "Load or create a board first",
            }

        ses_path = params.get("sesPath")
        if not ses_path:
            return {
                "success": False,
                "message": "Missing sesPath parameter",
                "errorDetails": ("Provide the path to the .ses file"),
            }

        if not os.path.isfile(ses_path):
            return {
                "success": False,
                "message": "SES file not found",
                "errorDetails": f"File not found: {ses_path}",
            }

        # Reconcile net names that lost their leading '/' on the DSN round-trip
        # so pcbnew's exact-string lookup binds routed tracks to the real board
        # nets instead of creating phantom slashless duplicates (#246). Any
        # failure here falls back to importing the original file unchanged.
        # Placement entries KiCad cannot resolve are dropped too: a reference
        # missing from the board, or not unique on it, aborts the whole import.
        # Entries that do resolve are kept, since a part moved in Freerouting's
        # GUI must still move.
        import_path = ses_path
        reconciled_temp: Optional[str] = None
        remapped: List[str] = []
        placement_skipped: List[str] = []
        try:
            board_net_names = self._board_net_names()
            with open(ses_path, "r", encoding="utf-8") as f:
                ses_text = f.read()
            fixed_text, remapped = _reconcile_ses_net_names(ses_text, board_net_names)
            board_refs = [fp.GetReference() for fp in self.board.GetFootprints()]
            fixed_text, placement_skipped = _prune_ses_placement(fixed_text, board_refs)
            if placement_skipped:
                logger.warning(
                    "Skipped SES placement for references missing or duplicated on the "
                    "board: %s",
                    sorted(set(placement_skipped)),
                )
            if fixed_text != ses_text:
                fd, reconciled_temp = tempfile.mkstemp(
                    suffix=".ses", prefix="reconciled-", dir=os.path.dirname(ses_path) or None
                )
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                    f.write(fixed_text)
                import_path = reconciled_temp
                if remapped:
                    logger.info(
                        "Reconciled %d SES net name(s) to their '/'-prefixed board nets: %s",
                        len(remapped),
                        sorted(set(remapped)),
                    )
        except Exception as e:
            logger.warning(f"SES net-name reconciliation skipped ({e}); importing original file")
            import_path = ses_path

        via_drills: Dict[str, Any] = {"count": 0, "changes": {}}
        try:
            vias_before = _via_ids(self.board)
            result = pcbnew.ImportSpecctraSES(self.board, import_path)
            if not _api_ok(result):
                return {
                    "success": False,
                    "message": "SES import failed",
                    "errorDetails": f"ImportSpecctraSES returned: {result}. {_TRACKS_CLEARED_NOTE}",
                }
            with open(import_path, "r", encoding="utf-8", errors="replace") as fh:
                via_drills = _restore_via_drills(self.board, fh.read(), vias_before, pcbnew)
        except Exception as e:
            return {
                "success": False,
                "message": "SES import failed",
                "errorDetails": f"{e}. {_TRACKS_CLEARED_NOTE}",
            }
        finally:
            if reconciled_temp and os.path.isfile(reconciled_temp):
                try:
                    os.remove(reconciled_temp)
                except OSError:
                    pass

        board_path = params.get("boardPath") or self.board.GetFileName()
        saved = False
        save_warning = None
        if board_path:
            try:
                with preserve_project_settings(board_path):
                    self.board.Save(board_path)
                saved = True
            except Exception as e:
                logger.warning(f"Board save after SES import failed: {e}")
                save_warning = (
                    f"Routes were imported into the in-memory board but saving {board_path} "
                    f"failed ({e}); call save_project."
                )

        tracks = self.board.GetTracks()
        track_count = sum(1 for t in tracks if t.GetClass() != "PCB_VIA")
        via_count = sum(1 for t in tracks if t.GetClass() == "PCB_VIA")

        response: Dict[str, Any] = {
            "success": True,
            "message": f"Imported SES from {ses_path}",
            "board_stats": {
                "tracks": track_count,
                "vias": via_count,
            },
            "viaDrillsRestored": via_drills,
        }
        if remapped:
            # Report the net-name repairs so callers can see the '/'-prefix fix ran.
            response["netsRemapped"] = sorted(set(remapped))
        if placement_skipped:
            # Those parts kept their board position; the routes imported anyway.
            response["placementSkipped"] = sorted(set(placement_skipped))
        if save_warning:
            response["warnings"] = [save_warning]
        if saved:
            # Saved from the in-memory board: tell the dispatcher so the
            # auto-save guard treats it as ours, not an external edit (#5n).
            response["_boardFileWritten"] = {"mode": "memory", "path": board_path}
        return _mark_dedupe(response, params)

    def check_freerouting(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Check if Freerouting and Java/Docker are available, and which Freerouting build is
        installed versus recommended. ``update: true`` installs the recommended build now (also
        when automatic updates are off; not for a JAR set with FREEROUTING_JAR)."""
        jar_path = params.get("freeroutingJar", DEFAULT_FREEROUTING_JAR)
        update_report = None
        if params.get("update"):
            update_report = freerouting_install.ensure_installed(
                None if jar_path == DEFAULT_FREEROUTING_JAR else jar_path, force=True
            )

        # Check local Java against the release the JAR was built for
        required = _jar_required_java(jar_path)
        java_exe = _find_java(required)
        java_version = None
        java_ok = False
        if java_exe:
            try:
                proc = subprocess.run(
                    [java_exe, "-version"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    stdin=subprocess.DEVNULL,
                    creationflags=windows_no_console_flags(),
                )
                java_version = (proc.stderr or proc.stdout).strip().split("\n")[0]
                java_ok = _java_version_ok(java_exe, required)
            except Exception:
                pass

        # Check Docker/Podman
        docker_exe = _find_docker()
        has_docker = _docker_available()

        jar_exists = os.path.isfile(jar_path)
        ready = jar_exists and (java_ok or has_docker)

        mode = "none"
        if java_ok:
            mode = "direct"
        elif has_docker:
            mode = "docker"

        return {
            "success": True,
            "message": "Freerouting dependency check",
            "java": {
                "found": java_exe is not None,
                "path": java_exe,
                "version": java_version,
                # None when there is no JAR to read the requirement from; the
                # checks above then fall back to DEFAULT_REQUIRED_JAVA.
                "required_version": required if jar_exists else None,
                "version_ok": java_ok,
                # kept for existing callers; now means "meets the JAR's requirement"
                "java_21_ok": java_ok,
            },
            "docker": {
                "available": has_docker,
                "path": docker_exe,
                "image": _docker_image(required),
            },
            "freerouting": {
                "jar_found": jar_exists,
                "jar_path": jar_path,
                **{k: v for k, v in freerouting_install.status(jar_path).items() if k != "jarPath"},
                **({"update": update_report} if update_report else {}),
            },
            "execution_mode": mode,
            "ready": ready,
            **(
                {
                    "hint": (
                        f"Freerouting {freerouting_install.manifest().get('version')} (fast build) "
                        "is recommended: run check_freerouting with update: true"
                    )
                }
                if jar_exists
                and not freerouting_install.status(jar_path)["upToDate"]
                and not freerouting_install.managed_by_user()
                else {}
            ),
            **(
                {
                    "javaHint": (
                        f"This Freerouting build needs Java {required}+ (found "
                        f"{java_version or 'none'}); install a JDK {required} (e.g. "
                        "https://adoptium.net) or Docker, or the MCP falls back to Docker."
                    )
                }
                if jar_exists and not java_ok
                else {}
            ),
        }
