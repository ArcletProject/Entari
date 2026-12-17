from __future__ import annotations

import ast
import asyncio
import inspect
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import ModuleType
from typing import Any, Generic, TypeVar, cast
from typing_extensions import TypeIs
from weakref import finalize, proxy

from arclet.letoderea import (
    ExitState,
    Propagator,
    Scope,
    Subscriber,
    define,
    on,
    publish,
)
from arclet.letoderea.breakpoint import StepOut, step_out
from arclet.letoderea.effect import AsyncDisposable, Disposable
from arclet.letoderea.provider import Provider, ProviderFactory, TProviders
from arclet.letoderea.publisher import Publisher, _publishers, filter_publisher
from arclet.letoderea.scope import RegisterWrapper, scope_ctx
from arclet.letoderea.utils import DisposableList, add_task
from creart import it
from launart import Launart, Service
from tarina import ContextModel
from tarina.tools import run_sync

from ..config.schema import add_schema_fragment, plugin_config_schema, purge_schema_fragments
from ..event.config import ConfigReload
from ..event.plugin import PluginLoadedFailed, PluginLoadedSuccess, PluginUnloaded
from ..exceptions import RegisterNotInPluginError, ReusablePluginError, StaticPluginDispatchError
from ..filter.parse import FilterPropagator, evaluate_disable
from ..logger import log
from .service import plugin_service

current_plugin: ContextModel[Plugin] = ContextModel("current_plugin")

T = TypeVar("T")
TS = TypeVar("TS", bound=Service)
R = TypeVar("R")


def _is_awaitable(o) -> TypeIs[Callable[..., Awaitable[Any]]]:
    return inspect.iscoroutinefunction(o)


def _make_scope(plugin: Plugin):
    @dataclass
    class PluginRegisterWrapper(RegisterWrapper):
        register_hooks: list[Callable[[Subscriber], Any]] = field(default_factory=list)
        _plugin: Plugin = field(default_factory=lambda plug=plugin: plug)

        def __call__(self, func: Callable, /) -> Subscriber:
            self._depth += 1
            self._plugin.validate(func)
            sub = super().__call__(func)
            for hook in self.register_hooks:
                hook(sub)
            return sub

    class PluginScope(Scope[PluginRegisterWrapper]):
        @classmethod
        def wrapper_class(cls):
            return PluginRegisterWrapper

    return PluginScope


class PluginDispatcher(Generic[T]):
    def __init__(self, plugin: Plugin, event: type, name: str | None = None):
        self.name = name
        self.publisher = filter_publisher(event) or define(event, name=name)
        self.plugin = plugin
        self._event = event
        self.providers: DisposableList[Provider[Any] | ProviderFactory] = DisposableList([])
        self.propagators: DisposableList[Propagator] = DisposableList([])
        self.register_hooks: DisposableList[Callable[[Subscriber], Any]] = DisposableList([])

    # fmt: off

    def waiter(self, event: type | None = None, providers: TProviders | None = None, priority: int = 15, block: bool = False) -> Callable[[Callable[..., R]], StepOut[R]]:  # noqa: E501
        if event is None:
            def decorator1(func: Callable[..., R], /) -> StepOut[R]:
                if isinstance(func, Subscriber):
                    return StepOut(func, priority, block)
                return step_out(self._event, func, providers=providers, priority=priority, block=block)
            return decorator1

        return step_out(event, providers=providers, priority=priority, block=block)

    def register(self, func: Callable[..., T] | None = None, *, priority: int = 16, providers: TProviders | None = None, propagators: list[Propagator] | None = None, once: bool = False, label: str | None = None):  # noqa: E501
        _providers = providers or []
        _propagators = propagators or []
        wrapper = self.plugin._scope.register(
            priority=priority, providers=[*self.providers, *_providers], propagators=[*self.propagators, *_propagators], once=once, publisher=self.publisher, label=label  # noqa: E501
        )
        wrapper.register_hooks.extend(self.register_hooks)
        if func:
            return wrapper(func)
        return wrapper

    def once(self, func: Callable[..., T] | None = None, *, priority: int = 16, providers: TProviders | None = None, propagators: list[Propagator] | None = None, label: str | None = None):  # noqa: E501
        if func:
            return self.register(
                func, priority=priority, providers=providers, propagators=propagators, once=True, label=label
            )
        return self.register(priority=priority, providers=providers, propagators=propagators, once=True, label=label)

    # fmt: on
    on = register
    handle = register

    def finish(self, value=None, block=True):
        if value is None:
            return ExitState.block if block else ExitState.stop
        if block:
            return ExitState.block.finish(value)
        return ExitState.stop.finish(value=value)

    def __call__(self, func):
        return self.register(label=self.name)(func)


