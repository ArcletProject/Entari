import asyncio
from datetime import datetime

from arclet.letoderea import STACK, STOP, Contexts, Propagator, propagate
from arclet.letoderea.utils import TCallable

from ..message import MessageChain
from ..session import Session


def _session_key(session: Session | None) -> str:
    if not session:
        return "$global"
    if session.event.channel:
        target = session.event.channel.id
    elif session.event.user:
        target = f"user:{session.event.user.id}"
    else:
        target = "$none"
    return f"{session.account.platform}/{session.account.self_id}/{target}"


class interval(Propagator):
    def __init__(self, value: float, limit_prompt: str | MessageChain | None = None, priority: int = 80):
        self.success = True
        self.value = value
        self.priority = priority
        self.limit_prompt = limit_prompt
        self.last_times: dict[str, datetime] = {}

    async def before(self, session: Session | None = None):
        session_id = _session_key(session)
        last_time = self.last_times.get(session_id, None)
        if not last_time:
            return
        self.success = (datetime.now() - last_time).total_seconds() > self.value
        if not self.success:
            if session and self.limit_prompt:
                await session.send(self.limit_prompt)
            return STOP

    async def after(self, session: Session | None = None):
        self.last_times[_session_key(session)] = datetime.now()

    def compose(self):
        yield self.before, True, self.priority
        yield self.after, False, self.priority

    def __call__(self, func: TCallable) -> TCallable:
        return propagate(self)(func)


class semaphore(Propagator):
    def __init__(self, count: int, limit_prompt: str | MessageChain | None = None, priority: int = 80):
        self.count = count
        self.limit_prompt = limit_prompt
        self.priority = priority
        self.semaphores: dict[str, asyncio.Semaphore] = {}

    async def before(self, ctx: Contexts, session: Session | None = None):
        session_id = _session_key(session)
        sem = self.semaphores.setdefault(session_id, asyncio.Semaphore(self.count))
        if sem.locked():
            if session and self.limit_prompt:
                await session.send(self.limit_prompt)
            return STOP
        await sem.acquire()
        released = False

        def _release():
            nonlocal released
            if not released:
                released = True
                sem.release()

        if STACK in ctx:
            ctx[STACK].callback(_release)
        ctx[f"$sem_release_{id(self)}"] = _release

    async def after(self, ctx: Contexts):
        if (release := ctx.pop(f"$sem_release_{id(self)}", None)) is not None:
            release()

    def compose(self):
        yield self.before, True, self.priority
        yield self.after, False, self.priority

    def __call__(self, func: TCallable) -> TCallable:
        return propagate(self)(func)
