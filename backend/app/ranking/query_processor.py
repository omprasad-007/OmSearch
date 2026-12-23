import re
import unicodedata
from dataclasses import dataclass, field
from typing import List, Dict, Set, Optional, Tuple


STOP_WORDS: Set[str] = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "in", "at", "of", "on", "for", "to", "by", "with", "about", "as",
    "from", "into", "that", "this", "these", "those", "and", "or", "but",
    "what", "where", "which", "who", "whom", "how", "why", "when",
    "my", "your", "his", "her", "its", "their", "our", "me", "you",
    "him", "them", "us", "can", "could", "should", "would", "do", "does", "did",
}

_OPERATOR_RE = re.compile(r"\b(site|domain|lang):([^\s\"']+)", re.IGNORECASE)


@dataclass
class ProcessedQuery:
    raw_query: str
    normalized_query: str
    tokens: List[str]
    quoted_phrases: List[str]
    intent: str  # informational, navigational, technical, freshness, general
    intent_confidence: float
    has_technical_identifiers: bool
    spelling_suggestion: Optional[str] = None
    expanded_synonyms: List[str] = field(default_factory=list)
    content_tokens: List[str] = field(default_factory=list)
    domain_filter: Optional[str] = None
    language_filter: Optional[str] = None


# Known technical keywords, file extensions, and language tokens
TECHNICAL_PATTERNS = [
    re.compile(r"\b(def|class|import|async|await|function|return|struct|fn|var|const|let)\b", re.I),
    re.compile(r"\b(api|http|https|json|sql|xml|html|css|orm|rest|grpc|crud|oauth|jwt)\b", re.I),
    re.compile(r"\b(error|exception|traceback|syntaxerror|typeerror|nullpointer|failed|errno)\b", re.I),
    re.compile(r"\b\w+\.(py|js|ts|tsx|jsx|rs|go|cpp|c|java|sql|sh|yaml|yml|json|md)\b", re.I),
    re.compile(r"[a-zA-Z0-9_]+::[a-zA-Z0-9_]+|[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+\(\)"),  # method calls
]

NAVIGATIONAL_PATTERNS = [
    re.compile(r"\b(docs|documentation|official|homepage|download|github|repo|login|signup|portal)\b", re.I),
    re.compile(r"^[a-zA-Z0-9-]+\.(com|org|io|dev|net|edu|gov)(/.*)?$", re.I),  # direct domain-like query
]

FRESHNESS_PATTERNS = [
    re.compile(r"\b(latest|recent|new in|release|releases|updates|changelog|current|today|roadmap|202[4-9])\b", re.I),
]

INFORMATIONAL_PATTERNS = [
    re.compile(r"\b(what is|how to|why does|guide|tutorial|overview|example|introduction|learn|difference between)\b", re.I),
]


