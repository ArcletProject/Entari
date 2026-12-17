from typing import Literal

from arclet.letoderea import make_event


@make_event(name="entari.event/plugin/loaded_success")
class PluginLoadedSuccess:
    plugin_id: str


@make_event(name="entari.event/plugin/loaded_failed")
class PluginLoadedFailed:
    plugin_id: str
    error: Exception | None = None
    """若没有异常信息，说明该插件加载失败的原因是插件不存在。"""


@make_event(name="entari.event/plugin/unloaded")
class PluginUnloaded:
    plugin_id: str


@make_event(name="entari.event/module_reload")
class ModuleReload:
    target: str
    """重载目标：插件 id 或上游模块名"""
    kind: Literal["plugin", "upstream"]
    reason: str
    """重载原因：config / auto_reload / upstream / cascade / manual 等"""
    success: bool
    error: Exception | None = None
    affected: tuple[str, ...] = ()
    """上游模块重载时，受该模块影响的插件 id 列表"""
