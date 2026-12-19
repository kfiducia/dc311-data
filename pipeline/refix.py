"""Re-filed request rate for refix.html: does "closed" mean done?

DC's 311 agency tells residents to open a NEW request instead of reopening a
closed one. When a request is marked closed but the problem is still there (the
work was handed to another system or agency, closed as no action, or simply not
done), the resident's only recourse is to file again. So a new request for the
same issue at the same spot shortly after the first was closed is the trace that
a status didn't match what the resident saw. For every closed request this asks:

    was another request of the SAME SERVICE CODE filed at the SAME COORDINATES
    1..W days after this one's closed date?        (W = 7, 14, 30)

Same coordinates is the address proxy: the checkpoints carry lat/lon (geocoded
from the address), not the street address itself. Coordinates are matched at
5 decimals (~1 m); 4 and 6 decimals move the rate by under a point.

Some places draw repeat requests whatever happens (a block with a chronic problem,
a parking meter, a weekly pickup). To separate those from re-files, every closed
request is also checked one year later: the same question over the days
[close + 365 + 1, close + 365 + W]. That "placebo" rate is what we'd see anyway;
the gap between the real and placebo rate is the "above normal" share the page
reports as likely reopens. A request is only counted once its placebo window has
fully elapsed, so the newest ~13 months of closings are not in the rates.

Two further cuts, for the fix-type cohort only, test whether the pattern looks like
a status problem: WHEN after closing the first re-file lands (a mismatch shows up
in the first day or two; a recurring physical problem is spread out), and HOW FAST
the request was closed (closed before any work could be done).

What this cannot do: say WHY a request was closed (the data has no closure reason,
status text or handoff flag), tell a status mismatch from a failed repair or a
genuinely new problem at the same spot (a second pothole), or see a re-file placed
a few meters away.

Placeholder pins (a coordinate carrying > PLACEHOLDER_MAX_PER_YEAR requests in one
year, smd.py's rule) are dropped: they are a default location, not a real spot,
and would read as endless "same spot" repeats.

Writes agg/refix.json. refresh.yml rebuilds it every run from the committed
checkpoints (no network), so it follows the weekly data pull; the monthly seed
commit also keeps a copy in git so a deploy-only run still has the file.

Run:  python pipeline/refix.py     (after fetch.py; reads data/raw/_all_<year>.csv)
"""
import csv
import json
import math
import re
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
OUT = ROOT / "agg" / "refix.json"

START_YEAR = 2016
WINDOWS = (7, 14, 30)           # days after close that count as "soon after"
HEADLINE_WINDOW = 14
PLACEBO_OFFSET = 365            # days after close for the "would happen anyway" check
PLACEHOLDER_MAX_PER_YEAR = 1000  # same rule as smd.py
MIN_AGENCY_N = 5_000           # an agency needs this many closed problem reports to be listed
MIN_SERVICE_N = 10_000          # closed requests a service needs to get its own row
COORD_DECIMALS = 5
BIG = 1 << 21                   # day-number space per group in the sorted key
NO_REFILE = 10 ** 6             # "gap" for a request that was never filed again
# Time-to-close buckets (days from filed to closed): upper bounds, inclusive.
SPEED_BUCKETS = ((0, "Same day"), (1, "1 day"), (3, "2-3 days"), (7, "4-7 days"),
                 (14, "8-14 days"), (30, "15-30 days"), (None, "Over 30 days"))

# Services where a repeat at the same spot is the normal rhythm of the service
# (parking, meters, scheduled pickups, deliveries) or isn't a "fix" at all
# (information lines, DMV, planting). They stay in the data, flagged `rec`, and the
# page hides them by default; the headline excludes them.
RECURRING = re.compile(
    r"parking|meter|dockless|rosa|no-parking|bulk|yard waste|compost|recycl|"
    r"trash collection|litter can|snow|leaf|information|dmv|deliver|planting|"
    r"cart", re.I)

csv.field_size_limit(10 * 1024 * 1024)


# --------------------------------------------------------------------------
# Pure helpers (unit-tested in test_refix.py)
# --------------------------------------------------------------------------

def is_recurring(label):
    return bool(RECURRING.search(label or ""))


