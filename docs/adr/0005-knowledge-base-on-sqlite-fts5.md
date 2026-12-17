# Knowledge Base on SQLite FTS5 (BM25), not a vector database

The original plan reused ChromaDB with embeddings. We chose SQLite FTS5 with BM25 instead: it ships with Python (no extra service, no embedding model), keeps documents and their review metadata in one file, and SRE text is full of exact strings (error messages, CVE ids, metric names) that lexical search matches well. BEIR (arXiv 2104.08663) found BM25 a robust zero-shot baseline, and Anthropic's Contextual Retrieval write-up reported BM25 added to embeddings cut retrieval failures further, so hybrid search is the upgrade path, taken only when evals show BM25 missing matches.

## Considered Options

- **Chroma with embeddings**: needs an embedding model; its hybrid search is documented only for the hosted product.
- **Obsidian CLI**: requires the desktop app running, so unfit as a headless default; kept as a possible document source.
- **sqlite-vec hybrid (FTS5 + vectors, fused with RRF)**: the likely upgrade; pre-v1 today.
