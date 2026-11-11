"""Checks on the real GoHerbal YAML (not the test fixture)."""

import pytest

from app.business import load_business
from app.retrieval import BM25Retriever
from tests.conftest import ROOT

BUSINESS = load_business(ROOT / "data/goherbal.yaml")


def test_goherbal_has_real_products_and_no_placeholders():
    assert len(BUSINESS.real_products) == 14
    assert all(not p.placeholder for p in BUSINESS.products)
    assert all(p.price_kes > 0 and p.how_to_use and p.benefits for p in BUSINESS.products)


@pytest.mark.parametrize("question, expected", [
    ("Nataka kitu ya kulala, usingizi imeisha", {"Chamomile Dream Tea", "Valerian Night Tincture", "Lavender Sleep Sachet"}),
    ("Tumbo inanisumbua na gesi", {"Ginger Root Digestive Tea", "Licorice Soothe Tea"}),
    ("Kichwa inauma sana", {"Peppermint Headache Roll-On"}),
    ("Do you have something for pimples?", {"Neem Purifying Balm", "Aloe Vera Skin Balm"}),
])
def test_goherbal_retrieval_in_swahili_and_english(question, expected):
    top = BM25Retriever(BUSINESS.real_products).search(question, k=5)
    assert top and top[0].name in expected, [p.name for p in top]


def test_goherbal_fixed_messages_are_one_language_each():
    m = BUSINESS.messages
    for name in ("fallback", "non_text", "handoff"):
        assert " / " not in m.get(name, "en") and " / " not in m.get(name, "sw")
        assert m.get(name, "sw") != m.get(name, "en")  # a real Swahili version exists
