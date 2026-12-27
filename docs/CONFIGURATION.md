# 配置

## 唯一来源

**只有一份配置：`config.yaml`。** 不读 `.env`，也不被环境变量覆盖——同一个值只有一个来源，
排查时不用猜「到底哪一层生效」。

```bash
cp config.yaml.example config.yaml   # 首次：空模板 → 填 4 个必填项 + MCP 地址
```

`config.yaml` 含密钥，因此**不入库**（`.gitignore` 已排除）；仓库里提交的是空模板。
`tests/test_config.py::test_shipped_example_template_only_needs_filling` 锁着这条：
模板解析后必须只差 4 个必填项（QQ 两项 + 模型两项）与 `mcp.servers[0].url`，**别往模板里塞真实值**。

缺任何必填项时启动直接打印清单并以**退出码 2** 结束，不抛裸栈：

```text
✗ 配置校验失败，无法启动（AmiyaBot-Stellar）

缺失项（4）
  - secrets.qq_appid          QQ 机器人 AppID
  ...
```

除必填项与 MCP 地址外，其余字段都可以删（删了用内置默认值，日志里 warn 一次）。

## 段怎么排

文件按「填写频率」排序，配一件事不用跨段翻：

| 顺序 | 段 | 什么时候会打开它 |
|---|---|---|
| 1 | `secrets` | 只填一次：QQ 的 AppID / AppSecret |
| 2 | `llm` | **默认模型**：所有路由的最后一道网；换模型、换厂商、换 key、调思考档位 |
| 2.1 | `profiles` | **模型预设 + 角色组合 + 群绑定**：在控制台「模型配置 / 群聊管理」两页维护（可选；不配就全部走 `llm`） |
| 3 | `mcp` | 只填一次：知识库地址与鉴权 |
| 3.1 | `plugins` | 启用可信的原生插件并设置生效范围 |
| 4–5 | `web` / `tts` | 开可选外部服务时 |
| 6–9 | `bot` / `reply` / `images` / `media` | 调触发与输出形态 |
| 10 | `ambient` | 调「什么时候说话」。开口频率与时机按群配，见 §ambient |
| 11–12 | `style` / `groupkb` | 调「学不学群风格、记不记事」 |
| 13–17 | `agent` / `memory` / `concurrency` / `logging` / `webui` | 排障与容量 |
| 18 | `stickers` | 调群聊表情的收集、学习和发送 |

凭据跟着所属段落走：模型 key 在 `llm.api_key`、MCP 鉴权在 `mcp.auth_token`、搜索 key 在 `web.api_key`、语音 key 在 `tts.api_key`。
`secrets` 只剩 QQ 三项（它们没有别的段可归）。

## secrets

只放 QQ 开放平台的凭据。模型 / MCP / 搜索的密钥跟着所属段落走（`llm.api_key`、`mcp.auth_token`、
`web.api_key`）——配一件事只翻一处。

| 字段 | 必填 | 说明 |
|---|---|---|
| `qq_appid` | 是（单账号写法） | QQ 机器人 AppID；配了 `accounts` 时可省，默认镜像第一个账号 |
| `qq_client_secret` | 是（单账号写法） | QQ 机器人密钥（AppSecret），传给 `qq_global(client_secret=...)` |
| `qq_token` | 否 | 群机器人 v2 不需要，仅频道老协议使用 |
| `accounts[]` | 否 | 多机器人账号列表；非空时忽略上面的单账号字段，每个账号各起一个连接 |

`accounts[]` 每项：`id`（账号标识，留空取 `qq_appid`，必须唯一）、`name`（界面显示名，留空同
`id`）、`qq_appid`（必填）、`qq_client_secret`（必填）、`qq_token`（可选）。多个账号共用同一套
行为配置与模型配置；群配置与学习档案按群 id 区分，回复记录、聊天记录与控制台「群聊管理」的
账号切换按账号 id 归属。账号增删或凭据变化仍需重启（`secrets.*` 不热更）。

> 老配置把 `llm_api_key` / `llm_model` / `llm_base_url` / `llm_vision_model` / `mcp_auth_token` /
> `web_api_key` 写在这一段里也能启动：loader 会把它们抬到新位置并 warn 一次。
> 两边都填时以新位置为准（老值只提示、不覆盖）。落成新结构要手动把这几项挪到所属的段——
> 控制台只改值，不会移动字段。

## mcp

| 字段 | 默认 | 说明 |
|---|---|---|
| `auth_token` | 空 | 服务端启用 Bearer 鉴权时作为 `Authorization` 头；所有服务端共用一个 |
| `servers[].name` | `amiya` | 多服务端同名工具时的前缀来源，不能重名 |
| `servers[].enabled` | `true` | 全部停用视为配置非法 |
| `servers[].transport` | `streamable_http` | 目前只有这一种 |
| `servers[].url` | **无（必填）** | 唯一来源，必须 `http(s)://host:port/path`，缺了启动退出 2 |
| `servers[].timeout_ms` | `15000` | 单次工具调用超时，同时用于会话 read_timeout |
| `servers[].max_retry` | `3` | 建链失败 / 断线重连次数（0 = 不重试） |
| `servers[].tools_cache_ttl_s` | `60` | 工具清单缓存；排查「工具消失」时先设 0 |
| `servers[].use_env_proxy` | `false` | `false` 时以 `trust_env=False` 建链，**完全不读** `HTTP_PROXY` |
| `servers[].proxy` | 空 | 显式代理，优先于环境变量 |

**代理为什么默认关**：MCP 目标常是内网地址（如 `192.168.1.10`），走环境代理会被劫持返回 502。
日志里的 `proxy=off|env|explicit` 维度就是为此设计的——连不上时先看它。

## plugins

全局启动清单只在 `config.yaml` 中维护，变更后重启。插件在宿主进程内执行 Python 代码，
仅安装并启用可信包。全局和单项开关都开启时，宿主才会导入对应的 `stellar.plugins` 入口。
安装和试用见[原生插件](PLUGINS.md)。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `false` | 关闭时不扫描入口、不创建插件连接池 |
| `dir` | `data/plugins` | 每个插件获得此目录下与入口同名的子路径 |
| `timeout_s` | `30` | 初始化、单轮处理与发送、事件、定时回调和每项清理的超时，须为有限正数 |
| `items` | `{}` | 入口名到配置的映射。名称以小写字母或数字开头，允许小写字母、数字、点、下划线与连字符，最长 80 字符 |
| `items.<名称>.enabled` | `false` | 逐项授权。服务提供方也要单独启用 |
| `items.<名称>.accounts` | 不限 | 允许接收命令的机器人账号 ID 字符串列表 |
| `items.<名称>.groups` | 不限 | 允许接收命令的群 ID 字符串列表。设置后不接私聊和频道 |
| `items.<名称>.options` | `{}` | 只交给该插件的参数。访问 MCP 时沿用现有服务名 |

白名单取交集，空列表表示不接收消息。白名单只约束命令入口，服务与事件在进程内共享。
插件选项不会进入默认控制台表单，分群配置也不能授权载入新代码。

## llm（默认模型）

**这一段就是「默认模型配置」**：账号、模型名、端点、思考档位、重试、代理都在这里。
它在控制台「模型配置」页顶部的「默认模型配置」卡里编辑（点「编辑」），其他页面不显示这一段。
只有这一处能决定默认模型，模型预设不能替代它。控制台只放常用字段，
`retry_base_s` / `join_*` / `stop_sequences` / `extra_body` 等高级项仍可直接写 YAML。

