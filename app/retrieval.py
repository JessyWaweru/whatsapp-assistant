"""Product retrieval. BM25 for now; anything with the same `search` method can replace it."""

import re
from typing import Protocol

from rank_bm25 import BM25Okapi

from app.business import Product

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "can", "do", "does", "for", "from", "have",
    "how", "i", "in", "is", "it", "me", "my", "of", "on", "or", "please", "some", "something",
    "that", "the", "this", "to", "what", "which", "with", "you", "your", "any", "anything",
    "want", "need", "get", "good", "help", "use", "used",
}


def tokenize(text: str) -> list[str]:
    tokens = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word in STOPWORDS or len(word) < 2:
            continue
        tokens.append(_stem(word))
    return tokens


def _stem(word: str) -> str:
    """Very light suffix stripping so 'sleeping'/'sleeps' match 'sleep'."""
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


class ProductRetriever(Protocol):
    def search(self, query: str, k: int = 5) -> list[Product]: ...


class BM25Retriever:
    """Keyword relevance over name + benefits + how_to_use (+ optional keywords)."""

    def __init__(self, products: list[Product]):
        self.products = products
        corpus = [tokenize(p.search_text()) for p in products]
        self._bm25 = BM25Okapi(corpus) if any(corpus) else None

    def search(self, query: str, k: int = 5) -> list[Product]:
        terms = tokenize(query)
        if not self._bm25 or not terms:
            return []
        scores = self._bm25.get_scores(terms)
        ranked = sorted(zip(scores, range(len(self.products))), key=lambda x: x[0], reverse=True)
        # A score of 0 means the product shares no word with the question: stop there.
        return [self.products[idx] for score, idx in ranked[:k] if score > 0]
