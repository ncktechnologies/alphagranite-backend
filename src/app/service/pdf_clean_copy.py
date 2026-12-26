"""Serve a strip-merged copy of a PDF without ever touching the stored original (P3-01).

The merged copy is a derivative kept next to the original:

    <original file name>.merged-v<N>.pdf    the copy that is served
    <original file name>.merged-v<N>.none   empty marker: examined, nothing to merge

It is made the first time the PDF is viewed (or in the background right after upload), in a
worker thread, one PDF at a time. A request waits a limited time for it; on a timeout or any
error the original is served, so a view can never fail because of this.
"""
from __future__ import annotations

import asyncio
import glob
import logging
import os
import tempfile
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Dict, Optional, Tuple

from src.app.service.pdf_strip_merge import MAX_PDF_BYTES, MERGE_VERSION, merge_strip_images_or_raise

logger = logging.getLogger(__name__)

MERGED_SUFFIX = f".merged-v{MERGE_VERSION}.pdf"
NOTHING_SUFFIX = f".merged-v{MERGE_VERSION}.none"
# How long a view waits for a copy that is still being made before it gets the original.
# (The sample layouts take 0.1-0.4 s; the wait only matters when several are queued.)
WAIT_SECONDS = 10.0

_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = None
_in_flight: Dict[str, "Future[Optional[str]]"] = {}
# Originals not to try again in this process (path -> mtime when tried): the copy or marker
# could not be written, or the merge ran out of memory.
_not_again: Dict[str, float] = {}
_NOT_AGAIN_LIMIT = 10_000


def merged_copy_path(original_path: str) -> str:
    return f"{original_path}{MERGED_SUFFIX}"


def nothing_to_merge_marker(original_path: str) -> str:
    return f"{original_path}{NOTHING_SUFFIX}"


# Sent with an original that is only a stand-in (its merged copy was not ready in time), so the
# browser asks again on the next view instead of keeping the striped file in its cache.
_DO_NOT_CACHE = {"Cache-Control": "no-store"}


async def pdf_to_serve(absolute_path: str, media_type: str, original: bool = False) -> Tuple[str, Dict[str, str]]:
    """What a view route should send: (file path, extra response headers).

    The merged copy for a PDF; the stored file itself for anything that is not a PDF, when
    ``original`` is asked for, or when the PDF has nothing to merge. Never raises."""
    if original or media_type != "application/pdf":
        return absolute_path, {}
    path, settled = await _clean_pdf(absolute_path, None)
    return path, ({} if settled else dict(_DO_NOT_CACHE))


async def clean_pdf_path(original_path: str, wait_seconds: Optional[float] = None) -> str:
    """Path of the merged copy of ``original_path``, making it if needed; the original when there
    is nothing to merge, the copy is not ready in time, or anything goes wrong. Never raises."""
    return (await _clean_pdf(original_path, wait_seconds))[0]


async def _clean_pdf(original_path: str, wait_seconds: Optional[float]) -> Tuple[str, bool]:
    """(path to serve, settled). Not settled: the original is served only because its merged copy
    could not be made in time, and a later view may get the copy."""
    try:
        original_path = os.fspath(original_path)
        known = _known_answer(original_path)
        if known is not None:
            return known, True
        future = _start(original_path)
        timeout = WAIT_SECONDS if wait_seconds is None else wait_seconds
        result = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), timeout)
        if result:
            return result, True
        return original_path, _known_answer(original_path) is not None
    except asyncio.TimeoutError:
        logger.info("PDF strip merge still running, serving the original: %s", original_path)
        return original_path, False
    except Exception as exc:  # noqa: BLE001 - a view must never fail because of the merged copy
        logger.warning("PDF strip merge unavailable, serving the original %s: %s", original_path, exc)
        return original_path, False


def schedule_clean_copy(original_path: str) -> None:
    """Start making the merged copy in the background (after an upload). Never raises."""
    try:
        original_path = os.fspath(original_path)
        if original_path.lower().endswith(".pdf") and _known_answer(original_path) is None:
            _start(original_path)
    except Exception as exc:  # noqa: BLE001
        logger.debug("PDF strip merge not scheduled for %s: %s", original_path, exc)


