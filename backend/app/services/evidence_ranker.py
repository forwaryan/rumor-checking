"""Lightweight evidence reranker for synthesis prompt ordering.

Scores each SearchResult's relevance to the claim/query by combining:
- Chinese character n-gram overlap (unigram + bigram)
- Keyword / entity overlap
- Source tier weight bonus

No external model needed — pure token arithmetic. The synthesis LLM reads
evidence top-to-bottom, so higher-ranked hits get more attention.

When EVIDENCE_RERANK is configured, rank_results instead orders by embedding
cosine similarity (see embedding_ranker) — semantic-dominant, which fixes
shared-word false matches. That path is best-effort: any failure falls back to
the token scorer below, so this module's behavior is never worse than baseline.
"""
from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Sequence

from backend.app.core.config import get_settings
from backend.app.services.retrieval_models import TIER_WEIGHTS, RetrievalBundle, SearchResult, compact_retrieval_text
from backend.app.services.retrieval_url import retrieval_url_identity

logger = logging.getLogger(__name__)

_CJK_RE = re.compile(r"[一-鿿]+")
_WORD_RE = re.compile(r"[\w一-鿿]{2,}")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def _tokenize_chinese(text: str) -> list[str]:
    """Extract overlapping bigrams from CJK runs + Latin/number words."""
    tokens: list[str] = []
    for segment in _CJK_RE.findall(text):
        for i in range(len(segment)):
            tokens.append(segment[i])
            if i + 1 < len(segment):
                tokens.append(segment[i : i + 2])
    tokens.extend(_WORD_RE.findall(text))
    return tokens


def _extract_numbers(text: str) -> set[str]:
    return set(_NUMBER_RE.findall(text))


def score_result(result: SearchResult, query_text: str, event_title: str = "") -> float:
    """Score a single result's relevance to the query/event context.

    Returns a float ≥ 0; higher = more relevant.
    """
    return _score_result(result, *_reference_features(query_text, event_title))


def _reference_features(query_text: str, event_title: str) -> tuple[Counter[str], set[str]]:
    reference = f"{query_text} {event_title}"
    return Counter(_tokenize_chinese(reference)), _extract_numbers(reference)


def _score_result(result: SearchResult, ref_tokens: Counter[str], ref_numbers: set[str]) -> float:
    hit_text = f"{result.title} {result.snippet}"
    hit_tokens = Counter(_tokenize_chinese(hit_text))
    hit_numbers = _extract_numbers(hit_text)

    if not ref_tokens:
        return 0.0

    # Token overlap (Jaccard-like, weighted by frequency in reference)
    overlap = sum(min(ref_tokens[t], hit_tokens[t]) for t in ref_tokens if t in hit_tokens)
    token_score = overlap / max(sum(ref_tokens.values()), 1)

    # Number match bonus (exact match on key figures is strong signal)
    number_bonus = 0.0
    if ref_numbers:
        matched = ref_numbers & hit_numbers
        number_bonus = len(matched) / len(ref_numbers) * 0.3

    # Authority signal. Prefer the continuous 0–100 authority_score when the
    # provider computed one (0.5 max nudge); fall back to the coarse tier
    # weight so fixtures / historical replays that never set the field still
    # get the traditional tier bump.
    if result.authority_score > 0:
        authority_bonus = result.authority_score * 0.005
    else:
        authority_bonus = TIER_WEIGHTS.get(result.source_tier, 0) * 0.05

    return token_score + number_bonus + authority_bonus


def _rank_by_tokens(
    results: list[SearchResult],
    query_text: str,
    event_title: str,
    limit: int,
) -> list[SearchResult]:
    if not results:
        return []
    ref_tokens, ref_numbers = _reference_features(query_text, event_title)
    scored = [(_score_result(result, ref_tokens, ref_numbers), result) for result in results]
    scored.sort(key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:limit]]


