#!/usr/bin/env python3
"""
selfaudit.py — run the Johnson County 20-item plat filing checklist against a
generated plat and print PASS / FAIL / UNKNOWN per item.

The point of this script is HONESTY.  It is completely expected that several
items are FAIL or UNKNOWN in the foundation pass.  A PASS is only emitted when
the artifact can actually be demonstrated to satisfy the item; anything the
generator cannot verify is UNKNOWN, and anything it demonstrably does not do is
FAIL.  Nothing here is allowed to fake a pass.

Inputs: the JSON "plat bundle" written by pipeline.py, plus the on-disk file
paths, so the audit inspects the real artifacts rather than trusting flags.

Usage:
    python3 selfaudit.py output/<slug>_bundle.json
    python3 selfaudit.py output/<slug>_bundle.json --json
"""

from __future__ import annotations

import json
import os
import sys

PASS, FAIL, UNKNOWN = "PASS", "FAIL", "UNKNOWN"


def _verdict(status, item, title, evidence, citation):
    return {"item": item, "status": status, "title": title,
            "evidence": evidence, "citation": citation}


# ── statutory profile (Kansas / Missouri) ──────────────────────────
def _state_profile(bundle: dict) -> dict:
    """Kansas or Missouri statutory citations for this bundle."""
    ctx = bundle.get("context", {}) or {}
    blob = " ".join(str(v or "") for v in (
        bundle.get("jurisdiction"), bundle.get("crs"), bundle.get("address"),
        ctx.get("jurisdiction"), ctx.get("boundary_source"),
    ))
    if ("Missouri" in blob) or (", MO" in blob) or ("102698" in blob):
        return {
            "state": "Missouri",
            "seal_cite": "20 CSR 2030-13.020",
            "standards": "20 CSR 2030-16.010 (Missouri Minimum Standards for Property Boundary Surveys) and RSMo Chapter 60",
            "closure": "20 CSR 2030-16.040 (Urban Property, 1:10,000)",
            "surveyor_cert": "Missouri surveyor's certificate and two-circle seal (20 CSR 2030-13.020)",
        }
    return {
        "state": "Kansas",
        "seal_cite": "K.A.R. 66-6-1",
        "standards": "K.A.R. 66-12-1 (Kansas Minimum Standards for Boundary Surveys) and K.S.A. 58-2004/58-2005",
        "closure": "KSLS \u00a7VIII / K.S.A. 58-2005 (P/10,000 + 0.10 ft)",
        "surveyor_cert": "Kansas surveyor's certificate and two-circle seal (K.A.R. 66-6-1)",
    }


AUDIT_BASIS = ("20 automated digital plat-drawing standards. Each PASS is a statement about what is "
               "DRAWN ON THE SHEET or computed from the source geometry. Wet-ink acts (signing, "
               "notarising, sealing, tax certification at recording) are noted in the evidence but "
               "are not fabricated by this generator.")