class PluginRole(Enum):
    NORMAL = "normal"
    """普通插件，适用于大多数场景，具有完整的生命周期和功能支持"""
    UTILITY = "utility"
    """工具插件，适用于提供辅助功能的插件，可能不具有完整的生命周期支持，一般也不会被其他插件直接依赖"""
    LIBRARY = "library"
    """库插件，适用于提供公共功能的插件，通常不具有生命周期支持，但可以被其他插件依赖"""
    COMPLEX = "complex"
    """复杂插件，适用于具有复杂功能和生命周期的插件，可能需要特殊的处理和支持"""


@dataclass
class PluginMetadata:
    name: str
    """插件名称"""
    role: PluginRole = PluginRole.NORMAL
    """插件角色，用于区分插件的功能定位，便于用户理解和管理"""
    author: list[str | dict] = field(default_factory=list)
    """插件作者"""
    version: str | None = None
    """插件版本"""
    license: str | None = None
    """插件许可证"""
    urls: dict[str, str] | None = None
    """插件链接"""
    description: str | None = None
    """插件描述"""
    icon: str | None = None
    """插件图标 URL"""
    readme: str | None = None
    """插件 README"""
    classifier: list[str] = field(default_factory=list)
    """插件分类"""
    requirements: list[str] = field(default_factory=list)
    """插件依赖"""
    config: Any | None = None
    """插件配置模型"""


@dataclass(slots=True)
class PluginInspect:
    nodes: ast.Module
    dump: str


