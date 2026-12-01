import hashlib
import json
import time
from pathlib import Path

import httpx

from .config import Settings
from .ingestion import DocumentError, make_chunks, parse_document
from .models import Answer, Query, Source
from .providers import Provider, ProviderError
from .retrieval import retrieve
from .store import Store

ABSTENTION = "I couldn't find enough evidence in the selected documents to answer that."


class RAGService:
    def __init__(self, settings: Settings, provider: Provider | None = None):
        self.settings = settings
        self.store = Store(settings.db_path, settings.max_chunks)
        self.provider = provider or Provider(settings)

    def ingest(self, filename: str, content: bytes) -> dict:
        if len(content) > self.settings.max_upload_bytes:
            raise DocumentError("File exceeds the upload size limit")
        digest = hashlib.sha256(content).hexdigest()
        if self.store.contains(digest):
            return {"document_id": digest, "duplicate": True, "chunks_added": 0}
        pages = self._pages(filename, content)
        document_id, chunks = make_chunks(filename, content, pages, self.settings.chunk_words,
                                          self.settings.chunk_overlap)
        if len(chunks) > self.settings.max_chunks:
            raise DocumentError("This document exceeds the index capacity")
        vectors = self.provider.embed([c.text for c in chunks])
        added = self.store.add(document_id, chunks, vectors, len(content))
        return {"document_id": document_id, "duplicate": not added,
                "chunks_added": len(chunks) if added else 0}

    def _pages(self, filename: str, content: bytes) -> list[tuple[int, str]]:
        if Path(filename).suffix.lower() != ".pdf" or not (self.settings.pdf_parser_url or self.settings.public_origin):
            return parse_document(filename, content, self.settings.max_document_chars)
        url = self.settings.pdf_parser_url
        if not url:
            raise ProviderError("PDF processing is unavailable. Contact the site operator.")
        try:
            with httpx.Client(timeout=25, trust_env=False) as client:
                with client.stream("POST", url.rstrip("/") + "/extract", content=content) as response:
                    if response.status_code == 429:
                        raise ProviderError("PDF parser is busy. Try again shortly.")
                    if response.status_code in {413, 422}:
                        raise DocumentError("Could not extract this PDF. Use an unlocked text PDF within the size limits.")
                    response.raise_for_status()
                    output = bytearray()
                    for block in response.iter_bytes():
                        if len(output) + len(block) > 8_000_000:
                            raise DocumentError("Extracted PDF exceeds the document size limit")
                        output.extend(block)
            pages = json.loads(output)["pages"]
            if (not isinstance(pages, list) or not 1 <= len(pages) <= 200
                    or any(not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int
                           or not 1 <= row[0] <= 200 or not isinstance(row[1], str) for row in pages)):
                raise ProviderError("PDF parser returned an invalid response")
            if sum(len(text) for _, text in pages) > self.settings.max_document_chars:
                raise DocumentError("Extracted text exceeds the document size limit")
            return [(number, text) for number, text in pages]
        except (httpx.HTTPError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise ProviderError("PDF processing is unavailable. Try again later.") from error

    def search(self, query: Query) -> list[Source]:
        rows, vectors = self.store.snapshot(query.document_ids)
        if not rows:
            return []
        query_vector = None
        if query.strategy != "bm25":
            query_vector = self.provider.embed([query.question], query=True)[0]
        hits = retrieve(query.question, rows, vectors, query_vector, query.top_k,
                        query.strategy, self.settings.provider != "demo", self.settings.min_similarity)
        return [Source(source_id=f"S{i}", chunk_id=hit.row["id"],
                       document_id=hit.row["document_id"], filename=hit.row["filename"],
                       page=hit.row["page"], text=hit.row["text"], score=round(hit.score, 6),
                       cosine=round(hit.cosine, 6), bm25=round(hit.bm25, 6))
                for i, hit in enumerate(hits, 1)]

    def ask(self, query: Query) -> Answer:
        start = time.perf_counter()
        sources = self.search(query)
        retrieved = time.perf_counter()
        claims = []
        usage = {}
        reason = None
        if not sources:
            reason = "no_relevant_sources"
        else:
            generated, usage = self.provider.generate(query.question, sources)
            allowed_ids = {source.source_id for source in sources}
            if generated.insufficient_evidence or not generated.claims:
                reason = "model_abstained"
            elif any(not set(claim.source_ids) <= allowed_ids for claim in generated.claims):
                reason = "invalid_citations"
            else:
                claims = generated.claims
        finished = time.perf_counter()
        answer = "\n\n".join(c.text + " " + " ".join(f"[{s}]" for s in c.source_ids) for c in claims)
        return Answer(
            question=query.question, answer=answer or ABSTENTION, claims=claims, sources=sources,
            insufficient_evidence=bool(reason), reason=reason, provider=self.settings.provider,
            model="extractive-preview" if self.settings.provider == "demo" else self.settings.chat_model,
            strategy=query.strategy,
            timings_ms={"retrieval": round((retrieved - start) * 1000, 2),
                        "generation": round((finished - retrieved) * 1000, 2),
                        "total": round((finished - start) * 1000, 2)}, usage=usage,
        )
