from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AsyncExitStack
from typing import TypeAlias, TypeVar, cast, overload
from weakref import WeakValueDictionary

import arclet.letoderea as le
from arclet.alconna import Alconna, Arg, Args, Arparma, CommandMeta, command_manager
from arclet.alconna.tools.construct import AlconnaString, alconna_from_format
from arclet.alconna.typing import TAValue
from arclet.letoderea import EVENT, RESULT, STACK, Contexts, ExitState, Scope, Subscriber, make_event
from arclet.letoderea import on as listen
from arclet.letoderea.provider import TProviders, get_providers
from arclet.letoderea.utils import Result
from satori.element import Text
from tarina import LRU
from tarina.trie import CharTrie

from ..config import BasicConfModel, config_model_validate, model_field
from ..event.base import MessageCreatedEvent
from ..event.command import CommandExecute, CommandParse
from ..event.config import ConfigReload
from ..logger import DEBUG_NO, log
from ..message import MessageChain
from ..plugin import PluginRole, get_plugin, metadata, niche, plugin_config
from ..session import Session
from .argv import MessageArgv  # noqa: F401
from .model import CommandResult, Match, Query
from .plugin import mount
from .provider import AlconnaProviderFactory, AlconnaSuppiler, MessageJudges

_BaseM: TypeAlias = str | MessageChain | None
_M: TypeAlias = _BaseM | Generator[_BaseM, None, None] | AsyncGenerator[_BaseM, None] | Awaitable[_BaseM]
_RM: TypeAlias = _BaseM | AsyncGenerator[_BaseM, None]
TM = TypeVar("TM", bound=_M)


def get_cmd(target: Subscriber):
    if sup := target.get_propagator(AlconnaSuppiler):
        return sup.cmd
    raise ValueError("Subscriber has no command.")


@make_event(name="entari.event/internal/command_dispatch")
class CommandDispatch:
    providers = [*get_providers(MessageCreatedEvent), *get_providers(CommandExecute), AlconnaProviderFactory()]


async def _after_execute(ctx: Contexts, session: Session | None = None):
    result: _RM = ctx[RESULT]
    event = ctx[EVENT]
    if result is not None:
        if isinstance(result, AsyncGenerator):
            msg = None
            async for msg in result:
                if not isinstance(event, CommandExecute) and session and msg is not None:
                    await session.send(msg)
            return Result(msg)
        if not isinstance(event, CommandExecute) and session:
            await session.send(result)
        return Result(result)


def _leading_text(message: MessageChain) -> str:
    parts: list[str] = []
    for elem in message:
        if isinstance(elem, Text):
            parts.append(elem.text)
        else:
            break
    return "".join(parts).lstrip()


def _has_shortcuts(cmd: Alconna) -> bool:
    try:
        shortcuts = command_manager.get_shortcut(cmd)
        return bool(shortcuts)
    except Exception:
        return False


def _extract_trie_keys(cmd: Alconna) -> list[str] | None:
    if cmd.meta.fuzzy_match:
        return None
    try:
        header = command_manager.require(cmd).command_header
    except ValueError:
        return None
    if isinstance(header.content, set) and header.content and all(isinstance(k, str) and k for k in header.content):
        return sorted(header.content)
    return None


