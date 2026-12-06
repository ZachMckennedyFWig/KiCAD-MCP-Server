"""
Design rules command implementations for KiCAD interface
"""

import json
import logging
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pcbnew
from commands.routing import (
    persist_net_assignment_to_project,
    persist_netclass_to_project,
    register_membership_in_project_settings,
    resolve_board_net_name,
    set_net_class_in_memory,
)
from utils.kicad_cli import kicad_cli_not_found_message, resolve_kicad_cli
from utils.kicad_dru import (
    build_layer_constraint_rule,
    persist_layer_constraint_rule,
    resolve_dru_path,
    rule_name_for_layer,
)
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")


def _project_defines_class(pro_path: Optional[str], class_name: str) -> bool:
    """True when ``net_settings.classes`` in ``pro_path`` has ``class_name``."""
    import json

    if not pro_path or not os.path.isfile(pro_path):
        return False
    try:
        with open(pro_path, "r", encoding="utf-8") as handle:
            classes = (json.load(handle).get("net_settings") or {}).get("classes") or []
    except (OSError, ValueError, AttributeError):
        return False
    return any(isinstance(c, dict) and c.get("name") == class_name for c in classes)


class DesignRuleCommands:
    """Handles design rule checking and configuration"""

    def __init__(self, board: Optional[pcbnew.BOARD] = None):
        """Initialize with optional board instance"""
        self.board = board

    def set_design_rules(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Set design rules for the PCB"""
        try:
            if not self.board:
                return {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": "Load or create a board first",
                }

            design_settings = self.board.GetDesignSettings()

            # Convert mm to nanometers for KiCAD internal units
            scale = 1000000  # mm to nm

            # Set clearance
            if "clearance" in params:
                design_settings.m_MinClearance = int(params["clearance"] * scale)

            # KiCAD 9.0: Use SetCustom* methods instead of SetCurrent* (which were removed)
            # Track if we set any custom track/via values
            custom_values_set = False

            if "trackWidth" in params:
                design_settings.SetCustomTrackWidth(int(params["trackWidth"] * scale))
                custom_values_set = True

            # Via settings
            if "viaDiameter" in params:
                design_settings.SetCustomViaSize(int(params["viaDiameter"] * scale))
                custom_values_set = True
            if "viaDrill" in params:
                design_settings.SetCustomViaDrill(int(params["viaDrill"] * scale))
                custom_values_set = True

            # KiCAD 9.0: Activate custom track/via values so they become the current values
            if custom_values_set:
                design_settings.UseCustomTrackViaSize(True)

            # The custom track/via size is editor state: KiCad does not save it,
            # so on its own the "default" width and via were gone after a save
            # and reload. The saved defaults are the Default net class, which
            # lives in the .kicad_pro. Update it in memory and in the file, as
            # create_netclass does for its classes.
            warnings: List[str] = []
            default_props = {
                "track_width": params.get("trackWidth"),
                "via_diameter": params.get("viaDiameter"),
                "via_drill": params.get("viaDrill"),
            }
            if any(v is not None for v in default_props.values()):
                try:
                    default_class = design_settings.m_NetSettings.GetDefaultNetclass()
                    for key, setter in (
                        ("track_width", "SetTrackWidth"),
                        ("via_diameter", "SetViaDiameter"),
                        ("via_drill", "SetViaDrill"),
                    ):
                        value = default_props[key]
                        if value is not None:
                            getattr(default_class, setter)(int(value * scale))
                except Exception as exc:
                    warnings.append(f"Default net class not updated in memory: {exc}")
                pro_path = None
                try:
                    board_path = self.board.GetFileName()
                    if board_path:
                        pro_path = str(Path(board_path).with_suffix(".kicad_pro"))
                except Exception:
                    pro_path = None
                persist = persist_netclass_to_project(pro_path, "Default", default_props)
                if persist.get("warning"):
                    warnings.append(persist["warning"])

            # Set micro via settings (use properties - methods removed in KiCAD 9.0)
            if "microViaDiameter" in params:
                design_settings.m_MicroViasMinSize = int(params["microViaDiameter"] * scale)
            if "microViaDrill" in params:
                design_settings.m_MicroViasMinDrill = int(params["microViaDrill"] * scale)

            # Set minimum values
            if "minTrackWidth" in params:
                design_settings.m_TrackMinWidth = int(params["minTrackWidth"] * scale)
            if "minViaDiameter" in params:
                design_settings.m_ViasMinSize = int(params["minViaDiameter"] * scale)

            # KiCAD 9.0: m_ViasMinDrill removed - use m_MinThroughDrill instead
            if "minViaDrill" in params:
                design_settings.m_MinThroughDrill = int(params["minViaDrill"] * scale)

            if "minMicroViaDiameter" in params:
                design_settings.m_MicroViasMinSize = int(params["minMicroViaDiameter"] * scale)
            if "minMicroViaDrill" in params:
                design_settings.m_MicroViasMinDrill = int(params["minMicroViaDrill"] * scale)

            # KiCAD 9.0: m_MinHoleDiameter removed - use m_MinThroughDrill
            if "minHoleDiameter" in params:
                design_settings.m_MinThroughDrill = int(params["minHoleDiameter"] * scale)

            # KiCAD 9.0: Added hole clearance settings
            if "holeClearance" in params:
                design_settings.m_HoleClearance = int(params["holeClearance"] * scale)
            if "holeToHoleMin" in params:
                design_settings.m_HoleToHoleMin = int(params["holeToHoleMin"] * scale)

            # Build response with KiCAD 9.0 compatible properties
            # After UseCustomTrackViaSize(True), GetCurrent* returns the custom values
            response_rules = {
                "clearance": design_settings.m_MinClearance / scale,
                "trackWidth": design_settings.GetCurrentTrackWidth() / scale,
                "viaDiameter": design_settings.GetCurrentViaSize() / scale,
                "viaDrill": design_settings.GetCurrentViaDrill() / scale,
                "microViaDiameter": design_settings.m_MicroViasMinSize / scale,
                "microViaDrill": design_settings.m_MicroViasMinDrill / scale,
                "minTrackWidth": design_settings.m_TrackMinWidth / scale,
                "minViaDiameter": design_settings.m_ViasMinSize / scale,
                "minThroughDrill": design_settings.m_MinThroughDrill / scale,
                "minMicroViaDiameter": design_settings.m_MicroViasMinSize / scale,
                "minMicroViaDrill": design_settings.m_MicroViasMinDrill / scale,
                "holeClearance": design_settings.m_HoleClearance / scale,
                "holeToHoleMin": design_settings.m_HoleToHoleMin / scale,
                "viasMinAnnularWidth": design_settings.m_ViasMinAnnularWidth / scale,
            }

            result = {
                "success": True,
                "message": "Updated design rules",
                "rules": response_rules,
            }
            if warnings:
                result["warnings"] = warnings
            return result

        except Exception as e:
            logger.error(f"Error setting design rules: {str(e)}")
            return {
                "success": False,
                "message": "Failed to set design rules",
                "errorDetails": str(e),
            }

    def get_design_rules(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Get current design rules - KiCAD 9.0 compatible"""
        try:
            if not self.board:
                return {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": "Load or create a board first",
                }

            design_settings = self.board.GetDesignSettings()
            scale = 1000000  # nm to mm

            # Build rules dict with KiCAD 9.0 compatible properties
            rules = {
                # Core clearance and track settings
                "clearance": design_settings.m_MinClearance / scale,
                "trackWidth": design_settings.GetCurrentTrackWidth() / scale,
                "minTrackWidth": design_settings.m_TrackMinWidth / scale,
                # Via settings (current values from methods)
                "viaDiameter": design_settings.GetCurrentViaSize() / scale,
                "viaDrill": design_settings.GetCurrentViaDrill() / scale,
                # Via minimum values
                "minViaDiameter": design_settings.m_ViasMinSize / scale,
                "viasMinAnnularWidth": design_settings.m_ViasMinAnnularWidth / scale,
                # Micro via settings
                "microViaDiameter": design_settings.m_MicroViasMinSize / scale,
                "microViaDrill": design_settings.m_MicroViasMinDrill / scale,
                "minMicroViaDiameter": design_settings.m_MicroViasMinSize / scale,
                "minMicroViaDrill": design_settings.m_MicroViasMinDrill / scale,
                # KiCAD 9.0: Hole and drill settings (replaces removed m_ViasMinDrill and m_MinHoleDiameter)
                "minThroughDrill": design_settings.m_MinThroughDrill / scale,
                "holeClearance": design_settings.m_HoleClearance / scale,
                "holeToHoleMin": design_settings.m_HoleToHoleMin / scale,
                # Other constraints
                "copperEdgeClearance": design_settings.m_CopperEdgeClearance / scale,
                "silkClearance": design_settings.m_SilkClearance / scale,
            }

            return {"success": True, "rules": rules}

        except Exception as e:
            logger.error(f"Error getting design rules: {str(e)}")
            return {
                "success": False,
                "message": "Failed to get design rules",
                "errorDetails": str(e),
            }

    def set_layer_constraints(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Set per-layer minimum track width / clearance / via dimensions.

        Unlike ``set_design_rules`` (global board settings, mutated on the
        live ``pcbnew.BOARD``), per-layer constraints are not exposed by any
        pcbnew API — real KiCad 9+ per-layer rules are expressed in a
        project-scoped ``.kicad_dru`` custom-rules text file, sibling to the
        ``.kicad_pcb``, which ``kicad-cli pcb drc`` (and the GUI) picks up
        automatically. This writes a ``(rule "mcp_layer_constraint_<layer>"
        ...)`` block to that file — pure text, no live board mutation — so
        the constraint takes effect on the *next* DRC run (``run_drc`` /
        ``get_drc_violations``), not retroactively on data already computed.
        """
        try:
            if not self.board:
                return {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": "Load or create a board first",
                }

            layer = params.get("layer")
            if not layer:
                return {
                    "success": False,
                    "message": "Missing parameter",
                    "errorDetails": "layer is required",
                }

            # The layer name is interpolated into two quoted S-expression
            # tokens — (rule "mcp_layer_constraint_<layer>") and
            # (layer "<layer>") — so a quote, backslash or paren would both
            # corrupt the .kicad_dru and break the by-name lookup that a later
            # update relies on to find and replace this rule. Reject those
            # rather than write a file KiCad cannot parse. Deliberately not an
            # allowlist of known layer names: KiCad 10 reports "F.Silkscreen"
            # while ".kicad_dru" and kicad-cli also accept "F.SilkS", and user
            # layers can be renamed, so a strict check would reject valid input.
            if any(c in str(layer) for c in '"\\()\n\r'):
                return {
                    "success": False,
                    "message": "Invalid layer name",
                    "errorDetails": (
                        f"Layer name {layer!r} contains a character that cannot appear "
                        'in a .kicad_dru quoted token (one of: " \\ ( ) newline)'
                    ),
                }

            min_track_width = params.get("minTrackWidth")
            min_clearance = params.get("minClearance")
            min_via_diameter = params.get("minViaDiameter")
            min_via_drill = params.get("minViaDrill")

            if not any(
                v is not None
                for v in (min_track_width, min_clearance, min_via_diameter, min_via_drill)
            ):
                return {
                    "success": False,
                    "message": "No constraints provided",
                    "errorDetails": (
                        "Provide at least one of minTrackWidth, minClearance, "
                        "minViaDiameter, minViaDrill"
                    ),
                }

            try:
                board_path = self.board.GetFileName()
            except Exception:
                board_path = None
            dru_path = resolve_dru_path(board_path)

            rule_name = rule_name_for_layer(layer)
            rule_text = build_layer_constraint_rule(
                layer,
                min_track_width=min_track_width,
                min_clearance=min_clearance,
                min_via_diameter=min_via_diameter,
                min_via_drill=min_via_drill,
            )
            persist = persist_layer_constraint_rule(dru_path, rule_name, rule_text)

            if not persist.get("persisted"):
                return {
                    "success": False,
                    "message": "Failed to set layer constraints",
                    "errorDetails": persist.get("warning"),
                }

            return {
                "success": True,
                "message": f"Set layer constraints for {layer}",
                "layer": layer,
                "ruleName": rule_name,
                "druFile": persist["druFile"],
            }

        except Exception as e:
            logger.error(f"Error setting layer constraints: {str(e)}")
            return {
                "success": False,
                "message": "Failed to set layer constraints",
                "errorDetails": str(e),
            }

    def set_voltage_clearance_rules(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Clearance/creepage rules graded by working voltage between net classes.

        See ``utils.voltage_rules`` for the model and the KiCad behaviours it
        relies on. Writes a managed block at the end of the board's
        ``.kicad_dru``. A re-run replaces that block and leaves every other
        rule untouched.
        """
        from utils.voltage_rules import (
            VoltageRuleError,
            plan_rules,
            render_block,
            unsupported_kicad_message,
            write_rules,
        )

        try:
            # KiCad 8 has neither the creepage constraint nor hasNetclass(), and
            # it drops a .kicad_dru it cannot parse as a whole: writing the
            # block there would silently switch off the user's own rules too.
            try:
                build_version = pcbnew.GetBuildVersion()
            except Exception:
                build_version = None
            unsupported = unsupported_kicad_message(build_version)
            if unsupported:
                return {
                    "success": False,
                    "message": "KiCad version not supported",
                    "errorDetails": unsupported,
                    "kicadVersion": str(build_version),
                }

            board_path = params.get("boardPath")
            if not board_path and self.board:
                try:
                    board_path = self.board.GetFileName()
                except Exception:
                    board_path = None
            dru_path = resolve_dru_path(board_path)
            if not dru_path:
                return {
                    "success": False,
                    "message": "No board file",
                    "errorDetails": "Pass boardPath (a .kicad_pcb) or load a board that has been saved",
                }

            classes = params.get("classes") or []
            other = params.get("otherNetsVoltage", 0)
            try:
                plan = plan_rules(classes, params.get("spacing") or [], params.get("pairs"), other)
                names = [c["name"] for c in classes]
                block = render_block(
                    plan, names, exclude_unconnected=bool(params.get("excludeUnconnectedNets"))
                )
            except VoltageRuleError as exc:
                return {
                    "success": False,
                    "message": "Invalid voltage rules",
                    "errorDetails": str(exc),
                }

            # A rule naming a class the project doesn't define matches nothing,
            # and KiCad doesn't report it. Say so.
            warnings: List[str] = []
            pro_path = os.path.splitext(board_path)[0] + ".kicad_pro"
            defined: Optional[set] = None
            try:
                with open(pro_path, "r", encoding="utf-8") as f:
                    pro = json.load(f)
                defined = {c.get("name") for c in pro.get("net_settings", {}).get("classes", [])}
            except (OSError, ValueError):
                warnings.append(f"Could not read {pro_path} to check the class names")
            if defined is not None:
                missing = [n for n in names if n not in defined]
                if missing:
                    warnings.append(
                        "Not defined in the project, so their rules match nothing until they "
                        f"are created (create_netclass): {', '.join(missing)}"
                    )

            # kicad-cli 10.0.8 DRC crashes (SIGSEGV, no report) when a creepage
            # rule is active on a board with no Edge.Cuts outline.
            if any("creepage" in e for e in plan):
                try:
                    with open(board_path, "r", encoding="utf-8") as f:
                        has_outline = '(layer "Edge.Cuts")' in f.read()
                except OSError:
                    has_outline = True  # can't tell; don't warn on a guess
                if not has_outline:
                    warnings.append(
                        "The board has no Edge.Cuts outline. Creepage is measured along the "
                        "board, and kicad-cli DRC 10.0.8 crashes (SIGSEGV) on a creepage rule "
                        "without one. Add the outline before running DRC."
                    )

            if params.get("dryRun"):
                return {
                    "success": True,
                    "message": f"{len(plan)} rules planned (dry run, nothing written)",
                    "rules": plan,
                    "druText": block,
                    "warnings": warnings,
                }
            try:
                written = write_rules(dru_path, block)
            except VoltageRuleError as exc:
                return {"success": False, "message": "Rules not written", "errorDetails": str(exc)}

            return {
                "success": True,
                "message": (
                    f"Wrote {len(plan)} voltage rules to {written['druFile']}; "
                    "they apply from the next DRC run"
                ),
                "druFile": written["druFile"],
                "rules": plan,
                "warnings": warnings,
            }
        except Exception as e:
            logger.error(f"Error setting voltage rules: {str(e)}")
            return {
                "success": False,
                "message": "Failed to set voltage rules",
                "errorDetails": str(e),
            }

    def assign_net_to_class(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Assign an existing net to an existing net class.

        Mirrors ``RoutingCommands.create_netclass``'s dual-write shape: a
        best-effort in-memory ``NETINFO_ITEM.SetNetClass`` for the live SWIG
        session, plus a durable write to the project's
        ``net_settings.netclass_assignments`` (KiCad 7+ net-class membership
        lives in ``.kicad_pro``, not the ``.kicad_pcb`` the SWIG board save
        writes — same reasoning as issue #302).
        """
        try:
            if not self.board:
                return {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": "Load or create a board first",
                }

            net_name = params.get("net")
            class_name = params.get("netClass")

            if not net_name or not class_name:
                return {
                    "success": False,
                    "message": "Missing parameters",
                    "errorDetails": "net and netClass are both required",
                }

            netinfo = self.board.GetNetInfo()
            nets_map = netinfo.NetsByName()
            net_name = resolve_board_net_name(nets_map, net_name) or net_name
            if not nets_map.has_key(net_name):
                return {
                    "success": False,
                    "message": f"Net not found: {net_name}",
                    "errorDetails": f"'{net_name}' does not exist on the board",
                }
            net = nets_map[net_name]

            # KiCad 6/7 returns NETCLASSES with .Find; KiCad 9/10 returns a
            # dict-like netclasses_map. Same defensive lookup as create_netclass.
            net_classes = self.board.GetNetClasses()
            resolved = None
            if hasattr(net_classes, "Find"):
                resolved = net_classes.Find(class_name)
            else:
                try:
                    if class_name in net_classes:
                        resolved = net_classes[class_name]
                except Exception:
                    resolved = None

            pro_path = None
            try:
                board_path = self.board.GetFileName()
                if board_path and board_path.endswith(".kicad_pcb"):
                    pro_path = str(Path(board_path).with_suffix(".kicad_pro"))
            except Exception:
                pro_path = None

            # A headless LoadBoard does not always carry the project's classes,
            # so a class defined only in .kicad_pro counts as existing too.
            if resolved is None and not _project_defines_class(pro_path, class_name):
                return {
                    "success": False,
                    "message": f"Net class not found: {class_name}",
                    "errorDetails": f"Create it first with create_netclass (got '{class_name}')",
                }

            in_memory_warning = None
            try:
                # A class defined only in .kicad_pro has no live NETCLASS here;
                # the membership registration below covers it in memory.
                if resolved is not None:
                    set_net_class_in_memory(net, resolved)
            except Exception as exc:
                in_memory_warning = f"in-memory net class assignment failed: {exc}"
                logger.warning("assign_net_to_class: %s", in_memory_warning)

            persist = persist_net_assignment_to_project(pro_path, net_name, class_name)
            registration_warning = register_membership_in_project_settings(
                self.board, net_name, class_name, pro_path
            )

            warnings = [
                w for w in (in_memory_warning, registration_warning, persist.get("warning")) if w
            ]
            if in_memory_warning and not persist.get("persisted"):
                # Neither the live board nor the project file received the assignment.
                return {
                    "success": False,
                    "message": "Failed to assign net to class",
                    "errorDetails": "; ".join(warnings),
                }

            result = {
                "success": True,
                "message": f"Assigned net {net_name} to class {class_name}",
                "net": net_name,
                "netClass": class_name,
                "persisted": persist.get("persisted", False),
            }
            if persist.get("projectFile"):
                result["projectFile"] = persist["projectFile"]
            if warnings:
                result["warning"] = "; ".join(warnings)
            return result

        except Exception as e:
            logger.error(f"Error assigning net to class: {str(e)}")
            return {
                "success": False,
                "message": "Failed to assign net to class",
                "errorDetails": str(e),
            }

    def audit_via_nets(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Compare every via's net in the saved board with a reference board.

        ``reference`` is a board file or a git revision of the same file
        (``HEAD``, ``HEAD~1``, a sha). The board compared is the file on disk,
        because the failure this catches happens on save. See
        ``utils/via_audit.py``.
        """
        from utils.via_audit import audit_via_nets

        try:
            reference = params.get("reference")
            if not reference:
                return {
                    "success": False,
                    "message": "Failed: reference is required (a board file or a git revision)",
                }
            board_path = params.get("boardPath")
            note = None
            if not board_path:
                if not self.board or not self.board.GetFileName():
                    return {
                        "success": False,
                        "message": "Failed: no boardPath given and no saved board is loaded",
                    }
                board_path = self.board.GetFileName()
                note = (
                    "Compared the board file on disk; unsaved edits to the loaded board "
                    "are not included. Save first to audit them."
                )
            result = audit_via_nets(board_path, str(reference))
            if note and result.get("success"):
                result["note"] = note
            return result
        except Exception as e:
            logger.error(f"Error auditing via nets: {e}")
            return {"success": False, "message": "Failed to audit via nets", "errorDetails": str(e)}

    def check_clearance(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Check the measured clearance between two PCB items against the board's
        minimum clearance design rule.

        Items resolve to an axis-aligned bounding box (``GetBoundingBox()``) —
        the same AABB approximation ``check_courtyard_overlaps`` already uses
        for footprint-to-footprint checks. This is approximate for
        non-rectangular/angled items (e.g. a circular pad's bbox is its
        bounding square, an angled track's bbox is larger than the track
        itself), so it can read closer than the true clearance never further.
        It is a fast ad-hoc check, not a substitute for a full DRC run
        (``run_drc`` / ``get_drc_violations``), which uses KiCad's exact
        polygon-based clearance resolver.

        Item resolution supports ``id`` (item UUID) for any type, and
        ``reference`` for ``type: "component"``. Position-based lookup is not
        supported in this version — callers should query the item's UUID
        first (e.g. via ``query_traces`` / ``get_component_pads``).
        """
        try:
            if not self.board:
                return {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": "Load or create a board first",
                }

            item1_spec = params.get("item1")
            item2_spec = params.get("item2")
            if not item1_spec or not item2_spec:
                return {
                    "success": False,
                    "message": "Missing parameters",
                    "errorDetails": "item1 and item2 are both required",
                }

            item1, err1 = self._resolve_clearance_item(item1_spec)
            if err1:
                return {
                    "success": False,
                    "message": "Could not resolve item1",
                    "errorDetails": err1,
                }
            item2, err2 = self._resolve_clearance_item(item2_spec)
            if err2:
                return {
                    "success": False,
                    "message": "Could not resolve item2",
                    "errorDetails": err2,
                }

            scale = 1000000  # nm to mm
            distance_mm = self._bbox_gap_nm(item1.GetBoundingBox(), item2.GetBoundingBox()) / scale

            required_mm = self.board.GetDesignSettings().m_MinClearance / scale

            return {
                "success": True,
                "actualClearance": round(distance_mm, 6),
                "requiredClearance": round(required_mm, 6),
                "meetsRequirement": distance_mm >= required_mm,
                "unit": "mm",
            }

        except Exception as e:
            logger.error(f"Error checking clearance: {str(e)}")
            return {
                "success": False,
                "message": "Failed to check clearance",
                "errorDetails": str(e),
            }

    def _resolve_clearance_item(self, spec: Dict[str, Any]) -> Tuple[Optional[Any], Optional[str]]:
        """Resolve a ``check_clearance`` item spec to a board item.

        Returns ``(item, None)`` on success or ``(None, error_message)`` on
        failure. Supports ``id`` (UUID, any type) and ``reference``
        (``type: "component"`` only).
        """
        item_type = spec.get("type")
        item_id = spec.get("id")
        reference = spec.get("reference")

        if item_type == "component":
            if reference:
                fp = self.board.FindFootprintByReference(reference)
                if fp:
                    return fp, None
                return None, f"component '{reference}' not found"
            if item_id:
                for fp in self.board.GetFootprints():
                    if fp.m_Uuid.AsString() == item_id:
                        return fp, None
                return None, f"component with id '{item_id}' not found"
            return None, "component requires 'reference' or 'id'"

        if item_type in ("track", "via"):
            if not item_id:
                return None, f"{item_type} requires 'id' (position lookup is not supported)"
            for track in self.board.GetTracks():
                if track.m_Uuid.AsString() == item_id:
                    return track, None
            return None, f"{item_type} with id '{item_id}' not found"

        if item_type == "pad":
            if not item_id:
                return None, "pad requires 'id' (position lookup is not supported)"
            for fp in self.board.GetFootprints():
                for pad in fp.Pads():
                    if pad.m_Uuid.AsString() == item_id:
                        return pad, None
            return None, f"pad with id '{item_id}' not found"

        if item_type == "zone":
            if not item_id:
                return None, "zone requires 'id' (position lookup is not supported)"
            for zone in self.board.Zones():
                if zone.m_Uuid.AsString() == item_id:
                    return zone, None
            return None, f"zone with id '{item_id}' not found"

        return None, f"unknown item type: {item_type!r}"

    @staticmethod
    def _bbox_gap_nm(box1: Any, box2: Any) -> float:
        """Edge-to-edge gap (nm) between two pcbnew ``BOX2I`` bounding boxes.

        Returns 0 when the boxes overlap or touch.
        """
        dx = max(0, max(box1.GetLeft() - box2.GetRight(), box2.GetLeft() - box1.GetRight()))
        dy = max(0, max(box1.GetTop() - box2.GetBottom(), box2.GetTop() - box1.GetBottom()))
        return math.hypot(dx, dy)

    def run_drc(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Run Design Rule Check using kicad-cli.

        Output is compact by default (MCP_ISSUES Q5): ``detail`` = "summary"
        (counts by type/severity + the first ``limit`` items with coordinates),
        "items" (every matching item, compact) or "full" (adds the legacy
        ``violations`` list with item UUIDs). ``ignore`` takes violation-type
        globs (``silk_*``); ``nets``/``refs``/``region`` narrow the view. Every
        response carries a ``delta`` (new/resolved) against the previous run on
        the same board, and ``rules`` says which project rules were applied.
        """
        import json
        import platform
        import shutil
        import subprocess
        import tempfile

        from utils import check_summary, drc_summary

        stage_dir = None
        try:
            # kicad-cli checks the saved file, so no board needs to be loaded: boardPath or
            # projectPath name the file (Part 3 #1: this used to refuse "No board is loaded").
            board_file, board_in_memory, refusal = self._drc_board_file(params)
            if refusal:
                return refusal

            # Output shaping (MCP_ISSUES Q5): detail level, limit and view filters.
            check_opts = {
                key: params.get(key)
                for key in ("detail", "limit", "ignore", "nets", "refs", "region", "severity")
            }
            try:
                check_summary.parse_detail_params(check_opts)
                # region: a box ({x1,y1,x2,y2} or {x0,y0,x1,y1}) or a half-plane like "y<100".
                region_box = drc_summary.parse_region_spec(check_opts["region"])
                check_opts["region"] = (
                    drc_summary.region_as_dict(region_box) if region_box else None
                )
                summary_opts = self._drc_summary_options(params)
            except ValueError as exc:
                return {"success": False, "message": f"Invalid parameter: {exc}"}

            report_path = params.get("reportPath")
            # Caller-overridable timeout (seconds). Defaults to 600s for big boards
            # but smaller MCP transport budgets (e.g. 120s) can lower it explicitly.
            try:
                timeout_sec = int(params.get("timeoutSec", 600))
            except (TypeError, ValueError):
                timeout_sec = 600
            timeout_sec = max(10, min(timeout_sec, 1800))  # clamp to [10, 1800]

            if not board_file or not os.path.exists(board_file):
                return {
                    "success": False,
                    "message": "Board file not found",
                    "errorDetails": "Cannot run DRC without a saved board file",
                }

            # Find kicad-cli executable
            kicad_cli = self._find_kicad_cli()
            if not kicad_cli:
                return {
                    "success": False,
                    "message": kicad_cli_not_found_message(),
                }

            # Principle 9: check against the project's own .kicad_pro/.kicad_dru,
            # even for a board copied away from (or renamed apart from) its project.
            check_file, stage_dir, rules = self._resolve_drc_project(
                board_file, params.get("projectPath"), bool(params.get("schematicParity", False))
            )

            # Create temporary JSON output file
            with tempfile.NamedTemporaryFile(
                mode="w", newline="", suffix=".json", delete=False
            ) as tmp:
                json_output = tmp.name

            try:
                # Build command
                cmd = [
                    kicad_cli,
                    "pcb",
                    "drc",
                    "--format",
                    "json",
                    "--output",
                    json_output,
                    "--units",
                    "mm",
                ]
                refill_requested = bool(params.get("refillZones", True))
                refill_supported = (
                    self._cli_supports_refill(kicad_cli) if refill_requested else False
                )
                drc_flags = self._drc_flags(params, refill_supported)
                cmd += drc_flags
                cmd.append(check_file)

                logger.info(f"Running DRC command (timeout={timeout_sec}s): {' '.join(cmd)}")

                # Run DRC. subprocess.run kills the child on TimeoutExpired.
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    stdin=subprocess.DEVNULL,
                    creationflags=windows_no_console_flags(),
                )

                if result.returncode != 0:
                    details = self._cli_error_details(result)
                    logger.error(f"DRC command failed: {details}")
                    return {
                        "success": False,
                        "message": "DRC command failed",
                        "errorDetails": details,
                    }

                notes = []
                warnings = []
                zones_refilled = refill_requested and refill_supported
                if zones_refilled:
                    notes.append(
                        "Zones were refilled for this check only; the refilled copper was not "
                        "saved. Exports plot the saved fills, so run refill_zones and save the "
                        "board before exporting."
                    )
                elif refill_requested:
                    notes.append(
                        "This kicad-cli has no --refill-zones (it arrived in KiCad 10), so DRC "
                        "checked the zone fills saved in the board file."
                    )
                if params.get("schematicParity", False):
                    sch = os.path.splitext(check_file)[0] + ".kicad_sch"
                    out = (result.stdout or "") + (result.stderr or "")
                    if "Failed to fetch schematic netlist" in out or not os.path.exists(sch):
                        warnings.append(
                            "Schematic parity did not run: kicad-cli could not load the "
                            f"schematic ({os.path.basename(sch)} next to the board). Zero parity "
                            "issues here does not mean board and schematic agree."
                        )

                # Read JSON output
                with open(json_output, "r", encoding="utf-8") as f:
                    drc_data = json.load(f)

                violations, violation_counts, severity_counts, category_counts = (
                    self._parse_drc_report(drc_data)
                )

                # Determine where to save the violations file
                board_dir = os.path.dirname(board_file)
                board_name = os.path.splitext(os.path.basename(board_file))[0]
                violations_file = os.path.join(board_dir, f"{board_name}_drc_violations.json")

                # Always save violations to JSON file (for large result sets)
                with open(violations_file, "w", encoding="utf-8", newline="") as f:
                    json.dump(
                        {
                            "board": board_file,
                            "timestamp": drc_data.get("date", "unknown"),
                            "total_violations": len(violations),
                            "violation_counts": violation_counts,
                            "severity_counts": severity_counts,
                            "category_counts": category_counts,
                            "violations": violations,
                        },
                        f,
                        indent=2,
                    )

                # Save text report if requested
                if report_path:
                    report_path = os.path.abspath(os.path.expanduser(report_path))
                    report_dir = os.path.dirname(report_path)
                    if report_dir:
                        os.makedirs(report_dir, exist_ok=True)
                    cmd_report = [
                        kicad_cli,
                        "pcb",
                        "drc",
                        "--format",
                        "report",
                        "--output",
                        report_path,
                        "--units",
                        "mm",
                        *drc_flags,
                        check_file,
                    ]
                    report_result = subprocess.run(
                        cmd_report,
                        capture_output=True,
                        text=True,
                        timeout=timeout_sec,
                        stdin=subprocess.DEVNULL,
                        creationflags=windows_no_console_flags(),
                    )
                    if report_result.returncode != 0:
                        details = self._cli_error_details(report_result)
                        logger.error(f"DRC report export failed: {details}")
                        return {
                            "success": False,
                            "message": "DRC report export failed",
                            "errorDetails": details,
                        }

                normalized = [
                    check_summary.normalize_violation(raw, category)
                    for category in self.DRC_REPORT_CATEGORIES
                    for raw in (drc_data.get(category, []) or [])
                ]
                compact = check_summary.build_check_response(
                    "drc", board_file, normalized, check_opts
                )
                delta = compact["delta"]
                message = f"Found {len(violations)} DRC violations"
                if not delta.get("firstRun"):
                    message += (
                        f" ({delta['newCountAll']} new, {delta['resolvedCountAll']} resolved)"
                    )

                response = {
                    "success": True,
                    "message": message,
                    "summary": {
                        "total": len(violations),
                        "by_severity": severity_counts,
                        "by_type": violation_counts,
                        "by_category": category_counts,
                    },
                    "zonesRefilled": zones_refilled,
                    "notes": notes,
                    "warnings": warnings,
                    "rules": rules,
                    "violationsFile": violations_file,
                    "reportPath": report_path if report_path else None,
                    **compact,
                }
                if compact["detail"] == "full":
                    # Legacy shape (same as the violations file), for callers that
                    # read the list directly.
                    response["violations"] = violations
                self._shape_drc_summary(
                    response,
                    normalized,
                    check_opts,
                    summary_opts,
                    zones_refilled,
                    params,
                    board=self.board if board_in_memory else None,
                )
                if board_in_memory:
                    self._add_via_in_pad(response)
                if not board_in_memory:
                    response["checkedFile"] = board_file
                    notes.append(
                        "No board loaded for this file: DRC checked the saved "
                        f"{os.path.basename(board_file)} (the standards profile check, which "
                        "needs the board in memory, was skipped)."
                    )
                # Items sharing a UUID make DRC messages name the wrong copy (#18).
                try:
                    from utils.uuid_audit import scan_file

                    dup = scan_file(board_file)
                except Exception as exc:  # never fail a DRC over this check
                    logger.debug(f"duplicate-uuid scan failed: {exc}")
                    dup = None
                if dup:
                    response["duplicateUuids"] = dup
                    warnings.append(dup["message"])
                # Project standards profile (MCP_ISSUES §2.9): its violations ride
                # along with every DRC, so each edit's delta includes them.
                if params.get("standards", True) and board_in_memory:
                    try:
                        from commands.standards import standards_for_drc

                        standards = standards_for_drc(self.board, board_file, params)
                        if standards is not None:
                            response["standards"] = standards
                    except Exception as exc:
                        warnings.append(f"Standards profile check failed: {exc}")
                return response

            finally:
                # Clean up temp JSON file
                if os.path.exists(json_output):
                    os.unlink(json_output)

        except subprocess.TimeoutExpired:
            logger.error(f"DRC command timed out after {timeout_sec}s")
            return {
                "success": False,
                "message": "DRC command timed out",
                "errorDetails": (
                    f"Command took longer than {timeout_sec} seconds; "
                    "raise timeoutSec param for very large boards"
                ),
            }
        except Exception as e:
            logger.error(f"Error running DRC: {str(e)}")
            return {
                "success": False,
                "message": "Failed to run DRC",
                "errorDetails": str(e),
            }
        finally:
            if stage_dir:
                shutil.rmtree(stage_dir, ignore_errors=True)

    def _drc_board_file(
        self, params: Dict[str, Any]
    ) -> Tuple[Optional[str], bool, Optional[Dict[str, Any]]]:
        """(board file to check, whether it is the board in memory, refusal).

        ``boardPath`` wins; with no board loaded, ``projectPath`` (a .kicad_pro or its
        directory) names the board next to it; else the loaded board's file.
        """
        loaded = None
        if self.board:
            try:
                loaded = self.board.GetFileName() or None
            except Exception:
                loaded = None
        target = params.get("boardPath")
        if not target and not loaded and params.get("projectPath"):
            try:
                target = self._board_for_project(str(params["projectPath"]))
            except ValueError as exc:
                return None, False, {"success": False, "message": str(exc)}
        target = target or loaded
        if not target:
            return (
                None,
                False,
                {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": (
                        "Load a board, or pass boardPath (a .kicad_pcb) or projectPath (a "
                        ".kicad_pro or its directory): run_drc checks the saved file with "
                        "kicad-cli and needs no board in memory"
                    ),
                },
            )
        target = os.path.abspath(os.path.expanduser(str(target)))
        same = bool(loaded) and os.path.normcase(os.path.abspath(loaded)) == os.path.normcase(
            target
        )
        return target, same, None

    @staticmethod
    def _board_for_project(project_path: str) -> str:
        """The .kicad_pcb of a project (.kicad_pro file or a directory holding one)."""
        import glob

        pp = os.path.abspath(os.path.expanduser(project_path))
        if os.path.isdir(pp):
            pros = sorted(glob.glob(os.path.join(pp, "*.kicad_pro")))
            if len(pros) == 1:
                pp = pros[0]
            else:
                pcbs = sorted(glob.glob(os.path.join(pp, "*.kicad_pcb")))
                if len(pcbs) == 1:
                    return pcbs[0]
                raise ValueError(
                    f"projectPath {pp} holds {len(pros)} .kicad_pro and {len(pcbs)} .kicad_pcb "
                    "files; pass boardPath"
                )
        if pp.endswith((".kicad_pro", ".kicad_sch", ".kicad_pcb")):
            pcb = os.path.splitext(pp)[0] + ".kicad_pcb"
            if os.path.isfile(pcb):
                return pcb
            raise ValueError(f"no board {os.path.basename(pcb)} next to {pp}; pass boardPath")
        raise ValueError(f"projectPath not found or not a KiCad project: {pp}")

    @staticmethod
    def _drc_summary_options(params: Dict[str, Any]) -> Dict[str, Any]:
        """Validated run_drc options for the type/net/region summary (see utils.drc_summary)."""
        from utils import drc_summary

        def num(key: str, default: Optional[float]) -> Optional[float]:
            raw = params.get(key)
            if raw is None:
                return default
            try:
                val = float(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be a number")
            if val < 0:
                raise ValueError(f"{key} must be >= 0")
            return val

        pour_nets = params.get("pourNets")
        if isinstance(pour_nets, str):
            pour_nets = [n.strip() for n in pour_nets.split(",") if n.strip()]
        per_type = num("perType", None)
        list_pairs = num("listPairs", None)
        group = params.get("groupUnconnectedByNet")
        region = params.get("region")
        return {
            "perType": int(per_type) if per_type is not None else None,
            "listPairs": int(list_pairs) if list_pairs is not None else None,
            "groupUnconnectedByNet": None if group is None else bool(group),
            "pourNets": list(pour_nets) if pour_nets else None,
            "finePitchMm": num("finePitchMm", drc_summary.DEFAULT_FINE_PITCH_MM),
            "pourBridgeMm": num("pourBridgeMm", drc_summary.DEFAULT_POUR_BRIDGE_MM),
            "regionText": region if isinstance(region, str) else None,
        }

    # Summary-view defaults: examples over all violation types (``limit`` overrides), real
    # missing connections listed (``listPairs`` overrides), entries per delta list.
    SUMMARY_EXAMPLES = 8
    SUMMARY_PAIRS = 5
    SUMMARY_DELTA_ITEMS = 3
    SUMMARY_TOP_NETS = 10

    def _shape_drc_summary(
        self,
        response: Dict[str, Any],
        normalized: List[Dict[str, Any]],
        check_opts: Dict[str, Any],
        opts: Dict[str, Any],
        zones_refilled: bool,
        params: Dict[str, Any],
        board: Any = "loaded",
    ) -> None:
        """Summary-first run_drc reply (the BC_Player drc_sum.py as tool options).

        detail=summary replaces the flat one-line item list with ``byType`` (count, severity,
        message and the first items of each type, ``limit`` examples in all, round-robin) and
        adds ``unconnected`` (missing connections by net, split into real leftovers and
        pour-dependent gaps, plus the first ``listPairs`` real ones as text lines). The other
        detail levels keep their lists and get ``unconnected`` only when asked for.
        """
        from utils import check_summary, drc_summary

        detail = response.get("detail", "summary")
        summary_view = detail == "summary"
        group = opts["groupUnconnectedByNet"]
        list_pairs = opts["listPairs"]
        if group is None:
            group = summary_view or bool(list_pairs)
        if list_pairs is None:
            list_pairs = self.SUMMARY_PAIRS if summary_view else 0
        view, _ = check_summary.filter_violations(normalized, check_opts)
        unconnected = [v for v in view if drc_summary.is_unconnected(v)]
        the_board = self.board if board == "loaded" else board
        is_cross = self._cross_board_test(the_board)
        if is_cross is not None:
            # MCP_ISSUES #70: the cable gaps of a panel are not real opens (whole report)
            all_unc = [v for v in normalized if drc_summary.is_unconnected(v)]
            n_cross = sum(1 for v in all_unc if is_cross(v))
            summary = response.get("summary")
            if isinstance(summary, dict):
                summary["realOpens"] = len(all_unc) - n_cross
                summary["crossesBoards"] = n_cross
        self._note_unconnected_cap(response, normalized, the_board)
        if group:
            ctx = None
            if unconnected:
                ctx = drc_summary.collect_pour_context(
                    self.board if board == "loaded" else board,
                    unconnected,
                    zones_refilled=zones_refilled,
                )
            response["unconnected"] = drc_summary.summarize_unconnected(
                unconnected,
                ctx,
                opts["pourNets"],
                opts["finePitchMm"],
                opts["pourBridgeMm"],
                list_pairs,
                top_nets=self.SUMMARY_TOP_NETS if summary_view else None,
                is_cross=is_cross,
            )
            u = response["unconnected"]
            if u["total"]:
                n_cross = u["crossesBoards"]["count"]
                response["message"] += (
                    f"; {u['total']} unconnected in view ({u['real']['count']} real, "
                    f"{u['pourDependent']['count']} pour-dependent"
                    + (f", {n_cross} between board outlines (by design)" if n_cross else "")
                    + ")"
                )
            if ctx is None and unconnected:
                response["unconnected"]["note"] = (
                    "Board zones/pad pitches were unavailable, so pour-dependent gaps are only "
                    "recognised with finePitchMm: 0."
                )
        if opts.get("regionText") and (response.get("filters") or {}).get("region"):
            response["filters"]["region"] = opts["regionText"]
        if not summary_view:
            return
        limit = params.get("limit")
        examples = self.SUMMARY_EXAMPLES if limit is None else max(0, int(limit))
        others = [v for v in view if not drc_summary.is_unconnected(v)]
        response["byType"] = drc_summary.by_type_summary(others, examples, opts["perType"])
        for key in ("items", "itemsShown", "itemsTruncated"):
            response.pop(key, None)
        # The unfiltered totals (legacy ``summary``); per-type counts are in ``counts``.
        legacy = response.get("summary") or {}
        response["summary"] = {
            "total": legacy.get("total"),
            "by_category": legacy.get("by_category"),
        }
        for key in ("realOpens", "crossesBoards", "unconnectedCapped", "boardUnconnected"):
            if key in legacy:
                response["summary"][key] = legacy[key]
        # The delta's lists stay short and compact here; detail "items" lists them all.
        delta = response.get("delta") or {}
        for key in ("new", "resolved"):
            entries = delta.get(key)
            if not isinstance(entries, list):
                continue
            if len(entries) > self.SUMMARY_DELTA_ITEMS:
                entries = entries[: self.SUMMARY_DELTA_ITEMS]
                delta[key + "Truncated"] = True
            delta[key] = [self._compact_delta_entry(v) for v in entries]

    @staticmethod
    def _note_unconnected_cap(response: Dict[str, Any], normalized: Any, board: Any) -> None:
        """kicad-cli lists at most 499 unconnected items (MCP_ISSUES #104): say so, with the
        board connectivity count, instead of passing a floor off as the count."""
        from utils import drc_summary, route_audit

        n = sum(1 for v in normalized if drc_summary.is_unconnected(v))
        summary = response.get("summary")
        if n < route_audit.UNCONNECTED_REPORT_CAP or not isinstance(summary, dict):
            return
        summary["unconnectedCapped"] = True
        count = route_audit.board_unconnected_count(board)
        if count is not None:
            summary["boardUnconnected"] = count
        response.setdefault("warnings", []).append(
            f"kicad-cli stopped listing unconnected items at {n}: the count is a floor"
            + (f"; board connectivity says {count}" if count is not None else "")
        )

    @staticmethod
    def _cross_board_test(board: Any):
        """``violation -> bool``: a missing connection between two board outlines (MCP_ISSUES
        #70; utils.board_outlines), or None when nothing can cross (no board in memory, a
        single outline and no crossBoardNets setting)."""
        if board is None:
            return None
        try:
            import pcbnew

            from utils.board_outlines import (
                OutlineIndex,
                configured_cross_board_nets,
                violation_crosses_boards,
            )

            index = OutlineIndex.for_board(board, pcbnew)
            configured: List[str] = []
            if not index.multi:
                configured, _ = configured_cross_board_nets(board)
                if not configured:
                    return None  # one board: nothing crosses
        except Exception as exc:  # never fail a DRC over this
            logger.debug(f"cross-board test unavailable: {exc}")
            return None
        cache: Dict[int, bool] = {}

        def is_cross(v: Dict[str, Any]) -> bool:
            key = id(v)
            if key not in cache:
                try:
                    cache[key] = violation_crosses_boards(v, index, board, configured)
                except Exception:
                    cache[key] = False
            return cache[key]

        return is_cross

    def _add_via_in_pad(self, response: Dict[str, Any]) -> None:
        """``summary.viaInPad``: vias inside SMD pads of the loaded board (MCP_ISSUES #48).

        DRC passes a same-net via in a pad silently; the count rides along with every run.
        Read from the board in memory (one pass over vias and pads); a failure only adds a
        note.
        """
        from utils import via_in_pad

        try:
            vip = via_in_pad.summary(via_in_pad.scan_board(self.board))
        except Exception as exc:  # never fail a DRC over this count
            logger.debug(f"via-in-pad count failed: {exc}")
            return
        summary = response.get("summary")
        if isinstance(summary, dict):
            summary["viaInPad"] = vip
        if vip.get("flagged"):
            response[
                "message"
            ] += f"; {vip['flagged']} via(s) in SMD pads ({vip['drillInside']} drill inside)"

    @staticmethod
    def _compact_delta_entry(v: Dict[str, Any]) -> Dict[str, Any]:
        """``{type, at, items}`` for a delta entry in the summary view."""
        out: Dict[str, Any] = {"type": v.get("type")}
        loc = v.get("location") or {}
        if "x" in loc:
            out["at"] = [loc.get("x"), loc.get("y")]
        items = v.get("items") or []
        out["items"] = [it.get("description", "") if isinstance(it, dict) else it for it in items]
        return out

    @staticmethod
    def _resolve_drc_project(
        board_file: str, project_path: Optional[str] = None, with_schematic: bool = False
    ) -> Tuple[str, Optional[str], Dict[str, Any]]:
        """Pick the project whose rules DRC must use (MCP_ISSUES principle 9).

        kicad-cli only loads ``<board stem>.kicad_pro`` (and the ``.kicad_dru``
        of the same stem) from the board's directory. A board that was copied
        or renamed away from its project was therefore checked against KiCad's
        default rules without any warning. Resolution:

        1. ``project_path`` (a ``.kicad_pro`` or a directory holding one);
        2. the board's own ``<stem>.kicad_pro``;
        3. the only ``.kicad_pro`` in the board's directory.

        When the chosen project's stem differs from the board's, the board is
        staged into a temp dir under the project's stem together with the
        project's ``.kicad_pro``/``.kicad_dru`` (and schematics, for parity).
        Returns (file to check, staging dir or None, rules info for the caller).
        """
        import glob
        import shutil
        import tempfile

        board = os.path.abspath(board_file)
        board_dir = os.path.dirname(board)
        stem = os.path.splitext(os.path.basename(board))[0]
        own_pro = os.path.join(board_dir, stem + ".kicad_pro")

        chosen = None
        if project_path:
            pp = os.path.abspath(os.path.expanduser(str(project_path)))
            if os.path.isdir(pp):
                found = sorted(glob.glob(os.path.join(pp, "*.kicad_pro")))
                chosen = found[0] if len(found) == 1 else None
                if not chosen:
                    raise ValueError(
                        f"projectPath {pp} holds {len(found)} .kicad_pro files; "
                        "pass the .kicad_pro file itself"
                    )
            elif pp.endswith(".kicad_pro") and os.path.isfile(pp):
                chosen = pp
            else:
                raise ValueError(f"projectPath not found or not a .kicad_pro: {pp}")
        elif os.path.isfile(own_pro):
            chosen = own_pro
        else:
            found = sorted(glob.glob(os.path.join(board_dir, "*.kicad_pro")))
            if len(found) == 1:
                chosen = found[0]

        if not chosen:
            return (
                board,
                None,
                {
                    "source": "kicad-defaults",
                    "kicadPro": None,
                    "kicadDru": None,
                    "warning": (
                        "No .kicad_pro found for this board, so kicad-cli used KiCad's "
                        "default design rules. Pass projectPath to check against a "
                        "project's rules."
                    ),
                },
            )

        pro_stem = os.path.splitext(os.path.basename(chosen))[0]
        dru = os.path.splitext(chosen)[0] + ".kicad_dru"
        rules = {
            "source": "project",
            "kicadPro": chosen,
            "kicadDru": dru if os.path.isfile(dru) else None,
        }
        if os.path.normcase(chosen) == os.path.normcase(own_pro):
            return board, None, rules

        stage = tempfile.mkdtemp(prefix="kicad-mcp-drc-")
        staged_board = os.path.join(stage, pro_stem + ".kicad_pcb")
        shutil.copyfile(board, staged_board)
        shutil.copyfile(chosen, os.path.join(stage, pro_stem + ".kicad_pro"))
        if rules["kicadDru"]:
            shutil.copyfile(dru, os.path.join(stage, pro_stem + ".kicad_dru"))
        pro_dir = os.path.dirname(chosen)
        # Project library tables, with ${KIPRJMOD} pinned to the real project
        # dir: without them every footprint from a project-local library is
        # reported as lib_footprint_issues on the staged copy.
        prj_mod = pro_dir.replace("\\", "/")
        for table in ("fp-lib-table", "sym-lib-table"):
            src_table = os.path.join(pro_dir, table)
            if os.path.isfile(src_table):
                with open(src_table, "r", encoding="utf-8") as fh:
                    text = fh.read()
                text = text.replace("${KIPRJMOD}", prj_mod).replace("$(KIPRJMOD)", prj_mod)
                with open(os.path.join(stage, table), "w", encoding="utf-8", newline="") as fh:
                    fh.write(text)
        if with_schematic:
            for sch in glob.glob(os.path.join(pro_dir, "*.kicad_sch")):
                shutil.copyfile(sch, os.path.join(stage, os.path.basename(sch)))
        rules["source"] = "project (staged copy)"
        rules["note"] = (
            f"{os.path.basename(board)} does not sit next to a matching .kicad_pro; DRC ran "
            f"on a temporary copy paired with {chosen} so that project's rules applied."
        )
        return staged_board, stage, rules

    # kicad-cli's JSON report keeps three lists. Only "violations" was read before, so a
    # board with missing connections or schematic mismatches reported none of them.
    DRC_REPORT_CATEGORIES = ("violations", "unconnected_items", "schematic_parity")

    _refill_support: Dict[str, bool] = {}

    @classmethod
    def _cli_supports_refill(cls, kicad_cli: str) -> bool:
        """Whether this kicad-cli's ``pcb drc`` has ``--refill-zones`` (KiCad 10+), cached per path."""
        if kicad_cli not in cls._refill_support:
            import subprocess

            try:
                h = subprocess.run(
                    [kicad_cli, "pcb", "drc", "--help"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    stdin=subprocess.DEVNULL,
                    creationflags=windows_no_console_flags(),
                )
                cls._refill_support[kicad_cli] = "--refill-zones" in (h.stdout or "") + (
                    h.stderr or ""
                )
            except Exception:
                cls._refill_support[kicad_cli] = False
        return cls._refill_support[kicad_cli]

    @staticmethod
    def _cli_error_details(result) -> str:
        """kicad-cli prints argument errors on stdout; return stderr, or stdout's tail when empty."""
        err = (result.stderr or "").strip()
        if err:
            return err
        return "\n".join((result.stdout or "").strip().splitlines()[-20:])

    @staticmethod
    def _drc_flags(params: Dict[str, Any], refill_supported: bool = True) -> list:
        """kicad-cli flags from run_drc params.

        ``refillZones`` (default True) matches the DRC dialog's default "Refill all zones
        before performing DRC". Without it a board whose fills are stale reports clearance
        errors against copper that a refill would move, and misses ones it would create.
        It is only passed when this kicad-cli supports it (KiCad 10+).
        ``schematicParity`` (default False) adds the schematic-vs-board check; it needs the
        project's schematic next to the board.
        ``includeWarnings`` (default True, from the JSON-RPC schema): False passes
        ``--severity-error`` so only errors are reported; kicad-cli reports errors
        and warnings by default.
        """
        flags = []
        if params.get("refillZones", True) and refill_supported:
            flags.append("--refill-zones")
        if params.get("schematicParity", False):
            flags.append("--schematic-parity")
        if params.get("includeWarnings", True) is False:
            flags.append("--severity-error")
        return flags

    @classmethod
    def _parse_drc_report(cls, drc_data: Dict[str, Any]):
        """Flatten a kicad-cli DRC JSON report.

        Returns (violations, counts_by_type, counts_by_severity, counts_by_category). Each
        violation keeps its ``category`` and the ``items`` it names (description, uuid, pos),
        so a caller can tell WHAT is shorted or unconnected, not only where.
        """
        from utils import check_summary

        violations = []
        violation_counts: Dict[str, int] = {}
        severity_counts = {"error": 0, "warning": 0, "info": 0}
        category_counts: Dict[str, int] = {}
        for category in cls.DRC_REPORT_CATEGORIES:
            for violation in drc_data.get(category, []) or []:
                vtype = violation.get("type", "unknown")
                vseverity = violation.get("severity", "error")
                items = violation.get("items", []) or []
                loc_x, loc_y = 0, 0
                # The pad, not the zone's first corner, for zone/pad violations (Part 3 #2).
                anchor = check_summary.anchor_item_pos(items)
                if anchor is not None:
                    loc_x = anchor.get("x", 0)
                    loc_y = anchor.get("y", 0)
                violations.append(
                    {
                        "type": vtype,
                        "severity": vseverity,
                        "category": category,
                        "message": violation.get("description", ""),
                        "location": {"x": loc_x, "y": loc_y, "unit": "mm"},
                        "items": [
                            {
                                "description": it.get("description", ""),
                                "uuid": it.get("uuid"),
                                "pos": it.get("pos"),
                            }
                            for it in items
                        ],
                    }
                )
                violation_counts[vtype] = violation_counts.get(vtype, 0) + 1
                if vseverity in severity_counts:
                    severity_counts[vseverity] += 1
                category_counts[category] = category_counts.get(category, 0) + 1
        return violations, violation_counts, severity_counts, category_counts

    def _find_kicad_cli(self) -> Optional[str]:
        """Find kicad-cli executable via the centralized resolver.

        Resolution order: $KICAD_CLI override -> next to the running interpreter
        (KiCad's bundled python bin/) -> PATH -> known per-OS install locations.
        """
        return resolve_kicad_cli()

    def get_drc_violations(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get list of DRC violations

        Note: This command internally uses run_drc() which calls kicad-cli.
        The old BOARD.GetDRCMarkers() API was removed in KiCAD 9.0.
        This implementation provides backward compatibility by parsing kicad-cli output.
        """
        import json

        try:
            if not self.board:
                return {
                    "success": False,
                    "message": "No board is loaded",
                    "errorDetails": "Load or create a board first",
                }

            severity = params.get("severity", "all")

            # Run DRC using kicad-cli (this saves violations to JSON file)
            drc_result = self.run_drc({})

            if not drc_result.get("success"):
                return drc_result  # Return the error from run_drc

            # Read violations from the saved JSON file
            violations_file = drc_result.get("violationsFile")
            if not violations_file or not os.path.exists(violations_file):
                return {
                    "success": False,
                    "message": "Violations file not found",
                    "errorDetails": "run_drc did not create violations file",
                }

            # Load violations from file
            with open(violations_file, "r", encoding="utf-8") as f:
                data = json.load(f)

            all_violations = data.get("violations", [])

            # Filter by severity if specified
            if severity != "all":
                filtered_violations = [v for v in all_violations if v.get("severity") == severity]
            else:
                filtered_violations = all_violations

            out: Dict[str, Any] = {
                "success": True,
                "violations": filtered_violations,
                "violationsFile": violations_file,  # Include file path for reference
            }
            # MCP_ISSUES #70 / wishlist: an unconnected item whose ends lie in two board
            # outlines (a cable net) is flagged crossesBoards and left out of realOpens.
            is_cross = self._cross_board_test(self.board)
            unconnected = [
                v
                for v in all_violations
                if v.get("type") == "unconnected_items" or v.get("category") == "unconnected_items"
            ]
            if is_cross is not None:
                n_cross = 0
                for v in unconnected:
                    if is_cross(v):
                        v["crossesBoards"] = True
                        n_cross += 1
                out["unconnected"] = {
                    "total": len(unconnected),
                    "crossesBoards": n_cross,
                    "realOpens": len(unconnected) - n_cross,
                }
            return out

        except Exception as e:
            logger.error(f"Error getting DRC violations: {str(e)}")
            return {
                "success": False,
                "message": "Failed to get DRC violations",
                "errorDetails": str(e),
            }
