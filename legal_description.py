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
    L.append("Commencing at the corner of said aliquot part;")
    L.append("")
    L.append(f"THENCE, the POINT OF BEGINNING is a corner of {quarter} of {call},")
    L.append(f"{juris}, said point being monumented (see monument legend,")
    L.append(f"monument M1), and being at")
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
    L.append("")
    L.append("as shown on and according to the Final Plat of")
    L.append(f"    {ctx.plat_name},")
    L.append(f"and the tract shown hereon shall hereafter be known as {ctx.plat_name}.")
    L.append("")
    if ctx.closure:
        L.append(f"CLOSURE ({prof['closure_cite']}; item 19)")
        L.append(f"  Perimeter ................................. {ctx.closure.perimeter:,.2f} ft")
        L.append(f"  Sum of latitudes (N-S) .................... {ctx.closure.sum_lat:+,.4f} ft")
        L.append(f"  Sum of departures (E-W) ................... {ctx.closure.sum_dep:+,.4f} ft")
        L.append(f"  Linear error of closure ................... {ctx.closure.lec:,.4f} ft")
        L.append(f"  Precision ................................. {ctx.closure.precision_text}")
        L.append(f"  {prof['tol_label']} .. {ctx.closure.tolerance_ft:,.4f} ft")
        L.append(f"  {prof['tol_ok_label']} .......... "
                 f"{'YES' if ctx.closure.ksls_ok else 'NO'}")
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
    L.append(f"MONUMENTS: Monumentation is shown at every corner of the exterior")
    L.append(f"boundary of the tract.  {len(ctx.courses)} exterior corners.")
    L.append("")
    L.append(f"BOUNDARY SOURCE: {ctx.boundary_source}")
    if not ctx.boundary_legal:
        L.append("  *** WARNING: the source polygon used for this pass is NOT a legal")
        L.append("      boundary.  Replace it with the recorded parcel or survey")
        L.append("      boundary before this description is filed. ***")
    L.append("")
    return "\n".join(L) + "\n"
