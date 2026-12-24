"""
OM Search — Resilient Daily Real-Web Crawler
Designed to run reliably on Render (free or paid tiers), local servers, and
via external scheduled cron triggers (e.g. GitHub Actions -> POST /api/v1/crawl/daily/run).

Key improvements over the legacy in-process loop:
- Bounded, Render-friendly crawl targets & 1 MB streaming response cap (no OOM)
- True persistent incremental crawling via SQLite documents + URLRecord frontier
- Round-robin domain scheduling so every run discovers diverse domains
- Proper HTML extraction (strips script/style/nav/footer, unescapes entities, urljoin)
- SSRF validation on every hop (including redirects) and optional robots.txt compliance
- Non-blocking DB writes (asyncio.to_thread) so API requests stay responsive
- Single-instance lock + stale job recovery + CrawlJob history for observability
- Optional Google Drive batch backup so Render ephemeral restarts don't lose daily crawls
"""
import asyncio
import gzip
import hashlib
import json
import logging
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from app.core.config import get_settings
from app.repositories.database import (
    CrawlJob,
    DriveUploadBatch,
    FrontierStatus,
    URLRecord,
    get_db_manager,
)
from app.repositories.sqlite_fts_repo import get_sqlite_fts_repo
from crawler.om_crawler.network_safety import (
    is_allowed_content_type,
    validate_url_security,
)
from crawler.om_crawler.robots_policy import RobotsPolicyManager

logger = logging.getLogger("om_search.daily_crawler")

DAILY_JOB_TYPE = "daily_auto_crawl"

DAILY_CRAWL_SEEDS: List[str] = [
    "https://docs.python.org/3/library/index.html",
    "https://www.sqlite.org/docs.html",
    "https://fastapi.tiangolo.com/tutorial/",
    "https://kubernetes.io/docs/home/",
    "https://docs.docker.com/get-started/",
    "https://developer.mozilla.org/en-US/docs/Web/HTML",
    "https://developer.mozilla.org/en-US/docs/Web/JavaScript",
    "https://en.wikipedia.org/wiki/Portal:Contents",
    "https://en.wikipedia.org/wiki/Information_retrieval",
    "https://www.postgresql.org/docs/current/index.html",
    "https://doc.rust-lang.org/book/",
    "https://go.dev/doc/",
    "https://react.dev/learn",
    "https://docs.github.com/en",
    "https://subversion.apache.org/quick-start.html",
]

_EXCLUDED_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".bmp",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".css", ".js", ".mjs", ".map", ".json", ".xml", ".rss", ".atom",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp4", ".mp3", ".wav", ".ogg", ".avi", ".mov", ".webm",
    ".exe", ".dmg", ".deb", ".rpm", ".msi", ".apk", ".csv",
)

_EXCLUDED_PATH_FRAGMENTS = (
    "/login", "/signin", "/signup", "/logout", "/register",
    "/auth/", "/oauth", "/api/", "/wp-admin", "/wp-login",
    "/cart", "/checkout", "/account", "/privacy", "/terms",
    "special:", "file:", "talk:", "template:", "category:", "help:",
)

_EXCLUDED_QUERY_KEYS = {
    "action", "diff", "oldid", "printable", "redlink", "veaction",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid",
}

_TRACKING_QUERY_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref",
}

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}

