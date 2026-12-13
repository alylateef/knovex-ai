"""
Knovex AI - Hybrid Retrieval, Reranking & Evidence Assessment
Handles tenant-isolated Qdrant retrieval, sub-query interleaving/coverage,
CrossEncoder reranking, and two-gate evidence evaluation.
"""

import logging
import math
import time
from typing import Any, Dict, List, Optional, TypedDict
from langchain_core.documents import Document
from qdrant_client.http import models as qmodels

from knovex.rag.clients import settings
from knovex.rag.routing import _is_summary_query

logger = logging.getLogger(__name__)

MIN_EVIDENCE_CHARS = 30
MIN_RERANK_SCORE = 0.05


class RAGState(TypedDict, total=False):
    question: str
    search_query: str
    sub_queries: List[str]
    tenant_id: str
    rerank: bool
    chat_history: Optional[List[Dict[str, str]]]
    retrieved_docs: List[Document]
    reranked_docs: List[Document]
    evidence_status: str  # "sufficient" | "insufficient"
    answer: str
    citations: List[Dict[str, Any]]


def _deduplicate_docs(docs: List[Document]) -> List[Document]:
    """Deduplicate retrieved chunks while preserving first-seen order."""
    unique: List[Document] = []
    seen = set()
    for doc in docs:
        doc_id = doc.metadata.get("document_id")
        chunk_idx = doc.metadata.get("chunk_index")
        key = (doc_id, chunk_idx) if (doc_id and chunk_idx is not None) else doc.page_content[:200]
        if key not in seen:
            seen.add(key)
            unique.append(doc)
    return unique


def _interleave_and_dedup(per_query_lists: List[List[Document]]) -> List[Document]:
    """
    Round-robin interleave results from multiple sub-queries before deduplicating.
    Prevents a single dominant sub-query from filling all top-k slots when rerank=False,
    and tags each chunk with its originating _sub_query_idx for fair rerank coverage.
    """
    interleaved: List[Document] = []
    max_len = max((len(lst) for lst in per_query_lists), default=0)
    for rank in range(max_len):
        for sq_idx, q_docs in enumerate(per_query_lists):
            if rank < len(q_docs):
                doc = q_docs[rank]
                doc.metadata.setdefault("_sub_query_idx", sq_idx)
                interleaved.append(doc)
    return _deduplicate_docs(interleaved)


def _select_with_subquery_coverage(
    ranked_docs: List[Document],
    top_k: int,
    min_per_subquery: int = 2,
) -> List[Document]:
    """
    Select top_k chunks in round-robin passes (up to min_per_subquery per sub-query)
    before filling remaining slots by overall rank, so minority sub-topics retain
    both their primary match and any supporting/conditional follow-up chunk.
    """
    selected: List[Document] = []
    selected_ids = set()

    for _ in range(min_per_subquery):
        covered_this_round = set()
        for doc in ranked_docs:
            sq_idx = doc.metadata.get("_sub_query_idx")
            if sq_idx is not None and sq_idx not in covered_this_round and id(doc) not in selected_ids:
                covered_this_round.add(sq_idx)
                selected.append(doc)
                selected_ids.add(id(doc))
                if len(selected) >= top_k:
                    return selected

    for doc in ranked_docs:
        if id(doc) not in selected_ids:
            selected.append(doc)
            selected_ids.add(id(doc))
            if len(selected) >= top_k:
                break
    return selected


