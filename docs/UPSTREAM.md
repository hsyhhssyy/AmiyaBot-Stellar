# 上游依赖与已核实 API

外部集成的事实记在这里：版本约束、各家接口的请求 / 响应形状、已知的坑。
**改外部集成前先看这一页。** 接口事实最近一次核对：2026-11。

## 版本约束

```
amiyabot>=2.2,<2.3
mcp>=2.3,<3
openai>=3.39,<4
```

以 `pyproject.toml` 为准。

## amiyabot

本项目依赖的框架能力，以及每项能力从哪个版本开始有。升级或降级前先对照这张表。

| 版本 | 能力 | 缺了会怎样 |
|---|---|---|
| 2.1.3 | WS 鉴权头改为 `QQBot {AccessToken}`；`QQGroup` intents 追加 `1<<26` | 鉴权头不对会握手 4004 / 每 1.5 秒断连；缺 intent 收不到按钮回调 `INTERACTION_CREATE` |
| 2.1.4 | 全量群消息按 `content` 里的 `@` 标记推断 `is_at` | 此前 `GROUP_MESSAGE_CREATE` 下 `is_at` 恒为 False，「接收所有消息」等于不可用 |
| 2.1.5 | `Chain.image(url=..., download=...)` + `QQGroupChainBuilderOptions(download_media=True)` | 内网图片平台够不着（850026），只能由框架自己下载再上传 |
| 2.1.6 | `Event.reply(chain)` + `Chain.markdown_content(keyboard=)` | 按钮回调可以按 `event_id` 回消息；之前只能直连 HTTP |
| 2.1.7 | 事件锚点改用 WS 信封最外层的 `id` | 用 `d.id`（互动 id）当锚点会被平台拒：`40034025 请求参数event_id无效` |
| 2.1.8 | `ack_interaction` body 改为 JSON | 表单编码平台不认，客户端弹「机器人服务响应异常」而本地 pipeline 照跑 |
| 2.1.9 | `Message.voice_text`（`asr_refer_text`）、`Message.is_bot`（`author.bot`） | 语音转写与「对方也是机器人」只能回读原始 payload |
| 2.2.0 | `QQGroupChainBuilderOptions(download_media_types=...)` | 语音只能交给平台按 `media.host` 下载，容器里会 `40093010 上传URL错误` |

胶水层据此定下的约定：

- `is_bot_author` / `extract_voice` 直接读 `Message.is_bot` / `Message.voice_text`，不回读原始 payload
  的 `attachments` / `author`。
- 框架把 `mentions` 里任意一个 `bot` 条目当成「自己」，所以「@ 的是不是自己」要用 `bot_openid`
  精确复核（见 `BEHAVIOR.md` §4）。
- 按钮回应用 `data.ack_interaction(code)`，不自己拼 HTTP。框架对非 2xx 只记 `log.debug`，
  所以 `_ack` 会检查返回的 `Response`，失败升成 WARNING（`interaction ack rejected ...`）。
- 发消息的锚点用信封最外层的 `id`；互动 id 用事件体的 `data.id`。
- 语音与图片走「框架下载 → 直传」：`QQGroupChainBuilderOptions(download_media=True, download_media_types=(1, 3))`。
  框架默认只下图片（`(1,)`）。框架的媒体模块按 `file_type` 做 MIME 白名单（1→image / 2→video / 3→audio / 4→任意），
  silk 靠魔数识别（`#!SILK_V3` 或首字节 `0x02`/`0x03`），因为静态服务常把 `.silk` 判成 `text/plain`。
- `create_package_task` 对每条消息 `asyncio.create_task`，没有任何并发上限，限流自己做（`concurrency` 段）。

互动回应码 `code`：0 成功 / 1 操作失败 / 2 频繁 / 3 重复 / 4 没有权限 / 5 仅管理员。
同一 id 只能回应一次，必须 **3 秒内**回应，所以 ack 放在票据判定之后、跑 Agent 之前；
回应失败不能让这次点击白点（消息照发）。

## 已核实的 API 与陷阱

