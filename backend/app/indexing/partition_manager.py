"""
OM Search — Phase 5 Index Partition & Alias Lifecycle Manager
Manages versioned index naming, alias switching (atomic zero-downtime swap),
rollover threshold detection, mapping validation, controlled reindexing,
and safe deletion of obsolete indexes.
"""
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.core.config import Settings, get_settings
from app.indexing.client_manager import OpenSearchClientManager, get_client_manager
from app.repositories.database import IndexPartition, get_db_manager
from app.repositories.opensearch_mapping import build_index_mapping, validate_index_mapping

logger = logging.getLogger("om_indexing.partitions")

_VERSION_RE = re.compile(r"_v(\d+)$")


class IndexPartitionManager:
    """
    Controls versioned OpenSearch indexes and aliases without disrupting live search.
    """

    def __init__(
        self,
        settings: Optional[Settings] = None,
        client_manager: Optional[OpenSearchClientManager] = None,
    ):
        self.settings = settings or get_settings()
        self.client_mgr = client_manager or get_client_manager()
        self.db_mgr = get_db_manager()

    def build_next_index_name(self, base_alias: Optional[str] = None, current_index: Optional[str] = None) -> tuple[str, str]:
        """Compute next versioned index name (e.g. om_documents_v1 -> om_documents_v2)."""
        alias = base_alias or self.settings.OPENSEARCH_INDEX_ALIAS
        curr = current_index or self.settings.OPENSEARCH_INDEX_NAME
        match = _VERSION_RE.search(curr)
        next_num = int(match.group(1)) + 1 if match else 2
        version = f"v{next_num}"
        return f"{alias}_{version}", version

    def get_write_index(self, alias_name: Optional[str] = None) -> str:
        """Resolve the current write index name (DB registry first, then config default)."""
        alias = alias_name or self.settings.OPENSEARCH_INDEX_ALIAS
        db = self.db_mgr.get_session()
        try:
            row = (
                db.query(IndexPartition)
                .filter(
                    IndexPartition.alias_name == alias,
                    IndexPartition.is_write_index == 1,
                    IndexPartition.status == "active",
                )
                .order_by(IndexPartition.id.desc())
                .first()
            )
            if row:
                return row.index_name
        finally:
            db.close()
        return self.settings.OPENSEARCH_INDEX_NAME

    def ensure_partition_record(
        self,
        index_name: str,
        alias_name: Optional[str] = None,
        index_version: str = "v2",
        is_write_index: bool = True,
        is_active_read: bool = True,
        status: str = "active",
    ) -> IndexPartition:
        """Idempotently register or update an IndexPartition metadata row."""
        alias = alias_name or self.settings.OPENSEARCH_INDEX_ALIAS
        db = self.db_mgr.get_session()
        try:
            row = db.query(IndexPartition).filter(IndexPartition.index_name == index_name).first()
            now = datetime.now(timezone.utc)
            if not row:
                row = IndexPartition(
                    partition_id=f"part_{uuid.uuid4().hex[:12]}",
                    index_name=index_name,
                    alias_name=alias,
                    index_version=index_version,
                    partition_strategy=self.settings.INDEXING_PARTITION_STRATEGY,
                    shard_count=self.settings.OPENSEARCH_SHARDS,
                    replica_count=self.settings.OPENSEARCH_REPLICAS,
                    is_write_index=1 if is_write_index else 0,
                    is_active_read=1 if is_active_read else 0,
                    status=status,
                    created_at=now,
                    updated_at=now,
                )
                db.add(row)
            else:
                row.alias_name = alias
                row.index_version = index_version
                row.is_write_index = 1 if is_write_index else 0
                row.is_active_read = 1 if is_active_read else 0
                row.status = status
                row.updated_at = now
            db.commit()
            db.refresh(row)
            return row
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def create_versioned_index(
        self,
        index_name: str,
        alias_name: Optional[str] = None,
        index_version: str = "v2",
        shards: Optional[int] = None,
        replicas: Optional[int] = None,
        refresh_interval: Optional[str] = None,
        attach_alias: bool = False,
    ) -> Dict[str, Any]:
        """Validate mapping, create a versioned OpenSearch index, and record partition metadata."""
        s = self.settings.OPENSEARCH_SHARDS if shards is None else shards
        r = self.settings.OPENSEARCH_REPLICAS if replicas is None else replicas
        rf = refresh_interval or self.settings.OPENSEARCH_REFRESH_INTERVAL
        alias = alias_name or self.settings.OPENSEARCH_INDEX_ALIAS

        mapping = build_index_mapping(number_of_shards=s, number_of_replicas=r, refresh_interval=rf)
        valid, errors = validate_index_mapping(mapping)
        if not valid:
            raise ValueError(f"Invalid index mapping: {'; '.join(errors)}")

        client = self.client_mgr.get_client()
        created = False
        if not client.indices.exists(index=index_name):
            client.indices.create(index=index_name, body=mapping)
            created = True
            logger.info("Created OpenSearch index '%s' (shards=%d, replicas=%d).", index_name, s, r)

        if attach_alias and alias:
            client.indices.put_alias(index=index_name, name=alias)

        self.ensure_partition_record(
            index_name=index_name,
            alias_name=alias,
            index_version=index_version,
            is_write_index=attach_alias,
            is_active_read=attach_alias,
            status="active" if attach_alias else "creating",
        )
        return {
            "index_name": index_name,
            "alias_name": alias,
            "index_version": index_version,
            "created": created,
            "attached_alias": attach_alias,
            "shards": s,
            "replicas": r,
            "refresh_interval": rf,
        }

    def switch_alias_atomically(
        self,
        alias_name: str,
        target_index: str,
        old_index: Optional[str] = None,
        keep_old_readable: bool = False,
    ) -> Dict[str, Any]:
        """
        Atomically switch an OpenSearch alias from old_index -> target_index so live search
        experiences zero downtime during migrations or rollovers.
        """
        client = self.client_mgr.get_client()
        if not client.indices.exists(index=target_index):
            raise ValueError(f"Target index '{target_index}' does not exist; aborting alias switch.")

        actions: List[Dict[str, Any]] = []
        removed_indices: List[str] = []

        if old_index and old_index != target_index:
            if not keep_old_readable:
                actions.append({"remove": {"index": old_index, "alias": alias_name}})
                removed_indices.append(old_index)
        elif not keep_old_readable:
            try:
                existing = client.indices.get_alias(name=alias_name)
                for idx in existing.keys():
                    if idx != target_index:
                        actions.append({"remove": {"index": idx, "alias": alias_name}})
                        removed_indices.append(idx)
            except Exception:
                pass

        actions.append({"add": {"index": target_index, "alias": alias_name}})
        client.indices.update_aliases(body={"actions": actions})

        # Update DB partition state
        db = self.db_mgr.get_session()
        try:
            now = datetime.now(timezone.utc)
            for idx in removed_indices:
                row = db.query(IndexPartition).filter(IndexPartition.index_name == idx).first()
                if row:
                    row.is_write_index = 0
                    row.is_active_read = 0
                    row.status = "obsolete"
                    row.rolled_over_at = now
                    row.updated_at = now

            target_row = db.query(IndexPartition).filter(IndexPartition.index_name == target_index).first()
            if target_row:
                target_row.alias_name = alias_name
                target_row.is_write_index = 1
                target_row.is_active_read = 1
                target_row.status = "active"
                target_row.updated_at = now
            else:
                db.add(
                    IndexPartition(
                        partition_id=f"part_{uuid.uuid4().hex[:12]}",
                        index_name=target_index,
                        alias_name=alias_name,
                        index_version="v2",
                        partition_strategy=self.settings.INDEXING_PARTITION_STRATEGY,
                        shard_count=self.settings.OPENSEARCH_SHARDS,
                        replica_count=self.settings.OPENSEARCH_REPLICAS,
                        is_write_index=1,
                        is_active_read=1,
                        status="active",
                        created_at=now,
                        updated_at=now,
                    )
                )
            db.commit()
        finally:
            db.close()

        logger.info("Atomically switched alias '%s': removed=%s -> active='%s'.", alias_name, removed_indices, target_index)
        return {
            "alias_name": alias_name,
            "active_index": target_index,
            "removed_indices": removed_indices,
            "keep_old_readable": keep_old_readable,
        }

    def should_rollover(self, doc_count: int, store_bytes: int = 0) -> bool:
        """Evaluate whether a partition has crossed its rollover threshold."""
        if doc_count >= self.settings.INDEXING_PARTITION_MAX_DOCS:
            return True
        if store_bytes > 0 and store_bytes >= self.settings.OPENSEARCH_STORAGE_BUDGET_BYTES:
            return True
        return False

    def reindex_and_switch(
        self,
        source_index: str,
        target_index: Optional[str] = None,
        alias_name: Optional[str] = None,
        confirm: bool = False,
        switch_alias: bool = True,
    ) -> Dict[str, Any]:
        """
        Perform a controlled zero-downtime OpenSearch _reindex into a fresh versioned index
        and optionally atomically switch the search alias upon success.
        """
        if not confirm:
            raise ValueError("Controlled reindex requires explicit confirm=True.")

        alias = alias_name or self.settings.OPENSEARCH_INDEX_ALIAS
        if target_index:
            dest = target_index
            m = _VERSION_RE.search(target_index)
            version = f"v{m.group(1)}" if m else "v2"
        else:
            dest, version = self.build_next_index_name(base_alias=alias, current_index=source_index)

        client = self.client_mgr.get_client()
        if not client.indices.exists(index=source_index):
            raise ValueError(f"Source index '{source_index}' does not exist.")

        self.create_versioned_index(index_name=dest, alias_name=alias, index_version=version, attach_alias=False)
        reindex_resp = client.reindex(
            body={
                "conflicts": "proceed",
                "source": {"index": source_index},
                "dest": {"index": dest},
            },
            wait_for_completion=True,
            refresh=True,
        )
        failures = reindex_resp.get("failures", []) if isinstance(reindex_resp, dict) else []
        created_docs = int(reindex_resp.get("created", 0)) if isinstance(reindex_resp, dict) else 0
        updated_docs = int(reindex_resp.get("updated", 0)) if isinstance(reindex_resp, dict) else 0

        switched = False
        if switch_alias and not failures:
            self.switch_alias_atomically(alias_name=alias, target_index=dest, old_index=source_index)
            switched = True

        return {
            "source_index": source_index,
            "target_index": dest,
            "alias_name": alias,
            "created": created_docs,
            "updated": updated_docs,
            "failures": len(failures),
            "failure_details": failures[:10],
            "alias_switched": switched,
        }

    def delete_obsolete_index(self, index_name: str, confirm: bool = False) -> Dict[str, Any]:
        """Safely delete an obsolete index. Refuses deleting active alias targets or unconfirmed calls."""
        if not confirm:
            raise ValueError("Deleting an index requires explicit confirm=True.")

        db = self.db_mgr.get_session()
        try:
            row = db.query(IndexPartition).filter(IndexPartition.index_name == index_name).first()
            if row and (row.is_write_index == 1 or row.is_active_read == 1 or row.status == "active"):
                raise ValueError(f"Refusing to delete active index '{index_name}'. Switch aliases first.")
        finally:
            db.close()

        client = self.client_mgr.get_client()
        try:
            aliases = client.indices.get_alias(index=index_name)
            attached = list(aliases.get(index_name, {}).get("aliases", {}).keys())
            if attached:
                raise ValueError(f"Refusing to delete index '{index_name}' while aliases are attached: {attached}")
        except ValueError:
            raise
        except Exception:
            pass

        deleted = False
        if client.indices.exists(index=index_name):
            client.indices.delete(index=index_name)
            deleted = True

        db = self.db_mgr.get_session()
        try:
            row = db.query(IndexPartition).filter(IndexPartition.index_name == index_name).first()
            if row:
                row.status = "deleted"
                row.updated_at = datetime.now(timezone.utc)
                db.commit()
        finally:
            db.close()

        return {"index_name": index_name, "deleted": deleted}

    def list_partitions(self) -> List[Dict[str, Any]]:
        """Return registered partition metadata from DB."""
        db = self.db_mgr.get_session()
        try:
            rows = db.query(IndexPartition).order_by(IndexPartition.id.desc()).all()
            return [
                {
                    "partition_id": r.partition_id,
                    "index_name": r.index_name,
                    "alias_name": r.alias_name,
                    "index_version": r.index_version,
                    "partition_strategy": r.partition_strategy,
                    "shard_count": r.shard_count,
                    "replica_count": r.replica_count,
                    "doc_count": r.doc_count,
                    "store_bytes": r.store_bytes,
                    "is_write_index": bool(r.is_write_index),
                    "is_active_read": bool(r.is_active_read),
                    "status": r.status,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "rolled_over_at": r.rolled_over_at.isoformat() if r.rolled_over_at else None,
                }
                for r in rows
            ]
        finally:
            db.close()
