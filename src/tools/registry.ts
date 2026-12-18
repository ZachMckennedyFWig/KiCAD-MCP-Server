/**
 * Tool Registry for KiCAD MCP Server
 *
 * Centralizes all tool definitions and provides lookup/search functionality
 */

import { z } from "zod";

export interface ToolDefinition {
  name: string;
  description: string;
  inputSchema: z.ZodObject<any> | z.ZodType<any>;
  // Handler will be registered separately in the existing tool files
}

export interface ToolCategory {
  name: string;
  description: string;
  tools: string[]; // Tool names in this category
}

/**
 * Tool category definitions
 * Each category groups related tools for better organization
 */
export const toolCategories: ToolCategory[] = [
  {
    name: "board",
    description:
      "Board configuration: layers, stackup, mounting holes, text and graphics, SVG logos, zones, visualization",
    tools: [
      "add_layer",
      "set_active_layer",
      "get_layer_list",
      "get_stackup",
      "set_stackup_layer",
      "add_mounting_hole",
      "add_mounting_holes",
      "add_board_text",
      "list_graphics",
      "delete_graphic",
      "update_graphic",
      "import_svg_logo",
      "add_zone",
      "add_copper_keepout",
      "get_board_extents",
      "get_board_2d_view",
      "set_board_origin",
      "get_board_origin",
      "launch_kicad_ui",
      "add_rule_area",
      "edit_zone",
      "set_pad_zone_connection",
      "split_plane",
    ],
  },
  {
    name: "component",
    description:
      "Advanced component operations: edit, delete, duplicate, arrays and alignment, search, pads, courtyard and placement checks, placement suggestions, group, annotate",
    tools: [
      "rotate_component",
      "delete_component",
      "edit_component",
      "duplicate_component",
      "place_component_array",
      "align_components",
      "set_footprint_type",
      "find_component",
      "get_component_list",
      "get_component_properties",
      "get_component_pads",
      "get_pad_position",
      "get_pads",
      "get_net_pads",
      "get_ratsnest",
      "estimate_airwire_lengths",
      "check_placement_clearance",
      "check_courtyard_overlaps",
      "suggest_placement",
      "move_footprint_text",
      "group_components",
      "replace_component",
      "hierarchical_place",
      "move_components",
      "place_relative",
    ],
  },
  {
    name: "export",
    description:
      "File export for fabrication and documentation: one-call JLCPCB fab package, JLC preview audit, hand-solder buy list, order-readiness gate, imported-footprint pin-map review, stage-aware design audit, Gerber, PDF, BOM, 3D models",
    tools: [
      "fab_package",
      "audit_jlc_preview",
      "buy_list",
      "order_check",
      "audit_imported_footprints",
      "design_audit",
      "export_gerber",
      "export_gerbers",
      "export_drill",
      "export_ipc2581",
      "export_odb",
      "export_ipcd356",
      "export_gencad",
      "export_pos",
      "export_pcb_pdf",
      "export_pcb_svg",
      "export_pcb_dxf",
      "export_gerber_single",
      "export_3d_cli",
      "export_sch_bom",
      "export_sch_pdf",
      "export_sch_svg",
      "export_sch_dxf",
      "export_sch_hpgl",
      "export_sch_ps",
      "export_sch_python_bom",
      "export_pdf",
      "export_svg",
      "export_3d",
      "export_bom",
      "export_netlist",
      "export_position_file",
      "export_vrml",
    ],
  },
  {
    name: "drc",
    description: "Design rule checking and electrical validation: DRC, net classes, clearances",
    tools: [
      "set_design_rules",
      "get_design_rules",
      "run_drc",
      "net_class",
      "create_netclass",
      "assign_net_to_class",
      "set_layer_constraints",
      "set_voltage_clearance_rules",
      "check_clearance",
      "audit_via_nets",
      "get_drc_violations",
      "add_drc_rule",
      "list_drc_rules",
      "remove_drc_rule",
      "check_standards",
      "set_board_rules",
      "set_neck_down",
      "copy_stackup_from",
      "add_drc_exclusion",
      "list_drc_exclusions",
    ],
  },
  {
    name: "schematic",
    description:
      "Schematic operations: create, inspect, add/edit/delete components and their properties, wire connections, net labels, netlists, annotation, ERC, connectivity assertions against the netlist, hierarchy-wide net renaming",
    tools: [
      "create_schematic",
      "add_schematic_component",
      "list_schematic_components",
      "move_schematic_component",
      "rotate_schematic_component",
      "annotate_schematic",
      "add_schematic_wire",
      "delete_schematic_wire",
      "add_schematic_net_label",
      "delete_schematic_net_label",
      "add_no_connect",
      "connect_to_net",
      "connect_passthrough",
      "get_net_connections",
      "list_schematic_nets",
      "list_schematic_wires",
      "list_schematic_labels",
      "get_wire_connections",
      "generate_netlist",
      "sync_schematic_to_board",
      "backannotate_footprints",
      "pin_map",
      "swap_part",
      "get_schematic_view",
      "export_schematic_svg",
      "export_schematic_pdf",
      "add_schematic_text",
      "list_schematic_texts",
      // Kept after the original entries so search_tools results, which follow
      // this order, stay as they were.
      "get_schematic_component",
      "edit_schematic_component",
      "set_schematic_component_property",
      "remove_schematic_component_property",
      "delete_schematic_component",
      "get_schematic_pin_locations",
      "move_schematic_net_label",
      "get_net_at_point",
      "get_schematic_view_region",
      "run_erc",
      "assert_connectivity",
      "relabel_net",
      "list_schematic_rectangles",
      "set_schematic_rectangle",
      "set_schematic_paper",
    ],
  },
  {
    name: "library",
    description:
      "Footprint library access: register and list footprint libraries, search, browse, get footprint information, maintain library tables",
    tools: [
      "list_libraries",
      "list_footprint_libraries",
      "register_footprint_library",
      "search_footprints",
      "list_library_footprints",
      "get_footprint_info",
      // Library table maintenance: the read/remove/repoint counterparts to
      // register_symbol_library and register_footprint_library.
      "list_library_table",
      "remove_library_table_entry",
      "set_library_table_uri",
    ],
  },
  {
    name: "symbol_library",
    description:
      "Symbol library access and maintenance: search/browse sym-lib-table libraries, create/edit/rename/import/export symbols in a .kicad_sym file, repair malformed vendor symbols, and sync placed schematic instances to their library definitions",
    tools: [
      "list_symbol_libraries",
      "search_symbols",
      "list_library_symbols",
      "get_symbol_info",
      "create_symbol",
      "delete_symbol",
      "rename_symbol",
      "import_symbol",
      "export_symbol",
      "list_symbols_in_library",
      "register_symbol_library",
      "add_symbol_property",
      "repair_flat_symbols",
      "update_symbol_from_library",
      "add_library_symbol_property",
      "replace_instance_lib_ids",
      "find_duplicate_symbols",
      "import_lcsc_symbol",
    ],
  },
  {
    name: "symbol_pins",
    description:
      "Read a symbol's pins straight from the library (no schematic needed), and set their electrical types",
    tools: ["list_symbol_pins", "batch_list_symbol_pins", "set_symbol_pin_type"],
  },
  {
    name: "schematic_hierarchy",
    description:
      "Hierarchical schematic sheets: insert/remove a sheet, scaffold a sub-sheet, add hierarchical labels and sheet pins, read and write sheet properties",
    tools: [
      "add_hierarchical_sheet",
      "remove_hierarchical_sheet",
      "create_hierarchical_subsheet",
      "add_schematic_hierarchical_label",
      "add_sheet_pin",
      "set_sheet_property",
      "get_sheet_properties",
    ],
  },
  {
    name: "schematic_layout",
    description:
      "Schematic layout and lint: move and autoplace Ref/Value fields, suggest decluttering, find overlapping elements, wires crossing symbols, floating labels and orphaned wires, inspect a region, and find/snap off-grid coordinates",
    tools: [
      "set_schematic_property_position",
      "batch_set_schematic_property_positions",
      "autoplace_schematic_fields",
      "suggest_schematic_declutter",
      "lint_schematic_cosmetic",
      "lint_offgrid",
      "snap_to_grid",
      "check_schematic_legibility",
      "find_overlapping_elements",
      "find_wires_crossing_symbols",
      "list_floating_labels",
      "find_orphaned_wires",
      "get_elements_in_region",
    ],
  },
  {
    name: "schematic_batch",
    description:
      "Batch schematic authoring: add/edit/replace components, batch no-connects, batch connect, add-and-connect, rule-based property/LCSC/DNP mapping across the hierarchy",
    tools: [
      "batch_add_components",
      "batch_edit_schematic_components",
      "replace_schematic_component",
      "batch_add_no_connects",
      "batch_connect",
      "batch_add_and_connect",
      "apply_property_map",
      "apply_design_file",
    ],
  },
  {
    name: "routing",
    description:
      "Tracks, vias, zones and nets: route arcs, pad-to-pad and impedance-controlled differential pairs; impedance calculator (microstrip/stripline, width/gap solver from the stackup); modify, delete, query and copy routing; vias, stitching vias, copper pours and zone refill; net list and net colors",
    tools: [
      "route_arc_trace",
      "route_pad_to_pad",
      "route_differential_pair",
      "calculate_impedance",
      "modify_trace",
      "delete_trace",
      "query_traces",
      "summarize_vias",
      "summarize_net_copper",
      "copy_routing_pattern",
      "add_via",
      "add_gnd_stitching_vias",
      "add_copper_pour",
      "query_zones",
      "refill_zones",
      "get_nets_list",
      "set_net_color",
      "add_copper",
      "remove_copper",
      "remove_items",
      "unroute",
    ],
  },
  {
    name: "board_repair",
    description:
      "Copper repair after routing: plane vias for leftover plane-net gaps, merging close same-net vias, merging a routed board copy back by region (UUIDs kept), merging duplicate/collinear track fragments, widening tracks where clearance allows (or to class width, DRC-checked), repairing router clearance slivers, fresh UUIDs for items sharing one, pin escape audit, decoupling-cap orientation check, routed-length detour report, and finding / moving vias that sit in SMD pads",
    tools: [
      "drop_plane_vias",
      "merge_close_vias",
      "merge_routes",
      "dedupe_tracks",
      "widen_tracks",
      "repair_slivers",
      "fix_duplicate_uuids",
      "escape_audit",
      "check_decap_orientation",
      "detour_report",
      "via_in_pad",
      "fix_via_in_pad",
    ],
  },
  {
    name: "power",
    description:
      "Power finishing: current-capacity check of power paths (bottleneck width, IPC-2221 width, via capacity at each layer change), parallel vias where a layer change carries too little, corridor pours that widen power routes, and the whole sequence as one keep-if-not-worse step",
    tools: ["check_current", "add_parallel_vias", "power_corridors", "power_finish"],
  },
  {
    name: "inspection",
    description:
      "Board inspection: what is inside a window, per-net routing reports (length per layer, vias, plane-split crossings), connectivity islands of an item or net and the gaps between them",
    tools: ["query_region", "net_report", "connected_items", "why_unconnected", "project_brief"],
  },
  {
    name: "finishing",
    description:
      "Board finishing and layout reuse: stitching-via grids/edge rings/fences, silkscreen reference tidy-up and connector pin labels, dangling-stub cleanup, reference-layout transplant, copper debris audit/repair, region DRC, return vias, net topology",
    tools: [
      "stitch_ground",
      "tidy_silkscreen",
      "add_pin_labels",
      "cleanup_dangling",
      "transplant_layout",
      "audit_copper_geometry",
      "normalize_copper",
      "check_region",
      "return_vias",
      "net_topology",
    ],
  },
  {
    name: "autoroute",
    description:
      "Freerouting autorouter: automatic PCB routing via Specctra DSN/SES; whole-board route + finish job; tiered routing with a gate per tier",
    tools: [
      "autoroute",
      "route_board",
      "route_tiers",
      "export_dsn",
      "import_ses",
      "check_freerouting",
    ],
  },
  {
    name: "routing_workflows",
    description:
      "Routing workflows: plane fan-out (stub + via per plane pad), grid A* single-connection and bus router, length report, serpentine length tuning, post-route audit; finishing the last opens keep-if-better: escape planning for fine-pitch ICs (signal and plane pins jointly), escape-first completion windows and corridor windows for long opens, open triage, boxed-pin jobs (escape template or joint planner), hotspot rip-and-reorder",
    tools: [
      "fanout_to_planes",
      "route_connection",
      "route_bus",
      "length_match",
      "find_via_site",
      "tune_length",
      "route_nets",
      "route_diff_pair",
      "route_audit",
      "plan_escapes",
      "audit_escapes",
      "complete_opens",
      "triage_opens",
      "resolve_boxed_pins",
      "apply_escape_template",
      "resolve_hotspot",
      "route_power_tree",
    ],
  },
  {
    name: "placement",
    description:
      "Placement workflows: group transforms that carry their copper, supporting-part placement around ICs, power-stage placement by optimisation, planar pin swaps written back to the schematic, IC rotation by wrap travel, overlap resolution, support-part proximity audit, per-pin decap coverage, free-space query (exact courtyards, keep-outs, copper, routability), what-if probes of candidate moves, relocate / nudge a part with re-routing and a keep rule, a crystal pin-order check, a checked two-pin swap, connector orientation, mechanical edge/overhang checks, restoring a region from a reference board copy",
    tools: [
      "transform_group",
      "place_supporting_parts",
      "resolve_overlaps",
      "check_support_proximity",
      "decap_coverage",
      "find_free_space",
      "footprint_orientation",
      "check_mechanical",
      "restore_region",
      "place_power_stage",
      "plan_pin_swaps",
      "suggest_orientation",
      "placement_probe",
      "relocate_part",
      "nudge",
      "check_crystal",
      "swap_pins",
    ],
  },
  {
    name: "panelization",
    description:
      "Fabrication panels: merge several boards (mixed designs) or split one design file into its boards, with mouse-bite tabs, rails, fiducials and tooling holes; find clear tab spans along a seam; rebuild a stale panel",
    tools: ["panelize", "find_panel_tabs", "rebuild_panel"],
  },
  {
    name: "jobs",
    description:
      "Background jobs for long tools (autoroute async, ...): status with progress/log tail/stall flag, list, cancel, apply the result; run_parallel worker pool (jobs on private board copies side by side, keep the best)",
    tools: ["job_status", "job_list", "job_cancel", "job_discard", "job_apply", "run_parallel"],
  },
  {
    name: "variants",
    description:
      "Assembly variants: register build options, manage DNP and field overrides, and export a variant BOM",
    tools: [
      "list_variants",
      "create_variant",
      "get_component_variant",
      "set_component_variant",
      "export_variant_bom",
    ],
  },
  {
    name: "validation",
    description:
      "File integrity checks: locate structural damage in schematics and symbol libraries before KiCad refuses to open them",
    tools: ["validate_schematic", "validate_symbol_library"],
  },
  {
    name: "footprint",
    description:
      "Footprint creation and 3D models: create a footprint, edit its pads, copy a 3D model into the project, attach 3D models to footprint files or to placed footprints, audit which 3D models are missing or misaligned (floating, sunk, outside the courtyard), attach EasyEDA STEP models by LCSC number (pad-matched and seated), copy a stock footprint into the project library with its EasyEDA model",
    tools: [
      "create_footprint",
      "create_footprint_from_image",
      "edit_footprint_pad",
      "import_3d_model",
      "add_footprint_3d_model",
      "add_component_3d_model",
      "import_lcsc_footprint",
      "check_3d_models",
      "check_3d_alignment",
      "attach_lcsc_models",
      "localize_footprint",
      "compare_footprints",
    ],
  },
  {
    name: "import",
    description:
      "Import designs from other tools: Eagle projects, and vendor PCB files (PADS, Altium, Eagle, CADSTAR, Fabmaster, P-CAD, SolidWorks PCB, Allegro)",
    tools: ["import_eagle_project", "import_pcb"],
  },
  {
    name: "jlcpcb",
    description:
      "JLCPCB/LCSC parts: download and search the local JLCPCB catalog, part details and stats, cheaper or in-stock alternatives, parametric search, BOM loading-fee/stock report, and LCSC datasheet lookup and enrichment",
    tools: [
      "download_jlcpcb_database",
      "get_jlcpcb_database_stats",
      "search_jlcpcb_parts",
      "get_jlcpcb_part",
      "suggest_jlcpcb_alternatives",
      "jlc_bom_report",
      "jlc_find_alternative",
      "check_variant",
      "get_datasheet_url",
      "enrich_datasheets",
      "assign_lcsc",
      "suggest_divider",
      "datasheet_find",
      "datasheet_page",
    ],
  },
  {
    name: "parts-registry",
    description:
      "Open gate-verified parts registry (PartReel by default, no auth): search existing KiCAD parts and download footprint/symbol/3D files before generating custom ones",
    tools: ["search_parts_registry", "get_registry_part", "download_registry_part"],
  },
  {
    name: "digikey",
    description:
      "Digi-Key Product Information V4: search parts for stock, price and lifecycle, and sweep a symbol library for obsolete or unavailable parts (needs DIGIKEY_CLIENT_ID / DIGIKEY_CLIENT_SECRET in the server environment)",
    tools: [
      "digikey_test_connection",
      "digikey_search_parts",
      "digikey_check_library_availability",
    ],
  },
  {
    name: "gui-driver",
    description:
      "GUI-driver: drive KiCad's live GUI (menus, toolbars, dialogs, plugins) over a token-gated localhost helper. Opt-in — deploy with install_gui_driver (remove with uninstall_gui_driver) and enable via KICAD_GUI_DRIVER_ENABLE. Destructive items are advisory-flagged, not gated.",
    tools: [
      "install_gui_driver",
      "uninstall_gui_driver",
      "kicad_gui_tree",
      "kicad_gui_click",
      "kicad_run_action_plugin",
      "kicad_gui_wait_for",
      "kicad_gui_screenshot",
      "kicad_pcb_snapshot",
      "kicad_reload_and_open_plugin",
      "kicad_run_drc",
      "kicad_gui_tree_atspi",
      "kicad_gui_click_atspi",
    ],
  },
  {
    name: "snapshots",
    description:
      "Undo and scripting: list, diff and restore project snapshots (automatic pre-mutation snapshots with KICAD_MCP_AUTO_SNAPSHOT=1), and run a pcbnew Python script in a separate process (arbitrary code)",
    tools: [
      "list_snapshots",
      "diff_snapshots",
      "restore_snapshot",
      "restore_state",
      "run_pcbnew_script",
      "project_file_history",
    ],
  },
  {
    name: "code_mode",
    description:
      "Code Mode: search every KiCad operation (kicad_search) and run a Python program that chains them in one call (kicad_execute)",
    tools: ["kicad_search", "kicad_execute"],
  },
];

