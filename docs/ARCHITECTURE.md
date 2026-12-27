# 架构

## 定位

`AmiyaBot-Stellar` 是一个**薄**的 QQ 机器人：本体只做「收消息 → 跑 Agent 循环 → 发消息」。
领域知识全部来自外部 MCP 服务，推理全部来自 LLM（OpenAI 兼容接口或 Gemini 原生接口）。

这个定位决定了两条设计取舍：

- **不内置业务知识**。加一个干员查询能力不需要改代码，只要 MCP 服务端多暴露一个工具。
- **可注入**。LLM / 工具 / 回复通道都是 `Protocol`，离线测试换成假实现即可跑，不需要 QQ 凭据。

## 术语

| 词 | 指什么 |
|---|---|
| MCP 知识库 | 外部 MCP 服务提供的游戏资料（干员、材料、关卡、公开招募）。本文说「知识库」都指它 |
| 群记忆 | `groupkb` 段。把一个群里「聊过什么」归纳成带时间的条目，只存归纳结果。控制台里在「群聊管理」右栏按群查看 |
| 群风格 | `style` 段。只学一个群「怎么说」，不学「说什么」 |
| 被点名 | @ 机器人、私聊、引用机器人的消息、在群里叫名字。这几类走完整 Agent |
| 旁听 | 收到群里没点名的消息，放进缓冲，不直接回 |
| 主动接话 | 旁听后按规则决定要不要插一句。代码与日志里叫 `join` |
| 话轮 | 一个人连发的几条消息合并成的一段话。旁听按话轮评估，不逐条判断 |
| 模型预设 | `profiles.items[]`：一套模型参数，不含「谁用它」 |
| 角色组合 | `profiles.role_presets[]`：一套模型搭配，每个角色指向一个模型预设 |
| 群绑定 | `profiles.bindings[]`：群 → 一套角色组合 |

## 分层

依赖方向单向，**禁止反向 import**：

```
core  ←  config / integrations / persona  ←  agent / stickers / plugins / conversation  ←  gateway / app / __main__
```

| 层 | 目录 | 职责 | 允许依赖 |
|---|---|---|---|
| 契约与基础设施 | `core/` | Protocol、dataclass、异常树、日志格式 | **仅标准库** |
| 配置 | `config/` | YAML 读取、一次性汇总校验、热重载 | `core` |
| 外部对接 | `integrations/` | LLM、MCP、TTS、联网搜索、QQ 框架 | `core` |
| 角色 | `persona/` | 人设文本加载 | `core` |
| 决策 | `agent/` | 多轮工具调用循环、提示词拼装 | `core` + `config` |
| 表情库 | `stickers/` | 群表情的收集、学习、候选、群统计与持久化 | `core` + `config` |
| 插件宿主 | `plugins/` | 可信入口、服务、事件、命令与限时会话 | `core` + `config` |
| 会话 | `conversation/` | 触发判定、旁听、记忆、分片、编排 | 除装配层外均可 |
| 装配 | `gateway.py` / `app.py` / `__main__.py` | 依赖注入、事件注册、生命周期 | 全部 |

### 红线：框架依赖被隔离在胶水层

允许 `import amiyabot` 的只有两处：`integrations/qq/` 整个包（纯翻译层），
以及装配层的 `gateway.py` / `app.py` / `__main__.py`。

原因：`import amiyabot` 会连带 `jieba` / `Pillow` / `playwright` / `peewee` / `pymysql`。
一旦泄漏到核心层，离线测试就必须装齐这些重依赖，「无 QQ 凭据也能验证」直接失效。

两个机器化守卫（`tests/test_isolation.py`）：

1. 静态扫描：胶水层之外出现 `import amiyabot` 即失败；
2. 运行时校验：干净子进程导入其 `CORE_MODULES` 列出的核心模块后，`sys.modules` 不含 `amiyabot*` 或 `PIL`。

### 为什么 `gateway.py` 不在 `integrations/qq/` 里

