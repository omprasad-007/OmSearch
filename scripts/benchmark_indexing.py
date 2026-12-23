#!/usr/bin/env python3
"""
OM Search — Phase 5 Reproducible Indexing Benchmark CLI
Runs isolated batch-size x worker-count benchmarks and writes a JSON report.
Does NOT fabricate numbers or touch production indexes.
"""
import argparse
import json
import sys
from pathlib import Path

root_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root_dir / "backend"))
sys.path.insert(0, str(root_dir))

from app.indexing.benchmark import run_benchmark_matrix


def main():
    parser = argparse.ArgumentParser(description="OM Search Phase 5 Indexing Benchmark")
    parser.add_argument("--docs", type=int, default=10000, help="Document count (e.g. 10000, 100000, 1000000)")
    parser.add_argument("--batch-sizes", default="100,250,500", help="Comma-separated batch sizes")
    parser.add_argument("--workers", default="1,2", help="Comma-separated worker counts")
    parser.add_argument("--out", default="docs/experiments/phase5_indexing_benchmark.json", help="Output JSON report path")
    args = parser.parse_args()

    batch_sizes = [int(x.strip()) for x in args.batch_sizes.split(",") if x.strip()]
    worker_counts = [int(x.strip()) for x in args.workers.split(",") if x.strip()]

    print("=" * 72)
    print(f"OM SEARCH — PHASE 5 INDEXING BENCHMARK (docs={args.docs:,})")
    print(f"Batch sizes: {batch_sizes} | Workers: {worker_counts}")
    print("=" * 72)

    report = run_benchmark_matrix(
        doc_count=args.docs,
        batch_sizes=batch_sizes,
        worker_counts=worker_counts,
    )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    for r in report["runs"]:
        print(
            f"bs={r['batch_size']:<4} w={r['workers']} | "
            f"{r['docs_per_second']:>8.1f} docs/s | "
            f"dur={r['total_duration_seconds']:>6.2f}s | "
            f"p50={r['bulk_latency_p50_ms']:>6.1f}ms p95={r['bulk_latency_p95_ms']:>6.1f}ms | "
            f"disk={r['disk_usage_bytes']/1e6:>5.2f}MB ({r['disk_bytes_per_doc']:.0f} B/doc) | "
            f"peakRAM={r['python_peak_memory_mb']:.2f}MB | "
            f"q_avg={r['search_query_avg_ms']:.2f}ms"
        )
    print(f"\nReport written to: {out_path}")


if __name__ == "__main__":
    main()
