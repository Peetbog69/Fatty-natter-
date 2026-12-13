#!/usr/bin/env python3
"""
legal_description.py — metes-and-bounds description generator for JoCo plats.

Requirements implemented (JoCo checklist item 8; KSLS Minimum Standards §II;
K.S.A. 58-2004/58-2005):

  * metes and bounds originating from a MONUMENTED corner
  * in unplatted areas the POB must be a corner of an aliquot part of a section
    or a government lot, or a monumented corner along the exterior of an
    adjoining recorded subdivision
  * statement of BASIS OF BEARING
  * government lot or aliquot part, section, township, range and county stated
  * OVERALL ACREAGE included in the description
  * the phrase "shall hereafter be known as (name)"
  * NO exceptions
  * the description must match the exterior boundary of the drawing exactly --
    both are generated from the same ring
  * preparer's name, license number and date of preparation in the caption/body
  * QUADRANT BEARINGS ONLY: deflection angles are prohibited on plats and
    boundary descriptions (KSLS §V.3)
"""

from __future__ import annotations

import math
from typing import Optional

import geodesy as g
from platgen import PlatContext, CRS_SHORT, _state_profile


def _ns_ew_words(bearing: str) -> str:
    """'N 45°12'30\" E' -> 'North 45 degrees 12 minutes 30 seconds East'."""
    b = bearing.replace("\u00b0", " degrees ").replace("'", " minutes ").replace('"', " seconds")
    words = {"N": "North", "S": "South", "E": "East", "W": "West"}
    toks = b.split()
    return " ".join(words.get(t, t) for t in toks)


def _bearing_spoken(bearing: str) -> str:
    """Use the numeral d/m/s form: N 45°12'30\" E."""
    return bearing


_QNAME = {"NE": "Northeast", "NW": "Northwest", "SE": "Southeast", "SW": "Southwest"}


def _aliquot_pob_tie(ctx):
    """Return (quarter phrase, (corner name, tie bearing, tie dist)) or (None, None).

    Corner = nearest corner of the GIS PLSS quarter-section polygon extents to
    the POB (calculated position, not a found monument).
    """
    import re
    m = re.search(r"(NE|NW|SE|SW)$", (ctx.quarter_call or "").strip().upper())
    if not m:
        return None, None
    qname = f"the {_QNAME[m.group(1)]} Quarter"
    ring = (ctx.vicinity or {}).get("quarter_ring") or []
    if not ring:
        return qname, None
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    corners = {"Northwest": (min(xs), max(ys)), "Northeast": (max(xs), max(ys)),
               "Southwest": (min(xs), min(ys)), "Southeast": (max(xs), min(ys))}
    px, py = ctx.pob
    name, (cx, cy) = min(corners.items(), key=lambda kv: math.hypot(kv[1][0] - px, kv[1][1] - py))
    dx, dy = px - cx, py - cy
    dist = math.hypot(dx, dy)
    if dist < 0.005:
        return qname, (name, "N 00\u00b000'00\" E", 0.0)
    bearing, _ = g.quadrant_bearing(dx, dy)
    return qname, (name, bearing, dist)


