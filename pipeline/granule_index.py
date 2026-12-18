"""Maintain a per-frame index of NISAR acquisitions and products from CMR.

For every track/frame, records which 12-day cycles produced each product type, so the web
app can show history, regularity and product frequency without querying CMR live.

- RSLC: full archive, with granule names (exact start time, mode, coverage, browse image).
- Other products: last PRODUCT_DAYS days, acquisition date per cycle (the secondary
  acquisition for interferogram/offset pairs).

ASF publishes validated products in *_V1 collections (from late October 2026, reprocessed
back to launch) and froze the earlier *_PROVISIONAL_V1 ones, except SME2, which has no
validated collection yet. Both are indexed, in separate buckets per frame; validated data
wins wherever both cover an acquisition, and provisional fills acquisitions the validated
reprocessing hasn't reached.

Each collection is backfilled on its first run (~20 min for all); later runs fetch only
granules CMR has updated since the previous run (~1 min), which also picks up back-processed data.

Cache: pipeline/cache/granule_index.json
Usage: python pipeline/granule_index.py [--full]
"""

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path


import http_session as http
from nisar_names import parse

CMR_GRANULES_XML = "https://cmr.earthdata.nasa.gov/search/granules.xml"
VALIDATED, PROVISIONAL = "validated", "provisional"
# product -> {quality: collection concept ID}. Browse images sit under the collection's short
# name, so the web app's browseURL (web/lib/history.js) mirrors this.
COLLECTIONS = {
    "RSLC": {VALIDATED: "C3622236985-ASF", PROVISIONAL: "C2853145197-ASF"},
    "GSLC": {VALIDATED: "C3622244601-ASF", PROVISIONAL: "C2854332392-ASF"},
    "GCOV": {VALIDATED: "C3622241360-ASF", PROVISIONAL: "C2854338529-ASF"},
    "RIFG": {VALIDATED: "C3622229381-ASF", PROVISIONAL: "C2853147928-ASF"},
    "RUNW": {VALIDATED: "C3622237369-ASF", PROVISIONAL: "C2853153429-ASF"},
    "ROFF": {VALIDATED: "C3622241997-ASF", PROVISIONAL: "C2853156054-ASF"},
    "GUNW": {VALIDATED: "C3622247503-ASF", PROVISIONAL: "C2854335566-ASF"},
    "GOFF": {VALIDATED: "C3622250865-ASF", PROVISIONAL: "C2854341702-ASF"},
    "SME2": {PROVISIONAL: "C2854344945-ASF"},  # NISAR_L3_SME2_V1 not published yet
}
CACHE_FORMAT = 2  # 1: one provisional bucket per frame and a single updated_through
ARCHIVE_START = datetime(2025, 10, 1, tzinfo=timezone.utc)  # before the first NISAR RSLC
PRODUCT_DAYS = 120  # kept for non-RSLC products; the app shows the last 90
PAGE_SIZE = 2000
CACHE = Path(__file__).resolve().parent / "cache" / "granule_index.json"
_NAME = re.compile(r"<name>([^<]+)</name>")


def frame_key(track, direction, frame):
    return f"{track:03d}_{direction}_{frame:03d}"


def granule_names(session, collection, **filters):
    """Yield granule names from CMR's compact XML references, following CMR-Search-After paging."""
    params = {"collection_concept_id": collection, "page_size": PAGE_SIZE, "sort_key": "start_date", **filters}
    headers = {}
    while True:
        r = session.get(CMR_GRANULES_XML, params=params, headers=headers, timeout=300)
        r.raise_for_status()
        names = _NAME.findall(r.text)
        if names:
            print(f"  {collection}: page through {names[-1][-60:-25]}", flush=True)
        yield from names
        after = r.headers.get("CMR-Search-After")
        if len(names) < PAGE_SIZE or not after:
            return
        headers["CMR-Search-After"] = after


def _rank(g):
    return (g["full_frame"], g["crid"], g["counter"])


def add(index, name, quality=VALIDATED):
    """Record one granule.

    index[frame][quality][product][cycle] = RSLC name, or YYYYMMDD for other products.
    """
    g = parse(name)
    if not g or g["pipeline"] != "PR":
        return
    product = g["product"]
    key = frame_key(g["track"], g["dir"], g["frame"])
    frame = index.setdefault(key, {}).setdefault(quality, {}).setdefault(product, {})
    if g.get("cycle2") is not None:  # pair product: belongs to its secondary acquisition
        cycle, when = g["cycle2"], g["sec_start"]
    else:
        cycle, when = g["cycle"], g["start"]
    cycle = str(cycle)
    if product == "RSLC":
        # Reprocessing leaves several granules per acquisition, and a frame split across two
        # datatakes yields two partial ones: prefer full frames, then the latest CRID and counter
        old = parse(frame[cycle]) if cycle in frame else None
        if not old or _rank(g) > _rank(old):
            frame[cycle] = name
    else:
        frame[cycle] = f"{when:%Y%m%d}"


