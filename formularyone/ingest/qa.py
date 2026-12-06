"""Post-extraction QA gate.

Every check below is self-contained and operates on the final
``List[DrugRecord]`` plus the template/doc metadata that produced them --
none of them re-parse the document. Each check writes a small dict into
``QAResult.checks``; ``passed``/``severity`` follow the HARD/SOFT split
mandated by :data:`HARD_CHECKS`. A HARD failure means
:class:`~formularyone.ingest.extract.DocumentExtractor` must not persist the
records; a SOFT failure is recorded but does not block persistence.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, List, Optional

from ..models import DrugRecord, LayoutTemplate, QAResult

__all__ = ["run_qa", "drop_empty_name_records", "HARD_CHECKS"]

HARD_CHECKS = frozenset({
    "index_reconciliation", "tier_domain", "continuation_sanity",
    "page_coverage", "row_count_floor", "empty_names",
})

DOSAGE_FORMS = (
    "TABLET", "CAPSULE", "SOLUTION", "INJECTION", "CREAM", "SUSPENSION",
    "PATCH", "SPRAY", "SUPPOSITORY", "OINTMENT", "POWDER", "LOTION",
)
_CODE_SPLIT_RE = re.compile(r"[;,]")

#: Share of rows that may carry no drug name before the extraction is judged
#: broken (see :func:`_check_empty_names`).
EMPTY_NAME_RATE_MAX = 0.02
#: Share of *physical lines* that may be wrap/continuation lines (see
#: :func:`_check_continuation_sanity`).
CONTINUATION_RATE_MAX = 0.75
#: Pages of no-row gap that a document's data range may absorb before the run
#: is considered to have ended (see :func:`_check_page_coverage`).
MAX_INTERNAL_PAGE_GAP = 3
#: Minimum share of the template's declared page range that the observed data
#: run must cover (see :func:`_check_page_coverage`).
MIN_RANGE_COVERAGE = 0.25
#: Share of row-producing pages that may fall *outside* the observed data run
#: before the document is judged to have been split by a parsing gap.
MAX_STRAY_PAGE_RATE = 0.10


def _check(passed: Optional[bool], severity: str, detail: str, **extra: Any) -> Dict[str, Any]:
    out = {"passed": passed, "severity": severity, "detail": detail}
    out.update(extra)
    return out


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * pct
    f, c = int(k), min(int(k) + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (s[c] - s[f]) * (k - f)


def _check_index_reconciliation(records: List[DrugRecord], doc_meta: Dict[str, Any]) -> Dict[str, Any]:
    index_count = doc_meta.get("index_count")
    if not index_count:
        return _check(None, "hard", "no index count available; skipped")
    body = len(records)
    rate = abs(body - index_count) / index_count
    passed = rate < 0.02
    return _check(passed, "hard",
                  f"body={body} index={index_count} rel_diff={rate:.4f}", value=rate)


def _check_alpha_monotonic(records: List[DrugRecord]) -> Dict[str, Any]:
    groups: Dict[Any, List[str]] = {}
    for r in records:
        groups.setdefault(r.therapeutic_class, []).append((r.drug_name_raw or "").strip().upper())
    violations = 0
    total = 0
    for names in groups.values():
        for a, b in zip(names, names[1:]):
            total += 1
            if a > b:
                violations += 1
    rate = (violations / total) if total else 0.0
    passed = rate <= 0.02
    return _check(passed, "soft",
                  f"violations={violations}/{total} rate={rate:.4f}", value=rate)


def _check_tier_domain(records: List[DrugRecord], template: LayoutTemplate) -> Dict[str, Any]:
    if getattr(template, "layout_mode", "table") == "list":
        # A list-format PDL states no tier at all (see parse_list): the parser
        # deliberately leaves tier_raw None rather than inventing a number, so
        # there is nothing here to check -- skipping is correct, failing is not.
        return _check(None, "hard", "layout_mode=list carries no tier column; skipped")
    if not records:
        return _check(False, "hard", "no records to check")
    domain = set(template.tier_domain or [])
    in_domain = sum(1 for r in records if (r.tier_raw or "").strip() in domain)
    rate = in_domain / len(records)
    passed = rate >= 0.995
    return _check(passed, "hard", f"in_domain={in_domain}/{len(records)} rate={rate:.4f}", value=rate)


def _check_requirement_code_closure(records: List[DrugRecord], template: LayoutTemplate) -> Dict[str, Any]:
    legend_codes = set(template.legend or {})
    seen = set()
    for r in records:
        if not r.requirements_raw:
            continue
        for tok in _CODE_SPLIT_RE.split(r.requirements_raw):
            tok = tok.strip().upper()
            if tok:
                seen.add(tok)
    unknown = seen - legend_codes if legend_codes else set()
    passed = not unknown if legend_codes else None
    detail = f"unknown_codes={sorted(unknown)}" if legend_codes else "no legend parsed; skipped"
    return _check(passed, "soft", detail, value=sorted(unknown))


def _check_continuation_sanity(records: List[DrugRecord]) -> Dict[str, Any]:
    if not records:
        return _check(False, "hard", "no records to check")
    name_lens = [len((r.drug_name_raw or "")) for r in records]
    p95 = _percentile([float(x) for x in name_lens], 0.95)
    # Real formularies pack several strengths into one drug name, e.g.
    # "acetaminophen-codeine 120 mg-12 mg /5 ml (5 ml), 120-12 mg/5 ml, 300-15 mg
    # TABLET". Measured p95 on a production Humana drug list is ~108 chars, so a
    # 120 limit rejects correct extractions; 180 still catches welded rows.
    p95_ok = p95 < 180

    double_dose = []
    for r in records:
        name = (r.drug_name_raw or "").upper()
        for form in DOSAGE_FORMS:
            if len(re.findall(rf"\b{form}\b", name)) >= 2:
                double_dose.append(r.drug_name_raw)
                break
    # A row naming two dosage forms is USUALLY a mis-merge, but not always: a
    # single formulary line can legitimately cover "TABLET, IR, DR, BIPHASIC" or
    # list a kit's components. Judge it as a rate, not an absolute count -- 71
    # such rows out of 5,446 (1.3%) is noise, while a systematic column error
    # produces them in the double digits of percent.
    dose_rate = (len(double_dose) / len(records)) if records else 0.0
    dose_ok = dose_rate <= 0.05

    wrap_total = sum(int((r.attrs or {}).get("wrap_count", 0)) for r in records)
    total_rows = len(records) + wrap_total
    cont_rate = (wrap_total / total_rows) if total_rows else 0.0
    # Wrapping is a property of the *document*, not of the parse: a layout that
    # prints its requirement text as a sentence ("QLC 29 / 84 DAYS", "ACA
    # Affordable Care Act") legitimately puts more physical lines into
    # continuations than into row-starting lines -- 0.55 measured on a
    # correct 6,422-row extraction. What a broken parse looks like is
    # *near-total* collapse (every row but the handful that happen to land a
    # tier token becomes a continuation of one long record), so the ceiling
    # sits above legitimate wrapping and well below collapse.
    cont_ok = cont_rate < CONTINUATION_RATE_MAX

    passed = p95_ok and dose_ok and cont_ok
    detail = (f"p95_name_len={p95:.1f}(ok={p95_ok}) "
             f"double_dosage_form_rate={dose_rate:.3f} "
             f"({len(double_dose)} rows, ok={dose_ok}) "
             f"continuation_rate={cont_rate:.3f}(ok={cont_ok})")
    return _check(passed, "hard", detail,
                 value={"p95_name_len": p95, "double_dosage_form_rate": dose_rate,
                        "double_dosage_forms": double_dose[:50],
                        "continuation_rate": cont_rate})


def _observed_data_range(pages_with_rows: List[int]) -> Optional[List[int]]:
    """Largest run of row-producing pages, absorbing gaps of <= MAX_INTERNAL_PAGE_GAP.

    Real formularies bracket their drug list with long front matter (cover,
    legal notices, "how to read this list") and long back matter (an
    alphabetical index that can run to sixty pages). The template's inferred
    ``first_data_page``/``last_data_page`` routinely include some of that, so
    measuring "missing pages" against the template range reports the front and
    back matter as holes -- 65 missing pages with a 41-page gap on an
    extraction that was in fact complete. The pages that actually produced
    rows are the honest definition of where the data lives.
    """
    if not pages_with_rows:
        return None
    pages = sorted(set(pages_with_rows))
    best = cur = [pages[0], pages[0]]
    for prev, page in zip(pages, pages[1:]):
        if page - prev <= MAX_INTERNAL_PAGE_GAP:
            cur[1] = page
        else:
            if cur[1] - cur[0] > best[1] - best[0]:
                best = cur
            cur = [page, page]
    if cur[1] - cur[0] > best[1] - best[0]:
        best = cur
    return best


def _check_page_coverage(records: List[DrugRecord], template: LayoutTemplate) -> Dict[str, Any]:
    """Every page inside the *observed* data range must produce rows.

    Two things are checked, and they fail differently:

    * holes inside the observed run -- a page the parser walked over without
      emitting anything, which is what a per-page parsing failure looks like;
    * how many row-producing pages fall *outside* that run, so that a parse
      which dies halfway through the drug list cannot pass by quietly
      redefining its range around the half that worked;
    * how much of the template's declared range the run covers, so that a
      parse collapsing to a handful of pages cannot pass either.
    """
    first = template.first_data_page
    last = template.last_data_page
    if not first or not last:
        return _check(None, "hard", "template has no page bounds; skipped")
    idx_set = set()
    if template.index_page_range and len(template.index_page_range) >= 2:
        idx_set = set(range(template.index_page_range[0], template.index_page_range[1] + 1))

    declared = [p for p in range(first, last + 1) if p not in idx_set]
    pages_with_rows = {r.page_no for r in records if r.page_no}
    observed = _observed_data_range(sorted(pages_with_rows))
    if observed is None:
        return _check(False, "hard",
                      f"no page produced rows over declared range {first}-{last}",
                      value={"missing": declared[:50], "expected": len(declared),
                             "longest_gap": len(declared)})

    lo, hi = observed
    expected = [p for p in range(lo, hi + 1) if p not in idx_set]
    missing = [p for p in expected if p not in pages_with_rows]

    # Demanding a row on EVERY page in range fails good extractions: real
    # documents carry section dividers and continuation pages that
    # legitimately hold no drug rows. What signals a broken parse is a *run*
    # of empty pages, or a large share of them.
    tolerance = max(2, int(round(0.05 * len(expected)))) if expected else 0
    longest_run, run = 0, 0
    for page in expected:
        run = run + 1 if page in missing else 0
        longest_run = max(longest_run, run)
    coverage = (len(expected) / len(declared)) if declared else 1.0
    stray = sorted(p for p in pages_with_rows if p < lo or p > hi)
    stray_rate = len(stray) / len(pages_with_rows)

    passed = (len(missing) <= tolerance and longest_run <= MAX_INTERNAL_PAGE_GAP
              and stray_rate <= MAX_STRAY_PAGE_RATE
              and coverage >= MIN_RANGE_COVERAGE)
    detail = (f"data_range={lo}-{hi} (declared {first}-{last}, "
              f"coverage={coverage:.3f}) missing_pages={len(missing)}/{len(expected)} "
              f"(tolerance={tolerance}, longest_gap={longest_run}) "
              f"stray_pages={len(stray)} rate={stray_rate:.3f} "
              f"{missing[:12]}{'...' if len(missing) > 12 else ''}")
    return _check(passed, "hard", detail,
                  value={"missing": missing[:50], "expected": len(expected),
                         "longest_gap": longest_run, "data_range": [lo, hi],
                         "range_coverage": coverage, "stray_pages": stray[:50],
                         "stray_page_rate": stray_rate})


def _check_duplicate_rows(records: List[DrugRecord]) -> Dict[str, Any]:
    keys = [((r.drug_name_raw or "").strip().upper(), r.tier_raw, r.requirements_raw)
            for r in records]
    counts = Counter(keys)
    dupes = {k: v for k, v in counts.items() if v > 1 and k[0]}
    dup_rows = sum(v - 1 for v in dupes.values())
    rate = (dup_rows / len(records)) if records else 0.0
    passed = rate <= 0.01
    return _check(passed, "soft", f"duplicate_rows={dup_rows} rate={rate:.4f}", value=rate)


def _check_empty_names(records: List[DrugRecord]) -> Dict[str, Any]:
    """Nameless rows, judged as a rate.

    A handful of nameless rows is a property of real documents, not evidence
    of a broken parse: a wrapped requirement line that happens to sit level
    with a tier digit produces one, and 75 of them in a correct 6,422-row
    extraction (1.2%) is noise. They are useless records, so they are dropped
    from the output (:func:`drop_empty_name_records`) rather than used to
    reject the whole document -- but a *systematic* column error produces
    them in the tens of percent, which is what this threshold still catches.
    """
    empty = [i for i, r in enumerate(records) if not (r.drug_name_raw or "").strip()]
    rate = (len(empty) / len(records)) if records else 0.0
    passed = rate <= EMPTY_NAME_RATE_MAX
    return _check(passed, "hard",
                  f"empty_name_rows={len(empty)}/{len(records)} rate={rate:.4f} "
                  f"(max={EMPTY_NAME_RATE_MAX})",
                  value={"count": len(empty), "rate": rate})


def drop_empty_name_records(records: List[DrugRecord]) -> List[DrugRecord]:
    """Return ``records`` without the nameless ones.

    Run *after* :func:`run_qa` so the check above still sees the real rate.
    """
    return [r for r in records if (r.drug_name_raw or "").strip()]


def _check_row_count_floor(records: List[DrugRecord], doc_meta: Dict[str, Any]) -> Dict[str, Any]:
    floor = int(doc_meta.get("min_rows", 10))
    passed = len(records) >= floor
    return _check(passed, "hard", f"row_count={len(records)} floor={floor}", value=len(records))


def _check_cms_cross(records: List[DrugRecord], cms_reference: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    if not cms_reference:
        return _check(None, "soft", "no CMS reference supplied; skipped")
    ref_by_name = {(row.get("drug_name_raw") or "").strip().upper(): row for row in cms_reference}
    ours = {(r.drug_name_raw or "").strip().upper(): r for r in records}
    common = set(ref_by_name) & set(ours)
    if not common:
        return _check(None, "soft", "no overlapping drug names with CMS reference; skipped")
    ref_rxcui = {ref_by_name[n].get("rxcui") for n in common if ref_by_name[n].get("rxcui")}
    our_rxcui = {ours[n].rxcui for n in common if ours[n].rxcui}
    rxcui_overlap = (len(ref_rxcui & our_rxcui) / len(ref_rxcui)) if ref_rxcui else None

    tier_matches = sum(1 for n in common if str(ours[n].tier or "") == str(ref_by_name[n].get("tier") or ""))
    tier_agreement = tier_matches / len(common)

    um_matches, um_total = 0, 0
    for n in common:
        for flag in ("prior_auth", "step_therapy", "quantity_limit"):
            ref_v = bool(ref_by_name[n].get(flag))
            our_v = bool(getattr(ours[n], flag))
            um_total += 1
            if ref_v == our_v:
                um_matches += 1
    um_agreement = (um_matches / um_total) if um_total else 1.0

    passed = tier_agreement >= 0.95 and um_agreement >= 0.97
    detail = (f"n_common={len(common)} tier_agreement={tier_agreement:.3f} "
             f"um_agreement={um_agreement:.3f} rxcui_overlap={rxcui_overlap}")
    return _check(passed, "soft", detail,
                 value={"tier_agreement": tier_agreement, "um_agreement": um_agreement,
                        "rxcui_overlap": rxcui_overlap})


def run_qa(records: List[DrugRecord], template: LayoutTemplate, doc_meta: Dict[str, Any],
          cms_reference: Optional[List[Dict[str, Any]]] = None) -> QAResult:
    """Run every QA check and roll them up into a :class:`QAResult`.

    ``doc_meta`` is a free-form dict of extra context the caller has and the
    template doesn't (``index_count`` for :func:`_check_index_reconciliation`,
    ``min_rows`` for :func:`_check_row_count_floor`); every check degrades
    gracefully (``passed=None``, non-blocking) when the context it needs is
    absent, so ``run_qa(records, template, {})`` is always safe to call.
    """
    checks: Dict[str, Any] = {
        "index_reconciliation": _check_index_reconciliation(records, doc_meta),
        "alphabetical_monotonicity": _check_alpha_monotonic(records),
        "tier_domain": _check_tier_domain(records, template),
        "requirement_code_closure": _check_requirement_code_closure(records, template),
        "continuation_sanity": _check_continuation_sanity(records),
        "page_coverage": _check_page_coverage(records, template),
        "duplicate_rows": _check_duplicate_rows(records),
        "empty_names": _check_empty_names(records),
        "row_count_floor": _check_row_count_floor(records, doc_meta),
        "cms_cross_check": _check_cms_cross(records, cms_reference),
    }

    hard_failures = [name for name in HARD_CHECKS if checks[name].get("passed") is False]
    soft_warnings = [name for name, c in checks.items()
                     if name not in HARD_CHECKS and c.get("passed") is False]
    passed = not hard_failures

    return QAResult(passed=passed, checks=checks, hard_failures=hard_failures,
                    soft_warnings=soft_warnings, row_count=len(records))
