"""Configuration constants for Knowledge Management storage & global source limits.

Stage G.3.4.1 foundation only — does NOT create buckets, upload files, or expose
public storage URLs.
"""

from __future__ import annotations

import uuid

KNOWLEDGE_STORAGE_BUCKET: str = "knowledge-documents"
KNOWLEDGE_STORAGE_PUBLIC: bool = False
ALLOWED_PDF_CONTENT_TYPES: frozenset[str] = frozenset({"application/pdf"})

# Global technical ingestion limits (NOT subscription-tier entitlements).
MAX_PDF_BYTES: int = 10 * 1024 * 1024  # 10 MB
MAX_PDF_PAGES: int = 100
MAX_CRAWL_PAGES: int = 25
MAX_CRAWL_DEPTH: int = 2
MAX_MANUAL_TEXT_CHARS: int = 100_000
MAX_FAQ_ENTRIES_PER_SOURCE: int = 500

# Initial approved embedding candidate metadata (dimension intentionally undecided).
INITIAL_EMBEDDING_PROVIDER: str = "gemini"
INITIAL_EMBEDDING_MODEL: str = "gemini-embedding-001"


def build_pdf_object_key(
    organization_id: uuid.UUID,
    source_id: uuid.UUID,
    version_id: uuid.UUID,
) -> str:
    """Return the deterministic tenant-scoped object key for a private PDF version."""
    return f"{organization_id}/{source_id}/{version_id}.pdf"
