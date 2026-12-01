//! Compiled grid A* for the KiCad MCP server: a drop-in for
//! `commands.astar_router.grid_search` (the pure-Python search stays as the fallback).
//!
//! The Python side (`python/utils/native_astar.py`) passes plain buffers and preallocated
//! output buffers; this module only runs the search loop, with the GIL released.
//!
//! Identical results: the open list pops entries in the order of the Python heap key
//! `(f, -g, state)` compared like a Python tuple. Every pushed key is distinct (a state is
//! only pushed again with a strictly lower cost), so any correct priority queue pops the
//! same sequence; and every cost is computed with the same f64 operations in the same order
//! (no fused multiply-add), so the costs, the parents and the found path are bit-for-bit
//! those of the Python search.

use pyo3::buffer::{Element, PyBuffer};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::cmp::Ordering;
use std::collections::BinaryHeap;
use std::time::{SystemTime, UNIX_EPOCH};

/// Bumped whenever the Python-facing signature or semantics change; the Python loader only
/// uses an extension whose `API_VERSION` it knows (a stale build falls back to Python).
const API_VERSION: u32 = 1;

#[derive(Clone, Copy)]
struct Entry {
    f: f64,
    gneg: f64,
    st: usize,
}

impl Entry {
    /// Python tuple ordering of `(f, -g, state)`: the first unequal element decides.
    #[inline]
    fn key_cmp(&self, o: &Entry) -> Ordering {
        match self.f.partial_cmp(&o.f) {
            Some(Ordering::Equal) | None => {}
            Some(x) => return x,
        }
        match self.gneg.partial_cmp(&o.gneg) {
            Some(Ordering::Equal) | None => {}
            Some(x) => return x,
        }
        self.st.cmp(&o.st)
    }
}

impl PartialEq for Entry {
    fn eq(&self, o: &Self) -> bool {
        self.key_cmp(o) == Ordering::Equal
    }
}
impl Eq for Entry {}
impl PartialOrd for Entry {
    fn partial_cmp(&self, o: &Self) -> Option<Ordering> {
        Some(self.cmp(o))
    }
}
impl Ord for Entry {
    // BinaryHeap is a max-heap: reverse for the smallest key first (heapq)
    fn cmp(&self, o: &Self) -> Ordering {
        o.key_cmp(self)
    }
}

struct Move {
    nd: usize,
    step: isize,
    ci: isize,
    cj: isize,
    diag: bool,
}

struct Found {
    goal: Option<usize>,
    expanded: i64,
    touched_edge: bool,
    timed_out: bool,
}

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

