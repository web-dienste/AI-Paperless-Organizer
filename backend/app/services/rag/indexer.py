import asyncio
import json
import logging
from datetime import datetime
from typing import Optional, Set

import httpx
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session
from app.models.rag import RagConfig, RagIndexingState
from app.services.rag.embedding_service import EmbeddingService, EmbeddingError
from app.services.rag.chunking import ChunkingService
from app.services.rag.search_engine import SearchEngine
from app.services.ui_lang import ui_text

logger = logging.getLogger(__name__)

# All documents get contextual retrieval when enabled – no length cap.
# Previously this was limited to short docs only, but the real value is for
# long documents where the person's name is in a different chunk than key facts
# (e.g. birth date buried in "Tarifierungsmerkmale" of a Versicherungsschein).
_CONTEXTUAL_RETRIEVAL_MAX_CONTENT_LEN = 999_999


class Indexer:
    """Manages document indexing: fetches from Paperless, chunks, embeds, stores."""

    def __init__(self, search_engine: SearchEngine):
        self.search_engine = search_engine
        self._indexing_task: Optional[asyncio.Task] = None

    async def _get_config(self, db: AsyncSession) -> Optional[RagConfig]:
        result = await db.execute(sa_select(RagConfig).where(RagConfig.id == 1))
        return result.scalar_one_or_none()

    async def _get_or_create_state(self, db: AsyncSession) -> RagIndexingState:
        result = await db.execute(sa_select(RagIndexingState).where(RagIndexingState.id == 1))
        state = result.scalar_one_or_none()
        if not state:
            state = RagIndexingState(id=1)
            db.add(state)
            await db.commit()
            await db.refresh(state)
        return state

    async def _get_paperless_client(self):
        from app.models import PaperlessSettings
        from app.services.paperless_client import PaperlessClient
        async with async_session() as db:
            result = await db.execute(sa_select(PaperlessSettings).where(PaperlessSettings.id == 1))
            settings = result.scalar_one_or_none()
            if not settings or not settings.is_configured:
                raise ValueError("Paperless-ngx ist nicht konfiguriert")
            return PaperlessClient(base_url=settings.url, api_token=settings.api_token)

    async def start_indexing(self, force: bool = False):
        if self._indexing_task and not self._indexing_task.done():
            logger.warning("Indexing already in progress")
            return

        async with async_session() as db:
            state = await self._get_or_create_state(db)
            if state.status == "indexing":
                logger.warning("Resetting stale 'indexing' status from previous run")
                state.status = "idle"
                await db.commit()

        self._indexing_task = asyncio.create_task(self._index_all(force))

    async def _index_all(self, force: bool = False):
        async with async_session() as db:
            state = await self._get_or_create_state(db)
            config = await self._get_config(db)

            if not config:
                config = RagConfig(id=1)
                db.add(config)
                await db.commit()
                await db.refresh(config)

            state.status = "indexing"
            state.error_message = ""
            await db.commit()

        try:
            client = await self._get_paperless_client()

            embedding_service = EmbeddingService(
                provider=config.embedding_provider,
                model=config.embedding_model,
                ollama_base_url=config.ollama_base_url,
            )
            provider_name = "OpenAI" if config.embedding_provider == "openai" else "Ollama"

            if force:
                # Ein kompletter Neuaufbau löscht zuerst den vorhandenen Index. Die Einbettung vorher
                # einmal prüfen, damit ein nicht erreichbarer Anbieter keinen leeren Index hinterlässt.
                try:
                    await embedding_service.generate(["test"])
                except EmbeddingError as e:
                    raise RuntimeError(ui_text(
                        f"Indexierung nicht gestartet: Die Einbettung über {provider_name} ist fehlgeschlagen (z. B. nicht erreichbar, belegt oder das Einbettungsmodell „{config.embedding_model}“ fehlt). Der vorhandene Index wurde nicht verändert. Technische Ursache: {e}",
                        f"Indexing not started: embedding via {provider_name} failed (e.g. unreachable, busy or the embedding model “{config.embedding_model}” is missing). The existing index was not changed. Technical cause: {e}",
                    )) from e

            self.search_engine.init_chroma(force=force)

            if force:
                # Sammlung und Schlüsselwort-Datei sind gerade geleert worden: Der Vermerk der
                # indexierten Dokumente muss mit, sonst wird ein abgebrochener Neuaufbau nie fortgesetzt.
                async with async_session() as db:
                    state = await self._get_or_create_state(db)
                    state.indexed_doc_ids = "[]"
                    state.indexed_documents = 0
                    await db.commit()

            already_indexed: Set[int] = set()
            if not force:
                async with async_session() as db:
                    state = await self._get_or_create_state(db)
                    try:
                        already_indexed = set(json.loads(state.indexed_doc_ids or "[]"))
                    except (json.JSONDecodeError, TypeError):
                        already_indexed = set()

            documents = await self._fetch_all_documents(client)
            total = len(documents)

            if not force:
                documents = [d for d in documents if d["id"] not in already_indexed]

            if not documents and not force:
                async with async_session() as db:
                    state = await self._get_or_create_state(db)
                    state.status = "completed"
                    state.total_documents = total
                    await db.commit()
                logger.info("No new documents to index")
                return

            if force:
                already_indexed = set()

            async with async_session() as db:
                state = await self._get_or_create_state(db)
                state.total_documents = total
                state.indexed_documents = len(already_indexed)
                await db.commit()

            # Den gespeicherten Schlüsselwort-Bestand lesen, bevor der erste Stapel angehängt wird.
            # Sonst speichert ein Lauf vor der ersten Chat-Frage nur die neu hinzugekommenen Dokumente.
            if not self.search_engine.load_bm25_index():
                raise RuntimeError(ui_text(
                    "Indexierung nicht gestartet: Der gespeicherte Schlüsselwort-Index konnte nicht gelesen werden und würde sonst überschrieben. „Komplett neu indexieren“ baut ihn neu auf.",
                    "Indexing not started: the stored keyword index could not be read and would otherwise be overwritten. “Fully re-index” rebuilds it.",
                ))

            chunking_service = ChunkingService(
                chunk_size=config.chunk_size,
                chunk_overlap=config.chunk_overlap,
            )

            contextual_enabled = getattr(config, 'contextual_retrieval_enabled', False)

            batch_size = 50
            batch_error: Optional[Exception] = None
            added_any = False
            for i in range(0, len(documents), batch_size):
                batch = documents[i:i + batch_size]
                chunk_count = 0
                try:
                    all_chunks = chunking_service.chunk_documents(batch)
                    chunk_count = len(all_chunks)

                    # Contextual Retrieval (Anthropic approach, opt-in):
                    # For short/sparse documents the LLM prepends a 1-2 sentence context
                    # to each chunk so both BM25 and semantic search find it more easily.
                    # Only applied to documents below the content-length threshold to
                    # keep indexing time reasonable.
                    if contextual_enabled and all_chunks:
                        doc_map = {d["id"]: d for d in batch}
                        # Count chunks per document to skip first chunk (already has metadata header)
                        doc_chunk_counts: dict[int, int] = {}
                        for chunk in all_chunks:
                            doc_id = chunk["metadata"].get("document_id")
                            doc_chunk_counts[doc_id] = doc_chunk_counts.get(doc_id, 0) + 1
                        doc_chunk_seen: dict[int, int] = {}
                        for chunk in all_chunks:
                            doc_id = chunk["metadata"].get("document_id")
                            doc_chunk_seen[doc_id] = doc_chunk_seen.get(doc_id, 0) + 1
                            # Skip first chunk: it already has the metadata header with title/person
                            if doc_chunk_counts.get(doc_id, 1) <= 1:
                                continue  # single-chunk doc, metadata header is enough
                            if doc_chunk_seen[doc_id] == 1:
                                continue  # first chunk of multi-chunk doc, skip
                            doc = doc_map.get(doc_id, {})
                            content_len = len((doc.get("content") or "").strip())
                            if content_len < _CONTEXTUAL_RETRIEVAL_MAX_CONTENT_LEN:
                                ctx = await self._generate_chunk_context(doc, chunk["text"], config)
                                if ctx:
                                    chunk["text"] = ctx + chunk["text"]

                    if all_chunks:
                        texts = [c["text"] for c in all_chunks]
                        embeddings, not_embedded = await embedding_service.generate_for_index(texts)
                        if not_embedded:
                            # Der Dienst arbeitet, lehnt aber einzelne Abschnitte ab. Sie stehen mit einem
                            # Null-Vektor in der Sammlung und sind nur über Schlüsselwörter auffindbar.
                            logger.warning(
                                f"{len(not_embedded)} chunk(s) could not be embedded and are searchable by keyword only; "
                                f"document ids: {list(dict.fromkeys(all_chunks[p]['metadata'].get('document_id') for p in not_embedded))}"
                            )
                        self.search_engine.add_chunks(all_chunks, embeddings, rebuild_bm25=False)
                        # Die Datei im Gleichschritt mit der Datenbank halten: Ein Neustart mitten im
                        # Lauf darf keine Stapel verlieren, die schon als indexiert vermerkt sind.
                        self.search_engine.save_corpus()
                        added_any = True

                    for doc in batch:
                        already_indexed.add(doc["id"])

                except Exception as e:
                    logger.error(f"Error indexing batch {i}-{i+batch_size}: {e}", exc_info=True)
                    # Den Stapel nicht als indexiert vermerken und hier anhalten: Der nächste Lauf
                    # verarbeitet genau diese Dokumente erneut (das Schreiben in die Sammlung
                    # überschreibt gleiche Abschnitte, es entstehen keine Doppelten).
                    batch_error = e
                    break

                async with async_session() as db:
                    state = await self._get_or_create_state(db)
                    state.indexed_documents = len(already_indexed)
                    state.indexed_doc_ids = json.dumps(list(already_indexed))
                    await db.commit()

                progress = min(i + batch_size, len(documents))
                logger.info(f"Indexed {progress}/{len(documents)} documents ({len(already_indexed)} total, batch chunks: {chunk_count})")
                await asyncio.sleep(0.1)

            if batch_error is None or added_any:
                logger.info("Building BM25 index...")
                self.search_engine.finalize_bm25()

            if batch_error is not None:
                done = len(already_indexed)
                if isinstance(batch_error, EmbeddingError):
                    message = ui_text(
                        f"Indexierung angehalten: Die Einbettung über {provider_name} ist fehlgeschlagen (z. B. nicht erreichbar, belegt oder das Einbettungsmodell fehlt). Indexiert: {done} von {total} Dokumenten; die übrigen gelten nicht als indexiert. „Neue Dokumente indexieren“ setzt den Lauf fort. Technische Ursache: {batch_error}",
                        f"Indexing paused: embedding via {provider_name} failed (e.g. unreachable, busy or the embedding model is missing). Indexed: {done} of {total} documents; the rest are not marked as indexed. “Index new documents” resumes the run. Technical cause: {batch_error}",
                    )
                else:
                    message = ui_text(
                        f"Indexierung angehalten: Ein Stapel konnte nicht verarbeitet werden. Indexiert: {done} von {total} Dokumenten; die übrigen gelten nicht als indexiert. „Neue Dokumente indexieren“ setzt den Lauf fort; bleibt der Fehler bestehen (z. B. nach einem Wechsel des Einbettungsmodells), hilft „Komplett neu indexieren“. Technische Ursache: {batch_error}",
                        f"Indexing paused: a batch could not be processed. Indexed: {done} of {total} documents; the rest are not marked as indexed. “Index new documents” resumes the run; if the error persists (e.g. after changing the embedding model), use “Fully re-index”. Technical cause: {batch_error}",
                    )
                async with async_session() as db:
                    state = await self._get_or_create_state(db)
                    state.status = "error"
                    state.total_documents = total
                    state.indexed_documents = done
                    state.indexed_doc_ids = json.dumps(list(already_indexed))
                    state.error_message = message
                    await db.commit()
                logger.error(
                    f"Indexing stopped after a failed batch: {done}/{total} documents indexed; "
                    f"document ids of the failed batch: {[d['id'] for d in batch]}"
                )
                return

            async with async_session() as db:
                state = await self._get_or_create_state(db)
                state.status = "completed"
                state.total_documents = total
                state.indexed_documents = len(already_indexed)
                state.indexed_doc_ids = json.dumps(list(already_indexed))
                state.last_indexed_at = datetime.utcnow()
                state.error_message = ""
                await db.commit()

            logger.info(f"Indexing complete: {len(already_indexed)} documents indexed")

        except Exception as e:
            logger.error(f"Indexing error: {e}", exc_info=True)
            async with async_session() as db:
                state = await self._get_or_create_state(db)
                state.status = "error"
                state.error_message = str(e)
                await db.commit()

    async def _fetch_metadata_maps(self, client) -> tuple[dict, dict, dict, dict]:
        """Fetch lookup maps for tags, correspondents, document types, storage paths."""
        tags_map, corr_map, type_map, path_map = {}, {}, {}, {}
        try:
            r = await client._request("GET", "/tags/", params={"page_size": 10000})
            for t in (r or {}).get("results", []):
                tags_map[t["id"]] = t.get("name", "")
        except Exception as e:
            logger.warning(f"Could not fetch tags: {e}")
        try:
            r = await client._request("GET", "/correspondents/", params={"page_size": 10000})
            for c in (r or {}).get("results", []):
                corr_map[c["id"]] = c.get("name", "")
        except Exception as e:
            logger.warning(f"Could not fetch correspondents: {e}")
        try:
            r = await client._request("GET", "/document_types/", params={"page_size": 10000})
            for t in (r or {}).get("results", []):
                type_map[t["id"]] = t.get("name", "")
        except Exception as e:
            logger.warning(f"Could not fetch document types: {e}")
        try:
            r = await client._request("GET", "/storage_paths/", params={"page_size": 10000})
            for p in (r or {}).get("results", []):
                path_map[p["id"]] = p.get("path", "") or p.get("name", "")
        except Exception as e:
            logger.warning(f"Could not fetch storage paths: {e}")
        logger.info(f"Metadata maps: {len(tags_map)} tags, {len(corr_map)} correspondents, {len(type_map)} types, {len(path_map)} paths")
        return tags_map, corr_map, type_map, path_map

    async def _fetch_all_documents(self, client) -> list:
        tags_map, corr_map, type_map, path_map = await self._fetch_metadata_maps(client)

        documents = []
        page = 1
        max_retries = 3
        while True:
            success = False
            for attempt in range(max_retries):
                try:
                    result = await client._request("GET", "/documents/", params={"page": page, "page_size": 100})
                    if not result or not result.get("results"):
                        return documents
                    for doc in result["results"]:
                        corr_id = doc.get("correspondent")
                        type_id = doc.get("document_type")
                        path_id = doc.get("storage_path")
                        tag_ids = doc.get("tags", [])
                        documents.append({
                            "id": doc["id"],
                            "title": doc.get("title", ""),
                            "content": doc.get("content", ""),
                            "correspondent": corr_id,
                            "correspondent_name": corr_map.get(corr_id, "") if corr_id else "",
                            "document_type": type_id,
                            "document_type_name": type_map.get(type_id, "") if type_id else "",
                            "tags": tag_ids,
                            "tag_names": [tags_map.get(t, "") for t in tag_ids if tags_map.get(t, "")],
                            "storage_path": path_id,
                            "storage_path_name": path_map.get(path_id, "") if path_id else "",
                            "created": doc.get("created", ""),
                            "added": doc.get("added", ""),
                        })
                    success = True
                    if not result.get("next"):
                        logger.info(f"Fetched {len(documents)} documents from Paperless")
                        return documents
                    page += 1
                    break
                except Exception as e:
                    if attempt < max_retries - 1:
                        logger.warning(f"Error fetching page {page} (attempt {attempt + 1}/{max_retries}): {e}")
                        await asyncio.sleep(2 ** attempt)
                    else:
                        logger.error(f"Failed to fetch page {page} after {max_retries} attempts: {e}")

            if not success:
                break

        logger.info(f"Fetched {len(documents)} documents from Paperless (may be incomplete)")
        return documents

    async def get_status(self) -> dict:
        async with async_session() as db:
            state = await self._get_or_create_state(db)
            if state.status == "indexing" and not self.is_indexing:
                state.status = "idle"
                await db.commit()
            return {
                "status": state.status,
                "total_documents": state.total_documents,
                "indexed_documents": state.indexed_documents,
                "last_indexed_at": state.last_indexed_at.isoformat() if state.last_indexed_at else None,
                "error_message": state.error_message,
                "chunks_in_index": self.search_engine.total_chunks,
            }

    @property
    def is_indexing(self) -> bool:
        return self._indexing_task is not None and not self._indexing_task.done()

    async def _generate_chunk_context(
        self, doc: dict, chunk_text: str, config: RagConfig
    ) -> str:
        """Generate a short LLM context header for a chunk (Anthropic Contextual Retrieval).

        Prepends 1-2 sentences explaining what this chunk is about within its document.
        This dramatically improves retrieval for sparse OCR documents where the chunk
        text alone gives too little signal for embedding or BM25.

        Only called for short documents (content < _CONTEXTUAL_RETRIEVAL_MAX_CONTENT_LEN).
        """
        doc_info = (
            f"Dokument: '{doc.get('title', '')}'"
            + (f", Typ: {doc.get('document_type_name', '')}" if doc.get('document_type_name') else "")
            + (f", Korrespondent: {doc.get('correspondent_name', '')}" if doc.get('correspondent_name') else "")
            + (f", Datum: {(doc.get('created') or '')[:10]}" if doc.get('created') else "")
        )
        prompt = (
            f"{doc_info}\n\n"
            f"Textabschnitt:\n{chunk_text[:500]}\n\n"
            "Schreibe 1-2 Sätze Kontext der erklärt:\n"
            "- Zu welchem Dokument/Person dieser Abschnitt gehört\n"
            "- Welche konkreten Fakten er enthält (Namen, Daten, Beträge, Kennzeichen)\n"
            "- Für welche Suchanfragen er relevant ist\n"
            "Nur der Kontext, keine Erklärungen, keine Einleitung wie 'Dieser Abschnitt...'."
        )
        try:
            url = f"{config.ollama_base_url}/api/generate"
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(url, json={
                    "model": config.chat_model,
                    "prompt": prompt,
                    "stream": False,
                    "think": False,
                    "options": {"num_predict": 80, "temperature": 0.1},
                })
                resp.raise_for_status()
                import re as _re
                context = resp.json().get("response", "").strip()
                # Strip thinking tags some models emit even with think=False
                context = _re.sub(r'<think>.*?</think>', '', context, flags=_re.DOTALL).strip()
                if context:
                    return f"[Kontext: {context}]\n\n"
        except Exception as e:
            logger.warning(f"Context generation failed for doc {doc.get('id')}: {e}")
        return ""