| 项 | 结论 |
|---|---|
| `mcp` 2.x 属性名 | snake_case：`input_schema` / `is_error` / `structured_content`。写成 1.x 的 `inputSchema` 会 AttributeError |
| MCP 断线异常 | 常以 `ExceptionGroup` 抛出，`except ConnectionError` 抓不到。必须走 `_as_connection_error()` 递归拆组 |
| 适配器实例 | `qq_global(...)` 返回**工厂函数**而不是实例，`adapter.api` 会拿到 function（启动期 AttributeError）。真正的 api 在 `AmiyaBot(...).instance.api` |
| `Chain.image(target=...)` | `target` 只接受**本地路径或 bytes**。传 `https://...` 既不报错也不发图，必须用关键字 `chain.image(url=url)` |
| `Chain.text(auto_convert=True)` | 框架默认 `True`，文本 ≥100 字会用 Pillow 渲染成图片。本项目固定传 `auto_convert=False` |
| `llm.thinking` | DeepSeek 的 OpenAI 兼容接口里是顶层字段，但 Python SDK 只认 `extra_body`，写成顶层会被**静默忽略** |
| `reasoning_content` 回传 | 带 tools 的请求必须把历史各轮思考原样带回（`assistant.reasoning_content`），否则 400 |
| Gemini `thought_signature` | 响应里的 tool_call 带 `extra_content.google.thought_signature`，下一轮必须原样回传，缺了报 400 `Function call is missing a thought_signature` |
| Gemini `reasoning_effort` | 兼容层只认 `low` / `medium` / `high`（`xhigh` 仅 `gemini-4-neon` / `-hydrogen`），`max` 非法；Gemini 3/4 关不掉思考 |
| Gemini 拒绝未知字段 | 请求体里多出 `thinking` 这类非 OpenAI 字段会直接 400 `Unknown name "thinking"`，不像部分网关那样静默忽略 |
| Gemini 模型下线节奏 | 老模型对**新用户**直接 404（如 `gemini-2.5-flash` 提示改用 `gemini-3.8-flash`），换模型前先 `models.list` |
| 豆包（火山方舟）端点 | `https://ark.cn-beijing.volces.com/api/v3`；`thinking` 走 `extra_body`（与 DeepSeek 同写法），`reasoning_effort` 支持 none ~ max |
| 豆包思考内容 | 返回 `reasoning_content`；新模型（`doubao-seed-2-0-lite-260428` 起）改返回 `encrypted_content` 且要求回传，缺失报 `Invalid signature` |
| `permission.type` | **0 指定用户 / 1 管理员 / 2 所有人 / 3 身份组**。写 2 不是「指定」而是「谁都能点」 |
| 群 @ 语法 | 官方 `<qqbot-at-user id="member_openid" />`；文本消息里的 `<@openid>`（框架 `Chain.at()`）已被标记弃用 |
| 引用消息 | 平台把被引用的消息塞在 `msg_elements`（`message_type=103`，聊天记录 `102`），`amiyabot` **完全不读**，必须自己解析 |
| `ref_msg_idx` | 是 `message_scene.ext` 里的**引用索引**，不是消息 id；没有「按 id 取单条消息」的端点 |
| `ext_info.ref_idx` | 发送响应里才有，与收到的 `ref_msg_idx` **同一套编号**——判断「用户引用的是不是我」只能靠它对账。重启后同一条消息的索引会变 |
| `member_openid` | 是**机器人维度的全局 id**（多个群返回同一个值），不是「群内成员 id」 |
| `create_package_task` | 对每条消息 `asyncio.create_task`，**没有任何并发上限**，限流必须自己做 |
| `keyboard` 能力 | `keyboard.py` / `markdown_content` 缺失时只能发纯文本，启动日志 `keyboard_support=no` |
| 群信息接口 | `GET /v2/groups/{group_openid}/info` 需要白名单，没开通返回 11253 |

## Gemini 原生协议

官方 Gemini（`https://generativelanguage.googleapis.com/v1beta`）与 AstraFlow（`https://api.modelverse.cn/v1beta`）均使用原生协议。

| 项 | 结论 |
|---|---|
| Endpoint | `POST {base}/v1beta/models/{model}:generateContent`（非流式）；流式是 `:streamGenerateContent`，本项目不用 |
| 鉴权 | 官方 `generativelanguage.googleapis.com` 仅发送 `x-goog-api-key`（带 `Authorization: Bearer` 会 401）；其余网关同时发送 `Authorization: Bearer <key>` 与 `x-goog-api-key` |
| 请求体 | `contents[]`（`role` 只有 `user` / `model`）+ `systemInstruction` + `tools[].functionDeclarations` + `generationConfig` |
| 工具结果 | `contents[].parts[].functionResponse = {name, response}`，role 是 `user`；靠**函数名**配对，没有 call id |
| 参数 Schema | OpenAPI 3.0 子集：`additionalProperties` / `$schema` / `examples` 会整请求 400，必须在客户端裁掉 |
| 思考 | `generationConfig.thinkingConfig.thinkingBudget`，0 = 关；Gemini 3 / 4 关不掉 |
| 思考输出 | `parts[]` 里 `thought: true` 的文本段；`usageMetadata.thoughtsTokenCount` 另计 |
| 工具签名 | Gemini 3 的 `thoughtSignature` 挂在 **part** 上，下一轮必须原样带回，缺了 400 |
| 模型列表 | `GET {base}/v1beta/models` 只列 Gemini 系；不带 key 返回空数组 |

