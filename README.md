# Codebase intelligence

A local, revision-scoped Python source index. SQLite FTS5 ranks lexical matches. Exact single-name definitions come first, with AST records retaining definition lines. Blob IDs let unchanged or renamed sources reuse parsed content across commits. Each result identifies repository, commit, path and blob.

```sh
python -m unittest -v
python index.py index.sqlite build example /path/to/repo HEAD
python index.py index.sqlite search example COMMIT_FROM_BUILD renew --under services
python index.py index.sqlite definition example COMMIT_FROM_BUILD Adapter.renew
python index.py index.sqlite source example COMMIT_FROM_BUILD billing.py
```

Use a separate local database for each trust boundary. The database stores historic source text. Search takes an exact revision. Use `--under` to limit a search to a directory, for example when references in tests outrank application files. Each revision has its own search corpus, so new snapshots leave earlier rankings stable. The exact definition command reports the enclosing class or function where available. Source lookup returns committed UTF-8 text and its blob ID.

## Inspect reuse

Run `python run_experiment.py` to measure blob reuse across a rename and compare path and source ranking with symbol-weighted ranking at the same result limit. The fixture reports recall at two results, warm query time, and database size.

The parser version and searchable rows are committed together. A rebuild can publish a newer parser version without replacing the stored results for other commits. The database retains snapshots until the operator replaces it. Build a new database with the revisions you want to keep when reducing disk usage or retaining a narrower set of source history.
