from datetime import datetime, timezone
from typing import Optional, List
from pydantic import BaseModel, Field


class DocumentModel(BaseModel):
    """Normalized document model mapped to OpenSearch schema (Phase 5 v2)."""
    id: str = Field(description="Unique document ID (hash of canonical URL)")
    url: str = Field(description="Original fetched URL")
    canonical_url: str = Field(description="Normalized canonical URL")
    domain: str = Field(description="Domain host of the document")
    title: str = Field(default="", description="Extracted document title")
    description: str = Field(default="", description="Meta description or summary")
    headings: List[str] = Field(default_factory=list, description="Extracted H1-H3 headings")
    content: str = Field(default="", description="Full extracted text body")
    snippet: str = Field(default="", description="Summarized snippet or excerpt")
    language: str = Field(default="en", description="Detected language code")
    published_at: Optional[datetime] = Field(default=None, description="Publication timestamp if available")
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), description="Crawl/fetch timestamp")
    indexed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), description="Indexing timestamp")
    updated_at: Optional[datetime] = Field(default=None, description="Last content update timestamp")
    content_hash: str = Field(description="SHA-256 hash of cleaned text content")
    http_status: int = Field(default=200, description="HTTP response status code")
    document_type: str = Field(default="webpage", description="MIME or document category (webpage, article, pdf)")
    source_type: str = Field(default="live_crawler", description="Origin source (live_crawler, archive_importer, operator_seed)")
    source_archive_id: Optional[str] = Field(default=None, description="Archive manifest or partition provenance ID")
    version_sequence: int = Field(default=1, description="Monotonic version sequence")
    pagerank: float = Field(default=0.0, description="Computed link graph authority score")
    quality_score: float = Field(default=1.0, description="Content quality score [0..1]")
    spam_risk: float = Field(default=0.0, description="Spam risk indicator [0..1]")
    is_deleted: bool = Field(default=False, description="Tombstone flag for deleted/unavailable pages")
    schema_version: str = Field(default="v2", description="Document schema version")

    def to_opensearch_dict(self) -> dict:
        data = self.model_dump()
        # Format datetimes to ISO 8601 strings
        for dt_field in ["published_at", "fetched_at", "indexed_at", "updated_at"]:
            if data.get(dt_field) is not None and isinstance(data[dt_field], datetime):
                data[dt_field] = data[dt_field].isoformat()
        # Keep index lean: drop None optional fields
        return {k: v for k, v in data.items() if v is not None}
