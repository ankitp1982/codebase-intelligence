"""Revision-scoped Python symbol and lexical search in a local SQLite database."""

import argparse
import ast
import hashlib
import json
import re
import sqlite3
import subprocess
from pathlib import Path, PurePosixPath

PARSER_VERSION = 2
PARSER_JOINS = """
LEFT JOIN snapshot_versions v ON (v.repo,v.rev)=(f.repo,f.rev)
LEFT JOIN parse_cache p ON p.oid=f.oid AND p.version=v.version
"""
SYMBOLS = "CASE WHEN v.version IS NULL THEN b.symbols ELSE p.symbols END"
PARSE_ERROR = "CASE WHEN v.version IS NULL THEN b.error ELSE p.error END"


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
    CREATE TABLE IF NOT EXISTS parse_cache (oid TEXT, version INTEGER, symbols TEXT, error TEXT, PRIMARY KEY(oid,version));
    CREATE TABLE IF NOT EXISTS snapshot_versions (repo TEXT, rev TEXT, version INTEGER, PRIMARY KEY(repo,rev));
    """)


def search_table(repo_id: str, rev: str) -> str:
    key = json.dumps([repo_id, rev], separators=(",", ":")).encode()
    return "snapshot_search_" + hashlib.sha256(key).hexdigest()


def parse(source: str) -> tuple[list[dict], str | None]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [], f"syntax error at line {exc.lineno}"
    symbols = []

    def visit(node: ast.AST, prefix: tuple[str, ...] = ()) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            prefix = (*prefix, node.name)
            symbols.append(
                {
                    "name": node.name,
                    "qualified_name": ".".join(prefix),
                    "line": node.lineno,
                    "kind": type(node).__name__,
                }
            )
        for child in ast.iter_child_nodes(node):
            visit(child, prefix)

    visit(tree)
    return symbols, None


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
            blob = db.execute(
                "SELECT source,error FROM blobs WHERE oid=?", (oid,)
            ).fetchone()
            if blob is None:
                raw = git(repo, "cat-file", "blob", oid)
                try:
                    blob = (raw.decode("utf-8"), None)
                except UnicodeError:
                    blob = ("", "non-UTF-8 Python source")
                db.execute(
                    "INSERT INTO blobs VALUES (?,?,?,?)", (oid, blob[0], "[]", blob[1])
                )
            source, decode_error = blob
            cached = db.execute(
                "SELECT symbols,error FROM parse_cache WHERE oid=? AND version=?",
                (oid, PARSER_VERSION),
            ).fetchone()
            if cached is None:
                if decode_error == "non-UTF-8 Python source":
                    symbols, error = [], decode_error
                else:
                    symbols, error = parse(source)
                cached = json.dumps(symbols), error
                db.execute(
                    "INSERT INTO parse_cache VALUES (?,?,?,?)",
                    (oid, PARSER_VERSION, *cached),
                )
                parsed += 1
            else:
                reused += 1
            db.execute("INSERT INTO files VALUES (?,?,?,?)", (repo_id, rev, path, oid))
            db.execute(
                f"INSERT INTO {table} VALUES (?,?,?)",
                (path, " ".join(s["name"] for s in json.loads(cached[0])), source),
            )
        db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?)", (repo_id, rev))
        db.execute(
            "INSERT OR REPLACE INTO snapshot_versions VALUES (?,?,?)",
            (repo_id, rev, PARSER_VERSION),
        )
    return {
        "repo": repo_id,
        "revision": rev,
        "files": len(entries),
        "parsed": parsed,
        "reused": reused,
        "parser_version": PARSER_VERSION,
    }


def query(
    db: sqlite3.Connection,
    repo_id: str,
    rev: str,
    term: str,
    limit: int = 10,
    *,
    symbol_boost: bool = True,
    under: str = "",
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
    path = PurePosixPath(under)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("provide a repository-relative directory")
    prefix = path.as_posix() + "/" if path.parts else ""
    exact = words[0] if symbol_boost and len(words) == 1 else None
    symbol_weight = 4 if symbol_boost else 0
    table = search_table(repo_id, rev)
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if exists:
        rows = _find_matches(
            db, table, repo_id, rev, expression, prefix, exact, symbol_weight, limit
        )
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
                db, table, repo_id, rev, expression, prefix, exact, symbol_weight, limit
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
            "parser_version": parser_version,
        }
        for path, oid, symbols, error, snippet, parser_version in rows
    ]


def _find_matches(db, table, repo_id, rev, expression, prefix, exact, symbol_weight, limit):
    symbols, error, joins, version = _parser_fields(db)
    return db.execute(
        f"""SELECT s.path, f.oid, {symbols}, {error}, snippet({table},2,'[',']','...',12), {version}
        FROM {table} s JOIN files f ON f.path=s.path AND f.repo=? AND f.rev=?
        JOIN blobs b ON f.oid=b.oid {joins}
        WHERE {table} MATCH ? AND substr(f.path,1,length(?))=?
        ORDER BY EXISTS (
          SELECT 1 FROM json_each({symbols}) declaration
          WHERE json_extract(declaration.value,'$.name') = ? COLLATE NOCASE
        ) DESC, bm25({table},1,?,1), s.path LIMIT ?""",
        (repo_id, rev, expression, prefix, prefix, exact, symbol_weight, limit),
    ).fetchall()


def _parser_fields(db):
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='snapshot_versions'"
    ).fetchone():
        return SYMBOLS, PARSE_ERROR, PARSER_JOINS, "v.version"
    return "b.symbols", "b.error", "", "NULL"


def read_source(db: sqlite3.Connection, repo_id: str, rev: str, path: str) -> dict:
    symbols, error, joins, version = _parser_fields(db)
    row = db.execute(
        f"""SELECT f.oid, b.source, {symbols}, {error}, {version} FROM files f
        JOIN blobs b ON b.oid=f.oid {joins} WHERE f.repo=? AND f.rev=? AND f.path=?""",
        (repo_id, rev, path),
    ).fetchone()
    if row is None:
        raise ValueError("source path not indexed at requested revision")
    oid, source, raw_symbols, parse_error, parser_version = row
    return {
        "repo": repo_id,
        "revision": rev,
        "path": path,
        "blob": oid,
        "source": source,
        "symbols": json.loads(raw_symbols),
        "parse_error": parse_error,
        "parser_version": parser_version,
    }


def definitions(
    db: sqlite3.Connection, repo_id: str, rev: str, name: str
) -> list[dict]:
    if not db.execute(
        "SELECT 1 FROM snapshots WHERE repo=? AND rev=?", (repo_id, rev)
    ).fetchone():
        raise ValueError("requested revision not indexed")
    symbols, _, joins, version = _parser_fields(db)
    rows = db.execute(
        f"""SELECT f.path, f.oid, item.value, {version} FROM files f
        JOIN blobs b ON b.oid=f.oid {joins} JOIN json_each({symbols}) item
        WHERE f.repo=? AND f.rev=? AND (
            json_extract(item.value, '$.name')=? OR json_extract(item.value, '$.qualified_name')=?
        ) ORDER BY f.path, json_extract(item.value, '$.line')""",
        (repo_id, rev, name, name),
    ).fetchall()
    return [
        {
            "repo": repo_id,
            "revision": rev,
            "path": path,
            "blob": oid,
            "symbol": json.loads(symbol),
            "parser_version": parser_version,
        }
        for path, oid, symbol, parser_version in rows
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
    q.add_argument(
        "--lexical", action="store_true", help="Rank by path and source text"
    )
    q.add_argument("--limit", type=int, default=10)
    q.add_argument("--under", default="", help="Restrict matches to a Git directory")
    source = sub.add_parser("source")
    source.add_argument("repo_id")
    source.add_argument("revision")
    source.add_argument("path")
    definition = sub.add_parser("definition")
    definition.add_argument("repo_id")
    definition.add_argument("revision")
    definition.add_argument("name")
    a = p.parse_args()
    with sqlite3.connect(a.db) as db:
        setup(db)
        if a.command == "build":
            result = build(db, a.repo_id, a.repo, a.ref)
        elif a.command == "source":
            result = read_source(db, a.repo_id, a.revision, a.path)
        elif a.command == "definition":
            result = definitions(db, a.repo_id, a.revision, a.name)
        else:
            result = query(
                db, a.repo_id, a.revision, a.term, a.limit,
                symbol_boost=not a.lexical, under=a.under,
            )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
