"""Revision-scoped Python symbol and lexical search in a local SQLite database."""

import argparse
import ast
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
    CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(repo UNINDEXED, rev UNINDEXED, path, symbols, source);
    """)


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
    with db:
        db.execute("DELETE FROM files WHERE repo=? AND rev=?", (repo_id, rev))
        db.execute("DELETE FROM search WHERE repo=? AND rev=?", (repo_id, rev))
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
                "INSERT INTO search VALUES (?,?,?,?,?)",
                (
                    repo_id,
                    rev,
                    path,
                    " ".join(s["name"] for s in json.loads(symbols)),
                    source,
                ),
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
    db: sqlite3.Connection, repo_id: str, rev: str, term: str, limit: int = 10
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
    rows = db.execute(
        """SELECT s.path, f.oid, b.symbols, b.error, snippet(search,4,'[',']','...',12)
        FROM search s JOIN files f ON s.repo=f.repo AND s.rev=f.rev AND s.path=f.path
        JOIN blobs b ON f.oid=b.oid WHERE search MATCH ? AND s.repo=? AND s.rev=?
        ORDER BY bm25(search,0,0,1,4,1), s.path LIMIT ?""",
        (expression, repo_id, rev, limit),
    ).fetchall()
    return [
        {
            "repo": repo_id,
            "revision": rev,
            "path": path,
            "blob": oid,
            "symbols": [
                s
                for s in json.loads(symbols)
                if s["name"].lower() in {w.lower() for w in words}
            ],
            "parse_error": error,
            "snippet": snippet,
        }
        for path, oid, symbols, error, snippet in rows
    ]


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
    a = p.parse_args()
    with sqlite3.connect(a.db) as db:
        setup(db)
        result = (
            build(db, a.repo_id, a.repo, a.ref)
            if a.command == "build"
            else query(db, a.repo_id, a.revision, a.term)
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
