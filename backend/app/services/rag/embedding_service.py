import asyncio
import logging
import httpx
from typing import List, Tuple

logger = logging.getLogger(__name__)


EMBEDDING_DIMS = {
    "nomic-embed-text": 768,
    "mxbai-embed-large": 1024,
    "all-minilm": 384,
    # German-optimised models (recommended upgrade)
    "jina/jina-embeddings-v2-base-de": 768,   # ollama pull jina/jina-embeddings-v2-base-de
    "jina-embeddings-v2-base-de": 768,
    "bge-m3": 1024,                            # ollama pull bge-m3
}
DEFAULT_DIM = 768


class EmbeddingError(Exception):
    """Es gibt keine brauchbare Einbettung (Anbieter nicht erreichbar, Fehlerantwort, falsche Anzahl)."""


class EmbeddingService:
    """Generates text embeddings via Ollama or OpenAI."""

    def __init__(
        self,
        provider: str = "ollama",
        model: str = "mxbai-embed-large",
        ollama_base_url: str = "http://localhost:11434",
        openai_api_key: str = "",
    ):
        self.provider = provider
        self.model = model
        self.ollama_base_url = ollama_base_url.rstrip("/")
        self.openai_api_key = openai_api_key
        self.dim = EMBEDDING_DIMS.get(model, DEFAULT_DIM)

    async def generate(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        if self.provider == "openai":
            return await self._openai_embed(texts)
        return await self._ollama_embed(texts)

    # Most Ollama embedding models (mxbai-embed-large, nomic-embed-text) cap at 512 tokens.
    # 512 tokens * ~1.5 chars/token for German OCR text ≈ 768 chars. Use 750 to be safe.
    _MAX_EMBED_CHARS = 750

    # Per-request timeout for a single embed call. 30s is generous for CPU-only embed models.
    # If Ollama is busy swapping models (OCR running), we retry with backoff instead of waiting.
    _EMBED_TIMEOUT = 30.0
    _EMBED_RETRY_SLEEPS = [5, 15, 30]  # seconds between retries when Ollama returns 500

    async def _ollama_embed(self, texts: List[str]) -> List[List[float]]:
        url = f"{self.ollama_base_url}/api/embed"
        all_embeddings: List[List[float]] = []
        batch_size = 50

        async with httpx.AsyncClient(timeout=self._EMBED_TIMEOUT) as client:
            for i in range(0, len(texts), batch_size):
                batch = [t[:self._MAX_EMBED_CHARS] if len(t) > self._MAX_EMBED_CHARS else t
                         for t in texts[i:i + batch_size]]
                max_attempts = len(self._EMBED_RETRY_SLEEPS) + 1
                for attempt in range(max_attempts):
                    try:
                        resp = await client.post(url, json={
                            "model": self.model,
                            "input": batch,
                        })
                        resp.raise_for_status()
                        data = resp.json()
                        embeddings = data.get("embeddings", [])
                        if len(embeddings) != len(batch):
                            # Zählt wie jeder andere Fehlversuch: nie mit Null-Vektoren auffüllen
                            raise ValueError(f"expected {len(batch)} embeddings, got {len(embeddings)}")
                        all_embeddings.extend(embeddings)
                        break
                    except (httpx.HTTPStatusError, httpx.TimeoutException) as e:
                        body = getattr(getattr(e, 'response', None), 'text', '')[:200] if hasattr(e, 'response') else ''
                        if attempt < max_attempts - 1:
                            sleep = self._EMBED_RETRY_SLEEPS[attempt]
                            logger.warning(f"Embedding batch {i} attempt {attempt+1} failed (Ollama busy?), retry in {sleep}s: {e} {body}")
                            await asyncio.sleep(sleep)
                        else:
                            logger.error(f"Embedding batch {i} failed after {max_attempts} attempts: {e} {body}")
                            raise EmbeddingError(
                                f"Ollama embedding failed after {max_attempts} attempts: {type(e).__name__}: {e} {body}".strip()
                            ) from e
                    except Exception as e:
                        if attempt < max_attempts - 1:
                            sleep = self._EMBED_RETRY_SLEEPS[attempt]
                            logger.warning(f"Embedding batch {i} attempt {attempt+1} failed, retry in {sleep}s: {e}")
                            await asyncio.sleep(sleep)
                        else:
                            logger.error(f"Embedding batch {i} failed after {max_attempts} attempts: {e}")
                            raise EmbeddingError(
                                f"Ollama embedding failed after {max_attempts} attempts: {type(e).__name__}: {e}"
                            ) from e

        return all_embeddings

    # Kurzer Probetext: Gelingt seine Einbettung, arbeitet der Dienst grundsätzlich.
    _PROBE_TEXT = "test"

    async def generate_for_index(self, texts: List[str]) -> Tuple[List[List[float]], List[int]]:
        """Wie generate(), aber nur für den Indexlauf: Einzelne Texte, die der Dienst ablehnt,
        halten den Lauf nicht an.

        Gibt (Vektoren, Positionen der Texte mit Ersatzvektor) zurück. Der Ersatz ist ein
        Null-Vektor in der Länge eines echten Vektors. Antwortet der Dienst auch auf den
        Probetext nicht, ist es ein Ausfall und es bleibt bei EmbeddingError."""
        if self.provider == "openai":
            return await self.generate(texts), []
        try:
            vectors = await self.generate(texts)
            if all(vectors):
                return vectors, []
            # Richtige Anzahl, aber ein leerer Eintrag: wie einen abgelehnten Text behandeln.
            first_error = EmbeddingError("Ollama embedding failed: the response contains an empty embedding")
        except EmbeddingError as e:
            first_error = e
        try:
            probe = await self._ollama_probe()
        except EmbeddingError:
            raise first_error
        logger.warning(
            "Embedding request failed but the service answers a probe text, "
            f"retrying part by part and, where needed, text by text: {first_error}"
        )
        zero_vector = [0.0] * len(probe[0])
        embeddings: List[List[float]] = []
        replaced: List[int] = []
        batch_size = 50  # wie in _ollama_embed
        for i in range(0, len(texts), batch_size):
            part = texts[i:i + batch_size]
            try:
                embeddings.extend(await self._ollama_embed_once(part))
                continue
            except EmbeddingError:
                pass
            # Dieser Teil enthält mindestens einen Text, den der Dienst ablehnt: einzeln einbetten.
            for pos, text in enumerate(part, start=i):
                try:
                    embeddings.extend(await self._ollama_embed_once([text]))
                    continue
                except EmbeddingError:
                    pass
                # Die Probe wiederholen. Scheitert sie, ist es ein Ausfall: Ihr EmbeddingError hält
                # den Lauf an. Gelingt sie, den Text sofort noch einmal versuchen. So bekommt ein
                # Text keinen Ersatzvektor, nur weil der Dienst kurz belegt war.
                await self._ollama_probe()
                try:
                    embeddings.extend(await self._ollama_embed_once([text]))
                except EmbeddingError as e:
                    if isinstance(e.__cause__, httpx.TimeoutException):
                        # Keine Antwort auf diesen Text, obwohl die Probe eben gelang: Das belegt nicht,
                        # dass der Dienst genau diesen Text ablehnt (er kann gerade belegt sein).
                        # Wie einen Ausfall behandeln: Der Lauf hält an und lässt sich fortsetzen.
                        raise
                    logger.warning(
                        f"Text {pos} of this request cannot be embedded although the service works, "
                        f"storing a zero vector instead: {e}"
                    )
                    embeddings.append(list(zero_vector))
                    replaced.append(pos)
        return embeddings, replaced

    async def _ollama_probe(self) -> List[List[float]]:
        """Den Probetext einbetten. Scheitert das, nach kurzer Pause genau einmal wiederholen:
        Direkt nach einer Fehlerantwort kann es sein, dass der Dienst kurz nichts annimmt."""
        try:
            return await self._ollama_embed_once([self._PROBE_TEXT])
        except EmbeddingError:
            await asyncio.sleep(self._EMBED_RETRY_SLEEPS[0])
            return await self._ollama_embed_once([self._PROBE_TEXT])

    async def _ollama_embed_once(self, texts: List[str]) -> List[List[float]]:
        """Ein einzelner Aufruf ohne Wiederholung und ohne Log; jeder Fehler wird zu EmbeddingError."""
        batch = [t[:self._MAX_EMBED_CHARS] for t in texts]
        try:
            async with httpx.AsyncClient(timeout=self._EMBED_TIMEOUT) as client:
                resp = await client.post(f"{self.ollama_base_url}/api/embed", json={
                    "model": self.model,
                    "input": batch,
                })
                resp.raise_for_status()
                embeddings = resp.json().get("embeddings", [])
                if len(embeddings) != len(batch) or not all(embeddings):
                    raise ValueError(f"expected {len(batch)} non-empty embeddings, got {sum(1 for v in embeddings if v)}")
        except Exception as e:
            body = getattr(getattr(e, 'response', None), 'text', '')[:200]
            raise EmbeddingError(f"Ollama embedding failed: {type(e).__name__}: {e} {body}".strip()) from e
        return embeddings

    async def _openai_embed(self, texts: List[str]) -> List[List[float]]:
        from openai import AsyncOpenAI
        client = AsyncOpenAI(api_key=self.openai_api_key)
        try:
            response = await client.embeddings.create(
                model=self.model or "text-embedding-3-small",
                input=texts,
            )
            return [item.embedding for item in response.data]
        except Exception as e:
            logger.error(f"OpenAI embedding error: {e}")
            raise EmbeddingError(f"OpenAI embedding failed: {type(e).__name__}: {e}") from e

    async def check_health(self) -> dict:
        if self.provider == "ollama":
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(f"{self.ollama_base_url}/api/tags")
                    resp.raise_for_status()
                    models = [m["name"] for m in resp.json().get("models", [])]
                    model_available = any(self.model in m for m in models)
                    return {"healthy": True, "model_available": model_available, "models": models}
            except Exception as e:
                return {"healthy": False, "error": str(e)}
        return {"healthy": True, "provider": "openai"}