/**
 * Core tools: always visible, including in toolbox mode (see toolboxes.ts),
 * where they are what a client sees before it opens any toolbox.
 * These are the most frequently used tools.
 */
export const directToolNames = [
  // Project lifecycle
  "create_project",
  "open_project",
  "open_board",
  "reload_board",
  "close_project",
  "save_project",
  "save_as",
  "save_board",
  "is_dirty",
  "discard_or_reload",
  "snapshot_project",
  "get_project_info",
  "project_status",

  // Core PCB operations
  "place_component",
  "move_component",
  "batch_move_components",
  "add_net",
  "route_trace",
  "get_board_info",
  "set_board_size",

  // Board setup
  "add_board_outline",
  "replace_board_outline",
  "clear_board_outline",
  "get_component_geometry",

  // Schematic essentials (always visible so AI uses them correctly)
  "add_schematic_component",
  "list_schematic_components",
  "annotate_schematic",
  "connect_passthrough",
  "connect_to_net",
  "add_schematic_net_label",

  // Schematic <-> PCB sync (F8 equivalent)
  "sync_schematic_to_board",
  "create_board_from_schematic",

  // UI management
  "get_backend_state",
  "check_kicad_ui",
  // Worker recovery: must be reachable when everything else is broken (#45)
  "restart_worker",
];