| 字段 | 默认 | 说明 |
|---|---|---|
| `provider` | `openai` | `openai` / `anthropic` / `responses` / `gemini`；决定接口协议与默认端点（旧厂商名 `deepseek` / `doubao` / `astraflow_gemini` 会自动折叠） |
| `api_key` | **必填** | 大模型 API Key |
| `base_url` | 空 | 端点；留空用 `provider` 对应协议的默认地址（OpenAI/Anthropic/Responses 带 `/v1`、Gemini 带 `/v1beta`） |
| `model` | **必填** | 模型名，必须支持 function calling |
| `vision_model` | 空 | 读图或解析视频（含音频/视频媒体）时改用这个模型；**留空即复用 `model`** |
| `temperature` | `0.3` | 降低发散；开启思考后服务端会忽略它 |
| `max_tokens` | `0` | 0 = 不传，跟随服务端默认。**思考内容也计入**，设 1024 会让回复被切断 |
| `timeout_s` | `60` | 单次调用超时 |
| `max_retries` | `2` | 429 / 5xx / 连接失败 / 超时的额外尝试；4xx **永不重试** |
| `retry_base_s` | `0.5` | 指数退避基数（带 0.5~1.5 抖动） |
| `thinking` | 空 | `enabled` / `disabled`。由对应协议客户端按规范映射（OpenAI 如需私有 `thinking` 字段请写进 `extra_body`） |
| `reasoning_effort` | 空 | `low` / `high` / `max` |
| `join_thinking` / `join_reasoning_effort` | 空 | 主动接话单独覆盖；留空继承上面两项 |
| `stop_sequences` | 四个角色标记 | 命中即截断。默认 `\n\nAssistant:` / `\n\nUser:` / `\nAssistant:` / `\nUser:`——模型偶尔在短回复后续写下一轮对话。空列表 = 不传；最多取前 4 个 |
| `extra_body` | `{}` | 其它网关私有字段原样透传 |
| `proxy` | 空 | 出网代理，**只作用于 LLM**。必须带协议头；留空 = 直连，也不读 `HTTP_PROXY` / `HTTPS_PROXY` |
| `proxy_enabled` | `false` | 代理开关：**默认关**，填了地址也要打开才生效；换厂商只翻这个开关，不用删地址 |

`deepseek-flash` / 豆包主力模型原生支持图像（JPEG/PNG/GIF/WebP，data URL 或公网 URL，单图 ≤32MB），
所以 `vision_model` 是可选覆盖项，一般不用配。

**容器里指向宿主机代理要写 `host.docker.internal:7890`**：容器内的 `127.0.0.1` 是容器自己。
代理只给 LLM 一条链路：`mcp` / `web` / `images` 各有自己的 `use_env_proxy` / `proxy`，
默认全关（内网地址被代理劫持会 502），QQ 网关也不受影响。
配了 `llm.proxy` 并打开 `proxy_enabled` 才用它自建连接池并 `trust_env=False`，
进程环境变量不会再叠加进来；开关关掉时地址照旧保留，只是不生效。

### 思考档位

提示词遵循度不够时，可以把思考打开或加强。

取值是**硬约束**（`config/models.py::_EFFORT_ALIASES`）：

- OpenAI 格式只接受 `low / high / max`；`minimal / medium / xhigh / ultra` 是文档列出的别名，
  按官方映射表归一（→ low / high / high / max）；
- **`none` 会被拒绝**：那是 Anthropic 格式里「关闭思考」的写法，写进 `reasoning_effort` 会被
  服务端静默忽略，等于配了个假开关。想关思考用 `thinking: disabled`；
- 关闭思考时 `effort_for()` 会把强度一并置空。

**按场景分档**：`Agent.run(mode=...)` 通过 `llm.effort_for(mode)` 取档，`mode="join"` 走 `join_*`。
接话预算是 `ambient.budget_s`（默认 25s）：跟问答共用 `high` 会思考到超时后被静默丢弃。
要么把 `join_*` 降档，要么放大这个预算。

实现上的约定：

1. **厂商私有 `thinking` 字段走 `extra_body`**：OpenAI 协议保持标准 Chat Completions 格式；
   DeepSeek / 豆包等在 OpenAI 兼容接口里需要的 `{"thinking": {"type": ...}}` 可直接写进 `extra_body`
   （`extra_body: {"thinking": {"type": "enabled"}}`）。
2. **带 tools 时必须回传 `reasoning_content`**：OpenAI 协议把历史各轮的思考原样带回
   （`LLMResponse.reasoning` → `ChatMessage.reasoning` → `assistant.reasoning_content`）。
3. **开思考后 `temperature` 不起作用**（Anthropic / Responses 开思考时请求体会省去 `temperature`）；延迟也明显变长。
4. **`max_tokens` 含思考内容**（`completion_tokens_details.reasoning_tokens` 是它的细分项）。

`extra_body` 不能覆盖 `model` / `messages` / `tools` / `tool_choice` / `stream`，配置校验会拦。

### 多协议（OpenAI / Anthropic / Responses / Gemini）

`llm.provider` 选择接口协议，配合 `base_url` 对接任意兼容厂商：

| provider | 协议 | 默认端点（`llm.base_url` 留空时） | 思考映射 |
|---|---|---|---|
| `openai` | Chat Completions (`/chat/completions`) | `https://api.openai.com/v1` | `reasoning_effort`（`disabled` 时不发） |
| `anthropic` | Anthropic Messages (`/v1/messages`) | `https://api.anthropic.com/v1` | `thinking.budget_tokens`（1024 / 8192 / 24576） |
| `responses` | OpenAI Responses (`/responses`) | `https://api.openai.com/v1` | `reasoning.effort`（`max` 归一到 `high`） |
| `gemini` | Gemini 原生 (`/v1beta/models/{model}:generateContent`) | `https://generativelanguage.googleapis.com/v1beta` | `thinkingConfig.thinkingBudget`（`disabled` → `0`） |

**旧厂商名向后兼容**：老配置里的 `deepseek`、`doubao`、`astraflow_gemini` 读入时会自动迁移为对应协议与默认端点（若 `base_url` 留空）：

- `deepseek` → `provider: openai` + `base_url: https://api.deepseek.com/v1`
- `doubao` → `provider: openai` + `base_url: https://ark.cn-beijing.volces.com/api/v3`
- `astraflow_gemini` → `provider: gemini` + `base_url: https://api.modelverse.cn/v1beta`

各协议注意点：

- **`gemini`**：原生 `:generateContent` 请求体是 `contents` / `parts` / `tools[].functionDeclarations`。
  - `base_url` 必须写到 **`/v1beta`**，代码在后面拼 `/models/{model}:generateContent`；官方 Gemini 留空即可，AstraFlow 填 `https://api.modelverse.cn/v1beta`。
  - 官方 `generativelanguage.googleapis.com` 只发 `x-goog-api-key`；第三方网关（如 AstraFlow）同时带 `Authorization: Bearer`。
  - `thinking: disabled` → `thinkingBudget: 0`；配了 `reasoning_effort` → low / high / max 映射成 1024 / 8192 / 24576。Gemini 3 / 4 建议两者都留空。
  - `temperature` 原样发送。Gemini 3 / 4 官方建议保持默认 `1.0`，配低容易进循环。
  - 多轮工具调用要回传 `thoughtSignature`：`ToolCall.extra_content` 自动透传，无需手配。
  - MCP 工具参数里的 `additionalProperties` / `$schema` 这类键会被裁掉——Gemini 的 Schema 只认 OpenAPI 3.0 子集。
  - 图片：data URL 走 `inlineData`，公网 URL 走 `fileData`（mime 按后缀猜，未知按 `image/jpeg`）。
  - 缓存：`cache: true` 时把稳定段建成显式缓存，后续请求只带 `cache_id`。它与 `tools` 互斥，所以只对无工具调用生效；详情见 [`CACHING.md`](CACHING.md)。
- **`anthropic`**：发 `POST {base_url}/messages`（`base_url` 不含 `/v1` 时自动补 `/v1/messages`），鉴权用 `x-api-key` + `anthropic-version`。
  - `max_tokens` 为协议必填：`0` 时默认补 `4096`；开思考时自动确保 `max_tokens > budget_tokens` 并省略 `temperature`。
  - 多轮工具调用如有思考块会暂存在 `ToolCall.extra_content` 并原样回传；连续同角色消息自动合并为单条 `content` 块数组。
