from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .errors import QueueFull

logger = logging.getLogger(__name__)

Handler = Callable[[str], Awaitable[None]]
StatusCallback = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ExecutorConfig:
    concurrency_limit: int = 3
    queue_limit: int = 20
    timeout_s: float = 30.0


class JobExecutor:
    def __init__(self, handler: Handler, config: ExecutorConfig, *,
                 on_timeout: StatusCallback, on_cancelled: StatusCallback, on_error: StatusCallback) -> None:
        if config.concurrency_limit < 1 or config.queue_limit < 1 or config.timeout_s <= 0:
            raise ValueError("лимиты и тайм-аут должны быть положительными")
        self._handler = handler
        self.config = config
        self._on_timeout = on_timeout
        self._on_cancelled = on_cancelled
        self._on_error = on_error
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._pending = 0
        self._running: dict[str, asyncio.Task[None]] = {}
        self._cancel_requested: dict[str, asyncio.Event] = {}
        self._workers: list[asyncio.Task[None]] = []

    @property
    def pending(self) -> int:
        return self._pending

    @property
    def running(self) -> frozenset[str]:
        return frozenset(self._running)

    def reserve(self) -> None:
        if self._pending >= self.config.queue_limit:
            raise QueueFull(f"очередь заполнена ({self.config.queue_limit})")
        self._pending += 1

    def release(self) -> None:
        self._pending -= 1

    def submit(self, job_id: str, *, reserved: bool = True) -> None:
        if not reserved:
            self._pending += 1
        self._queue.put_nowait(job_id)

    async def cancel_running(self, job_id: str) -> bool:
        task = self._running.get(job_id)
        if task is None:
            return False
        recorded = self._cancel_requested.setdefault(job_id, asyncio.Event())
        task.cancel()
        await recorded.wait()
        return True

    async def drain(self) -> None:
        await self._queue.join()

    async def start(self) -> None:
        self._workers = [asyncio.create_task(self._worker(), name=f"worker-{i}")
                         for i in range(self.config.concurrency_limit)]

    async def stop(self) -> None:
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []

    async def _run_one(self, job_id: str) -> None:
        try:
            async with asyncio.timeout(self.config.timeout_s):
                await self._handler(job_id)
        except TimeoutError:
            await self._on_timeout(job_id)

    async def _worker(self) -> None:
        while True:
            job_id = await self._queue.get()
            self._pending -= 1
            try:
                await self._process(job_id)
            finally:
                self._queue.task_done()

    async def _process(self, job_id: str) -> None:
        task = asyncio.create_task(self._run_one(job_id), name=f"job-{job_id}")
        self._running[job_id] = task
        try:
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise
            finally:
                self._running.pop(job_id, None)
            if task.cancelled():
                if job_id in self._cancel_requested:
                    await self._on_cancelled(job_id)
            elif task.exception() is not None:
                await self._on_error(job_id)
        except Exception:
            logger.exception("не удалось записать статус задания %s", job_id)
        finally:
            waiter = self._cancel_requested.pop(job_id, None)
            if waiter is not None:
                waiter.set()