def retrieve_node(state: RAGState) -> Dict[str, Any]:
    """Node 1: Tenant-isolated hybrid retrieval (single or multi-query) via Qdrant."""
    tenant_id = state["tenant_id"]

    # Guard: tenant_id must be a non-empty string. An empty or None tenant_id
    # would produce a Qdrant MatchValue("") filter that silently returns 0 results.
    if not tenant_id or not isinstance(tenant_id, str) or not tenant_id.strip():
        logger.error(f"retrieve_node called with invalid tenant_id: {tenant_id!r}")
        raise ValueError(
            f"Invalid tenant_id passed to RAG pipeline: {tenant_id!r}. "
            "This is an authentication or routing bug — tenant must be resolved before retrieval."
        )

    query = state.get("search_query") or state.get("question", "")
    sub_queries = [sq for sq in (state.get("sub_queries") or []) if sq and sq.strip()]
    if not sub_queries:
        sub_queries = [query] if query else []

    if not sub_queries:
        return {"retrieved_docs": []}

    import knovex.rag as _rag
    store = _rag.get_vector_store()
    tenant_filter = qmodels.Filter(
        must=[
            qmodels.FieldCondition(
                key="metadata.tenant_id",
                match=qmodels.MatchValue(value=tenant_id),
            )
        ]
    )

    per_query_k = (
        settings.RETRIEVAL_CANDIDATE_LIMIT
        if len(sub_queries) == 1
        else max(8, settings.RETRIEVAL_CANDIDATE_LIMIT // len(sub_queries))
    )

    retriever = store.as_retriever(
        search_kwargs={
            "k": per_query_k,
            "filter": tenant_filter,
        }
    )

    per_query_lists: List[List[Document]] = []
    for sq in sub_queries:
        try:
            per_query_lists.append(retriever.invoke(sq))
        except Exception as e:
            logger.error(f"Error during LangChain retrieval for sub-query '{sq}': {e}")
            per_query_lists.append([])

    if len(per_query_lists) == 1:
        docs = per_query_lists[0]
    else:
        docs = _interleave_and_dedup(per_query_lists)
    return {"retrieved_docs": docs}


def rerank_node(state: RAGState) -> Dict[str, Any]:
    """
    Node 2: CrossEncoder reranking.
    Scores all retrieved candidates with the CrossEncoder for maximum semantic accuracy,
    selects top K chunks by relevance score, and sorts them in document order.
    """
    docs = state.get("retrieved_docs", [])
    if not docs:
        return {"reranked_docs": []}

    query = state.get("search_query") or state.get("question", "")

    def doc_order_key(d: Document):
        return (
            str(d.metadata.get("source", "")),
            int(d.metadata.get("page", 0)),
            int(d.metadata.get("chunk_index", 0)),
        )

    # Preserve natural reading order for broad summary/overview queries
    if _is_summary_query(query):
        selected_docs = sorted(docs, key=doc_order_key)[: settings.RERANKER_TOP_K]
        return {"reranked_docs": selected_docs}

    top_docs: List[Document] = []
    if state.get("rerank", False):
        try:
            import knovex.rag as _rag
            encoder = _rag.get_cross_encoder()
            # Cap scoring query to 400 chars so 400+ tokens remain for the passage
            scoring_query = query[:400] if len(query) > 400 else query
            pairs = [[scoring_query, doc.page_content] for doc in docs]
            t0 = time.perf_counter()
            scores = encoder.predict(pairs, show_progress_bar=False)
            logger.info(f"CrossEncoder scored {len(pairs)} pairs in {time.perf_counter()-t0:.2f}s")

            doc_scores = sorted(zip(docs, scores), key=lambda x: float(x[1]), reverse=True)
            for doc, raw_score in doc_scores:
                clamped = max(-20.0, min(20.0, float(raw_score)))
                doc.metadata["rerank_score"] = round(1.0 / (1.0 + math.exp(-clamped)), 4)
                top_docs.append(doc)
        except Exception as e:
            logger.warning(f"Reranking failed or skipped: {e}")
            top_docs = list(docs)
    else:
        top_docs = list(docs)

    is_decomposed = len(state.get("sub_queries") or []) > 1
    top_k = min(10, settings.RERANKER_TOP_K + 3) if is_decomposed else settings.RERANKER_TOP_K
    selected_docs = (
        _select_with_subquery_coverage(top_docs, top_k)
        if is_decomposed
        else top_docs[:top_k]
    )

    selected_docs.sort(key=doc_order_key)
    return {"reranked_docs": selected_docs}


def assess_evidence_node(state: RAGState) -> Dict[str, Any]:
    """
    Node 3: Assess whether retrieved chunks contain sufficient grounded evidence.

    Two-gate quality check:
      Gate A — Non-empty guard: at least 30 characters of combined content.
      Gate B — Relevance: at least one chunk has calibrated rerank_score >= 0.05
               (exempts summary queries and table chunks).
    """
    docs = state.get("reranked_docs", [])
    if not docs:
        return {"evidence_status": "insufficient"}

    combined_len = sum(len(d.page_content.strip()) for d in docs)
    if combined_len < MIN_EVIDENCE_CHARS:
        logger.info(
            f"Evidence gate A failed: combined_len={combined_len} < {MIN_EVIDENCE_CHARS}. "
            "Refusing to generate — empty or degenerate context."
        )
        return {"evidence_status": "insufficient"}

    query = state.get("search_query") or state.get("question", "")
    if _is_summary_query(query):
        return {"evidence_status": "sufficient"}

    table_chunks = [d for d in docs if d.metadata.get("is_table")]
    prose_chunks = [d for d in docs if not d.metadata.get("is_table")]

    has_viable_table = any(
        len(d.page_content.strip()) >= MIN_EVIDENCE_CHARS for d in table_chunks
    )

    if not has_viable_table:
        scores = [d.metadata.get("rerank_score") for d in prose_chunks]
        scored_chunks = [s for s in scores if s is not None]
        if scored_chunks and max(scored_chunks) < MIN_RERANK_SCORE:
            logger.info(
                f"Evidence gate B failed: best rerank_score={max(scored_chunks):.4f} < {MIN_RERANK_SCORE}. "
                "All retrieved prose chunks are semantically distant from the query."
            )
            return {"evidence_status": "insufficient"}

    return {"evidence_status": "sufficient"}


def should_generate(state: RAGState) -> str:
    """Conditional edge: Route to answer generation or polite refusal."""
    if state.get("evidence_status") == "sufficient":
        return "generate_answer"
    return "decline_to_answer"