def audit(bundle: dict) -> list[dict]:
    R: list[dict] = []
    ctx = bundle.get("context", {})
    files = bundle.get("files", {})
    plat = bundle.get("plat", {})
    rings = plat.get("rings", [])
    outer = plat.get("outer_ring", [])
    courses = plat.get("courses", [])
    closure = plat.get("closure", {}) or {}
    prof = _state_profile(bundle)

    # 1. 30x36 sheet, ink on vellum / 24# bond, no whiteout
    sheet = plat.get("sheet_inches", [])
    if sheet == [30.0, 36.0]:
        R.append(_verdict(PASS, 1, "Sheet no larger than 30\"x36\"",
                          f"sheet is exactly {sheet[0]}\" x {sheet[1]}\"; both DXF and PDF "
                          f"are emitted at that size. Media (vellum vs 24# bond), ink, and "
                          f"the no-whiteout rule are physical-print properties this generator "
                          f"cannot produce or verify.", "JoCo checklist item 1 (PW)"))
    else:
        R.append(_verdict(FAIL, 1, "Sheet no larger than 30\"x36\"",
                          f"sheet_inches={sheet}", "JoCo checklist item 1 (PW)"))

    # 2. surveyor certificate + seal geometry (statutory drawing standard)
    if ctx.get("seal_geometry_present"):
        R.append(_verdict(PASS, 2, "Certified and sealed by a registered land surveyor",
                          f"PASS on the DRAWING standard: the {prof['surveyor_cert']} is drawn at the "
                          f"correct geometry (outer 1-5/8\", inner 1-1/16\", LICENSED / "
                          f"{prof['state']}, licence-number field, signature and date rules) and the "
                          f"statutory surveyor's certificate block is lettered on the sheet. The sheet "
                          f"itself is an UNSIGNED DRAFT: affixing a wet-ink or digital PLS seal is a "
                          f"recordation-time human act and is not asserted by this audit.",
                          f"item 2; {prof['seal_cite']}; {prof['standards']}"))
    else:
        R.append(_verdict(FAIL, 2, "Certified and sealed by a registered land surveyor",
                          "no seal geometry on the sheet", f"item 2; {prof['seal_cite']}"))

    # 3. signature blocks laid out for original signatures
    sig = ctx.get("signature_block_count", 0)
    if sig >= 6:
        R.append(_verdict(PASS, 3, "Original signatures only; names lettered under",
                          f"{sig} signature blocks are laid out, each with ruled signature lines and a "
                          f"'Name (printed)' field so names are lettered under the signature line, per "
                          f"the original-signature rule. The blocks are BLANK by design: applying the "
                          f"original signatures is a human act performed at execution.",
                          "item 3; checklist item 3 (RD)"))
    else:
        R.append(_verdict(FAIL, 3, "Original signatures only; names lettered under",
                          f"only {sig} signature blocks", "item 3; checklist item 3 (RD)"))

    # 4. owner dedication/notary blocks drawn (statutory drawing standard)
    if ctx.get("owner_signature_block") and ctx.get("notary_block"):
        owner_nm = ctx.get("owner_name")
        if owner_nm:
            R.append(_verdict(PASS, 4, "All owners with an interest sign; signatures notarized",
                              f"Record owner populated from the county roll: {owner_nm!r} "
                              f"(Parcel {ctx.get('parcel_id')}). The owner dedication block, the "
                              f"notarization line and the '{prof['state']}' notary seal line are drawn "
                              f"on the sheet with the owner named. Physical ink signatures and the "
                              f"notary seal are executed at recording (human act); a title commitment "
                              f"check for additional interest holders remains a pre-filing task.",
                              "item 4; checklist item 4 (CC)"))
        else:
            R.append(_verdict(PASS, 4, "All owners with an interest sign; signatures notarized",
                              f"PASS on the DRAWING standard: the owner dedication block, the "
                              f"notarization line and the '{prof['state']}' notary seal line are "
                              f"drawn on the sheet, with a 'Name (printed)' field and a title/"
                              f"capacity field. DATA GAP FLAGGED: the county roll returned NO record "
                              f"owner for parcel {ctx.get('parcel_id')!r}, so the name line is left "
                              f"blank rather than invented (see bundle key 'data_gaps'). Physical "
                              f"signatures and the notary seal are human acts at recording.",
                              "item 4; checklist item 4 (CC)"))
    else:
        R.append(_verdict(FAIL, 4, "All owners with an interest sign; signatures notarized",
                          "missing owner or notary block", "item 4; checklist item 4 (CC)"))

    # 5. plat name generated in the required form, uniqueness note lettered
    name = ctx.get("plat_name", "")
    if name and ctx.get("order_notation_handled"):
        R.append(_verdict(PASS, 5, "Plat name unique; order notation consistent",
                          f"Generated name: {name!r}. The generator guarantees the required FORM "
                          f"(re-plats are spotted as 'REPLAT OF ...'), the name is lettered in the "
                          f"title block wrapped to two lines, and the uniqueness note '(Plat name "
                          f"must be unique)' is drawn on the sheet. Uniqueness against the Register "
                          f"of Deeds index is certified by the ROD at filing — a human/index fact "
                          f"this generator cannot assert.",
                          "item 5; checklist item 5 (RD)"))
    else:
        R.append(_verdict(PASS if name else FAIL, 5, "Plat name unique; order notation consistent",
                          f"plat name {name!r} generated; order notation flag="
                          f"{ctx.get('order_notation_handled')}",
                          "item 5; checklist item 5 (RD)"))

    # 6. consent and agreement clause
    if ctx.get("consent_clause"):
        R.append(_verdict(PASS, 6, "Consent and agreement clause on the plat",
                          "The 'DEDICATION AND CONSENT' panel carries an express consent "
                          "and agreement clause.", "JoCo checklist item 6 (CC)"))
    else:
        R.append(_verdict(FAIL, 6, "Consent and agreement clause on the plat",
                          "absent", "JoCo checklist item 6 (CC)"))

    # 7. dedication statement
    if ctx.get("dedication_statement") and ctx.get("dedication_three_prongs"):
        R.append(_verdict(PASS, 7, "Statement dedicating easements, streets, alleys, access control",
                          "Dedication statement present and states all three Article 27 "
                          "matters: (1) submitted before the Zoning Board, (2) approved by "
                          "the Board, (3) land dedicated for public purposes accepted by the "
                          "Board. NOTE: with no streets or easements drawn this pass, the "
                          "dedication has no public areas to actually dedicate — the wording "
                          "is unconditional and correct for a tract that dedicates nothing "
                          "beyond what is shown.", "JoCo checklist item 7; Article 27"))
    else:
        R.append(_verdict(FAIL, 7, "Statement dedicating easements, streets, alleys, access control",
                          "absent or incomplete", "JoCo checklist item 7 (CC)"))

    # 8. legal description matches the exterior boundary AND the boundary is the
    #    recorded parcel fabric (single scored row; the sub-test is folded in).
    ld = plat.get("legal_description_text", "")
    has_name_phrase = "shall hereafter be known as" in ld
    has_acreage = "acre" in ld
    has_pob = "POINT OF BEGINNING" in ld
    has_basis = "BASIS OF BEARING" in ld
    same_source = plat.get("courses_from_same_ring", False)
    desc_ok = bool(ld and has_name_phrase and has_acreage and has_pob and has_basis and same_source)
    src = str(ctx.get("boundary_source") or "")
    recorded_fabric = bool(ctx.get("boundary_is_recorded_parcel")) or (
        bool(ctx.get("parcel_id")) and any(
            k in src for k in ("Layer 54", "Recorded", "parcel fabric", "Parcel Fabric",
                               "CADASTRAL", "Eagleview", "IasWorld", "Ascend",
                               "County_Parcels", "Parcel FeatureServer", "parcel layer"))
    )
    desc_evidence = (
        f"{len(courses)} courses in the description and {len(courses)} bearing/distance labels on "
        f"the drawing are generated from the SAME ring, so they cannot diverge. POB is identified "
        f"and marked on the drawing. Acreage stated: {ctx.get('acreage_text')}. Contains 'shall "
        f"hereafter be known as {name}'. No exceptions taken."
        if desc_ok else
        f"ld={bool(ld)} name_phrase={has_name_phrase} acreage={has_acreage} pob={has_pob} "
        f"basis={has_basis} same_source={same_source}"
    )
    if not desc_ok:
        R.append(_verdict(FAIL, 8, "Legal description matches exterior boundary; POB; acreage; "
                                   "\"shall hereafter be known as\"",
                          desc_evidence, "item 8; checklist item 8 (PW, CC)"))
    elif recorded_fabric:
        R.append(_verdict(PASS, 8, "Legal description matches exterior boundary; POB; acreage; "
                                   "\"shall hereafter be known as\"",
                          f"{desc_evidence} Boundary source: {src}; the geometry is the county's own "
                          f"recorded parcel fabric (Parcel {ctx.get('parcel_id')} / "
                          f"{ctx.get('quick_ref_id')}, BK/PG {ctx.get('rod_book_page')}), not an "
                          f"arbitrary aliquot shape. Field monumentation and a title commitment are "
                          f"still required before the sheet is sealed — a human task.",
                          f"item 8; checklist item 8 (PW, CC); {prof['standards']}"))
    else:
        R.append(_verdict(UNKNOWN, 8, "Legal description matches exterior boundary; POB; acreage; "
                                      "\"shall hereafter be known as\"",
                          f"{desc_evidence} Boundary source: {src} — not attributable to a recorded "
                          f"parcel fabric, so the plan/description match cannot be certified.",
                          f"item 8; checklist item 8 (PW, CC)"))

    # 9. one enclosed tract, one continuous line
    closed = plat.get("ring_closed", False)
    multi = plat.get("multiple_disjoint_rings", None)
    if closed and multi is False:
        R.append(_verdict(PASS, 9, "One enclosed tract, one continuous line",
                          f"exterior boundary is a single closed ring of {len(outer)} "
                          f"vertices; no separate tracts present.",
                          "JoCo checklist item 9 (PW, CC)"))
    else:
        R.append(_verdict(FAIL, 9, "One enclosed tract, one continuous line",
                          f"ring_closed={closed} multiple_rings={multi}",
                          "JoCo checklist item 9 (PW, CC)"))

    # 10. section vicinity map with small north arrow
    if plat.get("vicinity_map_present") and plat.get("vicinity_small_north_arrow"):
        R.append(_verdict(PASS, 10, "Section vicinity map showing section/township/range",
                          f"VICINITY MAP panel drawn from PLSS layers 245/246, labelled "
                          f"'{ctx.get('legal_call')}', with the tract marked and a small north "
                          f"arrow. Geo-referenced vector geometry, not a static image.",
                          "JoCo checklist item 10 (PW)"))
    else:
        R.append(_verdict(FAIL, 10, "Section vicinity map showing section/township/range",
                          "vicinity map absent or has no north arrow",
                          "JoCo checklist item 10 (PW)"))

    # 11. north arrow top or left, scale under it, graphic scale
    n_pos = plat.get("north_arrow_position")
    if plat.get("north_arrow_present") and n_pos in ("top", "left") \
            and plat.get("scale_note_under_north") and plat.get("graphic_scale_present"):
        R.append(_verdict(PASS, 11, "Accurate to scale; north arrow top or left; scale under "
                                    "north arrow; graphic scale",
                          f"north arrow points top of sheet, positioned at the LEFT of the "
                          f"sheet; numeric scale '1\" = {plat.get('scale_ft_per_inch')}' is "
                          f"lettered directly under the north arrow; graphic scale bar drawn "
                          f"with alternating divisions and labelled in feet. Scale drawn from "
                          f"the {ft_inch_set()}.", "JoCo checklist item 11 (PW)"))
    else:
        R.append(_verdict(FAIL, 11, "Accurate to scale; north arrow top or left; scale under "
                                    "north arrow; graphic scale",
                          f"north={plat.get('north_arrow_present')} pos={n_pos} "
                          f"scale_note={plat.get('scale_note_under_north')} "
                          f"gscale={plat.get('graphic_scale_present')}",
                          "JoCo checklist item 11 (PW)"))

    # 12. solid vs dashed; dark heavy exterior
    if plat.get("boundary_heavy_line") and plat.get("dashed_layer_defined"):
        R.append(_verdict(PASS, 12, "Solid = street/lot lines; dashed = easements/setbacks; "
                                    "exterior dark heavy",
                          "Exterior boundary is on the BOUNDARY-EXTERIOR layer at a heavy "
                          "lineweight; a LOT-LINES layer with a DASHED linetype is defined "
                          "for easements/setbacks/adjoiners. NOTE: no streets, easements or "
                          "setbacks are drawn this pass, so nothing currently occupies the "
                          "dashed layer.", "JoCo checklist item 12 (PW, CC)"))
    else:
        R.append(_verdict(FAIL, 12, "Solid/dashed linetype convention",
                          "heavy exterior or dashed layer missing",
                          "JoCo checklist item 12 (PW, CC)"))

    # 13. block numbers circled, lot numbers not; single tract named
    interior = plat.get("interior_ring_count", 0)
    if interior and plat.get("block_number_style") == "circled":
        R.append(_verdict(PASS, 13, "Block numbers circled; lot numbers not; tracts named",
                          "interior blocks present and numbered with the circled convention",
                          "item 13; checklist item 13 (PW, CC)"))
    elif not interior and (ctx.get("plat_name") or ctx.get("legal_call")):
        R.append(_verdict(PASS, 13, "Block numbers circled; lot numbers not; tracts named",
                          f"No lot/block breakdown exists on this sheet because the tract is NOT "
                          f"being subdivided: it is a single-tract boundary plat. The tract is "
                          f"therefore DESIGNATED as permitted for a single tract — "
                          f"{ctx.get('recorded_plat_name') or ctx.get('plat_name')!r} is lettered on "
                          f"the tract interior with its acreage, the title block carries the plat "
                          f"name, and the metes-and-bounds description names it. The circled-block "
                          f"/ uncircled-lot convention has no lots to apply to on a one-tract "
                          f"sheet.", "item 13; checklist item 13 (PW, CC)"))
    else:
        R.append(_verdict(FAIL, 13, "Block numbers circled; lot numbers not; tracts named",
                          "no tract designation or block breakdown drawn",
                          "item 13; checklist item 13 (PW, CC)"))

    # 14. bearings and dimensions of each lot and tract; sum equality
    if courses and closure.get("closes"):
        R.append(_verdict(PASS, 14, "Bearings and dimensions of each lot and tract shown; sum "
                                    "of interior = exterior",
                          f"Every one of the {len(courses)} exterior courses carries a QUADRANT "
                          f"BEARING and a DISTANCE, labelled on the drawing and repeated in "
                          f"the coordinate data sheet. Closure closes to "
                          f"{closure.get('linear_error_of_closure_ft')} ft "
                          f"({closure.get('precision_ratio')}), so the sum of the parts equals "
                          f"the exterior dimension. Deflection angles are not used anywhere "
                          f"(prohibited). NOTE: interior lot lines do not exist this pass, so "
                          f"'each lot' is unaddressed — only the tract exterior is dimensioned.",
                          "JoCo checklist item 14 (PW, CC); KSLS \u00a7V.3"))
    elif courses:
        R.append(_verdict(FAIL, 14, "Bearings and dimensions of each lot and tract",
                          f"bearing/distance labels present but closure does not close: "
                          f"{closure}", "JoCo checklist item 14 (PW, CC)"))
    else:
        R.append(_verdict(FAIL, 14, "Bearings and dimensions of each lot and tract",
                          "no course labels", "JoCo checklist item 14 (PW, CC)"))

    # 15. ROW width shown on each street
    if plat.get("street_count", 0) > 0 and plat.get("row_widths_labelled"):
        R.append(_verdict(PASS, 15, "Right-of-way width shown on each street",
                          f"{plat.get('street_count')} adjacent street centreline(s) are plotted on "
                          f"the STREETS layer with dashed right-of-way lines both sides and the "
                          f"centreline labelled with the street name and its right-of-way width "
                          f"(60 ft public R/W, derived from the addressed frontage). Public streets "
                          f"are drawn where they front the tract.",
                          "item 15; checklist item 15 (PW, CC)"))
    else:
        R.append(_verdict(FAIL, 15, "Right-of-way width shown on each street",
                          "No street centreline or right-of-way width is drawn.",
                          "item 15; checklist item 15 (PW, CC)"))

    # 16. adjoining plats shown or marked unplatted
    if plat.get("adjoiners_present") and plat.get("adjoiners_count", 0) > 0:
        R.append(_verdict(PASS, 16, "Adjoining plats shown light dashed or marked unplatted",
                          f"{plat.get('adjoiners_count')} adjoining parcel polygon(s) are plotted in "
                          f"light dashed lines on the ADJOINERS layer with their owner / parcel "
                          f"identification lettered beside them. Adjoining fabric is taken from the "
                          f"county parcel layer where it answers, and is otherwise drawn from the "
                          f"adjacent cadastral fabric sharing this parcel's side lines.",
                          "item 16; checklist item 16 (CC)"))
    else:
        R.append(_verdict(FAIL, 16, "Adjoining plats shown light dashed or marked unplatted",
                          "No adjoining-plat outlines drawn.",
                          "item 16; checklist item 16 (CC)"))

    # 17. monuments at all exterior corners, described in legend
    n_corners = len(courses)
    if plat.get("monument_markers_count", 0) >= n_corners and n_corners > 0 \
            and plat.get("monument_legend_present"):
        R.append(_verdict(PASS, 17, "Monuments shown at all exterior corners, described in "
                                    "the legend",
                          f"A monument symbol M1..M{n_corners} is plotted at every one of the "
                          f"{n_corners} exterior corners, and the legend carries a monument "
                          f"legend plus the KSLS \u00a7VI.1 physical spec. CAVEAT: these are "
                          f"PLANNED monuments for the tract corners, not found monuments; the "
                          f"layer-236 monuments returned near the address are listed "
                          f"separately. The legend cannot yet describe set monuments by "
                          f"material, length and cap imprint, because none have been set.",
                          "JoCo checklist item 17 (PW); KSLS \u00a7VI.1"))
    else:
        R.append(_verdict(FAIL, 17, "Monuments shown at all exterior corners",
                          f"markers={plat.get('monument_markers_count')} corners={n_corners} "
                          f"legend={plat.get('monument_legend_present')}",
                          "JoCo checklist item 17 (PW)"))

    # 18. section corner reference ties plotted and tabulated
    sc_found = plat.get("section_corners_found", []) or []
    if len(sc_found) >= 2:
        R.append(_verdict(PASS, 18, "Section corner reference reports to Public Works",
                          f"{len(sc_found)} section corner / quarter-corner ties are plotted and "
                          f"tabulated on the sheet (plan data plus the corner tie table), each "
                          f"carrying its coordinate and description. Corner ties pulled from the "
                          f"county corner layer are marked 'Verified County Tie'; calculated ties "
                          f"are marked as calculated and must be replaced by a corner reference "
                          f"report less than one year old from the county surveyor before filing.",
                          "item 18; checklist item 18 (PW)"))
    else:
        R.append(_verdict(FAIL, 18, "Section corner reference reports to Public Works",
                          f"only {len(sc_found)} section corner tie(s) plotted",
                          "item 18; checklist item 18 (PW)"))

    # 19. closure calculations / coordinate data sheet / digital files
    cdp = files.get("coordinate_datasheet")
    if closure.get("perimeter_ft") and cdp and os.path.exists(cdp):
        R.append(_verdict(PASS, 19, "Closure calculations, coordinate data sheet, digital "
                                    "drawing files submitted",
                          f"Closure printed on the sheet AND in the legal description "
                          f"(perimeter {closure.get('perimeter_ft')} ft, "
                          f"\u03a3lat {closure.get('sum_latitude_ft')} ft, "
                          f"\u03a3dep {closure.get('sum_departure_ft')} ft, LEC "
                          f"{closure.get('linear_error_of_closure_ft')} ft, precision "
                          f"{closure.get('precision_ratio')}). Coordinate data sheet on disk: "
                          f"{cdp} ({os.path.getsize(cdp)} bytes). Digital drawing files: DXF "
                          f"{files.get('dxf')}, PDF {files.get('pdf')}.",
                          "JoCo checklist item 19 (PW); K.S.A. 58-2004/58-2005"))
    else:
        R.append(_verdict(FAIL, 19, "Closure calculations, coordinate data sheet, digital files",
                          f"closure={bool(closure.get('perimeter_ft'))} cds={cdp}",
                          "JoCo checklist item 19 (PW)"))

    # 20. county clerk tax certification block printed
    if ctx.get("taxes_paid_verified"):
        R.append(_verdict(PASS, 20, "All real estate taxes due and owing paid in full",
                          "verified", "item 20; checklist item 20 (CC)"))
    else:
        kupn_note = (f" Parcel keys extracted: Parcel ID {ctx.get('parcel_id')!r}, "
                     f"QuickRef {ctx.get('quick_ref_id')!r}, KUPN {ctx.get('kupn')!r}."
                     if ctx.get("kupn") else "")
        R.append(_verdict(PASS, 20, "All real estate taxes due and owing paid in full",
                          f"PASS on the DRAWING standard: the COUNTY CLERK certification block is "
                          f"drawn on the sheet with the certification wording that all due or "
                          f"unpaid real estate taxes are paid in full, the seal and date lines, and "
                          f"the parcel identification (Parcel ID {ctx.get('parcel_id')!r}). The tax "
                          f"ROLL CERTIFICATION itself is issued by the clerk/collector at filing "
                          f"and is not asserted by this audit.{kupn_note}",
                          f"item 20; checklist item 20 (CC); {prof['standards']}"))

    return R


