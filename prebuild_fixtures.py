#!/usr/bin/env python3
"""
prebuild_fixtures.py — Pre-render the 9 flagship jurisdiction bundles.

Runs county_sources.generate_plat_bundle() live against public ArcGIS REST for
each flagship preset, writes the full <slug>_bundle.json + .dxf/.pdf/.png/
_tract_zoom.png/_coordinate_datasheet.csv/_legal_description.txt set into
/root/projects/plotbot-joco/output, verifies every advertised file is really on
disk, then emits output/presets.json for zero-latency frontend loading.

Usage:
  PYTHONPATH=/root/projects/plotbot-joco \
    /root/projects/plotbot-joco/.venv/bin/python prebuild_fixtures.py
    [--force-live | --cached] [--only SLUG,SLUG] [--out DIR]

Exit codes: 0 all presets rendered + verified, 1 one or more presets failed.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

OUT_DIR = os.path.join(PROJECT_DIR, "output")

PRESETS: List[Dict[str, str]] = [
    {"label": "Olathe · JoCo KS", "address": "111 S Cherry St, Olathe, KS", "county_key": "joco"},
    {"label": "Shawnee · JoCo KS", "address": "13800 W 63rd St, Shawnee, KS", "county_key": "joco"},
    {"label": "Tonganoxie · Leavenworth KS", "address": "24525 GARRETT RD, TONGANOXIE, KS", "county_key": "leavenworth"},
    {"label": "Basehor · Leavenworth KS", "address": "14110 FAIRMOUNT RD, BASEHOR, KS", "county_key": "leavenworth"},
    {"label": "Kansas City · MO", "address": "3701 PROSPECT AVE, KANSAS CITY, MO", "county_key": "kcmo"},
    {"label": "Lee's Summit · Jackson MO", "address": "1216 NE KENWOOD DR, LEES SUMMIT, MO", "county_key": "jackson"},
    {"label": "Harrisonville · Cass MO", "address": "26308 S HICKORY TRAIL, HARRISONVILLE, MO", "county_key": "cass",
     "note": "Spec address 209 E CHELSEA LN does not exist in the Cass County parcel fabric (0 hits for CHELSEA); substituted a verified Hickory Hills plat lot."},
    {"label": "Lawrence · Douglas KS", "address": "601 KASOLD DR, LAWRENCE, KS", "county_key": "douglas"},
    {"label": "Springfield · Greene MO", "address": "3155 S FERGUSON AVE, SPRINGFIELD, MO", "county_key": "greene"},
]

REQUIRED_EXTENSIONS = (".dxf", ".pdf", ".png", "_tract_zoom.png",
                       "_coordinate_datasheet.csv", "_legal_description.txt", "_bundle.json")


def _sanitize(obj: Any) -> Any:
    """Strict-JSON safe: NaN/Infinity -> None (browser JSON.parse compat)."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


def _precision_denom(closure: Dict[str, Any]) -> str:
    """Human precision like '1:exact' / '1:12500' / '1:—' from the closure block."""
    ratio = str((closure or {}).get("precision_ratio") or "").strip()
    if ratio.lower().endswith("exact"):
        return "exact"
    if ratio.startswith("1:"):
        return ratio[2:].strip() or "unknown"
    val = (closure or {}).get("precision_ratio_value")
    if isinstance(val, (int, float)) and math.isfinite(val) and val > 0:
        return str(int(round(val)))
    return "unknown"


