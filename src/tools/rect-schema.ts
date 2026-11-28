/**
 * A rectangle in either spelling the tools use (MCP_ISSUES #34).
 *
 * Most region parameters were `{x1, y1, x2, y2}` while `query_region`,
 * `net_report` regions and `get_board_2d_view` took `{x0, y0, x1, y1}`, so `x1`
 * was the left edge in one tool and the right edge in another. Every box now
 * accepts both; Python (`utils/rect_params.py`) tells them apart by x2/y2 versus
 * x0/y0, and corners may be given in any order.
 */
import { z } from "zod";

export const RECT_SPELLINGS = "{x1, y1, x2, y2} or {x0, y0, x1, y1} (mm, any two opposite corners)";

export const rectBox = z.union([
  z.object({ x1: z.number(), y1: z.number(), x2: z.number(), y2: z.number() }),
  z.object({ x0: z.number(), y0: z.number(), x1: z.number(), y1: z.number() }),
]);
