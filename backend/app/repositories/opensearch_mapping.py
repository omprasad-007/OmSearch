from typing import Dict, Any, Optional


def build_index_mapping(
    number_of_shards: int = 1,
    number_of_replicas: int = 0,
    refresh_interval: str = "1s",
) -> Dict[str, Any]:
    """
    Build Phase 5 OpenSearch index settings & mappings with:
    - Configurable shard, replica, and refresh settings
    - Strict separation of searchable text vs exact/filter metadata
    - Multi-fields for exact matching, English stemming, and autocomplete suggestions
    - Phase 3 ranking signals (pagerank, quality_score, spam_risk, freshness dates)
    - Provenance, versioning, and tombstone fields (source_type, version_sequence, is_deleted)
    - ignore_above bounds on URL keywords to prevent oversized-term indexing failures
    """
    if number_of_shards < 1:
        raise ValueError(f"number_of_shards must be >= 1, got {number_of_shards}")
    if number_of_replicas < 0:
        raise ValueError(f"number_of_replicas must be >= 0, got {number_of_replicas}")

    return {
        "settings": {
            "index": {
                "number_of_shards": number_of_shards,
                "number_of_replicas": number_of_replicas,
                "refresh_interval": refresh_interval,
                "mapping": {
                    "total_fields": {"limit": 100},
                },
            },
            "analysis": {
                "filter": {
                    "english_stop": {
                        "type": "stop",
                        "stopwords": "_english_",
                    },
                    "english_stemmer": {
                        "type": "stemmer",
                        "language": "english",
                    },
                    "edge_ngram_filter": {
                        "type": "edge_ngram",
                        "min_gram": 2,
                        "max_gram": 15,
                    },
                },
                "analyzer": {
                    "om_english_analyzer": {
                        "type": "custom",
                        "tokenizer": "standard",
                        "filter": [
                            "lowercase",
                            "english_stop",
                            "english_stemmer",
                        ],
                    },
                    "om_suggest_analyzer": {
                        "type": "custom",
                        "tokenizer": "standard",
                        "filter": [
                            "lowercase",
                            "edge_ngram_filter",
                        ],
                    },
                },
            },
        },
        "mappings": {
            "properties": {
                # Identity & URLs (metadata only, ignore_above guards against huge URLs)
                "id": {"type": "keyword", "ignore_above": 128},
                "url": {"type": "keyword", "ignore_above": 2048},
                "canonical_url": {"type": "keyword", "ignore_above": 2048},
                "domain": {"type": "keyword", "ignore_above": 255},
                # Primary searchable content
                "title": {
                    "type": "text",
                    "analyzer": "standard",
                    "fields": {
                        "english": {
                            "type": "text",
                            "analyzer": "om_english_analyzer",
                        },
                        "keyword": {
                            "type": "keyword",
                            "ignore_above": 256,
                        },
                        "suggest": {
                            "type": "text",
                            "analyzer": "om_suggest_analyzer",
                            "search_analyzer": "standard",
                        },
                    },
                },
                "description": {
                    "type": "text",
                    "analyzer": "standard",
                },
                "headings": {
                    "type": "text",
                    "analyzer": "standard",
                },
                "content": {
                    "type": "text",
                    "analyzer": "standard",
                    "index_options": "positions",
                    "fields": {
                        "english": {
                            "type": "text",
                            "analyzer": "om_english_analyzer",
                            "index_options": "positions",
                        },
                    },
                },
                "snippet": {
                    "type": "text",
                    "analyzer": "standard",
                },
                # Classification & timestamps
                "language": {"type": "keyword", "ignore_above": 16},
                "document_type": {"type": "keyword", "ignore_above": 64},
                "published_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "fetched_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "indexed_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                # Provenance, versioning & integrity
                "content_hash": {"type": "keyword", "ignore_above": 128},
                "http_status": {"type": "integer"},
                "source_type": {"type": "keyword", "ignore_above": 64},
                "source_archive_id": {"type": "keyword", "ignore_above": 255},
                "version_sequence": {"type": "integer"},
                "schema_version": {"type": "keyword", "ignore_above": 16},
                "is_deleted": {"type": "boolean"},
                # Phase 3 ranking & quality signals
                "pagerank": {"type": "float"},
                "quality_score": {"type": "float"},
                "spam_risk": {"type": "float"},
            }
        },
    }


def validate_index_mapping(mapping: Optional[Dict[str, Any]]) -> tuple[bool, list[str]]:
    """Validate required fields and types exist in an OpenSearch index mapping body."""
    if not isinstance(mapping, dict):
        return False, ["Mapping must be a dictionary."]
    props = mapping.get("mappings", {}).get("properties", {})
    if not isinstance(props, dict):
        return False, ["Mapping missing mappings.properties dictionary."]

    required_types = {
        "id": "keyword",
        "url": "keyword",
        "canonical_url": "keyword",
        "domain": "keyword",
        "title": "text",
        "content": "text",
        "snippet": "text",
        "language": "keyword",
        "indexed_at": "date",
        "content_hash": "keyword",
        "pagerank": "float",
        "quality_score": "float",
        "spam_risk": "float",
        "is_deleted": "boolean",
    }
    errors: list[str] = []
    for field_name, expected_type in required_types.items():
        if field_name not in props:
            errors.append(f"Missing required field '{field_name}'.")
        elif props[field_name].get("type") != expected_type:
            errors.append(
                f"Field '{field_name}' expected type '{expected_type}', got '{props[field_name].get('type')}'."
            )
    return len(errors) == 0, errors


# Backward-compatible default export (development-friendly 1 shard, 0 replicas)
OPENSEARCH_INDEX_MAPPING: Dict[str, Any] = build_index_mapping(
    number_of_shards=1,
    number_of_replicas=0,
    refresh_interval="1s",
)