def remove_clean_copy(original_path: str) -> None:
    """Delete the derivatives of a stored file that is being deleted. Never raises."""
    try:
        for path in glob.glob(glob.escape(os.fspath(original_path)) + ".merged-v*"):
            os.remove(path)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not remove the merged copy of %s: %s", original_path, exc)


def _known_answer(original_path: str) -> Optional[str]:
    """The path to serve when no work is needed, None when the PDF still has to be examined."""
    try:
        original = os.stat(original_path)
    except OSError:
        return original_path
    if original.st_size > MAX_PDF_BYTES:
        return original_path
    merged_path = merged_copy_path(original_path)
    # A copy or marker older than the original belongs to a file that was since replaced.
    if _is_current(merged_path, original.st_mtime, need_content=True):
        return merged_path
    if _is_current(nothing_to_merge_marker(original_path), original.st_mtime, need_content=False):
        return original_path
    if _not_again.get(original_path) == original.st_mtime:
        return original_path
    return None


def _is_current(path: str, original_mtime: float, need_content: bool) -> bool:
    try:
        found = os.stat(path)
    except OSError:
        return False
    return found.st_mtime >= original_mtime and (found.st_size > 0 or not need_content)


def _start(original_path: str) -> "Future[Optional[str]]":
    """The running (or newly queued) job for this original."""
    global _executor
    with _lock:
        future = _in_flight.get(original_path)
        if future is not None:
            return future
        if _executor is None:
            # One at a time: a large layout needs a few hundred MB while its picture is rebuilt.
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdf-strip-merge")
        future = _executor.submit(_make_copy, original_path)
        _in_flight[original_path] = future
    future.add_done_callback(lambda _done, key=original_path: _forget(key))
    return future


def _forget(original_path: str) -> None:
    with _lock:
        _in_flight.pop(original_path, None)


def _make_copy(original_path: str) -> Optional[str]:
    """Worker thread: write the merged copy (or the nothing-to-merge marker). Never raises."""
    try:
        known = _known_answer(original_path)  # another worker process may have just made it
        if known is not None:
            return known if known != original_path else None
        mtime = os.stat(original_path).st_mtime
        with open(original_path, "rb") as handle:
            data = handle.read(MAX_PDF_BYTES + 1)
        try:
            merged = merge_strip_images_or_raise(data)
        except MemoryError:
            logger.warning("PDF strip merge ran out of memory: %s", original_path)
            _remember_not_again(original_path, mtime)
            return None
        except Exception as exc:  # noqa: BLE001 - malformed or unusual PDF: serve it as stored
            logger.info("PDF strip merge skipped for %s: %s: %s", original_path, type(exc).__name__, exc)
            merged = None
        try:
            if merged is None:
                _write_atomically(nothing_to_merge_marker(original_path), b"", original_path)
                _remove_quietly(merged_copy_path(original_path))  # left from a replaced original
                return None
            merged_path = merged_copy_path(original_path)
            _write_atomically(merged_path, merged, original_path)
            logger.info("PDF strips merged: %s (%s -> %s bytes)", merged_path, len(data), len(merged))
            return merged_path
        except OSError as exc:
            logger.warning("Could not store the merged copy of %s: %s", original_path, exc)
            _remember_not_again(original_path, mtime)
            return None
    except BaseException as exc:  # noqa: BLE001
        logger.warning("PDF strip merge failed for %s: %s: %s", original_path, type(exc).__name__, exc)
        return None


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _remember_not_again(original_path: str, mtime: float) -> None:
    with _lock:
        if len(_not_again) >= _NOT_AGAIN_LIMIT:
            _not_again.clear()
        _not_again[original_path] = mtime


def _write_atomically(path: str, data: bytes, original_path: str) -> None:
    """Write to a temporary file in the same folder, then rename: readers never see half a file."""
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".merging-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.chmod(temporary, os.stat(original_path).st_mode & 0o777)
        except OSError:
            pass
        os.replace(temporary, path)
    except BaseException:
        _remove_quietly(temporary)
        raise