/**
 * Tools that find other tools. All six are always registered; which of them a
 * client sees depends on the toolbox setting (see toolboxes.ts):
 * - every tool visible (the default): search_tools and the two category
 *   browsers; the toolbox controls are hidden, since nothing is closed;
 * - toolbox mode: search_tools and the three toolbox controls; list_toolboxes
 *   replaces the two category browsers.
 */
export const discoveryToolNames = [
  "search_tools",
  "list_tool_categories",
  "get_category_tools",
  "list_toolboxes",
  "open_toolbox",
  "close_toolbox",
];

// Build lookup maps at module load time
const categoryMap = new Map<string, ToolCategory>();
const toolCategoryMap = new Map<string, string>();

export function initializeRegistry() {
  // Build category map
  for (const category of toolCategories) {
    categoryMap.set(category.name, category);

    // Build tool -> category map
    for (const toolName of category.tools) {
      toolCategoryMap.set(toolName, category.name);
    }
  }
}

/**
 * Get a category by name
 */
export function getCategory(name: string): ToolCategory | undefined {
  return categoryMap.get(name);
}

/**
 * Get the category name for a tool
 */
export function getToolCategory(toolName: string): string | undefined {
  return toolCategoryMap.get(toolName);
}

/**
 * Get all categories
 */