class EntariCommands:

    def __init__(
        self,
        block: bool = True,
        need_notice_me: bool = False,
        need_reply_me: bool = False,
        use_config_prefix: bool = True,
        ignore_prefix_filter: str | None = None,
    ):
        self.trie: CharTrie[list[str]] = CharTrie()
        self.scope = Scope.of("entari.command")
        self.block = block
        self.judge = MessageJudges(
            need_reply_me=need_reply_me,
            need_notice_me=need_notice_me,
            use_config_prefix=use_config_prefix,
            ignore_prefix_filter=ignore_prefix_filter,
        )
        self.subscribers = WeakValueDictionary[str, Subscriber]()
        self._fallback_ids: set[str] = set()
        self._cache = {}

        self.scope.register(self.execute, event=CommandExecute)

    @property
    def all_helps(self) -> str:
        return command_manager.all_command_help()

    def get_help(self, name: str) -> str:
        return command_manager.get_command(name).get_help()

    async def execute(self, message: MessageChain, ctx: Contexts):
        if not message:
            return
        head_text = _leading_text(message)
        if not head_text and all(isinstance(elem, Text) for elem in message):
            return
        matched_ids: list[str] = []
        seen: set[str] = set()
        if head_text:
            for res in self.trie.prefixes(head_text):
                for sub_id in res.value:
                    if sub_id not in seen and sub_id in self.subscribers and self.subscribers[sub_id].available:
                        seen.add(sub_id)
                        matched_ids.append(sub_id)
        for sub_id, sub in list(self.subscribers.items()):
            if sub_id in seen or not sub.available:
                continue
            if sub_id in self._fallback_ids:
                seen.add(sub_id)
                matched_ids.append(sub_id)
                continue
            try:
                cmd = get_cmd(sub)
            except ValueError:
                continue
            if _has_shortcuts(cmd):
                seen.add(sub_id)
                matched_ids.append(sub_id)
        if not matched_ids:
            return

        async def _run_sub(sub: Subscriber):
            sub_ctx = ctx.copy()
            stack = AsyncExitStack()
            sub_ctx[STACK] = stack
            async with stack:
                return await sub.handle(sub_ctx, inner=True)

        subs = [self.subscribers[sid] for sid in matched_ids if sid in self.subscribers]
        results = await asyncio.gather(*(_run_sub(sub) for sub in subs))
        for result in results:
            if result is ExitState.stop:
                continue
            if result is ExitState.block:
                return
            if result is not None:
                if self.block:
                    return ExitState.block.finish(cast(str | MessageChain, result))
                return cast(str | MessageChain, result)

    def command(self, cmd: str, help_text: str | None = None, providers: TProviders | None = None):
        class Command(AlconnaString):
            def __call__(_cmd_self, func: Callable[..., TM]) -> Subscriber[TM]:
                wrapper = self.on(_cmd_self.build(), providers)
                wrapper._depth = 1
                return wrapper(func)

        return Command(cmd, help_text)

    # fmt: off
    @overload
    def on(self, cmd: Alconna, providers: TProviders | None = None) -> Callable[[Callable[..., TM]], Subscriber[TM]]: ...  # noqa: E501

    @overload
    def on(self, cmd: str, providers: TProviders | None = None, *, args: dict[str, TAValue | Args | Arg] | None = None, meta: CommandMeta | None = None) -> Callable[[Callable[..., TM]], Subscriber[TM]]: ...  # noqa: E501

    def on(self, cmd: Alconna | str, providers: TProviders | None = None, *, args: dict[str, TAValue | Args | Arg] | None = None, meta: CommandMeta | None = None) -> Callable[[Callable[..., TM]], Subscriber[TM]]:  # noqa: E501
        # fmt: on
        plg = get_plugin(1, optional=True)
        providers = providers or []

        def wrapper(func: Callable[..., TM]) -> Subscriber[TM]:
            nonlocal meta
            if isinstance(cmd, str):
                if not meta and func.__doc__:
                    meta = CommandMeta(func.__doc__)
                mapping = {arg.name: arg.value for arg in Args.from_callable(func)[0]}
                mapping.update(args or {})  # type: ignore
                _command = alconna_from_format(cmd, mapping, meta, union=False)
                try:
                    exist = command_manager.get_command(_command.path)
                    if exist != _command:
                        exist.formatter.remove(_command)
                        _command.formatter = _command.formatter.__class__()
                        _command.formatter.add(_command)
                except ValueError:
                    pass
                keys = _extract_trie_keys(_command)
                if plg:
                    wpr = plg.dispatch(CommandDispatch).handle(providers=providers)
                    wpr._depth += 1 + getattr(wrapper, "_depth", 0)
                    target = wpr(func)
                    plg._extra.setdefault("commands", []).append(([], _command.command))
                else:
                    wpr = self.scope.register(event=CommandDispatch, providers=providers)
                    wpr._depth += 1 + getattr(wrapper, "_depth", 0)
                    target = wpr(func)
                target.propagate(AlconnaSuppiler(_command, self._cache.setdefault(_command._hash, LRU(10)), self.block))
                target.propagate(_after_execute, priority=0)
                if keys is not None:
                    for _key in keys:
                        self.trie.setdefault(_key, []).append(target.id)
                else:
                    self._fallback_ids.add(target.id)
                self.subscribers[target.id] = target

                def _remove(_):
                    _cmd = get_cmd(_)
                    # if returned, it means the subscriber is already staged reload.
                    try:
                        record = command_manager._resolve(_cmd._hash)
                    except KeyError:
                        pass
                    else:
                        if id(_cmd) == id(record):
                            command_manager.delete(_cmd)
                    self._fallback_ids.discard(target.id)
                    if keys is not None:
                        for _key in keys:
                            if _key in self.trie and target.id in self.trie[_key]:
                                self.trie[_key].remove(target.id)  # type: ignore
                                if not self.trie[_key]:
                                    self.trie.pop(_key, None)  # type: ignore
                    self.subscribers.pop(target.id, None)
                    if not any(
                        sub.get_propagator(AlconnaSuppiler).cmd._hash == _cmd._hash
                        for sub in list(self.subscribers.values())
                    ):
                        self._cache.pop(_cmd._hash, None)

                target._attach_disposes(_remove)
                return target

            _command = cast(Alconna, cmd)
            keys = _extract_trie_keys(_command)

            if plg:
                wpr = plg.dispatch(CommandDispatch).handle(providers=providers)
                wpr._depth += 1 + getattr(wrapper, "_depth", 0)
                target = wpr(func)
                plg._extra.setdefault("commands", []).append((_command.prefixes, _command.command))
            else:
                wpr = self.scope.register(event=CommandDispatch, providers=providers)
                wpr._depth += 1 + getattr(wrapper, "_depth", 0)
                target = wpr(func)
            target.propagate(AlconnaSuppiler(_command, self._cache.setdefault(_command._hash, LRU(10)), self.block))
            target.propagate(_after_execute, priority=0)
            self.subscribers[target.id] = target
            if keys is not None:
                for _key in keys:
                    self.trie.setdefault(_key, []).append(target.id)
            else:
                self._fallback_ids.add(target.id)

            def _remove(_):
                _cmd = get_cmd(_)
                # if returned, it means the subscriber is already staged reload.
                try:
                    record = command_manager._resolve(_cmd._hash)
                except KeyError:
                    pass
                else:
                    if id(_cmd) == id(record):
                        command_manager.delete(_cmd)
                self._fallback_ids.discard(target.id)
                self.subscribers.pop(target.id, None)
                if keys is not None:
                    for _key in keys:
                        if _key in self.trie and target.id in self.trie[_key]:
                            self.trie[_key].remove(target.id)  # type: ignore
                            if not self.trie[_key]:
                                self.trie.pop(_key, None)  # type: ignore
                if not any(
                    sub.get_propagator(AlconnaSuppiler).cmd._hash == _cmd._hash
                    for sub in list(self.subscribers.values())
                ):
                    self._cache.pop(_cmd._hash, None)

            target._attach_disposes(_remove)
            return target
        return wrapper


