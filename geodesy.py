#!/usr/bin/env python3
"""
geodesy.py — Survey-grade plane-survey math for Kansas plats.

Johnston County (and Kansas generally) works in Kansas State Plane, North zone,
NAD83, US survey feet (WKID/EPSG 3419).  Within a single plat the state plane
projection is treated as a plane, which is what KSLS Minimum Standards allow for
the closure/precision test (1 part in 10,000 + 0.10 ft, KSLS §VIII).

Everything here is LOCAL plane geometry on (Easting, Northing) feet.

Rules encoded:
  * Quadrant bearings only.  Deflection angles are PROHIBITED on Kansas plats
    and boundary descriptions (KSLS Minimum Standards §V.3, adopted by
    K.A.R. 66-12-1).
  * Bearings are expressed as N/S <deg-min-sec> E/W.
  * Closure: sum of latitudes (dN) and departures (dE); linear error of closure
    (LEC); precision ratio = perimeter / LEC expressed "1 part in N".
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Sequence

FT_PER_M = 0.3048  # 2024 SB 424 (Ch. 12): one foot = 0.3048 m exactly


# ── Formatting helpers ─────────────────────────────────────────────

def fmt_dms(deg: float, seconds_decimals: int = 0) -> str:
    """Degrees-minutes-seconds, e.g. 45°12'30\"."""
    total = abs(deg) * 3600.0
    d = int(total // 3600)
    rem = total - d * 3600
    m = int(rem // 60)
    s = rem - m * 60
    if seconds_decimals == 0:
        s_r = round(s)
        if s_r >= 60:
            s_r -= 60
            m += 1
        if m >= 60:
            m -= 60
            d += 1
        sstr = f"{s_r:02d}"
    else:
        sstr = f"{s:.{seconds_decimals}f}"
    return f"{d:02d}\u00b0{m:02d}'{sstr}\""


def quadrant_bearing(dx: float, dy: float) -> tuple[str, float]:
    """
    Return (quadrant bearing string, azimuth_degrees) for a delta of
    (dx=easting change, dy=northing change).

        dy >= 0, dx >= 0   N  <b>  E
        dy >= 0, dx <  0   N  <b>  W
        dy <  0, dx >= 0   S  <b>  E
        dy <  0, dx <  0   S  <b>  W

    The angle is always measured FROM the north or south meridian toward the
    east or west, i.e. 0 <= b <= 90.  Deflection angles are never produced.
    """
    if dx == 0 and dy == 0:
        raise ValueError("zero-length course has no bearing")
    azimuth = math.degrees(math.atan2(dx, dy)) % 360.0

    if dy == 0:  # due east / due west
        return ("East" if dx > 0 else "West"), azimuth

    if dy > 0:
        ns = "N"
    else:
        ns = "S"

    if azimuth <= 90:
        b = azimuth
    elif azimuth <= 180:
        b = 180.0 - azimuth
    elif azimuth <= 270:
        b = azimuth - 180.0
    else:
        b = 360.0 - azimuth

    if dx == 0:
        ew = "E"  # due north / due south
    else:
        ew = "E" if dx > 0 else "W"
    return f"{ns} {fmt_dms(b)} {ew}", azimuth


def bearing_from_azimuth(az: float) -> str:
    """Convert an azimuth (0-360, clockwise from north) to a quadrant bearing."""
    az = az % 360.0
    if az <= 90:
        return f"N {fmt_dms(az)} E"
    if az <= 180:
        return f"S {fmt_dms(180 - az)} E"
    if az <= 270:
        return f"S {fmt_dms(az - 180)} W"
    return f"N {fmt_dms(360 - az)} W"


def azimuth_from_bearing(quad: str) -> float:
    """Parse 'N 45°12'30\" E' (any whitespace/case) back to an azimuth."""
    q = quad.strip().upper()
    ns = q[0]
    ew = q[-1]
    body = q[1:-1].replace("\u00b0", " ").replace("'", " ").replace('"', " ")
    parts = body.split()
    if len(parts) == 0:
        raise ValueError(f"cannot parse bearing {quad!r}")
    d = float(parts[0])
    m = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
    s = float(parts[2]) if len(parts) > 2 and parts[2] else 0.0
    ang = d + m / 60.0 + s / 3600.0
    if ns == "N" and ew == "E":
        return ang
    if ns == "S" and ew == "E":
        return 180.0 - ang
    if ns == "S" and ew == "W":
        return 180.0 + ang
    if ns == "N" and ew == "W":
        return 360.0 - ang
    raise ValueError(f"bad quadrant bearing {quad!r}")


def fmt_distance(ft: float) -> str:
    """Feet and hundredths — the usual plat call."""
    return f"{ft:,.2f} ft"


def fmt_dist_ft_in(ft: float) -> str:
    """Feet-inches form, used under the graphic scale."""
    whole = int(ft)
    inches = (ft - whole) * 12
    return f"{whole}'-{inches:.2f}\""


# ── Courses, closure, area ─────────────────────────────────────────

@dataclass
class Course:
    """One boundary course: from point i to point i+1."""
    index: int
    x1: float
    y1: float
    x2: float
    y2: float
    bearing: str = ""
    distance: float = 0.0
    azimuth: float = 0.0
    latitude: float = 0.0      # dN
    departure: float = 0.0     # dE

    def __post_init__(self) -> None:
        dx = self.x2 - self.x1
        dy = self.y2 - self.y1
        self.bearing, self.azimuth = quadrant_bearing(dx, dy)
        self.distance = math.hypot(dx, dy)
        self.latitude = dy
        self.departure = dx

    def label(self) -> str:
        return f"{self.bearing}   {fmt_distance(self.distance)}"


@dataclass
class ClosureResult:
    perimeter: float
    sum_lat: float
    sum_dep: float
    lec: float                 # linear error of closure, ft
    precision_ratio: float     # perimeter / lec
    precision_text: str        # "1 part in 12,345"
    closes: bool
    ksls_ok: bool              # within 1:10,000 + 0.10 ft
    tolerance_ft: float
    published_area_sqft: float = 0.0   # shoelace area of the traverse of published calls
    gis_perimeter: float = 0.0         # perimeter of raw GIS vertices
    gis_area_sqft: float = 0.0         # shoelace area of raw GIS vertices
    basis: str = "published calls"

    def as_dict(self) -> dict:
        return {
            "perimeter_ft": round(self.perimeter, 4),
            "sum_latitude_ft": round(self.sum_lat, 4),
            "sum_departure_ft": round(self.sum_dep, 4),
            "linear_error_of_closure_ft": round(self.lec, 4),
            "precision_ratio": f"1:{round(self.precision_ratio):,}" if self.precision_ratio < 1e12 else "1:exact",
            "precision_ratio_value": (round(self.precision_ratio, 2) if self.precision_ratio < 1e12 else float("inf")),
            "closes": self.closes,
            "ksls_1_10000_plus_0_10ft_ok": self.ksls_ok,
            "ksls_tolerance_ft": round(self.tolerance_ft, 4),
            "closure_basis": "published rounded calls (bearings to 1 arc-second, distances to 0.01 ft)",
            "traverse_area_sqft": round(self.published_area_sqft, 2),
            "gis_area_sqft": round(self.gis_area_sqft, 2),
            "gis_perimeter_ft": round(self.gis_perimeter, 2),
        }


def compute_closure(ring: Sequence[Sequence[float]], tolerance_denominator: int = 10_000,
                    tolerance_additive_ft: float = 0.10) -> ClosureResult:
    """
    Closure statistics for a ring of (x, y) vertices.

    The ring may or may not repeat its first point.  Geometry coming out of
    ArcGIS is already closed (last == first); we normalise either way.

    KSLS Minimum Standards §VIII precision: the reported distance between any
    two points must not differ from the true distance by more than
    1 part in 10,000 plus 0.10 ft.  We apply that as the closure gate.
    """
    pts = _dedupe_ring(ring)
    n = len(pts)
    courses: list[Course] = []
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        courses.append(Course(i, x1, y1, x2, y2))

    gis_perimeter = sum(c.distance for c in courses)
    gis_area = abs(shoelace_area_sqft(pts))

    # Closure is computed from the PUBLISHED calls (bearing rounded to 1",
    # distance rounded to 0.01 ft), not from the unrounded GIS vertices --
    # the latter close to zero by construction (vertex N loops to vertex 0).
    sum_lat = sum_dep = perimeter = 0.0
    tx, ty = 0.0, 0.0
    trav = [(tx, ty)]
    for c in courses:
        dist = round(c.distance, 2)
        az = _published_azimuth(c.bearing)
        dy = dist * math.cos(math.radians(az))
        dx = dist * math.sin(math.radians(az))
        sum_lat += dy
        sum_dep += dx
        perimeter += dist
        tx += dx
        ty += dy
        trav.append((tx, ty))
    lec = math.hypot(sum_dep, sum_lat)
    tol = perimeter / tolerance_denominator + tolerance_additive_ft
    ratio = (perimeter / lec) if lec > 1e-6 else float("inf")
    if ratio == float("inf"):
        ptext = "1:exact (published calls close within 0.000001 ft)"
    else:
        ptext = f"1:{round(ratio):,}"
    pub_area = abs(shoelace_area_sqft(trav)) if n >= 3 else 0.0  # includes the closing (misclosure) leg
    return ClosureResult(
        perimeter=perimeter,
        sum_lat=sum_lat,
        sum_dep=sum_dep,
        lec=lec,
        precision_ratio=ratio,
        precision_text=ptext,
        closes=(lec <= tol),
        ksls_ok=(lec <= tol),
        tolerance_ft=tol,
        published_area_sqft=pub_area,
        gis_perimeter=gis_perimeter,
        gis_area_sqft=gis_area,
    )


def _published_azimuth(bearing: str) -> float:
    b = bearing.strip().upper()
    cardinal = {"NORTH": 0.0, "EAST": 90.0, "SOUTH": 180.0, "WEST": 270.0}
    return cardinal[b] if b in cardinal else azimuth_from_bearing(bearing)


def courses_from_ring(ring: Sequence[Sequence[float]]) -> list[Course]:
    pts = _dedupe_ring(ring)
    n = len(pts)
    return [Course(i, pts[i][0], pts[i][1],
                   pts[(i + 1) % n][0], pts[(i + 1) % n][1]) for i in range(n)]


def _dedupe_ring(ring: Sequence[Sequence[float]]) -> list[tuple[float, float]]:
    pts = [(float(p[0]), float(p[1])) for p in ring]
    if len(pts) > 1 and math.isclose(pts[0][0], pts[-1][0], abs_tol=1e-9) \
            and math.isclose(pts[0][1], pts[-1][1], abs_tol=1e-9):
        pts = pts[:-1]
    return pts


def shoelace_area_sqft(ring: Sequence[Sequence[float]]) -> float:
    """Signed-free polygon area in square feet (shoelace)."""
    pts = _dedupe_ring(ring)
    n = len(pts)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


SQFT_PER_ACRE = 43560.0


def acres(sqft: float) -> float:
    return sqft / SQFT_PER_ACRE


def fmt_acres(sqft: float) -> str:
    a = acres(sqft)
    if a >= 10:
        return f"{a:,.2f} acres"
    return f"{a:,.4f} acres"


def ring_is_closed(ring: Sequence[Sequence[float]]) -> bool:
    if len(ring) < 4:
        return False
    return (math.isclose(ring[0][0], ring[-1][0], abs_tol=1e-6)
            and math.isclose(ring[0][1], ring[-1][1], abs_tol=1e-6))


def centroid(ring: Sequence[Sequence[float]]) -> tuple[float, float]:
    pts = _dedupe_ring(ring)
    n = len(pts)
    a2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        cross = x1 * y2 - x2 * y1
        a2 += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(a2) < 1e-9:
        return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)
    return (cx / (3 * a2), cy / (3 * a2))


def extents(ring: Sequence[Sequence[float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return min(xs), min(ys), max(xs), max(ys)


def reduce_vertices(ring: Sequence[Sequence[float]], tolerance_ft: float = 0.05) -> list[list[float]]:
    """
    Drop collinear/near-collinear vertices so the plat shows one course per
    straight line rather than the ArcGIS densified vertex soup.
    Keeps the ring closed.
    """
    pts = _dedupe_ring(ring)
    if len(pts) < 4:
        return [list(p) for p in pts]
    out: list[list[float]] = []
    n = len(pts)
    for i in range(n):
        p = pts[i]
        prev = pts[(i - 1) % n]
        nxt = pts[(i + 1) % n]
        # perpendicular distance of p from line prev->next
        vx, vy = nxt[0] - prev[0], nxt[1] - prev[1]
        seg = math.hypot(vx, vy)
        if seg < 1e-9:
            continue
        d = abs(vx * (p[1] - prev[1]) - vy * (p[0] - prev[0])) / seg
        if d > tolerance_ft:
            out.append([p[0], p[1]])
    if len(out) < 3:
        out = [list(p) for p in pts]
    out.append(list(out[0]))  # keep closed
    return out