# Process-local single-instance guard (safe across event loops and threads)
_state_lock = threading.Lock()
_active_job_id: Optional[int] = None
_active_started_at: Optional[datetime] = None


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_utc(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return _as_utc(parsed)
    except Exception:
        return None


def get_configured_seeds(extra_seeds: Optional[List[str]] = None) -> List[str]:
    """Build deduplicated list of seed URLs from defaults, env var, and overrides."""
    settings = get_settings()
    candidates: List[str] = list(DAILY_CRAWL_SEEDS)

    if settings.DAILY_CRAWLER_SEEDS_EXTRA:
        for raw in settings.DAILY_CRAWLER_SEEDS_EXTRA.split(","):
            if raw.strip():
                candidates.append(raw.strip())

    if extra_seeds:
        candidates.extend(extra_seeds)

    seen: Set[str] = set()
    result: List[str] = []
    for raw_url in candidates:
        normalized = normalize_crawl_url(raw_url)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def normalize_crawl_url(url: str) -> Optional[str]:
    """Normalize and filter out non-HTML, tracking, auth, or malformed URLs."""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or raw.startswith(("#", "mailto:", "javascript:", "tel:", "data:")):
        return None

    try:
        parsed = urlparse(raw)
    except Exception:
        return None

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not parsed.hostname or parsed.username or parsed.password:
        return None

    path_lower = (parsed.path or "").lower()
    if path_lower.endswith(_EXCLUDED_EXTENSIONS):
        return None
    if any(frag in path_lower for frag in _EXCLUDED_PATH_FRAGMENTS):
        return None

    raw_params = parse_qsl(parsed.query, keep_blank_values=False)
    for k, v in raw_params:
        kl = k.lower()
        vl = v.lower()
        if kl == "action" and vl in ("edit", "history", "raw", "delete", "submit"):
            return None
        if kl == "printable" and vl == "yes":
            return None

    # Strip tracking query params while preserving meaningful ones
    kept_params = [
        (k, v)
        for k, v in raw_params
        if k.lower() not in _TRACKING_QUERY_KEYS and k.lower() not in _EXCLUDED_QUERY_KEYS
    ]
    clean_query = urlencode(kept_params) if kept_params else ""

    host = parsed.netloc.lower()
    if host.endswith(":80") and scheme == "http":
        host = host[:-3]
    elif host.endswith(":443") and scheme == "https":
        host = host[:-4]

    path = parsed.path or "/"
    return urlunparse((scheme, host, path, "", clean_query, ""))


def extract_page_metadata(html_content: str, base_url: str) -> Dict[str, Any]:
    """
    Extract clean title, snippet, body text, canonical URL, and filtered outgoing links.
    Uses BeautifulSoup so script/style/nav clutter and HTML entities are handled properly.
    """
    soup = BeautifulSoup(html_content, "html.parser")

    # Extract title
    page_title = ""
    if soup.title and soup.title.string:
        page_title = " ".join(soup.title.string.split())
    if not page_title:
        h1 = soup.find("h1")
        if h1:
            page_title = " ".join(h1.get_text(" ", strip=True).split())
    if not page_title:
        page_title = urlparse(base_url).netloc.lower()

    # Extract meta description / og:description
    meta_desc = ""
    desc_tag = (
        soup.find("meta", attrs={"name": lambda v: v and v.lower() == "description"})
        or soup.find("meta", attrs={"property": lambda v: v and v.lower() == "og:description"})
    )
    if desc_tag and desc_tag.get("content"):
        meta_desc = " ".join(str(desc_tag["content"]).split())

    # Extract canonical link if valid and on the same host (prevents cross-domain canonical hijacking)
    base_domain = (urlparse(base_url).hostname or "").lower()
    canonical_url = base_url
    canon_tag = soup.find("link", attrs={"rel": lambda v: v and "canonical" in (v if isinstance(v, list) else [v])})
    if canon_tag and canon_tag.get("href"):
        resolved_canon = normalize_crawl_url(urljoin(base_url, str(canon_tag["href"])))
        if resolved_canon and (urlparse(resolved_canon).hostname or "").lower() == base_domain:
            canonical_url = resolved_canon

    # Remove non-content elements before extracting links and text
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template"]):
        tag.decompose()

    # Collect outgoing links (same-domain first, plus limited external discovery)
    same_domain_links: List[str] = []
    external_links: List[str] = []
    seen_links: Set[str] = {normalize_crawl_url(base_url) or base_url}

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href:
            continue
        resolved = normalize_crawl_url(urljoin(base_url, href))
        if not resolved or resolved in seen_links:
            continue
        seen_links.add(resolved)
        link_host = (urlparse(resolved).hostname or "").lower()
        if link_host == base_domain:
            if len(same_domain_links) < 30:
                same_domain_links.append(resolved)
        else:
            if len(external_links) < 10:
                external_links.append(resolved)
        if len(same_domain_links) >= 30 and len(external_links) >= 10:
            break

    # Strip navigation chrome before extracting headings and body text for cleaner snippets & indexing
    for chrome_tag in soup(["nav", "footer", "aside"]):
        chrome_tag.decompose()

    main_container = soup.find("main") or soup.find("article") or soup.body or soup

    # Extract unique H1-H3 headings from main content
    headings: List[str] = []
    seen_headings: Set[str] = set()
    for h_tag in main_container.find_all(["h1", "h2", "h3"]):
        h_text = " ".join(h_tag.get_text(" ", strip=True).split())
        if len(h_text) < 2:
            continue
        h_trimmed = h_text[:120]
        h_key = h_trimmed.lower()
        if h_key not in seen_headings:
            seen_headings.add(h_key)
            headings.append(h_trimmed)
            if len(headings) >= 15:
                break

    plain_body = " ".join(main_container.get_text(" ", strip=True).split())[:4000]

    snippet = meta_desc or (plain_body[:240] + ("..." if len(plain_body) > 240 else ""))

    return {
        "title": page_title[:200],
        "snippet": snippet[:300],
        "body": plain_body,
        "headings": headings,
        "canonical_url": canonical_url,
        "links": same_domain_links + external_links,
    }


class _DomainRoundRobinQueue:
    """Schedules URLs round-robin across domains while honoring per-host delays and caps."""

    def __init__(self, max_pages_per_domain: int = 25):
        self.max_pages_per_domain = max_pages_per_domain
        self._buckets: Dict[str, Deque[str]] = {}
        self._domain_order: Deque[str] = deque()
        self._queued: Set[str] = set()
        self.visited: Set[str] = set()
        self.domain_counts: Dict[str, int] = {}

    def push(self, url: str) -> bool:
        if url in self.visited or url in self._queued:
            return False
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        if self.domain_counts.get(host, 0) >= self.max_pages_per_domain:
            return False
        if host not in self._buckets:
            self._buckets[host] = deque()
            self._domain_order.append(host)
        self._buckets[host].append(url)
        self._queued.add(url)
        return True

    def push_many(self, urls: List[str]) -> int:
        added = 0
        for u in urls:
            if self.push(u):
                added += 1
        return added

    def has_items(self) -> bool:
        return bool(self._domain_order)

    def pop_next(
        self,
        host_last_access: Dict[str, float],
        per_host_delay: float,
    ) -> Tuple[Optional[str], float]:
        """
        Return (next_url, wait_seconds).
        If a domain is ready immediately, returns (url, 0.0).
        If all remaining domains are cooling down, returns (None, min_wait).
        """
        if not self._domain_order:
            return None, 0.0

        now = time.monotonic()
        min_wait: Optional[float] = None
        checked = 0
        total_domains = len(self._domain_order)

        while checked < total_domains and self._domain_order:
            host = self._domain_order.popleft()
            checked += 1
            bucket = self._buckets.get(host)
            if not bucket or self.domain_counts.get(host, 0) >= self.max_pages_per_domain:
                self._buckets.pop(host, None)
                continue

            last = host_last_access.get(host, 0.0)
            wait = per_host_delay - (now - last)
            if wait <= 0.0 or last == 0.0:
                url = bucket.popleft()
                self._queued.discard(url)
                self.visited.add(url)
                if bucket:
                    self._domain_order.append(host)
                else:
                    self._buckets.pop(host, None)
                return url, 0.0

            self._domain_order.append(host)
            if min_wait is None or wait < min_wait:
                min_wait = wait

        return None, max(0.0, min_wait or 0.0)

    def record_indexed(self, url: str) -> None:
        host = (urlparse(url).hostname or "").lower()
        if host:
            self.domain_counts[host] = self.domain_counts.get(host, 0) + 1


async def fetch_html_safely(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
    max_redirects: int = 5,
) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[str]]:
    """
    Fetch an HTML document with SSRF checks on every hop and a strict streaming byte cap.
    Returns (final_url, html_text, status_code, error_reason).
    """
    current_url = url
    for _ in range(max_redirects + 1):
        safe, reason = await asyncio.to_thread(validate_url_security, current_url, True)
        if not safe:
            return None, None, None, f"Blocked unsafe URL: {reason}"

        async with client.stream("GET", current_url) as resp:
            status_code = resp.status_code

            if status_code in _REDIRECT_STATUSES:
                location = resp.headers.get("location")
                if not location:
                    return None, None, status_code, f"Redirect {status_code} missing Location header"
                next_url = normalize_crawl_url(urljoin(current_url, location))
                if not next_url:
                    return None, None, status_code, "Redirect target filtered or invalid"
                current_url = next_url
                continue

            if status_code != 200:
                return None, None, status_code, f"HTTP {status_code}"

            content_type = resp.headers.get("content-type", "")
            if not is_allowed_content_type(content_type):
                return None, None, status_code, f"Unsupported content-type: {content_type}"

            content_length = resp.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                return None, None, status_code, f"Response too large ({content_length} bytes)"

            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    return None, None, status_code, f"Stream exceeded max size ({max_bytes} bytes)"
                chunks.append(chunk)

            raw_bytes = b"".join(chunks)
            encoding = resp.encoding or "utf-8"
            try:
                html_text = raw_bytes.decode(encoding, errors="replace")
            except LookupError:
                html_text = raw_bytes.decode("utf-8", errors="replace")
            return current_url, html_text, status_code, None

    return None, None, None, "Too many redirects"


