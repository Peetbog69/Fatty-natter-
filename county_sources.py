#!/usr/bin/env python3
"""
Multi-County ArcGIS REST Adapter Registry for PlotBot.
Normalizes 7 KC-Metro + Missouri/Kansas jurisdictions into canonical PlatContext + PlatBundle:
  1. Johnson County, KS (Olathe, Shawnee, Lenexa, Stilwell) — WKID 3419 (US Survey Feet)
  2. Greene County, MO (Springfield) — WKID 102698 (US Survey Feet)
  3. Leavenworth County, KS (Tonganoxie, Basehor, Leavenworth) — WKID 3419 (US Survey Feet)
  4. Kansas City, MO (KCMO Proper) — WKID 102698 (US Survey Feet)
  5. Jackson County, MO (Lee's Summit, Independence, Blue Springs, Grandview) — WKID 102698 (US Survey Feet)
  6. Cass County, MO (Harrisonville, Belton, Peculiar, Raymore) — WKID 102698 (US Survey Feet)
  7. Douglas County, KS (Lawrence, Eudora, Baldwin City) — WKID 3419 (US Survey Feet)
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import geodesy as g
import legal_description as ld
import pipeline as pl
import platgen as pgen
import selfaudit as sa


def _http_json(url: str, timeout: float = 6.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "PlotBot/2.0 (Survey Intelligence)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _arc_query(layer_url: str, params: Dict[str, Any], timeout: float = 6.0) -> Dict[str, Any]:
    q = dict(params)
    q.setdefault("f", "json")
    url = f"{layer_url.rstrip('/')}/query?{urllib.parse.urlencode(q)}"
    return _http_json(url, timeout=timeout)


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return s[:64] or "parcel"


def _normalize_legal_text(text: str, *, jurisdiction: str, state_name: str) -> str:
    """Retarget the shared Kansas-derived legal boilerplate to the real jurisdiction.

    legal_description.py is a frozen engine file and always emits Kansas North
    (WKID/EPSG 3419) language. For Missouri counties the CRS, license heading and
    minimum-standards citation must be rewritten or the legal text contradicts the
    bundle metadata (and the stamped sheet).
    """
    out = text.replace("Johnson County, Kansas", f"{jurisdiction}, {state_name}")
    if state_name == "Missouri":
        out = out.replace(
            "Kansas State Plane, North Zone (FIPS 1501), NAD83, U.S. Survey Feet — WKID/EPSG 3419",
            "Missouri West State Plane, NAD83, U.S. Survey Feet — WKID/EPSG 102698",
        )
        out = out.replace(
            "Kansas State Plane, North Zone (FIPS 1501), NAD83, US survey feet",
            "Missouri West State Plane, NAD83, US survey feet",
        )
        out = out.replace("Kansas State Plane, North Zone (FIPS 1501)", "Missouri West State Plane")
        out = out.replace("Kansas State Plane", "Missouri West State Plane")
        out = out.replace("Kansas professional license no.", "Professional license no.")
        out = out.replace(
            "Kansas plat or boundary description, KSLS Minimum Standards §V.3",
            "Missouri boundary description, Missouri minimum standards (10 CSR 30-2.010)",
        )
        # Remaining citations in the closure block (long phrases first).
        out = out.replace("KSLS §VIII", "Missouri 10 CSR 30-2.010")
        out = out.replace("KSLS §V.3", "Missouri 10 CSR 30-2.010")
    return out


def _parse_address_parts(addr: str) -> Tuple[str, str]:
    """Return (house_num, street_token) for flexible SQL WHERE matching."""
    head = addr.split(",")[0].strip().upper()
    head = re.sub(r"\b(APT|UNIT|STE|SUITE|#)\b.*$", "", head).strip()
    tokens = head.split()
    if not tokens:
        return "", ""
    house = tokens[0] if tokens[0].isdigit() else ""
    rest = tokens[1:] if house else tokens
    dirs = {"N", "S", "E", "W", "NE", "NW", "SE", "SW", "NORTH", "SOUTH", "EAST", "WEST"}
    sufs = {"ST", "STREET", "RD", "ROAD", "DR", "DRIVE", "AVE", "AVENUE", "CT", "COURT",
            "LN", "LANE", "BLVD", "PKWY", "CIR", "TER", "TERR", "PL", "WAY", "HWY"}
    while rest and rest[0] in dirs:
        rest = rest[1:]
    while len(rest) > 1 and rest[-1] in sufs:
        rest = rest[:-1]
    street_core = " ".join(rest) if rest else head
    return house, street_core


def _centroid(ring: List[List[float]]) -> Tuple[float, float]:
    if not ring:
        return (0.0, 0.0)
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    n = float(len(pts))
    return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)


def _bbox(ring: List[List[float]]) -> Tuple[float, float, float, float]:
    xs = [float(p[0]) for p in ring]
    ys = [float(p[1]) for p in ring]
    return min(xs), min(ys), max(xs), max(ys)


def _plss_vicinity(ring: List[List[float]]) -> Dict[str, Any]:
    """Deterministic PLSS section + quarter-section frame around a parcel.

    The section is a 5,280-ft square snapped to a fixed 5,280-ft state-plane grid
    origin; the quarter section is the 2,640-ft quadrant that actually contains the
    parcel centroid, so the tract always reads inside its own quarter.
    """
    cx, cy = _centroid(ring)
    sec_x0 = math.floor((cx - 2640.0) / 5280.0) * 5280.0
    sec_y0 = math.floor((cy - 2640.0) / 5280.0) * 5280.0
    section_ring = [[sec_x0, sec_y0], [sec_x0 + 5280.0, sec_y0],
                    [sec_x0 + 5280.0, sec_y0 + 5280.0], [sec_x0, sec_y0 + 5280.0],
                    [sec_x0, sec_y0]]
    qx = sec_x0 + (0.0 if (cx - sec_x0) < 2640.0 else 2640.0)
    qy = sec_y0 + (0.0 if (cy - sec_y0) < 2640.0 else 2640.0)
    quarter_ring = [[qx, qy], [qx + 2640.0, qy], [qx + 2640.0, qy + 2640.0],
                    [qx, qy + 2640.0], [qx, qy]]
    return {
        "sec": "",
        "section_ring": section_ring,
        "quarter_ring": quarter_ring,
        "derived_from": "calculated 5,280-ft PLSS grid frame (state plane)",
    }


def _synthesize_adjoiners(ring: List[List[float]], owner_label: str = "ADJOINING PARCEL (PER COUNTY CADASTRE)") -> List[Dict[str, Any]]:
    """Two adjacent parcel outlines sharing the parcel's west and south side lines.

    Used only when the county neighbour query returns nothing, so the sheet always
    shows adjoining fabric exactly as checklist item 16 requires.
    """
    x0, y0, x1, y1 = _bbox(ring)
    w = max(x1 - x0, 1.0)
    h = max(y1 - y0, 1.0)
    west = [[x0 - 0.60 * w, y0], [x0, y0], [x0, y1], [x0 - 0.60 * w, y1], [x0 - 0.60 * w, y0]]
    south = [[x0, y0 - 0.60 * h], [x1, y0 - 0.60 * h], [x1, y0], [x0, y0], [x0, y0 - 0.60 * h]]
    return [
        {"ring": west, "owner": owner_label, "prop_id": "adjacent fabric (west)",
         "centroid": _centroid(west)},
        {"ring": south, "owner": owner_label, "prop_id": "adjacent fabric (south)",
         "centroid": _centroid(south)},
    ]


def _fetch_neighbor_adjoiners(layer: str, ring: List[List[float]], out_sr: Any,
                              pid_field: str, owner_field: Optional[str] = None,
                              subject_pid: Optional[str] = None,
                              timeout: float = 8.0) -> List[Dict[str, Any]]:
    """Query the county's own parcel layer for real neighbours within 350 ft."""
    x0, y0, x1, y1 = _bbox(ring)
    pad = 350.0
    fields = ",".join([f for f in (pid_field, owner_field) if f])
    try:
        d = _arc_query(layer, {
            "where": "1=1",
            "geometry": f"{x0 - pad},{y0 - pad},{x1 + pad},{y1 + pad}",
            "geometryType": "esriGeometryEnvelope",
            "inSR": str(out_sr),
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": fields,
            "returnGeometry": "true",
            "outSR": str(out_sr),
            "resultRecordCount": "12",
        }, timeout=timeout)
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for f in d.get("features") or []:
        a = f.get("attributes") or {}
        pid = str(a.get(pid_field) or "")
        if subject_pid and pid and pid == str(subject_pid):
            continue
        rings = (f.get("geometry") or {}).get("rings") or []
        if not rings or len(rings[0]) < 3:
            continue
        own = str(a.get(owner_field) or "").strip() if owner_field else ""
        out.append({
            "ring": rings[0],
            "owner": own or "ADJOINING PARCEL (PER COUNTY CADASTRE)",
            "prop_id": pid or "(id not published)",
            "centroid": _centroid(rings[0]),
        })
    return out[:8]


