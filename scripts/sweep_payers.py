"""Run many payers and tabulate what actually happened to each.

Why this exists
---------------
The previous sweep reported 4 working / 11 not working / 40 timed out, and
that table could not be acted on. "Timed out" was not a finding about the
payer -- it was a finding about the harness, which killed each run at 150s and
threw away whatever it had found. Runs that were 90% done and runs that never
resolved a hostname landed in the same bucket.

This harness inverts the relationship. The *run* owns its clock (``--deadline``),
so it lands and writes its results rather than being killed, and the harness
only records the verdict the run reached about itself. A row here therefore
always names a cause an operator can act on:

    WORKING       formulary URL and drug rows
    URL_ONLY      URL found; drug extraction not requested
    PARTIAL       some plans resolved, others not
    NOT_IN_AREA   the payer sells nothing in this ZIP -- correct, not a failure
    BLOCKED       bot mitigation refused us; an API adapter is the fix
    NO_DOCUMENT   site reached, no drug list on it -- seeds are probably stale
    NO_DRUG_DATA  document found but unparseable -- a parser bug
    QA_FAILED     rows extracted but rejected by the quality gate
    BUDGET_SPENT  genuinely ran out of time -- raise --deadline
    NO_BROWSER    Chromium missing

Usage
-----
    python scripts/sweep_payers.py                      # every known payer
    python scripts/sweep_payers.py --payers Humana Aetna Cigna
    python scripts/sweep_payers.py --deadline 180 --workers 4

Each payer is given a ZIP inside its own service area where one is known, so
regional payers are not tested against a New York ZIP they were never going to
serve -- which is what produced 22 spurious failures last time.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

from formularyone.discovery.registry import get_registry  # noqa: E402
from formularyone.outcome import EXPECTED, Status  # noqa: E402

# One ZIP per state, used to place a regional payer inside its own footprint.
STATE_ZIP = {
    "AL": "35203", "AK": "99501", "AZ": "85004", "AR": "72201", "CA": "90012",
    "CO": "80202", "CT": "06103", "DE": "19801", "DC": "20001", "FL": "33130",
    "GA": "30303", "HI": "96813", "ID": "83702", "IL": "60601", "IN": "46204",
    "IA": "50309", "KS": "66603", "KY": "40202", "LA": "70112", "ME": "04101",
    "MD": "21201", "MA": "02108", "MI": "48226", "MN": "55101", "MS": "39201",
    "MO": "63101", "MT": "59601", "NE": "68102", "NV": "89101", "NH": "03301",
    "NJ": "07102", "NM": "87501", "NY": "10001", "NC": "27601", "ND": "58501",
    "OH": "43215", "OK": "73102", "OR": "97204", "PA": "19107", "RI": "02903",
    "SC": "29201", "SD": "57501", "TN": "37203", "TX": "75201", "UT": "84111",
    "VT": "05601", "VA": "23219", "WA": "98104", "WV": "25301", "WI": "53703",
    "WY": "82001",
}
DEFAULT_ZIP = "10001"


def cms_zip_for(payer) -> "str | None":
    """A ZIP in the county where CMS lists the MOST plans for this payer.

    The state-capital ZIP below is only a fallback: a payer can sell in a state
    and still sell nothing in its capital's county (Capital Blue Cross is
    central Pennsylvania, not Philadelphia), which turns a correct answer into
    a spurious NOT_IN_AREA -- or, before the county fix, a state-wide roster
    of plans not sold in the ZIP at all.
    """
    try:
        import formulary_scraper as scraper
        from formularyone.config import get_settings
        from formularyone.db import Store
        from formularyone.geo import get_geo
        store = Store(get_settings().dsn)
        rows = scraper._query_plans(store, payer, get_settings().plan_year, {},
                                    registry=get_registry())
        uids = [r["plan_uid"] for r in rows]
        if not uids:
            return None
        marks = ",".join("?" for _ in uids)
        best = store.query(
            f"SELECT county_fips, COUNT(*) AS n FROM plan_geo WHERE plan_uid IN ({marks}) "
            f"AND length(county_fips) = 5 GROUP BY county_fips ORDER BY n DESC LIMIT 1", uids)
        if not best:
            return None
        fips = best[0]["county_fips"]
        geo = get_geo()
        for zip5, entries in geo.zip_to_counties.items():
            if any(e.get("county_fips") == fips for e in entries):
                return zip5
    except Exception:  # noqa: BLE001 - fall back to the state table
        return None
    return None


def zip_for(payer) -> str:
    """A ZIP this payer actually serves, so NOT_IN_AREA is never spurious.

    39 of 55 known payers are regional. Testing all of them against a New York
    ZIP is what produced most of the last sweep's "failures": the software was
    right, the question was wrong. The home market comes from the registry
    (first state in payers.yaml), not from a guess here.
    """
    try:
        home = payer.home_state()
    except Exception:
        home = None
    if home and STATE_ZIP.get(home):
        return STATE_ZIP[home]
    try:
        for state in payer.service_area() or []:
            zip5 = STATE_ZIP.get((state or "").upper())
            if zip5:
                return zip5
    except Exception:
        pass
    return DEFAULT_ZIP


def run_one(payer, args, out_root: Path) -> dict:
    out_dir = out_root / payer.payer_id
    out_dir.mkdir(parents=True, exist_ok=True)
    zip5 = args.zip or cms_zip_for(payer) or zip_for(payer)
    cmd = [sys.executable, "-u", str(REPO / "formulary_scraper.py"),
           "--payer", payer.name, "--zip", zip5, "--yes",
           "--deadline", str(args.deadline),
           "--max-docs", str(args.max_docs),
           "--out", str(out_dir)]
    if args.no_roster:
        cmd.append("--no-roster")
    if not args.drugs:
        cmd.append("--no-drugs")

    started = time.time()
    # The harness timeout is the run's own budget plus slack, not a shorter
    # guillotine: the whole point is that the run gets to land.
    hard_limit = args.deadline * 1.6 + 60
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=hard_limit, cwd=str(REPO),
                              encoding="utf-8", errors="replace")
        killed = False
        tail = (proc.stdout or "")[-1500:]
    except subprocess.TimeoutExpired:
        killed, tail = True, ""
    elapsed = time.time() - started

    status_file = out_dir / "run_status.json"
    verdict = {}
    if status_file.exists():
        try:
            verdict = json.loads(status_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    return {
        "payer": payer.name,
        "payer_id": payer.payer_id,
        "zip": zip5,
        # A killed run means the budget did not hold -- that is a bug in us,
        # not a fact about the payer, so it is labelled distinctly.
        "status": ("HARNESS_KILL" if killed
                   else verdict.get("status") or "NO_STATUS"),
        "urls": verdict.get("urls", 0),
        "rows": verdict.get("rows", 0),
        "seconds": round(elapsed, 1),
        "reason": verdict.get("reason", ""),
        "tail": "" if not killed else tail,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--payers", nargs="*", help="Payer names (default: all known)")
    ap.add_argument("--limit", type=int, default=0, help="Only the first N payers")
    ap.add_argument("--deadline", type=float, default=600.0,
                    help="Per-run wall-clock budget in seconds (default 600, "
                         "matching FORMULARYONE_DEADLINE's own default -- the "
                         "7 `browser_priority` payers only ever succeeded at "
                         "600s; a shorter default here would report them as "
                         "BUDGET_SPENT even though the software is working "
                         "as designed)")
    ap.add_argument("--workers", type=int, default=1,
                    help="Payers to run in parallel (default 1: the 6-way "
                         "parallel sweep of 2026-09-15 got the machine's "
                         "outbound traffic blocked; raise only with approval)")
    ap.add_argument("--max-docs", type=int, default=3)
    ap.add_argument("--zip", help="Force one ZIP for every payer")
    ap.add_argument("--drugs", action="store_true",
                    help="Also extract drug rows (slower, and the real test)")
    ap.add_argument("--no-roster", action="store_true", default=False,
                    help="Skip the CMS plan roster (default OFF: without it a run "
                         "cannot know which plans are sold in the ZIP, which is "
                         "the question being tested)")
    ap.add_argument("--out", default="sweep_output")
    args = ap.parse_args(argv)

    registry = get_registry()
    everything = list(registry)
    if args.payers:
        wanted = {n.lower() for n in args.payers}
        payers = [p for p in everything
                  if p.name.lower() in wanted or p.payer_id.lower() in wanted]
        missing = wanted - {p.name.lower() for p in payers} - {
            p.payer_id.lower() for p in payers}
        for name in sorted(missing):
            print(f"!! unknown payer: {name}")
    else:
        payers = everything
    if args.limit:
        payers = payers[: args.limit]

    out_root = Path(args.out)
    out_root.mkdir(parents=True, exist_ok=True)
    print(f"sweeping {len(payers)} payer(s), {args.deadline:.0f}s budget each, "
          f"{args.workers} at a time\n")

    results = []
    started = time.time()
    with cf.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(run_one, p, args, out_root): p for p in payers}
        for i, future in enumerate(cf.as_completed(futures), 1):
            row = future.result()
            results.append(row)
            flag = " " if row["status"] in EXPECTED else "!"
            print(f"{flag} [{i:>3}/{len(payers)}] {row['payer'][:34]:<34} "
                  f"{row['status']:<13} {row['urls']:>3} url "
                  f"{row['rows']:>7} rows  {row['seconds']:>6.1f}s")

    results.sort(key=lambda r: (r["status"], r["payer"]))
    (out_root / "sweep_results.json").write_text(
        json.dumps(results, indent=2), encoding="utf-8")

    counts = Counter(r["status"] for r in results)
    total = len(results)
    print("\n" + "=" * 72)
    print(f"{total} payer(s) in {time.time() - started:.0f}s")
    print("=" * 72)
    for status, n in counts.most_common():
        mark = "ok " if status in EXPECTED else "   "
        print(f"{mark} {status:<15} {n:>4}  {n / total * 100:>5.1f}%")
    good = sum(n for s, n in counts.items() if s in EXPECTED)
    print("-" * 72)
    print(f"    behaving correctly {good}/{total} ({good / total * 100:.1f}%)")
    if counts.get("HARNESS_KILL"):
        print(f"!!  {counts['HARNESS_KILL']} run(s) blew past their own budget -- "
              f"that is a bug in the deadline plumbing, not in the payer")
    print(f"\nfull results: {out_root / 'sweep_results.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
