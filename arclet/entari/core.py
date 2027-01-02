import asyncio
import os
import signal
import sys
from collections.abc import Iterable, Sequence
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Literal, get_args

import arclet.letoderea as le
from arclet.alconna import Alconna
from arclet.alconna import config as alconna_config
from arclet.letoderea import EVENT, Contexts, Param, Provider, ProviderFactory, UnresolvedRequirement, global_providers
from arclet.letoderea.context import shared_suppliers
from arclet.letoderea.scope import Scope, configure
from arclet.letoderea.subscriber import SUBSCRIBER, Depend, get_params
from creart import it
from graia.amnesia.builtins.aiohttp import AiohttpClientService
from graia.amnesia.builtins.memcache import MemcacheService
from launart import Launart, Service, any_completed
from satori import Channel, LoginStatus
from satori.client import App
from satori.client.account import Account
from satori.client.config import Config, WebhookInfo, WebsocketsInfo
from satori.client.protocol import ApiProtocol
from satori.model import EmojiObject, Event, Friend, Guild, Login, Member, MessageObject, Role, User
from tarina.generic import generic_isinstance, get_origin, is_optional

from .config import BasicConfModel, EntariConfig
from .config.action import config_model_validate
from .config.model import LogInfo
from .const import (
    ITEM_ACCOUNT,
    ITEM_ALCONNA,
    ITEM_CHANNEL,
    ITEM_EMOJI_OBJECT,
    ITEM_FRIEND,
    ITEM_GUILD,
    ITEM_LOGIN,
    ITEM_MEMBER,
    ITEM_MESSAGE_CONTENT,
    ITEM_MESSAGE_ORIGIN,
    ITEM_MESSAGE_REPLY,
    ITEM_OPERATOR,
    ITEM_ORIGIN_EVENT,
    ITEM_ROLE,
    ITEM_SESSION,
    ITEM_USER,
)
from .event.api import SendResponse
from .event.base import MessageCreatedEvent, event_parse
from .event.config import ConfigModify, ConfigReload
from .event.lifespan import AccountUpdate, Ready
from .localdata import local_data, update_localdata
from .logger import apply_log_save, enable_rich_except, log
from .message import MessageChain
from .plugin import Plugin, get_plugins, load_plugin, niche, plugin_config, requires
from .plugin.apply import handle_config_modify
from .plugin.model import PluginMetadata, PluginRole
from .plugin.service import plugin_service
from .session import EntariProtocol, Session


def to_signal(value: str | int) -> signal.Signals:
    if isinstance(value, str):
        try:
            return signal.Signals[value.upper()]
        except KeyError:
            value = int(value)

    return signal.Signals(value)


class ApiProtocolProvider(Provider[ApiProtocol]):
    async def __call__(self, context: Contexts):
        if account := context.get(ITEM_ACCOUNT):
            return account.protocol


class SessionProviderFactory(ProviderFactory):
    class _SessionProvider(Provider[Session]):
        def __init__(self, target_type: type | None):
            super().__init__()
            self.target_type = target_type

        async def __call__(self, context: Contexts):
            if ITEM_SESSION in context and isinstance(context[ITEM_SESSION], Session):
                sess = context[ITEM_SESSION]
                if self.target_type and not generic_isinstance(sess.event, self.target_type):
                    return
                return sess

    def validate(self, param: Param):
        if get_origin(param.annotation) is Session:
            args = get_args(param.annotation)
            return self._SessionProvider(args[0] if args else None)
        if is_optional(param.annotation, Session):
            args = get_args(get_args(param.annotation)[0])
            return self._SessionProvider(args[0] if args else None)


class AccountProvider(Provider[Account]):
    async def __call__(self, context: Contexts):
        if ITEM_ACCOUNT in context:
            return context[ITEM_ACCOUNT]
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].account


class OperatorProvider(Provider[User]):
    priority = 10

    def validate(self, param: Param):
        return param.name == "operator" and super().validate(param)

    async def __call__(self, context: Contexts):
        if ITEM_OPERATOR in context:
            return context[ITEM_OPERATOR]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].operator
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.operator


class UserProvider(Provider[User]):
    async def __call__(self, context: Contexts):
        if ITEM_USER in context:
            return context[ITEM_USER]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].user
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.user