#[allow(clippy::too_many_arguments)]
fn search(
    blocked: &[u8],
    vblocked: &[u8],
    border: &[u8],
    h: Option<&[f64]>,
    pen: Option<&[f64]>,
    starts: &[(i64, f64)],
    goals: &[u8],
    nl: usize,
    n_cells: usize,
    lcost: &[f64],
    via_cost: f64,
    weight: f64,
    max_expansions: i64,
    deadline: Option<f64>,
    turn: &[f64],
    moves: &[Move],
    closed: &mut [u8],
    best: &mut [f64],
    parent: &mut [i32],
) -> Found {
    let total = nl * n_cells;
    let mut arrive = vec![8u8; total];
    closed.fill(0);
    best.fill(f64::INFINITY);
    parent.fill(-1);
    let sq2 = 2.0f64.sqrt();
    let hh = |idx: usize| -> f64 {
        match h {
            Some(v) => v[idx],
            None => 0.0,
        }
    };
    let mut pq: BinaryHeap<Entry> = BinaryHeap::new();
    for &(st, g0) in starts {
        if st < 0 || st as usize >= total || border[st as usize % n_cells] != 0 {
            continue; // a start on (or off) the blocked border would step off the grid
        }
        let st = st as usize;
        if g0 < best[st] {
            best[st] = g0;
            pq.push(Entry {
                f: g0 + hh(st % n_cells) * weight,
                gneg: -g0,
                st,
            });
        }
    }
    let mut expanded: i64 = 0;
    let mut goal = None;
    let mut touched_edge = false;
    let mut timed_out = false;
    while let Some(Entry { gneg, st, .. }) = pq.pop() {
        if closed[st] != 0 {
            continue;
        }
        closed[st] = 1;
        expanded += 1;
        if goals[st] != 0 {
            goal = Some(st);
            break;
        }
        if expanded > max_expansions {
            break;
        }
        if let Some(d) = deadline {
            if (expanded & 4095) == 0 && now() > d {
                timed_out = true;
                break;
            }
        }
        let k = st / n_cells;
        let idx = st % n_cells;
        let lc = lcost[k];
        let g = -gneg;
        let tt = &turn[arrive[st] as usize * 8..arrive[st] as usize * 8 + 8];
        for m in moves {
            let ns = (st as isize + m.step) as usize;
            if blocked[ns] != 0 {
                if border[(idx as isize + m.step) as usize] != 0 {
                    touched_edge = true;
                }
                continue;
            }
            if m.diag
                && (blocked[(st as isize + m.ci) as usize] != 0
                    || blocked[(st as isize + m.cj) as usize] != 0)
            {
                continue; // no corner cutting
            }
            let mut stepc = (if m.diag { sq2 } else { 1.0 }) * lc;
            if let Some(p) = pen {
                stepc *= 1.0 + p[ns];
            }
            let ng = g + stepc + tt[m.nd];
            if ng < best[ns] && closed[ns] == 0 {
                best[ns] = ng;
                arrive[ns] = m.nd as u8;
                parent[ns] = st as i32;
                pq.push(Entry {
                    f: ng + hh((idx as isize + m.step) as usize) * weight,
                    gneg: -ng,
                    st: ns,
                });
            }
        }
        if nl > 1 && vblocked[idx] == 0 {
            for k2 in 0..nl {
                let ns = k2 * n_cells + idx;
                if k2 == k || blocked[ns] != 0 {
                    continue;
                }
                let ng = g + match pen {
                    Some(p) => via_cost * (1.0 + p[ns]),
                    None => via_cost,
                };
                if ng < best[ns] && closed[ns] == 0 {
                    best[ns] = ng;
                    arrive[ns] = 8;
                    parent[ns] = st as i32;
                    pq.push(Entry {
                        f: ng + hh(idx) * weight,
                        gneg: -ng,
                        st: ns,
                    });
                }
            }
        }
    }
    Found {
        goal,
        expanded,
        touched_edge,
        timed_out,
    }
}

fn buffer<T: Element>(
    obj: &Bound<'_, PyAny>,
    name: &str,
    len: usize,
    write: bool,
) -> PyResult<PyBuffer<T>> {
    let buf = PyBuffer::<T>::get(obj).map_err(|e| PyValueError::new_err(format!("{name}: {e}")))?;
    if !buf.is_c_contiguous() {
        return Err(PyValueError::new_err(format!(
            "{name}: buffer must be C-contiguous"
        )));
    }
    if buf.item_count() < len {
        return Err(PyValueError::new_err(format!(
            "{name}: {} items, need {len}",
            buf.item_count()
        )));
    }
    if write && buf.readonly() {
        return Err(PyValueError::new_err(format!(
            "{name}: buffer is read-only"
        )));
    }
    Ok(buf)
}

fn slice<T: Element>(buf: &PyBuffer<T>) -> &[T] {
    // SAFETY: the buffer is C-contiguous, holds item_count() items of T (checked by
    // PyBuffer::get) and stays exported (unresizable) while `buf` is alive
    if buf.item_count() == 0 {
        return &[];
    }
    unsafe { std::slice::from_raw_parts(buf.buf_ptr() as *const T, buf.item_count()) }
}

