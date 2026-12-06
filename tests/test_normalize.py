"""Offline tests for formularyone.normalize.rxnorm and .tiers."""
from __future__ import annotations

import csv
from pathlib import Path

import pytest

from formularyone.config import Settings
from formularyone.db import Store
from formularyone.models import DrugRecord
from formularyone.normalize.rxnorm import DrugNormalizer, RxNormIndex
from formularyone.normalize.tiers import normalize_requirements, normalize_tier

INGREDIENTS = [
    "atorvastatin", "metformin", "lisinopril", "amlodipine", "omeprazole",
    "sertraline", "gabapentin", "losartan", "simvastatin", "levothyroxine",
    "metoprolol", "amoxicillin", "hydrochlorothiazide", "citalopram",
    "furosemide", "prednisone", "tramadol", "warfarin", "clopidogrel",
    "azithromycin", "ibuprofen", "naproxen", "duloxetine", "escitalopram",
    "pantoprazole",
]
STRENGTHS = [5, 10, 20, 25, 40, 50, 100, 500]


def _build_dictionary_csv(path: Path) -> int:
    rows = []
    rxcui = 100000
    for ingredient in INGREDIENTS:
        for strength in STRENGTHS:
            rows.append({
                "rxcui": str(rxcui), "tty": "SCD",
                "name": f"{ingredient} {strength} MG Oral Tablet",
            })
            rxcui += 1
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["rxcui", "tty", "name"])
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


@pytest.fixture
def dictionary_csv(tmp_path):
    path = tmp_path / "rxnorm.csv"
    n = _build_dictionary_csv(path)
    return path, n


@pytest.fixture
def index(dictionary_csv):
    path, _ = dictionary_csv
    return RxNormIndex.from_csv(path)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        dsn=f"sqlite:///{tmp_path}/formularyone.db",
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        docs_dir=tmp_path / "documents",
        export_dir=tmp_path / "exports",
        fixtures_dir=tmp_path / "fixtures",
        offline=True,
    )


@pytest.fixture
def store(settings):
    return Store(settings.dsn)


# ---------------------------------------------------------------------------
# RxNormIndex
# ---------------------------------------------------------------------------
def test_from_csv_loads_all_rows(dictionary_csv):
    path, n = dictionary_csv
    idx = RxNormIndex.from_csv(path)
    assert len(idx) == n == len(INGREDIENTS) * len(STRENGTHS)


def test_lookup_exact_match(index):
    # A formulary-dialect string that normalizes identically to a dictionary
    # entry (idempotence of normalize_drug_string across both dialects).
    result = index.resolve("ATORVASTATIN TAB 10MG")
    assert result["method"] == "exact"
    assert result["rxcui"] is not None
    assert result["rxnorm_name"] == "atorvastatin 10 MG Oral Tablet"
    assert result["score"] == 100.0


def test_lookup_fuzzy_match_is_blocked(index):
    # Same ingredient/strength as a real entry, plus one noise word the
    # dictionary entry does not have -- not an exact string match, but the
    # closest thing in its (small) ingredient block.
    raw = "ATORVASTATIN CA TAB 10MG"
    result = index.resolve(raw)
    assert result["method"] == "fuzzy"
    assert result["rxcui"] is not None
    assert result["score"] >= 90.0
    # Blocking must have restricted the scan to the "atorvastatin" block
    # (8 entries), never the full 200-row dictionary.
    assert index.last_candidate_count < 50
    assert index.last_candidate_count == len(STRENGTHS)


def test_lookup_fuzzy_no_match_below_threshold(index):
    # A block that exists (metformin) but no candidate is close enough.
    result = index.lookup_fuzzy("metformin 999999 mg exotic dosage form", min_score=90.0)
    assert index.last_candidate_count == len(STRENGTHS)
    assert result is None


def test_resolve_unknown_ingredient_gives_up(index):
    result = index.resolve("ZZQXPLORVIN TAB 10MG")
    assert result == {"rxcui": None, "rxnorm_tty": None, "rxnorm_name": None,
                      "method": "none", "score": None}
    # No block for an ingredient never seen -> zero candidates scored.
    assert index.last_candidate_count == 0


def test_blocking_speedup_vs_full_scan(index):
    """Confirms blocking actually narrows the candidate set (the ~7,700x
    speedup claim rests entirely on this: a block is a small fraction of the
    full dictionary)."""
    index.resolve("LISINOPRIL CA TAB 20MG")
    assert index.last_candidate_count == len(STRENGTHS)
    assert index.last_candidate_count < len(index) / 4


# ---------------------------------------------------------------------------
# DrugNormalizer
# ---------------------------------------------------------------------------
class _CountingIndex(RxNormIndex):
    def __init__(self, inner: RxNormIndex):
        self.__dict__.update(inner.__dict__)
        self.resolve_calls = 0

    def resolve(self, raw):
        self.resolve_calls += 1
        return super().resolve(raw)


