# 测试

分两档：默认离线（零网络、零凭据），集成用例只在显式 `-m integration` 时运行。

```bash
.venv/bin/python -m pytest -q                 # 默认：不选集成用例
.venv/bin/python -m pytest -m integration     # 真实 MCP（读本机 config.yaml）与本地回环 HTTP
.venv/bin/ruff check src tests                # 静态检查，零告警
```

没有单独的 CI 流水线，这几条是硬门禁。

## 离线为什么真的离线

`tests/conftest.py` 有一个 autouse 的 `_forbid_network` fixture，把 `socket.connect` 换成抛异常。
任何用例不小心发了网络请求，会立刻失败而不是超时。

标了 `integration` 的用例不受这条限制，它们默认不被选中（`pyproject.toml` 的 `addopts`）。

## 假实现

`tests/conftest.py`：`FakeLLMClient` / `FakeToolProvider` / `ListReplyChannel`。
新增用例优先复用，不要在测试里重新造一套。

## 改动前先看

每个模块先读哪一册文档、改完会被哪些用例拦下。用例是规则的可执行副本：
改对应模块之前，先看它锁住了什么。

| 要改的东西 | 先读 | 守门用例 |
|---|---|---|
| 谁能 import 框架 | `ARCHITECTURE.md` §分层 | `test_isolation.py` |
| 注释与文档的写法 | `AGENTS.md` §注释与文档 | `test_doc_hygiene.py` |
| 配置结构、必填项、模板 | `CONFIGURATION.md` | `test_config.py` |
| 分群全段覆盖（继承 / 恢复 / 版本冲突 / 值域） | `CONFIGURATION.md` §ambient | `test_group_config.py` |
| 本群发言倾向内置自调节工具 | `BEHAVIOR.md` §5 | `test_group_tune.py` |
| 分群屏蔽名单（两档语义、落盘、容错） | `BEHAVIOR.md` §5 | `test_blocklist.py` |
| 保存后的热重载 | `OPERATIONS.md` §配置控制台 | `test_reload.py` |
| 模型预设、角色组合、群绑定、旧写法折叠 | `MODELS.md`、`CONFIGURATION.md` §profiles | `test_profiles.py` |
| 角色派发（对话 / 预筛 / 表情打标）与默认组合 | `MODELS.md` | `test_roles.py` |
| 触发判定、叫名字、@ 别的机器人 | `BEHAVIOR.md` §1–4 | `test_summon.py`、`test_bot_filter.py` |
| 机器人互刷熔断 | `BEHAVIOR.md` §4 | `test_loopguard.py` |
| 旁听与主动接话 | `BEHAVIOR.md` §5 | `test_ambient.py` |
| 单条消息的编排与内置命令 | `BEHAVIOR.md` §5–6 | `test_pipeline.py` |
| 并发与排队 | `ARCHITECTURE.md` §一次群消息的处理 | `test_concurrency.py` |
| Agent 循环与降级 | `ARCHITECTURE.md` §核心契约 | `test_agent.py` |
| 工具注册表 | `ARCHITECTURE.md` §核心契约 | `test_tools.py` |
| 原生插件入口、服务依赖、事件、清理与会话 | `PLUGINS.md` | `test_plugins.py`、`test_qq_glue.py` |
| 具名 MCP 资源与条件请求 | `PLUGINS.md` | `test_plugin_resources.py` |
| MCP 客户端 | `UPSTREAM.md` §已核实的 API 与陷阱 | `test_mcp_unit.py` |
| MCP 冒烟（集成） | `UPSTREAM.md` §已核实的 API 与陷阱 | `test_mcp_integration.py` |
| 提示词结构与缓存前缀 | `BEHAVIOR.md` §10 | `test_prompt_cache.py` |
| 人设文本 | `persona/amiya.md` | `test_persona.py` |
| 思考档位与请求体 | `CONFIGURATION.md` §思考档位 | `test_thinking.py`、`test_llm_request.py` |
| LLM 重试 | `CONFIGURATION.md` §llm | `test_llm_retry.py` |
| Gemini 原生协议 | `UPSTREAM.md` §Gemini 原生协议 | `test_gemini.py` |
| Anthropic Messages 协议 | `UPSTREAM.md` §Anthropic Messages 协议 | `test_anthropic.py` |
| OpenAI Responses 协议 | `UPSTREAM.md` §OpenAI Responses 协议 | `test_responses.py` |
| Gemini 显式缓存（记账 / 续期 / 降级） | `CACHING.md` | `test_gemini_cache.py` |
| 回复分条 | `BEHAVIOR.md` §6 | `test_reply.py` |
| 回复里的图片链接 | `BEHAVIOR.md` §9 | `test_reply_images.py` |
| 按钮与票据 | `BEHAVIOR.md` §7 | `test_buttons.py` |
| 引用消息 | `BEHAVIOR.md` §8 | `test_quoted.py` |
| 图片入向与预热 | `BEHAVIOR.md` §9 | `test_vision.py`、`test_media_prefetch.py` |
| 语音入向 | `BEHAVIOR.md` §9 | `test_voice.py` |
| 语音合成与发送 | `BEHAVIOR.md` §9、`UPSTREAM.md` §语音合成 | `test_tts.py`、`test_voice_send.py` |
| 会话记忆与重启恢复 | `CONFIGURATION.md` §agent / memory | `test_memory.py`、`test_persist.py` |
| 群风格适应 | `BEHAVIOR.md` §11 | `test_style.py` |
| 群记忆 | `BEHAVIOR.md` §13 | `test_groupkb.py` |
| 表情包 | `STICKER.md` | `test_stickers.py`、`test_sticker_collect.py`、`test_sticker_dedup.py`、`test_sticker_learn.py`、`test_sticker_send.py`、`test_sticker_pipeline.py` |
| 联网搜索 | `BEHAVIOR.md` §12 | `test_websearch.py` |
| 视频理解 | `VIDEO.md` | `test_video.py` |
| API 费用账本 | `OPERATIONS.md` §费用 | `test_billing.py` |
| 回复记录 | `OPERATIONS.md` §配置控制台 | `test_journal.py` |
| HTTP 报文采集（URL / 状态 / 头 / 体、打码与截断） | `ARCHITECTURE.md` §核心契约 | `test_wire.py` |
| 控制台 | `OPERATIONS.md` §配置控制台、`CONFIGURATION.md` §控制台前端 | `test_webui.py` |
| 运行日志页（内存环 / 文件尾读 / 过滤） | `OPERATIONS.md` §排障 | `test_webui.py`、`test_logging.py` |
| 控制台前端资源 | `CONFIGURATION.md` §控制台前端 | `test_webui_assets.py` |
| 群内状态探测与主动消息 | `BEHAVIOR.md` §6 | `test_group_state.py` |
| 群名称 / 群档案 / 在群状态 | `OPERATIONS.md` §配置控制台 | `test_groupinfo.py` |
| 群聊聊天记录（环形缓冲 / 分页 / 归档 / 通道抄录） | `OPERATIONS.md` §配置控制台 | `test_chatlog.py` |
| 框架胶水层 | `UPSTREAM.md` | `test_qq_glue.py` |
| 日志格式、框架重复输出去重、内存日志环 | `OPERATIONS.md` §排障 | `test_logging.py` |

`test_qq_glue.py` 是唯一 import `amiyabot` 的测试文件。这张表必须登记 `tests/` 下的每一个用例文件，
`test_doc_hygiene.py` 守着这一点。

## 改完必跑

```bash
.venv/bin/python -m pytest -q
.venv/bin/ruff check src tests
.venv/bin/stellar     # 冒烟：没有 config.yaml 时应打印缺失清单并以退出码 2 结束
```