class MessageProvider(Provider[MessageObject]):
    async def __call__(self, context: Contexts):
        if ITEM_MESSAGE_ORIGIN in context:
            return context[ITEM_MESSAGE_ORIGIN]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].message
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.message


class ChannelProvider(Provider[Channel]):
    async def __call__(self, context: Contexts):
        if ITEM_CHANNEL in context:
            return context[ITEM_CHANNEL]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].channel
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.channel


class GuildProvider(Provider[Guild]):
    async def __call__(self, context: Contexts):
        if ITEM_GUILD in context:
            return context[ITEM_GUILD]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].guild
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.guild


class MemberProvider(Provider[Member]):
    async def __call__(self, context: Contexts):
        if ITEM_MEMBER in context:
            return context[ITEM_MEMBER]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].member
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.member


class RoleProvider(Provider[Role]):
    async def __call__(self, context: Contexts):
        if ITEM_ROLE in context:
            return context[ITEM_ROLE]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].role
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.role


class EmojiProvider(Provider[EmojiObject]):
    async def __call__(self, context: Contexts):
        if ITEM_EMOJI_OBJECT in context:
            return context[ITEM_EMOJI_OBJECT]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].emoji
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.emoji


class LoginProvider(Provider[Login]):
    async def __call__(self, context: Contexts):
        if ITEM_LOGIN in context:
            return context[ITEM_LOGIN]
        if ITEM_ORIGIN_EVENT in context:
            return context[ITEM_ORIGIN_EVENT].login
        if ITEM_SESSION in context:
            return context[ITEM_SESSION].event.login


class MessageContentProvider(Provider[MessageChain]):
    priority = 30

    async def __call__(self, context: Contexts):
        return context.get(ITEM_MESSAGE_CONTENT)


class FriendProvider(Provider[Friend]):
    async def __call__(self, context: Contexts):
        if ITEM_FRIEND in context:
            return context[ITEM_FRIEND]


class AlconnaProvider(Provider[Alconna]):
    priority = 20

    async def __call__(self, context: Contexts):
        if ITEM_ALCONNA in context:
            return context[ITEM_ALCONNA]


global_providers.extend(
    [
        ApiProtocolProvider(),
        SessionProviderFactory(),
        AccountProvider(),
        OperatorProvider(),
        UserProvider(),
        MessageProvider(),
        ChannelProvider(),
        GuildProvider(),
        MemberProvider(),
        RoleProvider(),
        LoginProvider(),
        MessageContentProvider(),
        FriendProvider(),
        EmojiProvider(),
        AlconnaProvider(),
    ]
)


@shared_suppliers.append
async def session_supplier(context: Contexts):
    if ITEM_SESSION in context:
        return
    if ITEM_ORIGIN_EVENT in context and ITEM_ACCOUNT in context:
        session = Session(context[ITEM_ACCOUNT], context[EVENT])
        if ITEM_MESSAGE_CONTENT in context:
            session.elements = context[ITEM_MESSAGE_CONTENT]
        if ITEM_MESSAGE_REPLY in context:
            session.reply = context[ITEM_MESSAGE_REPLY]
        context[ITEM_SESSION] = session


class RecordConfig(BasicConfModel):
    to_me_only: bool = False
    """是否仅记录提及 Bot 自己的消息"""
    record_send: bool = False
    """是否记录发送的消息"""
    short_message: bool = False
    """是否在日志中使用简短的消息内容"""