- **`responses`**：发 `POST {base_url}/responses`，首条 system 进 `instructions`，工具使用扁平定义，工具结果用 `function_call_output`。
  - 不发送 `stop`（Responses API 不支持）；开启推理时省略 `temperature`。
  - 多轮工具调用的 `reasoning` 项通过 `ToolCall.extra_content` 原样回传。

`llm.base_url` 填了就覆盖上表默认地址（自建网关 / 私有化部署）。

**必须手改的只有三项**（换厂商时）：`llm.provider`（选择协议）、`llm.base_url`（非默认端点时填写）以及 `llm.api_key` / `llm.model`。
主力模型原生支持读图时 `vision_model` 留空即可。

**切换三步**：

1. `llm.provider` 选定协议，`llm.base_url` 填目标网关端点（官方端点可留空）；
2. `llm.api_key` 换该厂商的 key，`llm.model` 换模型名（各家不通用）；
3. `web` / `tts` 走的是独立接口，与主模型无关：继续用就在 `web.api_key` / `tts.api_key` 各填对应 key（**开启时必填，没有回落**），否则关掉这两段。

生效确认看启动日志的 `llm provider=... base=... proxy=...` 与 `config loaded model=... effort=...`。

## profiles（模型预设 + 角色组合）

三层各管一件事：`items` 只放**模型参数**，`role_presets` 把角色指到某个模型，
`bindings` 决定**哪个群用哪套组合**。没配任何组合时全部走默认模型（`llm` 段）；绑定只对群聊生效，
私聊与频道走「默认组合」。

```yaml
profiles:
  items:                       # 模型预设：只有参数，不含「谁用它」
    - id: "p1"                 # 组合与绑定都靠它；不能有空白，最长 32 字符
      name: "便宜模型"          # 显示名；留空时界面用 id
      llm:
        provider: openai
        base_url: "https://api.deepseek.com/v1"
        # 留空 = 复用默认模型的 api_key：同厂商换模型时只改 model
        api_key: ""
        model: "deepseek-chat"
        temperature: 0.7
    - id: "p3"
      name: "Gemini"
      llm:
        provider: gemini
        base_url: "https://api.modelverse.cn/v1beta"
        model: "gemini-3.8-flash"
  role_presets:                # 角色组合：一套模型搭配
    - id: "main"
      name: "Gemini 主力"
      roles:
        chat: "p3"             # 群友看得见的回复
        join_prefilter: "p1"   # 接话前判断"要不要开口"，用户看不见
  active: "main"               # 进程生效的组合：未绑定群与后台调用用它
  bindings:                    # 群 → 一套角色组合
    # 控制台下拉只列「群风格」已经记录过的群；手写时可填任意真实群 id。
    - group: "B1A2C3D4..."
      preset: "main"
```

规则与边界：

- 组合里的角色值是**模型预设 id**，不是模型名；指向不存在的 id 启动直接报错。
  为什么按角色拆、新增一个角色要改哪里，见 [`MODELS.md`](MODELS.md)。
- 角色留空 = 沿用上一层：群绑的组合没写的角色，用「默认组合」里的那一项；
  默认组合也没写，就用默认模型。所以一套组合只写 `chat` 也能拿去绑群。
- `bindings[].presets` 按顺序尝试，**链尾自动补默认模型**（不用写，写了也不重复）。
  只兜模型侧故障（`llm_error` / `llm_timeout`）；工具不可用、整轮超时换模型也救不了。
- 兜底档只影响「对话失败后换一档」，不参与角色派发——后台调用没有重试链。
- `active` 只影响进程级：未绑定群、接话预筛、表情打标的默认来源。留空 = 默认模型。
- `items[].llm` 是完整的 `LLMConfig`。群记忆与灰区判官跟随「默认组合」的 `chat`。
  表情包打标**不在组合里**：它固定读 `stickers.learn_profile`（全局唯一，不跟群换）。
  搜索与语音使用各自的专用配置。
- `api_key` 留空继承默认模型；`base_url` **不继承**，留空就按该组自己的 `provider` 取默认端点。
  「DeepSeek 的地址 + OpenAI 的模型」这种组合请显式填 `base_url`。
- `model` 必填；`api_key` 与默认模型至少有一个非空。
- `id` 唯一（模型预设与组合各自唯一），`bindings[].group` 唯一；链里同一套不能重复。
  指向不存在的 id 启动直接报错。
- 顶层 `llm` 仍是必填（`api_key` / `model`）：它是所有路由的最后一档，配了组合也不能清空。
- 只给「被默认组合或群绑定组合引用到」的模型预设建客户端；没被引用的不占连接池。
- 控制台「模型配置 / 群聊管理」页保存会整段重写本段，段外注释不受影响。
- 旧写法（`default` / `roles` / `bindings[].profiles`）读进来会折成组合再解析，
  行为不变；在控制台保存一次即写回新结构。
- 启动日志会逐条打 `llm chat=<组合里的模型> preset=<组合名> ... default=<默认模型>` 与
  `group ai bindings=<群>-><档1>/<档2>`，确认某个群到底按什么顺序兜底就看这两行。
  每次切档还会打 `fallback from profile=... reason=llm_timeout next=...`。

## web

联网搜索 / 抓取（DeepSeek `/v1/tools/search`、`/v1/tools/fetch`）。语义与失败分级见
`docs/BEHAVIOR.md` 第 12 节；接口事实见 `docs/UPSTREAM.md`。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `false` | 关掉 = 不注册工具、不注入提示词、零成本。打开前确认 key 可用 |
| `api_key` | 空 | 搜索专用 DeepSeek key；**`enabled: true` 时必填**，不复用 `llm.api_key`（搜索是 DeepSeek 专属接口，与主模型无关）；在系统配置 → 联网搜索 → DeepSeek 搜索 API Key 填写 |
| `base_url` | `https://api.deepseek.com` | 只换域名；路径固定 `/v1/tools/{search,fetch}` |
| `count` | `5` | 单次返回条数（1–50）。**不影响计费**，只影响上下文体积 |
| `need_content` | `false` | 是否连正文一起返回：更贵更慢，只在摘要不够时开 |
| `timeout_s` | `20` | 单次调用总预算（含重试），应小于 `agent.total_timeout_s` |
| `max_retries` | `2` | 仅对 408 / 429 / 5xx / 连接失败生效；4xx 永不重试 |
| `retry_base_s` | `0.6` | 指数退避基数（带 0.5~1.5 抖动），`Retry-After` 优先 |
| `quota_per_hour` | `60` | 每小时调用上限（search + fetch 合计，按**工具调用**计，重试不重复扣）。0 = 不限 |
| `max_result_chars` | `6000` | 回填给模型的文本上限；超出会明说「还有 N 条未展示」 |
| `max_fetch_chars` | `8000` | 单次抓取正文上限 |
| `allow_fetch` | `true` | 关掉只留搜索：正文是提示注入风险最高的一路 |
| `max_searches_per_turn` | `2` | 单轮搜索上限：第 3 次直接拒绝、不联网。治「一轮里换关键词乱试」 |
| `max_fetches_per_turn` | `2` | 单轮抓取上限，与搜索各自计数 |
| `cache_ttl_s` | `600` | 同一 query 的结果缓存窗口（0 = 关）。治「同话题跨轮重搜」 |
| `cache_max_entries` | `32` | 缓存条目上限（LRU），一条约 1–2KB |
| `use_env_proxy` | `false` | 与 MCP / 图片一致，默认直连 |

成本：按**成功请求** 5 元 / 1000 次（失败、空结果、超时不计费）。`quota_per_hour: 60`
即最坏 0.3 元/小时的硬上限；把它调成 0 等于取消成本闸，启动时会 warn。

## video

