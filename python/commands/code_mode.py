"""Code Mode: discover worker commands with kicad_search, chain them with kicad_execute.

Instead of exposing ~300 tools and making the model call them one by one, Code Mode
gives it two tools (after Cloudflare's "Code Mode" for MCP):

* ``kicad_search`` finds operations in the catalog of every worker command and renders
  them as compact Python-style signatures (``detail="full"`` adds each parameter's
  documentation).
* ``kicad_execute`` runs a short Python program inside this worker process. The
  program calls operations as ``kicad.<name>(**params)``; each call goes through
  ``KiCADInterface.handle_command``, exactly like a normal tool call (board loading,
  snapshots, IPC routing, result post-processing). Loops, filtering and summaries
  happen in the program, so only what it prints or returns reaches the model.

The catalog is built from the schemas the TypeScript server advertises
(``schemas/generated_tool_schemas.json``, with the hand-written ``TOOL_SCHEMAS`` as a
fallback) and the live ``command_routes``: a new command is searchable and callable
without any change here. Categories come from ``schemas/tool_categories.json``,
written from ``src/tools/registry.ts`` by ``npm run build``.

Saving. A normal board-mutating command saves the board after every call. Inside one
``kicad_execute`` the per-command auto-save is deferred and the board is written once
at the end (through the guarded ``_auto_save_board``: external-change check, rotating
``.mcp-backups``). It is also flushed before any command that reads the board file
from disk (DRC, exports, renders, reloads, a call naming another board), so those see
the program's edits. Direct edits through ``board`` (pcbnew) are detected by
comparing a serialised copy of the board before and after.

With ``save: false`` nothing is flushed, so a command that reads the board file would
run without the program's edits (MCP_ISSUES #36: autoroute routed the saved board, not
the program's rip-up, and only a warning said so afterwards). The commands where that
matters (``utils/stale_board.py``: DRC, kicad-cli exports, fab_package, autoroute) are
refused instead, unless the call passes ``saveFirst=True`` (save now) or
``allowStale=True`` (run on the saved file anyway). Other file readers (renders,
reloads) keep running with a warning.

Safety. The program has the full power of the worker process (pcbnew, the file
system), like ``run_pcbnew_script``. It is refused unless the server runs in write
mode (``KICAD_MCP_OPERATING_MODE``).

``board.Remove(item)`` (MCP_ISSUES #45). KiCad's ``BOARD_ITEM_CONTAINER.Remove`` hands
the item's ownership to Python; once the program drops its reference Python frees an
object KiCad still points at, and from then on pcbnew hands back bare ``SwigPyObject``s
for the rest of the process. While a program runs, ``Remove`` is replaced on the class
(``utils.swig_remove_guard.RemoveGuard``) by a detach that leaves ownership in C++
(``RemoveNative``), so a program that removes items, re-adds them or drops them never
corrupts the worker; the reply says how many items went through it and points at
``kicad.remove_items``. Commands
the program calls run with KiCad's own ``Remove``. A nested command whose reply shows a
bare proxy stops the program (:class:`WorkerBroken`): the worker is restarted after the
reply (``utils/worker_health.py``).
"""

from __future__ import annotations

import ast
import base64
import builtins
import collections
import difflib
import hashlib
import io
import json
import keyword
import linecache
import logging
import math
import os
import re
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from utils.stale_board import ALLOW_STALE_PARAM, SAVE_FIRST_PARAM, STALE_GUARDED_COMMANDS
from utils.swig_remove_guard import RemoveGuard

logger = logging.getLogger("kicad_interface")

CODE_FILENAME = "<kicad_execute>"
CODE_MODE_COMMANDS = ("kicad_search", "kicad_execute")
OPERATING_MODE_ENV = "KICAD_MCP_OPERATING_MODE"

DEFAULT_TIMEOUT_SEC = 120
MAX_TIMEOUT_SEC = 1800
DEFAULT_MAX_RESULT_CHARS = 6000
DEFAULT_MAX_IMAGES = 4
DEFAULT_SEARCH_LIMIT = 8
DEFAULT_KEEP_TIMEOUT_SEC = 600  # kicad.keep_if_better's DRC measures
DEFAULT_FULL_LIMIT = 3
# Lines of user code between two clock checks in the timeout tracer.
_TRACE_CHECK_EVERY = 1000

_CATEGORIES_PATH = Path(__file__).resolve().parent.parent / "schemas" / "tool_categories.json"

# The TypeScript handlers of these tools reshape their arguments before calling the
# Python command; kicad.<name>() takes the TypeScript (documented) shape, so the same
# reshaping is applied here. tests/test_code_mode.py checks src/tools for new ones.
ARGUMENT_ADAPTERS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {}


def _adapter(*names: str) -> Callable:
    def register(fn: Callable[[Dict[str, Any]], Dict[str, Any]]) -> Callable:
        for name in names:
            ARGUMENT_ADAPTERS[name] = fn
        return fn

    return register