`QQBotGateway` 必须同时拿到会话层（Pipeline / 旁听 / 票据）和适配器（通道 / 键盘），
它是「向上知道业务、向下知道框架」的接线处。放进集成层会让 `integrations → conversation`
成为反向依赖，所以它和 `app.py` 同属装配层，只是一个管平台、一个管全局。

## 模块

```
src/stellar/
├── core/
│   ├── contracts.py     Protocol / dataclass，唯一契约来源
│   ├── errors.py        异常树 + 用户可读文案
│   ├── billing.py       永久追加的 API 费用 JSONL、价格快照与聚合
│   ├── wire.py          HTTP 报文采集：URL / 状态 / 头 / 体（凭据打码、体积截断）
│   ├── journal.py       回复记录：环形缓冲 + 可选 JSONL 归档 + 统计聚合
│   ├── accounts.py      群归属账号映射：记录与持久化群 → 账号 id（控制台按账号切换）
│   ├── chatlog.py       群聊聊天记录：按群环形缓冲 + 可选 JSONL 归档（控制台聊天窗口）
│   └── logging.py       日志格式：补 session_key / stage、框架重复输出去重、内存日志环
├── config/
│   ├── models.py        pydantic 模型：默认值、约束、界面说明（Field 的 description）
│   ├── loader.py        只读 config.yaml，一次性汇总校验
│   ├── groupconfig.py   分群覆盖：data/group-config 多段读写、乐观锁版本与自调节状态
│   ├── blocklist.py     分群屏蔽名单：data/group-block（ignore / drop 两档）
│   └── reload.py        保存后的热重载：哪些字段原地生效、哪些要重启
├── integrations/
│   ├── llm.py           OpenAI Chat Completions 客户端（tools / tool_calls / 图片 / 重试）
│   ├── anthropic.py     Anthropic Messages 客户端（/v1/messages）
│   ├── responses.py     OpenAI Responses 客户端（/v1/responses）
│   ├── gemini.py        Gemini 原生协议客户端（generateContent）
│   ├── media.py         图片下载 → data URL、结果预热（失败不抛）
│   ├── websearch.py     DeepSeek 搜索/抓取 → 本地工具会话（超时/重试/配额/SSRF）
│   ├── group_tune.py    本群发言倾向自调节内置工具（0–1 抽象档位 + 群约束 + 冷却）
│   ├── tts.py           语音合成：DeepSeek、Amiya-TTS（GPT-SoVITS）、IndexTTS-2.5
│   ├── sticker_render.py  Pillow：表情首帧与感知指纹
│   ├── composite.py     把内置工具会话与 MCP 会话拼成一个 ToolProvider
│   ├── mcp/client.py    MCP 会话、工具发现、断线拆组重连、代理旁路
│   ├── mcp/resources.py 插件共用的具名 HTTP 资源与条件缓存
│   └── qq/              框架胶水（按职责四分，全部 import amiyabot）
│       ├── channel.py   回复通道 + 按钮事件回应
│       ├── chain.py     正文 / @ / 内联键盘的构造
│       ├── state.py     群维度配置探测与缓存
│       ├── groupinfo.py 群名称 / 群档案 / 在群状态解析与缓存 + 多账号目录路由（控制台展示）
│       └── payload.py   事件体归一化
├── agent/
│   ├── agent.py         多轮工具调用循环 + 各类降级
│   ├── pool.py          按群选择 Agent（默认组合 / 群绑定链 / 默认模型兜底）
│   ├── prompt.py        提示词拼装（稳定段 / 本轮段，人设 + 风格 + 事实 + 流程 + 按钮）
│   └── tools.py         工具命名 / 去重 / schema 转换 / 回填映射
├── stickers/
│   ├── model.py         表情记录、封闭词表与标签清洗
│   ├── store.py         索引 / 黑名单 / 群统计与原子落盘
│   ├── collect.py       动画表情附件、去重、配额与后台收集
│   ├── learn.py         单飞多模态打标与熔断
│   ├── picker.py        群候选排序、缓存与意图解析
│   └── service.py       运行时与控制台门面
├── plugins/
│   ├── __init__.py      独立包使用的公开契约
│   ├── runtime.py       授权入口、依赖激活与级联停用
│   ├── context.py       单次激活持有的服务、注册、任务与清理动作
│   └── dispatch.py      只读匹配、命令执行、本人等待与群独占
├── conversation/
│   ├── memory.py        会话键 + 滑动窗口 + TTL/LRU
│   ├── reply.py         文本归一 / 长文分片 / 图片剥离 / 按钮指令解析
│   ├── trigger.py       四态判定、隐性 @、前缀（纯数据）
│   ├── payload.py       图片附件与引用内容解析（纯数据）
│   ├── at.py            @ 归属复核与降级（纯数据）
│   ├── interaction.py   按钮回调（INTERACTION_CREATE）解析（纯数据）
│   ├── tickets.py       按钮票据：归属用户 + 有效期（纯数据）
│   ├── control.py       群级静默期（被 @ 说「闭嘴」之后）
│   ├── ambient.py       旁听参与闸门与重导出门面（store / watcher 拆在同目录）
│   ├── ambient_store.py 旁听数据结构、缓冲窗口与合并后台落盘
│   ├── ambient_watcher.py  旁听 debounce 调度与接话执行
│   ├── chat_channel.py  回复通道装饰器：把发出去的群消息抄进聊天记录
│   ├── judge.py         灰区判官：放行之后、调模型之前的一次二分类
│   ├── style.py         群风格采样 / 归纳 / 注入
│   ├── groupkb.py       群记忆：采样 / 归纳 / 检索 / 注入
│   ├── pipeline.py      单条消息编排与内置命令门面
│   ├── pipeline_ambient.py  主动接话、观察跳过记录与旁听上下文拼装
│   └── pipeline_helpers.py  纯辅助函数、SessionGate 与 ConcurrencyLimiter
├── persona/
│   ├── amiya.md         人设长提示词（外置，改语气只改这里）
│   └── loader.py        读取 + 缓存 + 兜底
├── webui/               控制台（标准库 http.server；前端是入库的 Vue 3 + Naive UI 静态资源）
│   ├── server.py        HTTP 服务、状态核心与 YAML 解析缓存
│   ├── groups_api.py    群聊管理页接口（群配置 / 观察状态 / 聊天记录 / 自调节撤销 / 屏蔽）
│   ├── profiles_api.py  模型配置页接口（预设 / 角色组合 / 连通测试）
│   ├── stickers_api.py  表情包与音色管理页接口
│   ├── logs_api.py      运行日志页接口（内存日志环 / 日志文件尾读）
│   ├── chat_image.py    群聊图片代理：只允许 QQ 图床、不跟随跳转、限大小
│   ├── schema.py        字段表：分组、标签、控件类型（默认值、约束与说明文字取自 config/models.py）
│   ├── yamlpatch.py     文本级补丁：改值不丢注释
│   ├── probe.py         模型配置页「测试连接」的连通性探测
│   └── assets/          index.html、css/、js/（core.js、app.js、views/）、vendor/
├── gateway.py           QQ 侧装配根（建 Bot、注册 handler、启停）
├── app.py               全局装配根（依赖注入、生命周期）
└── __main__.py          CLI 入口
```