@dataclass
class Plugin:
    id: str
    module: ModuleType

    subplugins: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    is_static: bool = False
    path: str = field(init=False)
    uid: str | None = None
    _inspect: PluginInspect | None = field(default=None, repr=False)
    _metadata: PluginMetadata | None = None
    _is_disposed: bool = False
    _services: dict[str, Service] = field(init=False, default_factory=dict)
    _config_key: str = field(init=False)
    _extra: dict[str, Any] = field(default_factory=dict, init=False)  # extra metadata for inspection
    _apply: Callable[[Plugin], Any] | None = field(default=None, init=False, repr=False)
    _sys_entry: Any = field(default=None, init=False, repr=False)
    """本插件在 sys.modules 中登记的条目（代理对象），用于卸载时仅移除自身登记"""
    staged: bool = field(default=False, repr=False, kw_only=True)
    """由加载器标记的暂存事务成员，不能从 current_plugin 推断"""

    @property
    def reusable(self) -> bool:
        return self.uid is not None and self.uid != ""

    @property
    def available(self) -> bool:
        return not self._is_disposed

    @staticmethod
    def current() -> Plugin:
        try:
            return current_plugin.get()  # type: ignore
        except LookupError:
            raise LookupError("no plugin context found") from None

    @property
    def metadata(self) -> PluginMetadata | None:
        return self._metadata

    @metadata.setter
    def metadata(self, value: PluginMetadata):
        self._metadata = value
        if value.readme and re.fullmatch(r"(?i:readme)\.(?i:md|markdown)", value.readme.strip()):
            readme_path = Path(self.module.__file__ or "").parent / value.readme.strip()
            try:
                value.readme = readme_path.read_text(encoding="utf-8")
            except Exception as e:
                log.plugin.error(f"failed to read readme file {readme_path}: {e!r}")
                value.readme = None
        if value.config and (
            value.config.__doc__ is None or value.config.__doc__.startswith(f"{value.config.__name__}(")
        ):
            value.config.__doc__ = value.description or value.name

    def __post_init__(self):
        if not hasattr(self.module, "__plugin__"):
            setattr(self.module, "__plugin__", self)
        uid_index = self.id.rfind("@")
        self.path = self.id[:uid_index] if uid_index != -1 else self.id
        self.uid = self.id[uid_index + 1 :] if uid_index != -1 else None
        is_staged = self.staged or (self.id in plugin_service.plugins and not self.id.startswith("$"))
        if is_staged:
            # 原子重载暂存：暂存期间新建的插件全部先入 _staged，promote 时再整体切换
            self._scope = _make_scope(self).of(f"{self.id}@staging")
            self._scope.disable()
            plugin_service._staged[self.id] = self  # type: ignore
            # 暂存插件与同 id 的存活插件必须分开记录绑定，promote 时整体替换
            plugin_service._staged_bindings[self.id] = []
        else:
            self._scope = _make_scope(self).of(self.id)
            plugin_service.plugins[self.id] = self  # type: ignore
        self.effect = self._scope.effect
        self._config_key = self.config.pop("$path", self.id.lstrip("$"))
        if filter_expr := self.config.get("$filter", ""):
            self._scope.propagators.append(FilterPropagator(filter_expr))
        if "$disable" in self.config and isinstance(self.config["$disable"], str):

            async def _check_reload(event: ConfigReload):
                if event.scope == "basic":
                    self.check_disable()

            sub = on(ConfigReload, _check_reload)
            self.collect(sub.dispose)

        self.is_static = self.config.pop("$static", False)
        if self.id not in plugin_service._keep_values:
            plugin_service._keep_values[self.id] = {}
        if self.path not in plugin_service.referents:
            plugin_service.referents[self.path] = set()
        if self.path not in plugin_service.references:
            plugin_service.references[self.path] = set()
        plugin_service._unloaded.discard(self.id)
        finalize(self, self.dispose, is_cleanup=True)

    def register_schema(
        self,
        path: str | tuple[str, ...] = "",
        fragment: dict | type | Callable[[dict], dict] | None = None,
        *,
        replace: bool = False,
    ) -> None:
        """注册作用于本插件配置的 schema 片段"""
        add_schema_fragment(self._config_key, path, fragment, replace, self.id)

    def config_schema(self, config_key: str | None = None, ref_root: str = "/") -> dict[str, Any]:
        """获取插件配置模型的 JSON Schema

        Args:
            config_key (str, optional): 本插件的配置键。
            ref_root (str, optional): JSON Schema $ref 的根路径，默认为 "/"。
        """
        return plugin_config_schema(self, config_key, ref_root=ref_root)  # type: ignore

    def exec_apply(self):
        if not self._apply:
            return
        log.plugin.trace(f"applying plugin <y>{self.id!r}</y>")
        token = current_plugin.set(self)
        if not self.is_static:
            token1 = scope_ctx.set(self._scope)
        try:
            self._apply(self)
            if self.id in plugin_service._subplugined:
                log.plugin.trace(f"sub-plugin <r>{self.id!r}</r> fully applied")
            else:
                log.plugin.success(f"plugin <blue>{self.id!r}</blue> fully applied")
            publish(PluginLoadedSuccess(self.id))
        except (ImportError, RegisterNotInPluginError, StaticPluginDispatchError, ReusablePluginError) as e:
            log.plugin.error(f"failed to load plugin <blue>{self.id!r}</blue>: {e.args[0]}")
            self.dispose(rollback=True)
            publish(PluginLoadedFailed(self.id, e))
            raise
        except Exception as e:
            log.plugin.exception(f"failed to load plugin <blue>{self.id!r}</blue> caused by {e!r}", exc_info=e)
            self.dispose(rollback=True)
            publish(PluginLoadedFailed(self.id, e))
            raise
        finally:
            current_plugin.reset(token)
            if not self.is_static or "token1" in locals():
                scope_ctx.reset(token1)  # type: ignore

    @property
    def is_available(self) -> bool:
        return self._scope.available

    def enable(self):
        if self._scope.available:
            return
        self._scope.enable()
        if "$disable" in self.config and isinstance(self.config["$disable"], bool):
            self.config.pop("$disable", None)
        if self.subplugins:
            subplugs = [i.removeprefix(self.id)[1:] for i in self.subplugins]
            subplugs = (subplugs[:3] + ["..."]) if len(subplugs) > 3 else subplugs
            log.plugin.trace(f"enabling sub-plugin <r>{', '.join(subplugs)}</r> of <y>{self.id}</y>")
            for subplug in self.subplugins:
                if subplug not in plugin_service.plugins:
                    continue
                plugin_service.plugins[subplug].enable()
        for ret in plugin_service.referents[self.path].copy():
            if ret not in plugin_service.plugins:
                continue
            plugin_service.plugins[ret].enable()
        log.plugin.debug(f"plugin <y>{self.id}</y> enabled")
        if plugin_service.status.blocking:
            tasks = set()
            for serv in self._services.values():
                plugin_service.service_waiter.assign(serv.id)
                try:
                    it(Launart).add_component(serv)
                    t = add_task(serv.status.wait_for("prepared"))
                    t.add_done_callback(tasks.discard)
                    tasks.add(t)
                except ValueError:
                    pass
            return tasks

    def disable(self):
        if not self._scope.available:
            return set()
        if self.subplugins:
            subplugs = [i.removeprefix(self.id)[1:] for i in self.subplugins]
            subplugs = (subplugs[:3] + ["..."]) if len(subplugs) > 3 else subplugs
            log.plugin.trace(f"disabling sub-plugin <r>{', '.join(subplugs)}</r> of <y>{self.id}</y>")
            for subplug in self.subplugins:
                if subplug not in plugin_service.plugins:
                    continue
                plugin_service.plugins[subplug].disable()
        for ret in plugin_service.referents[self.path].copy():
            if ret not in plugin_service.plugins:
                continue
            plugin_service.plugins[ret].disable()
        tasks = set()
        if (t := self._clean_service()) is not None:
            t.add_done_callback(tasks.discard)
            tasks.add(t)
        self._scope.disable()
        if "$disable" not in self.config or isinstance(self.config["$disable"], bool):
            self.config["$disable"] = True
        log.plugin.debug(f"plugin <y>{self.id}</y> disabled")
        return tasks

    def check_disable(self):
        if "$disable" not in self.config:
            if not self._scope.available:
                return self.enable()
            return
        if isinstance(self.config["$disable"], bool):
            if self.config["$disable"] and self._scope.available:
                return self.disable()
            if not self.config["$disable"] and not self._scope.available:
                return self.enable()
            return
        # eval expr
        try:
            ans = evaluate_disable(self.config["$disable"])
        except Exception as e:
            log.plugin.error(f"failed to evaluate disable expression for plugin <y>{self.id}</y>: {e!r}")
            return

        if ans and self._scope.available:
            return self.disable()
        if not ans and not self._scope.available:
            return self.enable()
        return

    def collect(self, *disposes: Disposable | AsyncDisposable):
        """收集副作用回收函数"""
        for dispose in disposes:
            self._scope.effect(lambda: dispose)
        return self

    def restore(self):
        """回收所有副作用"""
        return self._scope._effect_manager.dispose()

    def _clean_service(self):
        manager = it(Launart)

        def _gen(service: Service):
            for serv in manager.components.values():
                if service.id in serv.required:
                    yield from _gen(serv)
            yield service

        _services = [s for serv in self._services.values() for s in _gen(serv)]
        if not _services:
            return

        async def _clean_one(service: Service):
            if not manager.task_group:
                return
            plugin_service.service_waiter.clear(service.id)
            if service.id not in manager.task_group.sideload_trackers:
                return
            try:
                tracker = manager.task_group.sideload_trackers[service.id]
                manager.remove_component(service)
                await asyncio.wait([tracker, add_task(service.status.wait_for("finished"))])
            except (ValueError, KeyError):
                pass

        async def _clean(services: list[Service]):
            if not manager.task_group:
                return
            await asyncio.gather(*(_clean_one(serv) for serv in services))

        return add_task(_clean(_services))

    def dispose(self, *, is_cleanup: bool = False, replacing: bool = False, rollback: bool = False):
        """拆卸插件

        replacing=True 表示是重载插件下的卸载（reload_plugin/reload_subplugin）
        rollback=True 表示是加载失败后的回滚，不级联停用其它存活插件
        """
        if not is_cleanup and self.is_static:
            # static plugin can only be disposed in cleanup phase
            return
        # staged plugin shares position with same-id live plugin, must check identity:
        # during reload, the new plugin with same id is already in _staged,
        # if check by id it will mistakenly treat the old plugin as staged
        _was_staged = plugin_service._staged.get(self.id) is self
        # 暂存树中止时 subplugins 会在下面被清空，先记下本事务的子插件 id
        _staged_sids = [self.id, *self.subplugins] if _was_staged else []
        # do not change the unloaded flag of live plugin
        if not _was_staged:
            plugin_service._unloaded.add(self.id)
        if self._is_disposed:
            return
        purge_schema_fragments(self.id)
        if not self.id.startswith("$") and self.id not in plugin_service._subplugined:
            log.plugin.debug(f"disposing plugin <y>{self.id}</y>")
        self._is_disposed = True
        tasks = set()
        if (t := self._clean_service()) is not None:
            t.add_done_callback(tasks.discard)
            tasks.add(t)
        self._services.clear()
        # only remove if entry in sys.modules is self._sys_entry
        _entry = sys.modules.get(self.module.__name__)
        if self._sys_entry is None or _entry is self._sys_entry:
            sys.modules.pop(self.module.__name__, None)
        delattr(self.module, "__plugin__")
        if self.subplugins:
            subplugs = [i.removeprefix(self.id)[1:] for i in self.subplugins]
            subplugs = (subplugs[:3] + ["..."]) if len(subplugs) > 3 else subplugs
            log.plugin.trace(f"disposing sub-plugin <r>{', '.join(subplugs)}</r> of <y>{self.id}</y>")
            for subplug in self.subplugins:
                if _was_staged:
                    # 暂存树中止：只拆本事务新建的子插件，同 id 的旧子插件仍在 plugins 中
                    if staged := plugin_service._staged.get(subplug):
                        tasks.update(staged.dispose(is_cleanup=is_cleanup, replacing=replacing, rollback=rollback))
                    # 只清理真正新建子插件的归属映射；旧子插件的映射必须保留
                    if subplug not in plugin_service.plugins:
                        plugin_service._subplugined.pop(subplug, None)
                    continue
                if subplug not in plugin_service.plugins:
                    if subplug in plugin_service._staged:
                        tasks.update(
                            plugin_service._staged[subplug].dispose(
                                is_cleanup=is_cleanup, replacing=replacing, rollback=rollback
                            )
                        )
                    else:
                        plugin_service._subplugined.pop(subplug, None)
                    continue
                try:
                    tasks.update(
                        plugin_service.plugins[subplug].dispose(
                            is_cleanup=is_cleanup, replacing=replacing, rollback=rollback
                        )
                    )
                    plugin_service._subplugined.pop(subplug, None)
                except Exception as e:
                    log.plugin.error(f"failed to dispose sub-plugin <r>{subplug}</r> caused by {e!r}")
                    plugin_service.plugins.pop(subplug, None)
            self.subplugins.clear()
        if not is_cleanup and not _was_staged:
            publish(PluginUnloaded(self.id))
        if not is_cleanup and not _was_staged and not replacing:
            for ref in plugin_service.references.pop(self.path):
                if ref not in plugin_service.plugins:
                    continue
                if ref in plugin_service._unloaded:
                    continue
                strip_ref = ref
                if ref.rfind("@") != -1:
                    strip_ref = ref[: ref.rfind("@")]
                if strip_ref not in plugin_service.referents:
                    continue
                if self.id not in plugin_service.referents[strip_ref]:
                    continue
                plugin_service.referents[strip_ref].remove(self.id)
                if not plugin_service.referents[strip_ref] and strip_ref not in plugin_service._direct_plugins:
                    # if no more referents, remove it
                    try:
                        tasks.update(plugin_service.plugins[ref].dispose(is_cleanup=is_cleanup, rollback=rollback))
                    except Exception as e:
                        log.plugin.error(f"failed to dispose referent plugin <r>{ref}</r> caused by {e!r}")
                        plugin_service.plugins.pop(ref, None)
            if not rollback:
                # bindings-only 依赖方在卸载时同样需要停用，否则 A 永久卸载后其持有僵尸绑定继续运行
                _dependents = set(plugin_service.referents[self.path])
                _dependents.update(plugin_service.dependents_of(self.path, ensure=True))
                for ret in _dependents:
                    if ret not in plugin_service.plugins:
                        continue
                    if (
                        ret in plugin_service._subplugined
                        and self.id in plugin_service._subplugined
                        and plugin_service._subplugined[ret] == plugin_service._subplugined[self.id]
                    ):
                        continue
                    tasks.update(plugin_service.plugins[ret].disable())
        tasks.update(self._scope.dispose())
        self._scope.propagators.clear()
        if not _was_staged:
            plugin_service.bindings.pop(self.id, None)
        if rollback and self.id in plugin_service._subplugined:
            parent_id = plugin_service._subplugined.pop(self.id, None)
            parent = plugin_service.plugins.get(parent_id) if parent_id else None
            if parent is not None and not parent._is_disposed and self.id in parent.subplugins:
                parent.subplugins.remove(self.id)
        # 暂存插件的 id 与存活插件相同，只能从 _staged 移除，不可删除 plugins 中的存活插件
        if _was_staged:
            plugin_service._staged.pop(self.id, None)
            # 暂存加载失败/中止时丢弃整棵新树的临时绑定
            for sid in _staged_sids:
                plugin_service._staged_bindings.pop(sid, None)
            # 仅移除本事务新建子插件的归属；同 id 的旧子插件仍在运行，映射必须保留
            if self.id not in plugin_service.plugins:
                plugin_service._subplugined.pop(self.id, None)
        elif self.id in plugin_service.plugins:
            del plugin_service.plugins[self.id]
        else:
            plugin_service._staged.pop(self.id, None)
        del self.module
        del self._inspect
        return tasks

    def dispatch(self, event, name: str | None = None):
        if self.is_static:
            raise StaticPluginDispatchError("static plugin cannot dispatch events")
        return PluginDispatcher(self, event, name=name)

    # fmt: off

    def use(self, pub: str | Publisher, func: Callable[..., Any] | None = None, *, priority: int = 16, providers: TProviders | None = None, propagators: list[Propagator] | None = None, label: str | None = None):  # noqa: E501
        if self.is_static:
            raise StaticPluginDispatchError("static plugin cannot use events by `Plugin.use`")
        if isinstance(pub, str):
            pid = pub.replace("::", "entari.event/")
        elif isinstance(pub, Publisher):
            pid = pub.id
        else:
            raise TypeError(f"invalid publisher type: {type(pub)}")
        if pid not in _publishers:
            raise LookupError(f"no publisher found: {pid}")
        disp = PluginDispatcher(self, _publishers[pid].target)
        if func:
            return disp.register(
                func=func, priority=priority, providers=providers, propagators=propagators, label=label
            )
        return disp.register(priority=priority, providers=providers, propagators=propagators, label=label)

    # fmt: on

    def validate(self, func):
        if isinstance(func, Subscriber):
            func = func.callable_target
        if func.__module__ != self.module.__name__:
            if func.__module__.startswith("arclet.entari"):
                return
            if "__plugin__" in func.__globals__ and func.__globals__["__plugin__"] is self:
                return
            raise RegisterNotInPluginError(func, self.module, self.id)

    def proxy(self):
        return proxy(self.module)

    def subproxy(self, sub_id: str):
        return proxy(plugin_service.plugins[sub_id].module)

    def service(self, serv: TS | type[TS]) -> TS:
        if self.reusable:
            raise ReusablePluginError("reusable plugin cannot provide services")
        if isinstance(serv, type):
            serv = serv()
        self._services[serv.id] = serv
        if plugin_service.status.blocking and self.is_available:
            it(Launart).add_component(serv)
            plugin_service.service_waiter.assign(serv.id)
        return serv

    def restore_kept_state(self):
        """重载后将保持的模块级可变对象重新绑定到模块 dict"""
        for kept in plugin_service._keep_values.get(self.id, {}).values():
            if kept.module_attr:
                self.module.__dict__[kept.module_attr] = kept.obj

    def niche(self, label: str, config: dict[str, Any] | None = None):
        """创建一个隔离的子插件，子插件的生命周期与父插件绑定

        子插件统一平级挂载在顶层插件下；在子插件上调用时回溯到顶层父插件。
        """
        sub_id = f"{self.id}.{label}"
        if sub_id in plugin_service.plugins or sub_id in plugin_service._staged:
            raise ValueError(f"sub-plugin {sub_id} already exists")

        parent = self
        while parent.id in plugin_service._subplugined:
            parent_id = plugin_service._subplugined[parent.id]
            next_parent = plugin_service._staged.get(parent_id) or plugin_service.plugins.get(parent_id)
            if next_parent is None or next_parent is parent:
                break
            parent = next_parent

        def wrapper(func: Callable[[Plugin], Any], /):
            subplug = Plugin(
                sub_id,
                ModuleType(sub_id),
                config=self.config.copy() if config is None else config,
                staged=self.staged,
            )
            setattr(subplug.module, "__plugin__", subplug)
            setattr(func, "__plugin__", subplug)
            setattr(subplug.module, "__file__", func.__code__.co_filename)
            subplug._apply = func
            parent.subplugins.append(sub_id)
            plugin_service._subplugined[sub_id] = parent.id
            return subplug

        return wrapper