@_adapter("add_board_outline", "replace_board_outline")
def _flatten_outline_params(params: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(params)
    inner = out.pop("params", None) or {}
    return {**out, **inner}


@_adapter("add_schematic_component")
def _schematic_component_params(params: Dict[str, Any]) -> Dict[str, Any]:
    symbol = str(params.get("symbol", ""))
    library, name = symbol.split(":", 1) if ":" in symbol else ("Device", symbol)
    position = params.get("position") or {}
    return {
        "schematicPath": params.get("schematicPath"),
        "component": {
            "library": library,
            "type": name,
            "reference": params.get("reference"),
            "value": params.get("value"),
            "footprint": params.get("footprint") or "",
            "x": position.get("x", 0),
            "y": position.get("y", 0),
            "unit": params.get("unit", 1),
            "angle": params.get("angle", 0),
            "mirrorY": params.get("mirrorY", False),
        },
    }


@_adapter("search_footprints")
def _search_footprints_params(params: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(params)
    if "search_term" in out:
        out["pattern"] = out.pop("search_term")
    return out


# Commands that read the board file from disk, load or replace the board, or hand it
# to another process: a deferred save is written before they run.
_FLUSH_BEFORE_PREFIXES = (
    "export_",
    "run_",
    "kicad_",
    "import_",
    "open_",
    "reload_",
    "close_",
    "create_",
    "restore_",
    "discard_",
    "snapshot_",
    "diff_snapshots",
    "fab_",
    "autoroute",
    "job_",
    "check_",
    "get_drc",
    "get_board_2d_view",
    "transplant_",
    "jlc_",
    "save_as",
    "project_status",
)
# Commands that write the board themselves; a pending deferred save is then done.
_SAVING_COMMANDS = {"save_board", "save_project"}

# Operations with their own time budget (param, default seconds): inside a program the budget
# is cut to what is left of timeoutSec minus BUDGET_RESERVE_SEC, so the reply (written
# copper, its checks and audit) comes back before the program's own deadline and the bridge
# timeout (MCP_ISSUES #57: a 600 s route_nets lost its reply to the 600 s command timeout).
BUDGETED_COMMANDS: Dict[str, Tuple[str, float]] = {
    "route_nets": ("maxSeconds", 120.0),
    "route_connection": ("maxSeconds", 60.0),
    "route_diff_pair": ("maxSeconds", 60.0),
    "route_power_tree": ("maxSeconds", 300.0),
    "route_tiers": ("maxSeconds", 3600.0),
}
BUDGET_RESERVE_SEC = 30.0
_BOARD_PATH_PARAMS = ("boardPath", "pcbPath")

# Parameters many operations share. detail:"full" lists them on one "common:" line instead of
# repeating their documentation per operation (TOKEN_AUDIT: half of three full docs was this
# boilerplate); the guide (kicad_search {}) explains them once.
COMMON_PARAMS = ("async", "notifyFile", "limit", "detail", "allowStale", "saveFirst")

# Other names an operation answers to in kicad.<name>() and kicad_search names=[...].
OP_ALIASES: Dict[str, str] = {
    "board_stackup": "get_stackup",  # MCP_ISSUES #138: SWIG has no stackup GetList()
}

# Commands that discard the in-memory board for the file: inside a program they drop the
# program's unsaved edits instead of saving them first (MCP_ISSUES #113).
_RELOAD_COMMANDS = {"reload_board", "discard_or_reload"}

# Commands whose purpose is to write the board file: allowed to change it inside a save=false
# program (any other command that writes it gets the file put back, MCP_ISSUES #114).
_FILE_WRITE_COMMANDS = {
    "save_board",
    "save_project",
    "save_as",
    "restore_snapshot",
    "restore_state",
    "job_apply",
}


def operating_mode() -> str:
    """The operating mode as the TypeScript server reads it (unknown -> readonly)."""
    raw = os.environ.get(OPERATING_MODE_ENV, "").strip()
    if not raw:
        return "write"
    value = re.sub(r"[-_\s]", "", raw.lower())
    return value if value in ("write", "readonly", "manufacturing") else "readonly"


# --------------------------------------------------------------------------- #
# Catalog and signatures
# --------------------------------------------------------------------------- #


def py_name(name: str) -> str:
    """The keyword-argument spelling of a parameter name (``from`` -> ``from_``)."""
    return name + "_" if keyword.iskeyword(name) else name


_ABBREVIATIONS = re.compile(r"\b(e\.g|i\.e|etc|vs|approx|incl)\.", re.IGNORECASE)


def _first_sentence(text: str, limit: int = 100) -> str:
    text = " ".join(str(text or "").split())
    masked = _ABBREVIATIONS.sub(lambda m: m.group(0).replace(".", "\0"), text)
    m = re.search(r"(?<=[.!?])\s", masked)
    first = text[: m.start()] if m else text
    return first if len(first) <= limit else first[: limit - 3].rstrip() + "..."


def _resolve_ref(schema: Dict[str, Any], root: Dict[str, Any]) -> Dict[str, Any]:
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return schema
    node: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            return schema
        node = node[part]
    if not isinstance(node, dict):
        return schema
    merged = dict(node)
    merged.update({k: v for k, v in schema.items() if k != "$ref"})
    return merged


def render_type(schema: Any, root: Optional[Dict[str, Any]] = None, depth: int = 0) -> str:
    """A short Python-like rendering of a JSON-schema type."""
    if not isinstance(schema, dict):
        return "any"
    root = root or schema
    schema = _resolve_ref(schema, root)
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            parts: List[str] = []
            for option in schema[key]:
                rendered = render_type(option, root, depth)
                if rendered not in parts:
                    parts.append(rendered)
            return "|".join(parts) if parts else "any"
    if "enum" in schema and isinstance(schema["enum"], list):
        values = [json.dumps(v) for v in schema["enum"]]
        if len(values) > 6:
            values = values[:5] + ["..."]
        return "|".join(values)
    if "const" in schema:
        return json.dumps(schema["const"])
    kind = schema.get("type")
    if isinstance(kind, list):
        return "|".join(render_type({**schema, "type": k}, root, depth) for k in kind)
    if kind == "string":
        return "str"
    if kind == "number":
        return "float"
    if kind == "integer":
        return "int"
    if kind == "boolean":
        return "bool"
    if kind == "null":
        return "None"
    if kind == "array":
        if depth >= 2:
            return "list"
        return f"list[{render_type(schema.get('items'), root, depth + 1)}]"
    if kind == "object" or "properties" in schema:
        props = schema.get("properties")
        if not isinstance(props, dict) or not props or depth >= 2:
            return "dict"
        required = set(schema.get("required") or [])
        names = [n if n in required or not required else n + "?" for n in props]
        if len(names) > 6:
            names = names[:6] + ["..."]
        return "{" + ",".join(names) + "}"
    return "any"


def _default_repr(value: Any) -> str:
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    text = json.dumps(value)
    return text if len(text) <= 30 else text[:27] + "..."


class ToolInfo:
    """One worker command as kicad_search and kicad.<name>() see it."""

    def __init__(
        self,
        name: str,
        description: str = "",
        schema: Optional[Dict[str, Any]] = None,
        category: str = "other",
    ) -> None:
        self.name = name
        self.description = description or ""
        self.schema = schema if isinstance(schema, dict) else None
        self.category = category
        self.name_tokens = set(name.lower().split("_"))
        self.category_tokens = set(re.split(r"[_\-\s]+", category.lower()))
        self.desc_words = set(re.findall(r"[a-z0-9]+", self.description.lower()))

    @property
    def properties(self) -> Dict[str, Any]:
        props = (self.schema or {}).get("properties")
        return props if isinstance(props, dict) else {}

    @property
    def required(self) -> List[str]:
        req = (self.schema or {}).get("required")
        return [r for r in req if isinstance(r, str)] if isinstance(req, list) else []

    def ordered_params(self) -> List[str]:
        required = self.required
        return [p for p in self.properties if p in required] + [
            p for p in self.properties if p not in required
        ]

    def param_text(self, name: str) -> str:
        spec = self.properties.get(name, {})
        text = f"{py_name(name)}: {render_type(spec, self.schema)}"
        if name not in self.required:
            default = spec.get("default") if isinstance(spec, dict) else None
            text += f" = {_default_repr(default)}"
        return text

    def signature(self, max_len: Optional[int] = None) -> str:
        if self.schema is None:
            return f"{self.name}(**params)"
        parts = [self.param_text(p) for p in self.ordered_params()]
        if max_len is None:
            return f"{self.name}({', '.join(parts)})"
        shown: List[str] = []
        for i, part in enumerate(parts):
            candidate = ", ".join(shown + [part])
            more = i < len(parts) - 1
            if len(self.name) + len(candidate) + (5 if more else 0) + 2 > max_len and shown:
                shown.append("...")
                break
            shown.append(part)
        return f"{self.name}({', '.join(shown)})"

    def brief(self) -> str:
        return f"{self.signature(max_len=150)}  # {_first_sentence(self.description, 90)}"

    def full(self) -> str:
        lines = [self.signature(), f"  [{self.category}] {self.description.strip()}"]
        if self.schema is None:
            lines.append("  (no parameter schema; parameters are passed through unchecked)")
            return "\n".join(lines)
        if not self.properties:
            lines.append("  No parameters.")
        common = [n for n in self.ordered_params() if n in COMMON_PARAMS and n not in self.required]
        for name in self.ordered_params():
            if name in common:
                continue
            spec = _resolve_ref(self.properties.get(name) or {}, self.schema)
            flag = " (required)" if name in self.required else ""
            desc = " ".join(str(spec.get("description", "")).split())
            lines.append(f"  - {self.param_text(name)}{flag}" + (f": {desc}" if desc else ""))
            nested = spec.get("properties")
            if isinstance(nested, dict) and nested:
                for sub, sub_spec in nested.items():
                    sub_spec = _resolve_ref(sub_spec or {}, self.schema)
                    sub_desc = " ".join(str(sub_spec.get("description", "")).split())
                    lines.append(
                        f"      .{sub}: {render_type(sub_spec, self.schema, 1)}"
                        + (f": {sub_desc}" if sub_desc else "")
                    )
        if common:
            lines.append(
                "  - common: "
                + ", ".join(self.param_text(n) for n in common)
                + ' (kicad_search {query: "guide"})'
            )
        return "\n".join(lines)


def _load_categories(path: Path = _CATEGORIES_PATH) -> List[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cats = data.get("categories") if isinstance(data, dict) else data
    return [c for c in cats or [] if isinstance(c, dict) and c.get("name")]


def _load_schemas() -> Dict[str, Dict[str, Any]]:
    """Schemas by name: the TypeScript-generated ones win over the hand-written ones."""
    try:
        from schemas.tool_schemas import GENERATED_TOOL_SCHEMAS, TOOL_SCHEMAS
    except Exception as exc:  # pragma: no cover - the schema module always imports
        logger.warning(f"code mode: tool schemas unavailable: {exc}")
        return {}
    merged = dict(TOOL_SCHEMAS)
    merged.update(GENERATED_TOOL_SCHEMAS)
    return merged


_STOP_WORDS = {"a", "an", "the", "to", "of", "and", "or", "for", "in", "on", "with", "by", "at"}

USAGE_GUIDE = """\
kicad_execute runs a Python program in the KiCad worker:
  r = kicad.route_connection(net="SDA", from_={"ref": "U1", "pad": "5"})  # dict result
  kicad.call("name", {...}, check=False)  # failure dict instead of KicadToolError
  board (live pcbnew BOARD), pcbnew, mm(1.5) -> nm, to_mm(nm), footprint("U1"), save()
  print(...) is returned (trimmed); `result = ...` or a final expression is returned as JSON.
  kicad.wait(jobId) waits for a background job; kicad.search("query") finds operations.
Delete with kicad.remove_items(uuids), not board.Remove (#45); stuck worker: restart_worker.
Keyword-named params take a trailing underscore (from_). Board edits are saved once at the end
(save=false keeps them in memory) and before DRC/exports/renders/reloads; with save=false, tools
reading the board file refuse unless saveFirst=True or allowStale=True.
More (keep-if-better, common params, file/args, gates, report, shapes, news):
kicad_search {query: "guide"}."""


# kicad_search {query: "guide"}: the rest of the guide, kept out of the overview (token budget).
GUIDE_MORE = """\
Keep-if-better: kicad.checkpoint(), kicad.revert(), kicad.measure(),
kicad.keep_if_better(fn, kind="completion"|"quality").
Common params (listed as one "common:" line in detail:"full"): async_=True runs a long tool in
the background (kicad.wait(jobId)); notifyFile=<abs path> gets a JSON when the job ends;
limit = items per list; detail = summary|items|full; allowStale=True / saveFirst=True for tools
that read the board file while memory has unsaved edits.
Programs from disk: kicad_execute {file: "C:/.../step.py", args: {...}}; the program sees args
and __file__ (a relative file is also looked up next to the loaded board).
Checks: inside a program every check reply carries result["check"] = {ok, errors, warnings,
top: [{ref, text, x, y}]} (DRC adds errorsByType, opens, opensCapped). kicad.check("drc") returns
only that; kicad.gates(["drc", "courtyard", "decap", ("route", {...})]) runs several and gives
one line each (PASS/FAIL, errors by type, warnings as a number, worst item); print() it.
kicad.report(name, data, summary) writes <project>/.mcp-reports/<name>.json and returns
{summary, path}: print the summary, keep the bulk on disk.
kicad.project_brief() (~1k tokens: parts, blocks, nets, classes, board, rules, last DRC/ERC);
kicad.net_class(net="VBUS") (effective widths/clearance/vias, neck-down);
kicad.restore_state(name="baseline") (a saved state over the project board, reloaded).
save=false: no operation leaves the board file changed (a tool that writes it to do its work
gets the file put back, boardFileRestored: true); op replies say saved: false + savePending.
reload_board / discard_or_reload drop the program's unsaved edits and rebind board.
Reply shapes: kicad_search {names: ["run_drc"], detail: "shape"} (observed + documented).
What changed: kicad_search {since: "2.10.0"} or {since: "2026-11-20", query: "route"}.
Aliases: board_stackup = get_stackup."""


class Catalog:
    """Every worker command with its schema, category and rendered signature."""

    def __init__(
        self,
        routes: Callable[[], Iterable[str]],
        schemas: Optional[Dict[str, Dict[str, Any]]] = None,
        categories: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self._routes = routes
        self._schemas = schemas
        self._categories = categories
        self._tools: Optional[Dict[str, ToolInfo]] = None
        self._route_count = -1

    def categories(self) -> List[Dict[str, Any]]:
        if self._categories is None:
            self._categories = _load_categories()
        return self._categories

    def tools(self) -> Dict[str, ToolInfo]:
        names = sorted(
            n
            for n in self._routes()
            if isinstance(n, str) and not n.startswith("_") and n not in CODE_MODE_COMMANDS
        )
        if self._tools is None or len(names) != self._route_count:
            if self._schemas is None:
                self._schemas = _load_schemas()
            category_of: Dict[str, str] = {}
            for cat in self.categories():
                for tool in cat.get("tools") or []:
                    category_of.setdefault(tool, cat["name"])
            tools = {}
            for name in names:
                entry = self._schemas.get(name) or {}
                tools[name] = ToolInfo(
                    name,
                    entry.get("description", ""),
                    entry.get("inputSchema") if entry else None,
                    category_of.get(name, "other"),
                )
            self._tools = tools
            self._route_count = len(names)
        return self._tools

    def shape_text(self, tool: ToolInfo) -> str:
        """The reply shape of ``tool`` (observed and documented; see utils.reply_shapes)."""
        return _shape_text(tool)

    def get(self, name: str) -> Optional[ToolInfo]:
        return self.tools().get(OP_ALIASES.get(name, name))

    def suggestions(self, name: str, n: int = 3) -> List[str]:
        names = list(self.tools())
        close = difflib.get_close_matches(name, names, n=n, cutoff=0.5)
        if len(close) < n:
            for token in re.findall(r"[a-z0-9]+", name.lower()):
                for candidate in names:
                    if token in candidate.split("_") and candidate not in close:
                        close.append(candidate)
                        if len(close) >= n:
                            return close
        return close

    def rank(self, query: str) -> List[Tuple[ToolInfo, int, int]]:
        tokens = [
            t for t in re.findall(r"[a-z0-9]+", query.lower()) if t not in _STOP_WORDS
        ] or re.findall(r"[a-z0-9]+", query.lower())
        joined = "_".join(tokens)
        ranked = []
        for tool in self.tools().values():
            score = 0
            matched = 0
            if joined and tool.name == joined:
                score += 50
            elif len(joined) >= 3 and joined in tool.name:
                score += 15
            for token in tokens:
                hit = 0
                if token in tool.name_tokens:
                    hit = 12
                elif len(token) >= 3 and any(n.startswith(token) for n in tool.name_tokens):
                    hit = 6
                elif token in tool.category_tokens:
                    hit = 4
                elif any(
                    w.startswith(token) or (len(w) >= 4 and token.startswith(w))
                    for w in tool.desc_words
                ):
                    hit = 2
                if hit:
                    matched += 1
                    score += hit + 3  # each matched word counts on top of where it matched
            if matched:
                ranked.append((tool, matched, score))
        ranked.sort(key=lambda item: (-item[2], -item[1], len(item[0].name), item[0].name))
        return ranked

    def overview(self) -> str:
        tools = self.tools()
        counts = collections.Counter(t.category for t in tools.values())
        described = {c["name"]: c.get("description", "") for c in self.categories()}
        lines = [
            f"KiCad Code Mode: {len(tools)} operations in {len(counts)} categories, "
            "called from kicad_execute as kicad.<name>(**params).",
            'Find: kicad_search {query: "route net"}; parameters: '
            'kicad_search {names: ["route_connection"], detail: "full"}.',
            "Categories (operations):",
        ]
        for name in sorted(counts, key=lambda c: (c == "other", c)):
            desc = _first_sentence(described.get(name, ""), 58).split(":")[0]
            lines.append(f"  {name} ({counts[name]})" + (f": {desc}" if desc else ""))
        lines.append(USAGE_GUIDE)
        return "\n".join(lines)

    def search_text(
        self,
        query: Optional[str] = None,
        names: Optional[List[str]] = None,
        detail: str = "brief",
        limit: Optional[int] = None,
    ) -> str:
        full = detail == "full"
        if names:
            out, unknown = [], []
            for name in names:
                tool = self.get(str(name))
                if tool is None:
                    hint = self.suggestions(str(name))
                    unknown.append(
                        f"{name}" + (f" (did you mean {', '.join(hint)}?)" if hint else "")
                    )
                elif detail == "shape":
                    out.append(self.shape_text(tool))
                else:
                    if str(name) != tool.name:
                        out.append(f"({name} is an alias of {tool.name})")
                    out.append(tool.full() if full else tool.brief())
            if unknown:
                out.append("Unknown operation(s): " + "; ".join(unknown))
            return "\n".join(out)
        if not query or not str(query).strip():
            return self.overview()
        if str(query).strip().lower() in ("guide", "help", "usage"):
            return USAGE_GUIDE + "\n" + GUIDE_MORE
        ranked = self.rank(str(query))
        if not ranked:
            return (
                f"No operation matches {query!r}. Try fewer or other words, or kicad_search {{}} "
                "for the categories."
            )
        if limit is None or limit <= 0:
            limit = DEFAULT_FULL_LIMIT if full or detail == "shape" else DEFAULT_SEARCH_LIMIT
        shown = ranked[:limit]
        if detail == "shape":
            body = [self.shape_text(tool) for tool, _, _ in shown]
        else:
            body = [tool.full() if full else tool.brief() for tool, _, _ in shown]
        if len(ranked) > len(shown):
            body.append(
                f"({len(ranked) - len(shown)} more match; raise limit or refine the query. "
                'Parameters: detail="full" or names=[...].)'
            )
        return "\n".join(body)


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


def _shape_text(tool: ToolInfo) -> str:
    from utils import check_envelope, reply_shapes

    note = None
    if check_envelope.is_check(tool.name):
        note = (
            'Code Mode adds result["check"] = {ok: bool, errors: int, warnings: int, '
            "top: [{ref, text, x, y}], errorsByType?, opens?, opensCapped?}"
        )
    return "\n".join(reply_shapes.describe(tool.name, tool.description, note))


class KicadToolError(Exception):
    """A kicad.<name>() call failed (``success: false``) or was rejected before running."""

    def __init__(self, command: str, message: str, result: Optional[Dict[str, Any]] = None):
        super().__init__(f"{command}: {message}")
        self.command = command
        self.message = message
        self.result = result or {}


class ExecutionTimeout(BaseException):
    """The program ran past timeoutSec. A BaseException so ``except Exception`` cannot
    swallow it; reported as TimeoutError."""


class WorkerBroken(BaseException):
    """A command the program called showed that the worker's SWIG state is corrupted
    (MCP_ISSUES #45). A BaseException so the program cannot carry on calling commands
    in a damaged process; the worker is restarted after the reply."""


# The guard lives in utils/swig_remove_guard.py (shared with the run_pcbnew_script child).
_RemoveGuard = RemoveGuard


class KicadImage:
    """An image collected for the reply (base64 data + MIME type)."""

    def __init__(self, data: str, mime: str) -> None:
        self.data = data
        self.mime = mime

    def __repr__(self) -> str:
        return f"<image {self.mime}, {len(self.data) * 3 // 4 // 1024} KB>"


def _mm(value: float) -> int:
    """Millimetres to KiCad internal units (nanometres)."""
    return int(round(float(value) * 1_000_000))


def _to_mm(value: Any) -> float:
    """KiCad internal units (nanometres) to millimetres."""
    return float(value) / 1_000_000


def _trim(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    marker = f"\n... [{len(text) - limit} chars omitted] ...\n"
    head = max(0, limit * 2 // 3)
    tail = max(0, limit - head)
    return text[:head] + marker + text[len(text) - tail :]


def _strip_private(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if not (isinstance(k, str) and k.startswith("_"))}
    return value


def _to_json_compatible(value: Any) -> Any:
    """Tuples to lists (recursively) so arguments validate like JSON."""
    if isinstance(value, dict):
        return {k: _to_json_compatible(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_compatible(v) for v in value]
    return value


def _json_default(value: Any) -> Any:
    if isinstance(value, (set, frozenset)):
        try:
            return sorted(value)
        except TypeError:
            return list(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if isinstance(value, KicadImage):
        return repr(value)
    text = repr(value)
    return text if len(text) <= 200 else text[:197] + "..."


def board_fingerprint(board: Any) -> Optional[str]:
    """sha256 of the board as KiCad would write it (``None`` when it cannot be saved).

    SaveBoard with aSkipSettings leaves the project file and the board's file name
    alone; its output is deterministic for an unchanged board.
    """
    if board is None:
        return None
    try:
        import pcbnew  # noqa: WPS433 - only needed when a program touches the board

        with tempfile.TemporaryDirectory(prefix="kicad-exec-") as tmp:
            path = os.path.join(tmp, "fingerprint.kicad_pcb")
            pcbnew.SaveBoard(path, board, True)
            with open(path, "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()
    except Exception as exc:
        logger.debug(f"code mode: board fingerprint failed: {exc}")
        return None


class _Output:
    """Captured print() output, bounded so a runaway loop cannot exhaust memory."""

    CAP = 2_000_000

    def __init__(self) -> None:
        self.parts: List[str] = []
        self.size = 0
        self.dropped = 0

    def write(self, text: str) -> None:
        if self.size >= self.CAP:
            self.dropped += len(text)
            return
        self.parts.append(text)
        self.size += len(text)

    def text(self) -> str:
        out = "".join(self.parts)
        if self.dropped:
            out += f"\n... [{self.dropped} more chars not captured]"
        return out


class KicadNamespace:
    """The ``kicad`` object: kicad.<command>(**params) plus call/search/wait/show/help."""

    _RESERVED = (
        "call",
        "search",
        "wait",
        "show",
        "help",
        "commands",
        "checkpoint",
        "revert",
        "measure",
        "keep_if_better",
        "report",
        "gates",
        "check",
    )

    def __init__(self, run: "_Run") -> None:
        object.__setattr__(self, "_run", run)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        run: _Run = object.__getattribute__(self, "_run")
        if name == "restart_worker":
            raise KicadToolError(
                name,
                "is a tool of the MCP server, not a worker operation: restarting the worker "
                "would end this program. Call the restart_worker tool directly.",
            )
        tool = run.catalog.get(name)
        if tool is None:
            hint = run.catalog.suggestions(name)
            raise KicadToolError(
                name,
                "unknown operation"
                + (f"; did you mean {', '.join(hint)}?" if hint else "")
                + " Find operations with kicad.search('words').",
            )

        def command(**params: Any) -> Dict[str, Any]:
            return run.call(name, params, check=True)

        command.__name__ = name
        command.__doc__ = tool.full()
        return command

    def __dir__(self) -> List[str]:
        run: _Run = object.__getattribute__(self, "_run")
        return list(self._RESERVED) + list(run.catalog.tools())

    def __repr__(self) -> str:
        return "<kicad: kicad.<operation>(**params); kicad.search('words') to find operations>"

    def call(
        self,
        name: str,
        params: Optional[Dict[str, Any]] = None,
        check: bool = True,
        images: bool = True,
    ) -> Dict[str, Any]:
        """Run operation ``name``; check=False returns a failure dict instead of raising,
        images=False leaves image data in the result (see show)."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.call(name, dict(params or {}), check=check, images=images)

    def search(self, query: str = "", detail: str = "brief", limit: Optional[int] = None) -> str:
        run: _Run = object.__getattribute__(self, "_run")
        return run.catalog.search_text(query=query, detail=detail, limit=limit)

    def help(self, name: str) -> str:
        run: _Run = object.__getattribute__(self, "_run")
        return run.catalog.search_text(names=[name], detail="full")

    def commands(self) -> List[str]:
        run: _Run = object.__getattribute__(self, "_run")
        return list(run.catalog.tools())

    def wait(self, jobId: str, timeoutSec: float = 600) -> Dict[str, Any]:  # noqa: N803
        """Wait for a worker background job and return its job_status reply."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.wait(str(jobId), float(timeoutSec))

    def show(self, image: Any) -> str:
        """Return an image with the reply: a result dict with imageData, a .png/.jpg
        path, PNG/JPEG bytes or a PIL image."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.show(image)

    def checkpoint(self, label: Optional[str] = None) -> Dict[str, Any]:
        """Snapshot the board as it is in memory (plus .kicad_pro/.kicad_dru) as a
        ``checkpoint`` snapshot; returns {id, label, files, seconds}."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.checkpoint(label)

    def revert(self, label: Optional[str] = None) -> Dict[str, Any]:
        """Put the board (memory and file) back to a checkpoint: a label or snapshot id,
        default the last kicad.checkpoint() of this program."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.revert(label)

    def measure(
        self,
        nets: Optional[List[str]] = None,
        drc: bool = True,
        timeoutSec: float = 600,  # noqa: N803
    ) -> Dict[str, Any]:
        """Keep-rule metrics of the in-memory board: realOpens (KiCad DRC with refilled zones on
        a saved copy, cross-board gaps left out), drcErrors by type, drcErrorCount, plus
        underWidthMm, viaInPad, vias, trackMm (utils.keep_rule.measure)."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.measure(nets, drc, float(timeoutSec))

    def keep_if_better(
        self,
        fn: Callable[[], Any],
        kind: str = "completion",
        secondary: Any = None,
        label: Optional[str] = None,
        before: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """checkpoint -> fn() -> measure -> keep, or revert when the keep rule says the board
        is not better. kind "completion": fewer real opens and no more DRC errors; "quality":
        no more of either (with secondary, e.g. "underWidthMm", that metric must improve).
        Returns {kept, reason, delta, before, after, checkpoint, value}; pass the last
        after as before= to skip a measure."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.keep_if_better(fn, kind, secondary, label, before)

    def report(self, name: str, data: Any, summary: Any = None) -> Dict[str, Any]:
        """Write ``data`` as JSON to ``<project>/.mcp-reports/<name>.json`` (a fixed name: the
        next report of that name replaces it) and return {summary, path}: print the summary,
        keep the bulk on disk."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.report(str(name), data, summary)

    def gates(self, specs: Any, top: int = 3) -> "GateResults":
        """Run checks and give one line each: PASS/FAIL, error count (by type), opens,
        warnings as a number, worst item. specs: aliases ("drc", "erc", "courtyard",
        "placement", "clearance", "mechanical", "decap", "route", "escapes", "current",
        "vias", "connectivity"), operation names, (name, params) or {op, params, label}.
        print() the result for the lines; .ok, .passed, .failed, .gates hold the data."""
        run: _Run = object.__getattribute__(self, "_run")
        return run.gates(specs, int(top))

    def check(self, name: str, **params: Any) -> Dict[str, Any]:
        """Run one check and return only its common envelope {ok, errors, warnings, top:
        [{ref, text, x, y}], ...} (the full reply stays out of the program's way)."""
        from utils.check_envelope import resolve_gate

        run: _Run = object.__getattribute__(self, "_run")
        _, op, base = resolve_gate(name)
        base.update(params)
        result = run.call(op, base, check=True)
        return result.get("check") or {"ok": None, "error": f"{op} is not a check"}


class GateResults(dict):
    """kicad.gates() result: a dict whose str() is the gate lines."""

    def __str__(self) -> str:
        return "\n".join([self.get("summary", "")] + list(self.get("lines") or []))

    __repr__ = __str__


def _number(value: Any, default: float, cast: Callable[[Any], Any]) -> Any:
    try:
        return cast(value) if value is not None else cast(default)
    except (TypeError, ValueError):
        return cast(default)


def _run_options(params: Dict[str, Any]) -> Dict[str, Any]:
    """kicad_execute's own parameters, normalised."""
    timeout = _number(params.get("timeoutSec"), DEFAULT_TIMEOUT_SEC, float)
    return {
        "timeout": min(max(timeout, 1.0), MAX_TIMEOUT_SEC),
        "save": params.get("save", True) is not False,
        "max_chars": _number(params.get("maxResultChars"), DEFAULT_MAX_RESULT_CHARS, int),
        "max_images": _number(params.get("maxImages"), DEFAULT_MAX_IMAGES, int),
        "args": params.get("args"),
    }


class _Run:
    """State of one kicad_execute call."""

    def __init__(self, owner: "CodeModeCommands", options: Dict[str, Any]) -> None:
        self.owner = owner
        self.iface = owner.iface
        self.catalog = owner.catalog
        self.timeout: float = options["timeout"]
        self.save_enabled: bool = options["save"]
        self.max_chars: int = options["max_chars"]
        self.max_images: int = options["max_images"]
        self.started = time.monotonic()
        self.deadline = self.started + self.timeout
        self.output = _Output()
        self.calls = 0
        self.failed = 0
        self.by_command: collections.Counter = collections.Counter()
        self.images: List[KicadImage] = []
        self.images_dropped = 0
        self.warnings: List[str] = []
        self.pending = False  # a deferred auto-save is due
        self.mutated = False
        self.saved = False
        self.save_status: Optional[Dict[str, Any]] = None
        self.uses_board = False
        self.baseline: Optional[Tuple[int, Optional[str]]] = None  # (id(board), fingerprint)
        self.namespace: Dict[str, Any] = {}
        self.real_save: Callable[[], Dict[str, Any]] = self.iface._auto_save_board
        self.remove_guard = _RemoveGuard()
        self.checkpoints: List[str] = []  # ids taken by kicad.checkpoint() in this program
        self.deferred_saves = 0  # deferred_save calls (op replies then say saved: false)
        # save=false: (board path, (mtime_ns, size), bytes) of the board file, put back when an
        # operation writes the file behind the program's back (MCP_ISSUES #114).
        self.file_guard: Optional[Tuple[str, Tuple[int, int], bytes]] = None
        self.args = options.get("args")
        self.source_file: Optional[str] = None
        from utils.wx_guard import via_width_calls

        self.via_calls_at_start = via_width_calls()

    # -- deadline ---------------------------------------------------------- #

    def check_deadline(self) -> None:
        if time.monotonic() > self.deadline:
            raise ExecutionTimeout(
                f"kicad_execute ran past timeoutSec={self.timeout:g} "
                f"(after {self.calls} operation calls)"
            )

    def tracer(self) -> Callable:
        counter = [0]

        def local(frame: Any, event: str, arg: Any) -> Any:
            if event == "line":
                counter[0] += 1
                if counter[0] >= _TRACE_CHECK_EVERY:
                    counter[0] = 0
                    self.check_deadline()
            return local

        def global_trace(frame: Any, event: str, arg: Any) -> Any:
            if frame.f_code.co_filename == CODE_FILENAME:
                return local
            return None

        return global_trace

    # -- saving ------------------------------------------------------------ #

    def deferred_save(self) -> Dict[str, Any]:
        """Stands in for _auto_save_board while the program runs."""
        self.pending = True
        self.mutated = True
        self.deferred_saves += 1
        return {"saved": True, "deferred": True}

    # -- save=false: the board file stays as it was (MCP_ISSUES #114) ------ #

    def _board_file(self) -> Optional[str]:
        getter = getattr(self.iface, "_current_board_path", None)
        try:
            path = getter() if callable(getter) else None
        except Exception:
            path = None
        return path if isinstance(path, str) and path else None

    @staticmethod
    def _stat(path: str) -> Optional[Tuple[int, int]]:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def guard_file_before(self) -> None:
        """Remember the board file before an operation of a save=false program."""
        if self.save_enabled:
            return
        path = self._board_file()
        if not path:
            self.file_guard = None
            return
        sig = self._stat(path)
        if sig is None:
            self.file_guard = None
            return
        if self.file_guard and self.file_guard[0] == path and self.file_guard[1] == sig:
            return
        try:
            data = Path(path).read_bytes()
        except OSError:
            self.file_guard = None
            return
        self.file_guard = (path, sig, data)

    def guard_file_after(self, name: str, result: Dict[str, Any]) -> None:
        """Put the board file back when ``name`` wrote it inside a save=false program; its
        change stays in memory. Commands that exist to write the file keep their write."""
        if self.save_enabled or not self.file_guard:
            return
        path, sig, data = self.file_guard
        now = self._stat(path)
        if now == sig:
            return
        if name in _FILE_WRITE_COMMANDS:
            self.file_guard = None
            result.setdefault("boardFileWritten", True)
            return
        from utils.file_io import write_bytes_atomic

        try:
            write_bytes_atomic(Path(path), data)
        except OSError as exc:
            self.warnings.append(
                f"{name} wrote the board file and it could not be put back ({exc}); the file "
                "now holds the program's in-memory state (save=false not honoured)"
            )
            self.file_guard = None
            return
        recorder = getattr(self.iface, "_record_board_signature", None)
        if callable(recorder):
            try:
                recorder()
            except Exception:
                pass
        self.file_guard = (path, self._stat(path) or sig, data)
        self.pending = True
        self.mutated = True
        result["boardFileRestored"] = True
        if result.get("saved") is True:
            result["saved"] = False
        note = (
            f"{name} writes the board file to do its work; the file was put back (save=false), "
            "so its result is in memory only"
        )
        if note not in self.warnings:
            self.warnings.append(note)

    def take_baseline(self) -> None:
        board = getattr(self.iface, "board", None)
        if not self.uses_board or board is None:
            self.baseline = None
            return
        self.baseline = (id(board), self.owner.fingerprint(board))

    def board_changed_directly(self) -> bool:
        if not self.uses_board:
            return False
        board = getattr(self.iface, "board", None)
        if board is None:
            return False
        if self.baseline is None or self.baseline[0] != id(board):
            # No usable baseline for this board object: assume it may have changed.
            return self.baseline is None or self.baseline[1] is None
        current = self.owner.fingerprint(board)
        return current is None or current != self.baseline[1]

    def flush(self, reason: str, explicit: bool = False) -> Optional[Dict[str, Any]]:
        """Write a deferred save now (before `reason`, at the end, or on save())."""
        if not self.pending and self.board_changed_directly():
            self.pending = True
            self.mutated = True
        if not self.pending:
            return None
        if not self.save_enabled and not explicit:
            if reason != "end":
                self.warnings.append(
                    f"{reason} ran on the board file without this program's unsaved edits "
                    "(save=false)"
                )
            return None
        status = self.real_save()
        try:
            self.iface._last_auto_save_status = status
        except Exception:
            pass
        self.pending = False
        self.save_status = status
        if self.namespace:
            # A save can reload a dehydrated board (_auto_save_board).
            self.namespace["board"] = getattr(self.iface, "board", None)
        if status.get("saved"):
            self.saved = True
            self.file_guard = None
            self.take_baseline()
        else:
            message = status.get("warning") or status.get("error") or status.get("skipped")
            if message and message != "no board loaded":
                self.warnings.append(f"Board not saved: {message}")
        return status

    def needs_flush(self, name: str, params: Dict[str, Any]) -> bool:
        if name.startswith(_FLUSH_BEFORE_PREFIXES):
            return True
        for key in _BOARD_PATH_PARAMS:
            other = params.get(key)
            if other:
                current_path = getattr(self.iface, "_current_board_path", None)
                current = current_path() if callable(current_path) else None
                try:
                    wanted = str(Path(str(other)).resolve())
                except OSError:
                    return True
                if not current or os.path.normcase(wanted) != os.path.normcase(current):
                    return True
        return False

    def is_reload(self, name: str, args: Dict[str, Any]) -> bool:
        """``name`` replaces the in-memory board with the same board's file (MCP_ISSUES #113)."""
        if name in _RELOAD_COMMANDS:
            return True
        if name not in ("open_board", "open_project"):
            return False
        target = args.get("boardPath") or args.get("path") or args.get("filename")
        current = self._board_file()
        if not target or not current:
            return False
        target = str(target)
        if target.lower().endswith(".kicad_pro"):
            target = os.path.splitext(target)[0] + ".kicad_pcb"
        try:
            target = str(Path(target).resolve())
        except OSError:
            return False
        return os.path.normcase(target) == os.path.normcase(current)

    def after_reload(self, name: str) -> None:
        """The board was reloaded from its file: the program's unsaved edits are gone."""
        dropped = self.pending
        self.pending = False
        if not self.saved:
            self.mutated = False
        self.file_guard = None
        self.take_baseline()
        if dropped:
            self.warnings.append(
                f"{name} dropped this program's unsaved board edits (the board is the file "
                "again; nothing is saved at the end for them)"
            )

    def has_unsaved_edits(self) -> bool:
        """The program changed the board and that change is not on disk yet."""
        if not self.pending and self.board_changed_directly():
            self.pending = True
            self.mutated = True
        return self.pending

    def before_stale_guarded(
        self, name: str, args: Dict[str, Any], options: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Flush (or refuse) before a command that reads the board file; returns the
        options to pass on to the dispatcher's stale-board guard."""
        save_first = options.get(SAVE_FIRST_PARAM) is True
        allow_stale = options.get(ALLOW_STALE_PARAM) is True
        if save_first:
            # Save the program's edits, and any left unsaved before the program ran.
            earlier = getattr(self.iface, "_last_auto_save_status", None) or {}
            if isinstance(earlier, dict) and earlier.get("memChangesUnsaved"):
                self.pending = True
            self.flush(name, explicit=True)
        elif not self.needs_flush(name, args):
            pass
        elif self.save_enabled or not self.has_unsaved_edits():
            self.flush(name)
        elif allow_stale:
            self.flush(name)  # save=false: records the "ran without the edits" warning
        else:
            raise KicadToolError(
                name,
                f"not started: this program runs with save=false and has changed the board, "
                f"but {name} reads the board file from disk, so it would run without those "
                f"edits. Pass saveFirst=True to save the board first, or allowStale=True to "
                f"run on the saved file anyway.",
                {
                    "success": False,
                    "message": f"{name} refused: unsaved edits (save=false)",
                    "staleBoard": {"reason": "kicad_execute save=false"},
                },
            )
        # The dispatcher's guard still checks edits left unsaved before this program.
        return {ALLOW_STALE_PARAM: True} if allow_stale else {}

    # -- calls ------------------------------------------------------------- #

    def validate(self, tool: ToolInfo, params: Dict[str, Any]) -> Dict[str, Any]:
        """Map kwarg spellings, check names/required/types, apply schema defaults."""
        props = tool.properties
        mapped: Dict[str, Any] = {}
        for key, value in params.items():
            if key not in props and key.endswith("_") and key[:-1] in props:
                key = key[:-1]
            mapped[key] = value
        if tool.schema is None:
            return mapped
        allow_extra = tool.schema.get("additionalProperties", False) is not False
        unknown = [k for k in mapped if k not in props]
        problems = []
        if unknown and not allow_extra:
            valid = ", ".join(py_name(p) for p in tool.ordered_params()) or "(none)"
            problems.append(
                f"unknown parameter(s) {', '.join(repr(py_name(k)) for k in unknown)}; "
                f"valid: {valid}"
            )
        missing = [r for r in tool.required if r not in mapped]
        if missing:
            problems.append(f"missing required {', '.join(py_name(m) for m in missing)}")
        if not problems:
            for name, spec in props.items():
                if name not in mapped and isinstance(spec, dict) and "default" in spec:
                    mapped[name] = spec["default"]
            mapped = _to_json_compatible(mapped)
            problems.extend(self._schema_errors(tool, mapped))
        if problems:
            raise KicadToolError(
                tool.name,
                "; ".join(problems) + f"\nSignature: {tool.signature()}",
                {"success": False, "message": "; ".join(problems)},
            )
        return mapped

    @staticmethod
    def _schema_errors(tool: ToolInfo, params: Dict[str, Any]) -> List[str]:
        try:
            import jsonschema  # type: ignore[import-untyped]  # optional deep type checks
        except ImportError:
            return []
        schema = dict(tool.schema or {})
        schema.pop("$schema", None)
        try:
            validator = jsonschema.Draft7Validator(schema)
            errors = sorted(validator.iter_errors(params), key=lambda e: list(e.path))
        except Exception:
            return []
        out = []
        for err in errors[:3]:
            where = ".".join(py_name(str(p)) for p in err.path) or "params"
            out.append(f"{where}: {err.message}")
        return out

    def call(
        self, name: str, params: Dict[str, Any], check: bool = True, images: bool = True
    ) -> Dict[str, Any]:
        self.check_deadline()
        if name in CODE_MODE_COMMANDS:
            raise KicadToolError(name, "cannot be called from inside kicad_execute")
        tool = self.catalog.get(name)
        if tool is None:
            hint = self.catalog.suggestions(name)
            raise KicadToolError(
                name,
                "unknown operation" + (f"; did you mean {', '.join(hint)}?" if hint else ""),
            )
        name = OP_ALIASES.get(name, name)
        params = dict(params)
        stale_options: Dict[str, Any] = {}
        if name in STALE_GUARDED_COMMANDS:
            # Handled here (the deferred save) and by the dispatcher's guard; not in every
            # catalog schema, so taken out before validation.
            for key in (ALLOW_STALE_PARAM, SAVE_FIRST_PARAM):
                if key in params:
                    stale_options[key] = params.pop(key)
        args = self.validate(tool, params)
        if name == "job_status":
            # The TypeScript job_status long-polls waitSeconds; here the worker waits.
            wait_sec = args.pop("waitSeconds", None)
            if wait_sec:
                return self.wait(str(args.get("jobId")), float(wait_sec))
        adapter = ARGUMENT_ADAPTERS.get(name)
        if adapter is not None:
            args = adapter(args)
        reload = self.is_reload(name, args)
        if name in STALE_GUARDED_COMMANDS:
            try:
                args.update(self.before_stale_guarded(name, args, stale_options))
            except KicadToolError as exc:
                self.failed += 1
                if check:
                    raise
                return {**exc.result, "errorDetails": exc.message}
        elif reload:
            pass  # discards the program's edits instead of saving them first (#113)
        elif self.needs_flush(name, args):
            self.flush(name)
        clamped = self.clamp_budget(name, args)
        board_before = getattr(self.iface, "board", None)
        if args.get("dryRun") is True and self.uses_board:
            # A dry run may reorder items it restores: record direct edits made so far, then
            # re-baseline after it so the reorder does not read as a change (#107).
            self.has_unsaved_edits()
        self.guard_file_before()
        deferred_before = self.deferred_saves

        previous = sys.gettrace()
        sys.settrace(None)  # nested commands run untraced (and at full speed)
        self.remove_guard.pause()  # commands detach and re-add items on purpose
        try:
            result = self.iface.handle_command(name, args)
        finally:
            self.remove_guard.resume()
            sys.settrace(previous)

        self.calls += 1
        self.by_command[name] += 1
        if not isinstance(result, dict):
            result = {"success": True, "value": result}
        if clamped:
            result["budgetClamped"] = clamped
        ok = result.get("success", True) is not False
        if not ok:
            self.failed += 1
        self.guard_file_after(name, result)
        if ok and name in _SAVING_COMMANDS and not args.get("filename"):
            self.pending = False
            self.saved = True
            self.file_guard = None
            self.take_baseline()
        board_after = getattr(self.iface, "board", None)
        if board_after is not board_before:
            self.namespace["board"] = board_after
            self.take_baseline()
        if ok and reload:
            self.after_reload(name)
        elif args.get("dryRun") is True and self.uses_board and ok:
            self.take_baseline()
        if self.deferred_saves > deferred_before:
            self.honest_save_flags(result)
        result = _strip_private(result)
        self.note_skipped(name, result)
        from utils import check_envelope, reply_shapes

        reply_shapes.observe(name, result)
        envelope = check_envelope.envelope(name, result)
        if envelope is not None and "check" not in result:
            result["check"] = envelope
        self.collect_images(result, images)
        broken = self.broken_reason(result)
        if broken:
            raise WorkerBroken(
                f"{name} showed that the KiCad worker's SWIG state is corrupted ({broken}); "
                "the program was stopped so it does not keep editing in a damaged process. "
                "The worker is restarted after this reply and the board re-opened from disk"
            )
        if check and not ok:
            message = str(result.get("message") or "failed")
            details = result.get("errorDetails")
            if details:
                message += f" ({str(details).strip().splitlines()[0][:300]})"
            raise KicadToolError(name, message, result)
        return result

    def honest_save_flags(self, result: Dict[str, Any]) -> None:
        """The operation's save was deferred: its reply must not say it was saved
        (MCP_ISSUES #123: cleanup_dangling said saved:true inside a save=false program)."""
        status = result.get("autoSave")
        if isinstance(status, dict) and status.get("deferred"):
            result.pop("autoSave", None)
        if result.get("saved") is True:
            result["saved"] = False
            result["savePending"] = (
                "written at the end of the program"
                if self.save_enabled
                else "in memory only: this program runs with save=false"
            )

    def note_skipped(self, name: str, result: Dict[str, Any]) -> None:
        """Requested items an operation skipped become a program warning (#87/#129)."""
        skipped = result.get("skipped")
        if not isinstance(skipped, dict) or result.get("success") is False:
            return
        counts = {k: v for k, v in skipped.items() if isinstance(v, int) and v}
        if counts:
            self.warnings.append(
                f"{name} skipped "
                + ", ".join(f"{n} {k}" for k, n in counts.items())
                + (f" ({result['warnings'][0]})" if result.get("warnings") else "")
            )

    # -- report / gates (TOKEN_AUDIT T2/T3, MCP_ISSUES #78) ----------------- #

    def report(self, name: str, data: Any, summary: Any) -> Dict[str, Any]:
        from utils.file_io import write_text_atomic
        from utils.reply_digest import REPORT_DIRNAME, _user_report_dir, find_project_dir

        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "report"
        project = find_project_dir(
            self._board_file() or "", getattr(self.iface, "_current_project_path", None) or ""
        )
        folder = project / REPORT_DIRNAME if project is not None else _user_report_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{slug}.json"
        text = json.dumps(_to_json_compatible(data), indent=1, default=_json_default)
        write_text_atomic(path, text + "\n", "\n")
        if summary is None:
            if isinstance(data, dict):
                summary = f"{len(data)} keys: " + ", ".join(list(map(str, data))[:8])
            elif isinstance(data, (list, tuple)):
                summary = f"{len(data)} items"
            else:
                summary = _trim(str(data), 200)
        return {"summary": summary, "path": str(path), "bytes": len(text)}

    def gates(self, specs: Any, top: int) -> "GateResults":
        from utils import check_envelope

        if isinstance(specs, (str, dict)):
            specs = [specs]
        lines: List[str] = []
        compact: List[Dict[str, Any]] = []
        for spec in specs or []:
            failure: Optional[str] = None
            env: Optional[Dict[str, Any]] = None
            try:
                label, op, params = check_envelope.resolve_gate(spec)
            except Exception as exc:
                label, op, params = str(spec), "", {}
                failure = str(exc)
            if failure is None:
                try:
                    result = self.call(op, params, check=False)
                except KicadToolError as exc:  # unknown operation, bad params
                    result = {"success": False, "message": exc.message}
                if result.get("success") is False:
                    failure = _trim(str(result.get("message") or "failed"), 200)
                else:
                    env = result.get("check") or check_envelope.envelope(op, result, top)
            line = check_envelope.gate_line(label, env, failure)
            lines.append(line)
            gate = {"gate": label, "op": op, "pass": line.startswith("PASS")}
            if env:
                gate.update({k: env.get(k) for k in ("errors", "warnings", "opens") if k in env})
                gate["top"] = list(env.get("top") or [])[:top]
            if failure:
                gate["error"] = failure
            compact.append(gate)
        passed = [g["gate"] for g in compact if g["pass"]]
        failed = [g["gate"] for g in compact if not g["pass"]]
        return GateResults(
            ok=not failed,
            summary=check_envelope.summarize_gates(lines),
            lines=lines,
            passed=passed,
            failed=failed,
            gates=compact,
        )

    # -- freshness at program start (MCP_ISSUES #113) ---------------------- #

    def sync_board(self) -> None:
        """Make every handler see iface.board, and reload a board whose file changed on disk
        while memory holds no unsaved edits, so a program never starts on a stale board."""
        iface = self.iface
        board = getattr(iface, "board", None)
        handlers = [
            getattr(iface, n, None)
            for n in ("board_commands", "routing_commands", "component_commands")
        ]
        if board is not None and any(
            h is not None and getattr(h, "board", board) is not board for h in handlers
        ):
            updater = getattr(iface, "_update_command_handlers", None)
            if callable(updater):
                updater()
                self.warnings.append(
                    "Some operations still held a previous board object; they now use the "
                    "loaded board"
                )
        if board is None or getattr(iface, "session_backend", None) == "ipc":
            return
        path = self._board_file()
        expected = getattr(iface, "_board_disk_signature", None)
        signer = getattr(iface, "_disk_signature", None)
        if not path or not expected or not callable(signer):
            return
        current = signer(path)
        if current is None or current[1] == expected[1]:
            return
        status = getattr(iface, "_last_auto_save_status", None) or {}
        if status.get("memChangesUnsaved"):
            self.warnings.append(
                "The board file changed on disk and memory holds unsaved edits: the program "
                "runs on the in-memory board (discard_or_reload loads the file)"
            )
            return
        loader = getattr(iface, "_safe_load_board", None)
        fresh = loader(path) if callable(loader) else None
        if fresh is None:
            return
        iface.board = fresh
        updater = getattr(iface, "_update_command_handlers", None)
        if callable(updater):
            updater()
        recorder = getattr(iface, "_record_board_signature", None)
        if callable(recorder):
            recorder()
        self.warnings.append(
            "The board file changed on disk since it was loaded (no unsaved edits in memory): "
            "reloaded it before the program ran"
        )

    def clamp_budget(self, name: str, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Cut a budgeted operation's time limit to the program's remaining time (minus
        BUDGET_RESERVE_SEC); returns {param, asked, used} when it was cut. Async calls
        return at once and are left alone."""
        spec = BUDGETED_COMMANDS.get(name)
        if spec is None or args.get("async"):
            return None
        key, default = spec
        try:
            asked = float(args.get(key, default))
        except (TypeError, ValueError):
            return None
        left = self.deadline - time.monotonic() - BUDGET_RESERVE_SEC
        if asked <= left:
            return None
        used = max(5.0, round(left, 1))
        args[key] = used
        return {"param": key, "asked": asked, "used": used, "why": "kicad_execute timeoutSec"}

    def broken_reason(self, result: Dict[str, Any]) -> Optional[str]:
        """Why the worker can no longer be used, if a command just showed it."""
        from utils.worker_health import SWIG_SYMPTOM, restart_reason

        reason = restart_reason(self.iface)
        if reason:
            return reason
        if result.get("success", True) is not False:
            return None
        text = " ".join(str(result.get(k) or "") for k in ("message", "errorDetails"))
        match = SWIG_SYMPTOM.search(text)
        return match.group(0) if match else None

    def wait(self, job_id: str, timeout: float) -> Dict[str, Any]:
        self.check_deadline()
        from utils.jobs import JOBS

        if JOBS.get(job_id) is None:
            raise KicadToolError(
                "wait",
                f"unknown worker job {job_id} (jobs started with async:true by the MCP "
                "server are not visible here; call the operation without async instead)",
            )
        remaining = max(0.0, self.deadline - time.monotonic())
        previous = sys.gettrace()
        sys.settrace(None)
        try:
            JOBS.wait(job_id, timeout=min(max(timeout, 0.0), remaining))
        finally:
            sys.settrace(previous)
        return self.call("job_status", {"jobId": job_id}, check=False)

    # -- checkpoints and the keep rule (spec section 1) --------------------- #

    def _untraced(self, fn: Callable[[], Any]) -> Any:
        previous = sys.gettrace()
        sys.settrace(None)
        self.remove_guard.pause()
        try:
            return fn()
        finally:
            self.remove_guard.resume()
            sys.settrace(previous)

    def checkpoint(self, label: Optional[str]) -> Dict[str, Any]:
        self.check_deadline()
        from commands.checkpoints import create_checkpoint

        try:
            res = self._untraced(lambda: create_checkpoint(self.iface, label))
        except (ValueError, LookupError, RuntimeError, OSError) as exc:
            raise KicadToolError("checkpoint", str(exc))
        self.checkpoints.append(res["id"])
        return res

    def revert(self, label: Optional[str]) -> Dict[str, Any]:
        self.check_deadline()
        from commands.checkpoints import revert_checkpoint

        key = label or (self.checkpoints[-1] if self.checkpoints else None)
        if not key:
            raise KicadToolError(
                "revert",
                "no checkpoint taken in this program: call kicad.checkpoint() first, or pass "
                "the label/id of a snapshot",
            )
        try:
            res = self._untraced(lambda: revert_checkpoint(self.iface, key))
        except (ValueError, LookupError, RuntimeError, OSError) as exc:
            raise KicadToolError("revert", str(exc))
        # The board was reloaded from the restored file: memory and disk agree.
        self.namespace["board"] = getattr(self.iface, "board", None)
        self.file_guard = None
        self.pending = False
        self.saved = True
        self.take_baseline()
        if not self.save_enabled:
            note = "revert wrote the checkpoint to the board file (that is how it reloads)"
            if note not in self.warnings:
                self.warnings.append(note)
        return res

    def measure(self, nets: Optional[List[str]], drc: bool, timeout: float) -> Dict[str, Any]:
        self.check_deadline()
        from utils.keep_rule import measure

        board = getattr(self.iface, "board", None)
        if board is None:
            raise KicadToolError("measure", "no board is loaded (open a project first)")
        path = self.iface._current_board_path()
        remaining = max(10.0, self.deadline - time.monotonic())
        return self._untraced(
            lambda: measure(board, path, nets, min(timeout, remaining), bool(drc))
        )

    def keep_if_better(
        self,
        fn: Callable[[], Any],
        kind: str,
        secondary: Any,
        label: Optional[str],
        before: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        from utils.keep_rule import KINDS, verdict

        if kind not in KINDS:
            raise KicadToolError("keep_if_better", 'kind must be "completion" or "quality"')
        if not callable(fn):
            raise KicadToolError("keep_if_better", "fn must be a callable (e.g. a lambda)")
        if before is None:
            before = self.measure(None, True, DEFAULT_KEEP_TIMEOUT_SEC)
        cp = self.checkpoint(label or f"keep-{kind}")
        try:
            value = fn()
        except Exception as exc:
            self.revert(cp["id"])
            return {
                "kept": False,
                "reason": f"the step raised {type(exc).__name__}: {exc}",
                "before": before,
                "after": None,
                "checkpoint": cp["id"],
            }
        after = self.measure(None, True, DEFAULT_KEEP_TIMEOUT_SEC)
        try:
            v = verdict(after, before, kind, secondary)
        except ValueError as exc:
            self.revert(cp["id"])
            raise KicadToolError("keep_if_better", str(exc))
        if not v["kept"]:
            self.revert(cp["id"])
        return {
            "kept": v["kept"],
            "reason": v["reason"],
            "delta": v["delta"],
            "before": before,
            "after": after,
            "checkpoint": cp["id"],
            "value": value,
        }

    # -- images ------------------------------------------------------------ #

    def add_image(self, data: str, mime: str) -> str:
        if len(self.images) >= self.max_images:
            self.images_dropped += 1
            return f"<image not returned: maxImages={self.max_images} reached>"
        self.images.append(KicadImage(data, mime))
        return f"<image {len(self.images)} ({mime}) returned with the reply>"

    def collect_images(self, result: Dict[str, Any], collect: bool) -> None:
        data = result.get("imageData")
        if not isinstance(data, str):
            return
        fmt = str(result.get("format", "png")).lower()
        if fmt == "svg":
            try:
                result["svg"] = base64.b64decode(data).decode("utf-8")
            except Exception:
                result["svg"] = data
            del result["imageData"]
            return
        if collect:
            mime = "image/jpeg" if fmt in ("jpg", "jpeg") else "image/png"
            result["imageData"] = self.add_image(data, mime)

    def show(self, image: Any) -> str:
        if isinstance(image, KicadImage):
            return self.add_image(image.data, image.mime)
        if isinstance(image, dict):
            data = image.get("imageData")
            if not isinstance(data, str) or data.startswith("<image"):
                raise ValueError(
                    "show(): the dict has no image data (images are returned automatically; "
                    "use kicad.call(name, params, images=False) to keep the data)"
                )
            fmt = str(image.get("format", "png")).lower()
            return self.add_image(data, "image/jpeg" if fmt in ("jpg", "jpeg") else "image/png")
        if isinstance(image, (str, Path)):
            path = Path(image)
            raw = path.read_bytes()
            mime = "image/jpeg" if path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
            return self.add_image(base64.b64encode(raw).decode("ascii"), mime)
        if isinstance(image, (bytes, bytearray)):
            mime = "image/jpeg" if bytes(image[:3]) == b"\xff\xd8\xff" else "image/png"
            return self.add_image(base64.b64encode(bytes(image)).decode("ascii"), mime)
        if hasattr(image, "save"):  # PIL.Image
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            return self.add_image(base64.b64encode(buf.getvalue()).decode("ascii"), "image/png")
        raise TypeError(f"show(): cannot show {type(image).__name__}")

    # -- namespace --------------------------------------------------------- #

    def build_namespace(self) -> Dict[str, Any]:
        out = self.output
        started = self.started

        def _print(*args: Any, sep: str = " ", end: str = "\n", **_: Any) -> None:
            out.write(sep.join(str(a) for a in args) + end)

        def _log(*args: Any) -> None:
            _print(f"[{time.monotonic() - started:6.1f}s]", *args)

        def _input(*_: Any) -> str:
            raise RuntimeError("input() is not available in kicad_execute")

        iface = self.iface

        def footprint(ref: str) -> Any:
            board = getattr(iface, "board", None)
            if board is None:
                raise KicadToolError("footprint", "no board is loaded (kicad.open_board first)")
            fp = board.FindFootprintByReference(str(ref))
            if fp is None:
                raise KicadToolError("footprint", f"no footprint {ref!r} on the board")
            return fp

        def save() -> Dict[str, Any]:
            status = self.flush("save()", explicit=True)
            return status or {"saved": False, "skipped": "nothing changed"}

        try:
            import pcbnew as pcbnew_module
        except Exception:  # pragma: no cover - the worker always has pcbnew
            pcbnew_module = None

        ns: Dict[str, Any] = {
            "__name__": "__kicad_execute__",
            "__builtins__": builtins,
            "kicad": KicadNamespace(self),
            "board": getattr(iface, "board", None),
            "pcbnew": pcbnew_module,
            "mm": _mm,
            "to_mm": _to_mm,
            "footprint": footprint,
            "save": save,
            "print": _print,
            "log": _log,
            "input": _input,
            "KicadToolError": KicadToolError,
            "json": json,
            "math": math,
            "re": re,
            "collections": collections,
            "args": self.args if self.args is not None else {},
        }
        if self.source_file:
            ns["__file__"] = self.source_file
        self.namespace = ns
        return ns


def _uses_board(tree: ast.AST) -> bool:
    names = {"board", "footprint", "pcbnew"}
    return any(isinstance(node, ast.Name) and node.id in names for node in ast.walk(tree))


def _error_info(exc: BaseException, code_lines: List[str]) -> Dict[str, Any]:
    if isinstance(exc, ExecutionTimeout):
        return {"type": "TimeoutError", "message": str(exc)}
    if isinstance(exc, WorkerBroken):
        return {"type": "WorkerBroken", "message": str(exc)}
    if isinstance(exc, SyntaxError) and exc.filename == CODE_FILENAME:
        source = (exc.text or "").rstrip()
        found: Dict[str, Any] = {
            "type": "SyntaxError",
            "message": f"{exc.msg} (line {exc.lineno})",
        }
        if source:
            found["traceback"] = f"line {exc.lineno}: {source}"
        return found
    frames = traceback.extract_tb(exc.__traceback__)
    user = [i for i, f in enumerate(frames) if f.filename == CODE_FILENAME]
    selected = [frames[i] for i in user]
    if user and not isinstance(exc, KicadToolError):
        selected += list(frames[user[-1] + 1 :])[-2:]  # where it failed outside the program
    lines = traceback.format_list(selected) + [f"{type(exc).__name__}: {exc}"]
    text = "".join(lines).replace(f'File "{CODE_FILENAME}", ', "")
    tail = text.rstrip().splitlines()[-15:]
    info: Dict[str, Any] = {"type": type(exc).__name__, "message": str(exc)}
    if tail:
        info["traceback"] = "\n".join(tail)
    if isinstance(exc, KicadToolError) and exc.result:
        compact = {k: v for k, v in exc.result.items() if k in ("message", "errorDetails")}
        if compact.get("errorDetails"):
            compact["errorDetails"] = _trim(str(compact["errorDetails"]), 600)
        info["operationResult"] = compact
    return info


class CodeModeCommands:
    """Handlers for kicad_search and kicad_execute."""

    def __init__(self, iface: Any, catalog: Optional[Catalog] = None) -> None:
        self.iface = iface
        self.catalog = catalog or Catalog(lambda: list(getattr(iface, "command_routes", {})))
        self.fingerprint: Callable[[Any], Optional[str]] = board_fingerprint
        self._active: Optional[_Run] = None

    # -- kicad_search ------------------------------------------------------ #

    def kicad_search(self, params: Dict[str, Any]) -> Dict[str, Any]:
        names = params.get("names")
        if isinstance(names, str):
            names = [names]
        detail = params.get("detail") if params.get("detail") in ("full", "shape") else "brief"
        try:
            limit = int(params["limit"]) if params.get("limit") is not None else None
        except (TypeError, ValueError):
            limit = None
        since = params.get("since")
        if since:
            from utils.changelog_index import since_text

            return {"success": True, "text": since_text(str(since), params.get("query"), limit)}
        text = self.catalog.search_text(
            query=params.get("query"), names=names, detail=detail, limit=limit
        )
        return {"success": True, "text": text}

    # -- kicad_execute ----------------------------------------------------- #

    def kicad_execute(self, params: Dict[str, Any]) -> Dict[str, Any]:
        mode = operating_mode()
        if mode != "write":
            return {
                "success": False,
                "message": (
                    f"kicad_execute is disabled in {mode} mode: programs can change the "
                    f"design. Set {OPERATING_MODE_ENV}=write to use it."
                ),
            }
        if self._active is not None:
            return {"success": False, "message": "kicad_execute cannot be nested"}
        code = params.get("code")
        source_file: Optional[str] = None
        if params.get("file"):
            if isinstance(code, str) and code.strip():
                return {"success": False, "message": "give code or file, not both"}
            code, source_file, problem = self._read_program(str(params["file"]))
            if problem:
                return {"success": False, "message": problem}
        if not isinstance(code, str) or not code.strip():
            return {
                "success": False,
                "message": "code (Python source) or file (path of a .py program) is required",
            }

        run = _Run(self, _run_options(params))
        run.source_file = source_file
        code_lines = code.splitlines()
        linecache.cache[CODE_FILENAME] = (
            len(code),
            None,
            [line + "\n" for line in code_lines],
            CODE_FILENAME,
        )
        value: Any = None
        has_value = False
        error: Optional[BaseException] = None

        self._active = run
        # Nested commands skip the board-file-changed note (#5n); this reply carries it.
        self.iface._in_code_mode = True
        had_instance_saver = "_auto_save_board" in vars(self.iface)
        previous_saver = vars(self.iface).get("_auto_save_board")
        snapshot_patch = _SnapshotDedup.install(self.iface)
        previous_trace = sys.gettrace()
        try:
            run.remove_guard.install()
            self.iface._auto_save_board = run.deferred_save
            try:
                tree = ast.parse(code, CODE_FILENAME)
                last_expr: Optional[ast.Expression] = None
                if tree.body and isinstance(tree.body[-1], ast.Expr):
                    last_expr = ast.Expression(tree.body.pop().value)
                module_code = compile(tree, CODE_FILENAME, "exec")
                expr_code = compile(last_expr, CODE_FILENAME, "eval") if last_expr else None
                run.uses_board = _uses_board(tree) or (
                    last_expr is not None and _uses_board(last_expr)
                )
                run.sync_board()
                ns = run.build_namespace()
                run.take_baseline()
                sys.settrace(run.tracer())
                try:
                    exec(module_code, ns)  # noqa: S102 - the point of the tool
                    if expr_code is not None:
                        value = eval(expr_code, ns)  # noqa: S307
                        has_value = value is not None
                finally:
                    sys.settrace(previous_trace)
                    run.remove_guard.uninstall()
                if "result" in ns:
                    value = ns["result"]
                    has_value = True
            except BaseException as exc:  # the worker must survive anything the code does
                error = exc
            # Save what the program changed, even when it failed part-way: in classic
            # mode every completed operation would already be on disk.
            try:
                run.flush("end")
            except Exception as exc:
                run.warnings.append(f"Final save failed: {exc}")
            if not run.save_enabled and run.pending:
                status = {
                    "saved": False,
                    "memChangesUnsaved": True,
                    "skipped": "kicad_execute save=false",
                }
                try:
                    self.iface._last_auto_save_status = status
                except Exception:
                    pass
                run.warnings.append(
                    "Board changes are in memory only (save=false): save_board writes them, "
                    "discard_or_reload drops them."
                )
        finally:
            sys.settrace(previous_trace)
            run.remove_guard.uninstall()
            if had_instance_saver:
                self.iface._auto_save_board = previous_saver
            else:
                try:
                    del self.iface._auto_save_board
                except AttributeError:
                    pass
            snapshot_patch.uninstall()
            self._active = None
            self.iface._in_code_mode = False

        try:
            from utils import reply_shapes

            reply_shapes.flush()
        except Exception:
            pass
        try:
            reply = self._reply(run, value, has_value, error, code_lines)
            if source_file:
                reply["file"] = source_file
            return reply
        finally:
            linecache.cache.pop(CODE_FILENAME, None)

    MAX_PROGRAM_BYTES = 1_000_000

    def _read_program(self, file: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """(source, resolved path, problem) of a program file; a relative path is tried
        against the loaded project's folder too."""
        path = Path(file).expanduser()
        if not path.is_absolute() and not path.exists():
            board_path = None
            try:
                board_path = self.iface._current_board_path()
            except Exception:
                pass
            if board_path:
                candidate = Path(board_path).parent / path
                if candidate.exists():
                    path = candidate
        if path.suffix.lower() != ".py":
            return None, None, f"file must be a .py program, not {file!r}"
        try:
            if path.stat().st_size > self.MAX_PROGRAM_BYTES:
                return None, None, f"{file} is larger than {self.MAX_PROGRAM_BYTES} bytes"
            return path.read_text(encoding="utf-8-sig"), str(path.resolve()), None
        except OSError as exc:
            return None, None, f"cannot read program file {file}: {exc}"

    def _reply(
        self,
        run: _Run,
        value: Any,
        has_value: bool,
        error: Optional[BaseException],
        code_lines: List[str],
    ) -> Dict[str, Any]:
        reply: Dict[str, Any] = {
            "success": error is None,
            "calls": run.calls,
            "mutated": run.mutated,
            "saved": run.saved,
            "elapsedSec": round(time.monotonic() - run.started, 2),
        }
        if run.calls:
            reply["operations"] = dict(run.by_command.most_common(8))
            if len(run.by_command) > 8:
                reply["operations"]["..."] = sum(run.by_command.values()) - sum(
                    reply["operations"].values()
                )
        if run.failed:
            reply["failedCalls"] = run.failed
        if has_value:
            try:
                text = json.dumps(value, default=_json_default)
            except (TypeError, ValueError) as exc:
                text = json.dumps(f"<result not serialisable: {exc}>")
            if len(text) > run.max_chars:
                reply["result"] = _trim(text, run.max_chars)
                reply["resultTruncated"] = len(text)
            else:
                reply["result"] = json.loads(text)
        stdout = run.output.text()
        if stdout:
            reply["stdout"] = _trim(stdout, run.max_chars)
        if run.images:
            reply["images"] = [{"data": i.data, "mimeType": i.mime} for i in run.images]
        if run.remove_guard.count:
            run.warnings.append(run.remove_guard.warning())
        try:
            from utils.wx_guard import via_width_calls

            via_calls = via_width_calls() - run.via_calls_at_start
        except Exception:
            via_calls = 0
        if via_calls:
            run.warnings.append(
                f"via.GetWidth() without a layer was called {via_calls} time(s): KiCad 10 vias "
                "are padstacks, so it returned the top-layer width; pass a layer, e.g. "
                "via.GetWidth(pcbnew.F_Cu) (MCP_ISSUES #112)"
            )
        if run.images_dropped:
            run.warnings.append(
                f"{run.images_dropped} image(s) not returned (maxImages={run.max_images})"
            )
        if run.warnings:
            reply["warnings"] = run.warnings
        if error is not None:
            info = _error_info(error, code_lines)
            reply["error"] = info
            reply["message"] = f"{info['type']}: {info['message']}".strip()
            if run.mutated:
                # A partial success, not "nothing happened": tell the bridge not to
                # flag it as a plain error (src/tools/failure-as-error.ts).
                reply["applied_count"] = (
                    sum(
                        n
                        for cmd, n in run.by_command.items()
                        if cmd in getattr(self.iface, "_BOARD_MUTATING_COMMANDS", ())
                    )
                    or 1
                )
        return reply


class _SnapshotDedup:
    """While a program runs, take the opt-in pre-mutation snapshot (KICAD_MCP_AUTO_SNAPSHOT)
    once per file instead of before every operation."""

    def __init__(self, module: Any, original: Callable) -> None:
        self.module = module
        self.original = original
        self.seen: set = set()

    @classmethod
    def install(cls, iface: Any) -> "_SnapshotDedup":
        module = sys.modules.get(type(iface).__module__)
        original = getattr(module, "maybe_auto_snapshot", None) if module else None
        patch = cls(module, original)
        if module is not None and callable(original):
            setattr(module, "maybe_auto_snapshot", patch)
        return patch

    def __call__(self, iface: Any, command: str, params: Dict[str, Any]) -> Optional[str]:
        try:
            from commands.snapshots import auto_snapshot_enabled, auto_snapshot_targets

            if not auto_snapshot_enabled():
                return None
            targets = {str(t) for t in auto_snapshot_targets(iface, command, params or {})}
        except Exception:
            targets = set()
        if not targets or targets <= self.seen:
            return None
        self.seen |= targets
        return self.original(iface, command, params)

    def uninstall(self) -> None:
        if self.module is not None and callable(self.original):
            setattr(self.module, "maybe_auto_snapshot", self.original)


def code_mode_routes(iface: Any) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    """Routes for KiCADInterface.command_routes."""
    commands = CodeModeCommands(iface)
    iface.code_mode_commands = commands
    try:
        from utils import rule_fingerprint, wx_guard

        wx_guard.install()  # no modal assert dialog can wedge the worker (#112)
        rule_fingerprint.install_job_start_note(iface)  # board + rules on job start (#86)
    except Exception as exc:  # pragma: no cover - best effort
        logger.debug(f"code mode guards not installed: {exc}")
    return {
        "kicad_search": commands.kicad_search,
        "kicad_execute": commands.kicad_execute,
    }
