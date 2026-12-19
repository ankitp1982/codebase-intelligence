import pathlib
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from index import build, definitions, query, read_source, search_table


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

    def test_exact_definition_ahead_of_frequent_reference(self):
        (self.repo / "billing.py").write_text(
            "def renew():\n    return 1\n" + "# additional context\n" * 300
        )
        (self.repo / "mentions.py").write_text("# " + "renew " * 30 + "\n")
        self.git("rm", "legacy.py")
        self.commit()
        revision = build(self.db, "sample", self.repo, "HEAD")["revision"]
        self.assertEqual(query(self.db, "sample", revision, "renew", 1)[0]["path"], "billing.py")
        self.assertEqual(
            query(self.db, "sample", revision, "renew", 1, symbol_boost=False)[0]["path"],
            "mentions.py",
        )

    def test_directory_scope_uses_full_segments(self):
        for name in ("app", "app_test"):
            directory = self.repo / name
            directory.mkdir()
            (directory / "billing.py").write_text("def renew(): return 1\n")
        self.commit()
        revision = build(self.db, "sample", self.repo, "HEAD")["revision"]
        rows = query(self.db, "sample", revision, "renew", under="app/")
        self.assertEqual([row["path"] for row in rows], ["app/billing.py"])
        with self.assertRaises(ValueError):
            query(self.db, "sample", revision, "renew", under="app/..")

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

    def test_other_snapshots_leave_results_unchanged(self):
        revision = self.first["revision"]
        (self.repo / "a.py").write_text("# " + "renew " * 15 + "invoice\n")
        (self.repo / "b.py").write_text("# renew " + "invoice " * 15 + "\n")
        self.commit()
        visible = build(self.db, "sample", self.repo, "HEAD")["revision"]
        before = query(self.db, "sample", visible, "renew invoice", 1)
        self.assertEqual([row["path"] for row in before], ["a.py"])
        (self.repo / "billing.py").write_text(
            "def renew():\n    # restricted\n    return 9\n"
        )
        self.git("rm", "a.py", "b.py")
        for i in range(12):
            (self.repo / f"restricted_{i}.py").write_text("# " + "renew " * 15 + "\n")
        self.commit()
        other = build(self.db, "restricted", self.repo, "HEAD")
        self.assertEqual(query(self.db, "sample", visible, "renew invoice", 1), before)
        self.assertEqual(query(self.db, "sample", revision, "restricted"), [])
        self.assertNotIn(
            "restricted",
            read_source(self.db, "sample", revision, "billing.py")["source"],
        )
        with self.assertRaises(ValueError):
            read_source(self.db, "sample", other["revision"], "billing.py")

    def test_snapshot_replacement_rolls_back_both_index_and_paths(self):
        revision = self.first["revision"]
        before = query(self.db, "sample", revision, "renew")
        self.db.execute("""CREATE TRIGGER break_rebuild BEFORE INSERT ON files
            WHEN NEW.path = 'legacy.py' BEGIN SELECT RAISE(ABORT, 'interrupted rebuild'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted rebuild"):
            build(self.db, "sample", self.repo, revision)
        self.assertEqual(query(self.db, "sample", revision, "renew"), before)

    def test_legacy_database_reads_exact_snapshot(self):
        revision = self.first["revision"]
        before = query(self.db, "sample", revision, "renew")
        table = search_table("sample", revision)
        self.db.execute(
            "CREATE VIRTUAL TABLE search USING fts5(repo UNINDEXED, rev UNINDEXED, path, symbols, source)"
        )
        self.db.execute(
            f"INSERT INTO search SELECT 'sample', ?, path, symbols, source FROM {table}",
            (revision,),
        )
        self.db.execute(f"DROP TABLE {table}")
        self.db.commit()
        self.assertEqual(query(self.db, "sample", revision, "renew"), before)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM sqlite_temp_master").fetchone(), (0,)
        )

    def test_delete_only_affects_new_revision(self):
        self.git("rm", "legacy.py")
        self.commit()
        latest = build(self.db, "sample", self.repo, "HEAD")
        self.assertEqual(
            [
                row["path"]
                for row in query(self.db, "sample", latest["revision"], "renew")
            ],
            ["billing.py"],
        )
        self.assertEqual(
            read_source(self.db, "sample", self.first["revision"], "legacy.py")[
                "symbols"
            ][0]["name"],
            "renew",
        )

    def test_snapshot_keeps_the_parser_version_used_during_build(self):
        first_revision = self.first["revision"]
        (self.repo / "readme.txt").write_text("next revision with identical Python")
        self.commit()
        with patch("index.PARSER_VERSION", 3):
            next_build = build(self.db, "sample", self.repo, "HEAD")
        self.assertEqual(next_build["parsed"], 2)
        self.assertEqual(
            query(self.db, "sample", first_revision, "renew")[0]["parser_version"], 2
        )
        self.assertEqual(
            read_source(self.db, "sample", next_build["revision"], "billing.py")[
                "parser_version"
            ],
            3,
        )

    def test_exact_lookup_disambiguates_same_named_methods(self):
        (self.repo / "adapter.py").write_text(
            "class Adapter:\n    def renew(self): pass\nclass Other:\n    def renew(self): pass\n"
        )
        (self.repo / "decoy.py").write_text("# Adapter.renew\n")
        self.commit()
        revision = build(self.db, "sample", self.repo, "HEAD")["revision"]
        hits = definitions(self.db, "sample", revision, "Adapter.renew")
        self.assertEqual(
            [(row["path"], row["symbol"]["line"]) for row in hits], [("adapter.py", 2)]
        )
        self.assertEqual(len(definitions(self.db, "sample", revision, "renew")), 4)


if __name__ == "__main__":
    unittest.main()
