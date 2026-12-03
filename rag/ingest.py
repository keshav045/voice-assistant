"""Document Ingestion Pipeline (PDF, Markdown, Text)."""

import os
from typing import List, Optional
from rag.store import replace_doc_chunks_for_file


def chunk_text(text: str, chunk_size: int = 500, overlap: int = 100) -> List[str]:
    """Split text into overlapping chunks safely (guards against overlap >= chunk_size)."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer.")
    safe_overlap = max(0, min(overlap, chunk_size - 1))
    step = chunk_size - safe_overlap

    words = text.split()
    chunks = []
    i = 0
    while i < len(words):
        chunk = " ".join(words[i : i + chunk_size])
        if chunk.strip():
            chunks.append(chunk.strip())
        i += step
    return chunks


def ingest_file(file_path: str, user_id: Optional[str] = None) -> int:
    """Ingest a text, Markdown, or PDF file into the vector store (replaces prior chunks for same file)."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")

    filename = os.path.basename(file_path)
    text = ""

    if os.fspath(file_path).lower().endswith(".pdf"):
        from pypdf import PdfReader
        text = "\n".join(page.extract_text() or "" for page in PdfReader(file_path).pages)
    else:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()

    chunks = chunk_text(text)
    if not chunks:
        raise ValueError(f"No readable text found in {filename}.")
    return replace_doc_chunks_for_file(filename, chunks, user_id=user_id)


def ingest_directory(dir_path: str, user_id: Optional[str] = None) -> int:
    """Ingest all supported documents in a folder."""
    if not os.path.exists(dir_path):
        return 0

    count = 0
    for root, _, files in os.walk(dir_path):
        for f in files:
            if f.lower().endswith((".txt", ".md", ".pdf")):
                path = os.path.join(root, f)
                try:
                    count += ingest_file(path, user_id=user_id)
                except Exception:
                    continue
    return count

