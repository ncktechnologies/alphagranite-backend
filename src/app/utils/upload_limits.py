"""Upload size limit shared by every upload route that checks one.

The web app allows 100 MB per file (src/lib/upload-limits.ts there). The
servers have to agree: MAX_UPLOAD_SIZE here, and client_max_body_size in nginx
(which caps the whole request, so it must also fit several files sent together).
"""
from fastapi import HTTPException, UploadFile, status

# 100 MB per file, unless MAX_UPLOAD_SIZE is set in the environment.
DEFAULT_MAX_UPLOAD_SIZE = 100 * 1024 * 1024

_CHUNK_SIZE = 1024 * 1024


def format_upload_limit(max_bytes: int) -> str:
    """A byte limit as people read it, e.g. "100 MB"."""
    megabytes = max_bytes / (1024 * 1024)
    return f"{megabytes:g} MB"


async def ensure_upload_within_limit(upload: UploadFile, max_bytes: int) -> int:
    """Refuse (413) an upload over `max_bytes`; otherwise rewind it and return its size.

    Reads in chunks, so an oversized file is refused without holding it in memory.
    """
    size = 0
    while True:
        chunk = await upload.read(_CHUNK_SIZE)
        if not chunk:
            break
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File too large. The largest file you can upload is {format_upload_limit(max_bytes)}.",
            )
    await upload.seek(0)
    return size
