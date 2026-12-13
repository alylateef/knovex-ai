"""
Knovex AI - RAG Pipeline Engine Package
Re-exports all public and internal RAG symbols for backwards-compatible imports
(`from knovex.rag import ...`).
"""

from knovex.rag.clients import (
    _FALLBACK_GROQ_MODEL,
    get_chat_llm,
    get_cross_encoder,
    get_dense_embeddings,
    get_qdrant_client,
    get_sparse_embeddings,
    get_vector_store,
    settings,
)
from knovex.rag.pipeline import (
    build_rag_graph,
    decline_to_answer_node,
    generate_answer_node,
    get_rag_graph,
    normalize_query_node,
    run_rag_pipeline,
    stream_rag_pipeline,
)
from knovex.rag.prompts import (
    SYSTEM_PROMPT,
    _build_user_prompt,
    _get_retry_llm_and_docs,
    _normalize_citation_markers,
    _stitch_adjacent_chunks,
    extract_citations,
    format_context,
)
from knovex.rag.retrieval import (
    MIN_EVIDENCE_CHARS,
    MIN_RERANK_SCORE,
    RAGState,
    _deduplicate_docs,
    _interleave_and_dedup,
    _select_with_subquery_coverage,
    assess_evidence_node,
    rerank_node,
    retrieve_node,
    should_generate,
)
from knovex.rag.routing import (
    _DECOMPOSITION_CACHE,
    _NORMALIZATION_CACHE,
    _is_complex_query,
    _is_summary_query,
    decompose_query,
    is_non_english_query,
    normalize_search_query,
)

__all__ = [
    "MIN_EVIDENCE_CHARS",
    "MIN_RERANK_SCORE",
    "RAGState",
    "SYSTEM_PROMPT",
    "_DECOMPOSITION_CACHE",
    "_FALLBACK_GROQ_MODEL",
    "_NORMALIZATION_CACHE",
    "_build_user_prompt",
    "_deduplicate_docs",
    "_get_retry_llm_and_docs",
    "_interleave_and_dedup",
    "_is_complex_query",
    "_is_summary_query",
    "_normalize_citation_markers",
    "_select_with_subquery_coverage",
    "_stitch_adjacent_chunks",
    "assess_evidence_node",
    "build_rag_graph",
    "decline_to_answer_node",
    "decompose_query",
    "extract_citations",
    "format_context",
    "generate_answer_node",
    "get_chat_llm",
    "get_cross_encoder",
    "get_dense_embeddings",
    "get_qdrant_client",
    "get_rag_graph",
    "get_sparse_embeddings",
    "get_vector_store",
    "is_non_english_query",
    "normalize_query_node",
    "normalize_search_query",
    "rerank_node",
    "retrieve_node",
    "run_rag_pipeline",
    "settings",
    "should_generate",
    "stream_rag_pipeline",
]