「纯数据」标记的模块不碰事件循环、不碰网络，因此可以在离线用例里直接覆盖分支。

## 一次群消息的处理

```
QQ 平台
  │  payload
  ▼
gateway.py        解析 payload / @ 归属复核
  │  RequestContext
  ▼
trigger.py        四态判定：direct / mention / ambient / ignore
  │
  ├─ 通过屏蔽检查的插件命中 ──► plugins/dispatch.py ──► 回复通道，结束本轮
  │
  ├─ 其余有效群消息 ──► style.py    采样计数；满 N 条后台归纳（不阻塞本条）
  │                   ├► groupkb.py  入记忆缓冲；攒够条数或话题结束后台归纳（不阻塞本条）
  │                   └► stickers/   收集正文里的动画表情附件（后台下载）
  │
  ├─ ambient ──► ambient.py    入旁听缓冲，等话轮结束再评估（见 BEHAVIOR.md）
  │
  └─ direct / mention
        ▼
     SessionGate（同会话串行，保上下文顺序）
        ▼
     ConcurrencyLimiter（全局槽位，保上游配额）
        ▼
     memory.py        取历史窗口
        ▼
     style.py         取该群风格块（只读内存；没学够就是 None）
        ▼
     groupkb.py       取该群记忆块（本地检索；不相关就是 None）
        ▼
     agent.py         多轮：LLM → tool_calls → MCP → 回填 → 再 LLM
        ▼
     reply.py         归一 → 剥图片链接 → 剥按钮指令 → 分片
        ▼
     Channel.send()   文字一条、图片一条（出锁之后）
```