#[allow(clippy::mut_from_ref)]
fn slice_mut<T: Element>(buf: &PyBuffer<T>) -> &mut [T] {
    // SAFETY: as `slice`, and the buffer is writable (checked); the caller passes distinct
    // output objects
    unsafe { std::slice::from_raw_parts_mut(buf.buf_ptr() as *mut T, buf.item_count()) }
}

/// grid_search(blocked, vblocked, border, h, pen, starts, goals, nl, nx, ny, lcost, via_cost,
/// weight, max_expansions, deadline, turn, dirs, closed, best, parent)
/// -> (goal state or None, expanded, touched_edge, timed_out)
///
/// Buffers: blocked (nl*nx*ny u8), vblocked / border (nx*ny u8), h (nx*ny f64 or None),
/// pen (nl*nx*ny f64 or None), goals (i64 states), turn (9*8 f64: arrival direction x move
/// direction, row 8 = start / after a via), dirs [(di, dj)] x 8. Outputs (written, any
/// initial content): closed (u8), best (f64), parent (i32, -1 = none), nl*nx*ny each.
#[pyfunction]
#[pyo3(signature = (blocked, vblocked, border, h, pen, starts, goals, nl, nx, ny, lcost,
    via_cost, weight, max_expansions, deadline, turn, dirs, closed, best, parent))]
#[allow(clippy::too_many_arguments)]
fn grid_search(
    py: Python<'_>,
    blocked: &Bound<'_, PyAny>,
    vblocked: &Bound<'_, PyAny>,
    border: &Bound<'_, PyAny>,
    h: Option<&Bound<'_, PyAny>>,
    pen: Option<&Bound<'_, PyAny>>,
    starts: Vec<(i64, f64)>,
    goals: &Bound<'_, PyAny>,
    nl: usize,
    nx: usize,
    ny: usize,
    lcost: Vec<f64>,
    via_cost: f64,
    weight: f64,
    max_expansions: i64,
    deadline: Option<f64>,
    turn: Vec<f64>,
    dirs: Vec<(isize, isize)>,
    closed: &Bound<'_, PyAny>,
    best: &Bound<'_, PyAny>,
    parent: &Bound<'_, PyAny>,
) -> PyResult<(Option<usize>, i64, bool, bool)> {
    if nl == 0 || nx < 3 || ny < 3 {
        return Err(PyValueError::new_err(
            "grid must have nl >= 1 and nx, ny >= 3",
        ));
    }
    let n_cells = nx
        .checked_mul(ny)
        .ok_or_else(|| PyValueError::new_err("grid too large"))?;
    let total = n_cells
        .checked_mul(nl)
        .ok_or_else(|| PyValueError::new_err("grid too large"))?;
    if total > i32::MAX as usize {
        return Err(PyValueError::new_err("grid too large for i32 parents"));
    }
    if lcost.len() < nl || turn.len() != 72 || dirs.len() != 8 {
        return Err(PyValueError::new_err(
            "lcost needs nl items, turn 72, dirs 8",
        ));
    }
    let b_blocked = buffer::<u8>(blocked, "blocked", total, false)?;
    let b_vblocked = buffer::<u8>(vblocked, "vblocked", n_cells, false)?;
    let b_border = buffer::<u8>(border, "border", n_cells, false)?;
    let b_h = match h {
        Some(o) => Some(buffer::<f64>(o, "h", n_cells, false)?),
        None => None,
    };
    let b_pen = match pen {
        Some(o) => Some(buffer::<f64>(o, "pen", total, false)?),
        None => None,
    };
    let b_goals = buffer::<i64>(goals, "goals", 0, false)?;
    let b_closed = buffer::<u8>(closed, "closed", total, true)?;
    let b_best = buffer::<f64>(best, "best", total, true)?;
    let b_parent = buffer::<i32>(parent, "parent", total, true)?;
    // the window's outer ring must be blocked on every layer so moves need no bounds check
    let s_blocked = &slice(&b_blocked)[..total];
    let s_border = &slice(&b_border)[..n_cells];
    for (i, &b) in s_border.iter().enumerate() {
        let i_ = i / ny;
        let j_ = i % ny;
        let ring = i_ == 0 || j_ == 0 || i_ == nx - 1 || j_ == ny - 1;
        if ring && (b == 0 || (0..nl).any(|k| s_blocked[k * n_cells + i] == 0)) {
            return Err(PyValueError::new_err(
                "the grid's outer ring must be border and blocked on every layer",
            ));
        }
    }
    let mut goal_mask = vec![0u8; total];
    for &g in slice(&b_goals) {
        if g >= 0 && (g as usize) < total {
            goal_mask[g as usize] = 1;
        }
    }
    let moves: Vec<Move> = dirs
        .iter()
        .enumerate()
        .map(|(d, &(di, dj))| {
            let diag = di != 0 && dj != 0;
            Move {
                nd: d,
                step: di * ny as isize + dj,
                ci: if diag { di * ny as isize } else { 0 },
                cj: if diag { dj } else { 0 },
                diag,
            }
        })
        .collect();
    let deadline = deadline.filter(|d| *d != 0.0);
    let s_vblocked = &slice(&b_vblocked)[..n_cells];
    let s_h = b_h.as_ref().map(|b| &slice(b)[..n_cells]);
    let s_pen = b_pen.as_ref().map(|b| &slice(b)[..total]);
    let closed_out = &mut slice_mut(&b_closed)[..total];
    let best_out = &mut slice_mut(&b_best)[..total];
    let parent_out = &mut slice_mut(&b_parent)[..total];
    let found = py.allow_threads(|| {
        search(
            s_blocked,
            s_vblocked,
            s_border,
            s_h,
            s_pen,
            &starts,
            &goal_mask,
            nl,
            n_cells,
            &lcost,
            via_cost,
            weight,
            max_expansions,
            deadline,
            &turn,
            &moves,
            closed_out,
            best_out,
            parent_out,
        )
    });
    Ok((
        found.goal,
        found.expanded,
        found.touched_edge,
        found.timed_out,
    ))
}

