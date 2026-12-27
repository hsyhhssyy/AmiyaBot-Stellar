# AmiyaBot-Stellar

> 「穿越无垠的寰宇，抵达你所在的星辰。博士，终于找到你了。」

这一次她轻装上路。底层仍是 [AmiyaBot](https://www.amiyabot.com/) 框架，本体只做三件事：收消息、想一圈、发消息。明日方舟的知识放在外部的 MCP 知识库里，思考交给大模型——她不必知道所有事，只需要知道该去问谁。

于是她离「群里的一位同伴」更近了一步：听得见整个群在聊什么，知道什么时候该接话、什么时候该安静；在一个群待久了，说话方式会慢慢贴近这个群；记得大家聊过的事，也收藏群友发的表情。有人问干员和材料，她去问知识库；接上联网搜索，没听过的梗她会自己去查；装上语音合成，她还能开口说话。（我要给她完整的一生.jpg）

初衷没变。往后的路，从这里继续。

## 功能

- **接入**：QQ 群、频道、私聊。
- **触发**：@ 它、私聊、引用它的消息，或在群里叫它的名字。
- **回答**：干员、材料、关卡、公开招募等数据走 MCP 工具，不靠模型记忆。
- **旁听**：可以接收群里的所有消息，按规则决定要不要接一句；默认只观察、不发言。
- **回复形态**：长文分条、内联按钮、图片、语音。
- **群风格**：在一个群待久了，说话方式慢慢贴近这个群，只学语气、不学立场。
- **群记忆**：记下群里聊过的事，下次问「上次那个活动」能接得上。只存归纳结果，不存原始消息。
- **表情包**：收集群里的动画表情，用多模态模型打标签后按需发送。
- **多套模型**：模型预设 + 角色组合；给不同的群绑定不同的组合，并按顺序兜底。
- **可选**：联网搜索（DeepSeek）、语音合成（DeepSeek / 自建 GPT-SoVITS / IndexTTS）。默认都关。
- **[原生插件](docs/PLUGINS.md)** 支持独立安装的 Python 包、共享服务、限时会话与群独占，默认关闭。

## 快速开始

前置：**Python 3.11+**。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .        # 必须用 pip：uv 会因 jieba 的 sdist 中断
cp config.yaml.example config.yaml          # 填下面五项
.venv/bin/stellar
```

`config.yaml` 里**必须**填的只有五项，其余全部有默认值：

| 字段 | 说明 |
|---|---|
| `secrets.qq_appid` / `secrets.qq_client_secret`（或 `secrets.accounts[]`） | QQ 开放平台的机器人 AppID 与 AppSecret；多账号写在 `accounts` 列表 |
| `llm.api_key` / `llm.model` | 模型的 Key，以及支持 function calling 的模型名 |
| `mcp.servers[0].url` | MCP 服务的 Streamable HTTP 地址 |

启动后打开 <http://127.0.0.1:8787> 进入控制台，在里面改配置、看每次回复的完整链路、翻运行日志。

MCP 连不上时进程不会退出：日志记 `mcp probe failed`，机器人会回一句「知识库现在连不上」。
配置错到起不来时用 `stellar --rescue`，在浏览器里改好再重启。

### Docker

```bash
cp config.yaml.example config.yaml   # 首次
make up                              # 构建 + 启动 + 清理悬空镜像
make logs
```

构建走 `make`，不要直接 `docker compose build`：`make` 会在构建后清理悬空镜像与过期缓存。

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | 安装、部署、控制台、排障 |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | `config.yaml` 全字段与默认值 |
| [`docs/PLUGINS.md`](docs/PLUGINS.md) | 安装示例、声明插件、命令与会话、共享 MCP 服务 |
| [`docs/MODELS.md`](docs/MODELS.md) | 模型预设、角色组合与群绑定 |
| [`docs/CACHING.md`](docs/CACHING.md) | Gemini 显式缓存：开关、生命周期、成本判断 |
| [`docs/BEHAVIOR.md`](docs/BEHAVIOR.md) | 触发、旁听、输出、按钮、图片与语音、群风格、群记忆、联网搜索 |
| [`docs/STICKER.md`](docs/STICKER.md) | 表情包：收集、学习、发送 |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 术语、分层、模块、处理链路、契约 |
| [`docs/UPSTREAM.md`](docs/UPSTREAM.md) | 上游依赖版本约束与已核实的外部接口 |
| [`docs/TESTING.md`](docs/TESTING.md) | 测试规则，以及「改什么先看哪里」 |
| [`AGENTS.md`](AGENTS.md) | 给协作者与 AI 代理的规则摘要 |

## 状态

早期版本（0.1.x），单进程、无数据库。接口与配置项仍可能变动。

## 许可

[MIT](LICENSE)
