"""Provider-neutral embedding interface and validation primitives (Stage G.3.4.2).

No live network calls or provider SDKs are imported here. Google Gemini
(`gemini-embedding-001`) is the approved candidate provider with recommended
MRL-truncated output dimension 1536 (compatible with pgvector HNSW <= 2000 dims;
requires L2 normalization when dimension < 3072).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import enum
import math
import re
from typing import Sequence

RECOMMENDED_GEMINI_EMBEDDING_PROVIDER: str = "gemini"
RECOMMENDED_GEMINI_EMBEDDING_MODEL: str = "gemini-embedding-001"
RECOMMENDED_EMBEDDING_DIMENSION: int = 1536
GEMINI_NATIVE_EMBEDDING_DIMENSION: int = 3072
GEMINI_MAX_INPUT_TOKENS: int = 2048
DEFAULT_MAX_BATCH_SIZE: int = 64

_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(x-goog-api-key\s*[:=]\s*)([^\s,;'\"]+)"),
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)([^\s,;'\"]+)"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)([^\s,;'\"]+)"),
    re.compile(r"(?i)(key=)([^\s&'\"]+)"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\bsk-[0-9A-Za-z\-_]{16,}\b"),
)


def redact_embedding_error(message: str, secrets: Sequence[str] = ()) -> str:
    """Strip API keys, auth headers, and sensitive tokens from error text."""
    sanitized = message or ""
    for secret in secrets:
        if secret and len(secret) >= 4:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    for pattern in _REDACT_PATTERNS:
        if pattern.groups >= 2:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized[:500]


class EmbeddingTaskType(str, enum.Enum):
    RETRIEVAL_DOCUMENT = "RETRIEVAL_DOCUMENT"
    RETRIEVAL_QUERY = "RETRIEVAL_QUERY"


class EmbeddingErrorCategory(str, enum.Enum):
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    INVALID_REQUEST = "invalid_request"
    NETWORK = "network"
    MALFORMED_RESPONSE = "malformed_response"
    CONFIGURATION = "configuration"
    UNKNOWN = "unknown"


RETRYABLE_CATEGORIES: frozenset[EmbeddingErrorCategory] = frozenset(
    {
        EmbeddingErrorCategory.RATE_LIMIT,
        EmbeddingErrorCategory.TIMEOUT,
        EmbeddingErrorCategory.NETWORK,
    }
)


class EmbeddingError(Exception):
    """Sanitized, retry-aware embedding provider error."""

    def __init__(
        self,
        message: str,
        *,
        category: EmbeddingErrorCategory = EmbeddingErrorCategory.UNKNOWN,
        status_code: int | None = None,
        retryable: bool | None = None,
        secrets: Sequence[str] = (),
    ) -> None:
        self.category = category
        self.status_code = status_code
        self.retryable = (category in RETRYABLE_CATEGORIES) if retryable is None else retryable
        self.safe_message = redact_embedding_error(message, secrets=secrets)
        super().__init__(self.safe_message)


def normalize_l2(vector: Sequence[float]) -> tuple[float, ...]:
    """L2-normalize a non-zero finite vector (required for MRL-truncated Gemini vectors)."""
    if not vector:
        raise EmbeddingError(
            "Embedding vector must not be empty.",
            category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
            retryable=False,
        )
    squared_sum = 0.0
    for val in vector:
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(val):
            raise EmbeddingError(
                "Embedding vector contains non-finite or invalid numeric value.",
                category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
                retryable=False,
            )
        squared_sum += float(val) * float(val)
    norm = math.sqrt(squared_sum)
    if norm <= 0.0:
        raise EmbeddingError(
            "Embedding vector has zero norm and cannot be L2-normalized.",
            category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
            retryable=False,
        )
    return tuple(float(v) / norm for v in vector)


@dataclass(frozen=True)
class EmbeddingRequest:
    texts: tuple[str, ...]
    task_type: EmbeddingTaskType
    output_dimension: int = RECOMMENDED_EMBEDDING_DIMENSION
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE

    def __post_init__(self) -> None:
        if not self.texts:
            raise EmbeddingError(
                "Embedding request must contain at least one text input.",
                category=EmbeddingErrorCategory.INVALID_REQUEST,
                retryable=False,
            )
        if len(self.texts) > self.max_batch_size:
            raise EmbeddingError(
                f"Batch size {len(self.texts)} exceeds maximum {self.max_batch_size}.",
                category=EmbeddingErrorCategory.INVALID_REQUEST,
                retryable=False,
            )
        for text in self.texts:
            if not isinstance(text, str) or not text.strip():
                raise EmbeddingError(
                    "Embedding input text must be a non-empty string.",
                    category=EmbeddingErrorCategory.INVALID_REQUEST,
                    retryable=False,
                )
        if not isinstance(self.output_dimension, int) or isinstance(self.output_dimension, bool) or self.output_dimension <= 0:
            raise EmbeddingError(
                "output_dimension must be a positive integer.",
                category=EmbeddingErrorCategory.CONFIGURATION,
                retryable=False,
            )


@dataclass(frozen=True)
class EmbeddingResponse:
    vectors: tuple[tuple[float, ...], ...]
    provider: str
    model: str
    dimension: int
    task_type: EmbeddingTaskType
    input_tokens: int | None = None
    metadata: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.dimension <= 0:
            raise EmbeddingError(
                "Response dimension must be a positive integer.",
                category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
                retryable=False,
            )
        for vec in self.vectors:
            if len(vec) != self.dimension:
                raise EmbeddingError(
                    f"Embedding vector length {len(vec)} does not match expected dimension {self.dimension}.",
                    category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
                    retryable=False,
                )


def validate_embedding_response(
    request: EmbeddingRequest,
    response: EmbeddingResponse,
) -> EmbeddingResponse:
    """Validate vector count, task type, and exact dimension match."""
    if len(response.vectors) != len(request.texts):
        raise EmbeddingError(
            f"Expected {len(request.texts)} embedding vectors, received {len(response.vectors)}.",
            category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
            retryable=False,
        )
    if response.dimension != request.output_dimension:
        raise EmbeddingError(
            f"Expected embedding dimension {request.output_dimension}, received {response.dimension}.",
            category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
            retryable=False,
        )
    if response.task_type != request.task_type:
        raise EmbeddingError(
            f"Embedding response task_type mismatch: expected {request.task_type.value}.",
            category=EmbeddingErrorCategory.MALFORMED_RESPONSE,
            retryable=False,
        )
    return response


class BaseEmbeddingProvider(ABC):
    """Provider-neutral abstract embedding interface."""

    provider_name: str
    model_name: str
    output_dimension: int

    @abstractmethod
    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        """Generate embeddings for the validated request batch."""

    async def embed_documents(self, texts: Sequence[str]) -> EmbeddingResponse:
        req = EmbeddingRequest(
            texts=tuple(texts),
            task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT,
            output_dimension=self.output_dimension,
        )
        return validate_embedding_response(req, await self.embed(req))

    async def embed_query(self, query: str) -> EmbeddingResponse:
        req = EmbeddingRequest(
            texts=(query,),
            task_type=EmbeddingTaskType.RETRIEVAL_QUERY,
            output_dimension=self.output_dimension,
        )
        return validate_embedding_response(req, await self.embed(req))