## Anthropic Messages 协议

接入见 `integrations/anthropic.py`。

| 项 | 结论 |
|---|---|
| Endpoint | `POST {base}/v1/messages`（默认 `https://api.anthropic.com/v1`；已含 `/v1` 则拼 `/messages`） |
| 鉴权 | `x-api-key: <key>` + `anthropic-version: 2023-06-01` |
| 请求体 | 顶层 `system` + 严格交替的 `messages[]`（`tool_result` 归入 `user` 轮）+ `tools[].input_schema` |
| 必填与思考 | `max_tokens` 必填（0 时默认 4096）；开启 `thinking` 时要求 `max_tokens > budget_tokens` 且必须省略 `temperature` |
| 多轮思考 | `thinking` / `redacted_thinking` 块通过 `ToolCall.extra_content` 原样回传 |

## OpenAI Responses 协议

接入见 `integrations/responses.py`。

| 项 | 结论 |
|---|---|
| Endpoint | `POST {base}/responses`（默认 `https://api.openai.com/v1`） |
| 鉴权 | `Authorization: Bearer <key>` |
| 请求体 | 顶层 `instructions` + `input[]`（`function_call` / `function_call_output`）+ 扁平 `tools[]`（不含 `function` 外壳） |
| 限制 | 不支持 `stop`；开启 `reasoning` 时省略 `temperature`；`output_tokens` 已包含 `reasoning_tokens` |
| 多轮思考 | `reasoning` 项通过 `ToolCall.extra_content` 原样回传 |

## DeepSeek 网页搜索 / 抓取

来源：<https://api-docs.deepseek.com/zh-cn/guides/search> 与 `/zh-cn/api/search`、`/zh-cn/api/fetch`。
这是两个独立 POST 接口，不是 chat completions 的参数，也不走 function calling，
所以在项目里做成「本地工具会话」（`integrations/websearch.py`）。行为规则见 `BEHAVIOR.md` §12。

| 项 | 结论 |
|---|---|
| Endpoint | `POST {base}/v1/tools/search`、`POST {base}/v1/tools/fetch`（base 默认 `https://api.deepseek.com`） |
| 鉴权 | `Authorization: Bearer <key>` + `Content-Type: application/json`；与模型 API 同一把 key |
| search 请求 | `query`（必填，1–128 字，不能全空白）、`count`（1–50，默认 10）、`need_content`（默认 false）、`ori_question`、`localization`；未知字段被忽略 |
| search 响应 | `results[]`，每项 `rerank_score`（0–3，≥1.5 优质）、`title`、`url`、`snippet`、`summary`（600–800 字）、`content`（`need_content=false` 时恒为空串）、`site_name`、`site_icon`、`date`（RFC 3339 UTC，未知为 null）、`authority`（0–4，-1 未知） |
| 搜索语法 | `site:` / `-site:` / `-词` / `-"短语"` / `"精确短语"` / `lang:zh,en` / `after:2025` / `before:2026-06-01`，可组合 |
| fetch 请求 | `url`（必填，≤8192，含 host 的 HTTP/HTTPS，不得带用户名密码） |
| fetch 响应 | `{title, content}`，`content` 是 Markdown 正文 |
| 计费 | 按**成功请求**：各 5 元 / 1000 次。只有 200 且产生结果才计费；失败、空结果、超时不计费。`count` 不影响价格 |
| QPS | 账号级：Search 100、Fetch 25，**互相独立**；Fetch 另有按目标域名的限制 |
| 错误分级 | 408 / 429 / 5xx 可重试；401 鉴权、402 余额、403 策略拒绝、404 抓不到正文、400/413 参数错**不重试** |
| 已知坑 | `summary` 会长到接近正文，原样回填一次搜索体积很大；中文 query 不加 `lang:zh` 会大量返回日文/英文站点 |

## 语音合成

### DeepSeek

来源：<https://api-docs.deepseek.com/zh-cn/guides/tts>。接入见 `integrations/tts.py`。

