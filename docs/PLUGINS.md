# 原生 Python 插件

Stellar 加载与宿主装在同一个 Python 环境中的可信插件。入口组是 `stellar.plugins`，
公开类型从 `stellar.plugins` 导入，当前 `PLUGIN_API_VERSION` 为 `1`。
插件在宿主进程内运行，拥有该进程的文件与网络权限。只安装经过审核的包，升级后重启。

## 跑通两个示例

在已安装当前版本 Stellar 的环境中，从仓库根目录安装[示例包](../examples/plugins/pyproject.toml)。

```bash
.venv/bin/python -m pip install --no-deps ./examples/plugins
```

在已有的 `config.yaml` 中填写以下段落并重启。使用 Docker 时把插件安装到派生镜像的
`/opt/venv` 中，运行时仍用原来的配置和数据卷。

```yaml
plugins:
  enabled: true
  items:
    demo-round:
      enabled: true
      options: {timeout_s: 30}
    demo-counter:
      enabled: true
```

[demo-counter](../examples/plugins/demo_counter.py) 提供进程内计数器。
[demo-round](../examples/plugins/demo_round.py) 依赖计数器，按以下顺序验证。

1. 在能收到全量消息的群里发「兔兔开始接龙」。也可 @ 机器人并发「开始接龙」。
2. 发起人回复「准备」。其他人的「准备」不会启动这局。
3. 群友依次报「1」「2」「3」。最后一位会看到自己的完成次数。
4. 再开一局，发「结束」或停止发言直到超时，普通消息恢复原有处理。