def _load_recently_indexed_urls(recrawl_days: int) -> Set[str]:
    """Load URLs already indexed within the last recrawl_days from SQLite documents."""
    if recrawl_days <= 0:
        return set()
    cutoff = datetime.now(timezone.utc) - timedelta(days=recrawl_days)
    recent: Set[str] = set()
    fts_repo = get_sqlite_fts_repo()
    conn = fts_repo._get_connection()
    try:
        cur = conn.execute("SELECT url, indexed_at FROM documents WHERE document_type = 'live_web_page';")
        for row in cur.fetchall():
            idx_dt = _parse_iso_utc(row["indexed_at"])
            if idx_dt and idx_dt >= cutoff:
                recent.add(row["url"])
    except Exception as e:
        logger.debug("Could not load recently indexed URLs: %s", e)
    return recent


def _load_frontier_urls(limit: int = 300) -> List[str]:
    """Load pending QUEUED URLs from the persistent URLRecord frontier table."""
    db = get_db_manager().get_session()
    try:
        rows = (
            db.query(URLRecord.url)
            .filter(URLRecord.status == FrontierStatus.QUEUED)
            .order_by(URLRecord.depth.asc(), URLRecord.priority.desc(), URLRecord.id.asc())
            .limit(limit)
            .all()
        )
        return [r[0] for r in rows if r[0]]
    except Exception as e:
        logger.debug("Could not load frontier URLs: %s", e)
        return []
    finally:
        db.close()