B 站视频理解内置工具（`video_digest`），详细机制与选档规则见 [`VIDEO.md`](VIDEO.md)。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 关掉 = 不暴露 `video_digest` 工具（支持按群覆盖） |
| `profile` | `""` | 视频理解专用的 `profiles.items[].id`（需支持音视频）；留空沿用当前会话模型（全局唯一） |
| `max_duration_s` | `600` | 视频档时长上限（秒），超出退回音频档（支持按群覆盖） |
| `inline_max_bytes` | `14000000` | 视频/雪碧图原始字节上限（约 14MB，base64 后留余量在 20MB 内） |
| `audio_max_bytes` | `8000000` | 音频档字节上限，超出退回抽帧档 |
| `max_per_turn` | `1` | 每轮最多解析几个视频，防止同轮反复重跑（支持按群覆盖） |
| `timeout_s` | `60` | 下载与内部模型调用共享预算（秒），应小于 `agent.total_timeout_s` |
| `cache_ttl_s` | `604800` | 视频摘要缓存有效期（秒，0 = 关） |
| `cache_max_entries` | `50` | 磁盘缓存最大条目数（LRU） |
| `use_env_proxy` | `false` | 默认直连，与 MCP / 联网搜索一致 |

配置台「系统配置 → 视频理解 → 理解模型」可直接选择模型预设；修改本段任意字段均支持配置台热重载。

## concurrency

**框架不限流，我们必须自己限。** `amiyabot` 对每条消息 `asyncio.create_task`，没有任何并发上限；
不兜住，一波刷屏会等量放大成并发的 MCP 连接（run-scoped，每条一次 initialize 握手）与 LLM 请求。

| 字段 | 默认 | 说明 |
|---|---|---|
| `max_concurrent` | `8` | 全局同时在跑的 Agent 轮数，按上游配额设（通常 8~16） |
| `queue_wait_s` | `30` | 同会话排队上限，超时回「我还在忙上一个问题」 |
| `global_wait_s` | `3` | 全局槽位等待上限，超时回「现在找我的博士有点多」 |

两道闸门保护的东西不同，**别合并**：`SessionGate` 保上下文顺序（外层），
`ConcurrencyLimiter` 保上游配额（内层）。顺序反了会让一个人占满全部槽位。

## agent / memory

| 字段 | 默认 | 说明 |
|---|---|---|
| `agent.max_tool_rounds` | `6` | 工具轮数上限，用尽后强制用已有信息汇总 |
| `agent.total_timeout_s` | `120` | 整轮超时，应大于 `llm.timeout_s` |
| `agent.tool_result_max_chars` | `4000` | 单次工具结果回填上限（70% 头 + 30% 尾） |
| `memory.max_turns` | `10` | 每会话保留轮数 |
| `memory.idle_ttl_s` | `1800` | 空闲清理 |
| `memory.max_sessions` | `200` | 进程内会话上限，超了按 last_active 淘汰 |
| `memory.max_chars_per_message` | `2000` | 单条历史消息上限（60% 头 + 40% 尾） |
| `memory.persist` | `true` | 重启后恢复会话；每会话一个 JSON，只存 user / assistant 文本 |
| `memory.dir` | `data/session` | 存档目录（容器里要在 `data` 卷下） |

### 重启后恢复

两段存档默认都开，落在 `data/`（容器里是命名卷：`down` 不删，`down -v` 才删）：

| 项 | 存什么 | 恢复条件 | 关掉 |
|---|---|---|---|
| `memory.persist` → `data/session/` | 每会话最近 `max_turns` 轮的问答文本 | 距保存 ≤ `memory.idle_ttl_s` | `persist: false` |
| `ambient.persist` → `data/ambient/` | 每群最近 `window_size` 条**原始群消息** | 距保存 ≤ `ambient.context_window_s` | `persist: false` |

- **懒加载**：某会话 / 群重启后第一次被访问才读盘，启动时不扫全盘；
- 存档记的是 `saved_at` + 相对秒数，不依赖单调时钟跨进程一致；
- 旁听同群 2 秒内最多写一次，重启最多少最后两条；
- 任何写盘失败都降级为「没存上」，不影响回复；
- `ambient.persist` 会把**别人的群消息**写进磁盘，介意就关掉，不影响其它功能。

## ambient

整段关掉（`enabled: false`）就退回「只回 @」的老行为。参数语义见 `docs/BEHAVIOR.md` 第 5 节。

**这里的值是全局默认，不是每个群的最终值。** 控制台「群聊管理」页支持对全部非 `global_only` 的配置段按群覆盖，
覆盖数据存在 `data/group-config/<sha256(openid)[:16]>.json`（含 `version` 乐观锁、`sections` 覆盖及 `self_tune` 状态）：
生效顺序是内置默认 → 全局 `config.yaml` → 该群覆盖，私聊与频道直接使用全局配置。删掉字段
（或在控制台点「恢复继承」）即回到继承，显式 `false` / `0` / `""` / `[]` 会正确覆盖全局；列表整体替换不合并。

除 `llm` 与 `mcp` 整段外，各配置段中被标为 `global_only` 的字段（例如进程级存储目录、缓存大小、`api_key`、`tts.provider` 等）
禁止按群覆盖。未在 `ambient` 表单独列出的字段均在模型定义处通过 `json_schema_extra={"global_only": True}` 统一声明，
新字段默认自动加入可覆盖列表与控制台表单：

| 只在全局 | 原因 |
|---|---|
| `window_size` | 旁听窗口是缓冲实例的容量，按群改要重建缓冲 |
| `persist` / `dir` | 落盘位置在装配时绑定，热重载也无法改 |
| `max_groups` | 状态表上限是进程级的 |