**两道闸门的顺序不能反**：会话锁在外、全局槽位在内。反过来时，一个用户连发 8 条会先占满
8 个全局槽位，其中 7 个卡在同一个会话锁上空转，其他会话全部收到「人多了」。

**发图在两道闸之外**：卡片图由服务端按需渲染，耗时长，占着槽位会让整台机器人陪等。

**每一步都留一条记录**：`Pipeline.handle` 用 `core/journal.py` 开一条记录，收尾时入库。
记录分两层：

- **摘要字段**（`inbound` / `context` / `agent` / `outbound`）：列表、过滤与统计读它，
  形状固定；
- **事件流 `trace`**：按发生顺序排的完整链路。每个事件是
  `{t, stage, event, level, summary, data}`——`t` 是相对收到消息的毫秒偏移，
  `stage` 取自 `recv` / `gate` / `queue` / `context` / `prompt` / `agent` / `llm` /
  `tool` / `judge` / `post` / `send` / `memory` / `timing` / `error` / `done`，`data` 是这一步的输入输出。
  单事件 data 上限 `DATA_LIMIT`，单条记录的事件总量上限 `TRACE_BYTES`（超出只丢 data、留摘要），
  事件条数上限 `TRACE_LIMIT`。

读者先看 `trace` 里 warn 以上事件定位断点，再回摘要字段做聚合。`Agent` 不直接依赖记录：
它只接受一个 `TraceSink` 回调（`core/contracts.py`），由 `Pipeline` 绑到当前记录上。
`context.messages` 存最后一次请求实际发出的消息快照（含工具回填），用来核对「模型到底看到了什么」。
记录是旁路，写入失败只 warn，不影响回复。

聊天记录（`core/chatlog.py`）是另一条旁路，服务的是人眼而不是排障：网关把收到的群消息
抄进去，回复通道外面的 `ChatLogChannel` 把发出去的消息抄进去（文本分片、图片、语音、
表情四条出口都经过同一个 `send`，所以在通道层抄一次就够）。它按群保留最近若干条，
控制台「群聊管理 → 聊天记录」读同一份内存；与旁听缓冲的区别是：旁听用单调时钟、
窗口只有几分钟，聊天记录用墙上时间、带昵称与图片、@ 名单、引用块、管理标记与合并转发条目，
落盘也只为了重启后还能翻。合并转发的解析会合并「整段重复两遍」的平台形态（4 条变 8 条），
迁移旧归档时同样走一遍。@ 名单里**没有机器人自己**：官方行为下机器人不进 mentions，
所以网关在 `at_bot` 单列一项（该群 `ambient.names[0]`）——否则群里「@别人显示、@机器人不显示」。
机器人发言会带上这次回复的记录 id（`RequestContext.reply_record_id`），控制台点气泡
就按它打开抽屉里的链路详情——详情组件 `views/record_detail.js` 与「回复记录」页共用。

