"""Re-filed request rates by Ward, ANC and SMD, for the area section of refix.html.

refix.py answers "does closed mean done?" for the whole city. This asks where: of
the closed requests in each area, how many were filed again at the same spot within
7 / 14 / 30 days, net of the one-year-later baseline (same definitions as refix.py;
read its docstring for what the rate means and cannot say).

Geography is exactly area_trends.py's, so the two pages agree: each request is
placed in a 2023 SMD by point-in-polygon of its coordinates, and its ANC and ward
come from that SMD (the ward by area_trends' majority vote of DC's WARD field since
WARD_FIELD_FROM, not the raw field, which kept the pre-2022 lines for years).
Placeholder pins are already dropped by refix.load_rows. Requests that land in no
SMD place nowhere and are left out of every area, the city row included, so the
rows add up.

Only the problem-report ("fix-type") services are counted, as in refix.py. Slot 0
is all of them; slots 1..K are the K largest by closed requests, so the page can
filter an area to one service.

Writes agg/refix_areas.json (built in CI; a copy is committed with the monthly seed,
like agg/refix.json):
  areas    [{id, name, level, ward, anc?, wards?}] in area_tree order: city, wards, ANCs, SMDs
  services [label, ...]            slots 1..K (slot 0 = all problem-report services)
  v        {window: [[n, real, placebo] * (K + 1) per area, flattened]}
  detail   {window: one row per area, problem-report services only: [n, real, placebo]
            per filing year (detail_years), then per speed bucket (detail_speed), then
            [real, placebo] per timing band (detail_timing)}

Run:  python pipeline/refix_areas.py     (after fetch.py; needs shapely)
"""
import json
import sys
from datetime import date, datetime, timezone

import numpy as np

import area_trends as T
import refix as R
import smd as S

OUT = R.ROOT / "agg" / "refix_areas.json"
TOP_SERVICES = 8
TIMING_BANDS = [(1, 2), (3, 7), (8, 14), (15, 30)]   # days after closing the first re-file landed
MIN_AREA_N = 200        # the page greys out an area with fewer closed requests than this


# --------------------------------------------------------------------------
# Pure helpers (unit-tested in test_refix_areas.py)
# --------------------------------------------------------------------------

def top_services(labels, label_idx, fix_mask, eligible, k=TOP_SERVICES):
    """The k largest fix-type services by eligible closed requests: (their label
    indices, largest first). `label_idx` is the label index per request."""
    n = np.bincount(label_idx[fix_mask & eligible], minlength=len(labels))
    order = [i for i in np.argsort(-n, kind="stable") if n[i] > 0]
    return [int(i) for i in order[:k]]


def counts_by_area(level_idx, size, mask, eligible, real, placebo):
    """(n, real, placebo) per area at one level. level_idx is the area index per
    request, -1 where it has none (unplaced); mask picks the requests counted."""
    m = mask & (level_idx >= 0)
    ix = level_idx[m]
    return (np.bincount(ix[eligible[m]], minlength=size),
            np.bincount(ix[real[m]], minlength=size),
            np.bincount(ix[placebo[m]], minlength=size))


def area_cube(levels, fix_mask, label_idx, slot_labels, eligible, real, placebo):
    """All areas x slots for one window, as an int array (n_areas, 3 * (K + 1)).

    levels: [(first area row, level_idx per request, number of areas)] in area order.
    Slot 0 counts every fix-type request; slot j counts those whose label index is
    slot_labels[j - 1]."""
    n_areas = sum(size for _, _, size in levels)
    k = len(slot_labels)
    out = np.zeros((n_areas, 3 * (k + 1)), dtype=np.int64)
    masks = [fix_mask] + [fix_mask & (label_idx == li) for li in slot_labels]
    for j, mask in enumerate(masks):
        for base, idx, size in levels:
            n, r, p = counts_by_area(idx, size, mask, eligible, real, placebo)
            out[base:base + size, 3 * j] = n
            out[base:base + size, 3 * j + 1] = r
            out[base:base + size, 3 * j + 2] = p
    return out


def band_of(gap):
    """Index into TIMING_BANDS of a first-re-file gap in days, -1 outside every band."""
    out = np.full(len(gap), -1, dtype=np.int64)
    for k, (lo, hi) in enumerate(TIMING_BANDS):
        out[(gap >= lo) & (gap <= hi)] = k
    return out


def detail_cube(levels, use, year_ix, ny, speed_ix, elig, real, plac, band_r, band_p):
    """Per-area detail for the fix-type requests `use`, one window, as an int array
    (n_areas, 3 * ny + 3 * n_speed + 2 * n_bands), laid out as
      years   [n, real, placebo] per filing year
      speed   [n, real, placebo] per SPEED_BUCKETS bucket
      timing  [real, placebo] per TIMING_BANDS band (first re-file's day after closing)
    Timing counts first re-files, so its real column sums to the area's real count
    for the window and its placebo column to the placebo count."""
    nsp, nb = len(R.SPEED_BUCKETS), len(TIMING_BANDS)
    n_areas = sum(size for _, _, size in levels)
    out = np.zeros((n_areas, 3 * ny + 3 * nsp + 2 * nb), dtype=np.int64)
    for base, idx, size in levels:
        for off, key, nk in ((0, year_ix, ny), (3 * ny, speed_ix, nsp)):
            m = use & (idx >= 0)
            kx = idx[m] * nk + key[m]
            for j, flag in enumerate((elig, real, plac)):
                c = np.bincount(kx[flag[m]], minlength=size * nk).reshape(size, nk)
                out[base:base + size, off + j:off + 3 * nk:3] = c
        t0 = 3 * ny + 3 * nsp
        for j, (flag, band) in enumerate(((real, band_r), (plac, band_p))):
            m = use & (idx >= 0) & flag & (band >= 0)
            c = np.bincount(idx[m] * nb + band[m], minlength=size * nb).reshape(size, nb)
            out[base:base + size, t0 + j:t0 + 2 * nb:2] = c
    return out


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------

