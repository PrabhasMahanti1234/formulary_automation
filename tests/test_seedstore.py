"""Offline tests for the self-healing seed store.

The store's whole value is that it changes what discovery tries next time, so
these tests are about ordering, retirement and durability -- not about JSON.
"""
from __future__ import annotations

import json

import pytest

from formularyone.discovery.seedstore import (
    MAX_SEEDS_PER_PAYER, STRIKES_TO_DEATH, SeedStore, get_seed_store,
)

PAYER = "bcbsm"
A = "https://www.bcbsm.com/medicare/drug-lists.html"
B = "https://www.bcbsm.com/pharmacy/formulary/"
C = "https://www.bcbsm.com/index/documents/managing-my-prescriptions.html"


@pytest.fixture
def store(tmp_path):
    return SeedStore(tmp_path / "learned_seeds.json")


# ===========================================================================
# recording success
# ===========================================================================
def test_record_success_remembers_the_url(store):
    assert store.get(PAYER) == []
    store.record_success(PAYER, A)
    assert store.get(PAYER) == [A]


def test_record_success_is_most_recent_first(store):
    store.record_success(PAYER, A)
    store.record_success(PAYER, B)
    store.record_success(PAYER, C)
    assert store.get(PAYER) == [C, B, A]


def test_record_success_dedupes_and_promotes_a_reconfirmed_url(store):
    store.record_success(PAYER, A)
    store.record_success(PAYER, B)
    store.record_success(PAYER, A)          # A worked again
    assert store.get(PAYER) == [A, B]       # promoted, not duplicated


def test_record_success_dedupes_trailing_slash_and_case(store):
    store.record_success(PAYER, B)
    store.record_success(PAYER, B.rstrip("/"))
    assert len(store.get(PAYER)) == 1


def test_record_success_caps_the_list(tmp_path):
    store = SeedStore(tmp_path / "s.json", max_seeds=4)
    for i in range(10):
        store.record_success(PAYER, f"https://www.bcbsm.com/page-{i}")
    seeds = store.get(PAYER)
    assert len(seeds) == 4
    # the four most recent survived
    assert seeds == [f"https://www.bcbsm.com/page-{i}" for i in (9, 8, 7, 6)]


def test_default_cap_is_about_a_dozen():
    assert 8 <= MAX_SEEDS_PER_PAYER <= 16


def test_payers_are_kept_separate(store):
    store.record_success(PAYER, A)
    store.record_success("floridablue", B)
    assert store.get(PAYER) == [A]
    assert store.get("floridablue") == [B]


def test_blank_inputs_are_ignored(store):
    store.record_success("", A)
    store.record_success(PAYER, "")
    store.record_failure("", A)
    assert store.get(PAYER) == []
    assert store.is_dead("", A) is False


# ===========================================================================
# three strikes
# ===========================================================================
def test_three_strikes_marks_a_seed_dead(store):
    assert STRIKES_TO_DEATH == 3
    store.record_failure(PAYER, A)
    assert store.is_dead(PAYER, A) is False
    store.record_failure(PAYER, A)
    assert store.is_dead(PAYER, A) is False, "two misses is a bad day, not death"
    store.record_failure(PAYER, A)
    assert store.is_dead(PAYER, A) is True


def test_a_dead_seed_disappears_from_get(store):
    store.record_success(PAYER, A)
    store.record_success(PAYER, B)
    for _ in range(STRIKES_TO_DEATH):
        store.record_failure(PAYER, A)
    assert store.get(PAYER) == [B]


def test_a_success_resurrects_a_struggling_seed(store):
    store.record_failure(PAYER, A)
    store.record_failure(PAYER, A)
    store.record_success(PAYER, A)          # the page came back
    assert store.failure_count(PAYER, A) == 0
    store.record_failure(PAYER, A)
    assert store.is_dead(PAYER, A) is False


def test_strike_count_is_configurable(tmp_path):
    store = SeedStore(tmp_path / "s.json", strikes=1)
    store.record_failure(PAYER, A)
    assert store.is_dead(PAYER, A) is True


def test_is_dead_is_false_for_an_unknown_url(store):
    assert store.is_dead(PAYER, A) is False
    assert store.is_dead("never-heard-of-it", A) is False


# ===========================================================================
# persistence
# ===========================================================================
def test_round_trips_through_the_file(tmp_path):
    path = tmp_path / "learned_seeds.json"
    first = SeedStore(path)
    first.record_success(PAYER, A)
    first.record_success(PAYER, B)
    first.record_failure(PAYER, C)
    assert path.exists()

    second = SeedStore(path)
    assert second.get(PAYER) == [B, A]
    assert second.failure_count(PAYER, C) == 1
    second.record_failure(PAYER, C)
    second.record_failure(PAYER, C)
    assert SeedStore(path).is_dead(PAYER, C) is True


def test_creates_its_parent_directory(tmp_path):
    path = tmp_path / "nested" / "config" / "learned_seeds.json"
    SeedStore(path).record_success(PAYER, A)
    assert path.exists()
    assert SeedStore(path).get(PAYER) == [A]


def test_corrupt_json_is_tolerated_and_overwritten(tmp_path):
    path = tmp_path / "learned_seeds.json"
    path.write_text("{ this is not json at all ", encoding="utf-8")

    store = SeedStore(path)                  # must not raise
    assert store.get(PAYER) == []
    store.record_success(PAYER, A)
    assert json.loads(path.read_text())["payers"][PAYER]["seeds"] == [A]


def test_an_empty_or_wrongly_shaped_file_is_tolerated(tmp_path):
    for junk in ("", "[]", '"a string"', '{"payers": 12}'):
        path = tmp_path / f"s{abs(hash(junk))}.json"
        path.write_text(junk, encoding="utf-8")
        assert SeedStore(path).get(PAYER) == []


def test_a_hand_written_flat_mapping_is_read(tmp_path):
    """A human editing this file by hand will write the obvious shape."""
    path = tmp_path / "learned_seeds.json"
    path.write_text(json.dumps({PAYER: [A, B]}), encoding="utf-8")
    assert SeedStore(path).get(PAYER) == [A, B]


def test_written_file_is_human_readable(tmp_path):
    path = tmp_path / "learned_seeds.json"
    SeedStore(path).record_success(PAYER, A)
    text = path.read_text()
    assert "\n" in text and "  " in text     # indented, not one long line
    assert text.endswith("\n")
    assert not list(path.parent.glob(".learned_seeds.*.tmp")), "temp file leaked"


def test_autosave_off_keeps_the_file_untouched(tmp_path):
    path = tmp_path / "learned_seeds.json"
    store = SeedStore(path, autosave=False)
    store.record_success(PAYER, A)
    assert not path.exists()
    assert store.get(PAYER) == [A]           # still in memory
    store.save()
    assert SeedStore(path).get(PAYER) == [A]


def test_get_seed_store_with_an_explicit_path_is_not_the_global(tmp_path):
    store = get_seed_store(path=tmp_path / "x.json")
    assert store.path == tmp_path / "x.json"