@niche("record_message")
def record(plg: Plugin):
    plg.metadata = PluginMetadata(
        "记录消息",
        PluginRole.UTILITY,
        [{"name": "RF-Tar-Railt", "email": "rf_tar_railt@qq.com"}],
        description="将收到[和发出]的消息打印在日志中",
        config=RecordConfig,
    )
    cfg = plugin_config(RecordConfig)

    # fmt: off

    @le.on(MessageCreatedEvent, priority=0)
    async def log_msg(event: MessageCreatedEvent, is_notice_me: bool = False, is_reply_me: bool = False):
        if cfg.to_me_only and not is_notice_me and not is_reply_me:
            return
        if "guild.plain" in event.login.features or not event.guild or (event.guild and event.guild.id == event.channel.id):  # noqa: E501
            scene = f"[{event.channel.name or event.channel.id}" + (f"({event.channel.id})]" if event.channel.name else "]")  # noqa: E501
        else:
            scene = f"[{event.guild.name or event.guild.id}" + (f"({event.guild.id})" if event.guild.name else "") + f" / {event.channel.name or event.channel.id}" + (f"({event.channel.id})]" if event.channel.name else "]")  # noqa: E501
        if cfg.short_message:
            content = event.content.display()
        else:
            content = event.message.content
        log.message.info(f"{scene} {event.member.nick if event.member and event.member.nick else (event.user.name or event.user.id)}({event.user.id}) -> {content!r}")  # noqa: E501

    if cfg.record_send:

        @le.on(SendResponse)
        async def log_send(event: SendResponse):
            if event.session:
                ev = event.session.event
                if not ev.channel:
                    ev.channel = Channel(event.channel)
                if "guild.plain" in ev.login.features or not ev.guild or (ev.guild and ev.guild.id == ev.channel.id):  # noqa: E501
                    scene = f"[{ev.channel.name or ev.channel.id}" + (f"({ev.channel.id})]" if ev.channel.name else "]")  # noqa: E501
                else:
                    scene = f"[{ev.guild.name or ev.guild.id}" + (f"({ev.guild.id})" if ev.guild.name else "") + f" / {ev.channel.name or ev.channel.id}" + (f"({ev.channel.id})]" if ev.channel.name else "]")  # noqa: E501
                log.message.info(f"{scene} <- {event.message.display()!r}")
            else:
                log.message.info(f"[{event.channel}] <- {event.message.display()!r}")

    # fmt: on