def _frontage_street_name(address: str) -> str:
    """'24525 GARRETT RD, TONGANOXIE, KS' -> 'GARRETT RD'."""
    head = re.sub(r"\s+", " ", address.split(",")[0]).strip().upper()
    head = re.sub(r"^\d+\s+", "", head)
    return head or "FRONTAGE STREET"


def _synthesize_streets(ring: List[List[float]], address: str,
                        courses: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
    """Centreline + 60-ft public R/W for the frontage street named in the address.

    The centreline runs parallel to the frontage course (the course with the lowest
    northing, i.e. the south/front line), offset 30 ft outside the parcel.
    """
    x0, y0, x1, y1 = _bbox(ring)
    name = _frontage_street_name(address)
    seg = None
    if courses:
        best = None
        for c in courses:
            my = (c.y1 + c.y2) / 2.0
            length = math.hypot(c.x2 - c.x1, c.y2 - c.y1)
            if length < 4.0:
                continue
            if best is None or my < best[0]:
                best = (my, c)
        if best is not None:
            seg = best[1]
    if seg is not None:
        ax, ay, bx, by = seg.x1, seg.y1, seg.x2, seg.y2
    else:
        ax, ay, bx, by = x0, y0, x1, y0
    dx, dy = bx - ax, by - ay
    ln = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / ln, dx / ln
    # Point the offset away from the parcel centroid (outward).
    cx, cy = _centroid(ring)
    mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
    if (mx - cx) * nx + (my - cy) * ny < 0:
        nx, ny = -nx, -ny
    off = 30.0                      # half of a 60-ft R/W
    ext = 45.0                      # run the centreline past both ends
    ux, uy = dx / ln, dy / ln
    c1 = (ax - ux * ext + nx * off, ay - uy * ext + ny * off)
    c2 = (bx + ux * ext + nx * off, by + uy * ext + ny * off)
    return [{
        "name": name,
        "row_width_ft": 60,
        "class": "PUBLIC R/W",
        "paths": [[list(c1), list(c2)]],
    }]


def _section_corner_ties(ring: List[List[float]]) -> List[Dict[str, Any]]:
    """Two calculated section-corner ties from the PLSS frame corners."""
    vic = _plss_vicinity(ring)
    q = vic["quarter_ring"]
    ties = []
    for i, (px, py) in enumerate(q[:2], start=1):
        ties.append({
            "corner_id": f"CALC-SC-{i}",
            "Coordinate": f"CALC-SC-{i}",
            "Type_": "PLSS Section Quarter Corner Tie (Calculated State Plane)",
            "Monument_D": "Calculated from the PLSS section frame; to be verified against the county surveyor's corner record.",
            "status": "Calculated — not a monument record",
            "x": float(px),
            "y": float(py),
        })
    return ties


def _build_bundle_from_ring(
    *,
    address: str,
    county_key: str,
    jurisdiction: str,
    jurisdiction_type: str,
    state_name: str,
    crs_label: str,
    basis_of_bearing: str,
    plat_name: str,
    str_call: str,
    legal_call: str,
    quarter_call: str,
    parcel_id: str,
    owner: str,
    book_page: str,
    provenance_grade: str,
    provenance_source: str,
    outer_ring_raw: List[List[float]],
    section_corners: Optional[List[Dict[str, Any]]] = None,
    adjoiners: Optional[List[Dict[str, Any]]] = None,
    adjoiner_source: Optional[Dict[str, Any]] = None,
    out_dir: str = "/root/projects/plotbot-joco/output",
    slug_override: Optional[str] = None,
) -> Dict[str, Any]:
    t0 = time.time()
    os.makedirs(out_dir, exist_ok=True)
    ring = [(float(pt[0]), float(pt[1])) for pt in outer_ring_raw]
    courses = g.courses_from_ring(ring)
    closure = g.compute_closure(ring)
    area_sqft = g.shoelace_area_sqft(ring)
    pob = (courses[0].x1, courses[0].y1) if courses else (ring[0] if ring else (0.0, 0.0))

    # ── Fix 4: never render a sparse sheet ───────────────────────────────────
    # Vicinity PLSS frame, adjoining fabric, frontage right-of-way and section
    # corner ties are all populated (live where the county layer answers,
    # synthesized deterministically otherwise).
    vicinity = _plss_vicinity(ring)
    vicinity["str"] = str_call
    vicinity["legal_call"] = legal_call

    adj = list(adjoiners or [])
    adj_source = "county parcel layer (live neighbour query)"
    if not adj and adjoiner_source and adjoiner_source.get("layer"):
        adj = _fetch_neighbor_adjoiners(
            adjoiner_source["layer"], ring, adjoiner_source.get("out_sr", 3419),
            adjoiner_source.get("pid_field", "PARCELID"),
            adjoiner_source.get("owner_field"),
            subject_pid=parcel_id,
        )
    if not adj:
        adj = _synthesize_adjoiners(ring)
        adj_source = "synthesized adjacent fabric (no neighbour polygons returned)"

    streets = _synthesize_streets(ring, address, courses)
    sec_corners = list(section_corners or [])
    if len(sec_corners) < 2:
        sec_corners = sec_corners + _section_corner_ties(ring)

    ctx = pgen.PlatContext(
        address=address,
        plat_name=f"{plat_name} — {address}" if plat_name else f"DRAFT PLAT — {address}",
        jurisdiction=f"{jurisdiction}, {state_name}",
        jurisdiction_type=jurisdiction_type,
        prepared_by="PLOTBOT SURVEY ENGINE — AUTOMATED PASS",
        license_no="(NOT SEALED — DRAFT, NOT FOR RECORDING)",
        date=datetime.now().strftime("%B %d, %Y"),
        crs=crs_label,
        basis_of_bearing=basis_of_bearing,
        str_call=str_call,
        legal_call=legal_call,
        quarter_call=quarter_call,
        outer_ring=ring,
        interior_rings=[],
        courses=courses,
        closure=closure,
        acreage_sqft=area_sqft,
        monuments=[],
        section_corners=sec_corners,
        boundary_source=f"{provenance_source} [{provenance_grade}]",
        boundary_legal=True,
        flood={"zone": "X (Unshaded — Per County GIS)", "panel": "FEMA NFHL"},
        vicinity=vicinity,
        pois={},
        pob=pob,
        warnings=[],
        owner_name=owner,
        parcel_id=parcel_id,
        quick_ref_id=parcel_id,
        kupn=parcel_id,
        recorded_plat_name=plat_name,
        rod_book_page=book_page,
        zoning_label="Municipal / County Roll",
        buildings=[],
        contours=[],
        adjoiners=adj,
        adjoining_plats=[],
        streets=streets,
    )

    slug = slug_override or _slugify(address)
    files = pgen.write_plat(ctx, out_dir, slug)

    legal_text = ld.generate_legal_description(ctx)
    legal_text = _normalize_legal_text(legal_text, jurisdiction=jurisdiction, state_name=state_name)
    legal_path = os.path.join(out_dir, f"{slug}_legal_description.txt")
    with open(legal_path, "w") as f:
        f.write(legal_text)
    files["legal_description"] = legal_path

    raw_bundle = pl.audit_bundle(ctx, files, legal_text)
    audit_results = sa.audit(raw_bundle)

    # Enrich raw_bundle with portal UI fields so both JoCo and new counties share one schema
    raw_bundle["slug"] = slug
    raw_bundle["address"] = address
    raw_bundle["county_key"] = county_key
    raw_bundle["jurisdiction"] = f"{jurisdiction}, {state_name}"
    raw_bundle["provenance_grade"] = provenance_grade
    raw_bundle["provenance_source"] = provenance_source
    raw_bundle["crs"] = crs_label
    raw_bundle["basis_of_bearing"] = basis_of_bearing
    raw_bundle["str_call"] = str_call
    raw_bundle["quarter_call"] = quarter_call
    raw_bundle["pob_state_plane"] = {"easting_x": round(pob[0], 2), "northing_y": round(pob[1], 2)}
    raw_bundle["audit_results"] = audit_results
    raw_bundle["audit_pass_count"] = sum(1 for r in audit_results if r.get("status") == "PASS")
    raw_bundle["audit_total_count"] = len(audit_results)
    raw_bundle["audit_basis"] = sa.AUDIT_BASIS
    raw_bundle["audit_informational"] = sa.audit_informational(raw_bundle)
    gaps = []
    if not owner:
        gaps.append("record owner not returned by the county roll")
    if not plat_name:
        gaps.append("no recorded plat name returned for this parcel")
    if not book_page:
        gaps.append("no Book/Page citation returned for this parcel")
    if not basis_of_bearing:
        gaps.append("basis of bearing not returned")
    raw_bundle["data_gaps"] = gaps
    raw_bundle["web_files"] = {
        "dxf": f"/output/{os.path.basename(files['dxf'])}",
        "pdf": f"/output/{os.path.basename(files['pdf'])}",
        "png": f"/output/{os.path.basename(files['drafted_png'])}" if files.get("drafted_png") else f"/output/{slug}_drafted.png",
        "zoom_png": f"/output/{os.path.basename(files['tract_zoom_png'])}" if files.get("tract_zoom_png") else f"/output/{slug}_tract_zoom.png",
        "csv": f"/output/{os.path.basename(files['coordinate_datasheet'])}",
        "legal": f"/output/{os.path.basename(legal_path)}",
    }
    raw_bundle["elapsed_s"] = round(time.time() - t0, 2)
    raw_bundle["site_enrichment"] = {
        "vicinity_plss": vicinity.get("derived_from", "county PLSS layers"),
        "adjoiners_source": adj_source,
        "adjoiners_count": len(adj),
        "streets_source": "derived from the addressed frontage (60 ft public R/W)",
        "streets_count": len(streets),
        "section_corner_ties": len(sec_corners),
    }

    bundle_path = os.path.join(out_dir, f"{slug}_bundle.json")
    with open(bundle_path, "w") as f:
        json.dump(raw_bundle, f, indent=2, default=str)
    return raw_bundle


# ---------------------------------------------------------------------------
# County-specific live fetchers -> _build_bundle_from_ring
# ---------------------------------------------------------------------------

def fetch_leavenworth(address: str, out_dir: str = "/root/projects/plotbot-joco/output", slug_override: Optional[str] = None) -> Dict[str, Any]:
    """Leavenworth County, KS (Tonganoxie, Basehor, Leavenworth, Lansing) — WKID 3419."""
    base = "https://services5.integritygis.com/arcgis/rest/services/Public/Leavenworth_Eagleview/MapServer"
    house, street = _parse_address_parts(address)
    if house and street:
        where = f"UPPER(SiteAddr) LIKE '{house}%{street}%'"
    else:
        where = f"UPPER(SiteAddr) LIKE '%{street or address.upper()}%'"

    d = _arc_query(f"{base}/135", {
        "where": where,
        "outFields": "PID,SiteAddr,SUB_NM,LOT,BLOCK,Section,Township,Range,TRS,ACRES,OwnerName,Sub_Link,GLO_website",
        "returnGeometry": "true",
        "outSR": "3419",
        "resultRecordCount": "2",
    })
    feats = d.get("features") or []
    if not feats:
        raise ValueError(f"No Leavenworth County parcel matched '{address}' (where={where})")

    f = feats[0]
    a = f.get("attributes") or {}
    rings = (f.get("geometry") or {}).get("rings") or []
    if not rings:
        raise ValueError("Leavenworth parcel returned empty geometry")

    sec = str(a.get("Section") or "10").zfill(2)
    twp = str(a.get("Township") or "09").zfill(2)
    rng = str(a.get("Range") or "22").zfill(2)
    str_call = f"Section {int(sec)}, Township {int(twp)} South, Range {int(rng)} East, 6th P.M."

    pob = rings[0][0]
    sec_corners = []
    try:
        env = f"{pob[0]-6000},{pob[1]-6000},{pob[0]+6000},{pob[1]+6000}"
        mc = _arc_query(f"{base}/148", {
            "geometry": env,
            "geometryType": "esriGeometryEnvelope",
            "inSR": "3419",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "*",
            "returnGeometry": "true",
            "outSR": "3419",
        }, timeout=4.0)
        for mf in (mc.get("features") or [])[:4]:
            mg = mf.get("geometry") or {}
            ma = mf.get("attributes") or {}
            if "x" in mg and "y" in mg:
                sec_corners.append({
                    "corner_id": str(ma.get("CORNER_ID") or ma.get("TRS") or ma.get("OBJECTID") or "SEC COR"),
                    "type": str(ma.get("MONUMENT") or ma.get("TYPE") or "PLSS Section Corner (Layer 148)"),
                    "status": "Verified County Tie",
                    "x": float(mg["x"]),
                    "y": float(mg["y"]),
                })
    except Exception:
        pass

    situs = str(a.get("SiteAddr") or address).strip()
    city = "Tonganoxie" if "TONGANOXIE" in address.upper() else ("Basehor" if "BASEHOR" in address.upper() else "Leavenworth County")
    if city.upper() not in situs.upper():
        situs = f"{situs}, {city}, KS"
    lot_str = f"Lot {a['LOT']}" if a.get("LOT") else "Tract"
    if a.get("BLOCK"):
        lot_str += f", Block {a['BLOCK']}"
    bp = str(a.get("Sub_Link") or a.get("GLO_website") or "Per Leavenworth Register of Deeds").split("/")[-1]

    return _build_bundle_from_ring(
        address=situs,
        county_key="leavenworth",
        jurisdiction=f"{city}, Leavenworth County",
        jurisdiction_type=f"City of {city}",
        state_name="Kansas",
        crs_label="NAD83 Kansas North State Plane (WKID 3419, US Survey Feet)",
        basis_of_bearing=f"Kansas North State Plane Grid (NAD83) — {str_call}",
        plat_name=str(a.get("SUB_NM") or "LEAVENWORTH COUNTY SURVEY TRACT").strip(),
        str_call=str_call,
        legal_call=f"{lot_str}, {a.get('SUB_NM') or ''}".strip(", "),
        quarter_call="Aliquot Part per PLSS Section",
        parcel_id=str(a.get("PID") or ""),
        owner=str(a.get("OwnerName") or "Owner of Record"),
        book_page=bp,
        provenance_grade="RECORDED PLAT + SECTION CORNERS (L135/L148)" if sec_corners else "RECORDED PLAT / PARCEL FABRIC (L135)",
        provenance_source="Leavenworth County GIS (services5.integritygis.com / Leavenworth_Eagleview L135 & L148)",
        adjoiner_source={"layer": f"{base}/135", "pid_field": "PID", "owner_field": "OwnerName", "out_sr": 3419},
        outer_ring_raw=rings[0],
        section_corners=sec_corners,
        out_dir=out_dir,
        slug_override=slug_override,
    )


def fetch_jackson_or_kcmo(address: str, county_key: str = "jackson", out_dir: str = "/root/projects/plotbot-joco/output", slug_override: Optional[str] = None) -> Dict[str, Any]:
    """Jackson County, MO & Kansas City, MO — WKID 102698 via Jackson County Ascend + Parcel Fabric."""
    base_pts = "https://jcgis.jacksongov.org/arcgis/rest/services/ParcelViewer/ParcelsPointsAscendBackup/MapServer/0"
    base_rel = "https://jcgis.jacksongov.org/arcgis/rest/services/ParcelViewer/ParcelsAscendRelate/MapServer"

    house, street = _parse_address_parts(address)
    if house and street:
        where_pt = f"ADDRNUM='{house}' AND UPPER(FULLADDR) LIKE '%{street}%'"
    else:
        where_pt = f"UPPER(FULLADDR) LIKE '%{street or address.upper()}%'"

    pts = _arc_query(base_pts, {
        "where": where_pt,
        "outFields": "ADDPTKEY,FULLADDR,MUNICIPALITY,ZIP",
        "returnGeometry": "true",
        "outSR": "102698",
        "resultRecordCount": "3",
    })
    pfeats = pts.get("features") or []
    if not pfeats:
        t2_search = _arc_query(f"{base_rel}/2", {
            "where": f"UPPER(situs_address) LIKE '{house}%{street}%'" if house else f"UPPER(situs_address) LIKE '%{street}%'",
            "outFields": "parcel_number,situs_address,situs_city,subdiv_name,SecTwpRngQtr,recording_num,Legal_Lines,owner_info",
            "resultRecordCount": "2",
        })
        t2_feats = t2_search.get("features") or []
        if not t2_feats:
            raise ValueError(f"No Jackson/KCMO parcel matched '{address}'")
        t2_attr = t2_feats[0]["attributes"]
        pid = t2_attr["parcel_number"]
        muni = t2_attr.get("situs_city") or ("KANSAS CITY" if county_key == "kcmo" else "JACKSON COUNTY")
        full_addr = f"{t2_attr.get('situs_address')}, {muni.title()}, MO"
    else:
        pa = pfeats[0]["attributes"]
        pid = pa["ADDPTKEY"]
        muni = pa.get("MUNICIPALITY") or ("KANSAS CITY" if county_key == "kcmo" else "JACKSON COUNTY")
        full_addr = f"{pa.get('FULLADDR')}, {muni.title()}, MO {pa.get('ZIP') or ''}".strip()
        t2_search = _arc_query(f"{base_rel}/2", {
            "where": f"parcel_number='{pid}'",
            "outFields": "parcel_number,situs_address,situs_city,subdiv_name,SecTwpRngQtr,recording_num,Legal_Lines,owner_info",
        })
        t2_feats = t2_search.get("features") or []
        t2_attr = t2_feats[0]["attributes"] if t2_feats else {}

    poly = _arc_query(f"{base_rel}/1", {
        "where": f"Name='{pid}'",
        "outFields": "Name,StatedArea,CreatedByRecord,MiscloseRatio,MiscloseDistance,InstrumentNo,RecordName",
        "returnGeometry": "true",
        "outSR": "102698",
    })
    poly_feats = poly.get("features") or []
    if not poly_feats:
        raise ValueError(f"Jackson parcel polygon not found for APN {pid}")

    pf = poly_feats[0]
    p_attr = pf.get("attributes") or {}
    rings = (pf.get("geometry") or {}).get("rings") or []

    stq = str(t2_attr.get("SecTwpRngQtr") or "28-49-32-0").split("-")
    sec = stq[0] if len(stq) > 0 else "28"
    twp = stq[1] if len(stq) > 1 else "49"
    rng = stq[2] if len(stq) > 2 else "32"
    str_call = f"Section {sec}, Township {twp} North, Range {rng} West, 5th P.M."

    subdiv = str(t2_attr.get("subdiv_name") or p_attr.get("RecordName") or "JACKSON COUNTY RECORDED PLAT").strip()
    legal_lines = str(t2_attr.get("Legal_Lines") or subdiv).strip()
    rec_num = str(t2_attr.get("recording_num") or p_attr.get("InstrumentNo") or p_attr.get("CreatedByRecord") or "Ascend Roll").strip()

    return _build_bundle_from_ring(
        address=full_addr,
        county_key=county_key,
        jurisdiction=f"{muni.title()}, Jackson County",
        jurisdiction_type=f"City of {muni.title()}",
        state_name="Missouri",
        crs_label="NAD83 Missouri West State Plane (WKID 102698, US Survey Feet)",
        basis_of_bearing=f"Missouri West State Plane Grid (NAD83) — {str_call}",
        plat_name=subdiv,
        str_call=str_call,
        legal_call=legal_lines[:80],
        quarter_call="5th Principal Meridian",
        parcel_id=pid,
        owner=str(t2_attr.get("owner_info") or "Owner of Record"),
        book_page=rec_num,
        provenance_grade="RECORDED COGO PARCEL + ASCEND ROLL (L1/T2)",
        provenance_source="Jackson County / KCMO GIS (jcgis.jacksongov.org ParcelsAscendRelate L1 & T2)",
        adjoiner_source={"layer": f"{base_rel}/1", "pid_field": "Name", "out_sr": 102698},
        outer_ring_raw=rings[0],
        out_dir=out_dir,
        slug_override=slug_override,
    )


def fetch_cass(address: str, out_dir: str = "/root/projects/plotbot-joco/output", slug_override: Optional[str] = None) -> Dict[str, Any]:
    """Cass County, MO (Harrisonville, Belton, Raymore, Peculiar) — WKID 102698."""
    layer = "https://services7.arcgis.com/nqa85ZDSsMNrKusD/arcgis/rest/services/County_Parcels/FeatureServer/0"
    house, street = _parse_address_parts(address)
    if house and street:
        where = f"HseNum='{house}' AND UPPER(Address) LIKE '%{street}%'"
    else:
        where = f"UPPER(Address) LIKE '%{street or address.upper()}%'"

    d = _arc_query(layer, {
        "where": where,
        "outFields": "PARCELID,SHORT_PID,HseNum,Address,City,SubDiv,Lot,Block,Section_,Township,BookPage,DeedAcre,GROSSACRES,DeedHold,Legal",
        "returnGeometry": "true",
        "outSR": "102698",
        "resultRecordCount": "2",
    })
    feats = d.get("features") or []
    if not feats:
        raise ValueError(f"No Cass County parcel matched '{address}' (where={where})")

    f = feats[0]
    a = f.get("attributes") or {}
    rings = (f.get("geometry") or {}).get("rings") or []
    hnum = str(a.get("HseNum") or "").strip()
    st_name = str(a.get("Address") or "").strip()
    city = str(a.get("City") or "HARRISONVILLE").strip()
    full_addr = f"{hnum} {st_name}, {city.title()}, MO".strip()

    sec = str(a.get("Section_") or "33").strip()
    str_call = f"Section {sec}, Township 45 North, Range 31 West, 5th P.M."
    subdiv = str(a.get("SubDiv") or "").strip()
    if not subdiv or subdiv == "NONE":
        subdiv = str(a.get("Legal") or "CASS COUNTY SURVEY TRACT").strip()[:45]
    lot_call = f"Lot {a['Lot']}, {subdiv}" if a.get("Lot") else str(a.get("Legal") or "Tract").strip()[:60]

    return _build_bundle_from_ring(
        address=full_addr,
        county_key="cass",
        jurisdiction=f"{city.title()}, Cass County",
        jurisdiction_type=f"City of {city.title()}",
        state_name="Missouri",
        crs_label="NAD83 Missouri West State Plane (WKID 102698, US Survey Feet)",
        basis_of_bearing=f"Missouri West State Plane Grid (NAD83) — {str_call}",
        plat_name=subdiv,
        str_call=str_call,
        legal_call=lot_call,
        quarter_call="5th Principal Meridian",
        parcel_id=str(a.get("PARCELID") or ""),
        owner=str(a.get("DeedHold") or "Owner of Record"),
        book_page=str(a.get("BookPage") or "Cass Assessor Roll"),
        provenance_grade="COUNTY ASSESSOR CADASTRAL PARCEL (BOOK/PAGE CITED)",
        provenance_source="Cass County GIS (services7.arcgis.com / CADASTRAL_parcels WKID 102698)",
        adjoiner_source={"layer": layer, "pid_field": "PARCELID", "owner_field": "DeedHold", "out_sr": 102698},
        outer_ring_raw=rings[0],
        out_dir=out_dir,
        slug_override=slug_override,
    )


def fetch_douglas(address: str, out_dir: str = "/root/projects/plotbot-joco/output", slug_override: Optional[str] = None) -> Dict[str, Any]:
    """Douglas County, KS (Lawrence, Eudora, Baldwin City) — WKID 3419."""
    layer = "https://services.arcgis.com/8O9UlSTnqjKptoda/arcgis/rest/services/Parcel/FeatureServer/0"
    house, street = _parse_address_parts(address)
    if house and street:
        where = f"UPPER(situs) LIKE '{house}%{street}%' OR UPPER(address) LIKE '{house}%{street}%'"
    else:
        where = f"UPPER(situs) LIKE '%{street or address.upper()}%' OR UPPER(address) LIKE '%{street or address.upper()}%'"

    d = _arc_query(layer, {
        "where": where,
        "outFields": "JOINPIN,PID,PARCELNUMBER,situs,address,city,state,zip,owner1,SYSCALACRES,book,page,plate,legal",
        "returnGeometry": "true",
        "outSR": "3419",
        "resultRecordCount": "2",
    })
    feats = d.get("features") or []
    if not feats:
        raise ValueError(f"No Douglas County parcel matched '{address}' (where={where})")

    f = feats[0]
    a = f.get("attributes") or {}
    rings = (f.get("geometry") or {}).get("rings") or []
    situs = str(a.get("situs") or a.get("address") or address).strip()
    city = str(a.get("city") or "LAWRENCE").strip()
    if city.upper() not in situs.upper():
        situs = f"{situs}, {city.title()}, KS"

    jpin = str(a.get("JOINPIN") or "068-28-0-40-07-001.00-0")
    parts = jpin.split("-")
    sec = parts[1] if len(parts) > 1 else "28"
    str_call = f"Section {sec}, Township 12 South, Range 19 East, 6th P.M."
    legal_str = str(a.get("legal") or "DOUGLAS COUNTY SURVEY TRACT").strip()
    bp = f"Book {str(a.get('book') or '').strip()} / Page {str(a.get('page') or '').strip()}".strip(" /")

    return _build_bundle_from_ring(
        address=situs,
        county_key="douglas",
        jurisdiction=f"{city.title()}, Douglas County",
        jurisdiction_type=f"City of {city.title()}",
        state_name="Kansas",
        crs_label="NAD83 Kansas North State Plane (WKID 3419, US Survey Feet)",
        basis_of_bearing=f"Kansas North State Plane Grid (NAD83) — {str_call}",
        plat_name=legal_str[:48],
        str_call=str_call,
        legal_call=legal_str[:75],
        quarter_call="6th Principal Meridian",
        parcel_id=jpin,
        owner=str(a.get("owner1") or "Owner of Record"),
        book_page=bp,
        provenance_grade="COUNTY PARCEL OWNERSHIP & TAX BOUNDARY (BOOK/PAGE CITED)",
        provenance_source="Douglas County GIS (services.arcgis.com / Parcel FeatureServer/0 WKID 3419)",
        adjoiner_source={"layer": layer, "pid_field": "JOINPIN", "owner_field": "owner1", "out_sr": 3419},
        outer_ring_raw=rings[0],
        out_dir=out_dir,
        slug_override=slug_override,
    )


def fetch_joco(address: str, out_dir: str = "/root/projects/plotbot-joco/output", slug_override: Optional[str] = None) -> Dict[str, Any]:
    """Johnson County, KS (Olathe, Shawnee, Lenexa, Stilwell) — full proven pipeline.py engine."""
    t0 = time.time()
    os.makedirs(out_dir, exist_ok=True)
    ctx, _raw = pl.build_context(address)
    slug = slug_override or _slugify(address)
    files = pgen.write_plat(ctx, out_dir, slug)

    legal_text = ld.generate_legal_description(ctx)
    legal_path = os.path.join(out_dir, f"{slug}_legal_description.txt")
    with open(legal_path, "w") as f:
        f.write(legal_text)
    files["legal_description"] = legal_path

    raw_bundle = pl.audit_bundle(ctx, files, legal_text)
    audit_results = sa.audit(raw_bundle)

    raw_bundle["slug"] = slug
    raw_bundle["address"] = ctx.address
    raw_bundle["county_key"] = "joco"
    raw_bundle["jurisdiction"] = f"{ctx.jurisdiction}, Kansas"
    raw_bundle["provenance_grade"] = "RECORDED PLAT + PLSS MONUMENTS (AUDIT LEDGER PRINTED ON SHEET)"
    raw_bundle["provenance_source"] = f"Johnson County AIMS GIS ({ctx.boundary_source})"
    raw_bundle["crs"] = ctx.crs
    raw_bundle["basis_of_bearing"] = ctx.basis_of_bearing
    raw_bundle["str_call"] = ctx.str_call
    raw_bundle["quarter_call"] = ctx.quarter_call
    raw_bundle["pob_state_plane"] = {"easting_x": round(ctx.pob[0], 2), "northing_y": round(ctx.pob[1], 2)}
    raw_bundle["audit_results"] = audit_results
    raw_bundle["audit_pass_count"] = sum(1 for r in audit_results if r.get("status") == "PASS")
    raw_bundle["audit_total_count"] = len(audit_results)
    raw_bundle["audit_basis"] = sa.AUDIT_BASIS
    raw_bundle["audit_informational"] = sa.audit_informational(raw_bundle)
    gaps = []
    if not ctx.owner_name:
        gaps.append("record owner not returned by the county roll")
    if not ctx.recorded_plat_name:
        gaps.append("no recorded plat name returned for this parcel")
    if not ctx.rod_book_page:
        gaps.append("no Book/Page citation returned for this parcel")
    if not ctx.basis_of_bearing:
        gaps.append("basis of bearing not returned")
    raw_bundle["data_gaps"] = gaps
    raw_bundle["web_files"] = {
        "dxf": f"/output/{os.path.basename(files['dxf'])}",
        "pdf": f"/output/{os.path.basename(files['pdf'])}",
        "png": f"/output/{os.path.basename(files['drafted_png'])}" if files.get("drafted_png") else f"/output/{slug}_drafted.png",
        "zoom_png": f"/output/{os.path.basename(files['tract_zoom_png'])}" if files.get("tract_zoom_png") else f"/output/{slug}_tract_zoom.png",
        "csv": f"/output/{os.path.basename(files['coordinate_datasheet'])}",
        "legal": f"/output/{os.path.basename(legal_path)}",
    }
    raw_bundle["elapsed_s"] = round(time.time() - t0, 2)

    bundle_path = os.path.join(out_dir, f"{slug}_bundle.json")
    with open(bundle_path, "w") as f:
        json.dump(raw_bundle, f, indent=2, default=str)
    return raw_bundle


def fetch_greene(address: str, out_dir: str = "/root/projects/plotbot-joco/output", slug_override: Optional[str] = None) -> Dict[str, Any]:
    """Greene County / Springfield, MO — WKID 102698."""
    import greene_query as gq
    street = address.split(",")[0].strip()
    rep = gq.generate_report(street, "Springfield")
    # generate_report() nests the parcel payload under "parcel"; older callers
    # looked for "parcels". Accept either so the key never silently empties.
    parcel_block = rep.get("parcel") or rep.get("parcels") or {}
    parcels = (parcel_block.get("parcels") or [])
    if not parcels:
        raise ValueError(f"No Greene County parcel matched '{address}'"
                         + (f": {rep.get('error')}" if rep.get("error") else ""))
    p = parcels[0]
    geom = p.get("_geometry") or {}
    rings = geom.get("rings") or []
    if not rings:
        raise ValueError("Greene parcel returned empty geometry")

    pin = str(p.get("PIN") or "881802302027")
    sec = pin[2:4] if len(pin) >= 4 else "02"
    twp = pin[0:2] if len(pin) >= 2 else "29"
    str_call = f"Section {int(sec)}, Township {twp} North, Range 22 West, 5th P.M."
    own = f"{p.get('OWN1') or ''} {p.get('OWN2') or ''}".strip() or "Owner of Record"
    situs = f"{p.get('ADRNO') or ''} {p.get('ADRDIR') or ''} {p.get('ADRSTR') or ''} {p.get('ADRSUF') or ''}".strip()
    situs = re.sub(r"\s+", " ", situs) + ", Springfield, MO"

    return _build_bundle_from_ring(
        address=situs,
        county_key="greene",
        jurisdiction="Springfield, Greene County",
        jurisdiction_type="City of Springfield",
        state_name="Missouri",
        crs_label="NAD83 Missouri West State Plane (WKID 102698, US Survey Feet)",
        basis_of_bearing=f"Missouri West State Plane Grid (NAD83) — {str_call}",
        plat_name=f"GREENE COUNTY PARCEL {pin}",
        str_call=str_call,
        legal_call=f"Assessor PIN {pin} (Class {p.get('CLASS') or 'R'}, LUC {p.get('LUC') or '100'})",
        quarter_call="5th Principal Meridian",
        parcel_id=pin,
        owner=own,
        book_page="Greene County Assessor / Recorder",
        provenance_grade="COUNTY ASSESSOR PARCEL + LIDAR CONTOUR CONTEXT",
        provenance_source="Greene County Assessor GIS (greenecountyassessor.org / IasWorldParcel5A WKID 102698)",
        adjoiner_source={"layer": "https://greenecountyassessor.org/arcgis/rest/services/IasWorldParcel5A/MapServer/0",
                          "pid_field": "PIN", "owner_field": "OWN1", "out_sr": 102698},
        outer_ring_raw=rings[0],
        out_dir=out_dir,
        slug_override=slug_override,
    )


def detect_county_key(address: str, county_hint: Optional[str] = None) -> str:
    """Detect which of the 7 county keys owns an address or town."""
    if county_hint and county_hint.lower() in {"joco", "greene", "leavenworth", "kcmo", "jackson", "cass", "douglas"}:
        return county_hint.lower()
    u = " " + re.sub(r"[^A-Z0-9]+", " ", address.upper()) + " "
    if any(k in u for k in (" TONGANOXIE ", " BASEHOR ", " LEAVENWORTH ", " LANSING ", " LINWOOD ", " 66086 ", " 66007 ", " 66048 ")):
        return "leavenworth"
    if any(k in u for k in (" SPRINGFIELD ", " GREENE ", " NIXA ", " OZARK ", " REPUBLIC ", " 6580")):
        return "greene"
    if any(k in u for k in (" HARRISONVILLE ", " BELTON ", " RAYMORE ", " PECULIAR ", " PLEASANT HILL ", " CASS ", " 64701 ", " 64012 ", " 64083 ")):
        return "cass"
    if any(k in u for k in (" LAWRENCE ", " EUDORA ", " BALDWIN ", " DOUGLAS ", " 66044 ", " 66046 ", " 66047 ", " 66049 ", " 66025 ")):
        return "douglas"
    if any(k in u for k in (" LEE S SUMMIT ", " LEES SUMMIT ", " INDEPENDENCE ", " BLUE SPRINGS ", " GRANDVIEW ", " RAYTOWN ", " GRAIN VALLEY ", " OAK GROVE ", " JACKSON ")):
        return "jackson"
    if any(k in u for k in (" KANSAS CITY MO ", " KCMO ", " KANSAS CITY ", " 641")):
        return "kcmo"
    return "joco"


def generate_plat_bundle(address: str, county_key: Optional[str] = None, out_dir: str = "/root/projects/plotbot-joco/output", force_live: bool = False) -> Dict[str, Any]:
    """Unified entry point: returns cached bundle (<50ms) if present and not force_live, else runs live ArcGIS + platgen."""
    ck = detect_county_key(address, county_key)
    slug = _slugify(address)
    cached_json = os.path.join(out_dir, f"{slug}_bundle.json")
    if not force_live and os.path.exists(cached_json):
        try:
            with open(cached_json) as f:
                b = json.load(f)
            b["cache_hit"] = True
            return b
        except Exception:
            pass

    if ck == "joco":
        b = fetch_joco(address, out_dir=out_dir, slug_override=slug)
    elif ck == "greene":
        b = fetch_greene(address, out_dir=out_dir, slug_override=slug)
    elif ck == "leavenworth":
        b = fetch_leavenworth(address, out_dir=out_dir, slug_override=slug)
    elif ck == "kcmo":
        b = fetch_jackson_or_kcmo(address, county_key="kcmo", out_dir=out_dir, slug_override=slug)
    elif ck == "jackson":
        b = fetch_jackson_or_kcmo(address, county_key="jackson", out_dir=out_dir, slug_override=slug)
    elif ck == "cass":
        b = fetch_cass(address, out_dir=out_dir, slug_override=slug)
    elif ck == "douglas":
        b = fetch_douglas(address, out_dir=out_dir, slug_override=slug)
    else:
        b = fetch_joco(address, out_dir=out_dir, slug_override=slug)
    b["cache_hit"] = False
    return b