其余可覆盖字段由 `config/models.py::overridable_fields` 自动派生，保存时统一走与启动期同一套交叉校验。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 旁听开关；**不影响**叫名字触发 |
| `observe_only` | `true` | 观察档：只记 `would_join` 不发言。接新群先跑一段时间 |
| `observe_follow_style` | `false` | 观察期联动：开启且 `observe_min_messages=0` 时，自动复用 `style.min_messages` 作为本群观察期条数 |
| `observe_min_messages` | `0` | 观察期暂停门槛：到达前照常旁听与学习，仅暂停普通接话与「回我」；0 = 关闭，优先级高于联动开关 |
| `window_size` | `30` | 每群旁听条数 |
| `persist` | `true` | 重启后恢复旁听窗口（每群一个 JSON，存原始群消息） |
| `dir` | `data/ambient` | 存档目录（容器里要在 `data` 卷下） |
| `quiet_gap_s` | `4` | 群静默多久评估一次；按话轮发生，设 0 会退化成逐条判断 |
| `context_window_s` | `600` | 被 @ 时补多久以内的群聊记录；几小时前的话题是噪声，不是上下文 |
| `context_chars` | `1200` | 群聊上下文块的字数上限（超出从最旧的丢） |
| `min_window_messages` | `2` | 少于这么多条不评估 |
| `cooldown_s` | `600` | 同群两次**主动**发言最小间隔。**它负责摊平额度**：只压配额不拉它，四句会在开头十几分钟连说光 |
| `quota_per_hour` | `4` | 每小时**主动**开口上限，**按群计**。所有通路都计数（含「回我」与看图接话）；被点名不计。0 = 不限。接 N 个群总量就是 N 倍 |
| `quota_per_day` | `30` | 每天**主动**开口上限，**按群计**。小时配额管不住「一天攒了多少」：4/h 摊到全天仍有 96 条。0 = 不限 |
| `quiet_hours` | `[]` | 免打扰时段，如 `["23:00-07:00"]`，可跨午夜。**只拦主动开口**，被点名照常答 |
| `silence_s` | `900` | 被 @ 说「闭嘴」后的静默秒数。静默期内不主动开口；被点名即解除 |
| `max_reply_chain` | `2` | 连续「回我」最多几句，超了退回普通闸门（防活跃群乒乓） |
| `reply_min_gap_s` | `180` | 「回我」也吃的最小间隔 |
| `max_speak_ratio` | `0.03` | 参与率上限：窗口内「它的话 / 群消息」；**所有主动开口都计数**，被点名不受影响，0 = 关 |
| `ratio_window_s` | `600` | 参与率统计窗口 |
| `ratio_min_messages` | `30` | 窗口内消息少于这个数不判比例 |
| `join_confidence` | `0.15` | 主动接话阈值；频率不靠它卡，靠 `cooldown_s` / `quota_*` |
| `addressed_confidence` | `0.12` | 提到名字时的阈值，**必须低于** `join_confidence` |
| `judge_enabled` | `false` | 灰区判官：本地分落在 `judge_min_score`~`judge_max_score` 时，花一次小模型调用做「接 / 不接」二分类 |
| `judge_min_score` / `judge_max_score` | `0.15` / `0.45` | 判官的灰区范围（按 `effective` 分算，即分数 × 意愿） |
| `judge_timeout_s` | `3` | 判官超时；到点按「无法判断」放行——判官挂了不能变成哑巴 |
| `suppress_multi_party` | `false` | 多人接力抑制：窗口末段 ≥3 人快速互相接话时不插嘴。默认关，先看命中率 |
| `multi_party_gap_s` | `20` | 「在接力」的相邻消息间隔上限 |
| `cold_window_s` / `cold_decay_ratio` | `180` / `0.7` | 冷场衰减（说完没人接，下次更沉默） |
| `willingness_floor` | `0.2` | 意愿下限，别缩到永不开口 |
| `max_groups` | `20` | 同时旁听的群数，超出按最久未活跃淘汰 |
| `reply_max_chars` | `120` | 主动接话长度上限 |
| `image_window` / `max_images` | `12` / `3` | 旁听上下文里带几张图 |
| `budget_s` | `25` | 主动路径总预算；超时直接放弃，绝不发错误文案 |
| `reply_window_s` | `120` | 「回我」判定窗口 |
| `names` | `阿米娅 / amiya / 兔兔` | 隐性 @ 的名字表；改完跑 `tests/test_summon.py` |
| `question_bonus_scale` | `1.0` | 「为什么/为啥」学习加成缩放倍率（0–1.5，0 = 关闭该项加分） |
| `join_score_overrides` | `{}` | 手工覆盖指定信号（如 `why_question`）的主动接话加分，优先级高于学习值 |
| `self_tune_enabled` | `false` | 是否允许群内通过内置工具 `stellar_group` 按 0–1 抽象档位调整本群发言倾向 |
| `self_tune_max_step` | `0.25` | 工具单次调参最大步长 |
| `self_tune_cooldown_s` | `1800` | 同群两次工具调参的冷却时间（秒） |
| `self_tune_min_reporters` | `2` | 非管理员反馈达成一致所需的最少群友人数 |

阈值越高越保守：`0.5` 以上基本只接明确的提问。

## style

群风格适应：在一个群待久了，说话方式慢慢贴近这个群。机制与边界见 `docs/BEHAVIOR.md` 第 11 节。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 关掉 = 不采样、不调用、不注入，成本归零。采样复用旁听的接收通路，见下方第 3 点 |
| `dir` | `data/style` | 档案目录，每群一个 JSON（只存归纳结果，不存原始消息）；容器部署要挂卷 |
| `min_messages` | `200` | 观察期：低于这个条数完全不注入 |
| `full_after_messages` | `800` | 到这个量级才允许注入称呼/口头语/语气；之前只调句长与表情 |
| `distill_every` | `150` | 每再收多少条归纳一次（触发条件之一） |
| `min_interval_s` | `1800` | 同群两次归纳最小间隔，**唯一的成本闸** |
| `window_size` | `400` | 每群内存样本窗口（不落盘） |
| `sample_messages` | `60` | 单次送模型的样本条数（等距抽样） |
| `budget_chars` | `6000` | 单次归纳的语料字数预算 |
| `max_chars_per_msg` | `120` | 单条样本保留字数（长文/转发不是说话风格） |
| `decay` | `0.8` | 旧特征每轮乘这个系数；配 `min_support` 决定「要两轮才进、停两轮就出」 |
| `min_support` | `1.5` | 特征权重门槛（1.5 ≈ 连续两轮出现） |
| `max_traits` | `6` | 每个桶最多注入几条 |
| `block_max_chars` | `520` | 注入块字数上限（含固定边界说明；放不下就不注入） |
| `timeout_s` | `40` | 单次归纳超时；失败保留旧档案 |
| `max_groups` | `50` | 档案数量上限，按最久未更新淘汰（内存与磁盘同时收敛） |
| `blocked_words` | 内置表 | 命中即整条丢弃。**显式配置会替换内置表**（不合并），要补就写全 |
| `join_score_enabled` | `true` | 是否随风格归纳搭便车学习每群接话信号分值（不增加额外模型调用） |
| `join_score_min_samples` | `12` | 学习分值生效所需的最少有效样本数 |
| `join_score_max_samples_per_distill` | `12` | 单轮归纳最多附带评估的信号样本数 |

容易踩的点：

1. **`full_after_messages` 必须 ≥ `min_messages`**，`sample_messages` 不能大于 `window_size`——
   都有启动期校验，报 `style.*` 非法项。
2. **`distill_every` 大于 `min_messages` 会 warn**：开始注入时可能还没有归纳结果，表现为
   「该学了却没动静」。默认 `150 < 200`，给第一次注入留了余量。
3. **它搭在「接收群消息」这条通路上**：`ambient.enabled=false` 时，群里非 @ 的消息在
   `classify` 就判成 `ignore`，只剩 @ 与叫名字的能进样本。想让机器人只听不说，
   应该保持 `ambient.enabled=true` + `observe_only=true`，而不是关掉 `enabled`。

## groupkb

群记忆（`groupkb`）：把群聊里值得记的事整理成带时间的记忆，以后可以回忆。机制与边界见
`docs/BEHAVIOR.md` 第 13 节。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 关掉 = 不采样、不调用、不注入，成本归零 |
| `dir` | `data/groupkb` | 档案目录，每群一个 JSON（只存归纳结果，不存原始消息）；容器部署要挂卷 |
| `min_messages` | `8` | 一段话至少这么多条才值得归纳（少于这个数只能看出寒暄） |
| `distill_every` | `60` | 攒够这么多条触发一次归纳（繁忙群主路径） |
| `idle_gap_s` | `240` | 群静默这么久 = 话题结束，够 `min_messages` 就先归纳上一段 |
| `min_interval_s` | `900` | 同群两次归纳最小间隔，**唯一的成本闸** |
| `window_size` | `200` | 每群内存样本窗口（不落盘） |
| `sample_messages` | `60` | 单次送模型的样本条数上限（从最旧的取，剩余留给下一轮） |
| `budget_chars` | `4000` | 单次归纳的语料字数预算 |
| `max_chars_per_msg` | `120` | 单条样本保留字数 |
| `timeout_s` | `40` | 单次归纳超时；失败保留样本与旧记忆 |
| `max_notes` | `200` | 每群记忆条数上限，超出按时间淘汰 |
| `max_age_days` | `90` | 记忆保留天数 |
| `max_groups` | `50` | 档案数量上限（内存与磁盘同时收敛） |
| `inject_recent` | `2` | 问句像在回忆时额外带的最近记忆条数（0 = 不带） |
| `inject_top_k` | `3` | 与当前问题相关的记忆最多注入几条 |
| `inject_recent_hours` | `72` | 「最近」的判定窗口；更旧的只在关键词命中时出现 |
| `block_max_chars` | `700` | 注入块字数上限（含固定边界说明；放不下就不注入） |
| `recency_half_life_days` | `7` | 排序用的新鲜度半衰期（不影响过期） |
| `min_score` | `0.15` | 相关性门槛（0–1） |
| `reset_admin_only` | `true` | `/memory reset` 仅群管理员可用：群共享记忆不能谁都能抹掉 |
| `blocked_words` | 内置表 | 命中即整条丢弃。**显式配置会替换内置表**（不合并），要补就写全 |
| `join_score_enabled` | `true` | 是否随风格归纳搭便车学习每群接话信号分值（不增加额外模型调用） |
| `join_score_min_samples` | `12` | 学习分值生效所需的最少有效样本数 |
| `join_score_max_samples_per_distill` | `12` | 单轮归纳最多附带评估的信号样本数 |

