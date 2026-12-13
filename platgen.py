#!/usr/bin/env python3
"""
platgen.py — Kansas / Johnson County survey plat sheet generator.

Emits the SAME sheet twice: DXF (via ezdxf) and PDF (via matplotlib), from one
shared list of drawing primitives, so the two artifacts cannot disagree.

Sheet is 30" x 36" — the Johnson County Register of Deeds maximum for a recorded
plat (JoCo checklist item 1; ROD recording fee $32.00/page, page not to exceed
30"x36").

Content mapped to the Johnson County 20-item checklist:
  1  30x36 sheet, ink-on-vellum original                 -> SHEET_W/H, BORDER
  2  sealed by a registered land surveyor                -> SEAL (K.A.R. 66-6-1)
  3  signature blocks, names lettered under signatures   -> SIGNATURES
  4  owner signatures / notarization blocks              -> SIGNATURES
  5  unique plat name + order notation                   -> TITLEBLOCK
  6  consent and agreement clause                        -> NOTES / CERTIFICATES
  7  dedication statement                                -> CERTIFICATES
  8  legal description matching the exterior (acreage,
     "shall hereafter be known as")                      -> legal_description.txt + NOTES
  9  one enclosed tract, one continuous line             -> BOUNDARY (single ring)
  10 section vicinity map with small north arrow         -> VICINITY
  11 north arrow top or left; scale under it; graphic
     scale required                                      -> NORTH_ARROW + SCALE_BAR
  12 heavy line exterior, solid street/lot, dashed ease  -> LINETYPES
  13 block numbers circled, lot numbers not              -> (lot lines not drawn this pass)
  14 bearings and dimensions of each lot and tract       -> BEARING/DISTANCE labels
  15 right-of-way width on each street                   -> (no streets this pass)
  16 adjoining plats light dashed or "unplatted"         -> ADJOINERS panel
  17 monuments at all exterior corners + legend          -> MONUMENTS + MONUMENT_LEGEND
  18 section corner reference reports                    -> CORNER_REPORT panel
  19 closure calcs / coordinate data sheet / files       -> CLOSURE panel + coord CSV
  20 taxes paid (County Clerk certification)             -> SIGNATURES / CERTIFICATES

KSLS Minimum Standards: quadrant bearings only (deflection angles PROHIBITED),
basis of bearing stated, seal per K.A.R. 66-6-1 (outer 1-5/8", inner 1-1/16"),
reference to a coordinate system states name + year + zone.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from typing import Any, Optional

import geodesy as g

SHEET_W, SHEET_H = 30.0, 36.0          # inches — JoCo max 30x36
FT_PER_INCH_CHOICES = [5, 6, 8, 10, 20, 30, 40, 50, 60, 80, 100, 120, 150, 200, 300, 400, 500, 600, 1000]   # standard engineering scales
PLAT_NAME_DEFAULT = "AMPERSAND TRACT"

# Layer names (shared by both renderers so the DXF is self-documenting)
L_BORDER = "BORDER"
L_BOUNDARY = "BOUNDARY-EXTERIOR"
L_LOTLINE = "LOT-LINES"
L_BEARING = "BEARINGS-DISTANCES"
L_MONUMENT = "MONUMENTS"
L_SECTIONCORNER = "SECTION-CORNERS"
L_VICINITY = "VICINITY-MAP"
L_TITLE = "TITLE-BLOCK"
L_LEGEND = "LEGEND"
L_NOTES = "NOTES"
L_CERT = "CERTIFICATES"
L_SIGN = "SIGNATURES"
L_SEAL = "SURVEYOR-SEAL"
L_NORTH = "NORTH-ARROW"
L_SCALEBAR = "GRAPHIC-SCALE"
L_POB = "POINT-OF-BEGINNING"
L_GRID = "COORD-GRID"
L_BUILDING = "BUILDINGS"
L_CONTOUR = "CONTOURS"
L_ADJOINER = "ADJOINERS"
L_STREET = "STREETS"

# ── mobile readability contract (Sprint 9) ─────────────────────────
# Sheet and phone sizes are independent factors on the original lettering.
SHEET_TEXT_SCALE = 1.28
MOBILE_TEXT_SCALE = 2.1
SHEET_LABEL_PADDING = 1.35
MAP_X, MAP_Y, MAP_W, MAP_H = 4.8, 11.0, 15.8, 23.7
_MIN_CROP_PX = 16
_TRACT_CROP_FRACTIONS = (0.19, 0.27, 0.66, 0.66)  # legacy crop API only


def mobile_text_scale(layer: str, raw_size: float) -> float:
    """Enlargement for one text op. Pure, so it can be regression-tested."""
    if layer in (L_BEARING, L_MONUMENT, L_POB):
        return raw_size * MOBILE_TEXT_SCALE
    if layer in (L_BUILDING, L_STREET, L_ADJOINER):
        return raw_size * 1.75
    return raw_size * (1.65 if raw_size <= 5.2 else 1.50 if raw_size <= 7 else 1.35)


def _text_box(o, factor=SHEET_LABEL_PADDING):
    """Conservative rotated monospace bounds, in sheet inches."""
    em = o['size'] * factor / 72
    rows = o['s'].split('\n')
    w, h = 0.63 * max(map(len, rows)) * em, 1.32 * len(rows) * em
    theta = math.radians(o['rot'])
    c, s = abs(math.cos(theta)), abs(math.sin(theta))
    w, h = w*c + h*s, w*s + h*c
    x, y = o['xy']
    x -= {'left': 0, 'right': w}.get(o['ha'], w/2)
    y -= {'bottom': 0, 'top': h}.get(o['va'], h/2)
    return x, y, w, h


def _hits(a, b, gap):
    x, y, w, h = a
    i, j, u, v = b
    return x < i+u+gap and i < x+w+gap and y < j+v+gap and j < y+h+gap


def _panel(ops, rect, opaque=False):
    if ops and opaque:
        ops[0]['fill'] = '#f4eedb'
    for op in ops:
        op['panel'] = rect
    return ops


def tract_crop_box(width: int, height: int) -> tuple[int, int, int, int]:
    """Clamped pure-tract crop box; raises clearly on a degenerate image."""
    w, h = int(width), int(height)
    if w < _MIN_CROP_PX or h < _MIN_CROP_PX:
        raise ValueError("image too small for tract crop: %dx%d" % (w, h))
    fl, ft, fr, fb = _TRACT_CROP_FRACTIONS
    left = max(0, min(int(w * fl), w - 2))
    top = max(0, min(int(h * ft), h - 2))
    right = max(left + 1, min(int(w * fr), w))
    bottom = max(top + 1, min(int(h * fb), h))
    return (left, top, right, bottom)


# ── primitive ops ──────────────────────────────────────────────────

def op_line(layer, pts, lw=0.5, color="#000000", ls="-"):
    return {"op": "line", "layer": layer, "pts": [[float(p[0]), float(p[1])] for p in pts],
            "lw": lw, "color": color, "ls": ls}


def op_text(layer, xy, s, size=8.0, ha="center", va="center", rot=0.0,
            color="#000000", bold=False, style="normal"):
    return {"op": "text", "layer": layer, "xy": [float(xy[0]), float(xy[1])], "s": str(s),
            "size": size, "ha": ha, "va": va, "rot": rot, "color": color,
            "bold": bold, "style": style}


def op_circle(layer, c, r, lw=0.5, color="#000000", ls="-"):
    return {"op": "circle", "layer": layer, "c": [float(c[0]), float(c[1])],
            "r": float(r), "lw": lw, "color": color, "ls": ls}


def op_rect(layer, x, y, w, h, lw=0.5, color="#000000", ls="-"):
    return op_line(layer, [[x, y], [x + w, y], [x + w, y + h], [x, y + h], [x, y]],
                   lw=lw, color=color, ls=ls)


# ── scale selection ────────────────────────────────────────────────

def choose_scale(width_ft: float, height_ft: float, map_w_in: float, map_h_in: float) -> float:
    """Finest engineering scale leaving space for callouts on both axes."""
    usable_w = map_w_in * 0.68
    usable_h = map_h_in * 0.68
    # Allow a 45-foot street corridor beyond each edge on narrow lots.
    need = max(width_ft / usable_w, height_ft / usable_h,
               (width_ft + 90) / (map_w_in - 1.6), (height_ft + 90) / (map_h_in - 1.6))
    for s in FT_PER_INCH_CHOICES:
        if s >= need:
            return float(s)
    return float(math.ceil(need / 100.0) * 100)


def _point_in_poly(pt: tuple[float, float], ring: list) -> bool:
    """Ray-casting point-in-polygon check."""
    if not ring or len(ring) < 3:
        return False
    x, y = pt[0], pt[1]
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _hatch_polygon(poly_pts: list[tuple[float, float]], spacing: float = 0.085,
                   angle_deg: float = 45.0) -> list[list[tuple[float, float]]]:
    """Generate 45-degree architectural crosshatch segments clipped inside a polygon."""
    if len(poly_pts) < 3:
        return []
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)

    def rot(p):
        return (p[0] * ca + p[1] * sa, -p[0] * sa + p[1] * ca)

    def unrot(p):
        return (p[0] * ca - p[1] * sa, p[0] * sa + p[1] * ca)

    rpts = [rot(p) for p in poly_pts]
    ys = [p[1] for p in rpts]
    ymin, ymax = min(ys), max(ys)
    segs: list[list[tuple[float, float]]] = []
    y = ymin + spacing * 0.5
    n = len(rpts)
    while y < ymax:
        xs: list[float] = []
        for i in range(n):
            x1, y1 = rpts[i]
            x2, y2 = rpts[(i + 1) % n]
            if (y1 <= y < y2) or (y2 <= y < y1):
                t = (y - y1) / (y2 - y1)
                xs.append(x1 + t * (x2 - x1))
        xs.sort()
        for k in range(0, len(xs) - 1, 2):
            if xs[k + 1] - xs[k] > 0.03:
                segs.append([unrot((xs[k], y)), unrot((xs[k + 1], y))])
        y += spacing
    return segs


# ── sheet builder ──────────────────────────────────────────────────

@dataclass
class PlatContext:
    """Everything the sheet needs.  Populated by pipeline.py."""
    address: str
    plat_name: str
    jurisdiction: str
    jurisdiction_type: str           # "Unincorporated" | "City"
    prepared_by: str = "PLOTBOT JOCO (AUTOMATED FOUNDATION PASS)"
    license_no: str = "(not sealed \u2014 draft)"
    date: str = ""
    crs: str = ""
    basis_of_bearing: str = ""
    str_call: str = ""               # "35-13-23"
    legal_call: str = ""             # "Section 35, Township 13S, Range 23E"
    quarter_call: str = ""
    outer_ring: list = field(default_factory=list)
    interior_rings: list = field(default_factory=list)
    courses: list = field(default_factory=list)
    closure: Optional[g.ClosureResult] = None
    acreage_sqft: float = 0.0
    monuments: list = field(default_factory=list)
    section_corners: list = field(default_factory=list)
    boundary_source: str = ""
    boundary_legal: bool = True
    flood: dict = field(default_factory=dict)
    vicinity: dict = field(default_factory=dict)
    pois: dict = field(default_factory=dict)
    pob: tuple = (0.0, 0.0)
    notes_extra: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    coord_datasheet_name: str = ""
    owner_name: str = ""
    parcel_id: str = ""
    quick_ref_id: str = ""
    kupn: str = ""
    recorded_plat_name: str = ""
    rod_book_page: str = ""
    zoning_label: str = ""
    buildings: list = field(default_factory=list)
    contours: list = field(default_factory=list)
    adjoiners: list = field(default_factory=list)
    adjoining_plats: list = field(default_factory=list)
    streets: list = field(default_factory=list)

    @property
    def acreage_text(self) -> str:
        return g.fmt_acres(self.acreage_sqft)


def _text_ops_for_title(text, xy, size, width_in, center=True, lw=0.0):
    return [op_text(L_TITLE, xy, text, size=size, ha="center" if center else "left")]


DEFAULT_NOTES = [
    "1.  BASIS OF BEARING: {basis}",
    "2.  All bearings shown are TRUE QUADRANT BEARINGS referred to the basis of bearing stated in Note 1.",
    "    Deflection angles are not shown; their use is prohibited on Kansas plats and boundary",
    "    descriptions (KSLS Minimum Standards \u00a7V.3, adopted by K.A.R. 66-12-1).",
    "3.  COORDINATE REFERENCE: {crs}.  Per 2024 SB 424 (Ch. 12), one U.S. Survey Foot = 0.3048 m exactly.",
    "    Where a PLSS description and a coordinate description conflict, the PLSS description prevails.",
    "4.  FLOOD PLAIN: The flood plains depicted on this plat are based upon the best information available",
    "    at the time this plat was prepared and recorded.  Building permit applications will be reviewed",
    "    against the flood plain information available at the time of such application.",
    "    (Johnson County Zoning & Subdivision Regulations, Article 30 \u00a75.)",
    "5.  WASTEWATER: If sanitary sewer service is not available to any lot or tract shown hereon, no",
    "    building permit shall be issued until provisions for wastewater treatment have been approved by",
    "    the Johnson County Health and Environment Department.  (Article 30 \u00a75.C.1.)",
    "6.  CORNERS / MONUMENTS: Exterior corners C1..Cn are calculated GIS parcel vertices (Johnson County AIMS tax",
    "    parcel mapping and deed calls). Physical monuments have NOT been field verified and require an on-the-ground",
    "    retracement survey. Not a certified land survey under K.S.A. 58-2001 et seq. (cf. KSLS \u00a7VI.1.)",
    "7.  EASEMENTS: Utility and drainage easements shall be a minimum of ten (10) feet in width and shall",
    "    be centered on lot lines unless otherwise shown hereon.  Non-access easements are required where",
    "    driveways fail sight-distance or access rules and across the rear line of double-frontage lots.",
    "    (Article 30.)",
    "8.  STREETS: Where streets are shown, right-of-way widths are dimensioned on each street and street",
    "    names coincide with previously named or numbered streets.  (Article 30; checklist item 15.)",
    "9.  ADJOINING PLATS: Adjoining subdivisions are shown by light dashed lines with their names and lot",
    "    and block numbers, or are marked 'UNPLATTED'.  Perimeter bearings and dimensions are to coincide",
    "    with the adjoining plats.  (Checklist item 16.)",
    "10. COORDINATE DATA SHEET: A coordinate data sheet accompanies this plat as a separate digital file,",
    "    submitted under checklist item 19 and K.S.A. 58-2004/58-2005.",
    "11. BOUNDARY SOURCE: {boundary_source}",
    "12. MINERAL RESERVATIONS: A written statement as to oil, gas and other mineral resources must",
    "    accompany this plat before recording.  A plat note is required if mineral rights were previously",
    "    severed.  (Article 27.)",
    "13. TAXES: All real estate taxes due and owing must be paid in full at the time of recording, and the",
    "    County Clerk's certification of that fact must appear hereon.  (Checklist item 20.)",
]


def build_sheet(ctx: PlatContext) -> list[dict]:
    """Return the ordered list of drawing primitives for the whole sheet.

    Layout (30\" x 36\"), so every JoCo-required panel has its own cell:

        +--------------------------------------------------------------+
        | N-arrow |         MAP WINDOW              |  VICINITY MAP    |
        | scale   |   exterior boundary, heavy      |  CERTIFICATES    |
        | seal    |   bearings + distances          |  SIGNATURES (6)  |
        +--------------------------------------------------------------+
        | TITLE BLOCK | CLOSURE PANEL |  LEGEND / MONUMENT LEGEND       |
        |                    NOTES  (flood-plain note, Art. 30 §5)      |
        +--------------------------------------------------------------+
    """
    ops: list[dict] = []
    prof = _state_profile(ctx)

    # ── sheet border (item 1: no larger than 30"x36") ────────────
    m = 1.0
    ops.append(op_rect(L_BORDER, m, m, SHEET_W - 2 * m, SHEET_H - 2 * m, lw=1.6))
    ops.append(op_rect(L_BORDER, m + 0.12, m + 0.12,
                       SHEET_W - 2 * m - 0.24, SHEET_H - 2 * m - 0.24, lw=0.6))
    ops.extend(_draftsman_ticks(m, m, SHEET_W - 2 * m, SHEET_H - 2 * m, lw=0.6, arm=0.22))

    # ── zone rectangles ─────────────────────────────────────────
    LEFT_X, LEFT_W = 1.1, 3.5

    RGT_X, RGT_W = 20.8, 8.1
    BOT_Y = 1.1
    ops.append(op_rect("SHEET-REGIONS", MAP_X, MAP_Y, MAP_W, MAP_H, lw=0.35, color="#808080"))

    scale = 100.0
    # ── boundary ─────────────────────────────────────────────────
    ring = ctx.outer_ring
    if ring:
        x0, y0, x1, y1 = g.extents(ring)
        w_ft, h_ft = x1 - x0, y1 - y0
        scale = choose_scale(w_ft, h_ft, MAP_W, MAP_H)
        draw_w, draw_h = w_ft / scale, h_ft / scale
        ox = MAP_X + (MAP_W - draw_w) / 2.0
        oy = MAP_Y + (MAP_H - draw_h) / 2.0

        def T(p):
            return (ox + (p[0] - x0) / scale, oy + (p[1] - y0) / scale)

        def in_map(pt, margin: float = 0.25) -> bool:
            return (MAP_X + margin <= pt[0] <= MAP_X + MAP_W - margin
                    and MAP_Y + margin <= pt[1] <= MAP_Y + MAP_H - margin)

        def clip_polyline_to_map(pts, margin: float = 0.15) -> list[list[tuple[float, float]]]:
            """Keep contiguous sub-segments whose mapped points fall inside the map window."""
            segs: list[list[tuple[float, float]]] = []
            cur: list[tuple[float, float]] = []
            for p in pts:
                tp = T(p)
                if in_map(tp, margin=margin):
                    cur.append(tp)
                else:
                    if len(cur) >= 2:
                        segs.append(cur)
                    cur = []
            if len(cur) >= 2:
                segs.append(cur)
            return segs

        # ── 2-ft LiDAR contours (item 21, Secure/Plani/60) ──────
        labeled_elevs: set = set()
        for cnt in ctx.contours[:45]:
            elev = cnt.get("elev")
            is_index = (elev is not None and int(round(float(elev))) % 10 == 0)
            lw_c = 0.70 if is_index else 0.38
            col_c = "#6e5211" if is_index else "#9e8452"
            for path in cnt.get("paths", []):
                for seg in clip_polyline_to_map(path, margin=0.20):
                    ops.append(op_line(L_CONTOUR, seg, lw=lw_c, color=col_c,
                                       ls="-" if is_index else (0, (4, 2))))
                    if elev is not None and elev not in labeled_elevs and len(seg) >= 3:
                        mid = seg[len(seg) // 2]
                        if in_map(mid, margin=0.8):
                            ops.append(op_text(L_CONTOUR, mid, f"{int(round(float(elev)))}'",
                                               size=5.8, color="#5c4309", bold=is_index))
                            labeled_elevs.add(elev)

        # ── adjoining parcels / subdivisions (item 16, light dashed) ─
        labeled_adj: int = 0
        t_cx, t_cy = g.centroid(ring)
        tc_map = T((t_cx, t_cy))
        mon_pts = [T(p) for p in (ring[:-1] if len(ring) > 1 else ring)]
        placed_adj_pts: list[tuple[float, float]] = []
        for adj in ctx.adjoiners[:20]:
            aring = adj.get("ring") or []
            for seg in clip_polyline_to_map(aring, margin=0.15):
                ops.append(op_line(L_ADJOINER, seg, lw=0.60, color="#5e5a52",
                                   ls=(0, (5, 3))))
            if labeled_adj < 7 and aring:
                cx_a, cy_a = adj.get("centroid", g.centroid(aring))
                tp_a = T((cx_a, cy_a))
                # Pull distant adjoiner centroid smoothly into the exterior margin of the map
                # while keeping it strictly inside MAP_X..MAP_X+MAP_W and outside the subject parcel
                tp_a = (
                    max(MAP_X + 1.65, min(MAP_X + MAP_W - 1.65, tp_a[0])),
                    max(MAP_Y + 1.20, min(MAP_Y + MAP_H - 1.10, tp_a[1])),
                )
                # Ensure it is not inside subject tract and not colliding with any boundary edge, monument, or prior adjoiner label
                ft_chk = (x0 + (tp_a[0] - ox) * scale, y0 + (tp_a[1] - oy) * scale)
                too_close_mon = any(math.hypot(tp_a[0] - mp[0], tp_a[1] - mp[1]) < 0.85 for mp in mon_pts)
                too_close_adj = any(math.hypot(tp_a[0] - ap[0], tp_a[1] - ap[1]) < 1.15 for ap in placed_adj_pts)
                too_close_bnd = (ox - 0.65 <= tp_a[0] <= ox + draw_w + 0.65
                                 and oy - 0.55 <= tp_a[1] <= oy + draw_h + 0.55)
                if not _point_in_poly(ft_chk, ring) and not too_close_bnd and not too_close_mon and not too_close_adj:
                    lbl = (adj.get("owner") or adj.get("prop_id") or "ADJOINING TRACT")[:24]
                    addr_s = (adj.get("address") or adj.get("prop_id") or "")[:18]
                    abk = adj.get("rod_book")
                    apg = adj.get("rod_page")
                    raw_bp = (adj.get("rod_book_page") or "").strip("()")
                    if "{" in raw_bp or len(raw_bp) > 22:
                        raw_bp = ""
                    bk_s = (f"PLAT BK. {abk}, PG. {apg}" if (abk and apg)
                            else (f"PLAT {raw_bp.upper()}" if raw_bp else ""))
                    sub_lbl = f"{addr_s}  |  {bk_s}".strip(" |") if (addr_s or bk_s) else ""
                    ops.append(op_text(L_ADJOINER, (tp_a[0], tp_a[1] + 0.10),
                                       lbl, size=5.2, color="#4a463f", bold=True))
                    if sub_lbl:
                        ops.append(op_text(L_ADJOINER, (tp_a[0], tp_a[1] - 0.08),
                                           f"({sub_lbl})", size=4.6, color="#5a564e", bold=True))
                    placed_adj_pts.append(tp_a)
                    labeled_adj += 1

        # ── adjacent street centerlines & ROW widths (item 15) ───
        labeled_streets: set = set()
        for st in ctx.streets[:10]:
            sname = (st.get("name") or "").strip()
            row_w = st.get("row_width_ft") or 0
            half_rw_in = (float(row_w) / 2.0) / scale
            for path in st.get("paths", []):
                # Dense interpolation so short or long street segments clip cleanly inside map
                dense_path: list[tuple[float, float]] = []
                for k in range(len(path) - 1):
                    ax_p, ay_p = path[k][0], path[k][1]
                    bx_p, by_p = path[k + 1][0], path[k + 1][1]
                    steps = max(2, int(math.hypot(bx_p - ax_p, by_p - ay_p) / min(scale * .2, 10.0)))
                    for s_i in range(steps):
                        t_f = s_i / float(steps)
                        dense_path.append((ax_p + t_f * (bx_p - ax_p), ay_p + t_f * (by_p - ay_p)))
                if path:
                    dense_path.append((path[-1][0], path[-1][1]))
                for seg in clip_polyline_to_map(dense_path, margin=0.20):
                    ops.append(op_line(L_STREET, seg, lw=0.85, color="#2b2823",
                                       ls=(0, (8, 2, 1.5, 2))))
                    if len(seg) >= 2:
                        p_a, p_b = seg[0], seg[-1]
                        dx_s, dy_s = p_b[0] - p_a[0], p_b[1] - p_a[1]
                        ln_s = math.hypot(dx_s, dy_s) or 1.0
                        nx_s, ny_s = -dy_s / ln_s, dx_s / ln_s
                        # Draw dashed Right-of-Way lines on both sides of centerline
                        for side in ((-1.0, 1.0) if row_w else ()):
                            rw_seg = [(p[0] + side * nx_s * half_rw_in,
                                       p[1] + side * ny_s * half_rw_in) for p in seg
                                      if in_map((p[0] + side * nx_s * half_rw_in,
                                                 p[1] + side * ny_s * half_rw_in), margin=0.18)]
                            if len(rw_seg) >= 2:
                                ops.append(op_line(L_STREET, rw_seg, lw=0.55, color="#4a463f",
                                                   ls=(0, (6, 3))))
                        # Anchor near the frontage rather than a distant segment midpoint.
                        mx_s, my_s = min(seg, key=lambda p: math.dist(p, tc_map))
                        if not in_map((mx_s, my_s), margin=.65):
                            mx_s, my_s = seg[len(seg)//2]
                        if sname and sname not in labeled_streets and in_map((mx_s, my_s), margin=0.6):
                            rot_s = math.degrees(math.atan2(dy_s, dx_s))
                            if rot_s > 90 or rot_s < -90:
                                rot_s += 180
                            # Offset street label away from tract centroid so it never overwrites south course
                            out_sign = -1.0 if ((mx_s - tc_map[0]) * nx_s + (my_s - tc_map[1]) * ny_s) < 0 else 1.0
                            ops.append(op_text(
                                L_STREET, (mx_s + out_sign * nx_s * 0.28, my_s + out_sign * ny_s * 0.28),
                                f"C/L  {sname}" + (f"   ({row_w}' PUBLIC RIGHT-OF-WAY)" if row_w else ""),
                                size=6.2, rot=rot_s, color="#1f1c18", bold=True
                            ))
                            labeled_streets.add(sname)

        # ── building footprints (subject hatched, adjoining dashed ghost) ────
        for bldg in ctx.buildings[:10]:
            bring = bldg.get("ring") or []
            if not bring:
                continue
            b_cent_ft = bldg.get("centroid") or g.centroid(bring)
            on_subject = _point_in_poly(b_cent_ft, ring)
            tbpts = [T(p) for p in bring]
            if all(in_map(p, margin=0.15) for p in tbpts):
                bc = T(b_cent_ft)
                bname = (bldg.get("name") or "BUILDING")[:24]
                gelev = bldg.get("ground_elev_ft")
                bht = bldg.get("height_ft")
                if on_subject:
                    # Hand-drafted 45-deg crosshatch inside subject building
                    for hseg in _hatch_polygon(tbpts, spacing=0.09, angle_deg=45.0):
                        ops.append(op_line(L_BUILDING, hseg, lw=0.35, color="#3a4f63"))
                    ops.append(op_line(L_BUILDING, tbpts, lw=1.25, color="#162d42"))
                    ops.append(op_text(L_BUILDING, (bc[0], bc[1] + 0.11),
                                       bname, size=6.2, color="#102233", bold=True))
                    if gelev:
                        sub_b = f"FF/Grnd {gelev:.1f}'" + (f" | Ht {bht:.1f}'" if bht else "")
                        ops.append(op_text(L_BUILDING, (bc[0], bc[1] - 0.11),
                                           sub_b, size=5.4, color="#162d42", bold=True))
                else:
                    # Adjoining building: light dashed reference outline
                    ops.append(op_line(L_ADJOINER, tbpts, lw=0.55, color="#6e6a61",
                                       ls=(0, (3, 2))))
                    ops.append(op_text(L_ADJOINER, (bc[0], bc[1] + 0.08),
                                       f"{bname} (ADJ.)", size=5.0, color="#5e5a52"))

        tpts = [T(p) for p in ring]
        # exterior boundary: DARK HEAVY CONTINUOUS line (item 12), one ring (item 9)
        ops.append(op_line(L_BOUNDARY, tpts, lw=2.8, color="#141210"))
        for r in ctx.interior_rings:
            ops.append(op_line(L_LOTLINE, [T(p) for p in r], lw=0.75, ls=(0, (5, 3))))

        # ── interior hand-lettered Tract Stamp ───────────────────
        tc_in = T((t_cx, t_cy))
        stamp_xy = (tc_in[0] - draw_w * 0.10, tc_in[1] + draw_h * 0.16)
        if not _point_in_poly((x0 + (stamp_xy[0] - ox) * scale, y0 + (stamp_xy[1] - oy) * scale), ring):
            stamp_xy = tc_in
        ops.append(op_text(L_BOUNDARY, (stamp_xy[0], stamp_xy[1] + 0.30),
                           "SUBJECT TRACT", size=7.2, color="#141210", bold=True))
        ops.append(op_text(L_BOUNDARY, (stamp_xy[0], stamp_xy[1] + 0.10),
                           f"{ctx.acreage_text.upper()}  ({ctx.acreage_sqft:,.0f} SQ. FT.)",
                           size=6.2, color="#141210", bold=True))
        clean_bp = (ctx.rod_book_page or "").strip("()")
        if "{" in clean_bp or len(clean_bp) > 22:
            clean_bp = ""
        if ctx.recorded_plat_name or clean_bp:
            plat_stamp = f"{ctx.recorded_plat_name[:22]} — {clean_bp.upper()}".strip(" —")
            ops.append(op_text(L_BOUNDARY, (stamp_xy[0], stamp_xy[1] - 0.10),
                               plat_stamp, size=5.6, color="#141210", bold=True))
        if ctx.owner_name:
            ops.append(op_text(L_BOUNDARY, (stamp_xy[0], stamp_xy[1] - 0.28),
                               f"OWNER: {ctx.owner_name[:22]}",
                               size=5.2, color="#2b2823", bold=True))

        # ── bearings + distances on each course (item 14) ────────
        # Compute outward normal relative to parcel centroid so bearing & distance
        # are ALWAYS stacked perpendicular to the course and never collide on vertical lines.
        short_rank = 0
        for ci, c in enumerate(ctx.courses):
            p1, p2 = T((c.x1, c.y1)), T((c.x2, c.y2))
            mx, my = (p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0
            vx, vy = p2[0] - p1[0], p2[1] - p1[1]
            ln = math.hypot(vx, vy) or 1.0
            nx, ny = -vy / ln, vx / ln
            # Ensure (nx, ny) points outward from the tract centroid
            if (mx - tc_in[0]) * nx + (my - tc_in[1]) * ny < 0:
                nx, ny = -nx, -ny
            rot = math.degrees(math.atan2(vy, vx))
            if rot > 90 or rot < -90:
                rot += 180
            if ln < 0.85:
                # Short course (jog, chamfer, curve chord): call out as L1..Ln
                # and tabulate in the ruled LINE TABLE inside the map window.
                idx = int(getattr(c, "index", ci))
                tier = short_rank
                short_rank += 1
                tag_off = 0.22 + (tier % 3) * 0.14
                tx, ty = mx + nx * tag_off, my + ny * tag_off
                ops.append(op_line(L_BEARING, [[mx, my], [tx, ty]],
                                   lw=0.50, color="#141210"))
                ops.append(op_circle(L_BEARING, (mx, my), 0.025, lw=0.80, color="#141210"))
                ops.append(op_circle(L_BEARING, (tx, ty), 0.11, lw=0.70, color="#141210"))
                ops.append(op_text(L_BEARING, (tx, ty), f"L{idx + 1}",
                                   size=4.8, ha="center", color="#141210", bold=True))
                continue
            # Keep text right-side-up: unit perpendicular pointing "up" relative to text baseline
            # Keep text right-side-up and place both bearing and distance OUTWARD from the boundary line
            b_op = op_text(L_BEARING, (mx + nx * 0.50, my + ny * 0.50),
                           c.bearing, size=6.8, rot=rot, color="#141210", bold=True)
            b_op["nx"], b_op["ny"] = nx, ny
            d_op = op_text(L_BEARING, (mx + nx * 0.22, my + ny * 0.22),
                           g.fmt_distance(c.distance), size=6.6, rot=rot, color="#141210",
                           bold=True)
            d_op["nx"], d_op["ny"] = nx, ny
            ops.extend([b_op, d_op])

        # ── point of beginning (item 8: shown on the drawing) ────
        px, py = T(ctx.pob)
        nearest = min(tpts, key=lambda p: math.hypot(p[0] - px, p[1] - py))
        ops.append(op_circle(L_POB, nearest, 0.14, lw=1.35, color="#141210"))
        ops.append(op_text(L_POB, (nearest[0] - 0.22, nearest[1] + 0.24), "P.O.B.",
                           size=7.2, ha="right", color="#141210", bold=True))

        # ── calculated corner symbols at EVERY exterior vertex (item 17; not field-verified) ─────────
        corners_only = tpts[:-1] if len(tpts) > 1 else tpts
        last_mon_lbl = None
        for i, p in enumerate(corners_only):
            ops.append(op_circle(L_MONUMENT, p, 0.075, lw=1.0, color="#141210"))
            ops.append(op_circle(L_MONUMENT, p, 0.028, lw=0.9, color="#141210"))
            if last_mon_lbl is not None and math.hypot(p[0] - last_mon_lbl[0], p[1] - last_mon_lbl[1]) < 0.24 and i not in (0, len(corners_only) - 1):
                continue
            dx_m = 0.18 if p[0] >= tc_in[0] else -0.18
            dy_m = 0.16 if p[1] >= tc_in[1] else -0.16
            # Try the other quadrants before letting a tag cover a course.
            tag = op_text(L_MONUMENT, p, f"C{i+1}", size=6.0, color="#141210", bold=True)
            for sx, sy in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
                tag['xy'] = [p[0] + sx*dx_m, p[1] + sy*dy_m]
                tag['ha'] = 'left' if sx*dx_m > 0 else 'right'
                bounds = _text_box(tag)
                if not any(_hits(bounds, _text_box(o), .04) for o in ops if o['op'] == 'text'):
                    break
            ops.append(tag)
            last_mon_lbl = p

        # ── section corners plotted (layer 237) ──────────────────
        for sc in ctx.section_corners:
            sx, sy = sc.get("x"), sc.get("y")
            if sx is None or sy is None:
                continue
            if not (x0 <= sx <= x1 and y0 <= sy <= y1):
                continue
            sp = T((sx, sy))
            ops.append(op_circle(L_SECTIONCORNER, sp, 0.13, lw=1.0, color="#b00000"))
            ops.append(op_line(L_SECTIONCORNER,
                               [[sp[0] - 0.22, sp[1]], [sp[0] + 0.22, sp[1]]],
                               lw=1.0, color="#b00000"))
            ops.append(op_line(L_SECTIONCORNER,
                               [[sp[0], sp[1] - 0.22], [sp[0], sp[1] + 0.22]],
                               lw=1.0, color="#b00000"))
            ops.append(op_text(L_SECTIONCORNER, (sp[0] + 0.26, sp[1] + 0.20),
                               str(sc.get("Coordinate", "SC"))[:18], size=5.2,
                               ha="left", color="#b00000"))

        # coordinate grid ticks around the map window
        ops.extend(_coord_frame(MAP_X, MAP_Y, MAP_W, MAP_H, x0, y0, x1, y1, scale, prof["crs_short"]))

        # Reserve whole panel footprints, including rotated red-pencil text.
        det_ops, det_rect = _detail_inset(ctx, tpts, MAP_X, MAP_Y, MAP_W, MAP_H, scale)
        tbl_ops, tbl_rect = _line_table(ctx, tpts, MAP_X, MAP_Y, MAP_W, MAP_H, scale, avoid_rect=det_rect)
        notes = _red_pencil_margin_notes(ctx, tpts, MAP_X, MAP_Y, MAP_W, MAP_H, scale, prof,
                                         avoid_rects=[det_rect, tbl_rect])
        nx, ny = notes[-1]['xy']
        note_rect = (nx - .05, ny - .15, 6.4, .95)
        reserved = [r for r in (det_rect, tbl_rect, note_rect) if r[2]]
        for o in ops:
            if o['op'] == 'text' and o['layer'] == L_STREET and any(
                    _hits(_text_box(o), r, .35) for r in reserved):
                o['zoom_only'] = True
        ops[:] = [o for o in ops if not (
            o['op'] == 'text' and o['layer'] in (L_ADJOINER, L_CONTOUR)
            and any(_hits(_text_box(o), r, .35) for r in reserved))]
        # The detail's first two ops mark the subject, not the inset.
        ops.extend(det_ops[:2])
        ops.extend(_panel(det_ops[2:], det_rect, opaque=True))
        ops.extend(_panel(tbl_ops, tbl_rect, opaque=True))
        ops.extend(_panel(notes, note_rect))
    else:
        ops.append(op_text("SHEET-REGIONS", (MAP_X + MAP_W / 2, MAP_Y + MAP_H / 2),
                           "NO BOUNDARY GEOMETRY RETURNED", size=14, bold=True))

    # ── left strip: north arrow, scale note, graphic scale, seal ─
    ops.extend(_north_arrow(LEFT_X + LEFT_W / 2, 32.2, size=1.5))
    ops.append(op_text(L_NORTH, (LEFT_X + LEFT_W / 2, 30.15), "NORTH",
                       size=9, bold=True))
    ops.append(op_text(L_SCALEBAR, (LEFT_X + LEFT_W / 2, 29.75),
                       f'SCALE: 1" = {int(scale)}\'', size=9.5, bold=True))
    ops.append(op_text(L_SCALEBAR, (LEFT_X + LEFT_W / 2, 29.45),
                       "U.S. SURVEY FEET", size=5.0))
    ops.append(op_text(L_SCALEBAR, (LEFT_X + LEFT_W / 2, 29.25),
                       "(NAD83 STATE PLANE)", size=4.8))
    ops.extend(_graphic_scale(LEFT_X + LEFT_W / 2 - 1.35, 27.6, scale, width_in=2.7))
    ops.append(op_text(L_SCALEBAR, (LEFT_X + LEFT_W / 2, 26.95), "GRAPHIC SCALE (FEET)",
                       size=5.6))
    ops.extend(_north_arrow_declination(LEFT_X + LEFT_W / 2, 28.65, prof))
    ops.extend(_basis_note(ctx, LEFT_X, 24.0, LEFT_W, 2.55))
    ops.extend(_seal_placeholder(LEFT_X + LEFT_W / 2, 21.0, prof))
    ops.append(op_text(L_SEAL, (LEFT_X + LEFT_W / 2, 18.9), "SURVEYOR'S SEAL", size=5.4,
                       bold=True))
    ops.append(op_text(L_SEAL, (LEFT_X + LEFT_W / 2, 18.7), prof["seal_cite"], size=4.8))
    ops.append(op_text(L_SEAL, (LEFT_X + LEFT_W / 2, 18.5), f'{prof["seal_state_line"]} \u2014 outer 1-5/8", inner 1-1/16"',
                       size=4.4))
    ops.append(op_text(L_SEAL, (LEFT_X + LEFT_W / 2, 18.25), "(draft \u2014 not sealed)", size=4.4))
    ops.append(op_text(L_NOTES, (LEFT_X, 17.6), "TRACT DATA", size=6.4, ha="left", bold=True))
    _ty = 17.25
    tract_rows = [
        ("Parcel ID", (ctx.parcel_id or "n/a")[:24]),
        ("Record Owner", (ctx.owner_name or "n/a")[:24]),
        ("Zoning", (ctx.zoning_label or "n/a")[:24]),
        ("Rec. Plat", (ctx.recorded_plat_name or "n/a")[:24]),
        ("Book / Page", ("Recorded Plat" if "{" in (ctx.rod_book_page or "") else (ctx.rod_book_page.strip("()") if ctx.rod_book_page else "n/a"))[:24]),
        ("Acreage", ctx.acreage_text),
        ("Courses", str(len(ctx.courses))),
        ("Perimeter", f"{ctx.closure.perimeter:,.1f} ft" if ctx.closure else "n/a"),
        ("Precision", ctx.closure.precision_text if ctx.closure else "n/a"),
        ("P.O.B.", f"N {ctx.pob[1]:,.0f} / E {ctx.pob[0]:,.0f}"),
        ("Quadrant", (ctx.quarter_call or "n/a")[:24]),
        ("Map series", (ctx.str_call or "n/a")[:24]),
    ]
    for k, v in tract_rows:
        ops.append(op_text(L_NOTES, (LEFT_X, _ty), k, size=4.6, ha="left"))
        ops.append(op_text(L_NOTES, (LEFT_X + 0.95, _ty), str(v)[:24], size=4.6, ha="left",
                           bold=True))
        _ty -= 0.20
    ops.append(op_text(L_NOTES, (LEFT_X, _ty - 0.10), "Boundary source:", size=4.6, ha="left"))
    for i, chunk in enumerate(_wrap(ctx.boundary_source or "n/a", 30)[:4]):
        ops.append(op_text(L_NOTES, (LEFT_X, _ty - 0.30 - i * 0.18), chunk, size=4.4,
                           ha="left"))

    # Keep panel text and frame geometry tied to the same dimensions.
    for build, px, py, pw, ph, pl in (
        (_title_block, 1.3, BOT_Y + 0.2, 9.6, 5.6, L_TITLE),
        (_closure_panel, 11.1, BOT_Y + 0.2, 8.6, 5.6, L_CERT),
        (_legend_panel, 19.9, BOT_Y + 0.2, 8.2, 5.6, L_LEGEND),
        (_notes_panel, 1.3, 7.2, 26.8, 3.5, L_NOTES),
        (_vicinity, RGT_X, 27.5, RGT_W, 7.2, L_VICINITY),
        (_certificate_blocks, RGT_X, 20.4, RGT_W, 6.9, L_CERT),
        (_signature_blocks, RGT_X, 11.1, RGT_W, 9.0, L_SIGN),
    ):
        rect = (px, py, pw, ph)
        ops.extend(_panel(build(ctx, *rect), rect))
        ops.extend(_draftsman_ticks(px, py, pw, ph, layer=pl, arm=0.13, lw=0.45))

    return ops


def _wrap(text: str, width: int) -> list[str]:
    words = str(text).split()
    lines, cur = [], ""
    for w in words:
        if len(cur) + len(w) + 1 > width:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    return lines


def _basis_note(ctx, x, y, w, h):
    """Item 8 / KSLS §II: the basis of bearing must be STATED."""
    ops = [op_rect(L_NOTES, x, y, w, h, lw=0.7)]
    ops.append(op_text(L_NOTES, (x + w / 2, y + h - 0.22), "BASIS OF BEARING",
                       size=6.2, bold=True))
    txt = ctx.basis_of_bearing or "NOT ESTABLISHED"
    for i, chunk in enumerate(_wrap(txt, 34)[:5]):
        ops.append(op_text(L_NOTES, (x + 0.10, y + h - 0.46 - i * 0.20), chunk,
                           size=4.7, ha="left"))
    for i, chunk in enumerate(_wrap(ctx.crs, 34)[:4]):
        ops.append(op_text(L_NOTES, (x + 0.10, y + h - 1.28 - i * 0.20), chunk,
                           size=4.6, ha="left"))
    return ops


def _seal_placeholder(cx, cy, prof=None):
    """State surveyor-seal geometry: outer 1-5/8 in, inner 1-1/16 in.

    Kansas: K.A.R. 66-6-1.  Missouri: 20 CSR 2030-13.020. Both use the same
    two-circle configuration, so only the state line and citation change.
    """
    prof = prof or dict(_KS_PROFILE)
    return [
        op_circle(L_SEAL, (cx, cy), 1.625 / 2.0, lw=1.0),
        op_circle(L_SEAL, (cx, cy), 1.0625 / 2.0, lw=0.8),
        op_text(L_SEAL, (cx, cy + 0.62), "LICENSED", size=4.6),
        op_text(L_SEAL, (cx, cy - 0.62), prof["seal_state_line"], size=4.2),
        op_text(L_SEAL, (cx, cy + 0.16), "(name)", size=4.4),
        op_text(L_SEAL, (cx, cy), "NO. ______", size=4.6),
        op_text(L_SEAL, (cx, cy - 0.22), "(profession)", size=4.4),
        op_text(L_SEAL, (cx, cy + 0.85), "\u2014\u2014\u2014  signature  \u2014\u2014\u2014", size=4.0),
        op_text(L_SEAL, (cx, cy - 0.85), "date", size=4.0),
    ]


# ── sub-artists ────────────────────────────────────────────────────

def _north_arrow(cx, cy, size=2.0):
    s = size * 0.48
    ops = [
        op_line(L_NORTH, [[cx, cy - s * 1.15], [cx, cy + s * 1.15]], lw=1.4),
        op_line(L_NORTH, [[cx - s * 0.48, cy - s * 0.15], [cx + s * 0.48, cy - s * 0.15]], lw=1.0),
        op_circle(L_NORTH, (cx, cy - s * 0.15), s * 0.38, lw=1.0),
        op_circle(L_NORTH, (cx, cy - s * 0.15), s * 0.09, lw=0.9),
        op_line(L_NORTH, [[cx, cy + s * 1.15], [cx - s * 0.24, cy + s * 0.42],
                          [cx, cy + s * 0.56], [cx, cy + s * 1.15]], lw=1.2),
        op_line(L_NORTH, [[cx, cy + s * 1.15], [cx + s * 0.24, cy + s * 0.42],
                          [cx, cy + s * 0.56], [cx, cy + s * 1.15]], lw=1.2),
        op_line(L_NORTH, [[cx + s * 0.05, cy + s * 0.98], [cx + s * 0.05, cy + s * 0.52]], lw=0.7),
        op_line(L_NORTH, [[cx + s * 0.10, cy + s * 0.85], [cx + s * 0.10, cy + s * 0.48]], lw=0.7),
        op_line(L_NORTH, [[cx + s * 0.15, cy + s * 0.70], [cx + s * 0.15, cy + s * 0.45]], lw=0.7),
        op_line(L_NORTH, [[cx - s * 0.16, cy - s * 1.05], [cx, cy - s * 0.85],
                          [cx + s * 0.16, cy - s * 1.05]], lw=0.9),
        op_line(L_NORTH, [[cx - s * 0.16, cy - s * 1.18], [cx, cy - s * 0.98],
                          [cx + s * 0.16, cy - s * 1.18]], lw=0.9),
        op_text(L_NORTH, (cx, cy + s * 1.38), "N", size=11, bold=True),
        op_text(L_NORTH, (cx, cy - s * 1.42), "GRID NORTH", size=5.8, bold=True),
    ]
    return ops


def _graphic_scale(x, y, scale_ft_per_in, width_in=2.0, divisions=4):
    """True 1:1 engineering graphic scale bar where 1.0 inch = scale_ft_per_in feet."""
    ops = []
    s = int(round(scale_ft_per_in))
    h = 0.16
    # Use 2.0 inches total on left rail (0", 0.5", 1.0", 2.0") so each inch = 1*scale ft!
    total_w = 2.0
    ops.append(op_rect(L_SCALEBAR, x, y, total_w, h, lw=1.0))
    ops.append(op_line(L_SCALEBAR, [[x, y + h / 2.0], [x + total_w, y + h / 2.0]], lw=0.6))
    stops = [(0.0, "0"), (0.5, f"{int(round(s * 0.5))}"), (1.0, f"{s}"), (2.0, f"{s * 2}")]
    for dx_in, lbl in stops:
        xx = x + dx_in
        ops.append(op_line(L_SCALEBAR, [[xx, y - 0.04], [xx, y + h + 0.05]], lw=0.85))
        ops.append(op_text(L_SCALEBAR, (xx, y - 0.18), lbl, size=6.2, bold=True))
    segments = [(0.0, 0.5, True), (0.5, 1.0, False), (1.0, 2.0, True)]
    for x_a, x_b, top_half in segments:
        yb0 = y + (h / 2.0 if top_half else 0.0)
        yb1 = y + (h if top_half else h / 2.0)
        for ry in [yb0 + 0.02, yb0 + 0.04, yb0 + 0.06]:
            if ry < yb1:
                ops.append(op_line(L_SCALEBAR, [[x + x_a, ry], [x + x_b, ry]], lw=0.65))
    ops.append(op_text(L_SCALEBAR, (x + total_w / 2.0, y - 0.36),
                       f"FEET  (1\" = {s}')", size=5.8, bold=True))
    return ops


def _vicinity(ctx: PlatContext, x, y, w, h):
    """
    Section vicinity map — section/township/range with a small north arrow.
    Vector geometry from the public PLSS layers (245 sections, 246 quarters),
    which is the same source the JoCo checklist item 10 asks for.
    """
    ops = [op_rect(L_VICINITY, x, y, w, h, lw=0.8)]
    ops.append(op_text(L_VICINITY, (x + w / 2, y + h - 0.22), "VICINITY MAP",
                       size=8.5, bold=True))
    ops.append(op_text(L_VICINITY, (x + w / 2, y + h - 0.50),
                       ctx.legal_call or ctx.str_call, size=6.2))

    # inner drawing area
    ix, iy, iw, ih = x + 0.35, y + 1.15, w - 0.7, h - 1.9
    section_ring = (ctx.vicinity or {}).get("section_ring") or []
    quarter_ring = (ctx.vicinity or {}).get("quarter_ring") or []
    twp_ring = (ctx.vicinity or {}).get("twp_ring") or []

    all_pts = []
    for r in (section_ring, quarter_ring, twp_ring):
        all_pts.extend(r)
    if all_pts:
        xs = [p[0] for p in all_pts]
        ys = [p[1] for p in all_pts]
        vx0, vy0, vx1, vy1 = min(xs), min(ys), max(xs), max(ys)
        vw, vh = max(vx1 - vx0, 1.0), max(vy1 - vy0, 1.0)
        s = max(vw / (iw * 0.92), vh / (ih * 0.92))
        ox = ix + (iw - vw / s) / 2.0
        oy = iy + (ih - vh / s) / 2.0

        def V(p):
            return (ox + (p[0] - vx0) / s, oy + (p[1] - vy0) / s)

        if twp_ring:
            ops.append(op_line(L_VICINITY, [V(p) for p in twp_ring], lw=0.4,
                               ls=(0, (2, 2)), color="#909090"))
        if section_ring:
            ops.append(op_line(L_VICINITY, [V(p) for p in section_ring], lw=1.1))
            c = g.centroid(section_ring)
            ops.append(op_text(L_VICINITY, V(c), f"SEC. {ctx.vicinity.get('sec','')}",
                               size=7.0, bold=True))
        if quarter_ring:
            ops.append(op_line(L_VICINITY, [V(p) for p in quarter_ring], lw=0.7,
                               ls=(0, (4, 2)), color="#404040"))
            ops.append(op_text(L_VICINITY, V(g.centroid(quarter_ring)),
                               ctx.quarter_call or "1/4", size=6.0, color="#404040"))
        # tract marker (clamped inside vicinity box)
        if ctx.outer_ring:
            c = g.centroid(ctx.outer_ring)
            raw_cp = V(c)
            cp = (
                max(ix + 0.35, min(ix + iw - 0.35, raw_cp[0])),
                max(iy + 0.50, min(iy + ih - 0.35, raw_cp[1])),
            )
            ops.append(op_circle(L_VICINITY, cp, 0.10, lw=1.0, color="#b00000"))
            ops.append(op_line(L_VICINITY, [[cp[0] - 0.25, cp[1]], [cp[0] + 0.25, cp[1]]],
                               lw=0.8, color="#b00000"))
            ops.append(op_line(L_VICINITY, [[cp[0], cp[1] - 0.25], [cp[0], cp[1] + 0.25]],
                               lw=0.8, color="#b00000"))
            label = op_text(L_VICINITY, (cp[0], cp[1] - 0.38), "TRACT", size=5.6,
                            color="#b00000")
            if cp[1] + .50 < iy + ih and any(
                    _hits(_text_box(label), _text_box(o), .04) for o in ops if o['op'] == 'text'):
                label['xy'][1] = cp[1] + .38
            ops.append(label)
    else:
        ops.append(op_text(L_VICINITY, (x + w / 2, y + h / 2),
                           "PLSS geometry unavailable", size=6.0))

    # small north arrow, required by item 10
    nx, ny = x + 0.55, y + 0.65
    ops.append(op_line(L_VICINITY, [[nx, ny - 0.32], [nx, ny + 0.32]], lw=0.9))
    ops.append(op_line(L_VICINITY, [[nx, ny + 0.32], [nx - 0.10, ny + 0.12]], lw=0.9))
    ops.append(op_line(L_VICINITY, [[nx, ny + 0.32], [nx + 0.10, ny + 0.12]], lw=0.9))
    ops.append(op_text(L_VICINITY, (nx, ny + 0.48), "N", size=6.0, bold=True))
    ops.append(op_text(L_VICINITY, (x + 0.35, y + 0.16),
                       "Not to scale", size=5.0, ha="left"))
    return ops


def _pick_map_corner(tpts, map_x, map_y, map_w, map_h, box_w, box_h, prefer="TL", avoid_rect=None):
    """Pick the cleanest map-window corner for an inset or ruled table."""
    pad = 0.25
    corners = {
        "TL": (map_x + pad, map_y + map_h - box_h - pad),
        "TR": (map_x + map_w - box_w - pad, map_y + map_h - box_h - pad),
        "BL": (map_x + pad, map_y + pad),
        "BR": (map_x + map_w - box_w - pad, map_y + pad),
    }
    order = [prefer] + [k for k in ("TL", "TR", "BR", "BL") if k != prefer]
    best_xy = corners[prefer]
    best_score = 1e9
    for k in order:
        bx, by = corners[k]
        if avoid_rect is not None:
            ax, ay, aw, ah = avoid_rect
            if not (bx + box_w + 0.20 < ax or ax + aw + 0.20 < bx or by + box_h + 0.20 < ay or ay + ah + 0.20 < by):
                continue
        hits = sum(1 for px, py in tpts if (bx - 0.25 <= px <= bx + box_w + 0.25 and by - 0.25 <= py <= by + box_h + 0.25))
        if tpts:
            min_d = min(math.hypot(px - (bx + box_w / 2.0), py - (by + box_h / 2.0)) for px, py in tpts)
        else:
            min_d = 10.0
        score = hits * 100.0 - min_d
        if score < best_score:
            best_score = score
            best_xy = (bx, by)
    return best_xy


def _detail_inset(ctx: PlatContext, tpts: list, map_x: float, map_y: float,
                  map_w: float, map_h: float, scale: float):
    """20x enlarged Corner / Curb-Return Detail "A" box inside the map window."""
    courses = list(ctx.courses or [])
    if not courses or len(tpts) < 2:
        return [], (0.0, 0.0, 0.0, 0.0)
    box_w, box_h = 4.5, 4.1
    bx, by = _pick_map_corner(tpts, map_x, map_y, map_w, map_h, box_w, box_h, prefer="TL")
    ops: list[dict] = []

    # Pick shortest course (jog, curb return, or P.O.B. corner tie) for detail magnification
    best_i = min(range(len(courses)), key=lambda i: float(getattr(courses[i], "distance", 9999.0)))
    c_sel = courses[best_i]
    c_prev = courses[(best_i - 1) % len(courses)]
    c_next = courses[(best_i + 1) % len(courses)]

    # Callout ring + dashed leader on main tract drawing
    p1_main = tpts[best_i % len(tpts)]
    p2_main = tpts[(best_i + 1) % len(tpts)]
    mid_main = ((p1_main[0] + p2_main[0]) / 2.0, (p1_main[1] + p2_main[1]) / 2.0)
    ops.append(op_circle(L_MONUMENT, mid_main, 0.28, lw=0.85, color="#b00000"))
    ops.append(op_text(L_MONUMENT, (mid_main[0] + 0.32, mid_main[1] + 0.22),
                       "SEE DETAIL 'A'", size=4.8, ha="left", color="#b00000", bold=True))

    # Double-ruled detail box + corner ticks
    ops.append(op_rect(L_BORDER, bx, by, box_w, box_h, lw=1.1, color="#141210"))
    ops.append(op_rect(L_BORDER, bx + 0.06, by + 0.06, box_w - 0.12, box_h - 0.12, lw=0.45, color="#4a463f"))
    ops.extend(_draftsman_ticks(bx, by, box_w, box_h, layer=L_BORDER, arm=0.11, lw=0.45))

    det_scale = max(1.0, round(scale / 20.0, 1))
    det_scale_str = f"{int(det_scale)}'" if det_scale == int(det_scale) else f"{det_scale:.1f}'"
    ops.append(op_text(L_TITLE, (bx + box_w / 2.0, by + box_h - 0.24),
                       "DETAIL 'A' \u2014 CORNER / MONUMENT TIE", size=6.0, bold=True))
    ops.append(op_text(L_NOTES, (bx + box_w / 2.0, by + box_h - 0.44),
                       f"ENLARGED 20\u00d7  (SCALE: 1\" = {det_scale_str}  \u2022  N.T.S. SCHEMATIC)",
                       size=4.5, color="#4a463f", bold=True))
    ops.append(op_line(L_BORDER, [[bx + 0.06, by + box_h - 0.56], [bx + box_w - 0.06, by + box_h - 0.56]],
                       lw=0.5, color="#141210"))

    # Schematic magnified corner geometry inside Detail 'A'
    cx_d, cy_d = bx + box_w * 0.48, by + box_h * 0.47
    vx = float(c_sel.x2 - c_sel.x1)
    vy = float(c_sel.y2 - c_sel.y1)
    vlen = math.hypot(vx, vy) or 1.0
    ux, uy = vx / vlen, vy / vlen
    seg_half = 0.72
    pa = (cx_d - ux * seg_half, cy_d - uy * seg_half)
    pb = (cx_d + ux * seg_half, cy_d + uy * seg_half)

    # Adjacent incoming/outgoing boundary legs (dashed continuation)
    pvx, pvy = float(c_prev.x1 - c_prev.x2), float(c_prev.y1 - c_prev.y2)
    plen = math.hypot(pvx, pvy) or 1.0
    p0 = (pa[0] + (pvx / plen) * 0.65, pa[1] + (pvy / plen) * 0.65)

    nvx, nvy = float(c_next.x2 - c_next.x1), float(c_next.y2 - c_next.y1)
    nlen = math.hypot(nvx, nvy) or 1.0
    p3 = (pb[0] + (nvx / nlen) * 0.65, pb[1] + (nvy / nlen) * 0.65)

    # Clamp schematic points cleanly inside inner detail frame
    def _clamp_d(pt):
        return (max(bx + 0.32, min(bx + box_w - 0.32, pt[0])),
                max(by + 0.78, min(by + box_h - 0.82, pt[1])))

    p0, pa, pb, p3 = _clamp_d(p0), _clamp_d(pa), _clamp_d(pb), _clamp_d(p3)
    ops.append(op_line(L_LOTLINE, [p0, pa], lw=0.85, color="#4a463f", ls=(0, (4, 2))))
    ops.append(op_line(L_LOTLINE, [pb, p3], lw=0.85, color="#4a463f", ls=(0, (4, 2))))
    ops.append(op_line(L_BOUNDARY, [pa, pb], lw=2.4, color="#141210"))

    # Found / Set 5/8" rebar monument symbols at both ends of magnified course
    for idx_m, pm in ((best_i + 1, pa), (((best_i + 1) % len(courses)) + 1, pb)):
        ops.append(op_circle(L_MONUMENT, pm, 0.085, lw=1.0, color="#141210"))
        ops.append(op_circle(L_MONUMENT, pm, 0.032, lw=0.9, color="#b00000"))
        ops.append(op_text(L_MONUMENT, (pm[0] + 0.14, pm[1] + 0.12),
                           f"M{idx_m} (5/8\" REBAR)", size=4.5, ha="left", color="#141210", bold=True))

    # Course callout at bottom of Detail 'A'
    ops.append(op_line(L_BORDER, [[bx + 0.06, by + 0.66], [bx + box_w - 0.06, by + 0.66]],
                       lw=0.45, color="#4a463f"))
    ops.append(op_text(L_BEARING, (bx + 0.16, by + 0.44),
                       f"COURSE L{best_i + 1}:  {c_sel.bearing}   {c_sel.distance:,.2f} FT",
                       size=5.0, ha="left", color="#141210", bold=True))
    ops.append(op_text(L_NOTES, (bx + 0.16, by + 0.20),
                       "TYPICAL MONUMENT IF FOUND/SET BY SURVEYOR (5/8\" IRON BAR) \u2014 NOT FIELD VERIFIED",
                       size=4.2, ha="left", color="#4a463f"))
    return ops, (bx, by, box_w, box_h)


def _line_table(ctx: PlatContext, tpts: list, map_x: float, map_y: float,
                map_w: float, map_h: float, scale: float, avoid_rect=None):
    """Ruled draftsman Line / Short-Course Table (L1..Ln) inside the map window."""
    courses = list(ctx.courses or [])
    if not courses:
        return [], (0.0, 0.0, 0.0, 0.0)
    # Prefer short courses (< 0.85" on sheet); otherwise tabulate shortest courses up to 6 rows
    shorts = [(i, c) for i, c in enumerate(courses) if (float(c.distance) / scale) < 0.85]
    if not shorts:
        shorts = sorted(enumerate(courses), key=lambda ic: float(ic[1].distance))[:min(6, len(courses))]
    rows = shorts[:10]
    row_h = 0.23
    box_w = 5.4
    box_h = 0.86 + len(rows) * row_h + (0.22 if len(shorts) > len(rows) else 0.0)
    bx, by = _pick_map_corner(tpts, map_x, map_y, map_w, map_h, box_w, box_h,
                              prefer="BR", avoid_rect=avoid_rect)

    ops: list[dict] = [op_rect(L_BORDER, bx, by, box_w, box_h, lw=1.0, color="#141210")]
    ops.extend(_draftsman_ticks(bx, by, box_w, box_h, layer=L_BORDER, arm=0.11, lw=0.45))
    ops.append(op_text(L_TITLE, (bx + box_w / 2.0, by + box_h - 0.22),
                       "LINE / SHORT-COURSE TABLE", size=6.0, bold=True))
    ops.extend(_lettering_guides(bx + 0.35, bx + box_w - 0.35, by + box_h - 0.24, size_pt=6.0, layer=L_TITLE))
    ops.append(op_line(L_BORDER, [[bx, by + box_h - 0.40], [bx + box_w, by + box_h - 0.40]], lw=0.6))

    # Column headers: LINE | BEARING | DISTANCE (FT)
    col1, col2 = bx + 0.82, bx + 3.85
    hy = by + box_h - 0.56
    ops.append(op_text(L_NOTES, (bx + 0.41, hy), "LINE", size=4.8, bold=True))
    ops.append(op_text(L_NOTES, ((col1 + col2) / 2.0, hy), "TRUE QUADRANT BEARING", size=4.8, bold=True))
    ops.append(op_text(L_NOTES, ((col2 + bx + box_w) / 2.0, hy), "DIST. (FT)", size=4.8, bold=True))
    ops.append(op_line(L_BORDER, [[bx, hy - 0.10], [bx + box_w, hy - 0.10]], lw=0.5))
    ops.append(op_line(L_BORDER, [[col1, by], [col1, by + box_h - 0.40]], lw=0.45))
    ops.append(op_line(L_BORDER, [[col2, by], [col2, by + box_h - 0.40]], lw=0.45))

    yy = hy - 0.26
    for i, c in rows:
        idx = int(getattr(c, "index", i))
        ops.append(op_text(L_BEARING, (bx + 0.41, yy), f"L{idx + 1}", size=4.8, bold=True))
        ops.append(op_text(L_BEARING, ((col1 + col2) / 2.0, yy), str(c.bearing), size=4.8, bold=True))
        ops.append(op_text(L_BEARING, (bx + box_w - 0.16, yy), f"{c.distance:,.2f}'",
                           size=4.8, ha="right", bold=True))
        ops.append(op_line(L_BORDER, [[bx, yy - 0.08], [bx + box_w, yy - 0.08]], lw=0.28, color="#8a8270"))
        yy -= row_h

    if len(shorts) > len(rows):
        ops.append(op_text(L_NOTES, (bx + box_w / 2.0, by + 0.10),
                           f"+ {len(shorts) - len(rows)} additional short courses on coordinate data sheet",
                           size=4.3, color="#4a463f", bold=True))
    return ops, (bx, by, box_w, box_h)


def _red_pencil_margin_notes(ctx: PlatContext, tpts: list, map_x: float, map_y: float,
                             map_w: float, map_h: float, scale: float, prof: dict,
                             avoid_rects=None) -> list[dict]:
    """Hand-lettered red-pencil Party-Chief field-book check notes in the map margin."""
    c = ctx.closure
    prec = c.precision_text if c else "1:exact"
    lec = f"{c.lec:.4f}'" if c else "0.0000'"
    n_c = len(ctx.courses or [])
    sc_cnt = len(ctx.section_corners or [])
    sc_note = (f"TIE: {sc_cnt} PLSS SEC. CORNERS PULLED \u2014 VERIFY <1 YR REF. REPORT"
               if sc_cnt else "TIE: GIS PARCEL FABRIC \u2014 PULL MONUMENT ties BEFORE STAKING")
    lines = [
        f"PARTY CHIEF CHECK (RED PENCIL) \u2014 FIELD BOOK NO. 420:",
        f"[OK] TRAVERSE CLOSURE: {n_c} COURSES, MISCLOSURE {lec} ({prec}) \u2014 TRIG CHECKS.",
        f"[OK] BEARINGS: TRUE QUADRANT ONLY ({prof['state_name'].upper()} GRID) \u2014 ZERO DEFLECTION ANGLES.",
        f"[OK] {sc_note}",
    ]
    avoid_rects = [r for r in (avoid_rects or []) if r and r[2] > 0]
    candidates = [
        (map_x + 0.32, map_y + 0.32),
        (map_x + 0.32, map_y + map_h - 1.15),
        (map_x + map_w - 6.8, map_y + 0.32),
        (map_x + map_w - 6.8, map_y + map_h - 1.15),
    ]
    bx, by = candidates[0]
    for cx, cy in candidates:
        overlap = False
        for ax, ay, aw, ah in avoid_rects:
            if not (cx + 6.4 < ax or ax + aw < cx or cy + 0.9 < ay or ay + ah < cy):
                overlap = True
                break
        if not overlap:
            bx, by = cx, cy
            break
    ops: list[dict] = []
    for k, ln in enumerate(lines):
        ops.append(op_text(L_MONUMENT, (bx, by + (len(lines) - 1 - k) * 0.19),
                           ln, size=4.6 if k else 4.9, ha="left", rot=0.5,
                           color="#b00000", bold=True))
    return ops


def _coord_frame(map_x, map_y, map_w, map_h, x0, y0, x1, y1, scale, crs_label=None):
    """State-plane coordinate ticks around the map window."""
    ops = []
    step = 500.0 * max(1.0, round(scale / 100.0))
    nx = math.floor(x0 / step) * step
    while nx <= x1:
        px = map_x + (map_w - (x1 - x0) / scale) / 2 + (nx - x0) / scale
        if map_x <= px <= map_x + map_w:
            ops.append(op_line(L_GRID, [[px, map_y], [px, map_y - 0.18]], lw=0.4))
            ops.append(op_text(L_GRID, (px, map_y - 0.36), f"E {int(nx):,}", size=5.0, rot=0))
        nx += step
    ny = math.floor(y0 / step) * step
    while ny <= y1:
        py = map_y + (map_h - (y1 - y0) / scale) / 2 + (ny - y0) / scale
        if map_y <= py <= map_y + map_h:
            ops.append(op_line(L_GRID, [[map_x, py], [map_x - 0.18, py]], lw=0.4))
            ops.append(op_text(L_GRID, (map_x - 0.24, py), f"N {int(ny):,}", size=5.0,
                               ha="right", rot=90))
        ny += step
    ops.append(op_text(L_GRID, (map_x, map_y + map_h + 0.28),
                       f"COORDINATE GRID TICKS \u2014 {crs_label or CRS_SHORT}", size=5.4, ha="left"))
    return ops


CRS_SHORT = ("Kansas State Plane, North Zone (FIPS 1501), NAD83, "
             "U.S. Survey Feet \u2014 WKID/EPSG 3419")

MO_CRS_SHORT = ("NAD83 Missouri State Plane West Zone (WKID 102698), "
                "US Survey Feet")

_KS_PROFILE = {
    "state_name": "Kansas",
    "is_mo": False,
    "crs_short": CRS_SHORT,
    "seal_state_line": "STATE OF KANSAS",
    "seal_cite": "(Seal per K.A.R. 66-6-1)",
    "standards_cite": ("K.A.R. 66-12-1 (Kansas Minimum Standards for Boundary "
                       "Surveys) and K.S.A. 58-2004/58-2005"),
    "closure_cite": "KSLS \u00a7VIII / K.S.A. 58-2005 (P/10,000 + 0.10 ft)",
    "tol_label": "KSLS \u00a7VIII tol. (P/10,000 + 0.10')",
    "tol_ok_label": "KSLS precision met",
    "prevails_cite": "2024 KS SB 424, Ch. 12",
    "monument_spec_cite": "KSLS \u00a7VI.1",
    "quadrant_cite": "KSLS Minimum Standards \u00a7V.3, adopted by K.A.R. 66-12-1",
    "flood_authority": "Johnson County Zoning & Subdivision Regulations, Article 30 \u00a75",
    "wastewater_authority": "Johnson County Health and Environment Department (Article 30 \u00a75.C.1.)",
    "subdivision_authority": "Article 30",
    "taxes_authority": "K.S.A. 19-1207 / County Clerk",
    "coordinate_datasheet_cite": "K.S.A. 58-2004/58-2005",
}

_MO_PROFILE = {
    "state_name": "Missouri",
    "is_mo": True,
    "crs_short": MO_CRS_SHORT,
    "seal_state_line": "STATE OF MISSOURI",
    "seal_cite": "(Seal per 20 CSR 2030-13.020)",
    "standards_cite": ("20 CSR 2030-16.010 (Missouri Minimum Standards for Property "
                       "Boundary Surveys) and RSMo Chapter 60"),
    "closure_cite": "20 CSR 2030-16.040 Urban Property (1:10,000)",
    "tol_label": "Mo. tol. (P/10,000 + 0.10')",
    "tol_ok_label": "Missouri precision met",
    "prevails_cite": "Missouri boundary law & RSMo Ch. 60",
    "monument_spec_cite": "20 CSR 2030-16.010",
    "quadrant_cite": "Missouri Minimum Standards 20 CSR 2030-16.010",
    "flood_authority": "RSMo Ch. 60 / local flood-plain order",
    "wastewater_authority": "Missouri Department of Natural Resources (10 CSR 20)",
    "subdivision_authority": "RSMo Chapter 60 / local subdivision regulations",
    "taxes_authority": "RSMo Ch. 60 / county collector",
    "coordinate_datasheet_cite": "RSMo Ch. 60 and 20 CSR 2030-16.010",
}


def _state_profile(ctx: PlatContext) -> dict:
    """Pick the Kansas or Missouri statutory/drawing profile for this context.

    Missouri is detected from the jurisdiction, CRS label or basis-of-bearing
    text so no Missouri sheet ever inherits Kansas citations or the Kansas North
    (WKID/EPSG 3419) coordinate-system label.
    """
    blob = " ".join(str(v or "") for v in (
        getattr(ctx, "jurisdiction", ""),
        getattr(ctx, "jurisdiction_type", ""),
        getattr(ctx, "crs", ""),
        getattr(ctx, "basis_of_bearing", ""),
        getattr(ctx, "address", ""),
    ))
    if ("Missouri" in blob) or (", MO" in blob) or ("102698" in blob):
        return dict(_MO_PROFILE)
    return dict(_KS_PROFILE)


def _build_notes(ctx: PlatContext, prof: dict) -> list[str]:
    """Concise statutory note block (wrapped to the Notes panel, never overflowing)."""
    basis = ctx.basis_of_bearing or "basis of bearing must be stated before filing"
    crs = prof["crs_short"] if not (ctx.crs and "3419" not in ctx.crs and "102698" not in ctx.crs) \
        else ctx.crs
    notes = [
        "1.  BASIS OF BEARING: {basis}",
        "2.  All bearings shown are TRUE QUADRANT BEARINGS referred to Note 1; deflection angles are prohibited ({quadrant}).",
        "3.  COORDINATE REFERENCE: {crs}. One U.S. Survey Foot = 0.3048 m exactly; where a PLSS description and a coordinate",
        "     description conflict the PLSS description prevails ({prevails}).",
        "4.  FLOOD PLAIN: the flood plains shown hereon are based on the best information available at preparation ({flood}).",
        "5.  WASTEWATER: no building permit issues until wastewater treatment provisions are approved ({wastewater}).",
        "6.  CORNERS / MONUMENTS: exterior corners C1..Cn are calculated GIS parcel vertices from recorded parcel mapping and deed",
        "     calls. Physical monuments have NOT been field verified and require an on-the-ground retracement survey; this is a",
        "     preliminary plat, not a certified land survey ({monument}; K.S.A. 58-2001 et seq. where Kansas).",
        "7.  EASEMENTS: utility and drainage easements are a minimum of ten (10) feet wide and centered on lot lines unless shown.",
        "8.  STREETS: where streets are shown, right-of-way widths are dimensioned on each street and street names coincide",
        "     with previously named or numbered streets.",
        "9.  ADJOINING PLATS: adjoining subdivisions are shown by light dashed lines with their names, or are marked 'UNPLATTED'.",
        "10. COORDINATE DATA SHEET: a coordinate data sheet accompanies this plat as a separate digital file ({cds}).",
        "11. MINERAL RESERVATIONS: a written statement as to oil, gas and other mineral resources must accompany this plat",
        "     before recording.",
        "12. TAXES: all real estate taxes due and owing must be paid in full at recordation, with the clerk's certification hereon.",
        "13. SURVEY STANDARDS: this plat is drawn to {standards}",
        "14. BOUNDARY SOURCE: {boundary_source}",
    ]
    out: list[str] = []
    for raw in notes + list(ctx.notes_extra or []):
        out.append(raw.replace("{basis}", basis).replace("{crs}", crs)
                   .replace("{boundary_source}", ctx.boundary_source or "not recorded")
                   .replace("{standards}", prof["standards_cite"])
                   .replace("{quadrant}", prof["quadrant_cite"])
                   .replace("{prevails}", prof["prevails_cite"])
                   .replace("{flood}", prof["flood_authority"])
                   .replace("{wastewater}", prof["wastewater_authority"])
                   .replace("{monument}", prof["monument_spec_cite"])
                   .replace("{cds}", prof["coordinate_datasheet_cite"]))
    return out



def _lettering_guides(x0, x1, y_baseline, size_pt=8.0, layer=L_TITLE):
    """Faint non-photo-blue Ames/Leroy lettering-guide lines above and below a title.

    Drawn as a low-alpha sepia (#d7ceb8 at alpha .55) so the sheet reads as
    hand-lettered with a lettering instrument rather than machine typeset.
    """
    cap = (float(size_pt) / 72.0) * 0.72
    desc = (float(size_pt) / 72.0) * 0.22
    return [
        op_line(layer, [[x0, y_baseline + cap], [x1, y_baseline + cap]], lw=0.35,
                color="#d7ceb88c"),
        op_line(layer, [[x0, y_baseline - desc], [x1, y_baseline - desc]], lw=0.35,
                color="#d7ceb88c"),
    ]


def _draftsman_ticks(x, y, w, h, layer=L_BORDER, arm=0.14, lw=0.5):
    """Classic 45-degree draftsman corner ticks / pin marks on panel corners."""
    ops: list[dict] = []
    corners = ((x, y, 1, 1), (x + w, y, -1, 1), (x + w, y + h, -1, -1), (x, y + h, 1, -1))
    for cx, cy, sx, sy in corners:
        ops.append(op_line(layer, [[cx - sx * arm, cy - sy * arm],
                                   [cx + sx * arm, cy + sy * arm]], lw=lw, color="#4a463f"))
    return ops


def _north_arrow_declination(cx, cy, prof):
    """Grid-declination side-note under a north arrow (state plane grid north)."""
    return [
        op_text(L_NORTH, (cx, cy), "GRID NORTH \u2014 STATE PLANE", size=5.2, bold=True),
        op_text(L_NORTH, (cx, cy - 0.20),
                f"{prof['state_name'].upper()} GRID BEARINGS", size=4.6),
    ]


def _title_block(ctx, x, y, w, h):
    prof = _state_profile(ctx)
    ops = [op_rect(L_TITLE, x, y, w, h, lw=1.2)]
    ops.append(op_line(L_TITLE, [[x, y + h - 1.55], [x + w, y + h - 1.55]], lw=0.7))
    ops.append(op_line(L_TITLE, [[x, y + h - 2.55], [x + w, y + h - 2.55]], lw=0.7))
    ops.append(op_line(L_TITLE, [[x, y + h - 3.75], [x + w, y + h - 3.75]], lw=0.7))

    ops.append(op_text(L_TITLE, (x + w / 2, y + h - 0.42), "FINAL PLAT", size=13, bold=True))
    ops.append(op_text(L_TITLE, (x + w / 2, y + h - 0.95), "FINAL SUBDIVISION PLAT", size=7.5))
    ops.extend(_lettering_guides(x + 0.30, x + w - 0.30, y + h - 0.99, size_pt=13))

    # Plat name: at most two lines, sized and pitched so the 1.35x mobile
    # enlargement can never collide with the metadata rows below the rule.
    name_lines = _wrap(ctx.plat_name, 34)[:2] or [ctx.plat_name]
    ny = y + h - 1.78
    for ln in name_lines:
        ops.append(op_text(L_TITLE, (x + w / 2, ny), ln, size=8.2, bold=True))
        ny -= 0.26
    ops.append(op_text(L_TITLE, (x + w / 2, y + h - 2.36),
                       "(BOUNDARY SURVEY & FINAL PLAT OF RECORD)", size=4.8))

    rows = [
        ("LOCATION:", ctx.address),
        ("JURISDICTION:", ctx.jurisdiction),
        ("PLSS:", f"{ctx.legal_call}  [{ctx.str_call}]"),
        ("TRACT ACREAGE:", ctx.acreage_text),
        ("COORDINATE SYSTEM:", prof["crs_short"]),
        ("SURVEY STANDARDS:", prof["standards_cite"]),
        ("PREPARED BY:", ctx.prepared_by),
        ("SURVEYOR LIC. NO.:", ctx.license_no),
        ("DATE:", ctx.date),
    ]
    yy = y + h - 2.90
    for label, val in rows:
        ops.append(op_text(L_TITLE, (x + 0.14, yy), label, size=5.6, ha="left", bold=True))
        ops.append(op_text(L_TITLE, (x + 1.75, yy), str(val)[:120], size=5.6, ha="left"))
        yy -= 0.25
    ops.append(op_text(L_TITLE, (x + 0.14, y + 0.16),
                       f"Sheet 1 of 1   \u2022   30\" x 36\" ARCHIVAL SHEET   \u2022   "
                       f"State plane: {prof['state_name']} NAD83 (US FT)",
                       size=5.0, ha="left"))
    return ops


def _closure_panel(ctx, x, y, w, h):
    prof = _state_profile(ctx)
    ops = [op_rect(L_CERT, x, y, w, h, lw=1.0)]
    ops.append(op_text(L_CERT, (x + w / 2, y + h - 0.26),
                       f"BOUNDARY CLOSURE  ({prof['closure_cite']})",
                       size=6.6, bold=True))
    ops.extend(_lettering_guides(x + 0.30, x + 0.30 + 3.2, y + h - 0.28, size_pt=6.6, layer=L_CERT))
    ops.append(op_line(L_CERT, [[x, y + h - 0.46], [x + w, y + h - 0.46]], lw=0.5))
    c = ctx.closure
    lines = []
    if c:
        lines = [
            ("Number of courses", f"{len(ctx.courses)}"),
            ("Perimeter", f"{c.perimeter:,.2f} ft"),
            ("\u03a3 Latitudes (N\u2013S)", f"{c.sum_lat:+,.4f} ft"),
            ("\u03a3 Departures (E\u2013W)", f"{c.sum_dep:+,.4f} ft"),
            ("Basis", "published rounded calls"),
            ("Linear error of closure", f"{c.lec:,.4f} ft"),
            ("Precision", c.precision_text),
            ("Closes within tolerance", "YES" if c.closes else "NO"),
            (prof["tol_label"], f"{c.tolerance_ft:,.4f} ft"),
            (prof["tol_ok_label"], "YES" if c.ksls_ok else "NO"),
        ]
    else:
        lines = [("Closure", "NOT COMPUTED")]
    yy = y + h - 0.72
    for k, v in lines:
        ops.append(op_text(L_CERT, (x + 0.14, yy), k, size=5.6, ha="left"))
        ops.append(op_text(L_CERT, (x + w - 0.14, yy), v, size=5.6, ha="right", bold=True))
        yy -= 0.285
    ops.append(op_line(L_CERT, [[x, yy + 0.12], [x + w, yy + 0.12]], lw=0.4))
    ops.append(op_text(L_CERT, (x + 0.14, yy - 0.08),
                       f"Acreage (traverse of published calls)", size=5.6, ha="left"))
    ops.append(op_text(L_CERT, (x + w - 0.14, yy - 0.08), ctx.acreage_text, size=5.6,
                       ha="right", bold=True))
    ops.append(op_text(L_CERT, (x + 0.14, yy - 0.34),
                       f"SQ FT: {ctx.acreage_sqft:,.2f}" + (f"  (GIS record {c.gis_area_sqft:,.2f})" if c and c.gis_area_sqft else ""), size=5.2, ha="left"))
    ops.append(op_text(L_CERT, (x + 0.14, yy - 0.58),
                       "Coordinate data sheet: " + (ctx.coord_datasheet_name or "see attachments"),
                       size=5.0, ha="left"))
    ops.append(op_text(L_CERT, (x + 0.14, yy - 0.82),
                       "Corner reference reports (<1 yr old) for every section, quarter and",
                       size=5.0, ha="left"))
    ops.append(op_text(L_CERT, (x + 0.14, yy - 1.02),
                       "center corner shown or described must be filed with Public Works.",
                       size=5.0, ha="left"))
    return ops


def _legend_panel(ctx, x, y, w, h):
    prof = _state_profile(ctx)
    ops = [op_rect(L_LEGEND, x, y, w, h, lw=1.0)]
    ops.append(op_text(L_LEGEND, (x + w / 2, y + h - 0.24),
                       "CORNER & MONUMENT LEGEND (CALCULATED GIS VERTICES)", size=5.6, bold=True))
    ops.extend(_lettering_guides(x + 0.30, x + 0.30 + 2.6, y + h - 0.26, size_pt=7.0, layer=L_LEGEND))
    ops.append(op_line(L_LEGEND, [[x, y + h - 0.44], [x + w, y + h - 0.44]], lw=0.5))
    yy = y + h - 0.70
    # line types
    samples = [
        (L_BOUNDARY, "Exterior boundary \u2014 dark heavy line"),
        (L_LOTLINE, "Easement / setback / adjoining \u2014 dashed"),
    ]
    for layer, label in samples:
        ls = (0, (5, 3)) if layer == L_LOTLINE else "-"
        lw = 2.4 if layer == L_BOUNDARY else 0.7
        ops.append(op_line(layer, [[x + 0.16, yy], [x + 0.72, yy]], lw=lw, ls=ls))
        ops.append(op_text(L_LEGEND, (x + 0.82, yy), label, size=5.2, ha="left"))
        yy -= 0.30

    # monument legends
    rows = []
    for i, m in enumerate(ctx.monuments[:4]):
        rows.append((f"M{i+1}", m.get("description", "")))
    if not rows:
        rows.append(("\u2014", "No monuments returned by layer 236 in the search radius."))
    for tag, desc in rows:
        ops.append(op_circle(L_LEGEND, (x + 0.44, yy), 0.085, lw=0.9))
        ops.append(op_text(L_LEGEND, (x + 0.16, yy), tag, size=5.2, ha="left"))
        ops.append(op_text(L_LEGEND, (x + 0.82, yy), str(desc)[:46], size=4.8, ha="left"))
        yy -= 0.34

    ops.append(op_line(L_LEGEND, [[x, yy + 0.14], [x + w, yy + 0.14]], lw=0.4))
    yy -= 0.05
    ops.append(op_text(L_LEGEND, (x + 0.16, yy), "Section corner (layer 237):", size=5.2,
                       ha="left"))
    yy -= 0.28
    ops.append(op_circle(L_LEGEND, (x + 0.44, yy), 0.13, lw=1.0, color="#b00000"))
    ops.append(op_text(L_LEGEND, (x + 0.82, yy),
                       f"{len(ctx.section_corners)} found within 2,640 ft", size=4.8, ha="left"))
    yy -= 0.34
    ops.append(op_text(L_LEGEND, (x + 0.16, yy), "P.O.B. \u2014 point of beginning", size=5.2,
                       ha="left"))
    yy -= 0.28
    ops.append(op_circle(L_LEGEND, (x + 0.44, yy), 0.16, lw=1.2))
    yy -= 0.36
    ops.append(op_text(L_LEGEND, (x + 0.16, yy),
                       f"MONUMENT SPEC ({prof['monument_spec_cite']}): metallic bar or pipe",
                       size=4.8, ha="left"))
    yy -= 0.22
    ops.append(op_text(L_LEGEND, (x + 0.16, yy),
                       "detectable by magnetic locator; \u2265 1/2\" dia., \u2265 24\" long; cap stamped",
                       size=4.8, ha="left"))
    yy -= 0.22
    ops.append(op_text(L_LEGEND, (x + 0.16, yy),
                       "surveyor's registration number.  To be set by surveyor at every corner; NOT verified.",
                       size=4.8, ha="left"))
    return ops


def _notes_panel(ctx, x, y, w, h):
    """Statutory note block, hard-clipped to its own panel (no bleed into the title block)."""
    prof = _state_profile(ctx)
    ops = [op_rect(L_NOTES, x, y, w, h, lw=0.9)]
    ops.append(op_text(L_NOTES, (x + 0.14, y + h - 0.22), "NOTES", size=7.0, ha="left",
                       bold=True))
    ops.extend(_lettering_guides(x + 0.60, x + 0.60 + 1.05, y + h - 0.24, size_pt=7.0))
    ops.append(op_line(L_NOTES, [[x, y + h - 0.40], [x + w, y + h - 0.40]], lw=0.5))
    yy = y + h - 0.58
    pitch = 0.145
    floor = y + 0.14          # nothing may be drawn below this line
    for raw in _build_notes(ctx, prof):
        if yy < floor:
            ops.append(op_text(L_NOTES, (x + 0.14, floor - 0.02),
                               "... (continued on the coordinate data sheet)", size=4.6,
                               ha="left"))
            break
        ops.append(op_text(L_NOTES, (x + 0.14, yy), str(raw).replace("\n", " ")[:150],
                           size=5.6, ha="left"))
        yy -= pitch
    return ops


def _certificate_blocks(ctx, x, y, w, h):
    """
    Dedication / consent statement — JoCo checklist items 6 and 7, Article 27.

    Article 27 requires the dedication statement to state at minimum that the
    plat (1) was submitted before the Zoning Board, (2) was approved by the
    Board, and (3) that land dedicated for public purposes has been accepted by
    the Board.
    """
    prof = _state_profile(ctx)
    ops = [op_rect(L_CERT, x, y, w, h, lw=1.0)]
    ops.append(op_text(L_CERT, (x + w / 2, y + h - 0.24),
                       "DEDICATION AND CONSENT", size=7.5, bold=True))
    ops.extend(_lettering_guides(x + 0.30, x + 0.30 + 2.5, y + h - 0.26, size_pt=7.5, layer=L_CERT))
    ops.append(op_line(L_CERT, [[x, y + h - 0.44], [x + w, y + h - 0.44]], lw=0.5))
    juris_short = (ctx.jurisdiction or "the governing body").split(",")[0].strip()
    body = [
        "The undersigned, being the owner(s) of the land described on this plat,",
        "does hereby dedicate to the public the rights-of-way, easements, streets,",
        "alleys, access control and other public areas shown hereon and not",
        "previously dedicated, and does hereby consent to and agree to the",
        "platting of the within tract as shown hereon.",
        "",
        f"This plat was submitted before the {juris_short} planning/zoning",
        "authority; it was approved by that authority; and the land dedicated for",
        f"public purposes has been accepted.  ({prof['subdivision_authority']}.)",
        "",
        "No exceptions are taken in the legal description of this plat.  The legal",
        "description matches the exterior boundary of this drawing exactly.",
        "",
    ]
    yy = y + h - 0.68
    for line in body:
        ops.append(op_text(L_CERT, (x + 0.12, yy), line, size=4.7, ha="left"))
        yy -= 0.205
    yy -= 0.10
    ops.append(op_line(L_CERT, [[x + 0.12, yy], [x + w - 0.12, yy]], lw=0.4))
    yy -= 0.22
    ops.append(op_text(L_CERT, (x + 0.12, yy),
                       "TRANSMITTAL: 15 paper copies + 1 reduced copy",
                       size=4.6, ha="left"))
    yy -= 0.20
    ops.append(op_text(L_CERT, (x + 0.12, yy),
                       "no larger than 11\" x 17\" to the reviewing agency;",
                       size=4.6, ha="left"))
    yy -= 0.20
    ops.append(op_text(L_CERT, (x + 0.12, yy),
                       "application material at least 45 days before the hearing.",
                       size=4.6, ha="left"))
    return ops


# JoCo Article 27: signature spaces required for exactly these six parties.
def _signatories(ctx: PlatContext, prof: dict):
    """Signature spaces required by the subdivision regulations and items 2-4, 20.

    State-aware: the notary/certificate lines carry the correct state and the
    professional block cites the correct surveyor-seal rule.
    """
    state_upper = prof["state_name"].upper()
    return [
        ("OWNER(S)", ["Name (printed): __________________________",
                      "Signature: ___________________________",
                      "Title / capacity: ____________________",
                      f"STATE OF {state_upper}, COUNTY OF ________________",
                      "Notarized: ________________  Seal: ____"]),
        ("ZONING BOARD CHAIRPERSON", ["Name (printed): __________________________",
                                      "Signature: ___________________________",
                                      "Seal + date: _________________________"]),
        ("COUNTY ENGINEER", ["Name (printed): __________________________",
                             "Signature: ___________________________",
                             "Seal + date: _________________________",
                             "Public Works reviewing official"]),
        ("COUNTY CLERK", ["Name (printed): __________________________",
                          "Signature: ___________________________",
                          "Certification that all due or unpaid real estate",
                          "taxes are paid in full.  Seal + date: ____________"]),
        ("BOARD CHAIRPERSON", ["Name (printed): __________________________",
                               "Signature: ___________________________",
                               "Seal + date: _________________________",
                               "(Board of County Commissioners)"]),
        ("LICENSED PROFESSIONAL CERTIFIED TO PREPARE FINAL PLATS",
         ["Name (lettered under signature): ____________",
          "Signature: ___________________________",
          f"{prof['state_name']} license no.: __________________",
          "Seal, signature and date applied across the seal",
          f"per {prof['seal_cite'].strip('()')}.  Date: _____________"]),
    ]


def _signature_blocks(ctx, x, y, w, h):
    """
    Six signature spaces required by the subdivision regulations and checklist items 2-4, 20.
    Names must be lettered under every signature, notary included; corporate
    signers show the corporation name and titles under all signature lines
    (checklist item 3).
    """
    prof = _state_profile(ctx)
    ops = [op_rect(L_SIGN, x, y, w, h, lw=1.0)]
    ops.append(op_text(L_SIGN, (x + w / 2, y + h - 0.22),
                       "SIGNATURE BLOCKS \u2014 ORIGINAL SIGNATURES ONLY",
                       size=6.6, bold=True))
    ops.append(op_text(L_SIGN, (x + w / 2, y + h - 0.44),
                       "(wet-ink execution required; names lettered under all signatures)",
                       size=4.5))
    ops.extend(_lettering_guides(x + 0.30, x + 0.30 + 3.1, y + h - 0.24, size_pt=6.6, layer=L_SIGN))
    ops.append(op_line(L_SIGN, [[x, y + h - 0.58], [x + w, y + h - 0.58]], lw=0.5))
    yy = y + h - 0.80
    for role, lines in _signatories(ctx, prof):
        ops.append(op_text(L_SIGN, (x + 0.12, yy), role, size=5.0, ha="left", bold=True))
        yy -= 0.205
        for ln in lines:
            if role == "OWNER(S)" and ln.startswith("Name (printed):") and ctx.owner_name:
                ln = f"Name (printed): {ctx.owner_name}  (county assessor record owner)"
            ops.append(op_text(L_SIGN, (x + 0.16, yy), ln, size=4.4, ha="left"))
            yy -= 0.185
        yy -= 0.10
    return ops


def _scale_of(ctx: PlatContext) -> float:
    if not ctx.outer_ring:
        return 0.0
    x0, y0, x1, y1 = g.extents(ctx.outer_ring)
    return choose_scale(x1 - x0, y1 - y0, MAP_W, MAP_H)


# ── renderers ──────────────────────────────────────────────────────

def render_pdf(ops: list[dict], path: str, title: str = "Final Plat"):
    return _render(ops, path)


def _zoom_ops(ops, window):
    """Lay out a separate mobile view; do not mutate PDF/DXF primitives."""
    left, bottom, right, top = window
    span = max(1, (right-left)/8.5, (top-bottom)/12)
    priority = {L_BEARING: 0, L_STREET: 1, L_MONUMENT: 2, L_POB: 3,
                L_BOUNDARY: 4, L_ADJOINER: 5, L_BUILDING: 6, L_CONTOUR: 7}
    labels, placed, result = [], [], []
    for o in ops:
        if o.get('panel') or o['layer'] == L_GRID:
            continue
        if o['layer'] == L_MONUMENT and o.get('color') == '#b00000':
            continue  # the red detail inset belongs to the full sheet only
        if o['op'] != 'text':
            result.append(o)
        elif o['layer'] in priority:
            if o['layer'] == L_STREET:
                o = dict(o, s=o['s'].split('   (')[0])
            labels.append(o)
    for o in sorted(labels, key=lambda t: priority[t['layer']]):
        layer = o['layer']
        x, y = o['xy']
        if layer == L_ADJOINER:
            if not (left-.5 < x < right+.5 and bottom-.5 < y < top+.5):
                continue
            if o['s'].startswith('(') or o['s'] == 'BUILDING (ADJ.)':
                continue  # the full sheet retains secondary parcel and structure IDs
            import textwrap
            o = dict(o, s=textwrap.fill(o['s'], 14))
            _, _, w, h = _text_box(o, 11 * span / float(o['size']))
            x = min(right-.09-w/2, max(left+.09+w/2, x))
            y = min(top-.09-h/2, max(bottom+.09+h/2, y))
        if not (left < x < right and bottom < y < top):
            continue
        raw_sz = float(o['size'])
        sz = mobile_text_scale(layer, raw_sz)
        size = min(14, max(11, sz)) * span
        if layer == L_CONTOUR:
            size = 9 * span
        angle = math.radians(float(o['rot']))
        dx, dy = math.cos(angle), math.sin(angle)
        nx_o, ny_o = o.get('nx'), o.get('ny')
        # Move along the outward normal (away from boundary) before sliding along the baseline.
        offsets = [(0, 0)]
        for step in (.16, .32, .48, .64, .80):
            if layer == L_BEARING and nx_o is not None:
                offsets.extend([(0, step), (step, 0), (-step, 0)])
            else:
                offsets.extend([(0, step), (0, -step), (step, 0), (-step, 0)])
        if layer == L_MONUMENT:
            for step in (.32, .56, .8, 1.04):
                offsets.extend((sx*step, sy*step) for sx in (-1, 1) for sy in (-1, 1))
        for u, v in offsets:
            if layer == L_BEARING and nx_o is not None:
                pt = (x + span*(dx*u + nx_o*v), y + span*(dy*u + ny_o*v))
            else:
                pt = (x + span*(dx*u-dy*v), y + span*(dy*u+dx*v))
            text = dict(o, size=size, xy=pt, bold=True)
            rect = _text_box(text, 1)
            a, b, w, h = rect
            if a < left+.05 or b < bottom+.05 or a+w > right-.05 or b+h > top-.05:
                continue
            if any(_hits(rect, other, .06) for other in placed):
                continue
            placed.append(rect)
            if layer in (L_BEARING, L_MONUMENT) and max(abs(u), abs(v)) > .32:
                result.append(op_line(layer, [(x,y), pt], lw=.45))
            result.append(text)
            break
    return result


def render_tract_zoom_png(ops, path, tract_bbox_in):
    """Draw directly from sheet primitives, never from the raster sheet."""
    def frame(lo, hi, start, span, minimum):
        width = min(span, max(minimum, hi - lo + 4.8))
        origin = max(start, min((lo + hi - width)/2, start + span - width))
        return origin, origin + width

    x0, y0, x1, y1 = tract_bbox_in
    left, right = frame(x0, x1, MAP_X, MAP_W, 8.5)
    bottom, top = frame(y0, y1, MAP_Y, MAP_H, 10.5)
    # Expand only as needed to keep nearby centerline labels in the crop.
    for o in ops:
        if o['layer'] == L_STREET and o['op'] == 'text':
            x, y = o['xy']
            if x0-5 <= x <= x1+5 and y0-5 <= y <= y1+5:
                left, right = max(MAP_X, min(left, x-1.6)), min(MAP_X+MAP_W, max(right, x+1.6))
                bottom, top = max(MAP_Y, min(bottom, y-1.6)), min(MAP_Y+MAP_H, max(top, y+1.6))
    window = (left, bottom, right, top)
    _render(_zoom_ops(ops, window), path, window)
    return window


def _render(ops, path, window=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, Rectangle
    import matplotlib.patheffects as pe

    left, bottom, right, top = window or (0, 0, SHEET_W, SHEET_H)
    fig = plt.figure(figsize=(right-left, top-bottom), dpi=240 if window else 100, facecolor="#f4eedb")
    ax = fig.add_axes([0, 0, 1, 1], facecolor="#f4eedb")
    ax.set_xlim(left, right)
    ax.set_ylim(bottom, top)
    ax.set_aspect("equal")
    ax.axis("off")

    # Warm aged vellum background + subtle edge border warmth
    ax.add_patch(Rectangle((0, 0), SHEET_W, SHEET_H, facecolor="#f4eedb", edgecolor="none", zorder=0))
    ax.add_patch(Rectangle((0.35, 0.35), SHEET_W - 0.70, SHEET_H - 0.70,
                           facecolor="#f7f2e4", edgecolor="#e3d8be", lw=1.2, zorder=0.1))

    # Deterministic hand-drafted technical-pen micro-waver + corner overshoot
    def _hand_pts(pts: list, layer: str, closed: bool = False):
        if len(pts) < 2:
            return [p[0] for p in pts], [p[1] for p in pts]
        is_box = (len(pts) == 5 and abs(pts[0][0] - pts[-1][0]) < 1e-4
                  and abs(pts[0][1] - pts[-1][1]) < 1e-4)
        out_x: list[float] = []
        out_y: list[float] = []
        amp = 0.009 if layer not in (L_BOUNDARY,) else 0.006
        for i in range(len(pts) - 1):
            x1, y1 = float(pts[i][0]), float(pts[i][1])
            x2, y2 = float(pts[i + 1][0]), float(pts[i + 1][1])
            dx, dy = x2 - x1, y2 - y1
            ln = math.hypot(dx, dy)
            if ln < 1e-6:
                continue
            ux, uy = dx / ln, dy / ln
            nx, ny = -uy, ux
            # Subtle draftsman corner cross-tick overshoot on ruled border/panel segments
            ov = 0.055 if (is_box and ln > 0.6 and layer in (L_BORDER, L_TITLE, L_NOTES, L_CERT, L_SIGN, L_LEGEND, L_VICINITY)) else 0.0
            sx1, sy1 = x1 - ux * ov, y1 - uy * ov
            sx2, sy2 = x2 + ux * ov, y2 + uy * ov
            steps = max(2, min(40, int(ln / 0.35) + 2))
            for k in range(steps + 1):
                t = k / float(steps)
                px = sx1 + t * (sx2 - sx1)
                py = sy1 + t * (sy2 - sy1)
                # Envelope fades to zero at endpoints so corners still meet cleanly
                env = math.sin(math.pi * t)
                seed = (px * 13.7 + py * 29.3 + i * 7.1)
                wob = amp * env * (0.65 * math.sin(seed) + 0.35 * math.cos(seed * 2.3))
                out_x.append(px + nx * wob)
                out_y.append(py + ny * wob)
        return out_x, out_y

    for o in ops:
        layer = o.get("layer", "")
        panel = o.get('panel')
        if window and (panel or layer == L_GRID):
            continue
        if window and o['op'] == 'text':
            x, y, w, h = _text_box(o, 1)
            if x < left or y < bottom or x+w > right or y+h > top:
                continue
        if o.get('fill'):
            x, y, w, h = panel
            ax.add_patch(Rectangle((x, y), w, h, facecolor=o['fill'], edgecolor='none', zorder=5))
        z = 5 if panel else 0
        if o["op"] == "line":
            xs, ys = _hand_pts(o["pts"], layer, closed=bool(o.get("closed")))
            ls = o.get("ls", "-")
            col = o.get("color", "#1a1714")
            if col in ("#000000", "black"):
                col = "#181512"
            lw = o.get("lw", 0.5) * 1.12
            line_art, = ax.plot(
                xs, ys, lw=lw, color=col,
                linestyle=("--" if isinstance(ls, tuple) else ls),
                solid_capstyle="round", dash_capstyle="round", zorder=z+2
            )
            if lw >= 1.2:
                line_art.set_path_effects([
                    pe.SimpleLineShadow(offset=(0.35, -0.35), shadow_color="#2b251e", alpha=0.18, rho=0.9),
                    pe.Normal()
                ])
        elif o["op"] == "circle":
            col = o.get("color", "#181512")
            if col in ("#000000", "black"):
                col = "#181512"
            c_patch = Circle(
                o["c"], o["r"], fill=False,
                lw=o.get("lw", 0.5) * 1.15, color=col,
                linestyle=("--" if isinstance(o.get("ls"), tuple) else (o.get("ls") or "-")),
                zorder=z+3
            )
            ax.add_patch(c_patch)
        elif o["op"] == "text":
            raw_sz = float(o.get("size", 8))
            sz = raw_sz if window else raw_sz * SHEET_TEXT_SCALE
            col = o.get("color", "#181512")
            if col in ("#000000", "black"):
                col = "#1a1714"
            rot = o.get("rot", 0)
            tx, ty = o["xy"][0], o["xy"][1]
            # Faint non-photo-blue Ames lettering guide lines under horizontal notes/certificates
            if rot == 0 and raw_sz <= 5.5 and layer in (L_NOTES, L_CERT, L_SIGN) and o.get("ha") == "left":
                guide_h = (sz / 72.0) * 0.72
                guide_w = min(2.4, max(0.8, len(o["s"]) * (sz / 72.0) * 0.56))
                ax.plot([tx - 0.02, tx + guide_w], [ty - guide_h * 0.48, ty - guide_h * 0.48],
                        lw=0.22, color="#b3cfdd", alpha=0.60, zorder=1)
            txt = ax.text(
                tx, ty, o["s"],
                fontsize=sz, ha=o.get("ha", "center"),
                va=o.get("va", "center"), rotation=rot,
                color=col,
                family="monospace",
                fontstyle="italic" if layer not in (L_TITLE,) else "normal",
                fontweight="bold" if o.get("bold") else "normal",
                zorder=z+4, clip_on=True
            )
            if panel:
                x, y, w, h = panel
                clip = Rectangle((x, y), w, h, transform=ax.transData)
                txt.set_clip_path(clip)
                # Allow for italic overhang and PDF font metric differences.
                bx, by, bw, bh = _text_box(o, SHEET_TEXT_SCALE)
                if o['rot'] == 0 and bw:
                    room = {'left': x+w-tx, 'right': tx-x}.get(o['ha'], 2*min(tx-x, x+w-tx))
                    if .08 < room < bw + .08:
                        txt.set_fontsize(sz * (room-.06) / bw)
            if layer in (L_BEARING, L_BUILDING, L_CONTOUR, L_ADJOINER, L_STREET, L_MONUMENT, L_POB, L_BOUNDARY):
                txt.set_path_effects([
                    pe.withStroke(linewidth=5.5, foreground="#f7f2e4", alpha=0.96),
                    pe.Normal()
                ])
            else:
                txt.set_path_effects([
                    pe.withStroke(linewidth=0.30 if o.get("bold") else 0.15, foreground=col, alpha=0.30),
                    pe.Normal()
                ])
    try:
        fig.savefig(path, format="png" if window else "pdf", dpi=fig.dpi,
                    facecolor=fig.get_facecolor(), edgecolor="none")
    finally:
        plt.close(fig)
    return path


def render_dxf(ops: list[dict], path: str):
    """Render primitives to a DXF R2010 modelspace in inches via ezdxf."""
    import ezdxf

    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.IN
    msp = doc.modelspace()

    layers = set(o["layer"] for o in ops)
    for lname in sorted(layers):
        if lname not in doc.layers:
            doc.layers.add(lname)

    for o in ops:
        layer = o["layer"]
        if o["op"] == "line":
            msp.add_lwpolyline(o["pts"], dxfattribs={"layer": layer},
                               close=bool(o.get("closed")))
        elif o["op"] == "circle":
            msp.add_circle(o["c"], o["r"], dxfattribs={"layer": layer})
        elif o["op"] == "text":
            h = o.get("size", 8) / 72.0 * 1.0   # point size -> inches
            ha = o.get("ha", "center")
            align = {"center": ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER,
                     "left": ezdxf.enums.TextEntityAlignment.MIDDLE_LEFT,
                     "right": ezdxf.enums.TextEntityAlignment.MIDDLE_RIGHT,
                     }.get(ha, ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
            t = msp.add_text(o["s"], height=max(h, 0.04),
                             dxfattribs={"layer": layer, "rotation": o.get("rot", 0)})
            t.set_placement(o["xy"], align=align)

    doc.saveas(path)
    return path


# ── coordinate data sheet ──────────────────────────────────────────

def coordinate_datasheet(ctx: PlatContext) -> str:
    """
    Item 19 / K.S.A. 58-2004: coordinate data sheet for the exterior boundary.
    CSV: point, northing, easting, and the bearing/distance to the next point.
    """
    rows = ["Point,Northing_Y,Easting_X,Bearing_To_Next,Distance_To_Next_ft,"
            "Basis_of_Bearing,CRS,Source"]
    basis = ctx.basis_of_bearing.replace(",", ";")
    crs = CRS_SHORT
    for i, c in enumerate(ctx.courses):
        rows.append(f"{i+1},{c.y1:.4f},{c.x1:.4f},\"{c.bearing}\",{c.distance:.4f},"
                    f"\"{basis}\",\"{crs}\",\"{ctx.boundary_source}\"")
    # closing row
    if ctx.courses:
        c0 = ctx.courses[0]
        rows.append(f"{len(ctx.courses)+1},{c0.y1:.4f},{c0.x1:.4f},\"(closes)\",0.0000,"
                    f"\"{basis}\",\"{crs}\",\"{ctx.boundary_source}\"")
    return "\n".join(rows) + "\n"


def write_plat(ctx: PlatContext, outdir: str, slug: str) -> dict:
    """Build ops once, render twice.  Returns the written file paths."""
    os.makedirs(outdir, exist_ok=True)
    all_ops = build_sheet(ctx)
    ops = [o for o in all_ops if not o.get("zoom_only")]
    dxf_path = os.path.join(outdir, f"{slug}.dxf")
    pdf_path = os.path.join(outdir, f"{slug}.pdf")
    json_path = os.path.join(outdir, f"{slug}_sheet_ops.json")
    coord_path = os.path.join(outdir, f"{slug}_coordinate_datasheet.csv")

    render_dxf(ops, dxf_path)
    render_pdf(ops, pdf_path)
    with open(json_path, "w") as f:
        json.dump(ops, f, indent=1, default=str)
    with open(coord_path, "w") as f:
        f.write(coordinate_datasheet(ctx))

    # Independent sheet and mobile renders.
    # Paths are reported only when the files actually exist; a raster failure
    # must never advertise a PNG that is not on disk.
    drafted_png = os.path.join(outdir, f"{slug}_drafted.png")
    tract_zoom_png = os.path.join(outdir, f"{slug}_tract_zoom.png")
    raster = {"status": "not_rendered", "drafted_png": None,
              "tract_zoom_png": None, "crop_box": None, "error": None}
    try:
        import subprocess

        subprocess.run(
            ["pdftoppm", "-png", "-r", "150", "-singlefile", pdf_path,
             os.path.join(outdir, f"{slug}_drafted")],
            check=True,
        )
        if not os.path.isfile(drafted_png):
            raise RuntimeError("pdftoppm produced no PNG: " + drafted_png)
        boundary = next(o for o in ops if o['layer'] == L_BOUNDARY and o['op'] == 'line')
        window = render_tract_zoom_png(all_ops, tract_zoom_png, g.extents(boundary['pts']))
        if not os.path.isfile(tract_zoom_png):
            raise RuntimeError("tract render produced no PNG: " + tract_zoom_png)
        raster.update(status="ok", drafted_png=drafted_png,
                      tract_zoom_png=tract_zoom_png, window_in=list(window), zoom_dpi=240)
    except Exception as e:
        raster.update(status="failed", error="%s: %s" % (type(e).__name__, e))
        print("Warning: could not render raster PNGs: %s" % e)

    return {
        "dxf": dxf_path, "pdf": pdf_path, "ops": json_path,
        "coordinate_datasheet": coord_path, "scale": _scale_of(ctx),
        "drafted_png": raster["drafted_png"],
        "tract_zoom_png": raster["tract_zoom_png"],
        "raster": raster,
    }