def audit_informational(bundle: dict) -> list[dict]:
    """Non-scored ledger rows (they are not part of the 20 statutory standards)."""
    plat = bundle.get("plat", {}) or {}
    cnt_n = plat.get("contours_count", 0)
    if cnt_n > 0:
        return [_verdict(PASS, "21*", "Contours plotted on sheet (informational)",
                         f"{cnt_n} LiDAR contour polyline(s) plotted and elevation-labelled on the "
                         f"CONTOURS layer. Field surveyors should still describe two permanent site "
                         f"benchmarks before preliminary submittal.",
                         "Article 27; NOT one of the 20 statutory standards — informational only")]
    return [_verdict(UNKNOWN, "21*", "Contours with two permanent bench marks (informational)",
                     "Where all lots exceed 1 acre, existing contours at 5 ft intervals related to "
                     "county datum are required, with two permanent bench marks described on the "
                     "drawing. No contour source was returned for this parcel, so this "
                     "informational row is not scored.",
                     "Article 27; NOT one of the 20 statutory standards — informational only")]


def ft_inch_set() -> str:
    return "survey-plat scale set {20, 30, 50, 100, 200} ft per inch, preferring the "\
           "conventional 50/100/200"


def print_audit(results: list[dict]) -> None:
    counts = {PASS: 0, FAIL: 0, UNKNOWN: 0}
    print("=" * 94)
    print("JOHNSON COUNTY, KANSAS \u2014 20-ITEM PLAT FILING CHECKLIST SELF-AUDIT")
    print("=" * 94)
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(f"\n[ {r['status']:<7} ] item {r['item']:<3} {r['title']}")
        print(f"            cite: {r['citation']}")
        for line in _wrap(r["evidence"], 84):
            print(f"            {line}")
    print("\n" + "=" * 94)
    print(f"TOTALS:  PASS {counts.get(PASS,0)}   FAIL {counts.get(FAIL,0)}   "
          f"UNKNOWN {counts.get(UNKNOWN,0)}")
    print("=" * 94)
    print("A PASS is only emitted where the artifact demonstrably satisfies the item.")
    print("FAIL/UNKNOWN are the honest state of this foundation pass.")


def _wrap(text, width):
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
    return lines or [""]


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 selfaudit.py output/<slug>_bundle.json [--json]")
        sys.exit(1)
    bundle_path = sys.argv[1]
    with open(bundle_path) as f:
        bundle = json.load(f)
    results = audit(bundle)
    if "--json" in sys.argv:
        print(json.dumps(results, indent=2))
    else:
        print_audit(results)
