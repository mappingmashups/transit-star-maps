"""Draw a station network as a constellation SVG.

Lines are drawn under a mask that cuts a clear gap around every star, so the
same drawing works on black or on a transparent background (for printing on
dark shirts) with no editing afterward.
"""

from __future__ import annotations

import math
import re
from html import escape
from pathlib import Path

from shapely import STRtree
from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

from .config import OUTPUT_DIR, STAR_SVG

VARIANTS = ("black", "transparent")


def star_path() -> str:
    """The star outline from assets/star.svg, in a 100 × 100 box."""
    return " ".join(re.search(r'<path d="([^"]+)"', STAR_SVG.read_text()).group(1).split())


def _fmt(v: float) -> str:
    return f"{v:.1f}".rstrip("0").rstrip(".")


def layout(stations, segments, cfg):
    """Fit the rotated network into the page. Returns (to_px, width_px, height_px)."""
    m = cfg["map"]
    dpi = m["dpi"]
    a = math.radians(m["rotate_deg"])
    cos, sin = math.cos(a), math.sin(a)

    def rot(x, y):
        return x * cos - y * sin, x * sin + y * cos

    pts = [rot(s["x"], s["y"]) for s in stations]
    for seg in segments:
        pts += [rot(x, y) for x, y in seg["geometry"].coords]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    margin = m["margin_in"] * dpi
    width = round(m["width_in"] * dpi)
    max_h = m["max_height_in"] * dpi
    scale = min((width - 2 * margin) / max(maxx - minx, 1), (max_h - 2 * margin) / max(maxy - miny, 1))
    height = round((maxy - miny) * scale + 2 * margin)
    # Center horizontally when height was the limit.
    xoff = (width - (maxx - minx) * scale) / 2

    def to_px(x, y):
        rx, ry = rot(x, y)
        return xoff + (rx - minx) * scale, margin + (maxy - ry) * scale

    return to_px, width, height


def apply_overrides(stations, scfg):
    """Apply per-station star sizes from the config at render time, so they
    take effect without rebuilding the network."""
    key = lambda v: str(v).strip().lower()  # noqa: E731
    ranks = {key(k): v for k, v in scfg["rank"].items()}
    ranks.update({key(n): 2 for n in scfg["large"]})
    found = set()
    out = []
    for s in stations:
        for k in (key(s["name"]), key(s["id"])):
            if k in ranks:
                s = {**s, "rank": ranks[k]}
                found.add(k)
                break
        out.append(s)
    missing = sorted(set(ranks) - found)
    if missing:
        print(f"  note: no station named {missing}")
    return out


def combine_named(stations, segments, groups):
    """Draw each group of stations (`stations.combine`, names or ids) as one
    star, at the place of its main station (the largest, best connected).
    For downtowns too tight to show every station clearly at map scale."""
    key = lambda v: str(v).strip().lower()  # noqa: E731
    clusters, used = [], set()
    for group in groups:
        names = {key(g) for g in group}
        members = [s for s in stations if key(s["name"]) in names or key(s["id"]) in names]
        found = {key(s["name"]) for s in members} | {key(s["id"]) for s in members}
        if names - found:
            print(f"  note: combine entries not found: {sorted(names - found)}")
        if len(members) > 1:
            clusters.append(members)
            used.update(id(s) for s in members)
    if not clusters:
        return stations, segments
    clusters += [[s] for s in stations if id(s) not in used]

    def place(c):
        main = max(c, key=lambda s: (s["rank"], s.get("degree", 0)))
        return main["x"], main["y"]

    return _combine(clusters, segments, place)


def declutter(stations, segments, min_px, px_per_m, rank_scale=None):
    """Combine stars that would sit closer than `min_px` on the page.

    `min_px` is for two regular stars; `rank_scale` ({rank: size relative to
    a regular star}) widens it for larger stars, so a hub star is kept clear
    of its neighbors too.

    Clusters grow greedily from the closest pair, and only while their
    centers stay `min_px` apart, so a long row of evenly spaced stations
    doesn't collapse into one star. Lines are reattached to the new stars.
    """
    if min_px <= 0:
        return stations, segments
    limit = min_px / px_per_m
    rank_scale = rank_scale or {}
    clusters = [[s] for s in stations]

    def size(c):
        return rank_scale.get(max(s["rank"] for s in c), 1.0)

    def center(c):
        return (sum(s["x"] for s in c) / len(c), sum(s["y"] for s in c) / len(c))

    while True:
        best = None
        centers = [center(c) for c in clusters]
        sizes = [size(c) for c in clusters]
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                d = math.dist(centers[i], centers[j])
                if d < limit * (sizes[i] + sizes[j]) / 2 and (best is None or d < best[0]):
                    best = (d, i, j)
        if best is None:
            break
        _, i, j = best
        clusters[i] += clusters.pop(j)

    return _combine(clusters, segments, center)


