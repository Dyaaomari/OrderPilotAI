import json
import re
from collections import Counter

import pytest

from data import cases as gen


@pytest.fixture(scope="module")
def generated():
    return gen.generate()


def load(name):
    with (gen.CASES_DIR / name).open(encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def test_sizes_and_ids(generated):
    dev, heldout = generated
    assert (len(dev), len(heldout)) == (200, 100)
    ids = [c["case_id"] for c in dev + heldout]
    assert len(set(ids)) == 300


def test_every_category_in_both_splits(generated):
    dev, heldout = generated
    for split in (dev, heldout):
        assert set(Counter(c["category"] for c in split)) == set(gen.CATEGORY_COUNTS)


def test_generation_is_deterministic(generated):
    assert gen.generate() == generated


def test_committed_files_match_generator(generated):
    dev, heldout = generated
    keys = ["case_id", "split", "category", "script", "truth", "expected"]
    assert load("dev.jsonl") == [{k: c[k] for k in keys} for c in dev]
    assert load("heldout.jsonl") == [{k: c[k] for k in keys} for c in heldout]


def test_no_personal_data_in_texts(generated):
    texts = [s["text"] for c in generated[0] + generated[1] for s in c["script"] if "text" in s]
    for text in texts:
        assert not re.search(r"\d{6,}", text), text   # no phone-like numbers
        assert "@" not in text


def test_commit_labels_for_pickup_are_feasible(generated):
    lab = gen.Labeler()
    try:
        for case in generated[0] + generated[1]:
            if case["category"] not in ("normal_pickup", "duplicate"):
                continue
            t = case["truth"]
            hour = int(t["deadline"]["time"][:2])
            assert lab.check(t["items"], lab.deadline(t["deadline"]["day_offset"], hour)).ok, case["case_id"]
    finally:
        lab.close()


def test_balanced_outcomes(generated):
    decisions = Counter(c["expected"]["decision"] for c in generated[1])
    assert decisions["commit"] >= 50 and decisions["no_commit"] >= 15 and decisions["clarify"] >= 10