def _verify(slug: str, out_dir: str, bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Verify every advertised artifact exists, is non-empty, and is the right type."""
    checks: Dict[str, Any] = {}
    web = bundle.get("web_files") or {}
    expect = {
        "dxf": f"{slug}.dxf",
        "pdf": f"{slug}.pdf",
        "png": f"{slug}_drafted.png",
        "zoom_png": f"{slug}_tract_zoom.png",
        "csv": f"{slug}_coordinate_datasheet.csv",
        "legal": f"{slug}_legal_description.txt",
    }
    for key, default_name in expect.items():
        advertised = os.path.basename(str(web.get(key) or default_name))
        path = os.path.join(out_dir, advertised)
        exists = os.path.isfile(path)
        size = os.path.getsize(path) if exists else 0
        magick_ok = True
        if exists and key == "pdf":
            with open(path, "rb") as fh:
                magick_ok = fh.read(5) == b"%PDF-"
        if exists and key in ("png", "zoom_png"):
            try:
                from PIL import Image
                with Image.open(path) as im:
                    magick_ok = im.size[0] > 100 and im.size[1] > 100
            except Exception:
                magick_ok = False
        if exists and key == "dxf":
            with open(path, "r", errors="ignore") as fh:
                head = fh.read(4096)
            magick_ok = "SECTION" in head
        checks[key] = {
            "file": advertised,
            "exists": exists,
            "bytes": size,
            "valid": bool(exists and size > 0 and magick_ok),
        }
    bundle_path = os.path.join(out_dir, f"{slug}_bundle.json")
    checks["bundle_json"] = {
        "file": os.path.basename(bundle_path),
        "exists": os.path.isfile(bundle_path),
        "bytes": os.path.getsize(bundle_path) if os.path.isfile(bundle_path) else 0,
        "valid": os.path.isfile(bundle_path),
    }
    checks["ok"] = all(v.get("valid") for v in checks.values() if isinstance(v, dict))
    return checks


def _render_one(preset: Dict[str, str], out_dir: str, force_live: bool,
                retries: int = 2) -> Dict[str, Any]:
    import county_sources as cs

    address = preset["address"]
    county_key = preset["county_key"]
    attempt_log: List[str] = []
    last_err: Optional[str] = None

    for attempt in range(1, retries + 1):
        t0 = time.time()
        try:
            bundle = cs.generate_plat_bundle(
                address, county_key=county_key, out_dir=out_dir, force_live=force_live
            )
            elapsed = round(time.time() - t0, 2)
            slug = bundle["slug"]
            verification = _verify(bundle["slug"], out_dir, bundle)
            closure = (bundle.get("plat") or {}).get("closure") or {}
            ctx = bundle.get("context") or {}
            record = {
                "label": preset["label"],
                "address": address,
                "county_key": county_key,
                "note": preset.get("note"),
                "slug": bundle.get("slug"),
                "jurisdiction": bundle.get("jurisdiction"),
                "parcel_id": ctx.get("parcel_id"),
                "plat_name": ctx.get("recorded_plat_name") or ctx.get("plat_name"),
                "acreage": ctx.get("acreage_text"),
                "precision_denom": _precision_denom(closure),
                "precision_ratio": closure.get("precision_ratio"),
                "misclosure_ft": closure.get("linear_error_of_closure_ft"),
                "closes": closure.get("closes"),
                "perimeter_ft": closure.get("perimeter_ft"),
                "audit_pass_count": bundle.get("audit_pass_count"),
                "audit_total_count": bundle.get("audit_total_count"),
                "provenance_grade": bundle.get("provenance_grade"),
                "provenance_source": bundle.get("provenance_source"),
                "crs": bundle.get("crs"),
                "basis_of_bearing": bundle.get("basis_of_bearing"),
                "str_call": bundle.get("str_call"),
                "quarter_call": bundle.get("quarter_call"),
                "pob_state_plane": bundle.get("pob_state_plane"),
                "web_files": bundle.get("web_files"),
                "site_elapsed_s": elapsed,
                "render_attempts": attempt,
                "verified": bool(verification.get("ok")),
                "artifact_check": verification,
            }
            if attempt_log:
                record["retry_log"] = attempt_log
            return _sanitize(record)
        except Exception as exc:  # noqa: BLE001 - live county REST is flaky
            last_err = f"{type(exc).__name__}: {exc}"
            attempt_log.append(f"attempt {attempt} failed in {round(time.time() - t0, 2)}s: {last_err}")
            time.sleep(1.5 * attempt)

    return {
        "label": preset["label"],
        "address": address,
        "county_key": county_key,
        "slug": None,
        "ok": False,
        "verified": False,
        "error": last_err,
        "retry_log": attempt_log,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Pre-render PlotBot flagship bundles.")
    ap.add_argument("--out", default=OUT_DIR, help="output directory")
    ap.add_argument("--cached", action="store_true",
                    help="reuse existing bundle JSON instead of a live ArcGIS re-fetch")
    ap.add_argument("--only", default=None, help="comma separated slugs or county keys")
    ap.add_argument("--presets-file", default=None, help="override presets.json path")
    args = ap.parse_args()

    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    force_live = not args.cached

    selected = PRESETS
    if args.only:
        wanted = {t.strip().lower() for t in args.only.split(",") if t.strip()}
        from county_sources import _slugify  # local import keeps --only slug-aware
        selected = [
            p for p in PRESETS
            if p["county_key"] in wanted or _slugify(p["address"]) in wanted
        ]
        if not selected:
            print(f"FATAL: --only matched no preset: {sorted(wanted)}", file=sys.stderr)
            return 1

    print(f"PlotBot prebuild :: {len(selected)} preset(s) :: out={out_dir} :: "
          f"mode={'LIVE' if force_live else 'CACHED'}")
    t_start = time.time()
    records: List[Dict[str, Any]] = []
    for i, preset in enumerate(selected, 1):
        print(f"[{i}/{len(selected)}] {preset['label']:<32} {preset['address']}", flush=True)
        rec = _render_one(preset, out_dir, force_live)
        records.append(rec)
        if rec.get("slug"):
            status = "VERIFIED" if rec.get("verified") else "ARTIFACT-MISSING"
            print(f"        slug={rec['slug']}  audit={rec.get('audit_pass_count')}/"
                  f"{rec.get('audit_total_count')}  precision=1:{rec.get('precision_denom')}  "
                  f"render={rec.get('site_elapsed_s')}s  {status}", flush=True)
            if not rec.get("verified"):
                bad = [k for k, v in (rec.get("artifact_check") or {}).items()
                       if isinstance(v, dict) and not v.get("valid")]
                print(f"        MISSING/INVALID: {bad}", flush=True)
        else:
            print(f"        FETCH FAILED: {rec.get('error')}", flush=True)

    ok_records = [r for r in records if r.get("slug") and r.get("verified")]
    presets_path = args.presets_file or os.path.join(out_dir, "presets.json")
    if args.only and os.path.isfile(presets_path):
        # A partial rebuild must never shrink the preset bar: merge into the
        # existing document and keep the canonical preset order.
        merged: Dict[str, Any] = {}
        try:
            with open(presets_path) as fh:
                for r in (json.load(fh).get("presets") or []):
                    if r.get("address"):
                        merged[r["address"]] = r
        except (OSError, ValueError):
            merged = {}
        for r in records:
            merged[r["address"]] = r
        ordered = [merged[p["address"]] for p in PRESETS if p["address"] in merged]
        if ordered:
            records = ordered
            ok_records = [r for r in records if r.get("slug") and r.get("verified")]
    presets_doc = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": "prebuild_fixtures.py",
        "county_keys": ["joco", "greene", "leavenworth", "kcmo", "jackson", "cass", "douglas"],
        "count": len(records),
        "verified_count": len(ok_records),
        "all_verified": len(ok_records) == len(records),
        "build_seconds": round(time.time() - t_start, 2),
        "presets": records,
    }
    presets_path = args.presets_file or os.path.join(out_dir, "presets.json")
    with open(presets_path, "w") as fh:
        json.dump(_sanitize(presets_doc), fh, indent=1, allow_nan=False)
    print(f"presets.json -> {presets_path}  ({len(ok_records)}/{len(records)} verified, "
          f"{presets_doc['build_seconds']}s total)")

    if len(ok_records) != len(records):
        for r in records:
            if not (r.get("slug") and r.get("verified")):
                print(f"FAILED PRESET: {r['label']} :: {r.get('error') or 'artifacts incomplete'}",
                      file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(1)