def test_normalize_store_dedupes_and_updates_all_records(store, index):
    counting_index = _CountingIndex(index)
    raw_name = "ATORVASTATIN TAB 10MG"
    records = [
        DrugRecord(formulary_key="F1", source="manual", drug_name_raw=raw_name)
        for _ in range(50)
    ]
    store.insert_drug_records(records)

    normalizer = DrugNormalizer(store, index=counting_index)
    stats = normalizer.normalize_store()

    assert stats["distinct_names"] == 1
    assert stats["resolved_exact"] == 1
    assert stats["records_updated"] == 50
    # The whole point of dedupe: one distinct raw name, one resolution.
    assert counting_index.resolve_calls == 1

    rows = store.query("SELECT rxcui, drug_name_norm, match_method FROM drug_records "
                       "WHERE formulary_key = 'F1'")
    assert len(rows) == 50
    assert all(r["rxcui"] is not None for r in rows)
    assert all(r["match_method"] == "exact" for r in rows)

    cached = store.query("SELECT * FROM drug_string_cache")
    assert len(cached) == 1
    assert cached[0]["drug_name_raw"] == raw_name


def test_normalize_store_second_call_uses_cache_not_index(store, index):
    counting_index = _CountingIndex(index)
    raw_name = "METFORMIN TAB 500MG"
    store.insert_drug_records([
        DrugRecord(formulary_key="F1", source="manual", drug_name_raw=raw_name)])
    normalizer = DrugNormalizer(store, index=counting_index)
    normalizer.normalize_store()
    assert counting_index.resolve_calls == 1

    # A second formulary with the exact same raw string starts out with
    # rxcui IS NULL too (it is a fresh row), so it is selected for
    # resolution again -- but drug_string_cache already has the answer, so
    # the index is never consulted a second time for the same raw string.
    store.insert_drug_records([
        DrugRecord(formulary_key="F2", source="manual", drug_name_raw=raw_name)])
    stats2 = normalizer.normalize_store(formulary_key="F2")
    assert stats2["distinct_names"] == 1
    assert counting_index.resolve_calls == 1  # answered from drug_string_cache
    row = store.one("SELECT rxcui FROM drug_records WHERE formulary_key='F2'")
    assert row["rxcui"] is not None


def test_normalize_records_returns_new_list_without_mutating(store, index):
    normalizer = DrugNormalizer(store, index=index)
    original = DrugRecord(formulary_key="F1", source="manual",
                          drug_name_raw="ATORVASTATIN TAB 10MG")
    out = normalizer.normalize_records([original])
    assert original.rxcui is None  # untouched
    assert out[0].rxcui is not None
    assert out[0] is not original


# ---------------------------------------------------------------------------
# tiers.normalize_tier
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("tier_raw,tier_label,expected", [
    ("3", None, (3, "Tier 3")),
    ("TIER 3", None, (3, "Tier 3")),
    ("T3", None, (3, "Tier 3")),
    ("GENERIC", None, (2, "Generic")),
    ("PREFERRED-BRAND", None, (3, "Preferred Brand")),
    ("NON-PREFERRED-BRAND", None, (4, "Non-Preferred Brand")),
    ("PREFERRED GENERIC", None, (1, "Preferred Generic")),
    ("SPECIALTY", None, (5, "Specialty")),
    ("SP", None, (5, "Specialty")),
    ("NF", None, (7, "Non-Formulary")),
])
def test_normalize_tier_known_forms(tier_raw, tier_label, expected):
    assert normalize_tier(tier_raw, tier_label) == expected


def test_normalize_tier_aca_free_text_returns_none_ordinal():
    # Issuer-specific ACA tier labels have no universal ordinal meaning.
    ordinal, label = normalize_tier("BASIC")
    assert ordinal is None
    assert label == "BASIC"

    ordinal, label = normalize_tier("SELECT-CARE")
    assert ordinal is None
    assert label == "SELECT CARE"


def test_normalize_tier_unrecognized_label_prefers_label_text():
    ordinal, label = normalize_tier(None, "Bronze Value Tier")
    assert ordinal is None
    assert label == "Bronze Value Tier"


def test_normalize_tier_nothing_given():
    assert normalize_tier(None, None) == (None, None)


# ---------------------------------------------------------------------------
# tiers.normalize_requirements
# ---------------------------------------------------------------------------
def test_normalize_requirements_default_codes_and_quantity_limit():
    result = normalize_requirements("PA; QL (30 tablets / 30 days)")
    assert result["prior_auth"] is True
    assert result["quantity_limit"] is True
    assert result["quantity_limit_amount"] == "30"
    assert result["quantity_limit_days"] == "30"
    assert "PA" in result["codes"] and "QL" in result["codes"]
    assert result["step_therapy"] is False
    assert result["specialty"] is False


def test_normalize_requirements_with_document_legend():
    legend = {
        "PA": "Prior Authorization Required",
        "QL": "Quantity Limit applies",
        "SP": "Specialty pharmacy dispensing only",
    }
    result = normalize_requirements("PA, SP", legend=legend)
    assert result["prior_auth"] is True
    assert result["specialty"] is True
    assert result["step_therapy"] is False
    assert set(result["codes"]) == {"PA", "SP"}


def test_normalize_requirements_no_text():
    result = normalize_requirements(None)
    assert result["codes"] == []
    assert result["prior_auth"] is False
    assert result["quantity_limit_amount"] is None


def test_normalize_requirements_part_b_vs_d_phrase():
    result = normalize_requirements("Part B vs Part D determination required")
    assert result["part_b_vs_d"] is True