容易踩的点：

1. **`sample_messages ≤ window_size`、`distill_every ≤ window_size`**，否则启动期报
   `groupkb.*` 非法项（窗口永远攒不满 / 样本取不出来）。
2. **`distill_every < min_messages` 会 warn**：意味着基本只能靠 `idle_gap_s` 触发，
   表现为「群里聊了很久也没记住」。
3. 采样通路与 `style` 相同（见上）。想让机器人「只听不说但记得住」，
   用 `ambient.enabled=true` + `observe_only=true`，不要关 `enabled`。

## stickers

表情包的配置在顶层 `stickers` 段，控制台的「系统配置 → 表情包」可编辑这些字段。运行行为、文件布局和批量操作见 [群聊表情包](STICKER.md)。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 模块总开关，修改后重启。关闭时不装配表情库 |
| `dir` | `data/stickers` | 表情库目录，修改后重启 |
| `max_items` | `2000` | 库记录数上限，至少为 1。下一次入库时按淘汰规则收敛 |
| `collect_enabled` | `true` | 群消息自动收集开关。控制台导入可独立使用 |
| `collect_faces` | `true` | 只收正文 `<faceType=6>` 的 QQ 动画表情附件，普通图片与其他表情类型不收 |
| `collect_concurrency` | `1` | 跨群同时处理的收集任务上限，至少为 1 |
| `collect_max_per_group_hour` | `8` | 每群最近一小时收新上限，0 表示不自动收新 |
| `collect_max_per_day` | `100` | 全局最近 24 小时收新上限，0 表示不自动收新 |
| `collect_affinity` | `true` | 统计群友使用图片的频率 |
| `collect_affinity_max` | `60` | 每群最近一小时参与使用频率统计的下载尝试上限，0 表示不记这项统计 |
| `collect_exclude_groups` | `[]` | 排除自动收集的群 ID 列表 |
| `collect_dup_phash` | `16` | 256 位 pHash 汉明距离上限，范围 0–256 |
| `collect_dup_dhash` | `12` | 256 位 dHash 汉明距离上限，范围 0–256 |
| `collect_dup_color` | `8` | 48 个颜色分量的平均绝对差上限，范围 0–255 |
| `collect_dup_aspect` | `0.05` | 宽高比相对差上限，范围 0–1 |
| `learn_enabled` | `true` | 自动学习开关。关闭时保留待学习记录 |
| `learn_profile` | `""` | 打标用的 `profiles.items[].id`（多模态模型）。空字符串或 `null` 用默认模型。全局唯一：不受角色组合与群绑定影响。未知 ID 会使学习暂停 |
| `learn_timeout_s` | `40` | 单张学习超时秒数，必须大于 0 |
| `learn_queue_limit` | `200` | 学习队列上限，至少为 1 |
| `learn_max_per_hour` | `30` | 最近一小时学习调用上限，0 表示不发起调用。控制台手动「重新学习 / 全部重学」的批次**不受**此上限约束（队列排空后恢复） |
| `learn_max_per_day` | `100` | 服务端本地日期内的学习调用上限，0 表示不发起调用。手动重学批次同样豁免 |
| `learn_max_consecutive_failures` | `5` | 连续学习失败的熔断门槛，至少为 1。手动批次也照此熔断：那是坏结果保护，不放宽 |
| `send_enabled` | `true` | 发送开关。关闭时不注入候选，也不随回复发送表情 |
| `send_inject_top_k` | `12` | 每次注入的候选条数上限，0 表示不生成菜单 |
| `send_inject_ttl_s` | `600` | 单群菜单缓存秒数，0 表示不缓存 |
| `send_pin_slots` | `2` | 候选菜单预留给置顶图的上限，0 表示不预留 |
| `send_max_per_group_hour` | `6` | 每群最近一小时表情发送上限，0 表示不发送。表情发送配额仅按群计算 |
| `send_min_gap_s` | `90` | 同群两次发表情至少相隔的秒数，0 表示取消这道间隔限制 |
| `send_same_cooldown_s` | `86400` | 同群重发同一张图的冷却秒数，0 表示取消同图冷却 |
| `send_allow_sticker_only` | `true` | 允许仅回复一张表情 |
| `send_allow_in_ambient` | `true` | 允许主动接话用表情，仍受 `ambient` 段的控制 |
| `send_still` | `false` | 设为 `true` 时改发 480px 静态首帧，动图会变静图 |
| `blocked_words` | `[]` | 标签清洗的追加禁词列表，与内置表合并 |

除 `enabled` 与 `dir` 外，字段保存后可热重载。学习模型配置变化会重建独立的学习客户端。图片能力在实际学习调用时确认。

## reply

| 字段 | 默认 | 说明 |
|---|---|---|
| `max_chars` | `1500` | 单条回复上限（被服务端拒绝可降到 800） |
| `chunk_interval_s` | `0.3` | 分片间隔，避免风控 |
| `max_images` | `1` | 自动转富媒体的张数，0 = 关闭出图。每张图都是一条独立消息，默认只发 1 张防刷屏；超出的图片链接连同正文一起剔除，不会以裸 URL 发出去 |
| `buttons_enabled` | `true` | 关闭后整块提示词不下发 |
| `button_columns` / `button_max` | `3` / `6` | 一行几个 / 单条最多几个（平台上限 5 × 5） |
| `button_owner_only` | `true` | 只给发起人点（`permission.type=0` + `specify_user_ids`） |
| `button_ttl_s` | `300` | 本地票据有效期，0 = 不判过期 |
| `proactive_followups` | `true` | 第 2 条起发主动消息，去掉「回复」标记 |

## media / images

| 字段 | 默认 | 说明 |
|---|---|---|
| `media.host` / `port` | `127.0.0.1` / `8086` | 非 `0.0.0.0` 可避免启动期 `get_public_ip()` 网络调用 |
| `media.download_images` | `true` | 框架先下载再上传（内网图必需，否则 850026） |
| `media.download_timeout` | `30` | 冷缓存卡片图可能超过默认 10s |
| `media.prefetch_images` | `true` | 工具结果一到就预热（卡片图按需渲染，首次拉取慢） |
| `images.enabled` | `true` | 关闭后收到图只回一句提示 |
| `images.max_images` | `4` | 单条消息最多几张，多余丢弃 |
| `images.max_bytes` | `5000000` | 单张上限，**超限跳过而不是截断** |
| `images.timeout_s` | `10` | 单张下载超时 |
| `images.use_env_proxy` | `false` | 与 MCP 一致，默认直连 |
| `images.fallback_reply` | `true` | 取图失败时回一句可读提示 |

## tts

