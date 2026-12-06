"""Build the bundled ZIP -> county and county-name -> FIPS crosswalks.

Why this exists: the plan roster for "payer X in ZIP Y" is only as good as the
ZIP -> county step. The shipped ``data/geo/zip_county.csv`` held 4 rows, so for
almost every ZIP the run fell back to two live APIs (zippopotam.us, FCC) and,
when those were unreachable, to a *state-wide* roster -- which is how a ZIP in
one county came back with plans from every county in the state, or with the
single synthetic "document-only" plan when the state was unknown too.

It also broke the CMS Landscape ingest itself: the Landscape file names
counties but carries no FIPS code, the name -> FIPS lookup only knew 4
counties, and ``plan_geo``'s key is (plan, state, county_fips) -- so every
county of a plan in a state collapsed onto ONE row with county_fips = ''.

Both CSVs written here are derived from public-domain U.S. Census / USPS
facts (county FIPS codes and ZIP primary counties), taken from two pip
packages at *build* time only -- neither is a runtime dependency:

    pip install zipcodes addfips
    python scripts/build_geo_crosswalk.py

Outputs (bundled with the package, loaded by ``formularyone.geo``):
    formularyone/geodata/county_fips.csv    county_fips,state,county_name
    formularyone/geodata/zip_county.csv.gz  zip,county_fips,state,city,county_name,res_ratio
"""
from __future__ import annotations

import csv
import gzip
import io
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from formularyone.geo import STATE_FIPS, norm_county  # noqa: E402

OUT = HERE / "formularyone" / "geodata"


def main() -> int:
    import addfips  # build-time only
    import zipcodes  # build-time only

    data_dir = Path(os.path.dirname(addfips.__file__)) / "data"
    counties = []
    with open(data_dir / "counties_2020.csv", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            fips = row["statefp"].zfill(2) + row["countyfp"].zfill(3)
            state = STATE_FIPS.get(row["statefp"].zfill(2))
            if not state:
                continue
            counties.append((fips, state, row["name"].strip()))
    counties.sort()
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / "county_fips.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["county_fips", "state", "county_name"])
        w.writerows(counties)

    index = {}
    for fips, state, name in counties:
        index.setdefault((state, norm_county(name)), fips)
        index.setdefault((state, norm_county(name, keep_city=False)), fips)

    rows, missing = [], 0
    for z in zipcodes.list_all():
        state, county = z.get("state"), z.get("county")
        if not county or not state:
            missing += 1
            continue
        fips = (index.get((state, norm_county(county)))
                or index.get((state, norm_county(county, keep_city=False))))
        if not fips:
            missing += 1
            continue
        rows.append((z["zip_code"], fips, state, (z.get("city") or "").title(),
                     county, "1"))
    rows.sort()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["zip", "county_fips", "state", "city", "county_name", "res_ratio"])
    w.writerows(rows)
    with gzip.open(OUT / "zip_county.csv.gz", "wt", encoding="utf-8", newline="") as fh:
        fh.write(buf.getvalue())
    print(f"{len(counties)} counties, {len(rows)} ZIPs mapped, {missing} ZIPs without a county")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
