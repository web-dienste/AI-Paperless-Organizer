"""Merge service for consolidating entities in Paperless."""

import logging
from typing import List, Dict
from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.database import get_db
from app.models import MergeHistory, MergeHistoryItem, CleanupStatistics
from app.services.paperless_client import PaperlessClient, get_paperless_client
from app.services.cache import get_cache
from app.services.ui_lang import ui_text

logger = logging.getLogger(__name__)

# So viele Dokumentnummern nennt die Meldung je Eintrag höchstens; die Antwort enthält alle.
MAX_IDS_IN_MESSAGE = 20


def _abort_result(reason: str) -> Dict:
    """Antwort für einen Abbruch, bevor in Paperless etwas geändert wurde."""
    texts = {
        "no_sources": (
            "Es wurden keine Einträge zum Zusammenführen ausgewählt.",
            "No entries were selected for merging.",
        ),
        "list": (
            "Paperless hat die aktuelle Liste nicht geliefert. Es wurde nichts geändert.",
            "Paperless did not return the current list. Nothing was changed.",
        ),
        "target": (
            "Den Ziel-Eintrag gibt es in Paperless nicht mehr. Es wurde nichts geändert. "
            "Bitte die Liste aktualisieren und die Analyse neu starten.",
            "The target entry no longer exists in Paperless. Nothing was changed. "
            "Please refresh the list and run the analysis again.",
        ),
    }
    de, en = texts[reason]
    return {"success": False, "error": ui_text(de, en)}


def _merge_result(merge_items: List[Dict], skipped_ids: List[int], history_id) -> Dict:
    """Antwort für die Oberfläche: was zusammengeführt wurde und was nicht."""
    merged = [i for i in merge_items if i["deleted"]]
    failed = [i for i in merge_items if not i["deleted"]]
    documents_affected = sum(len(i["document_ids"]) for i in merge_items)
    result = {
        "success": not failed,
        "merged_count": len(merged),
        "documents_affected": documents_affected,
        "history_id": history_id,
        "failed_sources": [
            {
                "id": i["source_id"],
                "name": i["source_name"],
                "reason": i["reason"],
                "failed_document_ids": i["failed_document_ids"],
            }
            for i in failed
        ],
        "skipped_source_ids": skipped_ids,
    }
    if failed:
        lines = [ui_text(
            f"Zusammengeführt: {len(merged)} von {len(merge_items)} Einträgen. Umgehängte Dokumente: {documents_affected}.",
            f"Merged: {len(merged)} of {len(merge_items)} entries. Documents moved: {documents_affected}.",
        )]
        for i in failed:
            name = i["source_name"]
            if i["reason"] == "documents":
                ids = i["failed_document_ids"]
                shown = ", ".join(str(d) for d in ids[:MAX_IDS_IN_MESSAGE])
                more = len(ids) - MAX_IDS_IN_MESSAGE
                if more > 0:
                    shown += ui_text(f" und {more} weitere", f" and {more} more")
                lines.append(ui_text(
                    f"„{name}“ bleibt bestehen. Nicht umgehängte Dokumente: {len(ids)} (Nr. {shown}).",
                    f"“{name}” was kept. Documents not moved: {len(ids)} (no. {shown}).",
                ))
            elif i["reason"] == "delete":
                lines.append(ui_text(
                    f"„{name}“: Alle Dokumente sind umgehängt, aber der Eintrag ließ sich nicht löschen.",
                    f"“{name}”: all documents were moved, but the entry could not be deleted.",
                ))
            else:
                lines.append(ui_text(
                    f"„{name}“ bleibt bestehen: Paperless hat die Dokumente dieses Eintrags nicht geliefert.",
                    f"“{name}” was kept: Paperless did not return the documents of this entry.",
                ))
        lines.append(ui_text(
            "Nicht zusammengeführte Einträge bleiben in Paperless bestehen. Du kannst es erneut versuchen; "
            "bereits erledigte Einträge werden übersprungen.",
            "Entries that were not merged remain in Paperless. You can try again; "
            "entries that are already done will be skipped.",
        ))
        result["error"] = "\n".join(lines)
    return result


