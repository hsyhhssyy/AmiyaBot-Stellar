# 模型预设与角色组合

一句话：`profiles.items` 只是**参数**，`role_presets` 说「谁用哪套参数」，`bindings`
说「哪个群用哪套组合」。加一处后台调用不用再造一份模型配置结构，换一个群的模型也不用改参数。

## 三层结构

```
profiles.items[]        模型预设：provider / model / key / 温度 / 思考档位
        │
        └── role_presets[].roles
              ├── chat            对话（群友看得见；可被群绑定替换）
              └── join_prefilter  接话前判断「要不要开口」

stickers.learn_profile  表情包打标：全局唯一，不进角色组合、不跟群换
video.profile           视频理解：全局唯一，留空则沿用当前会话模型

profiles.active         默认组合：未绑定群 + 全部后台调用用它
profiles.bindings[]     群 → 一套组合，只替换该群的 chat；失败由默认模型接手
llm 段                  默认模型配置：唯一能当「默认」的那套，页面顶部直接编辑
```

一个模型预设可以被多套组合引用；装配时只给「被默认组合或群绑定组合引用到」的模型建客户端，
没被引用的不占连接池。

## 为什么分两层

- **模型参数**和**谁用它**是两件会分别变化的事。同一个 Gemini 端点，对话和预筛可能都想用，
  也可能只有一个想用；混在一张表里，复制三次参数就漂了。
- **一套组合**表达的是「这个群/这个进程的模型搭配」，例如「Gemini 对话 + DeepSeek 预筛」。
  群绑定必须是组合：只绑模型的话，群里「说话用贵的、判断用便宜的」就表达不出来。
- 对话要语气和判断力，值得用好模型；预筛只输出「接 / 不接」，便宜模型就够。
- 表情包打标是**全局唯一的业务配置**（`stickers.learn_profile`）：它跟的是「表情包」这个功能，
  不跟群走，也不该被某套组合顺手换掉——否则换个群绑定就悄悄改了打标模型。

## 配置

```yaml
profiles:
  items:
    - id: "cheap"
      name: "便宜"
      llm:
        provider: openai
        base_url: "https://api.deepseek.com/v1"
        model: "deepseek-flash"
    - id: "chat"
      name: "对话"
      llm:
        provider: gemini
        model: "gemini-3.8-flash"
  role_presets:
    - id: "main"
      name: "Gemini 对话 + DeepSeek 预筛"
      roles:
        chat: "chat"
        join_prefilter: "cheap"
  active: "main"
  bindings:
    - group: "B1A2C3D4..."
      preset: "main"
```

规则：

- 组合里的值是**模型预设 id**，写不存在的 id 启动直接报错，不静默退回。
- 角色留空 = 沿用上一层：群绑的组合 → 默认组合 → 默认模型（`llm` 段）。
- 群绑定只填一套组合：不做多档链。模型失败由默认模型接手，不再按群排先后。
- `active` 是进程级的：未绑定群的对话与接话预筛都从它取值，不能按群区分。
- 默认模型只有一处：`llm` 段。模型预设**不能**当默认——它们只被角色组合和群绑定消费。
- 群绑定只替换 `chat`：后台角色是进程级资源，不跟着群走。
- 表情包打标与视频理解不进组合：分别固定读 `stickers.learn_profile` 与 `video.profile`（在「系统配置」对应卡片选模型预设，`video.profile` 留空时沿用当前会话模型）；
  组合里写 `sticker_learn` 会被忽略。
- 旧写法（`default` / `roles` / `bindings[].profiles`）读进来会折成组合，行为不变：
  `default` 与 `roles` 合成一套「原有配置」，群绑的模型预设各折成一套只含 `chat` 的组合。
  在控制台保存一次即写回新结构。

## 控制台

两个页面，职责不重叠：

- **模型配置**：顶部是「默认模型配置」（参数 + 编辑 + 测试连接），中间是模型预设，下面是角色组合。
  顶部那张卡编辑的就是 `llm` 段——模型相关的编辑都在这一页完成，不用去别的页面。
  「设为默认」改 `active`。
- **群聊管理**：顶部「所有群 · 默认」选默认组合，左侧列表选群，右侧改该群的组合、接话覆盖、群风格与群记忆。

保存只提交改动的那一段（只改 `active` 不会重写预设，只改绑定不会重写组合）。

模型预设弹窗里的「复用提示词缓存 / 缓存有效期」只在 `provider = gemini` 时有用，
见 [`CACHING.md`](CACHING.md)。

## 新增一个角色

四步，顺序不能反：

1. `config/models.py`：加 `ROLE_XXX` 常量，并加进 `LLM_ROLES` 与 `ROLE_LABELS`；
   `RoleBindings` 加同名字段。**没接线的角色不要加进 `LLM_ROLES`**——配置里能填、
   系统不认，比没有这个字段更糟。
2. `Settings.profile_for_role`：有别的兜底来源（像表情打标读 `stickers.learn_profile` 那样）就在这里补。
3. `app.py` 装配：`presets_in_use()` 会自动把它算进去，`role_profiles` 会自动带上，
   不需要改 `wanted`。消费点用 `pool.for_role(ROLE_XXX)` 或 `settings.llm_for_role(...)` 取。
4. 控制台：`schema.py` 不需要改（角色下拉由 `role_labels` 驱动），前端也不用改。

`tests/test_roles.py` 锁住兜底规则与校验；新增角色时在那里加一条断言即可。

## 启动日志

```text
llm chat=对话 preset=Gemini 对话 + DeepSeek 后台 provider=gemini model=gemini-3.8-flash proxy=off default=deepseek-flash
role models=join_prefilter->便宜
group ai bindings=<群>->对话
```

第一行是「实际会回话的模型」与默认模型，第二行是角色指派，第三行是群绑定（链尾的默认模型
不打印）。排障先看这三行：`role models` 里没有某个角色，就是那一路还在用默认组合或默认模型。

## 常见误配

| 现象 | 原因 |
|---|---|
| 组合配了没反应 | 组合没被设为默认，也没被任何群绑定——它只是一份存在配置里的组合 |
| 角色配了没反应 | 指向的 id 拼错——不会静默退回，启动会报错；先看启动日志 |
| 后台任务比对话还贵 | 组合里没写后台角色，落到了默认组合的同一条 `chat` 或默认模型 |
| 某个群不走绑定 | 绑定只对群聊生效，私聊与频道恒走默认组合 |
| 保存后默认组合清空 | 默认组合指向的组合被删了；删除时页面会一并把 `active` 清空 |