_commands = EntariCommands()


def config_commands(
    block: bool = True,
    need_notice_me: bool = False,
    need_reply_me: bool = False,
    use_config_prefix: bool = True,
    ignore_prefix_filter: str | None = None,
):
    _commands.block = block
    _commands.judge.need_notice_me = need_notice_me
    _commands.judge.need_reply_me = need_reply_me
    _commands.judge.use_config_prefix = use_config_prefix
    _commands.judge.ignore_prefix_checker = _commands.judge._checker(ignore_prefix_filter)


command = _commands.command
on = _commands.on


async def execute(message: str | MessageChain, session: Session | None = None):
    res = await le.post(CommandExecute(message, session))
    return res.value if res else None


class CommandsConfig(BasicConfModel):
    block: bool = model_field(default=True, description="是否阻断消息传播")
    need_notice_me: bool = model_field(default=False, description="是否需要通知我")
    need_reply_me: bool = model_field(default=False, description="是否需要回复我")
    use_config_prefix: bool = model_field(default=True, description="是否使用配置前缀")
    ignore_prefix_filter: str | None = model_field(
        default=None,
        description="前缀过滤条件，使用过滤器语法，默认为私聊消息不使用前缀",
    )


@niche("commands")
def command_plugin(_):
    metadata(
        "Commands Plugin",
        PluginRole.LIBRARY,
        ["RF-Tar-Railt <rf_tar_railt@qq.com>"],
        config=CommandsConfig,
    )
    logger = log.wrapper("[commands]")

    conf = plugin_config(CommandsConfig)
    _commands.block = conf.block
    _commands.judge.need_notice_me = conf.need_notice_me
    _commands.judge.need_reply_me = conf.need_reply_me
    _commands.judge.use_config_prefix = conf.use_config_prefix
    _commands.judge.ignore_prefix_checker = _commands.judge._checker(conf.ignore_prefix_filter)

    listen(MessageCreatedEvent, _commands.execute, propagators=[_commands.judge])

    async def _inspect(result: Arparma[MessageChain]):
        logger.debug(f"{result.origin.display()!r} parsed result: {result}")

    if log.levelno <= DEBUG_NO:
        sub = listen(CommandParse, _inspect)
    else:
        sub = None

    @listen(ConfigReload)
    def update(event: ConfigReload):
        nonlocal sub
        if event.scope == "basic":
            if event.key != "log":
                return
            if sub is not None:
                sub.dispose()
            if log.levelno <= DEBUG_NO:
                sub = listen(CommandParse, _inspect)
            else:
                sub = None
            return
        if event.key != ".commands":
            return
        new_conf = config_model_validate(CommandsConfig, event.value)
        _commands.block = new_conf.block
        _commands.judge.need_notice_me = new_conf.need_notice_me
        _commands.judge.need_reply_me = new_conf.need_reply_me
        _commands.judge.use_config_prefix = new_conf.use_config_prefix
        _commands.judge.ignore_prefix_checker = _commands.judge._checker(new_conf.ignore_prefix_filter)
        return True


__all__ = ["_commands", "config_commands", "Match", "Query", "execute", "CommandResult", "mount", "command", "on"]
