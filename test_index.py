import pathlib
import sqlite3
import subprocess
import tempfile
import unittest

from index import build, query


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = pathlib.Path(self.tmp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "billing.py").write_text("def renew():\n    return 1\n")
        (self.repo / "legacy.py").write_text("def renew():\n    return 2\n")
        (self.repo / "readme.txt").write_text("renew")
        self.commit()
        self.first = build(self.db, "sample", self.repo, "HEAD")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], stderr=subprocess.STDOUT
        )

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def test_duplicate_symbol_and_provenance(self):
        rows = query(self.db, "sample", self.first["revision"], "renew")
        self.assertEqual({r["path"] for r in rows}, {"billing.py", "legacy.py"})
        self.assertTrue(all(r["symbols"][0]["line"] == 1 and r["blob"] for r in rows))

    def test_rename_reuses_content(self):
        self.git("mv", "legacy.py", "old.py")
        self.commit()
        latest = build(self.db, "sample", self.repo, "HEAD")
        self.assertEqual((latest["parsed"], latest["reused"]), (0, 2))
        self.assertEqual(
            {r["path"] for r in query(self.db, "sample", latest["revision"], "renew")},
            {"billing.py", "old.py"},
        )
        self.assertIn(
            "legacy.py",
            {
                r["path"]
                for r in query(self.db, "sample", self.first["revision"], "renew")
            },
        )

    def test_changed_blob_and_dirty_worktree(self):
        (self.repo / "billing.py").write_text("def charge(): pass\n")
        self.commit()
        (self.repo / "billing.py").write_text("def secret_uncommitted(): pass\n")
        latest = build(self.db, "sample", self.repo, "HEAD")
        self.assertEqual((latest["parsed"], latest["reused"]), (1, 1))
        self.assertEqual(
            query(self.db, "sample", latest["revision"], "secret_uncommitted"), []
        )

    def test_stale_and_cross_repo(self):
        with self.assertRaises(ValueError):
            query(self.db, "sample", "missing", "renew")
        with self.assertRaises(ValueError):
            query(self.db, "different", self.first["revision"], "renew")

    def test_rebuild_is_idempotent(self):
        build(self.db, "sample", self.repo, "HEAD")
        self.assertEqual(
            len(query(self.db, "sample", self.first["revision"], "renew")), 2
        )

    def test_syntax_error_not_silently_dropped(self):
        (self.repo / "bad.py").write_text("def renew(:\n")
        self.commit()
        latest = build(self.db, "sample", self.repo, "HEAD")
        bad = next(
            r
            for r in query(self.db, "sample", latest["revision"], "renew")
            if r["path"] == "bad.py"
        )
        self.assertTrue(bad["parse_error"])


if __name__ == "__main__":
    unittest.main()
