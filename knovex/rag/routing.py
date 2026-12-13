"""
Knovex AI - Query Routing & Normalization
Handles Roman Urdu/Hindi detection, coreference resolution, summary detection,
and heuristic-gated multi-query decomposition.
"""

from collections import OrderedDict
import logging
import re
from typing import Dict, List, Optional
from langchain_core.messages import HumanMessage, SystemMessage

logger = logging.getLogger(__name__)

# Unambiguous single-word triggers (never valid English words or common acronyms)
_STRONG_ROMAN_URDU_TRIGGERS = frozenset({
    # Question & intent words
    "kya", "kyun", "kyu", "kyunki", "kyunke", "kyunkay", "kaise", "kese", "kaisa", "kaisi",
    "kahan", "kidhar", "kitna", "kitni", "kitne", "kab", "kaun", "konsa", "konsi", "konse",
    "kaunsa", "kaunsi", "kaunse", "kis", "kisko", "kise", "kiska", "kiski", "kiske", "kinko",
    # Explanations & action verbs
    "batao", "btao", "bta", "bataiye", "batayen", "bataen", "samjhao", "samjha", "samjho",
    "dikhao", "dikha", "poochho", "pucho", "puchna", "dekho", "dekhna", "karna", "karni",
    "karne", "krna", "krni", "krne", "kro", "karo", "karein", "karen", "karta", "karti", "karte",
    # Negations, auxiliaries & modals
    "nahi", "nhi", "naheen", "hota", "hoti", "hote", "hoga", "hogi", "hoge", "honge",
    "hain", "hai", "hoon", "hun", "hy", "thi", "thay", "chahiye", "chaiye", "chahye",
    "sakta", "sakti", "sakte", "skta", "skti", "skte", "milega", "milegi", "milta", "milti",
    "milte", "jaaye", "jaye", "jaata", "jaati", "jaate", "jata", "jati", "jate",
    # Pronouns, connectors & common Urdu nouns/adverbs
    "mujhe", "mujhy", "mujhko", "mujh", "humko", "humein", "humen", "tumhe", "tumhen",
    "unhe", "unhen", "inhe", "inhen", "apna", "apni", "apne", "hamara", "hamari", "hamare",
    "hmara", "hmari", "hmare", "tumhara", "tumhari", "iska", "iski", "iske", "uska", "uski",
    "uske", "unka", "unki", "unke", "inka", "inki", "inke", "jiska", "jiski", "jiske",
    "baare", "baray", "baaray", "pehle", "pehlay", "baghair", "bina", "ilawa", "alawa",
    "agar", "lekin", "magar", "matlab", "mtlb", "zyada", "zayada", "bohot", "bahut",
    "bilkul", "shayad", "shayed", "zaroor", "zaroori", "zaroorat", "zarorat", "wajah", "waja",
    "masla", "maslay", "sawal", "sawalat", "jawab", "maloom", "maloomat", "pta", "waqt",
    "tareeqa", "tarika", "tareeka", "hisab", "hisaab", "cheez", "cheezain", "cheezein",
    "waghera", "wagera", "waghaira",
})

# Short/shorthand markers that require 2+ matches in a query to avoid English collisions
_MULTI_WORD_URDU_MARKERS = frozenset({
    "mein", "main", "aur", "ya", "par", "pe", "se", "ko", "ka", "ki", "ke", "bhi",
    "toh", "yeh", "ye", "woh", "wo", "sab", "kuch", "kuchh", "sirf", "paas", "baad",
    "na", "ni", "hn", "haan", "han", "kru", "karu", "karun", "kar", "kare",
    "raha", "rahi", "rahe", "rha", "rhi", "rhe", "aaye", "aata", "aati", "aate",
    "gaya", "gayi", "gaye", "wale", "wali", "wala", "walay", "liye", "lye", "liyay",
    "saath", "sath", "jab", "tab", "tak", "tk", "phir", "phr", "abhi", "kam", "kon",
    "ho", "hon", "pata", "andar", "bahar", "upar", "neeche", "nichay",
})

_ROMAN_URDU_MARKERS = _STRONG_ROMAN_URDU_TRIGGERS | _MULTI_WORD_URDU_MARKERS

# Bounded LRU cache for cross-lingual query normalization (caps memory at ~4096 entries).
_NORMALIZATION_CACHE: OrderedDict[str, str] = OrderedDict()
_NORMALIZATION_CACHE_MAXSIZE = 4096

