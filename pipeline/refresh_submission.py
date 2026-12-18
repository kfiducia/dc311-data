"""Refresh the SUBMISSION dashboard's volume data to today.

The submission dashboard (dashboard.html / index.html) embeds all its data as a
`const DATA = {...}` blob (== agg.json). This rebuilds the volume slices —
by_year / by_month / month_<Y> / week_<Y> / by_year_ward / hour_local_by_year —
plus bulk_total + generated. The externally sampled *method* data
(methods/source/origin/channel) is left untouched.

Where each year's numbers come from:
  * current year — read from the raw checkpoint fetch.py just wrote (CI runs it
    first), including its DC-local `hour` column, as long as its row count equals
    the live layer count; otherwise pulled live from ArcGIS as before. This used
    to always re-download the year (~45 min of a ~95 min build).
  * past years with a raw checkpoint (data/raw/_all_<Y>.csv, 2016+) — year
    total / months / wards are recomputed from the checkpoint every run. fetch.py
    keeps those complete (it re-pulls any year whose live count changed), so a
    year that was still growing when it was last refreshed gets finished here.
    DCD16: previously only the current year was ever refreshed, which froze 2024
    at its Dec-4 snapshot and 2025 at its Oct-6 snapshot.
    DCD28: the parse itself is skipped when data/raw/volume_seen.json (a sidecar
    fingerprint, [source_count, csv_size_bytes] per year) still matches
    source_counts.json + the checkpoint's current size AND agg.json already holds
    a complete set for that year (agg_has_year) — same output, written once
    instead of every run. `--full` / $DC311_FULL_REPARSE forces every year through
    the full path (e.g. for a before/after timing baseline).
  * hour_local_by_year for those past years — the checkpoints only carry the UTC
    *date*, not the time, so hours can't be derived from them. The seed's hours
    are kept unless they no longer add up to the year's total (>1% off), in which
    case that year is re-pulled from ArcGIS once to rebuild them.
  * 2009–2015 — no raw checkpoint; kept as-is from the committed seed.

Counts come from the "All Service Requests - <year>" layer (ALL requests, not
just rodents), bucketed by UTC date. Hour-of-day is bucketed in DC local time.

Run:  ./.venv/bin/python pipeline/refresh_submission.py
(Basis for the future auto-refresh; safe to re-run — it's idempotent.)
"""
import csv
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import arcgis_client as A
import config as C

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
NY = ZoneInfo("America/New_York")
# Seeded hour-of-day sums / re-pulled totals may drift this far from the raw
# checkpoint total before we distrust them (guardrail.VOLUME_TOL uses the same 1%).
HOURS_TOL = 0.01

# Change-detection sidecar for the past-year skip below: {"<year>": [source_count,
# csv_size_bytes]} for the fingerprint raw_year(year) was last computed from.
# Lives in data/raw/ (committed + excluded from the published site, same as the
# raw checkpoints themselves) but is NOT part of agg.json's published shape.
SEEN = RAW / "volume_seen.json"
SOURCE_COUNTS = RAW / "source_counts.json"


def fetch_year_records(layer_id, year):
    """All requests for the year: (utc_datetime, ward). Paginated."""
    rows, offset = [], 0
    while True:
        data = A.get(
            f"{C.ARCGIS_SERVICE}/{layer_id}/query",
            {"where": "1=1", "outFields": "ADDDATE,WARD", "returnGeometry": "false",
             "resultOffset": offset, "resultRecordCount": 1000,
             "orderByFields": "ADDDATE", "f": "json"},
        )
        feats = data.get("features", [])
        if not feats:
            break
        for f in feats:
            a = f["attributes"]
            ms = a.get("ADDDATE")
            if ms is None:
                continue
            dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
            rows.append((dt, (a.get("WARD") or "").strip()))
        offset += len(feats)
        if offset % 20000 == 0:
            print(f"  {year}: {offset} rows", file=sys.stderr)
        if len(feats) < 1000:
            break
    return rows


def compute_year(records, year):
    """Consistent slices for one calendar year (by UTC date; hour in DC local)."""
    months, weeks, wards = Counter(), Counter(), Counter()
    hours = [0] * 24
    total = 0
    for dt, ward in records:
        d = dt.date()
        if d.year != year:
            continue  # drop the rare boundary record so totals stay consistent
        total += 1
        months[d.strftime("%Y-%m")] += 1
        iso = dt.isocalendar()
        if iso.year == year:
            weeks[f"{year}-W{iso.week:02d}"] += 1
        wards[ward or "Unknown"] += 1
        hours[dt.astimezone(NY).hour] += 1
    month_list = sorted(months.items())
    week_list = sorted(weeks.items())
    ward_list = sorted(wards.items(), key=lambda kv: -kv[1])
    return total, month_list, week_list, ward_list, hours


