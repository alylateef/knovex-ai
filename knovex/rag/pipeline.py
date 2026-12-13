"""
Knovex AI - LangGraph Workflow & Streaming RAG Pipeline
Orchestrates query normalization, retrieval, reranking, evidence gating,
synchronous LangGraph execution, and real-time SSE streaming.
"""

from functools import lru_cache
import logging
import time
from typing import Any, Dict, List, Optional
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph

from knovex.observability import get_langsmith_config
from knovex.rag.prompts import (
    SYSTEM_PROMPT,
    _build_user_prompt,
    _get_retry_llm_and_docs,
    _normalize_citation_markers,
    extract_citations,
    format_context,
)
from knovex.rag.retrieval import (
    RAGState,
    assess_evidence_node,
    rerank_node,
    retrieve_node,
    should_generate,
)
from knovex.rag.routing import decompose_query, normalize_search_query

logger = logging.getLogger(__name__)


def _is_retryable_llm_error(err_str: str) -> bool:
    """Return True when an LLM error is a 413 payload-too-large or 429 rate-limit error."""
    return "413" in err_str or "too large" in err_str or "rate_limit" in err_str or "429" in err_str


def normalize_query_node(state: RAGState) -> Dict[str, Any]:
    """Node 0: Pre-retrieval cross-lingual normalization, coreference resolution, and gated decomposition."""
    q = state.get("question", "")
    history = state.get("chat_history")
    sq = normalize_search_query(q, chat_history=history)
    sub_qs = decompose_query(sq)
    return {"search_query": sq, "sub_queries": sub_qs}


def generate_answer_node(state: RAGState) -> Dict[str, Any]:
    """Node 4: Call LLM with strict grounding prompt and mapped citations [1], [2]."""
    query = state["question"]
    docs = state.get("reranked_docs", [])
    history = state.get("chat_history") or []
    context_str, metadata_by_index = format_context(docs)
    user_prompt = _build_user_prompt(query, context_str, history)
    import knovex.rag as _rag
    llm = _rag.get_chat_llm()

    if llm is not None:
        try:
            response = llm.invoke([
                SystemMessage(content=SYSTEM_PROMPT),
                HumanMessage(content=user_prompt),
            ])
            answer = response.content
        except Exception as e:
            err_str = str(e).lower()
            logger.warning(f"LLM API invocation error: {e}")
            if _is_retryable_llm_error(err_str) and len(docs) > 0:
                try:
                    retry_llm, retry_docs, retry_chars = _get_retry_llm_and_docs(err_str, docs, llm)
                    compact_ctx, compact_meta = format_context(retry_docs, max_chars=retry_chars)
                    retry_prompt = _build_user_prompt(query, compact_ctx, history)
                    response = retry_llm.invoke([
                        SystemMessage(content=SYSTEM_PROMPT),
                        HumanMessage(content=retry_prompt),
                    ])
                    answer = response.content
                    metadata_by_index = compact_meta
                except Exception as retry_e:
                    logger.error(f"Retry invocation also failed: {retry_e}")
                    answer = (
                        "I located relevant information in your uploaded workspace documents, but the language model "
                        "temporarily encountered a rate limit or timeout while generating the answer. "
                        "Please wait a moment and try asking again."
                    )
            else:
                answer = (
                    "I located relevant information in your uploaded workspace documents, but the language model "
                    "temporarily encountered a rate limit or timeout while generating the answer. "
                    "Please wait a moment and try asking again."
                )
    else:
        answer = "No LLM API key configured. Add GROQ_API_KEY in .env to enable live LLM generation."

    answer = _normalize_citation_markers(answer)
    citations = extract_citations(answer, metadata_by_index)
    return {"answer": answer, "citations": citations}


def decline_to_answer_node(state: RAGState) -> Dict[str, Any]:
    """Node 5: Grounded refusal when evidence is insufficient."""
    return {
        "answer": "I do not have sufficient information in the uploaded tenant documents to answer your question accurately.",
        "citations": [],
        "evidence_status": "insufficient",
    }