「群聊管理」里的群风格与群记忆读的是组件自己的 `snapshot()`（内存里的档案 + 当前配置），
由装配根以 `PageSource` 注入，控制台不反向 import 会话层。重置按钮走组件自身的
`reset()`，与群里 `/memory reset`、`/style reset` 是同一条路径。

## 核心契约

全部定义在 `core/contracts.py`，改外部集成前先看这里，不要在实现里另造结构。

| Protocol | 职责 | 实现 |
|---|---|---|
| `LLMClient` | `complete(messages, tools, ...)` → `LLMResponse` | `integrations/llm.py`（OpenAI）、`anthropic.py`（Anthropic）、`responses.py`（Responses）、`gemini.py`（Gemini） |
| `TraceSink` | 一次运行的事件出口（Agent / 判官），实现必须同步且不抛异常 | `Pipeline` 绑到当前记录上 |
| `ToolProvider` | `open_sessions()` 建会话、`list_tools()` 发现工具、`probe()` 启动探活 | `integrations/mcp/client.py`（MCP）、`integrations/composite.py`（拼内置工具） |
| `PluginContext` / `PluginTurn` | 服务依赖、资源、命令和续轮 | `plugins/context.py` / `plugins/dispatch.py` |
| `PluginDispatcher` | 只读匹配、执行、查询独占状态 | `plugins/dispatch.py` |
| `MCPResources` | 按服务名读取数据和图片 | `integrations/mcp/resources.py` |
| `ToolSession` | `call(name, args)` → `ToolResult`，run-scoped | 同上 |

`LLMResponse.wire` 与 `ToolResult.wire` 是**原始报文**：LLM 是 HTTP 级（方法 / URL / 状态 /
头 / 体），MCP 是 JSON-RPC 级（地址 / 方法 / 参数 / 结果）——SDK 拿不到的那一层不编造。
采集在 `core/wire.py`：凭据打码、URL 去查询串、单 body 截断，重试只留最后一次的完整报文。
| `ReplyChannel` | `send(ctx, text, images, ..., sticker)`、`send_chunks(...)` | `integrations/qq/channel.py` |
| `InteractionResponder` | 按钮事件回应与回复 | 同上 |
| `TTSClient` | 把一段文字合成为 wav 字节，失败返回 `None` | `integrations/tts.py` |
| `ImageFetcher` / `ImagePrefetcher` | 入向图片转 data URL / 出向图片预热 | `integrations/media.py` |
| `StickerRenderer` | 表情首帧与感知指纹 | `integrations/sticker_render.py` |

数据对象：`ChatMessage`、`ToolCall`、`ToolSpec`、`ToolResult`、`LLMResponse`、`RequestContext`、
`Button`、`ProbeReport`、`FaceEmoji`、`StickerFingerprint`、`PluginSpec`、`PluginMessage`、`PluginReply`。

日志只从 `core/logging.py` 取。用户可读文案按用途各有一个位置，不在函数体里另写：

| 文案 | 位置 |
|---|---|
| 顶替空正文的占位文本 | `core/contracts.py`（`AT_ONLY_TEXT` 等） |
| 通知类反馈（命令回执、按钮过期） | `conversation/pipeline.py` 顶部的常量区 |
| 表情学习状态 | `core/errors.py` 的 `STICKER_LEARN_*` |

**异常不进对话**：`_reply_error` 只记日志与回复记录，不向群里发任何兜底句。
兜底句会被另一个机器人接话形成循环，对真人也只是噪音；模型没给出内容时同样保持沉默。

## 关键决策