| 项 | 结论 |
|---|---|
| Endpoint | `POST {base}/v1/tools/tts`（整段合成）；`wss://{base}/v1/tools/tts`（流式） |
| 鉴权 | `Authorization: Bearer <key>`，与模型 API 同一把 key |
| 请求 | `text`（必填，≤10000 计费字符，请求体 ≤64KiB）、`voice_id`（`stella` 默认 / `tide`）、`format`（`wav` 默认 / `pcm`）、`filter_markdown`（默认 `true`） |
| 响应 | 二进制音频流；`wav` 返回 `audio/wav`，`pcm` 是 24kHz / 16bit / 单声道裸流 |
| 语种 | 没有语种参数，按文本自动识别（普通话 / 粤语 / 英 / 日 / 韩等） |
| 计费 | 每 10000 字符 3 元（限时 1.5 元）；**汉字算 2 个字符**，字母数字空格算 1 |
| 限速 | 账号级并发 50，超了返回 429 |
| 错误分级 | 400（无可读文本 / 内容审核 `Content Exists Risk`）、429、503 / 504 **都不重试**：再等一轮只会让用户多等几秒，失败就退回文字 |
| 已知限制 | 不支持调速、不支持断点续传；音频开始返回后合成失败会中途断开，要当失败处理 |

### Amiya-TTS（GPT-SoVITS）

自建服务，地址由 `tts.base_url` 指定（项目不内置默认地址）。`POST {base}/tts`，JSON 入参，
返回 `audio/wav`（32kHz 单声道 PCM）；另有 `GET /health`。

| 项 | 事实 |
|---|---|
| 请求体 | `text` / `text_lang` / `ref_audio_path` / `prompt_text` / `prompt_lang` / `text_split_method` / `media_type` |
| 音色 | 由 `ref_audio_path` + `prompt_text` 决定，后者必须与参考音逐字一致 |
| 耗时 | 短句约 1 秒 |
| 失败 | 非 200 或非 wav 响应；客户端一律降级为不发语音 |

### IndexTTS-2.5（ModelVerse）

异步任务：`POST /v1/tasks/submit`（`model` / `input.text` / `parameters.voice`）拿 `task_id`，
`GET /v1/tasks/status?task_id=` 轮询到 `Success`，再从 `output.urls` 下载 wav。
鉴权是 `Authorization: Bearer <api_key>`。

| 项 | 事实 |
|---|---|
| 模型名 | `IndexTTS-2.5` |
| 单次文本上限 | 2000 字符 |
| 计费 | 按 `input.text` 的全部 Unicode 字符计，标点空白都算 |
| 音色列表 | `GET /v1/audio/voice/list?model=IndexTTS-2.5&kind=preset\|custom` |
| 建音色 | `POST /v1/files`（`purpose=tts:speech_reference:IndexTTS-2.5` + `duration_ms`）上传参考音拿 `asset_id`，再 `POST /v1/audio/voice/upload` 登记，返回的 `id` 就是 `voice_id` |
| 删音色 | `POST /v1/audio/voice/delete` |
| 参考音限制 | ≤15 MiB，时长 500ms–30s |


### DeepSeek 费用

人民币价格表：[模型与价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)，[搜索与抓取](https://api-docs.deepseek.com/zh-cn/guides/search/)，[语音合成](https://api-docs.deepseek.com/zh-cn/guides/tts/)。Flash 旧别名使用当前 Flash 单价。高峰工作日时段排除中国法定节假日，内置节假日数据覆盖 2026、2027 年，后续年份需同步维护。语音使用官方限时折扣价（可覆盖）。

## B 站视频理解接口

接入见 `integrations/video.py` 与 [`VIDEO.md`](VIDEO.md)。全部为 `api.bilibili.com` 公开 GET（当前免 wbi 签名），**必须带浏览器 `User-Agent` 与 `Referer: https://www.bilibili.com`**。

| 项 | 结论 |
|---|---|
| 元数据 | `GET /x/web-interface/view?bvid=`（无 UA 返回 412）；`pages[]` 含分 P 的 `cid` 与 `duration` |
| 标题反查 | `GET /x/web-interface/wbi/search/type?search_type=video&keyword=`（当前免 wbi 签名、免 Cookie；不带 `/wbi/` 会返回 HTML 404，裸传 `spi` 的 `buvid3` 会触发 `v_voucher`）；结果标题含 `<em class="keyword">` |
| 视频混流 | `GET /x/player/playurl?bvid=&cid=&qn=32&fnval=1&platform=html5` 取 `durl[0]`（H.264 + AAC 单文件 mp4 与精确 `size`）；不用 `dash.video[]`（无音轨） |
| 分离音轨 | `GET /x/player/playurl?bvid=&cid=&fnval=16` 取 `dash.audio[]`；番剧/付费/充电专属返回非 0 码 |
| 抽帧雪碧图 | `GET /x/player/videoshot?bvid=&cid=&index=1`；图片 URL 以 `//` 开头需补 `https:` |
| 媒体拉取 | `durl` / `dash.audio` / 雪碧图必须由本机带 `Referer` 流式下载（缺 `Referer` 稳定 403），不可把上游 URL 交给模型侧拉取 |
