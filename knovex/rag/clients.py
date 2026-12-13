"""
Knovex AI - RAG Model & Vector Store Clients
Initializes and caches Qdrant, dense/sparse embeddings, CrossEncoder, and LLM clients.
"""

from functools import lru_cache
import logging
import os
from typing import Any, Dict, Optional
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

from knovex.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# Model and cache configuration
os.environ["HF_HOME"] = str(settings.HF_HOME)
os.environ["SENTENCE_TRANSFORMERS_HOME"] = str(settings.HF_HOME)
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
if settings.HUGGINGFACE_API_KEY:
    os.environ["HF_TOKEN"] = settings.HUGGINGFACE_API_KEY
    os.environ["HUGGINGFACEHUB_API_TOKEN"] = settings.HUGGINGFACE_API_KEY

_FALLBACK_GROQ_MODEL = "openai/gpt-oss-20b"


@lru_cache(maxsize=1)
def get_dense_embeddings():
    """Lazily load HuggingFaceEmbeddings once and cache in memory."""
    from langchain_huggingface import HuggingFaceEmbeddings

    logger.info(f"Loading dense embedding: {settings.DENSE_MODEL_NAME}")
    model_kwargs = {"device": "cpu"}
    if settings.HUGGINGFACE_API_KEY:
        model_kwargs["token"] = settings.HUGGINGFACE_API_KEY
    return HuggingFaceEmbeddings(
        model_name=settings.DENSE_MODEL_NAME,
        cache_folder=str(settings.HF_HOME),
        model_kwargs=model_kwargs,
        encode_kwargs={"normalize_embeddings": True, "batch_size": 64},
    )


@lru_cache(maxsize=1)
def get_sparse_embeddings():
    """Lazily load FastEmbedSparse once and cache in memory."""
    from langchain_qdrant import FastEmbedSparse

    logger.info(f"Loading sparse BM25: {settings.SPARSE_MODEL_NAME}")
    return FastEmbedSparse(
        model_name=settings.SPARSE_MODEL_NAME,
        cache_dir=str(settings.FASTEMBED_CACHE_DIR),
    )


@lru_cache(maxsize=1)
def get_cross_encoder():
    """Lazily load CrossEncoder once and cache in memory."""
    from sentence_transformers import CrossEncoder

    logger.info(f"Loading CrossEncoder: {settings.RERANKER_MODEL_NAME}")
    return CrossEncoder(
        settings.RERANKER_MODEL_NAME,
        cache_folder=str(settings.HF_HOME),
        max_length=512,
    )


@lru_cache(maxsize=1)
def get_qdrant_client() -> QdrantClient:
    """Connect to Qdrant client once and cache connection."""
    logger.info(f"Connecting to Qdrant at {settings.QDRANT_URL}")
    if settings.QDRANT_URL.startswith("http://") or settings.QDRANT_URL.startswith("https://"):
        return QdrantClient(
            url=settings.QDRANT_URL,
            api_key=settings.QDRANT_API_KEY if settings.QDRANT_API_KEY else None,
            timeout=10.0,
        )
    return QdrantClient(path=settings.QDRANT_URL)


@lru_cache(maxsize=1)
def get_vector_store():
    """Returns a cached QdrantVectorStore with native hybrid (Dense + BM25) search."""
    from langchain_qdrant import QdrantVectorStore, RetrievalMode

    client = get_qdrant_client()
    col_name = settings.QDRANT_COLLECTION_NAME

    try:
        cols = [c.name for c in client.get_collections().collections]
        if col_name not in cols:
            client.create_collection(
                collection_name=col_name,
                vectors_config={"dense": qmodels.VectorParams(size=384, distance=qmodels.Distance.COSINE)},
                sparse_vectors_config={"sparse": qmodels.SparseVectorParams(modifier=qmodels.Modifier.IDF)},
            )
            client.create_payload_index(
                collection_name=col_name,
                field_name="metadata.tenant_id",
                field_schema=qmodels.PayloadSchemaType.KEYWORD,
            )
    except Exception as e:
        logger.warning(f"Qdrant collection check: {e}")

    return QdrantVectorStore(
        client=client,
        collection_name=col_name,
        embedding=get_dense_embeddings(),
        sparse_embedding=get_sparse_embeddings(),
        retrieval_mode=RetrievalMode.HYBRID,
        vector_name="dense",
        sparse_vector_name="sparse",
    )


def get_chat_llm(
    max_tokens: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    model_override: Optional[str] = None,
):
    """Initializes the configured LLM instance (Groq or xAI) with model-aware token & reasoning limits."""
    model_name = model_override or settings.GROQ_MODEL
    is_qwen = "qwen" in model_name.lower()
    is_gpt_oss = "gpt-oss" in model_name.lower()

    if max_tokens is not None:
        resolved_max = max_tokens
    elif is_qwen:
        resolved_max = min(768, max(512, getattr(settings, "GROK_MAX_TOKENS", 768)))
    else:
        resolved_max = max(2048, getattr(settings, "GROK_MAX_TOKENS", 2048))

    if settings.GROQ_API_KEY and settings.GROQ_API_KEY.strip() and not settings.GROQ_API_KEY.startswith("gsk-your"):
        try:
            from langchain_groq import ChatGroq

            groq_kwargs: Dict[str, Any] = {
                "groq_api_key": settings.GROQ_API_KEY,
                "model_name": model_name,
                "temperature": settings.GROK_TEMPERATURE,
                "max_tokens": resolved_max,
            }
            # Answer generation uses 'medium' reasoning for logical accuracy on policy conditions;
            # helper calls (normalization/decomposition) pass 'low' for speed.
            if is_gpt_oss:
                groq_kwargs["reasoning_effort"] = reasoning_effort or "medium"
            return ChatGroq(**groq_kwargs)
        except Exception as e:
            logger.error(f"Failed to initialize ChatGroq: {e}")

    if settings.XAI_API_KEY and settings.XAI_API_KEY.strip() and not settings.XAI_API_KEY.startswith("xai-your"):
        try:
            from langchain_xai import ChatXAI

            return ChatXAI(
                xai_api_key=settings.XAI_API_KEY,
                model=settings.GROK_MODEL,
                temperature=settings.GROK_TEMPERATURE,
                max_tokens=resolved_max,
            )
        except Exception as e:
            logger.error(f"Failed to initialize ChatXAI: {e}")
    return None