def raw_year(year):
    """(total, month_list, week_list, ward_list, hours) for a year from its raw
    checkpoint, or None if there is no checkpoint. Same UTC-date bucketing as
    compute_year. `hours` (DC-local hour-of-day) is None for a checkpoint written
    before fetch.py added the `hour` column."""
    p = RAW / f"_all_{year}.csv"
    if not p.exists():
        return None
    days, wards = Counter(), Counter()
    hours = [0] * 24
    with p.open(newline="") as fh:
        rd = csv.DictReader(fh)
        has_hour = "hour" in (rd.fieldnames or [])
        for r in rd:
            d = r["date"]
            if not d.startswith(f"{year}-"):
                continue  # dateless / boundary rows, as in compute_year
            days[d] += 1
            wards[r["ward"].strip() or "Unknown"] += 1
            if has_hour:
                hours[int(r["hour"])] += 1
    months, weeks = Counter(), Counter()
    for d, n in days.items():
        months[d[:7]] += n
        iso = date.fromisoformat(d).isocalendar()
        if iso.year == year:
            weeks[f"{year}-W{iso.week:02d}"] += n
    return (sum(days.values()), sorted(months.items()), sorted(weeks.items()),
            sorted(wards.items(), key=lambda kv: -kv[1]), hours if has_hour else None)


def set_year(agg, year, total, month_list, ward_list, hours=None):
    """Swap one year's volume slices into agg (by_year / by_month / by_year_ward,
    and hour_local_by_year when given)."""
    ys = str(year)
    agg["by_year"] = [[y, total if y == year else c] for y, c in agg["by_year"]]
    if year not in [y for y, _ in agg["by_year"]]:
        agg["by_year"].append([year, total])
        agg["by_year"].sort()
    agg["by_month"] = [[m, c] for m, c in agg["by_month"]
                       if not m.startswith(ys + "-")] + [list(x) for x in month_list]
    agg["by_month"].sort()
    agg["by_year_ward"][ys] = [list(x) for x in ward_list]
    if hours is not None:
        agg["hour_local_by_year"][ys] = hours


def load_json_safe(p):
    """{} for a missing or malformed JSON file — the safe fallback that makes a
    year not-skippable rather than raising."""
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return {}


def agg_has_year(agg, y):
    """True if agg.json already carries a complete set of slices for past year y:
    a by_year total, by_month rows, a by_year_ward entry, and hour_local_by_year
    summing to the total within HOURS_TOL — i.e. exactly what the full raw_year()
    path below would (re)write, so skipping it changes nothing."""
    ys = str(y)
    total = dict(agg["by_year"]).get(y)
    if total is None:
        return False
    if not any(m.startswith(ys + "-") for m, _ in agg["by_month"]):
        return False
    if ys not in agg["by_year_ward"]:
        return False
    hours = agg["hour_local_by_year"].get(ys)
    return bool(hours) and abs(sum(hours) - total) <= HOURS_TOL * total


def can_skip(agg, y, p, source_counts, seen):
    """True if year y's raw checkpoint can be trusted unchanged since the last run
    that recorded its fingerprint: data/raw/source_counts.json (fetch.py's change
    token) agrees with the sidecar's [count, size] for y, AND agg.json already
    holds a complete set for y (see agg_has_year)."""
    sc = source_counts.get(str(y))
    if sc is None:
        return False  # no/garbled source_counts.json, or no entry for y — not skippable
    if seen.get(str(y)) != [sc, p.stat().st_size]:
        return False
    return agg_has_year(agg, y)