| 字段 | 默认 | 说明 |
|---|---|---|
| `tts.enabled` | `false` | 语音合成总开关；关掉时提示词里不出现 `[[语音]]` 写法 |
| `tts.provider` | `deepseek` | `deepseek` 云端计费；`amiya` = Amiya-TTS（GPT-SoVITS）；`modelverse` = IndexTTS-2.5 异步任务 |
| `tts.api_key` | 空 | **`provider=deepseek` / `modelverse` 且开启时必填**；`amiya` 不鉴权 |
| `tts.base_url` | 空 | 云端 provider 留空取默认（`api.deepseek.com` / `api.modelverse.cn`）；`amiya` 是自建服务，必填 |
| `tts.voice_id` | `stella` | `deepseek`：`stella` / `tide`；`modelverse`：音色 ID（必填） |
| `tts.voice_source` | `preset` | 仅 `modelverse`：`preset` 平台预设音色 / `custom` 用参考音登记的自建音色 |
| `tts.language` | `ZH` | 仅 `modelverse`：`ZH` / `EN` / `JA` / `ES` / `AR` |
| `tts.speed` | `1.0` | 仅 `modelverse`：语速 0.5–2 |
| `tts.ref_audio_path` | 空 | 仅 `amiya`：参考音路径（相对服务端工作目录），如 `voices/amiya_01.wav` |
| `tts.prompt_text` | 空 | 仅 `amiya`：参考音的**逐字**文本，空着或对不上会合成出乱音 |
| `tts.max_chars` | `500` | 单次合成字符上限，超长先截（`modelverse` 平台上限 2000） |
| `tts.timeout_s` | `30` | 合成总超时（含轮询）；失败只降级为「只发文字」 |
| `tts.proactive_voice_prob` | `0.3` | 主动接话改用语音的概率（0-1）；命中时**只发语音，不补文字** |

接口事实（请求体、计费、限速）见 [UPSTREAM.md](UPSTREAM.md) §语音合成。

`provider: amiya` 时不校验 `tts.api_key`，但 `base_url`、`ref_audio_path` 与 `prompt_text` 必填。
`provider: modelverse` 时 `api_key` 与 `voice_id` 必填；一次合成包含提交、轮询、下载三步，
`timeout_s` 要给足。音色在控制台的「语音合成」卡片里选，见 [OPERATIONS.md](OPERATIONS.md) §配置控制台。

**发送端**：`gateway.py` 把 `download_media_types` 固定为 `(1, 3)`，语音和图片都由框架下载后直传，
不依赖平台回连 `media.host`，`127.0.0.1` 也能发。`download_media` 关掉时两者都会退回平台侧下载
（内网地址只会得到 850026 / 40093010）。

## bot / logging

| 字段 | 默认 | 说明 |
|---|---|---|
| `bot.prefix` | 空 | 非空时三类场景都必须以该前缀开头（前缀会被剥离） |
| `bot.ignore_bots` | `true` | 忽略其它机器人发的消息（靠事件体的 `author.bot`） |
| `bot.loop_guard_limit` | `4` | 同一人连续点名几次后静默，`0` = 关闭。`author.bot` 标不出第三方框架接入的机器人，靠「连续点名且无人插话」兜住互刷；有人插话或闲置 15 分钟即重置 |
| `logging.level` / `file` | `INFO` / `logs/stellar.log` | |

## webui

控制台的使用方法见 [OPERATIONS.md](OPERATIONS.md) §配置控制台。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 关掉后进程不再监听 |
| `host` | `127.0.0.1` | 只给本机用就留默认 |
| `port` | `8787` | |
| `token` | `""` | 访问口令；`host` 不是环回地址时**必填**，否则启动直接报错 |
| `backup_dir` | `""` | `config.yaml.bak` 的落点；留空 = 同目录。容器里单文件挂载时同目录不持久化，应指向挂载卷 |
| `record_capacity` | `500` | 回复记录在内存里保留多少条；`0` = 不记录（「回复记录」页会显示已关闭） |
| `record_file` | `data/reply-log.jsonl` | 记录归档（JSONL 追加写，超过 8MB 轮转）；留空 = 只存内存，重启即丢。启动时会把归档末尾若干条读回内存，换容器后仍能翻上一次运行 |
| `chat_capacity` | `300` | 每个群在内存里保留多少条聊天记录；`0` = 不记录（「聊天记录」页签显示已关闭） |
| `chat_file` | `data/chat-log.jsonl` | 聊天记录归档（JSONL 追加写，超过 8MB 轮转）；留空 = 只存内存。记的是群里原话，同样只给本机看 |

> 绑定 `0.0.0.0` 等于把「能改全部凭据的后台」放到网络上，所以校验层不允许它没有口令。

## 控制台前端

前端是 Vue 3 + Naive UI，**没有常驻构建链**：依赖被打成一个 `assets/vendor/naive-ui.js`
（含模板编译器，约 1.5 MB、gzip 后 436 KB）随包分发，业务代码是普通 `<script>`，
改完刷新就能看到效果，Docker 构建不需要 node。

```text
src/stellar/webui/assets/
  index.html          外壳：骨架屏 + 脚本清单
  css/console.css     布局与品牌变量（浅/深两套）；组件外观交给 Naive
  js/core.js          接口封装、响应式状态（data / draft / servers）、字段控件
  js/views/*.js       各视图，各自注册到 Stellar.views
  js/app.js           侧栏、顶栏、口令门、hash 路由、主题
  vendor/naive-ui.js  构建产物（Vue + Naive UI），旁边是同名 .gz
```

只有升级依赖时才重建 vendor（产物入库）：

```bash
npm --prefix frontend install
npm --prefix frontend run build
```

- 路由是 hash（`#/config`），刷新保持当前视图。主题默认跟随系统，也可手动切换，选择存在 `localStorage`。
- 「群聊管理」是群级配置的唯一入口：左侧顶部的「账号」下拉在多个机器人账号之间切换当前展示的
  群列表（只有一个账号时禁用），再往下是群列表，右侧是群档案（`/v2/groups/{openid}/info`
  与 `/bot_state`）加五个页签——聊天记录、群风格、群知识库、群配置（含模型组合）、屏蔽用户。
  群名与档案读不到时只降级那一块，配置照常可改；「所有群 · 默认」那一项写的是全局 `ambient`。
  群归属按收到消息的账号记录在 `data/group-accounts.json`，切账号只过滤展示、不改群数据。
  群风格页可手改：特征 tag 点 × 删这一条权重，注入文本可整段编辑（留空保存 = 恢复自动）。
  两者写进 `data/style/` 的档案（`block_override` 与 `traits`），规则见 `BEHAVIOR.md` §11。
- **聊天记录页签**是模拟聊天窗口：用户消息靠左、机器人回复靠右，每行先给名字与时间，
  气泡里是正文（图片按缩略图平铺，语音与表情只标类型；QQ 图床有防盗链、原生链接又常是 http，
  图片统一经 `/api/groups/chat/image` 同源代理，只放行 QQ 图床域名）；被引用的消息在气泡顶部还原成
  引用块（发信人 + 两行正文 + 图片张数），@ 的人以蓝色名字内联（昵称来自群成员接口，
  取不到时退回 openid 短标识），**@ 机器人自己**也显示成 `@阿米娅`（平台把机器人从
  mentions 里排除了，名字由网关按该群 `ambient.names[0]` 补，与机器人发言名一致），
  管理员名字前带标签；合并转发显示成卡片
  （标题 + 前 4 行预览 + 「查看 N 条转发消息」），点开是一个只读聊天弹窗——
  平台偶尔把同一段记录在正文里连写两遍，解析时按「整段完全重复」合并掉（单条重复的
  复读消息保持原样），已存进归档的旧条目在启动加载时也一并合并；
  气泡宽度跟随内容（`fit-content`），上限由行宽 `min(78%, 560px)` 给，短消息不会被
  昵称与时间那一行撑宽——
  这几样都是正文之外的独立字段，不单独记录就会只剩一句裸话。只 @ 不说话 / 纯语音 /
  纯表情的「占位正文」是写给模型看的，聊天窗口不显示这串括号，只留 @ chip 与类型标签。
  首屏取最近 60 条并滚到底；
  往上滚到接近顶部就自动按 `before` 游标续翻一页（懒加载，补进来的旧消息不改变当前视口），
  顶部同时保留「加载更早的消息」按钮作为键盘入口。窗口每 5 秒用 `after` 游标补新消息，
  只有本来就贴着底部时才跟着滚动。机器人气泡可点：右侧抽屉打开这条回复的完整链路，
  与「回复记录」页用的是同一个详情组件（`views/record_detail.js`），两边不会各画一版。
  记录来自 `core/chatlog.py`，条数与归档见 `webui.chat_*`。
