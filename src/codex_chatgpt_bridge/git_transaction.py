"""The execution boundary shared by reviewed, offline Git mutations."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar

from .task_worktree import invalid

State = TypeVar("State")
Candidate = TypeVar("Candidate")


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
        before = await self.snapshot()
        if not self.authorized():
            invalid("Git state or authorization changed before isolated execution")
        await run(argv, phase, rules, cwd=self.cwd, network=False)
        candidate = await self.validate(before, await self.snapshot())
        if not self.authorized():
            invalid("Git state or authorization changed before publication")
        return await self.publish(candidate)
