"""独立插件的公开接口。导入声明不触发入口扫描或 QQ 装配。"""

from stellar.core.contracts import (
    PLUGIN_API_VERSION,
    MCPResources,
    PluginContext,
    PluginHandler,
    PluginMessage,
    PluginPattern,
    PluginReply,
    PluginResult,
    PluginSpec,
    PluginTimeout,
    PluginTurn,
)

__all__ = [
    "PLUGIN_API_VERSION",
    "MCPResources",
    "PluginContext",
    "PluginHandler",
    "PluginMessage",
    "PluginPattern",
    "PluginReply",
    "PluginResult",
    "PluginSpec",
    "PluginTimeout",
    "PluginTurn",
]
