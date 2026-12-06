"""When the payer's own site yields nothing, ask the government instead.

The platform already had the *pieces* of a compliant government path --
``sources/cms_part_d.py`` ingests CMS's full Part D formulary content keyed by
``FORMULARY_ID``, ``sources/marketplace.py`` ingests the ACA machine-readable
regime -- and round 3 wired up a *pre*-check (``split_puf_satisfied``) that
skips discovery for any plan whose drug rows are already sitting in the local
database.

What was missing is the other half, and it is the half that matters for a
payer that cannot be scraped at all. The pre-check only fires when the PUF has
already been ingested for that formulary; if it has not, the run proceeds to
the discovery ladder, hits Akamai or a stale seed or a JS wall, and exits
BLOCKED / NO_DOCUMENT / BUDGET_SPENT having written nothing -- even though CMS
publishes that plan's drug list, monthly, for free, with no bot wall in front
of it. The government copy was always available; nothing ever went and got it.

So this module runs *after* discovery has failed. It looks at the plans that
came back empty, and for each one that carries a CMS ``formulary_id`` it will,
once per run, pull and ingest the Part D PUF and then hand back real
drug-level rows. A bot-walled payer stops being a dead end and becomes a payer
served from CMS's own filing.

Two deliberate design choices:

*Government sources only.* The lookup is restricted to
``GOVERNMENT_DRUG_SOURCES``; rows this tool scraped itself in an earlier run
are excluded. Otherwise a payer's own stale scrape would look like
"government-covered" and the check would be circular -- the same trap
``split_puf_satisfied`` was careful to avoid.

*Ingestion is injected, not constructed here.* The caller passes a zero-arg
callable that performs the PUF sync. That keeps this module free of any
opinion about how sources are wired together, lets the whole thing be tested
offline with a fake, and -- the practical reason -- means one expensive
multi-hundred-megabyte download can never happen twice in a run.

How much this can actually cover, from CMS's own 2026 methodology document:
the PUF includes every local MA-PD (``CONTRACT_ID`` starting ``H``), regional
MA-PD (``R``) and standalone PDP (``S``) contract, and excludes only
"Non-Part D Plans, National PACE Plans, Employer Sponsored Plans,
Demonstration Plans". So for Medicare Part D this is not a partial mitigation
-- it is close to the whole universe, which is why it is worth reaching for
before giving up on a payer. The real gap is **employer group plans (EGWP)**,
which are excluded from the PUF and therefore remain scrape-only.

One consequence of how the PUF is keyed, which is easy to get wrong: plans are
identified by ``CONTRACT_ID`` + ``PLAN_ID`` + ``SEGMENT_ID``, and it is the
PUF's own plan-information table that maps those to a ``FORMULARY_ID``. On a
database that has never ingested the PUF, the in-memory :class:`Plan` objects
therefore have **no** ``formulary_id`` -- so a naive fallback would sync the
PUF, still find no key to look up by, and report nothing despite having just
downloaded the answer. Hence ``refresh_formulary_ids``: after a sync, the
caller gets a chance to re-resolve the roster's formulary ids from the
now-populated store before the second lookup.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

__all__ = ["GOVERNMENT_DRUG_SOURCES", "FallbackResult", "government_fallback"]

#: Sources whose drug rows come from a government filing rather than from this
#: tool's own scrape of a payer's website. Kept identical to the tuple
#: ``formulary_scraper`` uses for the pre-check so the two halves of the
#: government path can never disagree about what "government" means.
GOVERNMENT_DRUG_SOURCES = ("cms_part_d_puf", "cms_marketplace_puf", "aca_mrf")


@dataclass
class FallbackResult:
    """What the government path managed to supply."""

    rows: List[Dict[str, Any]] = field(default_factory=list)
    #: Plans that still have nothing, even after the fallback.
    uncovered: int = 0
    #: True if a PUF had to be fetched and ingested during this run.
    ingested: bool = False
    notes: List[str] = field(default_factory=list)

    @property
    def covered(self) -> int:
        return len(self.rows)

    @property
    def drug_rows(self) -> int:
        return sum(len(r.get("_gov_records") or ()) for r in self.rows)

    def __bool__(self) -> bool:
        return bool(self.rows)


def _row_for(plan: Any, records: Sequence[Any], payer: Any,
             geo_info: Dict[str, Optional[str]], zip5: Optional[str],
             source: str) -> Dict[str, Any]:
    """One plan-level output row, shaped exactly like a discovered one.

    There is no ``formulary_url`` because there is no document -- the drug rows
    came from a CMS filing, not from a PDF -- and that absence is meaningful
    downstream: ``scrub_unreliable_urls`` must not mistake "no URL by design"
    for "wrong page", which is why ``document_kind`` is set to ``structured``
    and ``extract_status`` says where the data came from.
    """
    geo = plan.geo[0] if getattr(plan, "geo", None) else None
    key = getattr(plan, "key", None)
    return {
        "payer_name": getattr(plan, "payer_name", None) or payer.name,
        "plan_name": getattr(plan, "plan_name", "") or "",
        "plan_type": getattr(plan, "plan_type", "") or "",
        "contract_id": getattr(key, "contract_id", "") or "",
        "plan_id": getattr(key, "plan_id", "") or "",
        "segment_id": getattr(key, "segment_id", "") or "",
        "plan_year": getattr(key, "plan_year", None),
        "state": (geo.state_code if geo else geo_info.get("state_code")) or "",
        "county": (geo.county_name if geo else geo_info.get("county_name")) or "",
        "zip_code": zip5 or "",
        "formulary_id": plan.formulary_id or "",
        "formulary_url": "",
        "url_confidence": "",
        "url_method": source,
        "verified": True,
        "drug_record_count": len(records),
        "document_sha256": "",
        "document_kind": "structured",
        "extract_status": (
            "ok -- from CMS's own filing after the payer's site yielded "
            "nothing; no document to parse"
        ),
        "_gov_records": list(records),
    }


def government_fallback(
    store: Any,
    plans: Sequence[Any],
    payer: Any,
    geo_info: Optional[Dict[str, Optional[str]]] = None,
    zip5: Optional[str] = None,
    *,
    ingest_part_d: Optional[Callable[[], Any]] = None,
    refresh_formulary_ids: Optional[Callable[[Sequence[Any]], Any]] = None,
    sources: Sequence[str] = GOVERNMENT_DRUG_SOURCES,
) -> FallbackResult:
    """Try to serve ``plans`` from a government filing.

    ``plans`` should be the plans discovery failed to resolve. Pass
    ``ingest_part_d`` to allow one on-demand PUF sync when the local database
    has nothing on file yet; omit it to run purely against what is already
    ingested (which is what the offline tests do, and what ``--no-puf-fetch``
    gives an operator who does not want a large download mid-run).

    ``refresh_formulary_ids`` is called with the roster after a sync, so a
    plan that had no ``formulary_id`` before the PUF was ingested can acquire
    one from it and still be served. Without it, a first-ever run on an empty
    database downloads the answer and then fails to look it up.
    """
    geo_info = geo_info or {}
    result = FallbackResult()

    def keys_for(candidates: Sequence[Any]) -> List[str]:
        return sorted({p.formulary_id for p in candidates
                       if getattr(p, "formulary_id", None)})

    ids = keys_for(plans)
    counts = store.drug_record_counts(ids, sources=tuple(sources)) if ids else {}

    # Nothing usable on file. One sync, at most, per run -- the caller's
    # callable is responsible for the actual download. Note this fires when
    # there are no keys at all, too: on a fresh database that is the *normal*
    # state, and it is exactly the case the sync exists to repair.
    if not any(counts.get(i) for i in ids) and ingest_part_d is not None:
        try:
            ingest_part_d()
            result.ingested = True
            if refresh_formulary_ids is not None:
                try:
                    refresh_formulary_ids(plans)
                except Exception as exc:
                    result.notes.append(
                        f"Could not re-resolve formulary ids after the sync: {exc}")
            ids = keys_for(plans)
            counts = store.drug_record_counts(ids, sources=tuple(sources)) if ids else {}
        except Exception as exc:  # a failed download must not fail the run
            result.notes.append(f"CMS Part D PUF sync failed: {exc}")

    if not ids:
        result.uncovered = len(plans)
        if plans:
            result.notes.append(
                "No plan in this roster carries a CMS formulary_id, so there "
                "is no key to look up a government filing by. Employer group "
                "plans (EGWP) are excluded from the Part D PUF by CMS and "
                "will never have one."
            )
        return result

    for plan in plans:
        fid = getattr(plan, "formulary_id", None)
        if not fid or not counts.get(fid):
            result.uncovered += 1
            continue
        records = store.get_drug_records(fid, sources=tuple(sources))
        if not records:
            result.uncovered += 1
            continue
        source = "cms_part_d_puf"
        first = records[0]
        got = getattr(first, "source_system", None) or getattr(first, "source", None)
        if got in sources:
            source = got
        result.rows.append(
            _row_for(plan, records, payer, geo_info, zip5,
                     f"{source} (fallback)")
        )

    if result.rows:
        result.notes.append(
            f"{len(result.rows)} plan(s) served from CMS's own filing after "
            f"the payer's site produced nothing."
        )
    return result