def main():
    t0 = time.perf_counter()
    full_reparse = "--full" in sys.argv[1:] or bool(os.environ.get("DC311_FULL_REPARSE"))
    agg = json.loads((ROOT / "agg.json").read_text())
    layers = A.year_layers()
    year = max(layers)  # current year

    source_counts = load_json_safe(SOURCE_COUNTS)
    seen = load_json_safe(SEEN)
    new_seen = dict(seen)
    parsed_n = skipped_n = 0

    # Past years: recompute from the (complete) raw checkpoints, unless the
    # checkpoint's fingerprint (source count + file size) hasn't moved since we
    # last parsed it and agg.json already holds a complete set for the year.
    for y in sorted(layers):
        if y == year:
            continue
        p = RAW / f"_all_{y}.csv"
        if not full_reparse and p.exists() and can_skip(agg, y, p, source_counts, seen):
            print(f"  {y}: unchanged (skipped parse)")
            skipped_n += 1
            continue
        got = raw_year(y)
        if got is None:
            continue
        parsed_n += 1
        total, month_list, week_list, ward_list, raw_hours = got
        old = dict(agg["by_year"]).get(y)
        hours = raw_hours or agg["hour_local_by_year"].get(str(y))
        hours_stale = False
        if not hours or abs(sum(hours) - total) > HOURS_TOL * total:
            print(f"  {y}: hour-of-day seed ({sum(hours or []):,}) is stale vs "
                  f"{total:,} — re-pulling from ArcGIS …")
            pulled, _, _, _, fresh = compute_year(fetch_year_records(layers[y], y), y)
            if abs(pulled - total) > HOURS_TOL * total:
                # Hours are a cosmetic chart: keep the old ones (guardrail warns)
                # rather than fail the run and block every other artifact's deploy.
                print(f"  WARNING {y}: re-pull returned {pulled:,} rows vs {total:,} "
                      "in the raw checkpoint — keeping previous hours", file=sys.stderr)
                hours_stale = True  # don't fingerprint: retry the re-pull next run
            else:
                hours = fresh
        set_year(agg, y, total, month_list, ward_list, hours)
        # A year that was "current" in the seed carries month_<Y>/week_<Y> slices
        # (the dashboard charts month_<Y>); finish them too, or they stay frozen at
        # the snapshot taken while the year was still growing.
        if f"month_{y}" in agg:
            agg[f"month_{y}"] = [list(x) for x in month_list]
        if f"week_{y}" in agg:
            agg[f"week_{y}"] = [list(x) for x in week_list]
        if old != total:
            was = f"{old:,}" if old is not None else "(absent)"
            print(f"  {y}: {was} → {total:,} (from raw checkpoint)")
        if not hours_stale:
            sc = source_counts.get(str(y))
            if sc is not None:
                new_seen[str(y)] = [sc, p.stat().st_size]

    if new_seen != seen:
        SEEN.write_text(json.dumps(new_seen, indent=2, sort_keys=True))
    elapsed = time.perf_counter() - t0
    print(f"Past years: {parsed_n} parsed, {skipped_n} skipped; elapsed {elapsed:.1f}s")

    print(f"Refreshing submission dashboard for {year} …")
    # fetch.py has normally just pulled this year into its raw checkpoint (CI runs it
    # first), with the hour column — so read that instead of downloading the whole
    # year from ArcGIS a second time (~45 min). Only trust it if its row count still
    # equals the live layer count (one returnCountOnly call); otherwise re-pull.
    got = raw_year(year)
    live = A.get(f"{C.ARCGIS_SERVICE}/{layers[year]}/query",
                 {"where": "1=1", "returnCountOnly": "true", "f": "json"}).get("count")
    p = RAW / f"_all_{year}.csv"
    rows = sum(1 for _ in csv.reader(p.open(newline=""))) - 1 if p.exists() else None
    if got and got[4] is not None and rows == live:
        total, month_list, week_list, ward_list, hours = got
        print(f"  {year}: from fetch.py's checkpoint ({rows:,} rows == live count)")
    else:
        print(f"  {year}: checkpoint unusable (rows={rows}, live={live}, "
              f"hour column={'yes' if got and got[4] is not None else 'no'}) — "
              "pulling from ArcGIS …")
        recs = fetch_year_records(layers[year], year)
        total, month_list, week_list, ward_list, hours = compute_year(recs, year)
    # month_list is empty in the first hours of a new year (the layer exists but
    # has no rows yet); don't crash the whole deploy over a log line.
    latest = f"latest {month_list[-1][0]}={month_list[-1][1]:,}" if month_list else "no rows yet"
    print(f"  {year}: {total:,} requests · {len(month_list)} months ({latest})")

    set_year(agg, year, total, month_list, ward_list, hours)
    agg[f"month_{year}"] = [list(x) for x in month_list]
    agg[f"week_{year}"] = [list(x) for x in week_list]
    agg["bulk_total"] = sum(c for _, c in agg["by_year"])
    agg["generated"] = datetime.now(timezone.utc).isoformat()
    # Freshness stamp: latest month present in the (now-refreshed) volume series.
    agg["data_through"] = agg["by_month"][-1][0] if agg["by_month"] else None

    # write agg.json
    (ROOT / "agg.json").write_text(json.dumps(agg, separators=(",", ":")))
    # write the volume CSVs
    with (ROOT / "export_by_month.csv").open("w", newline="") as fh:
        w = csv.writer(fh); w.writerow(["month", "requests"]); w.writerows(agg["by_month"])
    with (ROOT / "export_by_year.csv").open("w", newline="") as fh:
        w = csv.writer(fh); w.writerow(["year", "requests"]); w.writerows(agg["by_year"])

    # splice the fresh DATA blob into the embedded dashboards
    blob = "const DATA = " + json.dumps(agg, separators=(",", ":")) + ";"
    for fn in ("dashboard.html", "index.html"):
        p = ROOT / fn
        lines = p.read_text().split("\n")
        hit = False
        for i, l in enumerate(lines):
            if l.startswith("const DATA"):
                lines[i] = blob
                hit = True
                break
        if hit:
            p.write_text("\n".join(lines))
            print(f"  updated embedded DATA in {fn}")
        else:
            print(f"  NOTE: no `const DATA` line in {fn} (skipped)")

    print(f"Done. bulk_total={agg['bulk_total']:,}, generated={agg['generated']}")


if __name__ == "__main__":
    main()
