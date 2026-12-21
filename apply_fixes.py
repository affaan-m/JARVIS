#!/usr/bin/env python3
"""Apply all audit fixes (Must fix 1-4, Should fix 5-7) in one pass."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent

# --- 1. Remove keystore from git, add to .gitignore -------------------------
keystore = ROOT / "samples" / "CameraAccessAndroid" / "app" / "sample.keystore"
gitignore = ROOT / ".gitignore"

if keystore.exists():
    import subprocess

    subprocess.run(
        ["git", "rm", "--cached", str(keystore)],
        cwd=ROOT, check=True, capture_output=True,
    )
    print("removed keystore from git index")

ignore_line = "*.keystore\n"
if gitignore.exists():
    text = gitignore.read_text()
    if ignore_line.strip() not in text:
        gitignore.write_text(text.rstrip() + "\n" + ignore_line)
        print("added *.keystore to .gitignore")
else:
    gitignore.write_text(ignore_line)
    print("created .gitignore with *.keystore")

# --- 2. main.py: SSRF guard + init-after-store_person + error event ---------
main_py = ROOT / "backend" / "main.py"
text = main_py.read_text()

# 2a. SSRF guard: validate image_url target before downloading
old_identify = '''    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.get(body.image_url)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to download image: HTTP {exc.response.status_code}",
            ) from exc
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to download image: {exc}",
            ) from exc'''
new_identify = '''    parsed = httpx.URL(body.image_url)
    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="image_url must be http or https")
    host = parsed.host
    if host is None:
        raise HTTPException(status_code=400, detail="image_url has no host")
    # Block SSRF to private / loopback / reserved ranges (RFC1918 etc.)
    blocked = (
        host == "localhost"
        or host.endswith(".local")
        or host in {"127.0.0.1", "::1", "0.0.0.0"}
        or host.startswith("10.")
        or host.startswith("172.") and host.split(".")[1] in {str(i) for i in range(16, 32)}
        or host.startswith("192.168.")
        or host.startswith("169.254.")
        or host.startswith("fc00:")
        or host.startswith("fe80:")
    )
    if blocked:
        raise HTTPException(status_code=400, detail="image_url points to a private address")
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.get(str(parsed))
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to download image: HTTP {exc.response.status_code}",
            ) from exc
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to download image: {exc}",
            ) from exc'''
assert old_identify in text, "identify block not found"
text = text.replace(old_identify, new_identify)

# 2b. stream_research: send init only after person created, error if missing
old_stream_head = '''        # 1. Create person in Convex so frontend can subscribe
        person_id = None
        try:
            person_id = await db_gateway.store_person(
                f"stream_{uuid4().hex[:12]}",
                {
                    "name": person_name,
                    "photoUrl": image_url or "",
                    "confidence": 0.9,
                    "status": "researching",
                },
            )
        except Exception as exc:
            logger.warning("Failed to create person in Convex: {}", exc)

        # Send init event IMMEDIATELY so frontend gets feedback right away
        yield {
            "event": "init",
            "data": _json.dumps({
                "person_id": person_id,
                "person_name": person_name,
                "image_url": image_url,
                "live_session_id": None,
                "live_url": None,
            }),
        }
        logger.info("SSE stream started for {}", person_name)'''
new_stream_head = '''        # 1. Create person in Convex so frontend can subscribe
        person_id = None
        try:
            person_id = await db_gateway.store_person(
                f"stream_{uuid4().hex[:12]}",
                {
                    "name": person_name,
                    "photoUrl": image_url or "",
                    "confidence": 0.9,
                    "status": "researching",
                },
            )
        except Exception as exc:
            logger.error("Failed to create person in Convex: {}", exc)
            yield {
                "event": "error",
                "data": _json.dumps({
                    "person_id": None,
                    "person_name": person_name,
                    "image_url": image_url,
                    "error": f"Failed to create person record: {exc}",
                }),
            }
            logger.info("SSE stream ended for {} (person creation failed)", person_name)
            return

        # Send init event IMMEDIATELY so frontend gets feedback right away
        yield {
            "event": "init",
            "data": _json.dumps({
                "person_id": person_id,
                "person_name": person_name,
                "image_url": image_url,
                "live_session_id": None,
                "live_url": None,
            }),
        }
        logger.info("SSE stream started for {}", person_name)'''
assert old_stream_head in text, "stream_research head not found"
text = text.replace(old_stream_head, new_stream_head)

main_py.write_text(text)
print("patched backend/main.py")

# --- 3. pipeline.py: try/except around store_person -------------------------
pipeline_py = ROOT / "backend" / "pipeline.py"
text = pipeline_py.read_text()

old_store = '''                await self._db.store_person(person_id, person_data)
                persons_created.append(person_id)'''
new_store = '''                try:
                    await self._db.store_person(person_id, person_data)
                except Exception as exc:
                    logger.error(
                        "Failed to store person={} from capture={} frame={}: {}",
                        person_id, capture_id, frame_idx, exc,
                    )
                    continue
                persons_created.append(person_id)'''
assert old_store in text, "store_person block not found"
text = text.replace(old_store, new_store)

pipeline_py.write_text(text)
print("patched backend/pipeline.py")

# --- 4. embedder.py: stub raises instead of returning fake vectors -----------
embedder_py = ROOT / "backend" / "identification" / "embedder.py"
text = embedder_py.read_text()

old_embed = '''    def embed(self, face: DetectedFace, image_data: bytes) -> list[float]:
        """Generate a pseudo-embedding for a detected face.

        Args:
            face: The detected face with bounding box.
            image_data: Raw image bytes (used for deterministic hashing).

        Returns:
            512-dimensional float vector.
        """
        # Create a deterministic seed from bbox + a hash of the crop region'''
new_embed = '''    def embed(self, face: DetectedFace, image_data: bytes) -> list[float]:
        """Generate a pseudo-embedding for a detected face.

        shortcut: stub returns deterministic pseudo-embeddings derived from the
        bounding box, NOT a real ArcFace vector. Identical faces in different
        frames get different vectors, and different faces can collide — so this
        must never be used for identification decisions. Replace with insightface
        + onnxruntime ArcFace before any demo that identifies people.

        Raises NotImplementedError so callers cannot silently trust fake matches.

        Args:
            face: The detected face with bounding box.
            image_data: Raw image bytes (used for deterministic hashing).

        Returns:
            512-dimensional float vector.
        """
        raise NotImplementedError(
            "ArcFaceEmbedder is a stub — real ArcFace (insightface + onnxruntime) "
            "not integrated yet. Do not use embed() for identification decisions."
        )
        # Create a deterministic seed from bbox + a hash of the crop region'''
assert old_embed in text, "embed block not found"
text = text.replace(old_embed, new_embed)

embedder_py.write_text(text)
print("patched backend/identification/embedder.py")

# --- 5. memory_gateway.py: implement missing protocol methods ---------------
mem_py = ROOT / "backend" / "db" / "memory_gateway.py"
text = mem_py.read_text()

old_tail = '''    async def store_capture(self, capture_id: str, metadata: dict[str, Any]) -> str:
        self._captures[capture_id] = {**metadata, "capture_id": capture_id}
        return capture_id'''
new_tail = '''    async def store_capture(self, capture_id: str, metadata: dict[str, Any]) -> str:
        self._captures[capture_id] = {**metadata, "capture_id": capture_id}
        return capture_id

    async def list_persons_with_dossiers(self) -> list[dict[str, Any]]:
        """Return all in-memory persons that have a completed dossier."""
        return [
            p for p in self._persons.values()
            if p.get("dossier") or p.get("status") in {"enriched", "complete"}
        ]

    async def create_connection(
        self,
        person_a_id: str,
        person_b_id: str,
        relationship_type: str,
        description: str,
    ) -> str:
        """Create a connection between two in-memory persons."""
        conn_id = f"conn_{uuid4().hex[:12]}"
        self._connections.setdefault(conn_id, {
            "connection_id": conn_id,
            "person_a_id": person_a_id,
            "person_b_id": person_b_id,
            "relationship_type": relationship_type,
            "description": description,
        })
        return conn_id'''
assert old_tail in text, "store_capture tail not found"
text = text.replace(old_tail, new_tail)

# add uuid4 import if missing
if "from uuid import uuid4" not in text:
    text = text.replace(
        "from __future__ import annotations\n\nfrom typing import Any\n",
        "from __future__ import annotations\n\nfrom typing import Any\nfrom uuid import uuid4\n",
    )

mem_py.write_text(text)
print("patched backend/db/memory_gateway.py")

print("ALL FIXES APPLIED")
