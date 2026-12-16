"""Cross-process inference lock for shared GPU servers (PaddleOCR-VL-1.6 & Ollama).

Coordinates requests across Gunicorn worker processes and Celery workers using a
bounded Redis mutex (`SET key token NX PX ...`) with transparent fallback to an
in-process lock when Redis is unavailable (e.g. unit tests or standalone scripts).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import threading
import time
import uuid
from typing import AsyncIterator, Dict, Iterator
from weakref import WeakKeyDictionary

import redis

from app.core.config import settings
from app.core.logging import logger

_LOCAL_THREAD_LOCKS: Dict[str, threading.Lock] = {}
_LOCAL_THREAD_GUARD = threading.Lock()
_LOCAL_ASYNC_SEMS: "WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Semaphore]]" = WeakKeyDictionary()

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


def _thread_lock(name: str) -> threading.Lock:
    with _LOCAL_THREAD_GUARD:
        lock = _LOCAL_THREAD_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_THREAD_LOCKS[name] = lock
        return lock


def _async_sem(name: str) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    per_loop = _LOCAL_ASYNC_SEMS.get(loop)
    if per_loop is None:
        per_loop = {}
        _LOCAL_ASYNC_SEMS[loop] = per_loop
    sem = per_loop.get(name)
    if sem is None:
        sem = asyncio.Semaphore(1)
        per_loop[name] = sem
    return sem


def _try_connect_redis():
    try:
        client = redis.Redis(
            host=settings.REDIS_HOST,
            port=int(settings.REDIS_PORT),
            db=int(settings.REDIS_DB),
            socket_connect_timeout=0.35,
            socket_timeout=0.5,
            decode_responses=True,
        )
        client.ping()
        return client
    except Exception:
        return None


@contextmanager
def acquire_sync(name: str, *, ttl_s: float = 90.0, wait_s: float = 90.0) -> Iterator[None]:
    """Acquire cross-worker lock synchronously (falling back to local threading.Lock)."""
    local = _thread_lock(name)
    local.acquire()
    rclient = _try_connect_redis()
    key = f"payslip:lock:{name}"
    token = str(uuid.uuid4())
    acquired_redis = False
    try:
        if rclient is not None:
            deadline = time.monotonic() + wait_s
            ttl_ms = max(int(ttl_s * 1000), 1000)
            while time.monotonic() < deadline:
                try:
                    if rclient.set(key, token, nx=True, px=ttl_ms):
                        acquired_redis = True
                        break
                except Exception:
                    break
                time.sleep(0.15)
            if not acquired_redis:
                logger.warning(f"Inference Redis lock '{key}' busy after {wait_s:.0f}s; proceeding locally")
        yield
    finally:
        if acquired_redis and rclient is not None:
            try:
                rclient.eval(_RELEASE_LUA, 1, key, token)
            except Exception:
                pass
        local.release()


@asynccontextmanager
async def acquire_async(name: str, *, ttl_s: float = 310.0, wait_s: float = 310.0) -> AsyncIterator[None]:
    """Acquire cross-worker lock asynchronously without blocking the event loop."""
    sem = _async_sem(name)
    async with sem:
        rclient = await asyncio.to_thread(_try_connect_redis)
        key = f"payslip:lock:{name}"
        token = str(uuid.uuid4())
        acquired_redis = False
        try:
            if rclient is not None:
                deadline = time.monotonic() + wait_s
                ttl_ms = max(int(ttl_s * 1000), 1000)
                while time.monotonic() < deadline:
                    try:
                        if await asyncio.to_thread(rclient.set, key, token, nx=True, px=ttl_ms):
                            acquired_redis = True
                            break
                    except Exception:
                        break
                    await asyncio.sleep(0.2)
                if not acquired_redis:
                    logger.warning(f"Async inference Redis lock '{key}' busy after {wait_s:.0f}s; proceeding locally")
            yield
        finally:
            if acquired_redis and rclient is not None:
                try:
                    await asyncio.to_thread(rclient.eval, _RELEASE_LUA, 1, key, token)
                except Exception:
                    pass