class Entari(App):
    id = "entari.service"

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None):
        return cls.from_config(EntariConfig.load(path))

    @classmethod
    def from_config(cls, config: EntariConfig | None = None):
        if not config:
            config = EntariConfig.instance
        ignore_self_message = config.basic.ignore_self_message
        log_level = config.basic.log.level
        skip_req_missing = config.basic.skip_req_missing
        external_dirs = config.basic.external_dirs
        configs = []
        for conf in config.basic.network:
            if conf.type in ("websocket", "websockets", "ws"):
                configs.append(WebsocketsInfo(**conf.dump()))
            elif conf.type in ("webhook", "wh", "http"):
                configs.append(WebhookInfo(**conf.dump()))
        return cls(
            *configs,
            log_level=log_level,
            ignore_self_message=ignore_self_message,
            skip_req_missing=skip_req_missing,
            external_dirs=external_dirs,
            rich_error=config.basic.log.rich_error,
            gen_schema=config.basic.schema,
        )

    def __init__(
        self,
        *configs: Config,
        log_level: str | int = "INFO",
        ignore_self_message: bool = True,
        skip_req_missing: bool = False,
        external_dirs: Sequence[str | os.PathLike[str]] | None = None,
        rich_error: bool = False,
        gen_schema: bool = False,
    ):
        from . import __version__

        configure(skip_req_missing=skip_req_missing)
        super().__init__(*configs, default_api_cls=EntariProtocol)
        if not hasattr(EntariConfig, "instance"):
            EntariConfig.load()
        alconna_config.command_max_count = EntariConfig.instance.basic.cmd_count
        log.set_level(log_level)
        log.short_level = EntariConfig.instance.basic.log.short_level
        if rich_error:
            enable_rich_except()
        if ".localdata" in EntariConfig.instance.plugin:
            update_localdata(EntariConfig.instance.plugin[".localdata"])
        self._log_save_dispose = lambda: None
        if EntariConfig.instance.basic.log.save:
            if EntariConfig.instance.basic.log.save is True:
                self._log_save_dispose = apply_log_save(local_data._get_base_log_dir())
            else:
                self._log_save_dispose = apply_log_save(
                    log_dir=local_data._get_base_log_dir(),
                    rotation=EntariConfig.instance.basic.log.save.rotation,
                    compression=EntariConfig.instance.basic.log.save.compression,
                    colorize=EntariConfig.instance.basic.log.save.colorize,
                )
        log.core.info(f"Entari <b><c>version {__version__}</c></b>")
        log.ignores.update(EntariConfig.instance.basic.log.ignores)
        log.core.debug(f"Log level set to <y><c>{log_level}</c></y>")
        log.core.debug(f"Config loaded from <m>{EntariConfig.instance.path}</m>: <w>{EntariConfig.instance.data}</w>")
        self.ignore_self_message = ignore_self_message
        self.register(self.handle_event)
        self.lifecycle(self.account_hook)
        self._ref_tasks = set()
        self.gen_schema = gen_schema

        le.on(ConfigReload, self.reset_self, priority=0)
        le.on(ConfigModify, handle_config_modify, priority=0)

        self._path_scale = ()
        _external = [str(Path(d).resolve()) for d in external_dirs or []]
        if _external:
            sys.path.extend(_external)
            self._path_scale = (len(sys.path) - len(_external), len(sys.path))
            log.core.debug(f"Added external dirs: {_external}")

    @property
    def config(self):
        return EntariConfig.instance

    def reset_self(self, scope, key, value):
        if scope != "basic":
            return
        if key == "log_level":
            log.set_level(value)
            log.core.debug(f"Log level set to <y><c>{value}</c></y>")
        elif key == "log":
            new_conf = config_model_validate(LogInfo, value)
            log.set_level(new_conf.level)
            log.core.debug(f"Log level set to <y><c>{new_conf.level}</c></y>")
            log.ignores.clear()
            log.ignores.update(new_conf.ignores)
            self._log_save_dispose()
            if new_conf.save:
                if new_conf.save is True:
                    self._log_save_dispose = apply_log_save(local_data._get_base_log_dir())
                else:
                    self._log_save_dispose = apply_log_save(
                        local_data._get_base_log_dir(),
                        new_conf.save.rotation,
                        new_conf.save.compression,
                        new_conf.save.colorize,
                    )
        elif key == "ignore_self_message":
            self.ignore_self_message = value
        elif key == "network":
            for conn in self.connections:
                it(Launart).remove_component(conn)
            self.connections.clear()
            for conf in value:
                if conf["type"] in ("websocket", "websockets", "ws"):
                    self.apply(WebsocketsInfo(**{k: v for k, v in conf.items() if k != "type"}))
                elif conf["type"] in ("webhook", "wh", "http"):
                    self.apply(WebhookInfo(**{k: v for k, v in conf.items() if k != "type"}))
            for conn in self.connections:
                it(Launart).add_component(conn)
        elif key == "cmd_count":
            alconna_config.command_max_count = value
        elif key == "external_dirs":
            log.core.warning("External dirs cannot be changed at runtime, ignored.")
        elif key == "schema":
            self.gen_schema = value

    @property
    def cache(self):
        return it(Launart).get_component(MemcacheService).cache

    @property
    def http(self):
        return it(Launart).get_component(AiohttpClientService).session

    def on_message(self, priority: int = 16):
        return le.on(MessageCreatedEvent, priority=priority)

    def ensure_manager(self, manager: Launart):
        self.manager = manager
        manager.add_component(plugin_service)
        manager.add_component(MemcacheService())

        requires(*(entry.module for entry in entry_points(group="entari.plugin")))
        requires(*EntariConfig.instance.prelude_plugin)
        for plug in EntariConfig.instance.prelude_plugin_names:
            load_plugin(plug, prelude=True)
        plugins = EntariConfig.instance.plugin_names
        requires(*plugins)

        for plug in plugins:
            load_plugin(plug)

        for entry in entry_points(group="entari.plugin"):
            if entry.name not in plugins and entry.module not in plugin_service.plugins:
                load_plugin(entry.module)

        le.on(Ready, self._generate_schema, priority=0)

    def _generate_schema(self):
        if self.gen_schema and EntariConfig.instance.path.exists():
            EntariConfig.instance.generate_schema(get_plugins())

    async def handle_event(self, account: Account, event: Event):
        try:
            ev = event_parse(account, event)
            if self.ignore_self_message and isinstance(ev, MessageCreatedEvent) and ev.user.id == account.self_id:
                return
            await le.publish(ev)
            return
        except NotImplementedError:
            log.core.warning(f"received unsupported event {event.type}: {event}")

    async def account_hook(self, account: Account, state: LoginStatus):
        await le.publish(AccountUpdate(account, state))

    async def launch(self, manager: Launart):
        for conn in self.connections:
            manager.add_component(conn)

        async with self.stage("preparing"):
            ...

        async with self.stage("blocking"):
            await any_completed(
                manager.status.wait_for_sigexit(),
                *(conn.status.wait_for("blocking-completed") for conn in self.connections),
            )

        async with self.stage("cleanup"):
            for account in self.accounts.values():
                await self.account_update(account, LoginStatus.OFFLINE)
            self.accounts.clear()
            if tasks := Scope.root().dispose():
                await asyncio.gather(*tasks)

    def run(
        self,
        manager: Launart | None = None,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        stop_signal: Iterable[signal.Signals] = (signal.SIGINT, signal.SIGTERM),
    ):
        le.utils.set_event_loop(it(asyncio.AbstractEventLoop))
        _stop_signal = list(stop_signal)
        try:
            _stop_signal.extend(to_signal(x) for x in self.config.basic.stop_signals)
            _stop_signal = list(set(_stop_signal))
        except Exception as e:
            log.core.warning(f"Failed to parse stop signals from config {self.config.basic.stop_signals}: {e!r}")
        if not _stop_signal:
            log.core.error("No valid stop signals found.")
            return
        super().run(manager, loop=loop, stop_signal=tuple(_stop_signal))
        if self._path_scale:
            del sys.path[self._path_scale[0] : self._path_scale[1]]
        if EntariConfig._inited and EntariConfig.instance._dirty and EntariConfig.instance.path.exists():
            EntariConfig.instance.save(apply_schema=self.gen_schema)
        log.core.info("Entari Shutdown.")

    @classmethod
    def current(cls):
        return it(Launart).get_component(cls)