- 字段控件由 `schema.py` 的 `kind` 决定：`bool`→开关、`int/float`→数字框、≤4 个选项默认用分段按钮、
  更多选项或 `dropdown=True`（如语音合成方式的长选项名）用下拉，避免控件超出列宽；
  `tags`→标签编辑器、`lines`→多行、`json`→带校验的多行、`secret`→密码框 +
  「已设置 · 尾号」+ 清除。
- 选项不在配置枚举里、而来自运行时数据的字段写 `options_from`（目前只有 `profiles`：
  `stickers.learn_profile` 从 `profiles.items` 取候选，控制台在 `/api/config` 的
  `profileChoices` 里给）。这类字段恒用下拉，不因选项少而退化成分段按钮。
- 两列网格里同一行的两个控件要同类型：字段顺序按「开关成对、输入框成对」排，
  再用 `.field-grid .n-form-item-blank { min-height: 34px; align-items: center }`
  把开关和输入框的基线拉平。混排会让整页看着左一个右一个。
- 字段的默认值、上下界和说明文字都取自 `config/models.py`，`schema.py` 只声明标签和控件类型。
- **加一个配置字段**：在 `config/models.py` 对应段加字段并用 `Field(description=...)` 写说明，
  再在 `webui/schema.py` 对应段加一行 `Field(...)`。出现新的 `kind` 时在 `core.js` 的 `StField` 里加一个分支。
- 静态资源带 ETag（`no-cache` + 304）与 `Vary: Accept-Encoding`；vendor 同时提供 `.gz`，
  由服务端按请求头决定发哪份。
- **`template:` 的模板字符串只放结构**：它是模板字符串，`\r` `\n` 在解析时就被换成真换行，
  写进内联正则（`split(/\r?\n/)`）就成了跨行的半截正则，Vue 编译模板抛 SyntaxError、
  整个视图空白、只在控制台留一行 `Invalid regular expression`。切分、正则、格式化都写成方法，
  模板里只留 `@update:value="onLinesUpdate"`；确实要写在模板里就转义成 `\\n`。
  守卫是 `tests/test_webui_assets.py`。
- **外壳锁一屏**：`body` 与 `main` 都不滚动，滚动只发生在各视图自己的列表与表格里。
  新增视图时根节点要带 `class="view"`（或 `view-scroll`），并用 `flex: 1; min-height: 0`
  圈出内部滚动区，否则内容会被裁掉。已有的滚动区：`.view-scroll`、`.list-scroll`、
  `.split-main`、`.config-body`、`.gm-list`、`.gm-main`、`.gm-chat`、`.bill-table`、`.log-scroll`。
- **控制台首屏**是「状态 + 体检 + 指标 + 趋势 + 活动」一屏：`/api/dashboard` 给运行态、聚合
  与累计费用，延迟趋势与状态条另取 `/api/records?limit=120`（只画最近 40 条），两者同频轮询。
  状态条右侧四项读数（并发、会话、最近活动、总费用）排 2×2；总费用来自 `billing` 段的
  全量求和与今日值，服务端缓存 30 秒，不为 5 秒轮询反复扫账单。
  阈值与图表尺寸在 `views/dashboard.js` 顶部常量区，配色只取 `console.css` 的变量；
  图表坐标固定 720×168，靠 `preserveAspectRatio` 拉伸，所以只画线与面、不画圆点。
  三排卡片的高度按「首行体检、末行三卡、中间图表吃剩余」分配，卡片变矮时列表自己滚。
- **费用页**顶部只有一行筛选：日期范围、聚合方式、API Key、渠道常驻，其余维度收进
  「更多筛选」；统计行与分页同排，表格用 Naive 的 `flex-height` 占满剩余高度并自己滚动。
- **事件详情按类型分块**：长文本（提示词 / 正文 / 工具回填）先显示；`http` / `wire`
  这类报文拆成「请求 / 响应 / 尝试记录」三块；其余对象各自成块；最后才是标量字段。
  折叠行右侧的 `HTTP 200` 是这一轮的实际状态码。
- **回复记录页**是顶部筛选行 + 紧凑表格：列为时间、账号、状态、模式、渠道/群、用户、内容、
  回复、耗时、事件；账号筛选只列出 `secrets.accounts`，点一行在右侧抽屉打开详情。
  详情有 时间线 / 消息 / 上下文 / 原始四个页签，是独立组件 `views/record_detail.js`，
  「群聊管理 → 聊天记录」里点机器人消息弹的抽屉复用的就是它。回复记录在侧栏归入「管理」组。
  新增打点用 `core.journal.event(rec, stage, name, ...)`，
  `stage` 与 `name` 用短名（前端按 `stage` 过滤、按级别高亮），给人读的说明只放 `summary`；
  单步的输入输出放 `data`，键名保持稳定。打点是旁路，任何异常都由 `event` 内部吞掉。
- **运行日志页**一行一条、按新到旧：默认读内存日志环（本次进程最近 1500 行，框架日志也在里面），
  切「日志文件」读 `logging.file` 尾部。级别 / 阶段 / 会话 / 关键词的筛选在服务端做
  （`core/logging.py` 的 `select_entries` 是两个来源共用的那一份语义），前端只负责显示，
  不再二次过滤。3 秒轮询；滚出顶部即暂停跟随，正在读的那屏不该自己跳走。
  两处懒加载：列表一次 100 条、滚到底用 `offset` 取更早的（累积上限 1000 条）；
  单条正文截到 `PREVIEW_CHARS`、堆栈不在列表里传，展开时按 `id`（内存 `m<序号>`、
  文件 `f<字节偏移>`）走 `/api/logs/entry` 取全文。轮询只刷新第一页，翻出来的旧条目按 id 合并保留。
  数据源只读——清空日志靠运维删文件，页面上没有「清空」按钮。

### 界面文案

- 不加没有必要的副标题和说明文字，让布局自己解释。
- 页面只呈现能帮助用户完成当前任务、理解当前数据或决定下一步操作的信息。
- 业务规则通过控件限制、字段级校验、提交前确认和失败反馈体现，不以常驻说明文字堆在页面上。
- 重复标题、重复按钮含义、实现细节、接口约束一律不写。
- 没有提供的文案不要自己补。

## 常见误配

| 症状 | 原因 |
|---|---|
| 启动退出 2，报「缺失项」 | QQ 两项（`secrets`）、模型两项（`llm.api_key` / `llm.model`）或 `mcp.servers[].url` 没填 |
| LLM 返回空内容 | `llm.base_url` 少了 `/v1`（DeepSeek） |
| 回复被切断 | `max_tokens` 设太小，思考内容也算在里面 |
| 配置了思考却没生效 | 写成了 `reasoning_effort: none`，或在 SDK 顶层传 `thinking` |
| 内网 MCP 502 | `use_env_proxy` 被改成了 `true` |
| 工具「消失」 | `tools_cache_ttl_s` 还在缓存窗口内，设 0 立刻拉新的 |


### 费用计价与系统能力

模型高级设置的 `billing_cache_hit`、`billing_cache_miss`、`billing_output` 为人民币每百万 Token 单价，`billing_offpeak_*` 为对应空闲价格。留空使用内置价格（仅 DeepSeek 官方端点），未匹配到价格时按零计。显式零不会回落。高峰时段与星期可通过 `billing_peak_hours`（如 `09:00-12:00,14:00-18:00`）及 `billing_peak_days`（如 `1,2,3,4,5`）覆盖，均按北京时间。价格覆盖作用于该模型配置的主模型和视觉模型。TTS 可设置 `tts.billing_per_10k_chars`（元/万计费字符）。`system.allow_expense_query` 默认关闭，打开后机器人只能查询当前群或当前私聊的已统计总费用，不返回 Key 或用途。
