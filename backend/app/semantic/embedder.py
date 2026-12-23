"""
OM Search — Phase 6 Pluggable Embedding Providers

Honest note:
- Default `HashedNgramEmbedder` (`om-hashed-ngram-384`, v1) uses deterministic
  character n-grams (3-5), normalized word tokens, and lightweight suffix stems
  projected into an L2-normalized vector using pure Python stdlib.
  Resource footprint: 0 MB model download, < 5 MB RAM, sub-millisecond inference.
  It improves morphological, typo, and partial-overlap recall, but it is NOT a
  transformer language model.
- For true neural semantic paraphrasing, install `fastembed` and set
  `SEMANTIC_MODEL_PROVIDER=fastembed` (default ONNX model: `BAAI/bge-small-en-v1.5`,
  ~67 MB download, 384-dim).
"""
import hashlib
import logging
import math
import re
from abc import ABC, abstractmethod
from typing import List, Optional

from app.core.config import get_settings

logger = logging.getLogger("om_semantic.embedder")

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SIMPLE_SUFFIXES = ("ingly", "edly", "ation", "ition", "ment", "ness", "ing", "ies", "ers", "ed", "es", "s")


def _light_stem(token: str) -> str:
    if len(token) <= 4:
        return token
    for suf in _SIMPLE_SUFFIXES:
        if token.endswith(suf) and len(token) - len(suf) >= 3:
            if suf == "ies":
                return token[:-3] + "y"
            return token[: -len(suf)]
    return token


class EmbeddingProvider(ABC):
    @property
    @abstractmethod
    def model_name(self) -> str: ...

    @property
    @abstractmethod
    def model_version(self) -> str: ...

    @property
    @abstractmethod
    def dimensions(self) -> int: ...

    @abstractmethod
    def embed_text(self, text: str) -> List[float]: ...

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        return [self.embed_text(t) for t in texts]


class HashedNgramEmbedder(EmbeddingProvider):
    """
    Zero-dependency, deterministic L2-normalized feature-hashing embedder.
    Combines word tokens (weight 2.0), stemmed tokens (weight 1.5), and
    character 3-5 n-grams (weight 0.6) so typos and word variations map closely.
    """

    def __init__(
        self,
        dimensions: int = 384,
        model_name: str = "om-hashed-ngram-384",
        model_version: str = "v1",
    ):
        self._dim = max(32, int(dimensions))
        self._model_name = model_name
        self._model_version = model_version

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def dimensions(self) -> int:
        return self._dim

    def _hash_feature(self, feature: str) -> tuple[int, float]:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest[:4], "little")
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        return h % self._dim, sign

    def embed_text(self, text: str) -> List[float]:
        vec = [0.0] * self._dim
        if not text:
            return vec

        tokens = _TOKEN_RE.findall(text.lower()[:4000])
        if not tokens:
            return vec

        for tok in tokens:
            idx, sign = self._hash_feature(f"w:{tok}")
            vec[idx] += 2.0 * sign

            stem = _light_stem(tok)
            if stem != tok:
                s_idx, s_sign = self._hash_feature(f"s:{stem}")
                vec[s_idx] += 1.5 * s_sign

            padded = f"<{tok}>"
            max_n = min(5, len(padded))
            for n in range(3, max_n + 1):
                for i in range(len(padded) - n + 1):
                    gram = padded[i : i + n]
                    g_idx, g_sign = self._hash_feature(f"c:{gram}")
                    vec[g_idx] += 0.6 * g_sign

        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [round(v / norm, 6) for v in vec]
        return vec


class FastEmbedProvider(EmbeddingProvider):
    """
    Optional ONNX dense embedding adapter using `fastembed` (e.g. BAAI/bge-small-en-v1.5).
    Activated strictly when SEMANTIC_MODEL_PROVIDER=fastembed and the library is installed.
    """

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", model_version: str = "v1"):
        from fastembed import TextEmbedding  # type: ignore
        self._model = TextEmbedding(model_name=model_name)
        self._model_name = model_name
        self._model_version = model_version
        sample = list(self._model.embed(["dimension check"]))[0]
        self._dim = len(sample)

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def dimensions(self) -> int:
        return self._dim

    def embed_text(self, text: str) -> List[float]:
        emb = list(self._model.embed([text[:4000]]))[0]
        return [round(float(x), 6) for x in emb]

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        clipped = [t[:4000] for t in texts]
        return [[round(float(x), 6) for x in emb] for emb in self._model.embed(clipped)]


_embedder_singleton: Optional[EmbeddingProvider] = None


def get_embedder() -> EmbeddingProvider:
    """Return configured EmbeddingProvider, falling back cleanly if optional provider is unavailable."""
    global _embedder_singleton
    if _embedder_singleton is not None:
        return _embedder_singleton

    settings = get_settings()
    if settings.SEMANTIC_MODEL_PROVIDER.lower() == "fastembed":
        try:
            _embedder_singleton = FastEmbedProvider(
                model_name=settings.SEMANTIC_MODEL_NAME or "BAAI/bge-small-en-v1.5",
                model_version=settings.SEMANTIC_MODEL_VERSION,
            )
            logger.info("Loaded optional FastEmbed provider: %s (%d dim)", _embedder_singleton.model_name, _embedder_singleton.dimensions)
            return _embedder_singleton
        except Exception as exc:
            logger.warning("FastEmbed unavailable (%s); falling back to HashedNgramEmbedder.", exc)

    _embedder_singleton = HashedNgramEmbedder(
        dimensions=settings.SEMANTIC_EMBEDDING_DIM,
        model_name=settings.SEMANTIC_MODEL_NAME,
        model_version=settings.SEMANTIC_MODEL_VERSION,
    )
    return _embedder_singleton
