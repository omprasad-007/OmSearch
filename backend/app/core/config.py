from functools import lru_cache
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env", "../backend/.env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    APP_NAME: str = "OM Search"
    APP_VERSION: str = "0.1.0"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"

    # Server Limits
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    MAX_REQUEST_SIZE_BYTES: int = 1_048_576  # 1MB
    REQUEST_TIMEOUT_SECONDS: float = 5.0

    # Search Limits
    MAX_QUERY_LENGTH: int = 200
    DEFAULT_PAGE_SIZE: int = 10
    MAX_PAGE_SIZE: int = 50
    ON_DEMAND_CRAWL_ENABLED: bool = True
    SYNC_ON_DEMAND_CRAWL: bool = False  # Keep search fast; crawl missing queries in background
    SEARCH_MAX_RESULTS_PER_DOMAIN: int = 3  # Soft domain diversity cap per window

    # Phase 6 Advanced Search Intelligence (Semantic, Hybrid, Privacy & Limits)
    SEMANTIC_SEARCH_ENABLED: bool = True
    SEMANTIC_MODEL_PROVIDER: str = "hashed_ngram"  # hashed_ngram (zero-download baseline) | fastembed (optional ONNX)
    SEMANTIC_MODEL_NAME: str = "om-hashed-ngram-384"
    SEMANTIC_MODEL_VERSION: str = "v1"
    SEMANTIC_EMBEDDING_DIM: int = 384
    HYBRID_RRF_K: int = 60
    HYBRID_KEYWORD_WEIGHT: float = 0.65
    HYBRID_SEMANTIC_WEIGHT: float = 0.35
    OPENSEARCH_KNN_ENABLED: bool = False
    SEARCH_DEFAULT_MODE: str = "hybrid"  # keyword | semantic | hybrid (auto falls back to keyword)
    SEARCH_RATE_LIMIT_PER_MINUTE: int = 120
    SUGGESTIONS_RATE_LIMIT_PER_MINUTE: int = 240
    SEARCH_ANALYTICS_ENABLED: bool = True
    SEARCH_ANALYTICS_RETENTION_DAYS: int = 30

    # OpenSearch
    OPENSEARCH_HOST: str = "127.0.0.1"
    OPENSEARCH_PORT: int = 9200
    OPENSEARCH_USE_SSL: bool = False
    OPENSEARCH_VERIFY_CERTS: bool = False
    OPENSEARCH_USERNAME: str = "admin"
    OPENSEARCH_PASSWORD: str = "admin"
    OPENSEARCH_INDEX_NAME: str = "om_documents_v1"
    OPENSEARCH_INDEX_ALIAS: str = "om_documents"
    OPENSEARCH_TIMEOUT_SECONDS: float = 3.0
    OPENSEARCH_POOL_MAXSIZE: int = 16
    OPENSEARCH_SHARDS: int = 1
    OPENSEARCH_REPLICAS: int = 0
    OPENSEARCH_REFRESH_INTERVAL: str = "1s"
    OPENSEARCH_STORAGE_BUDGET_BYTES: int = 20 * 1024 * 1024 * 1024  # 20 GB default active index budget

    # Phase 5 Bulk Indexing & Partitioning Pipeline
    OPENSEARCH_BULK_MAX_DOCS: int = 500
    OPENSEARCH_BULK_MAX_BYTES: int = 5 * 1024 * 1024  # 5 MB per bulk request
    OPENSEARCH_BULK_TIMEOUT_SECONDS: float = 30.0
    OPENSEARCH_BULK_MAX_RETRIES: int = 4
    OPENSEARCH_BULK_MAX_INFLIGHT: int = 2
    OPENSEARCH_BULK_BACKOFF_BASE_SECONDS: float = 0.5
    OPENSEARCH_BULK_BACKOFF_MAX_SECONDS: float = 15.0
    INDEXING_WORKER_COUNT: int = 2
    INDEXING_QUEUE_MAX_SIZE: int = 5000
    INDEXING_FLUSH_INTERVAL_SECONDS: float = 5.0
    INDEXING_ADAPTIVE_BATCHING: bool = True
    INDEXING_PARTITION_STRATEGY: str = "versioned_alias"  # versioned_alias, rollover, time_based
    INDEXING_PARTITION_MAX_DOCS: int = 1_000_000
    INDEXING_PERSIST_FULL_BODY_IN_DB: bool = False  # Keep full bodies in Drive/OpenSearch, not Postgres

    # Database
    DATABASE_URL: str = "postgresql+psycopg2://om_user:om_password@127.0.0.1:5432/om_search"
    # Fallback to local SQLite when Postgres is not running locally during development/tests
    SQLITE_FALLBACK_URL: str = "sqlite:///./om_search_local.db"
    USE_SQLITE_FALLBACK_IF_UNAVAILABLE: bool = True

    # Unified Ingestion Platform
    INGESTION_SCHEDULING_PROFILE: str = "STEADY_STATE"
    LIVE_CRAWLER_ENABLED: bool = True
    ARCHIVE_IMPORTER_ENABLED: bool = True
    AUTO_START_ARCHIVE_ON_LAUNCH: bool = False
    MAX_BULK_INDEX_BATCH_SIZE: int = 100
    OPERATOR_API_KEY: str = "om-operator-secret-key-2026"

    # Daily Automated Real-Web Crawler (Render & Scheduled Cron)
    DAILY_CRAWLER_ENABLED: bool = True
    DAILY_CRAWLER_TARGET_PAGES: int = 100
    DAILY_CRAWLER_INTERVAL_HOURS: float = 24.0
    DAILY_CRAWLER_STARTUP_DELAY_SECONDS: float = 60.0
    DAILY_CRAWLER_PER_HOST_DELAY: float = 1.5
    DAILY_CRAWLER_REQUEST_TIMEOUT: float = 10.0
    DAILY_CRAWLER_RECRAWL_DAYS: int = 7
    DAILY_CRAWLER_MAX_RESPONSE_BYTES: int = 1_048_576  # 1 MB safety cap for Render free tier
    DAILY_CRAWLER_MAX_PAGES_PER_DOMAIN: int = 25
    DAILY_CRAWLER_ARCHIVE_TO_DRIVE: bool = True
    DAILY_CRAWLER_USER_AGENT: str = "OMSearchBot/1.0 (+https://omsearch.web.app; Search Engine Crawler)"
    DAILY_CRAWLER_SEEDS_EXTRA: str = ""
    DAILY_CRAWLER_RESPECT_ROBOTS: bool = True

    # Google Drive Storage & Cloud Architecture (Google One 5 TB)
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://127.0.0.1:8000/api/v1/storage/google-drive/callback"
    GOOGLE_DRIVE_ROOT_FOLDER_NAME: str = "OM-Search-Data"
    GOOGLE_DRIVE_ROOT_FOLDER_ID: str = ""
    GOOGLE_DRIVE_SCOPES: List[str] = ["https://www.googleapis.com/auth/drive.file"]
    GOOGLE_DRIVE_BATCH_MAX_RECORDS: int = 5000
    GOOGLE_DRIVE_BATCH_MAX_BYTES: int = 25 * 1024 * 1024  # 25 MB compressed batch
    GOOGLE_DRIVE_UPLOAD_CONCURRENCY: int = 2
    GOOGLE_DRIVE_RETRY_LIMIT: int = 3
    GOOGLE_DRIVE_STORAGE_BUDGET_BYTES: int = 5 * 1024 * 1024 * 1024 * 1024  # 5 TB
    GOOGLE_DRIVE_TEMP_DIR: str = "data/drive_spool"
    GOOGLE_DRIVE_ENABLED: bool = False
    GOOGLE_ENCRYPTION_KEY: str = ""

    # CORS
    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://omsearch.web.app",
        "https://omsearch.firebaseapp.com",
        "https://one-for-all-5e842.web.app",
        "https://one-for-all-5e842.firebaseapp.com",
    ]

    @property
    def opensearch_url(self) -> str:
        protocol = "https" if self.OPENSEARCH_USE_SSL else "http"
        return f"{protocol}://{self.OPENSEARCH_HOST}:{self.OPENSEARCH_PORT}"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