/// octile_map(nx, ny, cells, out): out[i * ny + j] (f64) = the smallest octile distance
/// `max(|di|, |dj|) + (sqrt(2) - 1) * min(|di|, |dj|)` to one of `cells` [(i, j)], inf when
/// there is none. The f64 operations are those of the numpy version, so the values are equal.
#[pyfunction]
fn octile_map(
    py: Python<'_>,
    nx: usize,
    ny: usize,
    cells: Vec<(i64, i64)>,
    out: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let total = nx
        .checked_mul(ny)
        .ok_or_else(|| PyValueError::new_err("grid too large"))?;
    if nx > i32::MAX as usize || ny > i32::MAX as usize {
        return Err(PyValueError::new_err("grid too large"));
    }
    let b_out = buffer::<f64>(out, "out", total, true)?;
    let out = &mut slice_mut(&b_out)[..total];
    py.allow_threads(|| {
        let c = 2.0f64.sqrt() - 1.0;
        out.fill(f64::INFINITY);
        if ny == 0 {
            return;
        }
        for (i, row) in out.chunks_exact_mut(ny).enumerate() {
            for &(gi, gj) in &cells {
                let adx = (i as i64 - gi).abs() as f64;
                for (j, v) in row.iter_mut().enumerate() {
                    let ady = (j as i32 as f64 - gj as f64).abs();
                    let (hi, lo) = if adx > ady { (adx, ady) } else { (ady, adx) };
                    let d = hi + c * lo;
                    *v = if d < *v { d } else { *v };
                }
            }
        }
    });
    Ok(())
}

#[pymodule]
fn kicad_astar(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("API_VERSION", API_VERSION)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(grid_search, m)?)?;
    m.add_function(wrap_pyfunction!(octile_map, m)?)?;
    Ok(())
}
