# Gemini 显式缓存

AstraFlow 的 Gemini 只提供**显式**缓存：平台不会因为「前缀一样」自动命中，也不会返回
隐式命中的数字。要用缓存，得先把稳定的那一段建成一个 `cachedContents` 对象，
之后每次请求只带它的 `cache_id`。

## 它省的是什么

一次请求的 prompt 里，稳定段（人设 + 回复风格 + 输出格式 + 服务端说明）逐字节相同，
却每轮都要重新计费。建成缓存后：

| | 每轮发送 | 计费 |
|---|---|---|
| 不开缓存 | 稳定段 + 历史 + 本轮 | 全部按输入价 |
| 开缓存 | `cachedContent` + 历史 + 本轮 | 稳定段按缓存读取价，其余按输入价 |

稳定段实测在 4000–4600 token 之间（人设占大头），刚好越过平台 4096 的最低门槛。

## 硬约束

| 约束 | 含义 |
|---|---|
| **与 `tools` 互斥** | 创建时带 `tools` 会 400；使用缓存时也不能带 `systemInstruction` / `tools` / `toolConfig` |
| 最低 4096 token | 低于门槛创建失败。代码按 2400 字符先挡一道，免得反复发注定失败的请求 |
| 内容不可改、不可删 | 只能 `PATCH` 延长有效期；内容变了只能新建，旧的自然过期 |
| 绑定 API Key 与模型 | 换 key 或换模型都要重建 |
| 有效期 | 创建时给 `ttl`，最短 60 秒，单次不超过 7 天 |

**第一条决定了它只对「无工具的调用」有用。** 对话主循环每轮都要 MCP 工具，所以走不了
这条路；能吃到的是接话（`Agent.run(mode="join")` 已不带工具）、以及将来任何纯文本的后台调用。
需要工具又想省钱，方向是换端点或用更便宜的模型，不是缓存。

## 开关

```yaml
profiles:
  items:
    - id: "p3"
      llm:
        provider: astraflow_gemini
        model: "gemini-3.8-flash"
        cache: true          # 关掉时连记账文件都不碰
        cache_ttl_s: 3600    # 秒；到期前会自动续期
```

只有 `astraflow_gemini` 认这两个字段。其他 provider 配上也不生效——它们走 OpenAI 兼容层，
自带自动前缀缓存，没有显式缓存这一说。

## 生命周期

```
ensure(稳定段)
  ├─ 字符数 < 2400            → 放弃，走普通请求（不发网络请求）
  ├─ 本地记账未过期            → 直接复用 cache_id
  ├─ 本地记账快过期（<5 分钟）  → PATCH 续期；失败就重建
  └─ 没有记账                → POST /cachedContents
        └─ 非 200            → 记入本进程黑名单，这一份内容不再尝试
```

请求发出后如果服务端回 400（缓存过期 / 被清），会清掉本地记账、退回带
`systemInstruction` 的普通请求重发一次。**缓存故障不会让回答失败**，最多让这一轮不省。

记账落在 `data/gemini-cache.json`（与群记忆、群风格同级，容器里在命名卷上），
进程重启后未过期的缓存继续复用，不必重新付创建费。文件损坏按空表处理。

## 成本判断

显式缓存按三段计费：创建时全部 token 计一次输入费、存储期按时长计费、使用时按缓存读取价计费。

**稳定段只有 4k、每小时调用不到十次时，存储费可能吃掉大部分收益。** 判断方法：

```
每天省下 ≈ 稳定段 tokens × (1 - 缓存读取折扣) × 每天调用次数
每天存储 ≈ 稳定段 tokens × 24 小时 × 存储单价
```

两者同量级时不要开——它还带来「内容一变就作废、不可删除、要续期」的运维负担。
缓存真正划算的形态是**把稳定段做厚**（几万 token 的固定资料），把存储费摊薄。

## 排障

| 现象 | 看哪里 |
|---|---|
| 日志有 `cache created` 但 `cache_hit` 仍是 0 | 走的是另一个 provider（只有 `astraflow_gemini` 会填 `cachedContentTokenCount`） |
| `cache create failed … status=400` | 稳定段不到 4096 token，或该模型不在平台的缓存支持列表里 |
| `cache rejected, retrying without cache` | 缓存过期或被清；已自动降级，不需要人工处理 |
| 账单里出现存储费但命中很少 | TTL 设太长而调用稀疏，把 `cache_ttl_s` 调小 |

命中量看回复记录里每次调用的 `request.cached` 与 `cache_hit_tokens`；
`cache_hit_tokens` 缺键表示「这个端点不报缓存」，不是「没命中」。

## 与隐式缓存的区别

| | 隐式（DeepSeek / OpenAI 兼容） | 显式（本页） |
|---|---|---|
| 要不要配置 | 不用，自动 | `cache: true` |
| 能不能带工具 | 能，工具声明也在前缀里 | 不能 |
| 命中怎么报 | `prompt_cache_hit_tokens` / `cached_tokens` | `cachedContentTokenCount` |
| 内容变了 | 自动失效重算 | 要新建，旧的等过期 |

两条路的取舍见 [`OPERATIONS.md`](OPERATIONS.md) §缓存命中率低。
