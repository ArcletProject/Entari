import asyncio
import hashlib
import inspect
import re
from typing import Any, Literal, Union, get_args

from arclet.alconna import Alconna, Arparma, Duplication, Empty, output_manager
from arclet.alconna.builtin import generate_duplication
from arclet.alconna.exceptions import SpecialOptionTriggered
from arclet.letoderea import BLOCK, EVENT, STOP, Contexts, Param, Propagator, Provider, post
from arclet.letoderea.exceptions import ProviderUnsatisfied
from arclet.letoderea.provider import ProviderFactory
from nepattern.util import CUnionType
from satori import ChannelType, MessageObject
from satori.element import Text
from tarina import LRU
from tarina.generic import generic_isinstance, get_origin, origin_is_union

from ..config import EntariConfig
from ..const import ITEM_MESSAGE_CONTENT
from ..event.base import Reply
from ..event.command import CommandOutput, CommandParse, CommandReceive
from ..filter.parse import parse_filter
from ..message import MessageChain
from ..session import Session
from .model import CommandResult, Match, Query


def _is_optional(annotation: Any) -> bool:
    args = get_args(annotation)
    if not args:
        return False
    arg = args[0]
    origin = get_origin(arg)
    if origin_is_union(origin):
        args = get_args(arg)
        return type(None) in args
    return False


def _remove_config_prefix(message: MessageChain, allow_skip: bool = False) -> MessageChain:
    command_prefix = EntariConfig.instance.basic.prefix
    nickname = EntariConfig.instance.basic.nickname
    if not command_prefix and not nickname:
        return message
    if message and isinstance(message[0], Text):
        text = message[0].text.lstrip()
        if nickname:
            if mat := re.match(rf"^@?{re.escape(nickname)}[，,:\s]+", text):
                text = text[mat.end() :]
                message[0] = Text(text)
                return message
        if not command_prefix:
            return message
        for prefix in command_prefix:
            if not prefix:
                return message
            if text.startswith(prefix):
                message[0] = Text(text[len(prefix) :])
                return message
        if allow_skip:
            return message
    return MessageChain()


# fmt: off


class MessageJudges(Propagator):
    def __init__(self, need_reply_me: bool, need_notice_me: bool, use_config_prefix: bool, ignore_prefix_filter: str | None = None):  # noqa: E501
        self.need_reply_me = need_reply_me
        self.need_notice_me = need_notice_me
        self.use_config_prefix = use_config_prefix
        self.ignore_prefix_checker = self._checker(ignore_prefix_filter)

    def _checker(self, ignore_prefix_filter: str | None):
        if ignore_prefix_filter:
            return parse_filter(ignore_prefix_filter)
        else:
            async def checker(session: Session, *_): return session.channel.type is ChannelType.DIRECT
            return checker

    async def judge(self, ctx: Contexts, message: MessageChain, is_reply_me: bool = False, is_notice_me: bool = False, session: Session | None = None, in_execute: bool = False):  # noqa: E501
        if not in_execute:
            message = message.fork()
            if self.need_reply_me and not is_reply_me:
                return STOP
            if self.need_notice_me and not is_notice_me:
                return STOP
            skip = False
            if session:
                skip = await self.ignore_prefix_checker(session, is_reply_me, is_notice_me)
            if self.use_config_prefix and not (message := _remove_config_prefix(message, skip)):
                return STOP
        if ITEM_MESSAGE_CONTENT in ctx:
            return {ITEM_MESSAGE_CONTENT: message}
        return {"$message": message}

    def compose(self):
        yield self.judge, True, 60
# fmt: on


