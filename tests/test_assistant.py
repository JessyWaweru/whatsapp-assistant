import os

import pytest

from app.assistant import NO_PRODUCTS, limit_words
from app.business import load_business
from app.retrieval import BM25Retriever
from tests.conftest import ROOT

FIXTURE = ROOT / "tests/fixtures/business.yaml"


@pytest.fixture
def retriever():
    return BM25Retriever(load_business(FIXTURE).real_products)


# --- retrieval ---

@pytest.mark.parametrize("question, expected", [
    ("Do you have something to help me sleep at night?", "Test Chamomile Night Tea"),
    ("My stomach feels bloated after meals", "Test Ginger Digest Tea"),
    ("I need a balm for sore muscles after the gym", "Test Arnica Muscle Balm"),
])
def test_retrieval_top_hit(retriever, question, expected):
    hits = retriever.search(question, k=5)
    assert hits, f"nothing retrieved for {question!r}"
    assert hits[0].name == expected


def test_retrieval_uses_extra_keywords(retriever):
    assert retriever.search("Nataka kitu ya usingizi")[0].name == "Test Chamomile Night Tea"


def test_retrieval_returns_nothing_for_unrelated_question(retriever):
    assert retriever.search("Can you repair my laptop screen?") == []


def test_placeholders_are_never_indexed():
    business = load_business(FIXTURE)
    assert all(not p.placeholder for p in business.real_products)
    hits = BM25Retriever(business.real_products).search("sleep stomach muscles energy", k=10)
    assert "PLACEHOLDER" not in " ".join(p.name for p in hits)


def test_only_retrieved_products_reach_the_model(assistant, fake_anthropic):
    assistant.reply("254700000001", "Something for sleep please")
    system = fake_anthropic.requests[0]["system"]
    assert "Test Chamomile Night Tea" in system
    assert "Test Moringa Powder" not in system
    assert "KES 50" in system and "+254 700 000 000" in system  # shop facts are included


# --- reply shape ---

def test_reply_stays_under_80_words(assistant, fake_anthropic):
    fake_anthropic.reply = " ".join(["Karibu sana, this tea is lovely."] * 25)  # ~150 words
    answer = assistant.reply("254700000002", "Tell me everything about your tea")
    assert len(answer.split()) <= 80
    assert answer.endswith(".")


def test_limit_words_leaves_short_replies_alone():
    assert limit_words("Short and sweet.", 80) == "Short and sweet."


# --- fallback ---

def test_out_of_scope_question_uses_check_with_team(assistant, fake_anthropic):
    fake_anthropic.reply = "Sorry, I can't help with laptops. Let me check with the team and get back to you."
    answer = assistant.reply("254700000003", "Can you repair my laptop screen?")
    system = fake_anthropic.requests[0]["system"]
    assert NO_PRODUCTS in system  # nothing retrieved, so the model has no product to talk about
    assert "let me check with the team" in system.lower()  # and is told what to say
    assert "check with the team" in answer.lower()


def test_api_failure_falls_back_to_check_with_team(assistant, fake_anthropic):
    fake_anthropic.status = 500
    answer = assistant.reply("254700000004", "Bei ya chai ni ngapi?")
    assert answer == "Let me check with the team and get back to you."


def test_history_keeps_last_10_messages(assistant, fake_anthropic):
    phone = "254700000005"
    for i in range(8):
        assistant.reply(phone, f"question {i}")
    sent = fake_anthropic.requests[-1]["messages"]
    assert len(sent) <= 10
    assert sent[0]["role"] == "user"
    assert sent[-1] == {"role": "user", "content": "question 7"}
    assert len(assistant.store.recent_messages(phone, limit=10)) == 10


# --- optional live check against the real API: RUN_LIVE=1 pytest -m live ---

@pytest.mark.live
@pytest.mark.skipif(os.getenv("RUN_LIVE") != "1", reason="set RUN_LIVE=1 to call the real Anthropic API")
def test_live_out_of_scope_says_check_with_team(tmp_path):
    from app.config import Settings
    from app.main import build_assistant

    s = Settings(business_file=str(FIXTURE), database_url=f"sqlite:///{tmp_path / 'live.db'}")
    answer = build_assistant(s).reply("live-test", "What's the best laptop to buy for school?")
    assert "check with the team" in answer.lower(), answer
    assert len(answer.split()) <= 80


def test_follow_up_keeps_products_named_earlier(assistant, fake_anthropic):
    phone = "254700000006"
    fake_anthropic.reply = "Iko! Test Chamomile Night Tea ni KES 100. Nikuwekee order?"
    assistant.reply(phone, "Mko na kitu ya usingizi?")
    fake_anthropic.reply = "Rider ni from KES 150."
    assistant.reply(phone, "Na delivery ni ngapi?")  # matches no product on its own
    assert "Test Chamomile Night Tea" in fake_anthropic.requests[-1]["system"]
