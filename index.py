"""Revision-scoped Python symbol and lexical search in a local SQLite database."""

import argparse
import ast
import hashlib
import json
import re
import sqlite3
import subprocess
from pathlib import Path


def git(repo: str, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def commit(repo: str, ref: str) -> str:
    return (
        git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        .decode()
        .strip()
    )


def setup(db: sqlite3.Connection) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS snapshots (repo TEXT, rev TEXT, PRIMARY KEY(repo, rev));
    CREATE TABLE IF NOT EXISTS blobs (oid TEXT PRIMARY KEY, source TEXT, symbols TEXT, error TEXT);
    CREATE TABLE IF NOT EXISTS files (repo TEXT, rev TEXT, path TEXT, oid TEXT, PRIMARY KEY(repo,rev,path));
    """)


def search_table(repo_id: str, rev: str) -> str:
    key = json.dumps([repo_id, rev], separators=(",", ":")).encode()
    return "snapshot_search_" + hashlib.sha256(key).hexdigest()


def parse(source: str) -> tuple[list[dict], str | None]:
    try:
        tree = ast.parse(source)
        return [
            {"name": n.name, "line": n.lineno, "kind": type(n).__name__}
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ], None
    except SyntaxError as exc:
        return [], f"syntax error at line {exc.lineno}"


def build(db: sqlite3.Connection, repo_id: str, repo: str, ref: str) -> dict:
    setup(db)
    rev = commit(repo, ref)
    entries = []
    for item in git(repo, "ls-tree", "-rz", rev).split(b"\0"):
        if not item:
            continue
        meta, raw_path = item.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if kind == "blob" and mode in {"100644", "100755"} and path.endswith(".py"):
            entries.append((path, oid))
    reused = parsed = 0
    table = search_table(repo_id, rev)
    with db:
        db.execute("DELETE FROM files WHERE repo=? AND rev=?", (repo_id, rev))
        db.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING fts5(path, symbols, source)"
        )
        db.execute(f"DELETE FROM {table}")
        for path, oid in entries:
            row = db.execute(
                "SELECT source,symbols,error FROM blobs WHERE oid=?", (oid,)
            ).fetchone()
            if row is None:
                raw = git(repo, "cat-file", "blob", oid)
                try:
                    source = raw.decode("utf-8")
                    symbols, error = parse(source)
                except UnicodeError:
                    source, symbols, error = "", [], "non-UTF-8 Python source"
                row = (source, json.dumps(symbols), error)
                db.execute("INSERT INTO blobs VALUES (?,?,?,?)", (oid, *row))
                parsed += 1
            else:
                reused += 1
            source, symbols, error = row
            db.execute("INSERT INTO files VALUES (?,?,?,?)", (repo_id, rev, path, oid))
            db.execute(
                f"INSERT INTO {table} VALUES (?,?,?)",
                (path, " ".join(s["name"] for s in json.loads(symbols)), source),
            )
        db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?)", (repo_id, rev))
    return {
        "repo": repo_id,
        "revision": rev,
        "files": len(entries),
        "parsed": parsed,
        "reused": reused,
    }


def query(
    db: sqlite3.Connection,
    repo_id: str,
    rev: str,
    term: str,
    limit: int = 10,
    *,
    symbol_boost: bool = True,
) -> list[dict]:
    if not db.execute(
        "SELECT 1 FROM snapshots WHERE repo=? AND rev=?", (repo_id, rev)
    ).fetchone():
        raise ValueError("requested revision not indexed")
    words = re.findall(r"[\w]+", term)
    if not words or not 1 <= limit <= 100:
        raise ValueError("provide a search term and limit from 1 to 100")
    # Quote tokens so user text cannot inject FTS operators.
    expression = " AND ".join(f'"{w}"' for w in words)
    symbol_weight = 4 if symbol_boost else 0
    table = search_table(repo_id, rev)
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if exists:
        rows = _find_matches(db, table, repo_id, rev, expression, symbol_weight, limit)
    else:
        # Older databases share FTS statistics. Reconstruct only the requested snapshot in memory.
        table = "legacy_" + table
        db.execute("SAVEPOINT legacy_search")
        try:
            db.execute(
                f"CREATE VIRTUAL TABLE temp.{table} USING fts5(path, symbols, source)"
            )
            db.execute(
                f"INSERT INTO {table} SELECT path, symbols, source FROM search WHERE repo=? AND rev=?",
                (repo_id, rev),
            )
            rows = _find_matches(
                db, table, repo_id, rev, expression, symbol_weight, limit
            )
        finally:
            db.execute("ROLLBACK TO legacy_search")
            db.execute("RELEASE legacy_search")
    tokens = {word.casefold() for word in words}
    return [
        {
            "repo": repo_id,
            "revision": rev,
            "path": path,
            "blob": oid,
            "symbols": [
                s for s in json.loads(symbols) if s["name"].casefold() in tokens
            ],
            "parse_error": error,
            "snippet": snippet,
        }
        for path, oid, symbols, error, snippet in rows
    ]


def _find_matches(db, table, repo_id, rev, expression, symbol_weight, limit):
    return db.execute(
        f"""SELECT s.path, f.oid, b.symbols, b.error, snippet({table},2,'[',']','...',12)
        FROM {table} s JOIN files f ON f.path=s.path AND f.repo=? AND f.rev=?
        JOIN blobs b ON f.oid=b.oid WHERE {table} MATCH ?
        ORDER BY bm25({table},1,?,1), s.path LIMIT ?""",
        (repo_id, rev, expression, symbol_weight, limit),
    ).fetchall()


def read_source(db: sqlite3.Connection, repo_id: str, rev: str, path: str) -> dict:
    row = db.execute(
        """SELECT f.oid, b.source, b.symbols, b.error FROM files f
        JOIN blobs b ON b.oid=f.oid WHERE f.repo=? AND f.rev=? AND f.path=?""",
        (repo_id, rev, path),
    ).fetchone()
    if row is None:
        raise ValueError("source path not indexed at requested revision")
    oid, source, symbols, error = row
    return {
        "repo": repo_id,
        "revision": rev,
        "path": path,
        "blob": oid,
        "source": source,
        "symbols": json.loads(symbols),
        "parse_error": error,
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("db", type=Path)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("repo_id")
    b.add_argument("repo")
    b.add_argument("ref")
    q = sub.add_parser("search")
    q.add_argument("repo_id")
    q.add_argument("revision")
    q.add_argument("term")
    q.add_argument(
        "--lexical", action="store_true", help="Rank by path and source text"
    )
    q.add_argument("--limit", type=int, default=10)
    source = sub.add_parser("source")
    source.add_argument("repo_id")
    source.add_argument("revision")
    source.add_argument("path")
    a = p.parse_args()
    with sqlite3.connect(a.db) as db:
        setup(db)
        if a.command == "build":
            result = build(db, a.repo_id, a.repo, a.ref)
        elif a.command == "source":
            result = read_source(db, a.repo_id, a.revision, a.path)
        else:
            result = query(
                db, a.repo_id, a.revision, a.term, a.limit, symbol_boost=not a.lexical
            )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