def group_ids(lat5, lon5, code_idx):
    """One integer per (service code, coordinate) pair: requests with the same id
    are "the same issue at the same spot"."""
    if len(code_idx) and int(code_idx.max()) >= 4096:
        raise ValueError("more than 4096 service codes: widen the code field in group_ids")
    lat = lat5.astype(np.int64) + 10_000_000          # shift off negatives
    lon = lon5.astype(np.int64) + 20_000_000
    combo = (lat * 40_000_000 + lon) * 4096 + code_idx.astype(np.int64)
    return np.unique(combo, return_inverse=True)[1].astype(np.int64)


def refile_flags(gid, t, rt, window, data_through, offset=PLACEBO_OFFSET):
    """(eligible, real, placebo) bool arrays, one entry per request.

    gid           group id per request (group_ids)
    t             filed day number (date ordinal)
    rt            closed day number, -1 while still open
    window        days after close that count
    data_through  newest filed day in the data

    real: another request in the group was filed in [close+1, close+window].
    placebo: the same over [close+offset+1, close+offset+window].
    eligible: closed, and the placebo window has fully elapsed. Only eligible
    requests belong in a rate; flags on the others are False.
    """
    gid = np.asarray(gid, dtype=np.int64)
    t = np.asarray(t, dtype=np.int64)
    rt = np.asarray(rt, dtype=np.int64)
    closed = rt >= 0
    close = np.maximum(rt, t)               # a close date before the filed date is bad data
    key = np.sort(gid * BIG + t)

    def others_in(lo_day, hi_day):
        lo = np.searchsorted(key, gid * BIG + lo_day, side="left")
        hi = np.searchsorted(key, gid * BIG + hi_day, side="right")
        self_in = (t >= lo_day) & (t <= hi_day)
        return (hi - lo - self_in) > 0

    real = others_in(close + 1, close + window) & closed
    placebo = others_in(close + offset + 1, close + offset + window) & closed
    eligible = closed & (close + offset + window <= data_through)
    return eligible, real & eligible, placebo & eligible