def _combine(clusters, segments, place):
    """One star per cluster, at `place(cluster)`, named after its main
    station (the largest, best connected). Lines are reattached to the new
    stars, and lines inside a cluster dropped."""
    new_stations, rep = [], {}
    for c in clusters:
        x, y = place(c)
        main = max(c, key=lambda s: (s["rank"], s.get("degree", 0)))
        new_stations.append({**main, "x": x, "y": y, "rank": max(s["rank"] for s in c)})
        for s in c:
            rep[s["id"]] = new_stations[-1]
    new_segments = []
    for seg in segments:
        a, b = rep.get(seg["from"]), rep.get(seg["to"])
        if a is not None and a is b:
            continue
        # Point the line at the new stars, so a later merge finds it.
        seg = {**seg, "from": a["id"] if a else seg["from"], "to": b["id"] if b else seg["to"]}
        coords = list(seg["geometry"].coords)
        for end in (a, b):
            if end is None:
                continue
            # Pin whichever end of the line is nearer this star.
            near = 0 if math.dist(coords[0], (end["x"], end["y"])) < math.dist(coords[-1], (end["x"], end["y"])) else -1
            coords[near] = (end["x"], end["y"])
        new_segments.append({**seg, "geometry": LineString(coords)})
    return new_stations, new_segments


# The star outline as a polygon (its points and notches, in the 100 x 100
# box of assets/star.svg), for working out how much of a star shows.
_STAR_POLY = [(50, 0), (65.5, 33.1), (100, 39.3), (73.7, 62.6), (77, 100), (50, 80.8),
              (23, 100), (26.2, 62.5), (0, 39.3), (34.5, 33.1)]


def draw_order(stations):
    """Bottom to top: big stars last, so they sit on top where stars touch."""
    return sorted(stations, key=lambda s: (s["rank"], s["y"]))


def bury_hidden(stations, segments, to_px, sizes, star_gap, min_visible):
    """Combine stars that the stars drawn over them would mostly hide.

    Overlapping stars are drawn with the upper star (plus `star_gap`) cut out
    of the lower one, so a lower star can show only partly. When the largest
    visible piece of a star is less than `min_visible` of the whole star, it
    is merged into the star covering most of it, which keeps its place.
    Repeats until every star shows enough of itself.

    This can join stations on different lines. Where that misleads (two
    lines seeming to share a segment, as in downtown Vancouver), list the
    stations under `stations.combine` in the city config instead.
    """
    if min_visible <= 0:
        return stations, segments

    def poly(s):
        size = sizes.get(s["rank"], sizes[1])
        x, y = to_px(s["x"], s["y"])
        return Polygon([(x + (px - 50) * size / 100, y + (py - 50) * size / 100) for px, py in _STAR_POLY])

    while True:
        order = draw_order(stations)
        polys = [poly(s) for s in order]
        tree = STRtree(polys)
        worst = None
        for i, p in enumerate(polys):
            above = [j for j in tree.query(p.buffer(star_gap)) if j > i]
            if not above:
                continue
            covers = {j: polys[j].buffer(star_gap) for j in above}
            rest = p.difference(unary_union(list(covers.values())))
            pieces = getattr(rest, "geoms", [rest])
            visible = max((g.area for g in pieces), default=0) / p.area
            if visible < min_visible and (worst is None or visible < worst[0]):
                top = max(above, key=lambda j: covers[j].intersection(p).area)
                worst = (visible, i, top)
        if worst is None:
            return stations, segments
        _, i, top = worst
        lower, upper = order[i], order[top]
        clusters = [[s] for s in stations if s is not lower and s is not upper] + [[upper, lower]]
        stations, segments = _combine(
            clusters, segments, lambda c: (c[0]["x"], c[0]["y"]) if len(c) == 1 else (upper["x"], upper["y"])
        )