def generate_legal_description(ctx: PlatContext,
                               prepared_by: Optional[str] = None,
                               license_no: Optional[str] = None,
                               date: Optional[str] = None) -> str:
    """
    Build the metes-and-bounds description from the plat's own course list, so
    the text and the drawing cannot diverge.
    """
    if not ctx.courses:
        return ("LEGAL DESCRIPTION UNAVAILABLE — no boundary geometry was "
                "returned for this address.\n")

    prepared_by = prepared_by or ctx.prepared_by
    license_no = license_no or ctx.license_no
    date = date or ctx.date

    basis = ctx.basis_of_bearing or "NOT ESTABLISHED (must be stated before filing)"
    prof = _state_profile(ctx)
    crs = ctx.crs or prof["crs_short"]
    call = ctx.legal_call or ctx.str_call
    quarter = ctx.quarter_call or "(aliquot part not determined)"
    juris = ctx.jurisdiction or "the county of record"

    pob = ctx.pob
    qname, qtr_corner = _aliquot_pob_tie(ctx)
    if qname:
        quarter = qname
    L: list[str] = []

    L.append("LEGAL DESCRIPTION")
    L.append("=" * 78)
    L.append("")
    L.append(f"Prepared by: {prepared_by}")
    L.append(f"{prof['state_name']} professional license no.: {license_no}")
    L.append(f"Date of preparation: {date}")
    L.append(f"{juris}")
    L.append("")

    L.append("A tract of land being more particularly described as follows:")
    L.append("")
    L.append(f"Being a part of {quarter} of {call}, {juris}, and being")
    L.append(f"more particularly bounded and described as follows:")
    L.append("")

    # ── point of beginning ───────────────────────────────────────
    if qtr_corner:
        cname, tie_b, tie_d = qtr_corner
        L.append(f"Commencing at the {cname} corner of {quarter} of {call}, {juris}")
        L.append("(corner position calculated from the GIS PLSS quarter-section polygon, not a")
        L.append("found or measured section corner);")
        L.append("")
        L.append(f"THENCE {_bearing_spoken(tie_b)} a calculated tie distance of {tie_d:,.2f} feet")
        L.append("to the POINT OF BEGINNING, being the first corner of the tract described")
        L.append(f"herein, said point being a calculated GIS parcel boundary corner")
    else:
        L.append(f"Commencing at the nearest PLSS corner of {quarter} of {call}, {juris}")
        L.append("(aliquot corner NOT DETERMINED from available data; must be identified and")
        L.append("tied by a licensed surveyor before filing);")
        L.append("")
        L.append("THENCE to the POINT OF BEGINNING, being the first corner of the tract")
        L.append("described herein, said point being a calculated GIS parcel boundary corner")
    L.append("(monumentation not field-verified, see Corner Legend, C1), and being at")
    L.append(f"    Northing {pob[1]:,.2f} feet and Easting {pob[0]:,.2f} feet")
    L.append(f"    ({crs});")
    L.append("")

    # ── courses ──────────────────────────────────────────────────
    L.append("BASIS OF BEARING: " + basis)
    L.append("")
    L.append("THENCE, with quadrant bearings referred to the basis of bearing stated")
    L.append("above (deflection angles are not used and would be prohibited on a")
    L.append(f"{prof['state_name']} plat or boundary description, {prof['quadrant_cite']}):")
    L.append("")

    for i, c in enumerate(ctx.courses, start=1):
        L.append(f"  {i:>2}.  THENCE  {_bearing_spoken(c.bearing):<22} "
                 f"a distance of {c.distance:,.2f} feet;")
    L.append("")

    # ── closure of the description ───────────────────────────────
    L.append(f"THENCE to the POINT OF BEGINNING, enclosing {ctx.acreage_text},")
    L.append(f"more or less, containing {ctx.acreage_sqft:,.2f} square feet;")
    L.append("(area computed from the published courses above)")
    L.append("")
    L.append("as shown on and according to the Final Plat of")
    L.append(f"    {ctx.plat_name},")
    L.append(f"and the tract shown hereon shall hereafter be known as {ctx.plat_name}.")
    L.append("")
    if ctx.closure:
        c = ctx.closure
        L.append(f"CLOSURE ({prof['closure_cite']}; item 19)")
        L.append("  Computed from the published rounded calls (bearings to nearest 1\",")
        L.append("  distances to 0.01').")
        L.append(f"  Traverse perimeter ........................ {c.perimeter:,.2f} ft  (GIS perimeter: {c.gis_perimeter:,.2f} ft)")
        L.append(f"  Sum of latitudes (N-S) .................... {c.sum_lat:+,.4f} ft")
        L.append(f"  Sum of departures (E-W) ................... {c.sum_dep:+,.4f} ft")
        L.append(f"  Linear error of closure ................... {c.lec:,.4f} ft")
        L.append(f"  Traverse precision ........................ {c.precision_text}")
        L.append(f"  {prof['tol_label']} .. {c.tolerance_ft:,.4f} ft")
        L.append(f"  {prof['tol_ok_label']} .......... {'YES' if c.ksls_ok else 'NO'}")
        sq = c.published_area_sqft
        L.append(f"  Traverse area (published calls) ........... {sq:,.2f} sq ft ({sq/43560.0:,.4f} ac)")
        if c.gis_area_sqft:
            d = sq - c.gis_area_sqft
            L.append(f"  Tax record area (GIS source) .............. {c.gis_area_sqft:,.2f} sq ft "
                     f"(delta {d:+,.2f} sq ft / {abs(d)/c.gis_area_sqft*100:.3f}% rounding variance)")
        L.append("")
    L.append("NO EXCEPTIONS are taken in this description.  This description is")
    L.append("intended to describe the entire exterior boundary of the tract as shown")
    L.append("on the plat, and it matches that exterior boundary exactly.")
    L.append("")
    L.append("Where the PLSS description and the coordinate description above")
    L.append(f"conflict, the PLSS description prevails ({prof['prevails_cite']}).")
    L.append("")
    L.append("A coordinate data sheet accompanies this description as a separate")
    L.append(f"digital file ({prof['coordinate_datasheet_cite']}).")
    L.append("")
    L.append("MONUMENTATION NOTICE: Corner positions and courses are derived from Johnson")
    L.append("County AIMS digital tax parcel records and published deed inverse calls.")
    L.append("Physical boundary monuments have not been field verified. This document is a")
    L.append("preliminary boundary plat and does not constitute a certified land survey")
    L.append("under K.S.A. 58-2001 et seq.")
    L.append(f"{len(ctx.courses)} calculated exterior corners (C1..C{len(ctx.courses)}).")
    L.append("")
    L.append(f"BOUNDARY SOURCE: {ctx.boundary_source}")
    if not ctx.boundary_legal:
        L.append("  *** WARNING: the source polygon used for this pass is NOT a legal")
        L.append("      boundary.  Replace it with the recorded parcel or survey")
        L.append("      boundary before this description is filed. ***")
    L.append("")
    return "\n".join(L) + "\n"