export function getAllCategories(): ToolCategory[] {
  return toolCategories;
}

/**
 * Get every tool name reachable through a category.
 *
 * NOTE: this is not disjoint from `directToolNames`. Seven schematic
 * essentials appear in both — always visible to the client *and* findable
 * via search_tools. That overlap is deliberate; see `directToolNames`.
 */
export function getRoutedToolNames(): string[] {
  const allRoutedTools: string[] = [];
  for (const category of toolCategories) {
    allRoutedTools.push(...category.tools);
  }
  return allRoutedTools;
}

/**
 * Distinct tool names across categories, the direct list and the discovery
 * tools: every tool the server registers.
 *
 * The headline "N tools" figure must come from here, not from
 * routed.length + direct.length — that sum double-counts the overlap above.
 */
export function getDistinctToolNames(): string[] {
  return [...new Set([...getRoutedToolNames(), ...directToolNames, ...discoveryToolNames])];
}

/**
 * Check if a tool is a direct tool
 */
export function isDirectTool(toolName: string): boolean {
  return directToolNames.includes(toolName);
}

/**
 * Check if a tool is a routed tool
 */
export function isRoutedTool(toolName: string): boolean {
  return toolCategoryMap.has(toolName);
}

/**
 * Search for tools by keyword
 * Searches tool names, descriptions, and category names
 */