def geography():
    """(smd_ids, tree, anc_of): the 2023 SMDs, their STRtree and ANC ids, as
    area_trends.main reads them."""
    smd_ids, _geoms, tree, _labels, _meta = S.load_smd_polygons()
    gj = json.loads((S.RAW / "smd_boundaries.geojson").read_text())
    anc_of = {f["properties"]["SMD_ID"]: (f["properties"].get("ANC_ID") or f["properties"]["SMD_ID"][:-2])
              for f in gj["features"]}
    return smd_ids, tree, anc_of


def build(rows, smd_ids, tree, anc_of, windows=R.WINDOWS):
    scale = 10 ** R.COORD_DECIMALS
    lat = rows["lat5"] / scale
    lon = rows["lon5"] / scale
    smd = T.assign_points(lat, lon, tree)
    placed = smd >= 0
    print(f"  placed {placed.sum():,} of {len(smd):,} requests in an SMD", file=sys.stderr)

    # ward of each SMD, as area_trends decides it
    since = date.fromisoformat(T.WARD_FIELD_FROM).toordinal()
    wards = [T.ward_digit(w) if d >= since else "" for w, d in zip(rows["ward"], rows["t"].tolist())]
    votes = T.majority_ward(smd, wards)
    ward_of, _odd = T.resolve_wards(smd_ids, anc_of, votes)
    areas, ward_list, anc_list, smd_anc, smd_ward = T.area_tree(smd_ids, anc_of, ward_of)

    levels = [
        (0, np.where(placed, 0, -1).astype(np.int64), 1),
        (1, np.where(placed, smd_ward[np.maximum(smd, 0)], -1).astype(np.int64), len(ward_list)),
        (1 + len(ward_list), np.where(placed, smd_anc[np.maximum(smd, 0)], -1).astype(np.int64), len(anc_list)),
        (1 + len(ward_list) + len(anc_list), np.where(placed, smd, -1).astype(np.int64), len(smd_ids)),
    ]

    labels = rows["labels"]
    label_idx = rows["label"]
    fix_label = np.array([not R.is_recurring(x) for x in labels], dtype=bool)
    fix_mask = fix_label[label_idx]
    gid = R.group_ids(rows["lat5"], rows["lon5"], rows["code"])

    # detail inputs: filing year, speed bucket, and the day the first re-file landed
    year = rows["year"]
    y0 = int(year.min()) if len(year) else R.START_YEAR
    ny = int(year.max()) - y0 + 1 if len(year) else 1
    year_ix = (year - y0).astype(np.int64)
    close = np.maximum(rows["rt"], rows["t"])
    top = max(hi for hi, _ in R.SPEED_BUCKETS if hi is not None) + 1
    sp = np.array([R.speed_bucket(d) for d in range(0, top + 1)])
    speed_ix = sp[np.minimum(np.maximum(close - rows["t"], 0), top)].astype(np.int64)
    band_r = band_of(R.first_gap(gid, rows["t"], close))
    band_p = band_of(R.first_gap(gid, rows["t"], close + R.PLACEBO_OFFSET))

    # The service slots are ranked once, on the headline window, so every window
    # shares them; the headline window is therefore computed first.
    order = sorted(windows, key=lambda w: w != R.HEADLINE_WINDOW)
    out, detail, closed_through, slot_labels = {}, {}, {}, []
    for w in order:
        elig, real, plac = R.refile_flags(gid, rows["t"], rows["rt"], w, rows["data_through"])
        if w == order[0]:
            slot_labels = top_services(labels, label_idx, fix_mask, elig)
        out[str(w)] = area_cube(levels, fix_mask, label_idx, slot_labels, elig, real, plac).tolist()
        detail[str(w)] = detail_cube(levels, fix_mask, year_ix, ny, speed_ix, elig, real, plac,
                                     band_r, band_p).tolist()
        closed_through[str(w)] = date.fromordinal(rows["data_through"] - R.PLACEBO_OFFSET - w).isoformat()
    out = {str(w): out[str(w)] for w in windows}
    detail = {str(w): detail[str(w)] for w in windows}

    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "data_through": date.fromordinal(rows["data_through"]).isoformat(),
        "windows": list(windows),
        "headline_window": R.HEADLINE_WINDOW,
        "min_area_n": MIN_AREA_N,
        "closed_through": closed_through,
        "placed_pct": round(100 * float(placed.mean()), 1),
        "services": [labels[i] for i in slot_labels],
        "areas": areas,
        "v": out,
        "detail_years": list(range(y0, y0 + ny)),
        "detail_speed": [name for _, name in R.SPEED_BUCKETS],
        "detail_timing": [f"{lo}-{hi}" for lo, hi in TIMING_BANDS],
        "detail": detail,
    }


def main():
    files = R.all_year_files()
    if not files:
        raise SystemExit("No data/raw/_all_*.csv — run fetch.py first.")
    smd_ids, tree, anc_of = geography()
    print(f"Refix areas: {len(smd_ids)} SMDs", file=sys.stderr)
    rows = R.load_rows(files)
    doc = build(rows, smd_ids, tree, anc_of)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc, separators=(",", ":")))
    city = doc["v"][str(R.HEADLINE_WINDOW)][0]
    print(f"refix_areas: {len(doc['areas'])} areas, {len(doc['services'])} services, "
          f"city {city[0]:,} closed, {100 * city[1] / city[0]:.1f}% re-filed vs "
          f"{100 * city[2] / city[0]:.1f}% baseline -> {OUT.name} ({OUT.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":
    sys.exit(main())