示例可以在 `ambient.enabled: false` 下运行。QQ 仅推送 @ 消息时，宿主收不到无 @ 的回答。
计数在重启或停用服务时清空。配置字段、账号和群白名单见 [配置说明](CONFIGURATION.md#plugins)。

## 声明入口

一个独立的 Python 发行包可注册多个入口。入口名、配置键和 `PluginSpec.name` 必须一致。
宿主只读取安装包元数据，并只为启用的名字调用 `load()`。

```toml
[project.entry-points."stellar.plugins"]
example-version = "my_package.version:plugin"
```

```python
from stellar.plugins import MCPResources, PluginContext, PluginSpec, PluginTurn

_COMMAND = "资源版本"
_REPLY = "资源版本为 {version}"


async def apply(ctx: PluginContext) -> None:
    resources: MCPResources = ctx.require("mcp")
    server = ctx.options.get("server", "amiya")

    async def version(turn: PluginTurn) -> str:
        doc = await resources.get_json(server, "/api/v1/version")
        return _REPLY.format(version=doc["version"])

    ctx.command(_COMMAND, version)


plugin = PluginSpec("example-version", apply, inject=("mcp",), version="1.0", api_version=1)
```

此例需要所选服务提供示例路径。入口文件只定义声明和函数，把实际初始化、注册与清理放在
`apply` 中。同步阻塞操作会卡住整个事件循环，耗时 I/O 请用异步接口或 `asyncio.to_thread`。

## 服务、事件与清理

| 接口 | 用法 |
|---|---|
| `ctx.name`、`ctx.options`、`ctx.data_dir` | 当前插件名、独立的参数副本、该插件的存储路径。需要落盘时自行调用 `mkdir(parents=True, exist_ok=True)` |
| `ctx.provide(name, obj)` | 在 `apply` 里注册非空服务。服务名跨插件唯一，建议带命名空间 |
| `PluginSpec(..., inject=("demo.counter",))` | 声明必需的服务。全部就绪后才调用 `apply`，通过 `ctx.require(name)` 取实例 |
| `ctx.on(event, listener)` | 在 `apply` 中注册异步监听器，接收一个参数 |
| `await ctx.emit(event, payload)` | 激活后按命令优先级依次通知，监听器异常只记日志。事件仅在当前进程有效 |
| `ctx.later(seconds, callback)`、`ctx.interval(seconds, callback)` | 返回取消函数。回调为无参异步函数。循环任务等上次完成后再计时 |
| `ctx.effect(cleanup)` | 登记无参同步或异步清理函数，例如 `ctx.effect(db.aclose)`。资源创建后立即登记 |

服务和命令在 `apply` 成功后生效。缺失依赖和循环依赖显示为 `waiting`。
入口缺失、重名、API 版本不兼容、注册冲突或初始化异常显示为 `failed`，其余插件继续启动。
`AppContext.plugins` 上的 `active`、`waiting`、`failed` 可查看当前状态，启动日志按 `plugin.lifecycle` 检索。

宿主可调用 `await runtime.disable(name)` 撤下插件及依赖它的全部消费者，先释放消费者。
`await runtime.enable(name)` 重新激活已获启动清单授权的入口，等待中的消费者自动恢复。
每次激活都会创建新 Context。关停或初始化失败时，宿主取消所持有的计时器和回调，
随后逆序执行清理函数。自行创建的后台任务也要通过 `effect` 登记取消与等待逻辑。
回调需要配合 asyncio 取消，避免吞掉 `CancelledError`。

## 命令和多轮会话

- `ctx.command(pattern, handler)` 在 `apply` 中注册。字符串精确匹配，编译后的正则用
  `fullmatch`。验证阶段只读声明，屏蔽和熔断通过后才执行。匹配优先级依次为本群独占、
  本人等待、点名命令。同类命令按 `priority` 从大到小，同级按清单顺序，再按注册顺序。
- `turn.message` 是只读的 `PluginMessage`。普通命令的 `text` 已剥离配置前缀和句首称呼。
  会话续轮的 `text` 使用剥离前缀后的原文 `original`，保留可能本身就是答案的称呼。
  另有账号、群或频道、发言人、消息 ID、昵称、管理员标记、点名标记与 @ 目标。
- `turn.wait_user(handler, timeout=30, match=...)` 只接同一账号、场景、会话下该用户的下一条匹配。
  可省略 `match` 以接收任意回答。未命中的消息继续正常分发。
- `turn.exclusive(handler, timeout=30)` 仅在群中可用，下一轮可由该群任何用户推进。
  每轮只能登记一个后续动作。回调需要继续等待时再次声明，直接返回即结束。
  同一等待位置的新登记会替换旧计时器。超时单位为秒，必须为有限正数。
- 两种等待都可传 `on_timeout`，它是无参异步函数，可返回回复。宿主先释放等待，再回调。
  超时回复沿用上一条消息作为发送锚点，仍受 QQ 被动回复窗口、群静默和屏蔽限制。
- 消息回调返回字符串、`PluginReply` 或 `None`。最后一种表示已处理且保持安静。
  `PluginReply` 支持 `text`、`images`（公网 URL 元组）、`local_image`（路径或字节）、
  `voice`（本地 WAV 路径）及 `at`。回复走原账号的发送通道。命中后不进 Agent 和学习链路。
  处理或发送异常会释放本轮会话，日志和回复记录保留错误类型，群里没有兜底回复。

同群消息串行执行，回调返回后释放锁，等待下一条期间不持锁。
宿主在内存中保留最近 4096 个已处理的消息标识，按账号和对话隔离，空 ID 不去重。
进程重启会清空会话和去重记录。需要持久化的发奖或扣款由服务插件用业务流水和事务保证幂等，
不能依赖事件监听器或内存去重完成结算。

## 共用 MCP 地址与素材

内建服务 `mcp` 复用 [mcp.servers](CONFIGURATION.md#mcp) 中已启用服务的地址、代理、
超时和鉴权配置。HTTP 连接按服务名延迟创建，独立于 Agent 的工具会话。
MCP 工具探测失败不会卸载数据插件。数据版本、领域模型与结果解析由使用方定义。

| 方法 | 用途 |
|---|---|
| `await resources.get_json(server, path)` | GET 后返回独立的 JSON 值 |
| `await resources.get_bytes(server, path)` | GET 原始字节，接受以 `/` 开头的服务路径或同源同前缀 URL |
| `await resources.get_asset(server, url)` | 只用于可信数据接口给出的素材链接。即使链接是公网地址，也仅取编码后的路径和查询串，向配置的服务请求 |

例如服务端点为 `https://host/prefix/mcp` 时，`/api/v1/version` 解析到
`https://host/prefix/api/v1/version`。已有部署前缀的路径不会重复拼接。禁止跟随重定向。
不要把用户输入的任意 URL 作为素材链接。图片可用 `PluginReply(local_image=await resources.get_asset(server, url))`
直接返回，宿主无需预先同步资源目录。

同一服务、同一 URL 的并发请求共用一次读取。取消单个等待者不会中断其他调用。
有 ETag 或 Last-Modified 时，每次复用前都发条件请求，收到 304 才复用旧内容。
`no-store` 响应不留存。单次解压后最多读取 16 MiB，进程内缓存最多 32 MiB 和 512 项，
按最近使用顺序淘汰。服务异常交给回调处理，宿主不会把错误响应当作素材。