class AlconnaSuppiler(Propagator):
    cmd: Alconna

    def __init__(
        self, cmd: Alconna, cache: "LRU[Any, asyncio.Future]", block: bool = True, skip_for_unmatch: bool = True
    ):
        self.cmd = cmd
        self.cache = cache
        self.block = block
        self.skip_for_unmatch = skip_for_unmatch

    def _make_cache_key(
        self,
        ctx: Contexts,
        message: MessageChain,
        origin: MessageObject | None,
        session: Session | None,
        in_execute: bool,
    ) -> tuple[Any, ...]:
        msg_digest = hashlib.blake2b(repr(message).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()
        platform = session.account.platform if session and session.account else None
        self_id = session.account.self_id if session and session.account else None
        channel_id = session.event.channel.id if session and session.event and session.event.channel else None
        origin_id = origin.id if origin else None
        exec_id = id(ctx[EVENT]) if (in_execute or origin_id is None) and EVENT in ctx else None
        return (platform, self_id, channel_id, origin_id, self.cmd._hash, msg_digest, exec_id)

    async def supply(
        self,
        ctx: Contexts,
        message: MessageChain,
        origin: MessageObject | None = None,
        session: Session | None = None,
        reply: Reply | None = None,
        in_execute: bool = False,
    ):
        loop = asyncio.get_running_loop()
        source = self._make_cache_key(ctx, message, origin, session, in_execute)
        if source in self.cache:
            future = self.cache[source]
            if future.get_loop() is loop:
                if future.done():
                    res = future.result()
                else:
                    res = await asyncio.shield(future)
                if res is None:
                    return STOP
                return {"alc_result": res}
            del self.cache[source]

        fut = loop.create_future()
        self.cache[source] = fut
        msg: MessageChain | None = None
        completed = False
        try:
            if session:
                recv = await post(ev := CommandReceive(session, self.cmd, message, reply))
                message = recv.value if recv else ev.content
            with output_manager.capture(self.cmd.name) as cap:
                output_manager.set_action(lambda x: x, self.cmd.name)
                try:
                    _res = self.cmd.parse(message)
                except Exception as e:
                    _res = Arparma(self.cmd._hash, message, False, error_info=e)
                may_help_text: str | None = cap.get("output", None)
            if not _res.head_matched:
                fut.set_result(None)
                completed = True
                return STOP
            if not may_help_text and not _res.matched and self.skip_for_unmatch:
                fut.set_result(None)
                completed = True
                return BLOCK if self.block else STOP
            if not may_help_text and _res.error_info:
                may_help_text = repr(_res.error_info)
            if session:
                pres = await post(ev := CommandParse(session, self.cmd, _res))
                _res = ev.result
                if pres:
                    if isinstance(pres.value, Arparma):
                        _res = pres.value
                    elif pres.value is False:
                        fut.set_result(None)
                        completed = True
                        return BLOCK if self.block else STOP
            if _res.matched or not may_help_text:
                res = CommandResult(self.cmd, _res, may_help_text)
            elif session:
                _t = str(_res.error_info) if isinstance(_res.error_info, SpecialOptionTriggered) else "error"
                ores = await post(ev := CommandOutput(session, self.cmd, _t, may_help_text))
                msg = MessageChain(ev.content)
                if ores:
                    if ores.value is False:
                        msg = None
                    elif isinstance(ores.value, str | MessageChain):
                        msg = MessageChain(ores.value)
                may_help_text = None
                res = CommandResult(self.cmd, _res, may_help_text)
            else:
                res = CommandResult(self.cmd, _res, may_help_text)
            fut.set_result(res)
            completed = True
        except asyncio.CancelledError:
            if not fut.done():
                fut.cancel()
            raise
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()
            raise
        finally:
            if not completed:
                if source in self.cache and self.cache[source] is fut:
                    del self.cache[source]
                if not fut.done():
                    fut.cancel()
        # 先完成 future 再发送输出，发送失败时共享缓存的其他订阅者不会一直等待
        if msg and session:
            await session.send(msg)
        if not _res.matched and not may_help_text:
            return BLOCK if self.block else STOP
        return {"alc_result": res}

    def compose(self):
        yield self.supply, True, 70


class AlconnaProvider(Provider[Any]):
    def __init__(self, type_: str, extra: dict | None = None):
        super().__init__()
        self.type = type_
        self.extra = extra or {}

    def __repr__(self):
        return f"AlconnaProvider(type={self.type}, extra={self.extra})"

    async def __call__(self, context: Contexts):
        if "alc_result" not in context:
            if self.type == "args":
                return
            raise ProviderUnsatisfied("alc_result")
        alc_result: CommandResult = context["alc_result"]
        if self.type == "result":
            return alc_result
        if self.type == "arparma":
            return alc_result.result
        if self.type == "alconna":
            return alc_result.source
        if self.type == "default_duplication":
            return generate_duplication(alc_result.source)(alc_result.result)
        if self.type == "duplication":
            return self.extra["duplication"](alc_result.result)
        if self.type == "match":
            default_ = Empty
            if _is_optional(self.extra["anno"]):
                default_ = None
            target = alc_result.result.all_matched_args.get(self.extra["name"], default_)
            return Match(target, target != Empty)
        if self.type == "query":
            default_ = self.extra["query"].result
            if _is_optional(self.extra["anno"]):
                default_ = None
            q = Query(self.extra["query"].path, default_)
            res = alc_result.result.query(q.path, Empty)
            q.available = res != Empty
            if q.available:
                q.result = res  # type: ignore
            elif self.extra["query"].result != Empty:
                q.available = True
            return q
        name = self.extra["name"]
        res = alc_result.result.all_matched_args.get(name, Empty)
        if res == Empty:
            res = alc_result.result.query(name + ".value", Empty)
        if res == Empty:
            return
        if generic_isinstance(res, self.extra["anno"]):
            return res


_seminal = type("_seminal", (object,), {})


class Assign(Propagator):
    def __init__(self, path: str, value: Any = _seminal, or_not: bool = False):
        self.path = path
        self.value = value
        self.or_not = or_not

    async def check(self, alc_result: CommandResult):
        if self.value == _seminal:
            if self.path == "$main":
                return None if not alc_result.result.components else STOP
            if self.or_not and not alc_result.result.components:
                return None
            if alc_result.result.query(self.path, "\1") == "\1":
                return STOP
            return None
        val = alc_result.result.query(self.path, Empty)
        if val == self.value:
            return None
        if self.or_not and val == Empty:
            return None
        return STOP

    def compose(self):
        yield self.check, True, 80


class AlconnaProviderFactory(ProviderFactory):
    def validate(self, param: Param):
        annotation = get_origin(param.annotation)
        if annotation in (Union, CUnionType, Literal):
            annotation = get_origin(get_args(param.annotation)[0])
        if annotation is CommandResult:
            return AlconnaProvider("result")
        if annotation is Arparma:
            return AlconnaProvider("arparma")
        if annotation is Alconna:
            return AlconnaProvider("alconna")
        if annotation is Duplication:
            return AlconnaProvider("default_duplication")
        if inspect.isclass(annotation) and issubclass(annotation, Duplication):
            return AlconnaProvider("duplication", {"duplication": param.annotation})
        if annotation is Match:
            return AlconnaProvider("match", {"name": param.name, "anno": param.annotation})
        if isinstance(param.default, Query):
            return AlconnaProvider("query", {"query": param.default, "anno": param.annotation})
        if annotation is Query:
            return AlconnaProvider("query", {"query": Query(param.name, Empty), "anno": param.annotation})
        return AlconnaProvider("args", {"name": param.name, "anno": param.annotation})
