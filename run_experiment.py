"""Measure parsing reuse across a committed rename and an edit."""

import json

from index import build, query
from test_index import SearchTests


def main() -> None:
    fixture = SearchTests()
    fixture.setUp()
    try:
        first = fixture.first
        fixture.git("mv", "legacy.py", "old.py")
        fixture.commit()
        renamed = build(fixture.db, "sample", fixture.repo, "HEAD")
        (fixture.repo / "billing.py").write_text("def charge(): pass\n")
        fixture.commit()
        edited = build(fixture.db, "sample", fixture.repo, "HEAD")
        print(
            json.dumps(
                {
                    "initial": first,
                    "rename": renamed,
                    "edit": edited,
                    "renew_matches": [
                        r["path"]
                        for r in query(
                            fixture.db, "sample", edited["revision"], "renew"
                        )
                    ],
                },
                indent=2,
            )
        )
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()