class QueryProcessor:
    """
    Lightweight, modular query processor handling:
    1. Normalization & quoted phrase extraction.
    2. Rule-based intent classification.
    3. Technical identifier detection.
    4. Conservative spelling correction using known lexicon.
    """

    def __init__(self, vocabulary: Optional[Set[str]] = None):
        self.vocabulary = vocabulary or {
            "python", "opensearch", "postgresql", "postgres", "fastapi", "react", "sqlite",
            "database", "indexing", "algorithm", "algorithms", "framework", "typescript",
            "javascript", "kubernetes", "docker", "rust", "golang", "linux", "async",
            "asyncio", "crawler", "crawling", "pagerank", "ranking", "retrieval",
            "tutorial", "documentation", "query", "search", "engine", "schema",
            "serverless", "component", "interface", "protocol", "status", "quantum",
            "machine", "learning", "artificial", "intelligence", "neural", "network",
            "transformer", "distributed", "consensus", "cryptography", "security",
            "architecture", "performance", "optimization", "concurrency", "wikipedia",
        }

    def extend_vocabulary(self, terms: Set[str] | List[str]) -> None:
        """Enrich spell-check lexicon with verified indexed terms."""
        for t in terms:
            clean = t.strip().lower()
            if len(clean) >= 4 and clean.isalpha():
                self.vocabulary.add(clean)

    def process(self, raw_query: str) -> ProcessedQuery:
        clean_raw = raw_query.strip()
        if not clean_raw:
            return ProcessedQuery(
                raw_query="",
                normalized_query="",
                tokens=[],
                quoted_phrases=[],
                intent="general",
                intent_confidence=1.0,
                has_technical_identifiers=False,
                content_tokens=[],
            )

        # 1. Unicode NFKC normalization
        norm_text = unicodedata.normalize("NFKC", clean_raw)

        # 1b. Parse inline search operators (site:, domain:, lang:)
        domain_filter: Optional[str] = None
        language_filter: Optional[str] = None

        def _extract_op(match: re.Match) -> str:
            nonlocal domain_filter, language_filter
            op = match.group(1).lower()
            val = match.group(2).strip().lower()
            if op in ("site", "domain") and val and not domain_filter:
                domain_filter = val
            elif op == "lang" and val and not language_filter:
                language_filter = val
            return " "

        text_without_ops = _OPERATOR_RE.sub(_extract_op, norm_text)

        # 2. Extract quoted phrases: "search term"
        quoted_phrases = [
            m.strip() for m in re.findall(r'"([^"]+)"', text_without_ops) if m.strip()
        ]

        # 3. Normalized text (remove quotes but preserve inner terms)
        clean_no_quotes = re.sub(r'["\']', " ", text_without_ops)
        # Collapse multiple spaces
        normalized = " ".join(clean_no_quotes.split())

        # 4. Tokenization: split on whitespace while keeping technical characters
        tokens = [t.lower() for t in normalized.split() if t]
        content_tokens = [t for t in tokens if t not in STOP_WORDS] or list(tokens)

        # 5. Technical identifier detection
        has_tech = any(pattern.search(clean_raw) for pattern in TECHNICAL_PATTERNS) or any(
            "_" in t or "." in t or "::" in t for t in tokens
        )

        # 6. Intent classification
        intent, confidence = self._classify_intent(clean_raw, tokens)

        # 7. Conservative spelling suggestion
        suggestion = self._generate_spelling_suggestion(tokens)

        return ProcessedQuery(
            raw_query=clean_raw,
            normalized_query=normalized.lower(),
            tokens=tokens,
            quoted_phrases=quoted_phrases,
            intent=intent,
            intent_confidence=confidence,
            has_technical_identifiers=has_tech,
            spelling_suggestion=suggestion,
            content_tokens=content_tokens,
            domain_filter=domain_filter,
            language_filter=language_filter,
        )

    def _classify_intent(self, raw_query: str, tokens: List[str]) -> Tuple[str, float]:
        q_lower = raw_query.lower()

        # Score matching rules
        tech_score = sum(1 for p in TECHNICAL_PATTERNS if p.search(q_lower))
        nav_score = sum(1 for p in NAVIGATIONAL_PATTERNS if p.search(q_lower))
        fresh_score = sum(1 for p in FRESHNESS_PATTERNS if p.search(q_lower))
        info_score = sum(1 for p in INFORMATIONAL_PATTERNS if p.search(q_lower))

        # Check intent priority
        if fresh_score > 0 and fresh_score >= max(nav_score, info_score):
            return "freshness", min(0.9, 0.6 + (fresh_score * 0.15))
        if nav_score > 0 and nav_score >= max(tech_score, info_score):
            return "navigational", min(0.95, 0.7 + (nav_score * 0.15))
        if info_score > 0 and info_score >= tech_score:
            return "informational", min(0.9, 0.6 + (info_score * 0.15))
        if tech_score > 0:
            return "technical", min(0.9, 0.6 + (tech_score * 0.15))

        return "general", 0.5

    def _generate_spelling_suggestion(self, tokens: List[str]) -> Optional[str]:
        """
        Produce a suggestion only when a single word differs from a known vocabulary word
        by edit distance 1 or transposition, without touching technical identifiers.
        """
        corrected = []
        any_changed = False

        for t in tokens:
            # Skip short words, numbers, and technical identifiers
            if len(t) <= 3 or t.isdigit() or "_" in t or "." in t:
                corrected.append(t)
                continue

            if t in self.vocabulary:
                corrected.append(t)
                continue

            # Look for closest match (edit distance 1; allow distance 2 only for longer words >= 7 chars)
            max_dist = 2 if len(t) >= 7 else 1
            best_match = None
            best_dist = max_dist + 1
            for candidate in self.vocabulary:
                d = self._levenshtein_distance(t, candidate, max_distance=max_dist)
                if d <= max_dist and d < best_dist:
                    best_dist = d
                    best_match = candidate
                    if d == 1:
                        break

            if best_match:
                corrected.append(best_match)
                any_changed = True
            else:
                corrected.append(t)

        if any_changed:
            return " ".join(corrected)
        return None

    @staticmethod
    def _levenshtein_distance(s1: str, s2: str, max_distance: int = 1) -> int:
        if abs(len(s1) - len(s2)) > max_distance:
            return max_distance + 1  # Prune early
        if s1 == s2:
            return 0
        if len(s1) == 0:
            return len(s2)
        if len(s2) == 0:
            return len(s1)

        v0 = list(range(len(s2) + 1))
        v1 = [0] * (len(s2) + 1)

        for i in range(len(s1)):
            v1[0] = i + 1
            for j in range(len(s2)):
                cost = 0 if s1[i] == s2[j] else 1
                v1[j + 1] = min(v1[j] + 1, v0[j + 1] + 1, v0[j] + cost)
            v0, v1 = v1, v0

        return v0[len(s2)]