def build_rag_graph() -> Any:
    """Builds and compiles the LangGraph StateGraph workflow."""
    workflow = StateGraph(RAGState)

    workflow.add_node("normalize_query", normalize_query_node)
    workflow.add_node("retrieve", retrieve_node)
    workflow.add_node("rerank", rerank_node)
    workflow.add_node("assess_evidence", assess_evidence_node)
    workflow.add_node("generate_answer", generate_answer_node)
    workflow.add_node("decline_to_answer", decline_to_answer_node)

    workflow.set_entry_point("normalize_query")
    workflow.add_edge("normalize_query", "retrieve")
    workflow.add_edge("retrieve", "rerank")
    workflow.add_edge("rerank", "assess_evidence")
    workflow.add_conditional_edges(
        "assess_evidence",
        should_generate,
        {
            "generate_answer": "generate_answer",
            "decline_to_answer": "decline_to_answer",
        },
    )
    workflow.add_edge("generate_answer", END)
    workflow.add_edge("decline_to_answer", END)

    return workflow.compile()


@lru_cache(maxsize=1)
def get_rag_graph():
    """Lazily compile and cache the LangGraph StateGraph workflow."""
    return build_rag_graph()


def run_rag_pipeline(
    question: str,
    tenant_id: str,
    rerank: bool = False,
    chat_history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """Synchronous/convenience wrapper to run the LangGraph RAG pipeline."""
    initial_state: RAGState = {
        "question": question,
        "search_query": question,
        "sub_queries": [],
        "tenant_id": tenant_id,
        "rerank": rerank,
        "chat_history": chat_history,
        "retrieved_docs": [],
        "reranked_docs": [],
        "evidence_status": "insufficient",
        "answer": "",
        "citations": [],
    }
    graph = get_rag_graph()
    run_config = get_langsmith_config(
        tenant_id=tenant_id,
        run_name=f"knovex_rag_{tenant_id[:8]}",
        mode="sync",
        extra_metadata={"rerank": rerank},
    )
    return graph.invoke(initial_state, config=run_config)


def stream_rag_pipeline(
    question: str,
    tenant_id: str,
    rerank: bool = False,
    chat_history: Optional[List[Dict[str, str]]] = None,
):
    """
    Generator that performs retrieval & reranking, yields initial metadata/citations,
    streams LLM tokens in real-time, and yields the final complete response.
    """
    # 0. Query normalization, coreference resolution, and gated multi-query decomposition
    t_norm_start = time.perf_counter()
    search_query = normalize_search_query(question, chat_history=chat_history)
    sub_queries = decompose_query(search_query)
    norm_ms = max(0, int((time.perf_counter() - t_norm_start) * 1000))

    # 1. Retrieve candidates via hybrid search (single or multi-query)
    t_ret_start = time.perf_counter()
    retrieve_res = retrieve_node({
        "tenant_id": tenant_id,
        "question": question,
        "search_query": search_query,
        "sub_queries": sub_queries,
    })
    docs = retrieve_res.get("retrieved_docs", [])
    retrieval_ms = max(1, int((time.perf_counter() - t_ret_start) * 1000))

    # 2. CrossEncoder Rerank
    t_rerank_start = time.perf_counter()
    rerank_res = rerank_node({
        "tenant_id": tenant_id,
        "question": question,
        "search_query": search_query,
        "sub_queries": sub_queries,
        "rerank": rerank,
        "retrieved_docs": docs,
    })
    reranked_docs = rerank_res.get("reranked_docs", [])
    rerank_ms = max(1, int((time.perf_counter() - t_rerank_start) * 1000)) if rerank else 0

    server_timings = {
        "retrieval_ms": retrieval_ms,
        "rerank_ms": rerank_ms,
    }
    if norm_ms > 0:
        server_timings["norm_ms"] = norm_ms

    # 3. Assess evidence
    evidence_res = assess_evidence_node({
        "question": question,
        "search_query": search_query,
        "reranked_docs": reranked_docs,
    })
    evidence_status = evidence_res.get("evidence_status", "insufficient")

    if evidence_status != "sufficient" or not reranked_docs:
        has_any_docs = False
        try:
            from knovex.database import get_sync_db_context
            from knovex.models import Document as DocModel
            with get_sync_db_context() as sync_db:
                has_any_docs = sync_db.query(DocModel).filter(DocModel.tenant_id == tenant_id).first() is not None
        except Exception:
            has_any_docs = True

        if not has_any_docs:
            refusal_text = "No documents have been uploaded to this workspace yet. Please upload a PDF, DOCX, CSV, or TXT file from the left sidebar to start asking questions."
        else:
            decline_res = decline_to_answer_node({})
            refusal_text = decline_res["answer"]

        yield {
            "type": "metadata",
            "citations": [],
            "evidence_status": "insufficient",
            "server_timings": server_timings,
        }
        yield {"type": "delta", "content": refusal_text}
        yield {"type": "done", "answer": refusal_text, "citations": [], "evidence_status": "insufficient"}
        return

    # 4. Format context blocks and yield initial metadata
    context_str, metadata_by_index = format_context(reranked_docs)
    yield {
        "type": "metadata",
        "citations": list(metadata_by_index.values()),
        "evidence_status": "sufficient",
        "server_timings": server_timings,
    }

    user_prompt = _build_user_prompt(question, context_str, chat_history)
    import knovex.rag as _rag
    llm = _rag.get_chat_llm()

    t_llm_start = time.perf_counter()
    full_answer_parts = []
    if llm is not None:
        stream_config = get_langsmith_config(
            tenant_id=tenant_id,
            run_name=f"knovex_stream_{tenant_id[:8]}",
            mode="streaming",
            extra_metadata={"evidence_status": "sufficient"},
        )
        try:
            for chunk in llm.stream(
                [
                    SystemMessage(content=SYSTEM_PROMPT),
                    HumanMessage(content=user_prompt),
                ],
                config=stream_config,
            ):
                token = chunk.content
                if token:
                    full_answer_parts.append(token)
                    yield {"type": "delta", "content": token}
        except Exception as e:
            err_str = str(e).lower()
            logger.warning(f"LLM streaming error: {e}")
            retried = False

            if _is_retryable_llm_error(err_str) and len(reranked_docs) > 0:
                try:
                    retry_llm, retry_docs, retry_chars = _get_retry_llm_and_docs(err_str, reranked_docs, llm)
                    compact_ctx, _ = format_context(retry_docs, max_chars=retry_chars)
                    retry_prompt = _build_user_prompt(question, compact_ctx, chat_history)
                    for chunk in retry_llm.stream(
                        [
                            SystemMessage(content=SYSTEM_PROMPT),
                            HumanMessage(content=retry_prompt),
                        ],
                        config=stream_config,
                    ):
                        token = chunk.content
                        if token:
                            full_answer_parts.append(token)
                            yield {"type": "delta", "content": token}
                    retried = True
                except Exception as retry_e:
                    logger.error(f"Streaming retry also failed: {retry_e}")

            if not retried:
                clean_fallback = (
                    "I located relevant information in your uploaded workspace documents, but the AI model "
                    "temporarily encountered a rate limit or timeout while streaming the response. "
                    "Please wait a moment and try asking again."
                )
                full_answer_parts.append(clean_fallback)
                yield {"type": "delta", "content": clean_fallback}
    else:
        fallback = (
            "No live LLM API key configured. Please set GROQ_API_KEY in your environment to enable AI generation."
        )
        full_answer_parts.append(fallback)
        yield {"type": "delta", "content": fallback}

    full_answer = _normalize_citation_markers("".join(full_answer_parts))
    citations = extract_citations(full_answer, metadata_by_index)
    llm_ms = max(10, int((time.perf_counter() - t_llm_start) * 1000))

    complete_timings = {
        "retrieval_ms": retrieval_ms,
        "rerank_ms": rerank_ms,
        "llm_ms": llm_ms,
    }
    for cit in citations:
        cit["server_timings"] = complete_timings

    yield {
        "type": "done",
        "answer": full_answer,
        "citations": citations,
        "evidence_status": "sufficient",
        "server_timings": complete_timings,
    }