def _persist_discovered_urls(
    urls: List[str],
    parent_url: str,
    depth: int = 1,
    max_to_save: int = 200,
) -> int:
    """Save newly discovered URLs into the persistent URLRecord frontier."""
    if not urls:
        return 0
    db = get_db_manager().get_session()
    added = 0
    try:
        candidates = urls[:max_to_save]
        existing = {
            r[0]
            for r in db.query(URLRecord.url).filter(URLRecord.url.in_(candidates)).all()
        }
        now = datetime.now(timezone.utc)
        for u in candidates:
            if u in existing:
                continue
            parsed = urlparse(u)
            domain = (parsed.hostname or "").lower()
            if not domain:
                continue
            db.add(
                URLRecord(
                    url=u,
                    normalized_url=u,
                    domain=domain,
                    scheme=parsed.scheme.lower() or "https",
                    discovery_source=parent_url,
                    depth=depth,
                    status=FrontierStatus.QUEUED,
                    priority=max(1, 5 - depth),
                    next_fetch_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            existing.add(u)
            added += 1
        if added:
            db.commit()
    except Exception as e:
        db.rollback()
        logger.debug("Could not persist discovered URLs: %s", e)
        added = 0
    finally:
        db.close()
    return added


def _update_frontier_record(
    url: str,
    status: str,
    http_status: Optional[int] = None,
    error: Optional[str] = None,
    content_hash: Optional[str] = None,
    canonical_url: Optional[str] = None,
) -> None:
    """Update (or create) URLRecord state after crawling a URL."""
    db = get_db_manager().get_session()
    try:
        now = datetime.now(timezone.utc)
        rec = db.query(URLRecord).filter(URLRecord.url == url).first()
        if not rec:
            parsed = urlparse(url)
            rec = URLRecord(
                url=url,
                normalized_url=url,
                domain=(parsed.hostname or "").lower(),
                scheme=parsed.scheme.lower() or "https",
                depth=0,
                priority=5,
                created_at=now,
            )
            db.add(rec)
        rec.status = status
        rec.last_fetched_at = now
        rec.attempt_count = (rec.attempt_count or 0) + 1
        rec.updated_at = now
        if http_status is not None:
            rec.http_status = http_status
        if error is not None:
            rec.last_error = error[:500]
        elif status == FrontierStatus.FETCHED:
            rec.last_error = None
            rec.indexed_at = now
        if content_hash:
            rec.content_hash = content_hash
        if canonical_url:
            rec.canonical_url = canonical_url
        db.commit()
    except Exception as e:
        db.rollback()
        logger.debug("Could not update frontier record for %s: %s", url, e)
    finally:
        db.close()


def _create_daily_job_record(target_pages: int, seed_count: int) -> int:
    db = get_db_manager().get_session()
    try:
        now = datetime.now(timezone.utc)
        job = CrawlJob(
            job_type=DAILY_JOB_TYPE,
            status="running",
            config=json.dumps({"target_pages": target_pages, "seed_count": seed_count}),
            total_urls=seed_count,
            processed_urls=0,
            indexed_urls=0,
            failed_urls=0,
            started_at=now,
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return int(job.id)
    finally:
        db.close()


def _update_daily_job_record(
    job_id: int,
    *,
    status: Optional[str] = None,
    total_urls: Optional[int] = None,
    processed_urls: Optional[int] = None,
    indexed_urls: Optional[int] = None,
    failed_urls: Optional[int] = None,
    error_message: Optional[str] = None,
    summary: Optional[Dict[str, Any]] = None,
    finished: bool = False,
) -> None:
    db = get_db_manager().get_session()
    try:
        job = db.query(CrawlJob).filter(CrawlJob.id == job_id).first()
        if not job:
            return
        if status is not None:
            job.status = status
        if total_urls is not None:
            job.total_urls = total_urls
        if processed_urls is not None:
            job.processed_urls = processed_urls
        if indexed_urls is not None:
            job.indexed_urls = indexed_urls
        if failed_urls is not None:
            job.failed_urls = failed_urls
        if error_message is not None:
            job.error_message = error_message[:1000]
        if summary is not None:
            job.config = json.dumps(summary)
        if finished:
            job.finished_at = datetime.now(timezone.utc)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.debug("Could not update daily job %d: %s", job_id, e)
    finally:
        db.close()


def recover_stale_daily_jobs(stale_minutes: int = 30) -> int:
    """Mark abandoned daily crawl jobs (e.g. from Render container restarts) as failed."""
    db = get_db_manager().get_session()
    recovered = 0
    try:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(minutes=stale_minutes)
        running_jobs = (
            db.query(CrawlJob)
            .filter(CrawlJob.job_type == DAILY_JOB_TYPE, CrawlJob.status == "running")
            .all()
        )
        for job in running_jobs:
            started = _as_utc(job.started_at)
            if started and started < cutoff:
                with _state_lock:
                    if _active_job_id == job.id:
                        continue
                job.status = "failed"
                job.error_message = "Interrupted by container restart or exceeded max runtime."
                job.finished_at = now
                recovered += 1
        if recovered:
            db.commit()
            logger.info("Recovered %d stale daily crawl job(s).", recovered)
        return recovered
    except Exception as e:
        db.rollback()
        logger.debug("Could not recover stale daily jobs: %s", e)
        return 0
    finally:
        db.close()


def _get_last_completed_daily_run() -> Optional[datetime]:
    db = get_db_manager().get_session()
    try:
        job = (
            db.query(CrawlJob)
            .filter(CrawlJob.job_type == DAILY_JOB_TYPE, CrawlJob.status == "completed")
            .order_by(CrawlJob.finished_at.desc(), CrawlJob.id.desc())
            .first()
        )
        if not job:
            return None
        return _as_utc(job.finished_at or job.started_at)
    finally:
        db.close()


def _archive_daily_docs_to_drive(docs: List[Dict[str, Any]], job_id: int) -> Dict[str, Any]:
    """
    Archive newly crawled daily documents to Google Drive (if enabled and connected)
    so ephemeral Render restarts do not lose daily crawl progress.
    Cleans up temporary spool files immediately.
    """
    settings = get_settings()
    if not docs:
        return {"archived": False, "reason": "no_new_documents"}
    if not settings.GOOGLE_DRIVE_ENABLED:
        return {"archived": False, "reason": "google_drive_disabled"}

    local_path: Optional[Path] = None
    try:
        from app.services.google_drive_storage import get_google_drive_service

        drive_service = get_google_drive_service()
        drive_status = drive_service.get_status()
        if not drive_status.get("connected"):
            return {
                "archived": False,
                "reason": drive_status.get("reason", "google_drive_not_connected"),
            }

        spool_dir = Path(settings.GOOGLE_DRIVE_TEMP_DIR).resolve()
        spool_dir.mkdir(parents=True, exist_ok=True)
        batch_id = f"daily_crawl_{job_id}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        filename = f"{batch_id}.jsonl.gz"
        local_path = spool_dir / filename

        uncompressed_bytes = 0
        hasher = hashlib.sha256()
        with gzip.open(local_path, "wt", encoding="utf-8") as gz_out:
            for doc in docs:
                line = json.dumps(doc, ensure_ascii=False) + "\n"
                raw = line.encode("utf-8")
                uncompressed_bytes += len(raw)
                hasher.update(raw)
                gz_out.write(line)

        compressed_bytes = local_path.stat().st_size
        upload_res = drive_service.upload_batch(
            batch_id=batch_id,
            local_filepath=str(local_path),
            subfolder_name="page-records",
        )

        db = get_db_manager().get_session()
        try:
            db.add(
                DriveUploadBatch(
                    batch_id=batch_id,
                    schema_version="v1",
                    source_type=DAILY_JOB_TYPE,
                    source_reference=f"crawl_job:{job_id}",
                    record_count=len(docs),
                    uncompressed_bytes=uncompressed_bytes,
                    compressed_bytes=compressed_bytes,
                    sha256_checksum=hasher.hexdigest(),
                    drive_file_id=upload_res.get("file_id"),
                    drive_folder_id=upload_res.get("folder_id"),
                    drive_file_name=filename,
                    upload_status="verified",
                    indexing_status="indexed",
                    local_spool_path=None,
                    uploaded_at=datetime.now(timezone.utc),
                    indexed_at=datetime.now(timezone.utc),
                )
            )
            db.commit()
        finally:
            db.close()

        return {
            "archived": True,
            "batch_id": batch_id,
            "drive_file_id": upload_res.get("file_id"),
            "record_count": len(docs),
            "compressed_bytes": compressed_bytes,
        }
    except Exception as e:
        logger.warning("Daily crawl Google Drive backup skipped: %s", e)
        return {"archived": False, "reason": str(e)}
    finally:
        if local_path and local_path.exists():
            try:
                local_path.unlink()
            except Exception:
                pass


def _try_acquire_daily_lock() -> bool:
    global _active_started_at
    with _state_lock:
        if _active_job_id is not None or _active_started_at is not None:
            return False
        _active_started_at = datetime.now(timezone.utc)
        return True


def _set_active_job_id(job_id: int) -> None:
    global _active_job_id
    with _state_lock:
        _active_job_id = job_id


def _release_daily_lock() -> None:
    global _active_job_id, _active_started_at
    with _state_lock:
        _active_job_id = None
        _active_started_at = None


def is_daily_crawl_running() -> bool:
    with _state_lock:
        return _active_job_id is not None or _active_started_at is not None


async def run_daily_crawl_cycle(
    max_pages: Optional[int] = None,
    extra_seeds: Optional[List[str]] = None,
    archive_to_drive: Optional[bool] = None,
    force: bool = True,
) -> Dict[str, Any]:
    """
    Execute one bounded, incremental, real-web daily crawl cycle.
    Safe to invoke either from the background loop or via POST /api/v1/crawl/daily/run.
    """
    settings = get_settings()
    target_pages = max(1, min(int(max_pages or settings.DAILY_CRAWLER_TARGET_PAGES), 500))
    should_archive = settings.DAILY_CRAWLER_ARCHIVE_TO_DRIVE if archive_to_drive is None else archive_to_drive

    await asyncio.to_thread(recover_stale_daily_jobs, 30)

    if not force:
        last_completed = await asyncio.to_thread(_get_last_completed_daily_run)
        if last_completed:
            age = datetime.now(timezone.utc) - last_completed
            interval = timedelta(hours=settings.DAILY_CRAWLER_INTERVAL_HOURS)
            if age < interval:
                next_due = (last_completed + interval).isoformat()
                return {
                    "status": "skipped_recent",
                    "message": "Daily crawl already completed within the configured interval.",
                    "last_completed_at": last_completed.isoformat(),
                    "next_scheduled_at": next_due,
                }

    if not _try_acquire_daily_lock():
        with _state_lock:
            curr_id = _active_job_id
        return {
            "status": "already_running",
            "job_id": curr_id,
            "message": "A daily crawl cycle is already in progress.",
        }

    job_id: Optional[int] = None
    start_monotonic = time.monotonic()
    started_at = datetime.now(timezone.utc)

    processed_urls = 0
    indexed_urls = 0
    skipped_recent_urls = 0
    failed_urls = 0
    discovered_urls = 0
    errors_sample: List[str] = []
    newly_crawled_docs: List[Dict[str, Any]] = []
    domains_crawled: Set[str] = set()

    try:
        seeds = get_configured_seeds(extra_seeds)
        frontier_urls = await asyncio.to_thread(_load_frontier_urls, target_pages * 3)
        recently_indexed = await asyncio.to_thread(
            _load_recently_indexed_urls, settings.DAILY_CRAWLER_RECRAWL_DAYS
        )

        seed_set = set(seeds)
        queue = _DomainRoundRobinQueue(max_pages_per_domain=settings.DAILY_CRAWLER_MAX_PAGES_PER_DOMAIN)

        # Prefer queued frontier URLs not recently indexed, then seeds to keep discovery moving
        unseen_frontier = [
            u for u in (normalize_crawl_url(f) for f in frontier_urls)
            if u and u not in recently_indexed
        ]
        queue.push_many(unseen_frontier)
        queue.push_many(seeds)

        job_id = await asyncio.to_thread(_create_daily_job_record, target_pages, len(seeds) + len(unseen_frontier))
        _set_active_job_id(job_id)

        logger.info(
            "Starting daily crawl job #%d (target=%d pages, seeds=%d, frontier=%d, recrawl_skip=%d).",
            job_id, target_pages, len(seeds), len(unseen_frontier), len(recently_indexed),
        )

        robots_mgr = RobotsPolicyManager(
            user_agent=settings.DAILY_CRAWLER_USER_AGENT,
            default_delay=settings.DAILY_CRAWLER_PER_HOST_DELAY,
        )
        fts_repo = get_sqlite_fts_repo()
        host_last_access: Dict[str, float] = {}
        headers = {
            "User-Agent": settings.DAILY_CRAWLER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings.DAILY_CRAWLER_REQUEST_TIMEOUT),
            follow_redirects=False,
            headers=headers,
        ) as client:
            # Allow extra fetches only to expand seeds that were already indexed
            max_attempts = target_pages * 3
            attempts = 0

            while queue.has_items() and indexed_urls < target_pages and attempts < max_attempts:
                target_url, wait_sec = queue.pop_next(
                    host_last_access=host_last_access,
                    per_host_delay=settings.DAILY_CRAWLER_PER_HOST_DELAY,
                )
                if not target_url:
                    if wait_sec > 0:
                        await asyncio.sleep(min(wait_sec, 5.0))
                        continue
                    break

                is_recently_indexed = target_url in recently_indexed
                # Skip non-seed URLs that were already indexed recently
                if is_recently_indexed and target_url not in seed_set:
                    skipped_recent_urls += 1
                    continue

                attempts += 1
                parsed_target = urlparse(target_url)
                host = (parsed_target.hostname or "").lower()

                # Respect robots.txt (non-blocking)
                if settings.DAILY_CRAWLER_RESPECT_ROBOTS:
                    try:
                        allowed, robots_reason = await asyncio.wait_for(
                            asyncio.to_thread(robots_mgr.is_allowed, target_url),
                            timeout=6.0,
                        )
                    except asyncio.TimeoutError:
                        allowed, robots_reason = False, "robots.txt fetch timed out"
                    if not allowed:
                        failed_urls += 1
                        if len(errors_sample) < 10:
                            errors_sample.append(f"{target_url}: {robots_reason}")
                        await asyncio.to_thread(
                            _update_frontier_record,
                            target_url,
                            FrontierStatus.BLOCKED,
                            None,
                            robots_reason,
                        )
                        continue

                host_last_access[host] = time.monotonic()
                try:
                    final_url, html_text, status_code, fetch_error = await fetch_html_safely(
                        client=client,
                        url=target_url,
                        max_bytes=settings.DAILY_CRAWLER_MAX_RESPONSE_BYTES,
                    )
                except Exception as exc:
                    final_url, html_text, status_code, fetch_error = None, None, None, str(exc)

                processed_urls += 1

                if fetch_error or not final_url or not html_text:
                    failed_urls += 1
                    err_text = fetch_error or "Unknown fetch failure"
                    logger.info("Daily crawler skipped %s (%s)", target_url, err_text)
                    if len(errors_sample) < 10:
                        errors_sample.append(f"{target_url}: {err_text}")
                    await asyncio.to_thread(
                        _update_frontier_record,
                        target_url,
                        FrontierStatus.FAILED,
                        status_code,
                        err_text,
                    )
                    continue

                meta = await asyncio.to_thread(extract_page_metadata, html_text, final_url)
                outgoing_links: List[str] = meta["links"]
                new_links = [u for u in outgoing_links if u not in recently_indexed]
                added_to_queue = queue.push_many(new_links)
                if new_links:
                    persisted = await asyncio.to_thread(
                        _persist_discovered_urls, new_links, final_url, 1, 50
                    )
                    discovered_urls += persisted
                elif added_to_queue:
                    discovered_urls += added_to_queue

                # If this was only a seed fetched to discover new outgoing links, or redirected to an already-indexed page, don't duplicate it
                canonical_url = meta["canonical_url"]
                if is_recently_indexed or final_url in recently_indexed or canonical_url in recently_indexed:
                    skipped_recent_urls += 1
                    continue

                body = meta["body"]
                if len(body) < 80:
                    failed_urls += 1
                    await asyncio.to_thread(
                        _update_frontier_record,
                        final_url,
                        FrontierStatus.SKIPPED_POLICY,
                        status_code,
                        "Insufficient extractable text",
                    )
                    continue

                domain = (urlparse(final_url).hostname or "").lower()
                content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
                doc_id = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:16]
                now_iso = datetime.now(timezone.utc).isoformat()

                doc = {
                    "id": doc_id,
                    "url": final_url,
                    "canonical_url": canonical_url,
                    "domain": domain,
                    "category": "Daily Web Crawl",
                    "title": meta["title"],
                    "snippet": meta["snippet"],
                    "headings": meta.get("headings", []),
                    "content": f"{meta['title']}\n\nDomain: {domain}\nURL: {final_url}\n\n{body}",
                    "content_hash": content_hash,
                    "language": "en",
                    "document_type": "live_web_page",
                    "published_at": now_iso,
                    "indexed_at": now_iso,
                    "pagerank": 0.82,
                }

                await asyncio.to_thread(fts_repo.index_document, doc)
                if settings.SEMANTIC_SEARCH_ENABLED:
                    try:
                        from app.semantic.vector_store import get_vector_store
                        headings_text = " ".join(meta.get("headings") or [])
                        emb_text = f"{meta['title']} {headings_text} {meta['snippet']} {body[:1500]}"
                        get_vector_store().upsert_embedding_async(doc_id, emb_text)
                    except Exception as emb_exc:
                        logger.debug("Auto-embedding hook skipped for %s: %s", doc_id, emb_exc)
                await asyncio.to_thread(
                    _update_frontier_record,
                    final_url,
                    FrontierStatus.FETCHED,
                    status_code,
                    None,
                    content_hash,
                    canonical_url,
                )
                queue.record_indexed(final_url)
                recently_indexed.add(final_url)
                recently_indexed.add(canonical_url)
                domains_crawled.add(domain)
                newly_crawled_docs.append(doc)
                indexed_urls += 1

                if indexed_urls % 10 == 0 or indexed_urls == target_pages:
                    await asyncio.to_thread(
                        _update_daily_job_record,
                        job_id,
                        processed_urls=processed_urls,
                        indexed_urls=indexed_urls,
                        failed_urls=failed_urls,
                    )
                    logger.info(
                        "Daily crawl job #%d progress: [%d/%d] indexed (%s)",
                        job_id, indexed_urls, target_pages, final_url,
                    )

        # Invalidate cached searches so freshly crawled pages show up right away
        if indexed_urls > 0:
            try:
                from app.services.search_service import _global_query_cache
                with _global_query_cache._lock:
                    _global_query_cache._cache.clear()
            except Exception:
                pass

        # Optional Google Drive archival so ephemeral Render restarts preserve daily crawls
        if not should_archive:
            drive_result: Dict[str, Any] = {"archived": False, "reason": "disabled_for_run"}
        elif not newly_crawled_docs:
            drive_result = {"archived": False, "reason": "no_new_documents"}
        else:
            drive_result = await asyncio.to_thread(
                _archive_daily_docs_to_drive, newly_crawled_docs, job_id
            )

        duration = round(time.monotonic() - start_monotonic, 2)
        finished_at = datetime.now(timezone.utc)
        summary = {
            "job_id": job_id,
            "status": "completed",
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "duration_seconds": duration,
            "target_pages": target_pages,
            "processed_urls": processed_urls,
            "indexed_urls": indexed_urls,
            "skipped_recent_urls": skipped_recent_urls,
            "failed_urls": failed_urls,
            "discovered_urls": discovered_urls,
            "domains_crawled": sorted(domains_crawled),
            "drive_backup": drive_result,
            "errors_sample": errors_sample,
        }

        await asyncio.to_thread(
            _update_daily_job_record,
            job_id,
            status="completed",
            processed_urls=processed_urls,
            indexed_urls=indexed_urls,
            failed_urls=failed_urls,
            summary=summary,
            finished=True,
        )
        logger.info(
            "Daily crawl job #%d completed in %.1fs: %d indexed, %d failed, %d skipped, %d discovered (drive_archived=%s).",
            job_id, duration, indexed_urls, failed_urls, skipped_recent_urls, discovered_urls,
            drive_result.get("archived", False),
        )
        return summary

    except asyncio.CancelledError:
        if job_id is not None:
            await asyncio.to_thread(
                _update_daily_job_record,
                job_id,
                status="cancelled",
                processed_urls=processed_urls,
                indexed_urls=indexed_urls,
                failed_urls=failed_urls,
                error_message="Cancelled during server shutdown",
                finished=True,
            )
        raise
    except Exception as exc:
        logger.exception("Daily crawl job #%s failed: %s", job_id, exc)
        if job_id is not None:
            await asyncio.to_thread(
                _update_daily_job_record,
                job_id,
                status="failed",
                processed_urls=processed_urls,
                indexed_urls=indexed_urls,
                failed_urls=failed_urls,
                error_message=str(exc),
                finished=True,
            )
        return {
            "job_id": job_id,
            "status": "failed",
            "error": str(exc),
            "processed_urls": processed_urls,
            "indexed_urls": indexed_urls,
            "failed_urls": failed_urls,
        }
    finally:
        _release_daily_lock()


def get_daily_crawl_status() -> Dict[str, Any]:
    """Return operational status, schedule, and recent run history of the daily crawler."""
    settings = get_settings()
    recover_stale_daily_jobs(30)

    db = get_db_manager().get_session()
    recent_runs: List[Dict[str, Any]] = []
    last_completed_at: Optional[datetime] = None
    frontier_queued = 0
    try:
        jobs = (
            db.query(CrawlJob)
            .filter(CrawlJob.job_type == DAILY_JOB_TYPE)
            .order_by(CrawlJob.id.desc())
            .limit(10)
            .all()
        )
        for j in jobs:
            parsed_cfg: Dict[str, Any] = {}
            if j.config:
                try:
                    parsed_cfg = json.loads(j.config)
                except Exception:
                    parsed_cfg = {}
            finished_utc = _as_utc(j.finished_at)
            started_utc = _as_utc(j.started_at)
            if j.status == "completed" and last_completed_at is None:
                last_completed_at = finished_utc or started_utc
            recent_runs.append({
                "id": j.id,
                "status": j.status,
                "started_at": started_utc.isoformat() if started_utc else None,
                "finished_at": finished_utc.isoformat() if finished_utc else None,
                "processed_urls": j.processed_urls,
                "indexed_urls": j.indexed_urls,
                "failed_urls": j.failed_urls,
                "error_message": j.error_message,
                "drive_backup": parsed_cfg.get("drive_backup"),
                "domains_crawled": parsed_cfg.get("domains_crawled"),
                "duration_seconds": parsed_cfg.get("duration_seconds"),
            })

        frontier_queued = (
            db.query(URLRecord)
            .filter(URLRecord.status == FrontierStatus.QUEUED)
            .count()
        )
    finally:
        db.close()

    total_docs = 0
    try:
        total_docs = get_sqlite_fts_repo().count()
    except Exception:
        pass

    interval_delta = timedelta(hours=settings.DAILY_CRAWLER_INTERVAL_HOURS)
    if last_completed_at:
        next_due = last_completed_at + interval_delta
    else:
        next_due = datetime.now(timezone.utc)

    return {
        "enabled": settings.DAILY_CRAWLER_ENABLED,
        "is_running": is_daily_crawl_running(),
        "interval_hours": settings.DAILY_CRAWLER_INTERVAL_HOURS,
        "target_pages": settings.DAILY_CRAWLER_TARGET_PAGES,
        "recrawl_days": settings.DAILY_CRAWLER_RECRAWL_DAYS,
        "archive_to_drive": settings.DAILY_CRAWLER_ARCHIVE_TO_DRIVE,
        "total_indexed_documents": total_docs,
        "frontier_queued_urls": frontier_queued,
        "last_run": recent_runs[0] if recent_runs else None,
        "last_completed_at": last_completed_at.isoformat() if last_completed_at else None,
        "next_scheduled_at": next_due.isoformat(),
        "recent_runs": recent_runs,
        "trigger_endpoint": "/api/v1/crawl/daily/run",
        "hosting_note": (
            "Render free tier spins down after ~15 minutes of inactivity, so pair "
            "this service with .github/workflows/daily_render_crawl.yml (free daily cron) "
            "to guarantee reliable daily runs."
        ),
    }


async def run_daily_render_crawler(
    daily_target: Optional[int] = None,
    interval_hours: Optional[float] = None,
    startup_delay_seconds: Optional[float] = None,
) -> None:
    """
    Long-running daily auto-crawl loop for always-on hosts (or as a fallback on Render).
    Avoids duplicate runs within interval_hours by checking persisted CrawlJob history.
    """
    settings = get_settings()
    if not settings.DAILY_CRAWLER_ENABLED:
        logger.info("Daily auto-crawler is disabled via DAILY_CRAWLER_ENABLED=false.")
        return

    delay = settings.DAILY_CRAWLER_STARTUP_DELAY_SECONDS if startup_delay_seconds is None else startup_delay_seconds
    interval = settings.DAILY_CRAWLER_INTERVAL_HOURS if interval_hours is None else interval_hours
    interval_seconds = max(300.0, float(interval) * 3600.0)

    if delay > 0:
        await asyncio.sleep(delay)

    while True:
        try:
            last_completed = await asyncio.to_thread(_get_last_completed_daily_run)
            if last_completed:
                elapsed = (datetime.now(timezone.utc) - last_completed).total_seconds()
                remaining = interval_seconds - elapsed
                if remaining > 0:
                    logger.info(
                        "Daily crawl already completed recently (%s); next run in %.1f minutes.",
                        last_completed.isoformat(),
                        remaining / 60.0,
                    )
                    await asyncio.sleep(remaining)
                    continue

            await run_daily_crawl_cycle(
                max_pages=daily_target or settings.DAILY_CRAWLER_TARGET_PAGES,
                force=False,
            )
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            logger.info("Daily render crawler loop cancelled cleanly.")
            raise
        except Exception as exc:
            logger.warning("Daily crawler loop error (retrying in 15 min): %s", exc)
            await asyncio.sleep(900)
