"""Run a small retrieval fixture and measure parsing reuse after a rename."""

import json
import sqlite3
import statistics
import time

from index import build, query
from test_index import SearchTests

QUESTIONS = (
    ("renew", {"billing.py", "old.py"}),
    ("cancel", {"cancel.py"}),
    ("provider receipt", {"provider.py"}),
)


def compare_rankings(db: sqlite3.Connection, rev: str) -> dict:
    results = {}
    for label, boost in (("lexical", False), ("symbol_weight", True)):
        timings = []
        found = []
        for term, expected in QUESTIONS:
            for _ in range(20):
                start = time.perf_counter_ns()
                rows = query(db, "sample", rev, term, 2, symbol_boost=boost)
                timings.append(time.perf_counter_ns() - start)
            paths = [row["path"] for row in rows]
            found.append(
                {
                    "term": term,
                    "paths": paths,
                    "recall_at_2": len(set(paths) & expected) / len(expected),
                }
            )
        results[label] = {
            "queries": found,
            "median_warm_ms": statistics.median(timings) / 1_000_000,
        }
    return results


def main() -> None:
    fixture = SearchTests()
    fixture.setUp()
    try:
        first = fixture.first
        fixture.git("mv", "legacy.py", "old.py")
        fixture.commit()
        renamed = build(fixture.db, "sample", fixture.repo, "HEAD")
        (fixture.repo / "billing.py").write_text("def renew(): return 'billing'\n")
        (fixture.repo / "cancel.py").write_text("def cancel(): pass\n")
        (fixture.repo / "notes.py").write_text("# " + "renew " * 25 + "cancel\n")
        (fixture.repo / "provider.py").write_text(
            "# Match one provider receipt per intent\n"
        )
        fixture.commit()
        path = fixture.repo / "benchmark.sqlite"
        with sqlite3.connect(path) as db:
            fixture.db.backup(db)
            start = time.perf_counter_ns()
            edited = build(db, "sample", fixture.repo, "HEAD")
            build_ms = (time.perf_counter_ns() - start) / 1_000_000
            rankings = compare_rankings(db, edited["revision"])
        print(
            json.dumps(
                {
                    "initial": first,
                    "rename": renamed,
                    "edit": edited,
                    "edit_build_ms": build_ms,
                    "database_bytes": path.stat().st_size,
                    "rankings": rankings,
                },
                indent=2,
            )
        )
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()