class KeepingVariable(Generic[T]):
    def __init__(self, obj: T, dispose=None, module_attr=None):
        self.obj = obj
        self._dispose = None
        self.module_attr = module_attr
        if hasattr(self.obj, "dispose"):
            _dispose = self.obj.dispose.__func__  # type: ignore
            if _is_awaitable(_dispose):
                self._dispose = _dispose
            else:
                self._dispose = run_sync(_dispose)
        elif dispose is not None:
            if _is_awaitable(dispose):
                self._dispose = dispose
            else:
                self._dispose = run_sync(dispose)
        try:
            setattr(self.obj, "__keeping__", True)
        except AttributeError:
            pass

    async def dispose(self):
        if self._dispose:
            await self._dispose(self.obj)
        del self.obj


# fmt: off
def keeping(id_: str, obj: T | None = None, obj_factory: Callable[[], T] | None = None, dispose: Callable[[T], None] | Callable[[T], Awaitable[None]] | None = None, module_attr: str | None = None) -> T:  # noqa: E501
# fmt: on
    if not (plug := current_plugin.get(None)):
        raise LookupError("no plugin context found")
    if id_ not in plugin_service._keep_values[plug.id]:
        if obj is None and obj_factory is None:
            raise ValueError("Either `obj` or `obj_factory` must be provided")
        _obj = obj_factory() if obj_factory else obj
        plug._extra.setdefault("kept_variables", []).append(id_)
        plugin_service._keep_values[plug.id][id_] = KeepingVariable(cast(T, _obj), dispose, module_attr)  # type: ignore
    return plugin_service._keep_values[plug.id][id_].obj  # type: ignore
