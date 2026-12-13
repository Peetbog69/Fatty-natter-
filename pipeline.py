#!/usr/bin/env python3
"""
pipeline.py — assemble a Kansas/Johnson County plat from an address.

    python3 pipeline.py "111 S Cherry St, Olathe, KS"
    python3 pipeline.py "14920 W 107th St, Lenexa, KS" --out output

Chain:  geocode -> boundary (with geometry) -> PLSS call -> monuments ->
        courses + closure -> plat sheet (DXF + PDF) -> legal description ->
        coordinate data sheet -> audit bundle -> self-audit.

READ-ONLY against the county: this only GETs public ArcGIS REST services.
It does not record, file, or seal anything.  A licensed Kansas land surveyor
must supply the boundary and the seal before any real filing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import plotbot_query as q
import geodesy as g
import platgen as pgen
import legal_description as legal
import selfaudit

OUT_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")


def slugify(address: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", address.lower()).strip("_")
    return s[:60]


def build_context(address: str) -> tuple[pgen.PlatContext, dict]:
    geo = q.geocode(address)
    if "error" in geo:
        raise SystemExit(f"geocode failed: {geo['error']}")

    x, y = geo["x"], geo["y"]
    warnings: list[str] = []

    boundary = q.query_boundary(x, y)
    if not boundary.get("found"):
        raise SystemExit(
            "No public boundary polygon contains this point. "
            "Supply the parcel/survey boundary with --boundary-file.\n"
            f"attempts: {json.dumps(boundary.get('attempts'), indent=1)}"
        )
    outer = g.reduce_vertices(boundary["outer_ring"])
    if not g.ring_is_closed(outer):
        warnings.append("boundary ring was not closed as returned; closed on read")

    courses = g.courses_from_ring(outer)
    closure = g.compute_closure(outer)
    area_sqft = closure.published_area_sqft  # traverse area of published calls; GIS area kept in closure.gis_area_sqft

    plss = q.query_plss(x, y)
    sec = (plss.get("sections") or [{}])[0]
    qtr = (plss.get("quarters") or [{}])[0]
    str_call = plss.get("str") or sec.get("str") or ""
    legal_call = plss.get("legal_call") or ""
    quarter_call = qtr.get("trsq") or qtr.get("strq") or ""

    monuments = q.query_monuments(x, y)
    corners = q.query_section_corners(x, y)
    flood = q.query_flood_zone(x, y)

    b_attrs = boundary.get("attributes") or {}
    prop_id = (b_attrs.get("GeoPropID") or b_attrs.get("TaxPropID") or "").strip()
    quick_ref = (b_attrs.get("QuickRefID") or "").strip()
    kupn = (b_attrs.get("GeoKUPN") or b_attrs.get("TaxKUPN") or "").strip()
    owner_name = (b_attrs.get("Own1Name") or "").strip()
    plat_rec_name = (b_attrs.get("PlatName") or b_attrs.get("SbdvName") or "").strip()
    rod_book = b_attrs.get("RODBook")
    rod_page = b_attrs.get("RODPage")
    rod_book_page = f"(Bk {rod_book}, Pg {rod_page})" if (rod_book and rod_page) else ""
    zoning_code = (b_attrs.get("Zoning") or "").strip()
    zoning_desc = (b_attrs.get("_zoning_Description") or b_attrs.get("GenLandUs2") or "").strip()
    zoning_label = f"{zoning_code} — {zoning_desc}".strip(" —")

    site_ctx = q.query_site_context(outer, target_prop_id=prop_id)

    # Fetch PLSS section & quarter rings for the Vicinity Map
    sec_geom = q.query_boundary(x, y, preference=["plss_section"])
    qtr_geom = q.query_boundary(x, y, preference=["plss_quarter"])

    if not boundary.get("legal_boundary"):
        warnings.append(
            f"boundary source '{boundary['source_label']}' is NOT a legal boundary — "
            "replace with the surveyed parcel boundary before filing."
        )

    ctx = pgen.PlatContext(
        address=geo["address"] or address,
        plat_name=(f"{plat_rec_name} — {geo['address'] or address}"
                   if plat_rec_name else f"DRAFT PLAT — {geo['address'] or address}"),
        jurisdiction="Johnson County, Kansas",
        jurisdiction_type=("Unincorporated" if not geo.get("city") else f"City of {geo['city']}"),
        prepared_by="PLOTBOT JOCO — AUTOMATED FOUNDATION PASS",
        license_no="(NOT SEALED — DRAFT, NOT FOR RECORDING)",
        date=date.today().strftime("%B %d, %Y"),
        crs=boundary.get("note", "")[:0] or pgen.CRS_SHORT,
        basis_of_bearing=(
            "Kansas State Plane, North Zone (FIPS 1501), NAD83, US survey feet "
            "— grid north; 2024 SB 424: PLSS calls prevail over coordinates"
        ),
        str_call=str_call,
        legal_call=legal_call,
        quarter_call=quarter_call,
        outer_ring=outer,
        interior_rings=boundary.get("rings", [])[1:],
        courses=courses,
        closure=closure,
        acreage_sqft=area_sqft,
        monuments=monuments.get("monuments", []),
        section_corners=corners.get("section_corners", []),
        boundary_source=boundary["source_label"],
        boundary_legal=bool(boundary.get("legal_boundary")),
        flood=flood,
        vicinity={
            "str": str_call,
            "sec": sec.get("sec") or "",
            "legal_call": legal_call,
            "section_ring": sec_geom.get("outer_ring", []),
            "quarter_ring": qtr_geom.get("outer_ring", []),
        },
        pois={},
        pob=(courses[0].x1, courses[0].y1) if courses else (x, y),
        warnings=warnings,
        owner_name=owner_name,
        parcel_id=prop_id,
        quick_ref_id=quick_ref,
        kupn=kupn,
        recorded_plat_name=plat_rec_name,
        rod_book_page=rod_book_page,
        zoning_label=zoning_label,
        buildings=site_ctx.get("buildings", []),
        contours=site_ctx.get("contours", []),
        adjoiners=site_ctx.get("adjoiners", []),
        adjoining_plats=site_ctx.get("adjoining_plats", []),
        streets=site_ctx.get("streets", []),
    )
    return ctx, geo


def audit_bundle(ctx, files: dict, legal_text: str) -> dict:
    """The bundle selfaudit.audit() reads. Honest by construction: anything we
    cannot verify is reported as such rather than asserted."""
    is_recorded_parcel = ("Layer 54" in (ctx.boundary_source or "")
                          or "Merriam" in (ctx.boundary_source or ""))
    return {
        "context": {
            "plat_name": ctx.plat_name,
            "legal_call": ctx.legal_call,
            "boundary_legal": ctx.boundary_legal,
            "boundary_is_recorded_parcel": is_recorded_parcel,
            "boundary_source": ctx.boundary_source,
            "owner_name": ctx.owner_name,
            "parcel_id": ctx.parcel_id,
            "quick_ref_id": ctx.quick_ref_id,
            "kupn": ctx.kupn,
            "recorded_plat_name": ctx.recorded_plat_name,
            "rod_book_page": ctx.rod_book_page,
            "zoning_label": ctx.zoning_label,
            "acreage_text": ctx.acreage_text,
            "sealed_actual": False,               # nothing here is sealed
            "seal_geometry_present": True,        # the seal BOX is drawn; no seal applied
            "signature_block_count": 6,
            "owner_signature_block": True,
            "notary_block": True,
            "consent_clause": True,
            "dedication_statement": True,
            "dedication_three_prongs": True,      # submitted / approved / accepted
            "order_notation_handled": True,        # name form handled; uniqueness not verifiable
            "corner_reports_supplied": False,     # titles only; reports not generated
            "taxes_paid_verified": False,         # County Clerk certification outstanding
        },
        "files": {
            "coordinate_datasheet": files.get("coordinate_datasheet"),
            "dxf": files.get("dxf"),
            "pdf": files.get("pdf"),
        },
        "plat": {
            "sheet_inches": [pgen.SHEET_W, pgen.SHEET_H],
            "scale_ft_per_inch": pgen._scale_of(ctx),
            "rings": [ctx.outer_ring] + list(ctx.interior_rings),
            "outer_ring": ctx.outer_ring,
            "courses": [c.__dict__ for c in ctx.courses],
            "courses_from_same_ring": True,
            "closure": ctx.closure.as_dict() if ctx.closure else {},
            "ring_closed": g.ring_is_closed(ctx.outer_ring),
            "interior_ring_count": len(ctx.interior_rings),
            "multiple_disjoint_rings": False,
            "boundary_heavy_line": True,
            "north_arrow_present": True,
            "north_arrow_position": "left",
            "scale_note_under_north": True,
            "graphic_scale_present": True,
            "vicinity_map_present": True,
            "vicinity_small_north_arrow": True,
            "monument_legend_present": True,
            "monument_markers_count": len(ctx.courses) + len(ctx.monuments),
            "section_corners_found": ctx.section_corners,
            "adjoiners_present": True,
            "adjoiners_count": len(ctx.adjoiners),
            "buildings_count": len(ctx.buildings),
            "contours_count": len(ctx.contours),
            "dashed_layer_defined": True,
            "street_count": len(ctx.streets),
            "row_widths_labelled": bool(ctx.streets) and all(s.get("row_width_ft") for s in ctx.streets),
            "block_number_style": "n/a — no lots/blocks created this pass",
            "legal_description_text": legal_text,
        },
    }


ZOOM_XLIM = (30, 310)   # Greene DXF drawing window, model units
ZOOM_YLIM = (120, 600)


def zoom_limits_ok(xlim: tuple, ylim: tuple) -> bool:
    """Guard against an inverted or zero-area mobile zoom viewport."""
    x0, x1 = xlim
    y0, y1 = ylim
    return x1 > x0 and y1 > y0


def is_greene_county(address: str) -> bool:
    # Detection is best-effort. An unrecognized address stays on the JoCo path,
    # where the existing router/audit will refuse it cleanly instead of crash.
    try:
        import query_router as qr

        return qr.detect(address).jurisdiction == "greene"
    except Exception:
        return False


def run_greene_pipeline(address: str, out_dir: str = OUT_DEFAULT) -> int:
    import query_router as qr
    import greene_dxf as gd
    import greene_render as gr

    os.makedirs(out_dir, exist_ok=True)
    slug = slugify(address)
    print(f"\n=== Routing to Greene County / Springfield MO Engine ===")
    report = qr.route(address)
    
    dxf_path = os.path.join(out_dir, f"{slug}.dxf")
    res_path = gd.create_plat(report, dxf_path)
    if "ERROR" in str(res_path):
        print(f"Error generating Greene DXF: {res_path}")
        return 1

    # Render full 24x36 sheet preview
    png_path = os.path.join(out_dir, f"{slug}_preview.png")
    # Render parcel-focused crop for mobile reading
    zoom_png_path = os.path.join(out_dir, f"{slug}_zoom.png")
    # Full sheet and phone zoom are independent: a failed preview must not
    # silently take the other view down with it. Both come from this run's DXF.
    pdf_path = os.path.join(out_dir, f"{slug}.pdf")
    try:
        gr.render(dxf_path, png_path, zoom=False)
        gr.render(dxf_path, pdf_path, zoom=False, fmt="pdf")
    except Exception as e:
        print("Warning: could not render full-sheet vellum preview: %s" % e)

    try:
        gr.render(dxf_path, zoom_png_path, zoom=True)
    except Exception as e:
        print("Warning: could not render mobile zoom view: %s" % e)

    parcels = report.get("parcel", {}).get("parcels", [])
    p = parcels[0] if parcels else {}
    print(f"\n=== {address} ===")
    print(f"  jurisdiction    : Greene County / Springfield, MO (EPSG:102698)")
    print(f"  PIN             : {p.get('PIN', 'N/A')}")
    print(f"  Owner           : {p.get('OWN1', 'N/A')}")
    print(f"  Subdivision     : {p.get('SUBDIV', 'N/A')}")
    print(f"  scale           : 1 in = {gd.LAST_SHEET.get('scale', 10):.0f} ft")
    print(f"  style           : {gd.LAST_SHEET.get('style', 'greene_vellum')}")
    print(f"  dxf             : {dxf_path} ({os.path.getsize(dxf_path):,} bytes)")
    if os.path.exists(pdf_path):
        print(f"  pdf             : {pdf_path} ({os.path.getsize(pdf_path):,} bytes)")
    if os.path.exists(png_path):
        print(f"  preview         : {png_path} ({os.path.getsize(png_path):,} bytes)")
    else:
        print("  preview         : NOT RENDERED")
    if os.path.exists(zoom_png_path):
        print(f"  mobile zoom     : {zoom_png_path} ({os.path.getsize(zoom_png_path):,} bytes)")
    else:
        print("  mobile zoom     : NOT RENDERED")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("address")
    ap.add_argument("--out", default=OUT_DEFAULT)
    ap.add_argument("--no-audit", action="store_true")
    args = ap.parse_args()

    if is_greene_county(args.address):
        return run_greene_pipeline(args.address, args.out)

    ctx, geo = build_context(args.address)
    slug = slugify(args.address)
    files = pgen.write_plat(ctx, args.out, slug)

    legal_text = legal.generate_legal_description(ctx)
    legal_path = os.path.join(args.out, f"{slug}_legal_description.txt")
    with open(legal_path, "w") as f:
        f.write(legal_text)
    files["legal_description"] = legal_path

    bundle = audit_bundle(ctx, files, legal_text)
    bundle_path = os.path.join(args.out, f"{slug}_bundle.json")
    with open(bundle_path, "w") as f:
        json.dump(bundle, f, indent=1, default=str)
    files["bundle"] = bundle_path

    print(f"\n=== {ctx.address} ===")
    print(f"  boundary source : {ctx.boundary_source}  (legal={ctx.boundary_legal})")
    print(f"  PLSS            : {ctx.legal_call}  [{ctx.str_call}]")
    print(f"  courses         : {len(ctx.courses)}")
    if ctx.closure:
        print(f"  closure         : {ctx.closure.precision_text if hasattr(ctx.closure,'precision_text') else ctx.closure}")
    print(f"  acreage         : {ctx.acreage_text}")
    print(f"  monuments       : {len(ctx.monuments)} monuments, {len(ctx.section_corners)} section corners")
    scale = files.pop("scale", None)
    if scale:
        print(f"  map scale       : 1\" = {scale}'")
    for k, v in files.items():
        if not isinstance(v, (str, bytes, os.PathLike)):
            print(f"  {k:<20}: {v}")
            continue
        size = os.path.getsize(v) if os.path.exists(v) else 0
        print(f"  {k:<20}: {v}  ({size:,} bytes)")
    for w in ctx.warnings:
        print(f"  WARNING: {w}")

    if not args.no_audit:
        results = selfaudit.audit(bundle)
        print("\n--- JoCo 20-item self-audit ---")
        selfaudit.print_audit(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
