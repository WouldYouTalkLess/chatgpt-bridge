"""Scope checks, effect validation and final publication for reviewed Git writes."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar

from .task_worktree import invalid

State = TypeVar("State")
Candidate = TypeVar("Candidate")


def verify_affected_paths(expected, actual):
    if expected is not None and set(expected) != set(actual):
        invalid("Git effects do not match the reviewed affected_paths")


@dataclass(frozen=True)
class NativeGitTransaction(Generic[State, Candidate]):
    """Adapters describe repository state and its publisher; only this runner executes argv."""

    view: Path
    cwd: Path
    read_paths: tuple[Path, ...]
    snapshot: Callable[[], Awaitable[State]]
    validate: Callable[[State, State], Awaitable[Candidate]]
    publish: Callable[[Candidate], Awaitable[str]]
    authorized: Callable[[], bool]
    readonly_policy: dict | None = None

    async def execute(self, run, argv, phase):
        if not self.cwd.is_relative_to(self.view) or self.view.resolve(strict=True) != self.view:
            invalid("Native Git needs an isolated transaction directory")
        rules = {
            ":minimal": "read",
            **(self.readonly_policy or {}),
            **{str(path): "read" for path in self.read_paths},
            str(self.view): "write",
        }
        if any(v == "write" and p != str(self.view) for p, v in rules.items()):
            invalid("Native Git may write only in its private repository")

        async def invoke():
            await run(argv, phase, rules, cwd=self.cwd, network=False)

        return await self.apply(invoke)

    async def apply(self, prepare):
        """Transport adapters may prepare a candidate using their fixed network policy."""
        before = await self.snapshot()
        if not self.authorized():
            invalid("Git state or authorization changed before isolated execution")
        await prepare()
        candidate = await self.validate(before, await self.snapshot())
        if not self.authorized():
            invalid("Git state or authorization changed before publication")
        # A timeout before this point cancels preparation. Once publication starts,
        # its actual outcome owns the receipt, including a cancellation during a write.
        job = asyncio.create_task(self.publish(candidate))
        while not job.done():
            try:
                return await asyncio.shield(job)
            except asyncio.CancelledError:
                continue
        return job.result()