_FOLLOWUP_PRONOUNS = frozenset({
    # English reference pronouns
    "it", "its", "they", "them", "their", "theirs", "this", "that", "these", "those",
    "he", "him", "his", "she", "her", "hers",
    # Roman Urdu reference pronouns
    "yeh", "ye", "yehi", "woh", "wo", "wohi",
    "iska", "iski", "iske", "isko", "ismein", "ispe", "ispar",
    "uska", "uski", "uske", "usko", "usmein", "uspe", "uspar",
    "unka", "unki", "unke", "unko", "unhe", "unhein",
    "inka", "inki", "inke", "inko", "inhe", "inhein",
})

_MAX_FOLLOWUP_WORDS = 8

_SUMMARY_QUERY_RE = re.compile(
    r"\b("
    r"summarize|summarise|summary|overview|tl;?dr|key\s+points|main\s+points|takeaways|"
    r"what\s+is\s+(?:this|the)\s+(?:doc|document|file|pdf|page|report|resume|cv)\s+about|"
    r"what\s+(?:does|is)\s+(?:this|the)\s+(?:doc|document|file|pdf)\s+(?:cover|contain|say)|"
    r"describe\s+(?:this|the)\s+(?:doc|document|file|pdf)"
    r")\b",
    re.IGNORECASE,
)

_DECOMPOSITION_CACHE: OrderedDict[str, List[str]] = OrderedDict()
_DECOMPOSITION_CACHE_MAXSIZE = 1024
_MAX_SUB_QUERIES = 4

_COMPLEX_COMPARE_RE = re.compile(
    r"\b(compare|comparison|versus|vs\.?|difference\s+between|differences\s+between|respectively)\b",
    re.IGNORECASE,
)


def is_non_english_query(query: str) -> bool:
    """
    Fast heuristic (0.005 ms) to detect Roman Urdu, Hindi, or non-English script.
    Returns True only when the query requires translation for English-document retrieval.
    """
    if not query or not query.strip():
        return False

    # 1. Non-ASCII script (Arabic/Urdu, Devanagari, Chinese, Cyrillic, etc.)
    if any(ord(c) > 127 for c in query):
        return True

    # 2. Tokenize into words
    tokens = [w.lower() for w in re.findall(r"\b[a-zA-Z]+\b", query)]
    if not tokens:
        return False

    # 3. Strong single-word triggers that are never English words
    if any(t in _STRONG_ROMAN_URDU_TRIGGERS for t in tokens):
        return True

    # 4. Multi-marker check: 2 or more Roman Urdu stop words
    matches = sum(1 for t in tokens if t in _ROMAN_URDU_MARKERS)
    return matches >= 2


def _is_summary_query(query: str) -> bool:
    """Detect broad document summary/overview requests where CrossEncoder scores are naturally low."""
    return bool(query and _SUMMARY_QUERY_RE.search(query))


def normalize_search_query(query: str, chat_history: Optional[List[Dict[str, str]]] = None) -> str:
    """
    Translates/normalizes cross-lingual queries (Roman Urdu, Urdu, Hindi, etc.)
    and resolves conversational follow-up references (pronouns) into a concise
    search phrase optimized for BM25 + dense retrieval.
    For standard independent English queries, immediately returns the query untouched (0ms).
    """
    clean_q = query.strip()
    if not clean_q:
        return clean_q

    # Coreference resolution: only enrich short follow-up queries (<= 8 words, non-summary)
    # that contain reference pronouns or are brief fragments (<= 3 words).
    # Long self-contained questions (e.g. "...how long is it?") are never polluted by prior turns.
    tokens = re.findall(r"\b[a-zA-Z]+\b", clean_q.lower())
    token_set = set(tokens)
    is_short_followup = (
        len(tokens) <= _MAX_FOLLOWUP_WORDS
        and not _is_summary_query(clean_q)
        and (bool(token_set & _FOLLOWUP_PRONOUNS) or len(tokens) <= 3)
    )
    if is_short_followup and chat_history:
        prior_user_qs = [
            m.get("content", "").strip()
            for m in chat_history
            if m.get("role") == "user" and m.get("content", "").strip()
        ]
        if prior_user_qs:
            last_q = prior_user_qs[-1]
            clean_q = f"{last_q} {clean_q}"

    if not is_non_english_query(clean_q):
        return clean_q

    # Check bounded LRU cache first — O(1) hit, moves entry to MRU position
    if clean_q in _NORMALIZATION_CACHE:
        _NORMALIZATION_CACHE.move_to_end(clean_q)
        return _NORMALIZATION_CACHE[clean_q]

    import knovex.rag as _rag
    llm = _rag.get_chat_llm(max_tokens=512, reasoning_effort="low")
    if llm is None:
        return clean_q

    prompt = (
        "You are a search query normalizer for an English document search engine.\n"
        "Convert the user's question into a concise English search phrase (3 to 10 words) "
        "optimized for keyword and semantic retrieval.\n"
        "Preserve numbers, specific terms, and key conditions.\n"
        "Return ONLY the English search phrase, with no quotes, preamble, or punctuation."
    )

    try:
        response = llm.invoke([
            SystemMessage(content=prompt),
            HumanMessage(content=clean_q),
        ])
        translated = response.content.strip().strip('"').strip("'")
        if translated and len(translated) > 2:
            logger.info(f"Query normalized for retrieval: '{clean_q}' -> '{translated}'")
            _NORMALIZATION_CACHE[clean_q] = translated
            _NORMALIZATION_CACHE.move_to_end(clean_q)
            if len(_NORMALIZATION_CACHE) > _NORMALIZATION_CACHE_MAXSIZE:
                _NORMALIZATION_CACHE.popitem(last=False)
            return translated
    except Exception as e:
        logger.warning(f"Query normalization failed, falling back to original query: {e}")

    return clean_q