def svg(stations, segments, cfg, variant: str = "black") -> str:
    st = cfg["style"]
    dpi = cfg["map"]["dpi"]
    stations = apply_overrides(stations, cfg["stations"])
    to_px, W, H = layout(stations, segments, cfg)
    if st["minor_star_size_in"] <= 0:
        stations = [s for s in stations if s["rank"] != 0]
    stations, segments = combine_named(stations, segments, cfg["stations"]["combine"])
    p0, p1 = to_px(0, 0), to_px(1000, 0)
    stations, segments = declutter(
        stations, segments, st["min_star_spacing_in"] * dpi, math.dist(p0, p1) / 1000,
        {0: st["minor_star_size_in"] / st["star_size_in"], 1: 1.0,
         2: st["large_star_size_in"] / st["star_size_in"]},
    )
    sizes = {0: st["minor_star_size_in"] * dpi, 1: st["star_size_in"] * dpi, 2: st["large_star_size_in"] * dpi}
    star_gap = st["star_gap_in"] * dpi
    stations, segments = bury_hidden(stations, segments, to_px, sizes, star_gap, st["min_star_visible"])
    if st["line_style"] == "straight":
        # Constellation-chart style: a straight stroke from star to star.
        segments = [
            {**seg, "geometry": LineString([seg["geometry"].coords[0], seg["geometry"].coords[-1]])}
            for seg in segments
        ]
    line_w = st["line_width_in"] * dpi
    gap = st["gap_in"] * dpi

    def star_transform(s):
        size = sizes.get(s["rank"], sizes[1])
        x, y = to_px(s["x"], s["y"])
        return size, f"translate({_fmt(x - size / 2)} {_fmt(y - size / 2)}) scale({size / 100:.4f})"

    placed = [(s, *star_transform(s), to_px(s["x"], s["y"])) for s in draw_order(stations)]
    cut, stars, star_masks = [], [], []
    for n, (s, size, tf, xy) in enumerate(placed):
        # The stroke is centered on the outline, so it is twice the gap, in star units.
        # Smaller stars get a proportionally smaller gap.
        g = gap * min(1.0, size / sizes[1])
        cut.append(f'<use href="#star" transform="{tf}" stroke-width="{2 * g * 100 / size:.2f}"/>')
        # Where a star overlaps one drawn after it, cut the later star's
        # outline (plus a gap) out of it, so both read as separate stars and
        # the lower one shows only partly.
        above = [
            (size2, tf2)
            for _, size2, tf2, xy2 in placed[n + 1:]
            if math.dist(xy, xy2) < (size + size2) / 2 + star_gap
        ]
        use = f'<use href="#star" transform="{tf}"><title>{escape(s["name"])}</title></use>'
        if above:
            x0, y0 = xy[0] - size / 2, xy[1] - size / 2
            shapes = "".join(
                f'<use href="#star" transform="{tf2}" stroke-width="{2 * star_gap * 100 / size2:.2f}"/>'
                for size2, tf2 in above
            )
            star_masks.append(
                f'<mask id="over{n}" maskUnits="userSpaceOnUse" x="{_fmt(x0 - 1)}" y="{_fmt(y0 - 1)}" '
                f'width="{_fmt(size + 2)}" height="{_fmt(size + 2)}">'
                f'<rect x="{_fmt(x0 - 1)}" y="{_fmt(y0 - 1)}" width="{_fmt(size + 2)}" height="{_fmt(size + 2)}" fill="#fff"/>'
                f'<g fill="#000" stroke="#000" stroke-linejoin="round">{shapes}</g></mask>'
            )
            use = f'<g mask="url(#over{n})">{use}</g>'
        stars.append(use)

    paths = []
    for seg in segments:
        pts = [to_px(x, y) for x, y in seg["geometry"].coords]
        d = "M" + " L".join(f"{_fmt(x)} {_fmt(y)}" for x, y in pts)
        paths.append(f'<path d="{d}"/>')

    bg = f'<rect width="{W}" height="{H}" fill="{st["background"]}"/>' if variant == "black" else ""
    nl = "\n    "
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
  <title>{escape(cfg["name"])}</title>
  <defs>
    <path id="star" d="{star_path()}"/>
    <mask id="gaps" maskUnits="userSpaceOnUse" x="0" y="0" width="{W}" height="{H}">
      <rect width="{W}" height="{H}" fill="#fff"/>
      <g fill="#000" stroke="#000" stroke-linejoin="round">
    {nl.join(cut)}
      </g>
    </mask>
    {nl.join(star_masks)}
  </defs>
  {bg}
  <g mask="url(#gaps)" fill="none" stroke="{st["line_color"]}" stroke-width="{_fmt(line_w)}" stroke-linecap="round" stroke-linejoin="round">
    {nl.join(paths)}
  </g>
  <g fill="{st["star_color"]}">
    {nl.join(stars)}
  </g>
</svg>
"""


def output_paths(cfg) -> dict[str, Path]:
    out = OUTPUT_DIR / cfg["id"]
    return {v: out / f"{cfg['id']}_{v}.svg" for v in VARIANTS}


def render(stations, segments, cfg) -> list[Path]:
    written = []
    for variant, path in output_paths(cfg).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(svg(stations, segments, cfg, variant))
        written.append(path)
    return written