class EntariProvider(Provider[Entari]):
    priority = 1

    async def __call__(self, context: Contexts):
        return Entari.current()


class LaunartProvider(Provider[Launart]):
    priority = 10

    async def __call__(self, context: Contexts):
        return it(Launart)


class ServiceProviderFactory(ProviderFactory):
    priority = 10

    class _Provider(Provider[Service]):
        def __init__(self, origin: type[Service], serv_id: str | None = None, stage: str = "prepared"):
            super().__init__()
            self.origin = origin
            self.serv_id = serv_id
            self.stage = stage

        def validate(self, param: Param):
            anno = get_origin(param.annotation)
            return isinstance(anno, type) and issubclass(anno, self.origin)

        async def __call__(self, context: Contexts):
            launart = it(Launart)
            sub = f"{context[SUBSCRIBER].__repr__()[13:-1]}"
            serv_id = self.serv_id or self.origin.id
            try:
                service = launart.get_component(self.origin)
            except ValueError:  # Service not loaded yet
                await plugin_service.service_waiter.wait_for(serv_id)
                service = launart.get_component(self.origin)
            log.plugin.trace(f"<y>{sub}</y> waiting for service <w><u>{serv_id}</u></w> to <g>{self.stage!r}</g>")
            await service.status.wait_for(self.stage)  # type: ignore
            return service

    def validate(self, param: Param):
        anno = get_origin(param.annotation)
        serv_id = None
        stage = "prepared"
        for m in param.meta:
            if isinstance(m, OnStage):
                serv_id = m.serv_id
                stage = m.stage
            elif isinstance(m, str):
                if m in ("prepared", "blocking", "cleanup"):
                    stage = m
                else:
                    serv_id = m
        if isinstance(anno, type) and issubclass(anno, Service):
            return self._Provider(anno, serv_id, stage)
        if is_optional(param.annotation, Service):
            args = get_args(param.annotation)
            return self._Provider(args[0], serv_id, stage)


class OnStage(Depend):

    def __init__(self, serv_id: str | None = None, stage: Literal["preparing", "prepared", "blocking"] = "prepared"):
        self.serv_id = serv_id
        self.stage = stage
        super().__init__(self.__call__, False)

    async def __call__(self, context: Contexts):
        params = get_params(context)
        if "$depend_cache" not in context:
            context["$depend_cache"] = {}
        param = next((p for p in params if p.depend is self), None)
        if param is None:
            raise RuntimeError("Depend execute in a context without corresponding param.")
        prov = next((pro for pro in param.providers if isinstance(pro, ServiceProviderFactory._Provider)), None)
        if prov is None:
            raise UnresolvedRequirement(param.name, param.annotation, param.default, param.providers)
        prov.serv_id = self.serv_id or prov.serv_id
        prov.stage = self.stage
        return await prov(context)

    def fork(self, provider):
        return self


def on_stage(stage: Literal["preparing", "prepared", "blocking"] = "prepared", id: str | None = None) -> Any:
    return OnStage(id, stage)


global_providers.extend([EntariProvider(), LaunartProvider(), ServiceProviderFactory()])  # type: ignore
