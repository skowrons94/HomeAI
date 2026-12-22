"""One subtitle job at a time, the most urgent first.

A Pi has the CPU for one audio comparison. What somebody asked for in the app goes before a fresh
import, that before the periodic retries, those before the library scan. Retries and scan steps give
way: a more urgent job cancels them where they stand (``Preempted``) and they start over later.
Stretches that must not be cut (a paid download, writing the file) run inside ``job.uncut()``.
"""

from __future__ import annotations

import asyncio
import contextlib

MANUAL, IMPORT, RETRY, SCAN = range(4)


class Preempted(Exception):
    """A more urgent job took the place of this one."""


class Job:
    def __init__(self, prio: int, label: str, task):
        self.prio, self.label, self.task = prio, label, task
        self.stopped = False      # asked to give way
        self._uncut = 0

    def give_way(self) -> None:
        if self.prio >= RETRY and not self.stopped:
            self.stopped = True
            if not self._uncut:
                self.task.cancel()

    @contextlib.contextmanager
    def uncut(self):
        self._uncut += 1
        try:
            yield
        finally:
            self._uncut -= 1
        if self.stopped and not self._uncut:
            raise Preempted

    def __repr__(self):
        return f"<Job {self.prio} {self.label}>"


class JobQueue:
    def __init__(self):
        self.current: Job | None = None
        self._waiting: list[tuple[Job, asyncio.Future]] = []

    def locked(self) -> bool:
        return self.current is not None

    def _next(self) -> None:
        self.current = None
        while self._waiting:
            pair = min(self._waiting, key=lambda w: w[0].prio)      # first come, first served within a level
            self._waiting.remove(pair)
            job, turn = pair
            if not turn.done():
                self.current = job
                turn.set_result(None)
                return

    def promote(self, label: str, prio: int = MANUAL) -> bool:
        """Somebody asks for a job that is already queued or running for its own sake."""
        jobs = [j for j, _turn in self._waiting] + ([self.current] if self.current else [])
        job = next((j for j in jobs if j.label == label), None)
        if job is None:
            return False
        job.prio = min(job.prio, prio)
        if self.current and self.current is not job and self.current.prio > job.prio:
            self.current.give_way()
        return True

    @contextlib.asynccontextmanager
    async def slot(self, prio: int, label: str = "", on_wait=None):
        job = Job(prio, label, asyncio.current_task())
        if self.current is None:
            self.current = job
        else:
            turn = asyncio.get_running_loop().create_future()
            self._waiting.append((job, turn))
            if self.current.prio > prio:
                self.current.give_way()
            if on_wait:
                on_wait(self.current.label)
            try:
                await turn
            except asyncio.CancelledError:
                self._waiting = [w for w in self._waiting if w[0] is not job]
                if self.current is job:
                    self._next()
                raise
        try:
            yield job
        except asyncio.CancelledError:
            if job.stopped and job.task.cancelling() <= 1:      # ours, not the plugin being stopped
                job.task.uncancel()
                raise Preempted from None
            raise
        finally:
            if self.current is job:
                self._next()
