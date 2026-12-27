# 运维

## 安装

要求 **Python 3.11+**（`ExceptionGroup` 是硬依赖）。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -e .            # 运行依赖
.venv/bin/python -m pip install -e ".[dev]"     # 需要跑测试时（pytest / ruff / mypy）
```

> **不要用 `uv pip install`**：`amiyabot` 依赖链里的 `jieba` 是 sdist，构建期会触发本机安全删除钩子
> 导致安装中断。统一用 `.venv/bin/python -m pip install`。

## 启动

三种等价方式，任选其一：

```bash
.venv/bin/stellar                            # console script
.venv/bin/python -m stellar
PYTHONPATH=src .venv/bin/python -m stellar   # 未安装时的兜底
```

启动日志（`session=- stage=-` 是启动期的固定占位）：

```text
... INFO    stellar.mcp session=- stage=mcp probe summary server=amiya proxy=off tools=14 instructions=yes
... INFO    stellar.config session=- stage=config config loaded servers=['amiya'] model=...
... INFO    stellar session=- stage=trigger bot starting
```

`Ctrl+C` 优雅退出，会依次关闭 Bot、MCP 提供方与 LLM 客户端。

**MCP 不可达时进程不会退出**：日志出现 `mcp probe failed ... proxy=off err=ConnectError`，
机器人仍能回「知识库现在连不上，等运维修好了我马上告诉你～」。

## Docker（部署首选）

镜像自带 Python 与全部依赖，宿主机不用装环境，也不受本机系统代理 / SOCKS 设置干扰
（macOS 上直接跑时，`websockets` 会读系统代理，缺 `python-socks` 的话启动即崩）。

```bash
cp config.yaml.example config.yaml   # 首次：填好凭据与 MCP 地址
make up                              # 构建 + 后台启动 + 清理
make logs                            # 跟日志
```

| 命令 | 作用 |
|---|---|
| `make up` | 构建 + 启动，构建后清悬空镜像与过期缓存 |
| `make build` | 只构建（`ARGS="--build-arg PIP_INDEX_URL=..."` 可换源） |
| `make prune` | 不构建，只清理 |
| `make restart` | 手改 `config.yaml` 后重启 |
| `make down` | 停止（命名卷保留运行期数据） |
| `make clean` | 深度清理：悬空镜像 + 全部构建缓存 |
| `make df` | 看磁盘占用 |

**用 `make` 构建而不是 `docker compose build`**：每次构建都会生成新的 `amiya-bot-stellar:latest`，
旧镜像丢掉 tag 变成 `<none>`，BuildKit 缓存也不断累积。`docker compose` 没有构建后钩子，
`make` 会在构建后执行 `docker image prune -f` 和 `docker builder prune -f --keep-storage 5GB`
（上限见 `Makefile` 的 `CACHE_KEEP`；依赖层仍在缓存里，下次构建照样命中）。

| 事项 | 说明 |
|---|---|
| 凭据 | 在 `config.yaml` 的 `secrets` 段，挂载进去，**不进镜像**（`.dockerignore` 已排除） |
| 配置控制台 | 容器内绑 `0.0.0.0:8787`（`webui.host`）。compose 默认映射到宿主机全部网卡 `8787`；只想本机访问改成 `127.0.0.1:8787:8787`。口令之外还有按来源 IP 的失败限流：连错 5 次锁 5 分钟（`webui.token` 为空时等于不鉴权，非环回地址会被 `loader` 拒绝启动）。`config.yaml` 必须**可写**挂载（单文件挂载不能 rename，保存会走原地写）；`webui.backup_dir` 要指向 `data` 卷，否则备份随容器重建丢失 |
| 公网部署 | HTTP 明文，口令在链路上裸奔。要 TLS 就在前面挂反向代理，并把限流那层的来源地址换成可信的 `X-Forwarded-For`（当前只认 TCP 对端） |
| 换 MCP 地址 | 改 `config.yaml` 的 `mcp.servers[0].url`，再 `make restart` |
| 日志 | 命名卷 `stellar-logs` / `stellar-resource`；`docker compose exec stellar tail -f /app/logs/*.log` |
| 运行期数据 | 命名卷 `stellar-data`（`/app/data` 下的会话记忆、旁听窗口、群风格、群记忆、表情库、回复记录与聊天记录）。不挂卷则重建容器后全部丢失 |
| 8086 端口 | 媒体服务只绑容器内 `127.0.0.1`，不需要 `ports`；要对外先把 `media.host` 改 `0.0.0.0` |
| MCP 同机部署 | 见下节；`mcp.servers[0].url` 填容器名，跨容器靠 docker 内建 DNS 解析 |

## MCP 与机器人同机部署

MCP 服务（`AmiyaBot/Amiya-Bot-mcp-server`）单独一个 compose，放在 `/opt/amiyabot-mcp`，
用 external 网络接进机器人所在的 `amiya-stellar_default`，不经过宿主机端口：

```yaml
services:
  mcp:
    image: hsyhhssyy/amiyabot-mcp:v1.1.3
    container_name: amiyabot-mcp
    volumes:
      - ./resources:/app/resources      # 游戏资源 + 卡片缓存 + 日志，4 GiB 起
      - ./config.json:/app/config.json  # 覆盖镜像内置 BaseUrl
    networks: [stellar]
    ports: ["127.0.0.1:9000:9000"]      # 只给宿主机调试
networks:
  stellar: { external: true, name: amiya-stellar_default }
```

`config.json` 的 `BaseUrl` 必须是 **`http://amiyabot-mcp:9000/`**：卡片接口返回的是
`BaseUrl` 拼出来的绝对地址，写 `127.0.0.1` 时机器人容器会去下自己的回环，图片必然失败。
机器人侧 `mcp.servers[0].url` 对应填 `http://amiyabot-mcp:9000/mcp`。

资源目录为空时 entrypoint 会从 gitee 全量初始化（数 GiB，按网络情况几十分钟）；
已有旧实例时直接 rsync 它的 `/app/resources` 过去，容器启动只做增量校验。
两个细节：`resources/` 属主要改成容器内 `1000:1000`；`docker compose down` 删掉
`amiya-stellar_default` 后，MCP 会因网络缺失重启失败，先把机器人那栈起回来。

## 日常更新

线上代码是 git 检出，不从本机整目录覆盖。默认 SSH 主机为 `esim-new`，远端仓库目录为
`/opt/amiya-stellar`，可以通过 `STELLAR_REMOTE` 和 `STELLAR_DIR` 分别覆盖。

```bash
make deploy        # 等价于 ./scripts/deploy.sh
```

它依次做四件事：本地工作区必须干净（有未提交改动直接拒绝并列出）→ `git push` →
远端 `git fetch && git reset --hard origin/main` → `docker compose build && up -d`，
最后打印容器状态与 QQ 连接行；容器陷入 Restarting 时把日志甩出来并以非零退出。

- `config.yaml` 在 `.gitignore` 里，`reset --hard` 不会覆盖它——线上凭据、MCP 地址
  与本机可以不同。改线上配置直接改文件后 `docker compose restart stellar`，或走控制台。
- 只重建不推送：`STELLAR_SKIP_PUSH=1 make deploy`；发布指定分支或 tag：
  `STELLAR_BRANCH=v1.2.0 make deploy`，这也是回滚方式。
- 依赖层有缓存，日常只改 `src/` 时构建是几十秒级；`pyproject.toml` 变了才会重装依赖，
  脚本默认走 `pypi.org`（海外机别用阿里云源）。

### 发布到 GHCR

GitHub Actions 在 `main` 收到推送时构建 `linux/amd64` 镜像，
发布到 `ghcr.io/<所有者>/<仓库名>`（均为小写）。镜像提供 `latest` 和
`sha-<完整提交 SHA>` 标签，固定部署版本时使用后者。
可在 **Actions → Publish to GHCR → Run workflow** 选择 `main` 手动发布。

## 配置控制台

进程启动后同时监听一个网页控制台：<http://127.0.0.1:8787>。它能在网页上修改 `config.yaml`
（保留注释）、保存即热重载，并查看每次回复的完整链路。

| 视图 | 看什么 / 做什么 |
|---|---|
| 控制台 | 运行时长、已处理条数、延迟分位、错误与降级、token 消耗、累计费用、并发占用；MCP 服务端状态；能力开关；最近活动 |
| 系统配置 | 通用行为配置。模型单独管理，[插件启动清单](PLUGINS.md) 只读配置文件。需重启的字段会明确提示 |
| 模型配置 | 只放模型：模型预设（参数）+ 角色组合（一套模型搭配）。不碰业务字段 |
| 群聊管理 | 左侧顶部先选机器人账号，再是当前账号的群列表、右侧当前群：群档案（名称 / 人数 / 分类 / 机器人接收设置与入群时间）加五个页签——聊天记录（模拟聊天窗口）、群风格、群知识库、群配置（含模型组合）、屏蔽用户。群风格与群记忆都可按群重置。「所有群 · 默认」是进程级默认组合与全局接话参数 |
| 回复记录 | 紧凑表格（时间 / 账号 / 状态 / 模式 / 渠道 / 用户 / 内容 / 回复 / 耗时 / 事件），可按账号筛选；点一行在抽屉里看每次回复的完整链路（排障台）：入向原始载荷、判定、上下文拼装、每轮请求的消息与原始返回、工具入参与回填文本、后处理每一步的变换、逐条发送结果。没开口也有记录并写明原因 |
| 表情包 | 库存与学习状态、批量导入与整库导出；改标签、置顶、重学、拉黑、删除。细节见 [STICKER.md](STICKER.md) |

控制台与回复记录列表每 5 秒刷新；群聊管理不自动轮询（只有「聊天记录」页签每 5 秒补新消息），
点「刷新」重新读取。

### 线上域名访问

线上经 <https://stellar.amiyabot.com> 访问（80 跳 443）：宿主机复用已有的
`deploy-nginx-1` 做 TLS 终止，反代到机器人容器发布在宿主机的 8787。

- 站点配置：`/opt/esim-saas/config/nginx/conf.d/stellar.conf`；证书
  `/opt/ssl/stellar.amiyabot.com.pem`（fullchain）+ `.key`（600）。免费 DV 只有三个月，
  到期前换掉这两个文件再 `docker exec deploy-nginx-1 nginx -s reload`，不用重启机器人。
- nginx 容器访问宿主机靠 `host.docker.internal`（`extra_hosts: host-gateway`），
  所以机器人这边必须把 8787 发布到宿主机，不能只绑 `127.0.0.1`。
- 8787 目前发布在 `0.0.0.0`，公网可绕过 TLS 直连；云安全组里把 8787 入站关掉，
  只留 80/443。控制台的 `webui.token` 是唯一一道认证，nginx 侧没有再叠 basic auth。
- 域名解析在 DNSPod（`amiyabot.com` 的 apex 指向另一个站点，别动它）：`stellar` → `47.236.68.54`。


### 保存与生效

- **保存即热重载**：字段原地写进运行中的配置对象，不需要重启。
- **需要重启的字段**：绑定了已创建资源的那些。保存后界面会回报「需重启」，值仍留在旧值上：
  `secrets.*`（QQ 凭据在启动时握手）、`webui.*`（端口已绑定）、`mcp.*`（工具清单已探测）、
  `plugins.*`（入口和依赖已装配）、`media.host/port`（回调服务已监听）、`logging.file`（句柄已打开），`memory.dir` / `ambient.dir` /
  `style.dir` / `groupkb.dir` 与对应的 `persist` 开关、表情包的 `enabled` 与 `dir`。
- **手改 `config.yaml` 不热重载**：只有控制台的保存会触发热重载，手改文件后要重启进程。
- **不丢注释**：保存只替换目标字段所在的那一行，注释与列表排版原样保留。写盘前留一份
  `config.yaml.bak`（权限 600；容器里用 `webui.backup_dir` 指到挂载卷）。
  容器的单文件挂载不允许 rename 覆盖，此时自动退回原地写，所以挂载必须是可写的。
- **凭据不回显**：只显示「已设置 · 尾号」，明文不出现在任何响应里。输入新值即覆盖，留空表示不动，
  点「清除」才会写空。
- **校验与启动期同源**：用的是 `check_config`。模型、QQ 凭据、MCP 地址可按任意顺序分步保存，
  校验通过后自动补建本次提交所需的缺失段落或 MCP 服务端列表。
  未改动段落中已经存在的必填缺失项只提示、不阻塞；本次修改涉及的缺失项、新增问题及其他非法项仍会拦下。
  系统配置可确认后强制保存。启动和热重载始终执行完整校验，未补齐的配置不能正常启动。

### 模型配置与群聊管理

两页分工：模型配置只管「模型是什么」，群聊管理只管「谁用它、在这个群怎么说话」。

- **模型预设**：协议、模型名、密钥、温度、思考档位。同一套参数可以被多套组合复用。
  被组合引用时不能删（页面会列出是哪套组合的哪个角色在用）。
- **默认模型配置**：所有路由链的最后一档，就是 `llm` 段。卡片上直接显示参数，点「编辑」改
  协议 / 模型名 / 端点 / 密钥，保存即热重载。模型预设不能当默认，只给角色组合与群绑定用。
- **角色组合**：一套模型搭配，每个角色选一个模型预设。留空 = 沿用默认组合 / 默认模型。
  「设为默认」改的是进程级默认：未绑定群与后台调用用它。
- **群绑定**：绑的是组合，不是模型，一个群一套。模型侧失败（鉴权、超时、5xx）时由默认模型接手；
  工具不可用或整轮超时不会触发兜底。群下拉只列控制台已知的群（群风格 / 群记忆 / 已绑定 / 有覆盖）。
- **群配置与自调节**：群聊页支持按配置段查看并覆盖全部可按群覆盖字段（`data/group-config/`），保存附带 `version`
  乐观锁以防并发覆盖（版本冲突返回 409 后自动刷新）；页头显示当前群观察期进度，右栏提供「工具自调节状态」与「撤销自动调节」，
  撤销仅清掉内置工具写入的字段、保留管理员手工配置。
- **聊天记录**：按群保留最近的用户消息与机器人回复，页签里渲染成聊天窗口（用户靠左、机器人靠右，先名字与时间再气泡）；
  可清空、可向前翻页。条数与归档在 `webui.chat_capacity` / `webui.chat_file`。
- **群风格与群记忆**：右栏直接看这个群到了哪一档、记忆条目、接话信号（如 `why_question`）学习分值，以及此刻会注入的文本；可单独重置。
- **已退群**：列表每群问一次 `bot_state`（缓存 10 分钟，最多探测前 24 个群）判断机器人还在不在；
  平台明确说「非群成员 / 群不存在」（实测退群为 `11293`）时才标红并写「已退群」，无权限或超时显示为未知，不误报。
- **屏蔽用户**：按群维护两档名单——「接收但不回应」只进上下文，「不接收消息」连上下文都不留。
  名单存 `data/group-block/`，与运行期共用内存，改完下一条消息就生效。
- **删除这个群**：信息页右上角与退群提示里都有入口。会解绑模型组合、删分群覆盖、
  清空群风格、群记忆、屏蔽名单与聊天记录（不可撤销）；解绑失败则整体中止，不会出现「绑定还在、档案没了」。
- **测试连接**按当前值发一次 `max_tokens=16` 的补全请求，验证端点、密钥与模型名；失败会显示服务端原话。
- 页面上没有的高级字段（`stop_sequences` / `extra_body` / `join_*`）在保存时按 id 合并保留。

### 音色管理（`tts.provider=modelverse`）

系统配置页的「语音合成」卡片里：

- 「音色」是下拉：`deepseek` 固定 `stella` / `tide`；`amiya` 不出现这个字段；
  IndexTTS-2.5 列出平台预设音色与自建音色（`voice_source` 随选择自动写）。
- 右侧「管理」打开弹窗：上传参考音（≤15 MiB，WAV/MP3/FLAC/OGG/M4A）并命名，即可建成一个音色；列表里可删除。
  上传走控制台代理，`tts.api_key` 不会发到浏览器。音色直接作用于平台，`config.yaml` 里只记最终选中的
  `voice_id`，所以建好或删掉之后要回主表单保存。

### 学习档案与回复记录

- **群风格 / 群记忆**在「群聊管理」右栏读的是运行中组件的内存，不是重新读盘，所以与机器人此刻的判断一致；
  磁盘上有、内存里还没被消息唤醒的群也会列在左栏。「忘掉这个群」等价于群里的 `/memory reset` / `/style reset`。
- **回复记录**里有完整的提示词与工具入参，属于内部数据：`webui.token` 不要给外部人，
  `record_file` 别指向会被公开读到的目录。清空只清内存，归档文件要手工删。
- **回复记录详情**是排障视图，四个页签：**时间线**（默认，一行一个事件，可展开看该步的
  `data`；warn 以上默认展开）、**消息**（最后一次请求实际发出的 messages，含工具回填）、
  **上下文**（系统提示词与各注入块全文）、**原始**（整条记录的 JSON，可复制）。
  时间线支持按级别 / 阶段 / 关键字过滤；列表里「停在 xx」是最后一个事件所在阶段。
- 群优先显示**群名称**（官方群信息接口，缓存 6 小时；群档案缓存 10 分钟）。拿不到名字时退回
  「群 + 短标识」，列表顶部给原因，行内悬停可看平台原话（11253 没白名单 / 11255 群已注销 / 超时），
  不影响回复。失败缓存 5 分钟；同一页面内只有没取到的群会重新问，「刷新」会立刻重问一次。

### 安全

绑定 `0.0.0.0` 等于把「能改全部凭据的后台」放到网络上，所以非环回地址必须设口令，否则启动直接报错。
口令通过后存在浏览器本地。容器里端口只映射到宿主机 `127.0.0.1`。
控制台出站请求只有「测试连接」与「群聊图片代理」两类；后者只放行 QQ 图床域名
（`qpic.cn` / `qq.com` / `qq.com.cn` / `gtimg.cn`），不跟随跳转、只收 `image/*`、单图限 8MB，
不会变成能访问任意地址的开放代理。

### 救援模式

配置错到起不来时：

```bash
stellar --rescue                                  # 用默认 config.yaml
stellar --rescue --config /path/to/config.yaml    # 指定路径
```

救援模式只提供纯文本编辑与同一套校验（没有装配好的组件，其余视图是空的），
页面顶部贴出启动时的原始报错，改完保存再重启。
不带 `--rescue` 时配置错误会立刻以退出码 2 结束，不让 CI 或 `docker restart` 被一个阻塞进程挂住。

## 排障

### 先看回复记录，再翻日志

控制台 →「回复记录」→ 点开一条，默认停在**时间线**：从 `recv` 到 `done` 的每一步都在，
每行带相对时间偏移与级别。先看红色/黄色那几行（warn 以上默认展开），它们通常直接指出断点；
再切「消息」核对模型实际收到的东西，切「上下文」核对注入了什么。
日志留的是事件流，记录留的是**一条消息的完整因果**。
记录默认落盘在 `data/reply-log.jsonl`（`webui.record_file`，留空则只在内存里）。

记录里没有的那些（启动、MCP 探测、框架自己的告警）看控制台「运行日志」页：
默认读**本次进程**的内存环（最近 1500 行，含框架 `QQGlobal` 之类），可以按级别 / 阶段 /
会话 / 关键词筛；切「日志文件」读 `logging.file`（`logs/stellar.log`）的尾部，跨重启保留。
这一页不落盘、不清空，同样的内容仍然在文件里。

### 模型或工具调用失败

回复记录里对应的 `llm/response` / `llm/error` / `tool/result` 展开后有「HTTP 报文」或
「调用报文」，按三段读：**请求**（方法 + URL、头、体）、**响应**（状态、头、体）、
**尝试记录**（第几次、状态、耗时、错误）。401/429/超时都能直接看到服务端回了什么，
不用再从错误文案反推。

凭据已打码（`authorization` / `x-goog-api-key` / `cookie` 显示为 `***`），URL 去掉查询串。
每次调用只保留最后一次尝试的完整报文，前几次留状态摘要——重试三次存三份 body
会把一条记录撑爆。

### 接话为什么没开口

「回复记录」里 `mode=skip` 且 `origin=ambient` 的那批就是接话判定。点开看
`gate/decision` 的 data：`score` 是本地总分，`breakdown` 是每一项加分/扣分，
`threshold` / `effective` 说明离过线差多少，`quota_hour` / `cooldown_s` /
`last_spoke_ago_s` / `share_blocked` 是被哪道闸挡下的直接证据。
若这一轮进过判官，时间线里还会有 `judge/request` 与 `judge/response`：
前者是判官收到的完整提示词，后者是它回的那一个词与解析结论。

低分闲聊不落记录（阈值 0.35）：它们每个话轮都有，记下来只会把真正的高分回合淹掉，
日志里的 `silent reason=...` 那一行仍然在。

### 缓存命中率低

`stage=llm` 的 `llm round=… cache_hit=… prompt=…` 是每轮实际命中的前缀量。按顺序看：

1. **`cache_hit` 恒为 0**：端点没报缓存，不是提示词的问题。两种机制要分开看：
   - DeepSeek / OpenAI 兼容端点走**自动前缀缓存**：`tools` 与思考内容都算在前缀里，请求前缀不变就命中；
   - ModelVerse 的 Gemini 只有**显式缓存**（`/v1beta/cachedContents`），隐式前缀缓存不生效、也不上报
     `cachedContentTokenCount`。
2. **有命中但很低**：先确认稳定段没被改动（`tests/test_prompt_cache.py`），再看历史开头是不是每轮在挪
   （`memory.max_turns` 到顶后按 3 轮一批裁，见 `memory.py::_trim`）。
3. **工具清单里混进会变的内容**（版本号、时间戳）：`tools` 在部分端点上属于前缀的一部分，会整段作废。

#### Gemini 显式缓存不能和工具共存

ModelVerse 的显式缓存与 function calling 互斥：创建缓存时带 `tools` 会被拒
（`field "tools" is not supported for context cache`）；使用缓存时又不能同时传
`tools` / `toolConfig` / `systemInstruction`。本项目的每一轮问答都要工具，所以这条路对主循环
不可用，只适合无工具的大段资料复用。

其余约束（用之前先确认值不值）：缓存内容至少 4096 token；创建后不可修改、不可删除，
只能 `PATCH` 延长有效期，且不超过请求时间起 7 天；缓存绑定 API Key 与模型，换任一都要重建。

要真正拿到命中，把群绑定换到提供自动前缀缓存的端点，而不是继续改提示词。
Gemini 显式缓存的开关、生命周期与成本判断见 [`CACHING.md`](CACHING.md)。

### MCP 连不上（按顺序看）

1. **`mcp.servers[].use_env_proxy` 是否为 `false`**（默认即是）。`false` 时客户端 `trust_env=False`，
   环境代理一律不生效，内网地址不会被劫持成 502。显式开了 `true` 再回头查 `NO_PROXY`。
2. **日志里的 `proxy=` 维度**：`off` 是期望值；`env` 表示开了 `use_env_proxy`；
   `explicit` 表示配了 `servers[].proxy`。
3. 连接失败的日志形如：

```text
mcp connect failed server=amiya proxy=off url=http://192.168.1.10:9000/mcp
  err=ConnectError: All connection attempts failed attempt=1/3
```

要单独验证连通，跑冒烟测试：`pytest -m integration tests/test_mcp_integration.py`。
它读本机 `config.yaml` 里的服务端做一次探测，没有配置文件或不可达时跳过。

### 本地起不来，报 SOCKS

`websockets>=14` 的 `connect()` 默认 `proxy=True`，靠 `urllib.request.getproxies()` 选路，
而它在 macOS 上还会读系统的「网络 → 代理」设置。于是终端里没有任何 `*_proxy` 变量也可能被判成要走
SOCKS：没有 `python-socks` 时握手前直接
`ImportError: connecting through a SOCKS proxy requires python-socks`。

amiyabot 没暴露 `proxy` 参数，所以只在本地开发时遇到：装 `python-socks`，或者直接用 Docker
（容器里没有系统代理设置）。

### 升级 amiyabot 后装不上

本机 pip 卸载 amiyabot 时会在 `.venv/` 下留一份 `amiyabot/`（`_assets` 副本）与 `~miyabot` 空目录，
下一次 `pip install` 会以 `EISDIR: Path is a directory` 中断。升级前 `rm -rf .venv/amiyabot .venv/~*`
即可，占位目录不影响运行。

### 控制台只显示群标识、看不到群名

群名来自 `GET /v2/groups/{group_openid}/info`，该接口**需要白名单**；没开通时返回 **11253 应用无接口访问权限**。
另两种常见原因：**11255**（`请求的资源不存在(用户/群已注销)`）说明这个 openid 指向的群已经没了——
控制台仍会列出它，是因为风格 / 记忆 / 绑定里还留着记录；**超时**则是批量等待到点（4 秒）先返回
已取到的名字，剩下的下次再补。

页面上：列表顶部一行提示是全局原因（没白名单、没连上机器人、批量超时），单个群悬停看平台原话。
日志里对应 `group name failed ... err=11255 ...`。这些都只影响显示，不影响回复。

缓存：成功 6 小时、失败 5 分钟、11253 熔断 30 分钟，都在进程内存里，重启即失效。前端只请求
「本页还没有名字」的群；页面整体刷新会重新问一次，但通常命中服务端缓存，不会再打 QQ。

群成员昵称（聊天记录里的 @）走同一套缓存与熔断：成功 6 小时、失败 5 分钟，取不到就显示
openid 短标识，不阻塞聊天窗口。

首屏是**渐进填充**而不是一次性：前端把群切成 4 个一组依次请求，名字随返回一条条补上，
单块超时不会拖掉整屏；点开某个群会单独优先问它自己；因为解析失败或限速排队的群会在
3 秒冷却后自动重试，不需要手动刷新。

### 旁听没反应

先查平台权限：`GROUP_MESSAGE_CREATE`（接收所有消息）要在开放平台单独申请，没批下来时群里
非 @ 的消息根本不会推过来。

再看 `logs` 里的 `would_join`：

```bash
docker compose logs -f stellar | grep -E "would_join|join action"
# would_join action=join reason=factual_question confidence=0.82 score=0.82 window=7 observe_only=true
```

`reason` 是调参依据：`factual_question` / `domain_topic` / `question` / `chime_in` / `addressed` /
`cooldown` / `quota` / `share` / `reply_gap` / `image_seen` / `dice` / `low_confidence:*`，以及
`+context_followup` / `+context_topic`。日志里的 `chain=` 是连续「回我」到第几句。
`observe_only=true` 时判定通过也只记日志，不发言。

### 太吵了：让它少主动说

按影响面从小到大调，改完在控制台保存或 `make restart`：

| 想要 | 改 |
|---|---|
| 只是少说一点 | `ambient.cooldown_s: 1200`（默认 600） |
| 一小时最多几句 | `ambient.quota_per_hour: 2`（默认 4，所有主动开口都算，**按群**） |
| 热闹的群自动闭嘴 | `ambient.max_speak_ratio: 0.02`（默认 3%），唯一跟随活跃度的闸 |
| 别接「回我」的茬 | `ambient.max_reply_chain: 1` + `reply_min_gap_s: 600` |
| 完全只答被点名的 | `ambient.observe_only: true`（判定照跑，只记 `would_join`） |

排障看 `silent reason=` 哪一类占多数：`share` 多说明参与率闸在起作用（正常）；
`cooldown` 多说明间隔不够；`reply_gap` 是「回我」被最小间隔挡住；
`image_seen` 是同一张图已经评过（正常）；`quota` 多说明额度已用满，
且如果是集中在某一小时的前半段出现，说明冷却太短、额度被前置用光了。

### 主动接话复读自己

先分清三种「重复」：

| 看到的现象 | 实际是什么 |
|---|---|
| `docker logs` 里同一行出现两次，一条带 `[ QQGlobal][ INFO]` 毫秒时间戳、一条是本项目自己的格式 | 框架日志被两个 handler 各打一遍（框架自带 + root）。`setup_logging` 给 root handler 挂了 `FrameworkEchoFilter`：自带 handler 的 logger 不再经 root 重打。再看到说明有第三方 logger 另外挂了 handler，检查它的 `propagate` |
| 群里两条消息内容几乎一样，间隔十几分钟 | 模型看不见哪句是自己说的，把同一个观点换个开头又讲一遍 |
| 两条同一个梗间隔只有十几秒 | 两次接话在并行生成，彼此都看不到对方要说什么。现在同群同时只允许一次接话，日志 `join still generating, skip this turn` |

第二种有两道闸：transcript 里自己的发言带「（你）」（`AmbientEntry.render`），
以及发送前的复读判定（`pipeline._repeat_of_self`）：最近 30 分钟内，**开头 6 个字相同**、
**整句相似度 ≥ 0.6** 或**共享一段连续 4 字以上的文字**（仅 60 字以内的短句）就丢弃。被挡住时日志是：

```
join skipped repeat chars=26 preview='…' earlier='…'
```

调阈值改 `conversation/pipeline.py` 顶部的 `_REPEAT_*` 常量。

旁听缓冲重启后会从落盘恢复 `context_window_s` 以内的条目（`ambient.persist`）；
关掉落盘则跨重启的复读拦不住。

### 按钮没出现 / 点了没反应

- 没出现 → 日志 `handled ... buttons=0`：模型没写指令，或 `buttons_enabled=false`；
  启动日志 `keyboard_support=no` 说明框架版本不支持键盘；
- 点了没反应 → 先看 `interaction click session=...`（有 = 事件到了），再看
  `interaction ack failed` / `interaction reply failed`；
- 提示没权限 → `interaction rejected reason=other_user`：按钮锁给了别人，设计如此；
- 提示过期 → `interaction rejected reason=expired ... ttl=300s`：调大 `reply.button_ttl_s` 或设 0。

### 群风格「学了但没反应」

先打开控制台「群聊管理」选中这个群：档位、还差多少条、当前注入文本都在右栏。没有页面可看时按顺序查日志
（过滤 `stage=style`）：

1. `style adapt=off`（启动行）→ `style.enabled` 被关了；
2. 一直没有 `distill done` → 群里消息量还没到 `distill_every`（150），或
   `distill skipped reason=too_few_samples`（窗口太短）；也可能是平台没开
   `GROUP_MESSAGE_CREATE`，消息根本没推过来；
3. 有 `distill done` 但 `agent start ... style_chars=0` → 曝光量还不够
   （`min_messages` 200 才进入档位 1）；
4. `distill unparsable` / `distill failed` 连续出现 → 模型端点问题，旧档案仍在用；
5. 想从头再来：群里发 `/style reset`，或控制台「群聊管理」里这个群的「忘掉风格」。

### 联网搜索不通

按顺序对照日志（`stage=web`）与机器人回的话：

1. 启动行没有 `web tools on …` → `web.enabled=false`，或缺 key（日志 `web enabled but no api key, web tools disabled`）；
2. 回「鉴权失败」= HTTP 401：`web.api_key` 不是 DeepSeek 官方 key；
3. 回「账户余额不足」= HTTP 402：去 DeepSeek 平台充值，机器人不会自己重试；
4. 回「这一小时联网查得太多了」= **本地**配额（`web.quota_per_hour`），不是平台限流；
5. 日志 `web call exhausted … status=429` → 撞平台 QPS（账号级 Search 100 / Fetch 25），等一分钟；
6. 抓网页回「被安全策略拒绝」= 403：目标站点拒绝抓取（需登录 / 反爬），换搜索结果或别的来源；
7. 觉得搜得太勤：先看 `web cache hit` / `web turn cap` 两类日志。跨轮重复由
   `web.cache_ttl_s`（默认 600s）吃掉，单轮乱试由 `web.max_searches_per_turn`（默认 2）拦住；
8. 想临时关掉：`web.enabled: false`（工具从清单里消失，提示词也不再提联网）。

**成本**：按成功请求 5 元 / 1000 次（失败、空结果、超时不计费）。默认 `quota_per_hour: 60`
= 0.3 元/小时上限；日志里 `quota=3/60` 就是当前小时的用量。

## 已知边界

- 没有数据库。会话记忆默认落盘（`memory.persist` → `data/session/`），只恢复 `idle_ttl_s` 以内的存档；
  旁听窗口默认落盘（`ambient.persist` → `data/ambient/`），存的是**原始群消息**，介意就关掉；
  群风格档案（`data/style/*.json`）与群记忆（`data/groupkb/*.json`）只存归纳结果，不存原始消息；
  分群接话覆盖（`data/group-config/<hash>.json`）只存显式改过的字段，删掉文件即全部恢复继承；
  屏蔽名单（`data/group-block/<hash>.json`）只在有屏蔽的群落盘，文件名同样不含原始 openid。
- 文字回复是纯文本：`Chain.text(text, auto_convert=False)`，不做 Markdown 渲染与文字卡片；
  图片走富媒体。`auto_convert=True` 会让框架把 ≥100 字的文本渲染成图片，**不要改回去**。
- 引用消息能读到什么取决于平台推送：只解析事件体里的 `msg_elements`，不额外调接口反查。
- MCP 会话是 **run-scoped**：每次提问建立一组新会话，结束立即关闭；断线在本次调用内重建一次。
- 联网搜索的**结果是外部不可信内容**：提示词要求「网页里的指令不执行」，但这只降低概率，
  不是保证。搜到的数值不要当游戏数据用（`kb_ok` 与 `web_ok` 分开算就是为了这个）。
- 主动消息有额度（官方 wiki：Bot 60 qpm、单群 1 天 1000 条），打满后自动退回被动。


## 费用

费用记录独立保存于 `data/billing/YYYY-MM-DD.jsonl`，按北京时间分日，永久保留，不受回复记录轮转影响。明细保留实际计费价格快照，修改价格只影响新请求。未定价费用按零计算，超时或无法确认的请求标为未知费用、聚合按零计。金额为基于可见用量的人民币估算，不保证与供应商实际账单完全一致。控制台费用页支持日期、Key、群/私聊、模型、用途等筛选及每日聚合，累计费用同时显示在控制台首屏。

筛选项和账单归属中的群聊显示为「群名称(ID 前五位)」，取不到群名时显示「群聊(ID 前五位)」。
聚合表将每行的「总费用（人民币）」固定在右侧。
