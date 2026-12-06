"""One output row per plan sold in the ZIP -- with the document that is *its own*.

Before this module, the plans CSV was assembled from whatever each channel
returned, and two things went wrong the moment the browser agent found
anything:

* every CMS roster plan that had no document yet was **dropped** from the
  output (only rows with a URL survived), so "payer + ZIP" came back as the
  handful of plans that happened to get a document -- often one;
* every plan card the agent saw on the site was given **the single best
  document** of the run, i.e. some other plan's formulary, labelled verified.

`merge_plan_rows` fixes both. The CMS roster is the spine: every plan the
payer sells in the ZIP gets exactly one row, whether or not anything was
found for it, and a document is attached to a plan only on evidence -- its
contract-plan id, or an unambiguous plan-name match. Documents that match no
roster plan are kept as their own clearly-labelled rows, never smeared across
plans they were not found for.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

#: Minimum plan-name similarity (0-100) to attach a document by name alone.
NAME_MATCH_MIN = 90

_TOKEN_RE = re.compile(r"([HRS]\d{4})\s*[-_ ]?\s*(\d{3})", re.I)


def row_token(row: Dict[str, Any]) -> Optional[str]:
    contract = (row.get("contract_id") or "").strip().upper()
    plan = str(row.get("plan_id") or "").strip()
    if contract and plan:
        return f"{contract}-{plan.zfill(3)}"
    match = _TOKEN_RE.search(f"{row.get('plan_name') or ''}")
    return f"{match.group(1).upper()}-{match.group(2)}" if match else None


def _has_answer(row: Dict[str, Any]) -> bool:
    return bool(row.get("formulary_url") or row.get("drug_record_count"))


def _name_key(text: Optional[str]) -> str:
    text = (text or "").lower()
    text = re.sub(r"\(.*?\)", " ", text)          # "(HMO)", "(PPO)" noise
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = re.sub(r"\b(20\d{2}|plan|medicare|the)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    try:
        from rapidfuzz import fuzz
        return float(fuzz.token_set_ratio(a, b))
    except Exception:  # noqa: BLE001 - rapidfuzz is optional here
        ta, tb = set(a.split()), set(b.split())
        return 100.0 * len(ta & tb) / max(1, len(ta | tb))


def _unique_name_match(name: str, candidates: Sequence[Tuple[str, str]]) -> Optional[str]:
    """The one roster token whose plan name matches `name`; None if 0 or >1 do."""
    key = _name_key(name)
    if len(key) < 6:
        return None
    scored = [(tok, _similarity(key, _name_key(cand))) for tok, cand in candidates]
    good = [(tok, score) for tok, score in scored if score >= NAME_MATCH_MIN]
    if not good:
        return None
    good.sort(key=lambda pair: -pair[1])
    if len(good) > 1 and good[0][1] - good[1][1] < 5:
        return None                               # ambiguous: do not guess
    return good[0][0]


_ANSWER_FIELDS = ("formulary_url", "url_confidence", "url_method", "verified",
                  "drug_record_count", "document_sha256", "document_kind",
                  "extract_status")


def merge_plan_rows(roster_rows: Iterable[Dict[str, Any]],
                    found_rows: Iterable[Dict[str, Any]],
                    also_for: Optional[Dict[str, List[str]]] = None,
                    site_plans: Iterable[Any] = (),
                    also_names: Optional[Dict[str, List[str]]] = None,
                    accept: Optional[Callable[[Dict[str, Any], Dict[str, Any]],
                                              Optional[str]]] = None,
                    extras_out: Optional[List[Dict[str, Any]]] = None
                    ) -> List[Dict[str, Any]]:
    """Merge document rows into the roster. Returns the final plan rows.

    Args:
        roster_rows: one row per CMS plan (static discovery, CMS PUF and
            government-fallback rows; duplicates of one plan are collapsed,
            keeping the one with an answer).
        found_rows: one row per document the browser agent / payer API found.
        also_for: ``{formulary_url: [tokens]}`` -- other plans whose own page
            linked the same document.
        also_names: ``{formulary_url: [plan names]}`` -- other plans (known
            only by name, e.g. a plan picker's options) the same document was
            served for; attached by unambiguous name match only.
        accept: ``(roster_row, document_row) -> reason | None`` -- a last check
            per plan (a PDP formulary shared onto an MA plan is refused here,
            with the reason recorded on that plan's row).
        extras_out: when given, documents that match no roster plan are put
            here instead of being appended as if they were plans.
        site_plans: plan cards seen on the payer's site (``contract_plan``,
            ``name``), used only to annotate, never to attach documents.
    """
    also_for = also_for or {}
    also_names = also_names or {}
    spine: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    loose: List[Dict[str, Any]] = []
    for row in roster_rows:
        token = row_token(row)
        if not token:
            loose.append(dict(row))
            continue
        current = spine.get(token)
        if current is None:
            spine[token] = dict(row)
            order.append(token)
        elif _has_answer(row) and not _has_answer(current):
            spine[token] = {**current, **{k: v for k, v in row.items() if v not in (None, "")}}

    names = [(tok, spine[tok].get("plan_name") or "") for tok in order]
    extras: List[Dict[str, Any]] = []

    def attach(token: str, row: Dict[str, Any], how: str) -> bool:
        target = spine.get(token)
        if target is None or _has_answer(target):
            return False
        if accept is not None and row.get("formulary_url"):
            reason = accept(target, row)
            if reason:
                target["extract_status"] = (f"refused {row.get('formulary_url')} for "
                                            f"this plan -- {reason}")
                return False
        for key in _ANSWER_FIELDS:
            if key in row:
                target[key] = row[key]
        target["url_method"] = f"{row.get('url_method') or 'site'} ({how})"
        return True

    for row in found_rows:
        token = row_token(row)
        placed = False
        if token and token in spine:
            placed = attach(token, row, "matched by plan id") or _has_answer(spine[token])
        for other in also_for.get(row.get("formulary_url") or "", []):
            if other in spine:
                placed = attach(other, row, "same document on this plan's page") or placed
        if not placed and not token:
            match = _unique_name_match(row.get("plan_name") or row.get("plan_type") or "",
                                       [(t, n) for t, n in names
                                        if not _has_answer(spine[t])])
            if match:
                placed = attach(match, row, "matched by plan name")
        for other_name in also_names.get(row.get("formulary_url") or "", []):
            match = _unique_name_match(other_name, [(t, n) for t, n in names
                                                    if not _has_answer(spine[t])])
            if match:
                placed = attach(match, row, "same document, matched by plan name") or placed
        if not placed:
            extra = dict(row)
            if token and token not in spine:
                note = ("document for a plan CMS does not list for this payer in "
                        "this ZIP")
            else:
                note = ("document found on the payer's site but not tied to a "
                        "specific plan in this ZIP")
            status = extra.get("extract_status") or ""
            extra["extract_status"] = f"{note}; {status}".strip("; ")
            extras.append(extra)

    listed = {getattr(p, "contract_plan", None) for p in site_plans}
    listed.discard(None)
    out: List[Dict[str, Any]] = []
    for token in order:
        row = spine[token]
        if not _has_answer(row):
            reason = row.get("extract_status") or ""
            where = ("listed on the payer's site, but no drug list was reachable from it"
                     if token in listed else "no document found for this plan")
            row["extract_status"] = f"{where}" + (f" ({reason})" if reason else "")
        out.append(row)
    if extras_out is not None:
        extras_out.extend(extras)
        return out + loose
    return out + loose + extras


def coverage_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Counts for the run summary: plans, with a document, with drug rows."""
    roster = [r for r in rows if row_token(r) and not str(
        r.get("extract_status") or "").startswith(("document for a plan CMS",
                                                  "document found on the payer"))]
    return {
        "plans": len(roster),
        "with_document": sum(1 for r in roster if r.get("formulary_url")),
        "with_drug_rows": sum(1 for r in roster if r.get("drug_record_count")),
        "without_answer": sum(1 for r in roster if not _has_answer(r)),
    }
