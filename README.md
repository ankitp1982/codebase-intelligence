# Codebase intelligence

A local, revision-scoped Python source index. SQLite FTS5 ranks lexical matches with a symbol-name boost; AST records retain definition lines. Blob IDs let unchanged or renamed sources reuse parsed content across commits. Each result identifies repository, commit, path and blob.

Requires Python 3.10 or later.

```sh
python3 run_experiment.py
python3 -m unittest -v
python3 index.py index.sqlite build example /path/to/repo HEAD
python3 index.py index.sqlite search example COMMIT_FROM_BUILD renew
```

Use a separate local database for each trust boundary. The index stores source text, including historic commits; do not publish it or index sensitive repositories without authorization. Search requires the exact indexed revision, not an implicit latest. This version indexes committed UTF-8 Python files only; it does not resolve call graphs, access permissions, runtime edges or embeddings. FTS ranking is a lexical baseline, not a measure of semantic correctness.

## Inspect reuse

Run `python3 run_experiment.py`. It creates a committed repository with two definitions sharing the name renew, renames one file without changing its content, then edits the other file. The output reports the number of parsed versus reused blobs at each revision and the matching paths after the edit. The initial index is not overwritten, so the old revision remains inspectable.

The database deliberately keeps a snapshot table instead of using the current filesystem as the source of truth. It indexes individual source files; it does not infer which similarly named function is invoked at a call site. The FTS corpus includes previous snapshots, which can influence relative ranking. Exact revision filtering is mandatory, but scores across separate index databases are not comparable. For a production context service, partition storage by authorization boundary, maintain a retention policy and measure the retrieval quality on independent tasks.