def first_gap(gid, t, base):
    """Days from `base` to the first OTHER request in the same group filed on or
    after base+1; NO_REFILE when there is none. `base` is per-request (e.g. its
    close day). Used for "how many days after closing did the first re-file land"."""
    gid = np.asarray(gid, dtype=np.int64)
    t = np.asarray(t, dtype=np.int64)
    base = np.asarray(base, dtype=np.int64)
    key = np.sort(gid * BIG + t)
    n = len(key)
    lo = np.searchsorted(key, gid * BIG + base + 1, side="left")
    at = lambda i: key[np.minimum(i, n - 1)]
    # the first hit may be the request itself (filed after `base`): step past it once
    lo = lo + ((lo < n) & (at(lo) == gid * BIG + t))
    hit = (lo < n) & (at(lo) // BIG == gid)
    return np.where(hit, at(lo) % BIG - base, NO_REFILE)


def speed_bucket(days_to_close):
    """Index into SPEED_BUCKETS for a filed-to-closed duration in days."""
    for i, (hi, _) in enumerate(SPEED_BUCKETS):
        if hi is None or days_to_close <= hi:
            return i
    return len(SPEED_BUCKETS) - 1


def _counts(mask_n, mask_r, mask_p, idx, size):
    """Per-index (n, real, placebo) counts for the rows picked by the masks."""
    n = np.bincount(idx[mask_n], minlength=size)
    r = np.bincount(idx[mask_r], minlength=size)
    p = np.bincount(idx[mask_p], minlength=size)
    return n, r, p


AGENCY_FIXES = {"Admistration": "Administration"}    # DC's data spells one agency two ways


def clean_agency(name):
    """Agency text with whitespace collapsed and known misspellings fixed, so one
    agency is one row."""
    name = " ".join((name or "").split())
    for bad, good in AGENCY_FIXES.items():
        name = name.replace(bad, good)
    return name


def agency_rows(names, idx, use, real, plac, min_n=MIN_AGENCY_N):
    """Per receiving-agency (n, real, placebo) over the fix-type requests `use`, for
    agencies with at least min_n of them, most re-filed first. The agency is the one
    the request was routed to, not necessarily the one that closed it."""
    if names is None or idx is None or not len(idx) or min_n < 1:
        return []
    n, r, p = _counts(use, real & use, plac & use, idx, len(names))
    keep = [i for i in range(len(names)) if names[i] and n[i] >= min_n]
    keep.sort(key=lambda i: -(int(r[i]) - int(p[i])) / int(n[i]))
    return [{"name": names[i], "n": int(n[i]), "r": int(r[i]), "p": int(p[i])} for i in keep]


def summarize(rows, window, min_service_n=MIN_SERVICE_N, offset=PLACEBO_OFFSET):
    """One window's numbers: the fix-type and recurring cohorts, and one row per
    service, each with per-filing-year (n, real, placebo) counts. `rows` is the
    dict load_rows returns."""
    gid = group_ids(rows["lat5"], rows["lon5"], rows["code"])
    elig, real, plac = refile_flags(gid, rows["t"], rows["rt"], window,
                                    rows["data_through"], offset)
    labels = rows["labels"]                      # label per label index
    lab = rows["label"]                          # label index per request
    year = rows["year"]
    y0 = int(year.min()) if len(year) else START_YEAR
    ny = int(year.max()) - y0 + 1 if len(year) else 1
    nlab = len(labels)

    n_l, r_l, p_l = _counts(elig, real, plac, lab, nlab)
    ly = lab.astype(np.int64) * ny + (year - y0)
    n_ly, r_ly, p_ly = _counts(elig, real, plac, ly, nlab * ny)

    def years_of(sel):
        out = {}
        for yi in range(ny):
            n = int(sum(n_ly[l * ny + yi] for l in sel))
            if n:
                out[str(y0 + yi)] = [n,
                                     int(sum(r_ly[l * ny + yi] for l in sel)),
                                     int(sum(p_ly[l * ny + yi] for l in sel))]
        return out

    def cohort(sel):
        return {"n": int(sum(n_l[l] for l in sel)),
                "r": int(sum(r_l[l] for l in sel)),
                "p": int(sum(p_l[l] for l in sel)),
                "years": years_of(sel)}

    rec = [i for i, s in enumerate(labels) if is_recurring(s)]
    fix = [i for i, s in enumerate(labels) if not is_recurring(s)]
    services = []
    for i in sorted(range(nlab), key=lambda i: -int(n_l[i])):
        if n_l[i] < min_service_n:
            break
        services.append({"name": labels[i], "rec": is_recurring(labels[i]),
                         "n": int(n_l[i]), "r": int(r_l[i]), "p": int(p_l[i]),
                         "years": years_of([i])})
    # fix-type cohort only: when the first re-file lands, and how fast it was closed
    is_fix = np.array([not is_recurring(x) for x in labels], dtype=bool)[lab]
    close = np.maximum(rows["rt"], rows["t"])
    use = elig & is_fix
    g_real = first_gap(gid, rows["t"], close)
    g_plac = first_gap(gid, rows["t"], close + offset)
    by_day = {"real": [int(((g_real == d) & use).sum()) for d in range(1, window + 1)],
              "placebo": [int(((g_plac == d) & use).sum()) for d in range(1, window + 1)]}
    top = max(hi for hi, _ in SPEED_BUCKETS if hi is not None) + 1   # first day of the open-ended bucket
    sp = np.array([speed_bucket(d) for d in range(0, top + 1)])
    bucket = sp[np.minimum(np.maximum(close - rows["t"], 0), top)]
    by_speed = []
    for i, (_, name) in enumerate(SPEED_BUCKETS):
        m = use & (bucket == i)
        by_speed.append({"label": name, "n": int(m.sum()),
                         "r": int((m & real).sum()), "p": int((m & plac).sum())})
    by_agency = agency_rows(rows.get("agencies"), rows.get("agency"), use, real, plac)
    # the newest closing day whose placebo window is complete
    closed_through = date.fromordinal(rows["data_through"] - offset - window).isoformat()
    return {"closed_through": closed_through, "fix": cohort(fix),
            "recurring": cohort(rec), "services": services,
            "by_day": by_day, "by_speed": by_speed, "by_agency": by_agency}


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def _day(iso, cache):
    d = cache.get(iso)
    if d is None:
        try:
            d = cache[iso] = date.fromisoformat(iso).toordinal()
        except ValueError:
            d = cache[iso] = -1
    return d


def load_rows(files, today=None):
    """Read every _all_<year>.csv into flat arrays. Dropped (counted in `skipped`):
    rows with no usable date, service code or coordinates; rows on a placeholder
    pin; rows filed after `today` (UTC), which would push data_through ahead and
    make the newest requests look like they were never re-filed."""
    today = (today or datetime.now(timezone.utc).date()).toordinal()
    cache, code_ix = {}, {}
    label_ix, agency_ix = {}, {}
    t, rt, lat5, lon5, code, label, year, ward, agency = [], [], [], [], [], [], [], [], []
    skipped = Counter()
    scale = 10 ** COORD_DECIMALS

    for y in sorted(files):
        with Path(files[y]).open() as fh:
            data = list(csv.DictReader(fh))
        pins = Counter((r.get("lat"), r.get("lon")) for r in data
                       if r.get("lat") and r.get("lon"))
        placeholder = {k for k, n in pins.items() if n > PLACEHOLDER_MAX_PER_YEAR}
        for r in data:
            filed = _day((r.get("date") or "")[:10], cache)
            c = r.get("code") or ""
            if filed < 0 or not c:
                skipped["no date or code"] += 1
                continue
            if filed > today:
                skipped["future-dated"] += 1
                continue
            try:
                la, lo = float(r["lat"]), float(r["lon"])
            except (KeyError, TypeError, ValueError):
                skipped["no coordinates"] += 1
                continue
            if not (math.isfinite(la) and math.isfinite(lo)):   # "nan" / "inf" parse fine
                skipped["no coordinates"] += 1
                continue
            if (r["lat"], r["lon"]) in placeholder:
                skipped["placeholder pin"] += 1
                continue
            name = (r.get("service") or "").strip() or c
            ci = code_ix.setdefault(c, len(code_ix))
            li = label_ix.setdefault(name, len(label_ix))
            ai = agency_ix.setdefault(clean_agency(r.get("agency")), len(agency_ix))
            t.append(filed)
            closed = _day((r.get("resolved") or "")[:10], cache) if r.get("resolved") else -1
            if closed > today:      # a close date in the future is bad data: treat as open
                closed = -1
            rt.append(closed)
            lat5.append(round(la * scale))
            lon5.append(round(lo * scale))
            code.append(ci)
            label.append(li)
            year.append(int(r["date"][:4]))
            ward.append(r.get("ward") or "")
            agency.append(ai)
    labels = sorted(label_ix, key=label_ix.__getitem__)
    agencies = sorted(agency_ix, key=agency_ix.__getitem__)
    arr = lambda x, dt: np.asarray(x, dtype=dt)
    t = arr(t, np.int64)
    return {"t": t, "rt": arr(rt, np.int64), "lat5": arr(lat5, np.int64),
            "lon5": arr(lon5, np.int64), "code": arr(code, np.int64),
            "label": arr(label, np.int64), "year": arr(year, np.int64), "ward": ward,
            "agency": arr(agency, np.int64), "agencies": agencies, "labels": labels, "data_through": int(t.max()) if len(t) else 0,
            "skipped": dict(skipped)}


def all_year_files():
    out = {}
    for f in RAW.glob("_all_*.csv"):
        try:
            y = int(f.stem.rsplit("_", 1)[-1])
        except ValueError:
            continue
        if y >= START_YEAR:
            out[y] = f
    return out


def build(rows, windows=WINDOWS):
    through = date.fromordinal(rows["data_through"]).isoformat()
    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "data_through": through,
        "windows": list(windows),
        "headline_window": HEADLINE_WINDOW,
        "placebo_offset_days": PLACEBO_OFFSET,
        "coord_decimals": COORD_DECIMALS,
        "min_service_n": MIN_SERVICE_N,
        "min_agency_n": MIN_AGENCY_N,
        "skipped": rows["skipped"],
        "by_window": {str(w): summarize(rows, w) for w in windows},
    }


def main():
    files = all_year_files()
    if not files:
        raise SystemExit("No data/raw/_all_*.csv — run fetch.py first.")
    rows = load_rows(files)
    out = build(rows)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, separators=(",", ":")))
    h = out["by_window"][str(HEADLINE_WINDOW)]["fix"]
    print(f"refix: {len(rows['t']):,} requests, data through {out['data_through']}; "
          f"skipped {rows['skipped']}")
    print(f"refix: fix-type {h['n']:,} closed, {100 * h['r'] / h['n']:.1f}% re-filed in "
          f"{HEADLINE_WINDOW}d vs {100 * h['p'] / h['n']:.1f}% baseline -> {OUT.name}")


if __name__ == "__main__":
    sys.exit(main())