export interface SearchResult {
  category: string;
  tool: string;
  description: string;
}

export function searchTools(query: string): SearchResult[] {
  const q = query.toLowerCase();
  const matches: SearchResult[] = [];

  // Search direct tools first
  for (const toolName of directToolNames) {
    if (toolName.toLowerCase().includes(q)) {
      matches.push({
        category: "direct",
        tool: toolName,
        description: `${toolName} (direct tool — call directly by name)`,
      });
    }
  }

  for (const toolName of discoveryToolNames) {
    if (toolName.toLowerCase().includes(q)) {
      matches.push({
        category: "discovery",
        tool: toolName,
        description: `${toolName} (finds and organizes the other tools)`,
      });
    }
  }

  // Search routed tools by name and category
  for (const category of toolCategories) {
    const categoryMatch =
      category.name.toLowerCase().includes(q) || category.description.toLowerCase().includes(q);

    for (const toolName of category.tools) {
      if (toolName.toLowerCase().includes(q) || categoryMatch) {
        matches.push({
          category: category.name,
          tool: toolName,
          description: `${toolName} (${category.name})`,
        });
      }
    }
  }

  return matches.slice(0, 20); // Limit results
}

/**
 * Get statistics about the tool registry
 */
export function getRegistryStats() {
  const routedToolCount = getRoutedToolNames().length;
  const directToolCount = directToolNames.length;

  return {
    total_categories: toolCategories.length,
    total_routed_tools: routedToolCount,
    total_direct_tools: directToolCount,
    total_discovery_tools: discoveryToolNames.length,
    // Distinct, not routed+direct: seven tools are in both lists on purpose,
    // and summing overstated the headline count by exactly those seven.
    total_tools: getDistinctToolNames().length,
    categories: toolCategories.map((c) => ({
      name: c.name,
      tool_count: c.tools.length,
    })),
  };
}

// Initialize on module load
initializeRegistry();