def merged(frame):
    """{product: {cycle: value}} with validated entries over provisional ones, and the set of
    products whose latest cycle is only provisional."""
    val, prov = frame.get(VALIDATED, {}), frame.get(PROVISIONAL, {})
    products, provisional = {}, set()
    for p in sorted(set(val) | set(prov)):
        cycles = {**prov.get(p, {}), **val.get(p, {})}
        if not cycles:
            continue
        products[p] = cycles
        latest = max(cycles, key=int)
        if latest not in val.get(p, {}):
            provisional.add(p)
    return products, provisional


def frame_summary(frame):
    """Compact per-frame properties for the web app (see snapshot_rop.py)."""
    products, provisional = merged(frame)
    rslc = sorted((parse(n) for n in products.get("RSLC", {}).values()), key=lambda g: g["start"], reverse=True)
    if not rslc:
        return {"ref_start": None, "last_mode": None, "last_pol": None, "latest_rslc": None, "acq": None,
                "products": None, "provisional": None}
    # Reference for timing and mode: the latest full frame (partial frames start late or early)
    ref = next((g for g in rslc if g["full_frame"]), rslc[0])
    return {
        "ref_start": f"{ref['start']:%Y-%m-%dT%H:%M:%SZ}",
        "last_mode": ref["mode"],  # filename codes, e.g. "4005" / "DHDH"
        "last_pol": ref["pol"],
        "latest_rslc": rslc[0]["name"],
        # Every acquisition, newest first: "YYYYMMDDTHHMMSS MODE POL F|P;..."
        "acq": ";".join(f"{g['start']:%Y%m%dT%H%M%S} {g['mode']} {g['pol']} {g['coverage']}" for g in rslc),
        # Recent acquisition dates that produced each other product type
        "products": json.dumps(
            {p: ",".join(sorted(c.values(), reverse=True)) for p, c in products.items() if p != "RSLC"},
            separators=(",", ":"),
        ),
        # Product types whose latest granule here is provisional ("RSLC" also picks the browse path)
        "provisional": ",".join(sorted(provisional)),
    }


def prune(index, now):
    cutoff = f"{now - timedelta(days=PRODUCT_DAYS):%Y%m%d}"
    for frame in index.values():
        for product, cycles in (pc for bucket in frame.values() for pc in bucket.items()):
            if product != "RSLC":
                for cycle in [c for c, day in cycles.items() if day < cutoff]:
                    del cycles[cycle]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--full", action="store_true", help="rebuild from scratch instead of updating")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    cache = {} if args.full or not CACHE.exists() else load_cache()
    index = cache.get("frames", {})
    marks = cache.get("collections", {})  # concept ID -> updated through (ISO time)
    session = http.session()
    counts = defaultdict(int)

    for product, by_quality in COLLECTIONS.items():
        for quality, collection in by_quality.items():
            if collection in marks:
                # A day of overlap guards against clock skew and slow CMR ingestion
                since = datetime.fromisoformat(marks[collection]) - timedelta(days=1)
                filters = {"updated_since": f"{since:%Y-%m-%dT%H:%M:%SZ}"}
            else:  # first run for this collection: backfill
                start = ARCHIVE_START if product == "RSLC" else now - timedelta(days=PRODUCT_DAYS)
                filters = {"temporal": f"{start:%Y-%m-%dT%H:%M:%SZ},"}
            for name in granule_names(session, collection, **filters):
                add(index, name, quality)
                counts[product, quality] += 1
            marks[collection] = now.isoformat(timespec="seconds")
            print(f"{product} {quality}: {counts[product, quality]} granules", flush=True)

    prune(index, now)
    CACHE.parent.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps({
        "format": CACHE_FORMAT,
        "updated_through": now.isoformat(timespec="seconds"),
        "collections": marks,
        "frames": index,
    }))
    print(f"{len(index)} frames indexed in {CACHE}")


def load_cache():
    """Read the cache, upgrading format 1 (everything came from the provisional collections)."""
    cache = json.loads(CACHE.read_text())
    if cache.get("format", 1) == 1:
        cache["frames"] = {k: {PROVISIONAL: v} for k, v in cache.get("frames", {}).items()}
        cache["collections"] = {
            q[PROVISIONAL]: cache["updated_through"] for q in COLLECTIONS.values() if "updated_through" in cache
        }
        cache["format"] = CACHE_FORMAT
    return cache


if __name__ == "__main__":
    main()