class MergeService:
    """Service for merging similar entities in Paperless."""
    
    def __init__(self, paperless_client: PaperlessClient, db: AsyncSession):
        self.paperless = paperless_client
        self.db = db
    
    async def _merge_source(self, kind, source_id, source_name, load_documents, build_update, delete_source) -> Dict:
        """Hängt die Dokumente einer Quelle um. Gelöscht wird die Quelle nur, wenn danach kein Dokument mehr an ihr hängt."""
        item = {
            "source_id": source_id,
            "source_name": source_name,
            "document_ids": [],         # tatsächlich umgehängt
            "failed_document_ids": [],  # hängen noch an der Quelle
            "deleted": False,
            "reason": None,             # "read", "documents" oder "delete", wenn die Quelle bestehen bleibt
        }

        try:
            documents = await load_documents(source_id)
        except Exception as e:
            logger.error(f"Merge {kind}: loading documents of source {source_id} failed, source kept: {e}")
            item["reason"] = "read"
            return item

        for doc in documents:
            doc_id = doc["id"]
            try:
                await self.paperless.update_document(doc_id, build_update(doc, source_id))
                item["document_ids"].append(doc_id)
            except Exception as e:
                item["failed_document_ids"].append(doc_id)
                logger.error(f"Merge {kind}: updating document {doc_id} failed: {e}")

        if item["failed_document_ids"]:
            item["reason"] = "documents"
            logger.error(f"Merge {kind}: source {source_id} kept, {len(item['failed_document_ids'])} documents not moved")
            return item

        # Gegenprobe vor dem Löschen: Paperless nimmt beim Löschen allen noch verbundenen Dokumenten die Zuordnung.
        try:
            remaining = await load_documents(source_id)
        except Exception as e:
            logger.error(f"Merge {kind}: re-check of source {source_id} failed, source kept: {e}")
            item["reason"] = "read"
            return item
        if remaining:
            remaining_ids = [d["id"] for d in remaining]
            item["failed_document_ids"] = remaining_ids
            item["document_ids"] = [d for d in item["document_ids"] if d not in remaining_ids]
            item["reason"] = "documents"
            logger.error(f"Merge {kind}: source {source_id} kept, {len(remaining_ids)} documents still attached")
            return item

        try:
            await delete_source(source_id)
            item["deleted"] = True
        except Exception as e:
            logger.error(f"Merge {kind}: deleting source {source_id} failed: {e}")
            item["reason"] = "delete"
        return item
    
    async def merge_correspondents(
        self, 
        target_id: int, 
        target_name: str, 
        source_ids: List[int]
    ) -> Dict:
        """Merge multiple correspondents into one target."""
        if not source_ids:
            return _abort_result("no_sources")

        # Remove target_id from source_ids if present
        source_ids = [sid for sid in source_ids if sid != target_id]

        if not source_ids:
            return _abort_result("no_sources")

        # Frische Liste aus Paperless: Gibt es das Ziel noch? Ohne Ziel würde jedes Umhängen scheitern.
        try:
            correspondents = await self.paperless.get_correspondents(use_cache=False)
        except Exception as e:
            logger.error(f"Merge correspondents: loading the current list failed, nothing changed: {e}")
            return _abort_result("list")
        names = {c["id"]: c["name"] for c in correspondents}
        if target_id not in names:
            logger.error(f"Merge correspondents: target {target_id} no longer exists, nothing changed")
            return _abort_result("target")

        merge_items = []
        skipped_ids = []

        for source_id in source_ids:
            if source_id not in names:
                # Quelle gibt es nicht mehr (z. B. bei einem früheren Versuch schon erledigt)
                skipped_ids.append(source_id)
                continue
            merge_items.append(await self._merge_source(
                "correspondents", source_id, names[source_id],
                self.paperless.get_documents_by_correspondent,
                lambda doc, source_id: {"correspondent": target_id},
                self.paperless.delete_correspondent,
            ))

        merged_items = [i for i in merge_items if i["deleted"]]
        changed_items = [i for i in merge_items if i["deleted"] or i["document_ids"]]
        documents_affected = sum(len(i["document_ids"]) for i in merge_items)

        if not changed_items:
            # In Paperless wurde nichts geändert: kein Verlaufseintrag, keine Statistik
            return _merge_result(merge_items, skipped_ids, None)
        
        # Record merge history
        history = MergeHistory(
            entity_type="correspondents",
            target_id=target_id,
            target_name=target_name,
            merged_count=len(merged_items),
            documents_affected=documents_affected,
            status="completed" if len(merged_items) == len(merge_items) else "partial"
        )
        self.db.add(history)
        await self.db.flush()
        
        for item in changed_items:
            history_item = MergeHistoryItem(
                merge_history_id=history.id,
                source_id=item["source_id"],
                source_name=item["source_name"],
                document_ids=item["document_ids"]
            )
            self.db.add(history_item)
        
        # Record statistics
        stat = CleanupStatistics(
            entity_type="correspondents",
            operation="merged",
            items_affected=len(merged_items),
            documents_affected=documents_affected,
            details={
                "target_name": target_name,
                "merged_names": [i["source_name"] for i in merged_items],
                "failed_names": [i["source_name"] for i in merge_items if not i["deleted"]],
            }
        )
        self.db.add(stat)
        
        await self.db.commit()
        
        # Clear all caches to ensure fresh data
        cache = get_cache()
        await cache.invalidate_paperless()
        
        return _merge_result(merge_items, skipped_ids, history.id)
    
    async def merge_tags(
        self, 
        target_id: int, 
        target_name: str, 
        source_ids: List[int]
    ) -> Dict:
        """Merge multiple tags into one target."""
        if not source_ids:
            return _abort_result("no_sources")

        source_ids = [sid for sid in source_ids if sid != target_id]

        if not source_ids:
            return _abort_result("no_sources")

        # Frische Liste aus Paperless: Gibt es das Ziel noch? Ohne Ziel würde jedes Umhängen scheitern.
        try:
            tags = await self.paperless.get_tags(use_cache=False)
        except Exception as e:
            logger.error(f"Merge tags: loading the current list failed, nothing changed: {e}")
            return _abort_result("list")
        names = {t["id"]: t["name"] for t in tags}
        if target_id not in names:
            logger.error(f"Merge tags: target {target_id} no longer exists, nothing changed")
            return _abort_result("target")

        merge_items = []
        skipped_ids = []

        def build_update(doc, source_id):
            # Add target tag if not present, remove source tag
            new_tags = [t for t in doc.get("tags", []) if t != source_id]
            if target_id not in new_tags:
                new_tags.append(target_id)
            return {"tags": new_tags}

        for source_id in source_ids:
            if source_id not in names:
                # Quelle gibt es nicht mehr (z. B. bei einem früheren Versuch schon erledigt)
                skipped_ids.append(source_id)
                continue
            merge_items.append(await self._merge_source(
                "tags", source_id, names[source_id],
                self.paperless.get_documents_by_tag,
                build_update,
                self.paperless.delete_tag,
            ))

        merged_items = [i for i in merge_items if i["deleted"]]
        changed_items = [i for i in merge_items if i["deleted"] or i["document_ids"]]
        documents_affected = sum(len(i["document_ids"]) for i in merge_items)

        if not changed_items:
            # In Paperless wurde nichts geändert: kein Verlaufseintrag, keine Statistik
            return _merge_result(merge_items, skipped_ids, None)
        
        # Record merge history
        history = MergeHistory(
            entity_type="tags",
            target_id=target_id,
            target_name=target_name,
            merged_count=len(merged_items),
            documents_affected=documents_affected,
            status="completed" if len(merged_items) == len(merge_items) else "partial"
        )
        self.db.add(history)
        await self.db.flush()
        
        for item in changed_items:
            history_item = MergeHistoryItem(
                merge_history_id=history.id,
                source_id=item["source_id"],
                source_name=item["source_name"],
                document_ids=item["document_ids"]
            )
            self.db.add(history_item)
        
        # Record statistics
        stat = CleanupStatistics(
            entity_type="tags",
            operation="merged",
            items_affected=len(merged_items),
            documents_affected=documents_affected,
            details={
                "target_name": target_name,
                "merged_names": [i["source_name"] for i in merged_items],
                "failed_names": [i["source_name"] for i in merge_items if not i["deleted"]],
            }
        )
        self.db.add(stat)
        
        await self.db.commit()
        
        # Clear all caches to ensure fresh data
        cache = get_cache()
        await cache.invalidate_paperless()
        
        return _merge_result(merge_items, skipped_ids, history.id)
    
    async def merge_document_types(
        self, 
        target_id: int, 
        target_name: str, 
        source_ids: List[int]
    ) -> Dict:
        """Merge multiple document types into one target."""
        if not source_ids:
            return _abort_result("no_sources")

        source_ids = [sid for sid in source_ids if sid != target_id]

        if not source_ids:
            return _abort_result("no_sources")

        # Frische Liste aus Paperless: Gibt es das Ziel noch? Ohne Ziel würde jedes Umhängen scheitern.
        try:
            doc_types = await self.paperless.get_document_types(use_cache=False)
        except Exception as e:
            logger.error(f"Merge document_types: loading the current list failed, nothing changed: {e}")
            return _abort_result("list")
        names = {dt["id"]: dt["name"] for dt in doc_types}
        if target_id not in names:
            logger.error(f"Merge document_types: target {target_id} no longer exists, nothing changed")
            return _abort_result("target")

        merge_items = []
        skipped_ids = []

        for source_id in source_ids:
            if source_id not in names:
                # Quelle gibt es nicht mehr (z. B. bei einem früheren Versuch schon erledigt)
                skipped_ids.append(source_id)
                continue
            merge_items.append(await self._merge_source(
                "document_types", source_id, names[source_id],
                self.paperless.get_documents_by_document_type,
                lambda doc, source_id: {"document_type": target_id},
                self.paperless.delete_document_type,
            ))

        merged_items = [i for i in merge_items if i["deleted"]]
        changed_items = [i for i in merge_items if i["deleted"] or i["document_ids"]]
        documents_affected = sum(len(i["document_ids"]) for i in merge_items)

        if not changed_items:
            # In Paperless wurde nichts geändert: kein Verlaufseintrag, keine Statistik
            return _merge_result(merge_items, skipped_ids, None)
        
        # Record merge history
        history = MergeHistory(
            entity_type="document_types",
            target_id=target_id,
            target_name=target_name,
            merged_count=len(merged_items),
            documents_affected=documents_affected,
            status="completed" if len(merged_items) == len(merge_items) else "partial"
        )
        self.db.add(history)
        await self.db.flush()
        
        for item in changed_items:
            history_item = MergeHistoryItem(
                merge_history_id=history.id,
                source_id=item["source_id"],
                source_name=item["source_name"],
                document_ids=item["document_ids"]
            )
            self.db.add(history_item)
        
        # Record statistics
        stat = CleanupStatistics(
            entity_type="document_types",
            operation="merged",
            items_affected=len(merged_items),
            documents_affected=documents_affected,
            details={
                "target_name": target_name,
                "merged_names": [i["source_name"] for i in merged_items],
                "failed_names": [i["source_name"] for i in merge_items if not i["deleted"]],
            }
        )
        self.db.add(stat)
        
        await self.db.commit()
        
        # Clear all caches to ensure fresh data
        cache = get_cache()
        await cache.invalidate_paperless()
        
        return _merge_result(merge_items, skipped_ids, history.id)
    
    async def get_history(self, entity_type: str = None) -> List[Dict]:
        """Get merge history, optionally filtered by entity type."""
        query = select(MergeHistory).order_by(MergeHistory.created_at.desc())
        
        if entity_type:
            query = query.where(MergeHistory.entity_type == entity_type)
        
        result = await self.db.execute(query)
        histories = result.scalars().all()
        
        return [
            {
                "id": h.id,
                "entity_type": h.entity_type,
                "target_id": h.target_id,
                "target_name": h.target_name,
                "merged_count": h.merged_count,
                "documents_affected": h.documents_affected,
                "status": h.status,
                "created_at": h.created_at.isoformat() if h.created_at else None
            }
            for h in histories
        ]


async def get_merge_service(
    paperless: PaperlessClient = Depends(get_paperless_client),
    db: AsyncSession = Depends(get_db)
) -> MergeService:
    """Dependency to get merge service."""
    return MergeService(paperless, db)