def select_refinement_hits(
    bundle: RetrievalBundle, claims: Sequence[str], bodies: dict[str, str], limit: int,
) -> list[SearchResult]:
    """Fuse claim and per-query ranks only when multiple routes compete for slots."""
    hits = bundle.canonical_results
    if limit <= 0:
        return []
    if len(hits) <= limit:
        return list(hits)

    # Raw hits are chronological and include rejected pages. Only use them to
    # recover additional routes for the same canonical page, never as candidates.
    routes: dict[tuple[str, str], dict[str, SearchResult]] = defaultdict(dict)
    raw_counts = Counter(item.result_id for item in bundle.raw_results)
    raw = {item.result_id: item for item in bundle.raw_results if raw_counts[item.result_id] == 1}
    unique: dict[str, SearchResult] = {}
    for hit in hits:
        if hit.result_id in unique:
            continue
        unique[hit.result_id] = hit
        routes[hit.provider_name, compact_retrieval_text(hit.query)][hit.result_id] = hit
        page = retrieval_url_identity(hit.url)
        for merged_id in hit.merged_result_ids:
            other = raw.get(merged_id)
            if other and page and not other.is_repost_like and retrieval_url_identity(other.url) == page:
                routes[other.provider_name, compact_retrieval_text(other.query)][hit.result_id] = hit
    if len(routes) < 2:
        return list(hits[:limit])

    # Rebuild ranks from the existing lexical scorer. Search provider order is
    # lost during chronological merging. Each route contributes at most once.
    scores: Counter[str] = Counter()
    eligible = {
        hit.result_id for hit in unique.values()
        if not hit.is_repost_like and (hit.snippet.strip() or bodies.get(hit.result_id, "").strip())
    }
    protected: dict[str, SearchResult] = {}
    response_terms: set[str] = set()
    broad_queries: set[str] = set()

    def add_ranks(query: str, group: dict[str, SearchResult]) -> list[SearchResult]:
        ranked = _rank_by_tokens(list(group.values()), query, "", len(group))
        for rank, hit in enumerate(ranked, 1):
            scores[hit.result_id] += 1 / (60 + rank)
        return ranked

    for claim in dict.fromkeys(claims):
        ranked = add_ranks(claim, unique)
        # A source may supply the best evidence for two different claims.
        best = next((hit for hit in ranked if hit.result_id in eligible), None)
        if best:
            protected[best.result_id] = best

        # Compare the claim and its shorter queries without spacing differences.
        # Keep the subject separate from terms that identify the specific event.
        compact_claim = "".join(claim.split())
        terms = {term for term in _tokenize_chinese(compact_claim) if len(term) > 1}
        for _, query in routes:
            broad_query = "".join(query.split())
            if broad_query and broad_query != compact_claim and broad_query in compact_claim:
                broad_queries.add(broad_query)
                terms.difference_update(_tokenize_chinese(broad_query))
        response_terms.update(terms)

    for (_, query), group in routes.items():
        add_ranks(query, group)

    ranked = sorted(unique.values(), key=lambda hit: scores[hit.result_id], reverse=True)
    # A direct reply can paraphrase the claim entirely. A generic notice that
    # only matches the broad query should not win a slot just by ranking first
    # on its own route. Keep it available as a fallback.
    response = None
    for hit in ranked:
        if hit.result_id not in eligible or not hit.has_response_signal:
            continue
        text = f"{''.join(hit.title.split())} {''.join(hit.snippet.split())}"
        query = "".join(hit.query.split())
        matches_event = response_terms.intersection(_tokenize_chinese(text))
        direct_reply = query in broad_queries and query in text and "response" in hit.effective_signal_tags
        if matches_event or direct_reply:
            if response is None:
                response = hit
        elif query in broad_queries:
            eligible.remove(hit.result_id)
    if response:
        protected[response.result_id] = response

    seen_sources: set[str] = set()
    selected, deferred = [], []
    for hit in ranked:
        source = hit.effective_independence_key
        if hit.result_id not in eligible or source in seen_sources:
            deferred.append(hit)
            continue
        selected.append(hit)
        seen_sources.add(source)

    # Preserve fused order for the original selection. Only replace the last
    # unprotected slots when independent-source selection omitted a claim.
    selected = (selected + deferred)[:limit]
    slots = [i for i, hit in enumerate(selected) if hit.result_id not in protected]
    for hit in protected.values():
        if hit not in selected and slots:
            selected[slots.pop()] = hit
    return selected


def rank_results(
    results: list[SearchResult],
    query_text: str,
    event_title: str = "",
    limit: int = 8,
) -> list[SearchResult]:
    """Return results sorted by relevance score, limited to top N.

    Uses semantic embedding reranking when configured (EVIDENCE_RERANK_ENABLED +
    model + key), else the token-overlap scorer. The semantic path is best-effort:
    any failure logs a warning and falls back to tokens, so output is never worse
    than the token baseline."""
    if get_settings().evidence_rerank_ready:
        try:
            from backend.app.services.embedding_ranker import rank_by_embedding

            return rank_by_embedding(
                results, query_text=query_text, event_title=event_title, limit=limit
            )
        except Exception as exc:  # noqa: BLE001 — any failure must fall back, never raise
            logger.warning(
                "semantic rerank failed (%s: %s); falling back to token scorer",
                type(exc).__name__,
                exc,
            )
    return _rank_by_tokens(results, query_text, event_title, limit)
