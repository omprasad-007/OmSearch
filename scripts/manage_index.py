import argparse
import json
import sys
from pathlib import Path

# Add backend to path
root_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root_dir / "backend"))

from app.core.config import get_settings
from app.indexing.client_manager import get_client_manager
from app.indexing.partition_manager import IndexPartitionManager
from app.repositories.opensearch_mapping import build_index_mapping, validate_index_mapping
from app.repositories.opensearch_repo import get_opensearch_repo


def main():
    parser = argparse.ArgumentParser(description="OM Search - Phase 5 OpenSearch Index & Lifecycle Tool")
    parser.add_argument(
        "action",
        choices=["create", "delete", "recreate", "status", "mapping", "health", "partitions", "switch-alias", "reindex"],
        help="Action to perform",
    )
    parser.add_argument("--index", default=None, help="Index name override")
    parser.add_argument("--target-index", default=None, help="Target versioned index (for switch-alias / reindex)")
    parser.add_argument("--alias", default=None, help="Alias name override")
    parser.add_argument("--shards", type=int, default=None, help="Primary shard count override")
    parser.add_argument("--replicas", type=int, default=None, help="Replica shard count override")
    parser.add_argument("--confirm", action="store_true", help="Required confirmation for destructive/migration actions")
    args = parser.parse_args()

    settings = get_settings()
    repo = get_opensearch_repo()
    client_mgr = get_client_manager()
    part_mgr = IndexPartitionManager(settings=settings, client_manager=client_mgr)

    index_name = args.index or settings.OPENSEARCH_INDEX_NAME
    alias_name = args.alias or settings.OPENSEARCH_INDEX_ALIAS
    shards = settings.OPENSEARCH_SHARDS if args.shards is None else args.shards
    replicas = settings.OPENSEARCH_REPLICAS if args.replicas is None else args.replicas
    mapping_body = build_index_mapping(
        number_of_shards=shards,
        number_of_replicas=replicas,
        refresh_interval=settings.OPENSEARCH_REFRESH_INTERVAL,
    )

    print(f"OM Search Index Manager: index='{index_name}', alias='{alias_name}'")

    if args.action == "partitions":
        print(json.dumps(part_mgr.list_partitions(), indent=2))
        return

    if args.action == "health":
        print(json.dumps(client_mgr.get_cluster_overview(), indent=2))
        return

    if not repo.ping():
        print(f"Warning: OpenSearch not reachable at {settings.opensearch_url}")
        if args.action in ("status", "mapping"):
            valid, errs = validate_index_mapping(mapping_body)
            print(f"Mapping valid: {valid}" + (f" ({errs})" if errs else ""))
            print(json.dumps(mapping_body, indent=2))
            return
        sys.exit(1)

    client = repo.get_client()

    if args.action == "create":
        res = part_mgr.create_versioned_index(
            index_name=index_name,
            alias_name=alias_name,
            shards=shards,
            replicas=replicas,
            attach_alias=True,
        )
        print(json.dumps(res, indent=2))

    elif args.action == "delete":
        if not args.confirm:
            print("Refusing to delete index without --confirm.")
            sys.exit(2)
        print(json.dumps(part_mgr.delete_obsolete_index(index_name, confirm=True), indent=2))

    elif args.action == "recreate":
        if not args.confirm:
            print("Refusing to recreate (delete+create) index without --confirm.")
            sys.exit(2)
        if client.indices.exists(index=index_name):
            client.indices.delete(index=index_name)
            print(f"Deleted existing index '{index_name}'.")
        res = part_mgr.create_versioned_index(
            index_name=index_name,
            alias_name=alias_name,
            shards=shards,
            replicas=replicas,
            attach_alias=True,
        )
        print(json.dumps(res, indent=2))

    elif args.action == "switch-alias":
        if not args.target_index:
            print("--target-index is required for switch-alias.")
            sys.exit(2)
        print(json.dumps(part_mgr.switch_alias_atomically(alias_name, args.target_index, old_index=args.index), indent=2))

    elif args.action == "reindex":
        if not args.confirm:
            print("Refusing to run reindex without --confirm.")
            sys.exit(2)
        print(
            json.dumps(
                part_mgr.reindex_and_switch(
                    source_index=index_name,
                    target_index=args.target_index,
                    alias_name=alias_name,
                    confirm=True,
                    switch_alias=True,
                ),
                indent=2,
            )
        )

    elif args.action == "status":
        exists = client.indices.exists(index=index_name)
        print(f"Index '{index_name}' exists: {exists}")
        if exists:
            stats = client.indices.stats(index=index_name)
            docs = stats["indices"][index_name]["total"]["docs"]["count"]
            size_bytes = stats["indices"][index_name]["total"]["store"]["size_in_bytes"]
            print(f"Document count: {docs}")
            print(f"Store size: {size_bytes} bytes")
            aliases = client.indices.get_alias(index=index_name)
            print(f"Active aliases: {list(aliases.get(index_name, {}).get('aliases', {}).keys())}")

    elif args.action == "mapping":
        if client.indices.exists(index=index_name):
            print(json.dumps(client.indices.get_mapping(index=index_name), indent=2))
        else:
            print(json.dumps(mapping_body, indent=2))


if __name__ == "__main__":
    main()