| 决策 | 原因 |
|---|---|
| MCP 会话 run-scoped：每次提问新建一组，结束即关 | 断线只需在本次调用内重建，不阻塞其他会话；也不会在进程里留一堆长连接 |
| 工具名 / 参数名一律运行时 `list_tools()` 获取 | 服务端升级后参数改名时，硬编码会静默失败 |
| 联网搜索做成「本地工具会话」而不是新 MCP 服务 | 官方是两个原始 JSON 接口，包 MCP 只会多一个进程和一跳网络；而 `ToolSession` 本来就够用，Agent 与注册表零改动 |
| `kb_ok` 与 `web_ok` 分开算 | 搜索能用不等于知识库数据查得到。混成一个标志时，知识库挂了会让模型以为数值仍可核实 |
| 工具清单按 `tools_cache_ttl_s`（默认 60s）跨会话缓存 | 每条消息重拉是一次固定的往返开销，而 schema 基本不变 |
| 群记忆用本地关键词检索，不做向量库、不做工具调用 | 一个群几百条记忆，中文二元组足够；向量库换来依赖与一个额外失败点，工具调用则多一轮计费、还会在无关问题上试探 |
| 群记忆与群风格分成两个模块、两份档案 | 一个学「怎么说」、一个记「说过什么」；混在一起时淘汰与注入的节奏会互相拖累，安全闸也不同（风格拦脏话，记忆还要拦个人信息） |
| 提示词拆成「稳定段 + 本轮段」两条 system 消息 | 上下文缓存按前缀命中：日期、群风格、群记忆、群近况、表情菜单每轮都变，留在 system 开头会让整段历史永远吃不到缓存。`_TRUTH_BLOCK` / `_FLOW_BLOCK` 跟着本轮段走，保住「群风格 < 群记忆 < 事实约束」的优先级 |
| 模型配置用「Agent 副本 + 按群路由」而不是每次换 LLM 参数 | 模型客户端、`llm_cfg`（超时/重试/思考档位）与提示词是一起用的；拆开传会把状态散到四处。副本共享工具提供方、并发闸门与记忆，只有模型账号不同 |
| 配置字段的默认值、约束与界面说明只在 `config/models.py` 定义 | 控制台字段表（`webui/schema.py`）从 pydantic 模型读取这三样，新增字段不需要在别处再抄一遍说明 |
| 任何异常都给用户一句人话 | 文案集中在 `core/errors.py`，日志带 `session_key` + `stage` 便于定位 |

## 扩展点

| 想做的事 | 改哪里 |
|---|---|
| 接一个新的 MCP 服务 | `config.yaml` 加一条 `mcp.servers[]`，代码零改动 |
| 添加可选玩法或共享服务 | 在独立 Python 包声明 [插件入口](PLUGINS.md)，由宿主装配 |
| 加内置命令（不烧 token） | `conversation/pipeline.py` 的命令分支 + `tests/test_pipeline.py` |
| 加一个内置工具（不走 MCP） | 在 `integrations/` 写一个实现 `ToolSession` 的类，装配根塞进 `CompositeToolProvider`；`Agent` 不用改 |
| 加一种触发方式 | `conversation/trigger.py`（保持纯数据），在 `gateway.py` 只做取字段 |
| 换 LLM 供应商 | `config.yaml` 的 `llm` 段（`provider` + `api_key` / `model`）；私有字段走 `llm.extra_body` |
| 加一个配置字段 | 在 `config/models.py` 的对应段加字段，用 `Field(description=...)` 写界面说明；在 `webui/schema.py` 的对应段加一行控件声明 |
| 改说话语气 | `persona/amiya.md`（不要动 `prompt.py`） |
| 改群风格适应（阈值 / 学什么 / 什么时候注入） | `conversation/style.py` + `config.yaml` 的 `style` 段（见 BEHAVIOR.md §11） |
| 改群记忆（归纳时机 / 检索 / 注入预算） | `conversation/groupkb.py` + `config.yaml` 的 `groupkb` 段（见 BEHAVIOR.md §13） |
| 改群表情（收集 / 学习 / 候选 / 发送） | `stickers/` + `config.yaml` 的 `stickers` 段（见 STICKER.md）；发送闸门在 `conversation/pipeline.py` |
| 改事实约束 / 工具流程 / 输出格式 | `agent/prompt.py` |