def _is_complex_query(query: str) -> bool:
    """
    Fast heuristic (0.005 ms) to detect multi-part or comparative queries that
    benefit from sub-query decomposition. Returns False for simple single-topic
    and broad summary queries so they incur 0 ms extra overhead.
    """
    if not query or not query.strip() or _is_summary_query(query):
        return False

    words = re.findall(r"\b\w+\b", query)
    if len(words) < 6:
        return False

    if _COMPLEX_COMPARE_RE.search(query):
        return True

    if query.count("?") >= 2:
        return True

    has_list_structure = ("," in query or bool(re.search(r"\band\b", query, re.IGNORECASE))) and len(words) >= 8
    if has_list_structure:
        return True

    return len(words) > 24


def decompose_query(query: str) -> List[str]:
    """
    Splits a complex multi-part/comparative query into 2-4 focused English search phrases.
    Simple and summary queries bypass the LLM and immediately return [query].
    Falls back cleanly to [query] on any LLM error or rate limit.
    """
    clean_q = query.strip()
    if not clean_q or not _is_complex_query(clean_q):
        return [clean_q] if clean_q else []

    if clean_q in _DECOMPOSITION_CACHE:
        _DECOMPOSITION_CACHE.move_to_end(clean_q)
        return list(_DECOMPOSITION_CACHE[clean_q])

    import knovex.rag as _rag
    llm = _rag.get_chat_llm(max_tokens=512, reasoning_effort="low")
    if llm is None:
        return [clean_q]

    prompt = (
        "Break the user's multi-part question into 2 to 4 concise, independent English search phrases "
        "(3 to 8 words each) for document lookup.\n"
        "Only create sub-queries for distinct facts, rules, or entities to look up — never create "
        "sub-queries for arithmetic, totals, or comparisons.\n"
        "Preserve exact terms, names, grades, and numbers.\n"
        "Return ONLY one search phrase per line, with no numbering, bullets, or quotes."
    )

    try:
        response = llm.invoke([
            SystemMessage(content=prompt),
            HumanMessage(content=clean_q),
        ])
        raw_lines = response.content.strip().splitlines()
        sub_queries: List[str] = []
        seen_lower = set()
        for line in raw_lines:
            cleaned = re.sub(r"^[\s\-*•\d.)]+", "", line).strip().strip('"').strip("'")
            if len(cleaned) > 2 and cleaned.lower() not in seen_lower:
                seen_lower.add(cleaned.lower())
                sub_queries.append(cleaned)
            if len(sub_queries) >= _MAX_SUB_QUERIES:
                break

        if len(sub_queries) >= 2:
            logger.info(f"Query decomposed into {len(sub_queries)} sub-queries: {sub_queries}")
            _DECOMPOSITION_CACHE[clean_q] = sub_queries
            _DECOMPOSITION_CACHE.move_to_end(clean_q)
            if len(_DECOMPOSITION_CACHE) > _DECOMPOSITION_CACHE_MAXSIZE:
                _DECOMPOSITION_CACHE.popitem(last=False)
            return list(sub_queries)
    except Exception as e:
        logger.warning(f"Query decomposition failed, falling back to single query: {e}")

    return [clean_q]
