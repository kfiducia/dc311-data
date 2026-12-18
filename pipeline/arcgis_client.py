"""Shared DC ArcGIS REST client: retrying GET + year->layer map. One copy so
retry/error-body fixes land once (DCD19)."""
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import config as C


def get(url, params):
    q = urllib.parse.urlencode(params)
    for attempt in range(6):
        try:
            with urllib.request.urlopen(f"{url}?{q}", timeout=120) as r:
                data = json.load(r)
            # ArcGIS reports failures as HTTP 200 + an "error" body with no
            # features; the pager would read that as end-of-data and rename a
            # truncated .part to final — and since source_counts.json then records
            # the live count, that year would never be re-fetched (DCD16).
            if "error" in data:
                raise RuntimeError(f"ArcGIS error: {data['error']}")
            return data
        except Exception as e:  # noqa: BLE001 - simple retry
            if attempt == 5:
                raise
            print(f"  retry {attempt+1} ({e})", file=sys.stderr)
            time.sleep(3 * (attempt + 1))


def year_layers(service=None, now=None):
    """Map each year -> layer id by parsing the MapServer's layer list.

    Years after the current UTC year are left out. DC publishes next year's
    (empty) layer weeks before it starts, and every caller treats max(year) as
    "the current year" -- on 2026-12-07 an empty "All Service Requests - 2027"
    made refresh_submission.py crash on an empty month list and stopped the
    weekly deploy."""
    service = service or C.ARCGIS_SERVICE
    now = now or datetime.now(timezone.utc)
    this_year = now.year
    meta = get(service, {"f": "json"})
    out = {}
    for lyr in meta["layers"]:
        name = lyr["name"]  # e.g. "All Service Requests - 2025"
        if name.startswith("All Service Requests - "):
            tail = name.rsplit("-", 1)[-1].strip()
            if tail.isdigit() and int(tail) <= this_year:
                out[int(tail)] = lyr["id"]
    # In the first hours of January the new year's layer exists but has no rows.
    # Treat it as not started yet: otherwise refresh_submission publishes a 0 for
    # it and fetch.py records it in source_counts.json as the current year.
    # One returnCountOnly call (~1s), only for the newest year, and only in
    # January: a transient 0 from ArcGIS mid-year must not silently demote the
    # real current year to "last year" and leave it stale.
    if now.month == 1 and len(out) > 1 and layer_count(out[max(out)], service) == 0:
        del out[max(out)]
    return out


def layer_count(layer_id, service=None):
    """Live row count of one layer (returnCountOnly), or None if not reported."""
    service = service or C.ARCGIS_SERVICE
    return get(f"{service}/{layer_id}/query",
               {"where": "1=1", "returnCountOnly": "true", "f": "json"}).get("count")


def newest_full_layer(layers, min_rows, service=None):
    """Layer id of the newest year with at least `min_rows` rows, else the newest.

    For queries that rank or label categories from a single layer: in early
    January the new year holds a few days of holiday data, so ranking it would
    pick an unrepresentative radar set (and miss labels for codes not seen yet).
    Costs one count query per year checked, newest first -- normally one."""
    for y in sorted(layers, reverse=True):
        n = layer_count(layers[y], service)
        if n is None or n >= min_rows:
            return layers[y]
    return layers[max(layers)]
