/* ==========================================================================
   回复记录详情：一条记录的完整链路（摘要卡 + 时间线 / 消息 / 上下文 / 原始）。
   抽成组件是因为两个地方要看它——「回复记录」页的主视图，和「群聊管理 → 聊天记录」
   点机器人消息后弹的抽屉。两份拷贝迟早会漂移，排障时最容易踩这个坑。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, reactive, computed, watch } = Vue;
  const S = window.Stellar;

  const LEVEL_RANK = { debug: 0, info: 1, warn: 2, error: 3 };
  // data 里这些键放的是长文本：单独成块显示，其余字段仍以 JSON 呈现
  const LONG_KEYS = [
    "system",
    "turn",
    "prompt",
    "text",
    "content",
    "after",
    "model_input",
    "rendered",
    "preview",
    "raw_preview",
    "user",
    "assistant",
  ];
  // 这些键是「一次外部调用的报文」：排在最前，并按请求/响应拆开读
  const WIRE_KEYS = ["http", "wire"];
  // 对象块的展示顺序：报文 → 请求参数 → 响应 → 新增消息 → 其余
  const BLOCK_ORDER = ["http", "wire", "request", "response", "new", "messages", "tool_calls", "usage", "attempts"];
  const BLOCK_LABELS = {
    http: "HTTP 报文",
    wire: "调用报文",
    request: "请求参数",
    response: "响应",
    new: "本轮新增消息",
    messages: "消息",
    tool_calls: "工具调用",
    usage: "token 用量",
    attempts: "尝试记录",
    params: "参数",
    result: "结果",
  };

  function blockRank(key) {
    const index = BLOCK_ORDER.indexOf(key);
    return index < 0 ? BLOCK_ORDER.length : index;
  }

  function splitData(data) {
    const empty = { scalars: null, texts: [], blocks: [] };
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      return { ...empty, scalars: data };
    }
    const scalars = {};
    const texts = [];
    const blocks = [];
    for (const [key, value] of Object.entries(data)) {
      if (typeof value === "string" && value.length > 80 && LONG_KEYS.includes(key)) {
        texts.push({ key, value });
      } else if (value && typeof value === "object") {
        if (Array.isArray(value) ? value.length && typeof value[0] === "object" : Object.keys(value).length) {
          blocks.push({ key, value });
        } else {
          scalars[key] = value;
        }
      } else {
        scalars[key] = value;
      }
    }
    blocks.sort((left, right) => blockRank(left.key) - blockRank(right.key));
    return { scalars, texts, blocks };
  }

  function httpSections(value) {
    // 请求与响应各自成块：混在一个 JSON 里，找状态码要人肉滚
    const out = [];
    const request = value.request || {};
    const head = [request.method || value.method || "", request.url || value.url || ""]
      .filter(Boolean)
      .join(" ");
    const req = [];
    if (head) req.push(head);
    if (value.protocol) req.push(`协议：${value.protocol}${value.server ? ` · ${value.server}` : ""}`);
    if (value.params) req.push(`参数：\n${JSON.stringify(value.params, null, 2)}`);
    if (request.headers) req.push(`头：\n${JSON.stringify(request.headers, null, 2)}`);
    if (request.body) req.push(`体（${request.body_chars || request.body.length} 字）：\n${request.body}`);
    if (req.length) out.push({ key: "request", label: "请求", text: req.join("\n\n") });

    const response = value.response || {};
    const res = [];
    if (response.status !== undefined) {
      res.push(`状态：${response.status}${value.ms ? ` · ${value.ms}ms` : ""}`);
    }
    if (response.headers) res.push(`头：\n${JSON.stringify(response.headers, null, 2)}`);
    if (response.body) res.push(`体（${response.body_chars || response.body.length} 字）：\n${response.body}`);
    if (value.result) res.push(`结果（${value.result_chars || value.result.length} 字）：\n${value.result}`);
    if (value.error) res.push(`错误：${value.error}`);
    if (res.length) out.push({ key: "response", label: "响应", text: res.join("\n\n") });

    if (value.attempts && value.attempts.length) {
      out.push({ key: "attempts", label: "尝试记录", text: JSON.stringify(value.attempts, null, 2) });
    }
    return out;
  }

  function copyText(text, label) {
    const body = String(text ?? "");
    const done = () => S.toast(`${label}已复制`, "success");
    const fail = () => S.toast("复制失败，请手动选中", "error");
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(body).then(done).catch(fallback);
      return;
    }
    fallback();

    function fallback() {
      try {
        const area = document.createElement("textarea");
        area.value = body;
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        document.execCommand("copy");
        document.body.removeChild(area);
        done();
      } catch {
        fail();
      }
    }
  }

  const StRecordDetail = {
    name: "StRecordDetail",
    props: {
      // 完整记录（/api/records/{id} 返回的 record）；为空时什么都不画
      record: { type: Object, default: null },
    },
    setup(props) {
      const traceFilter = reactive({ level: "", stage: "", q: "" });
      const view = ref("timeline");
      const expanded = reactive({});

      const levelOptions = [
        { label: "全部级别", value: "" },
        { label: "info 以上", value: "info" },
        { label: "警告以上", value: "warn" },
        { label: "仅错误", value: "error" },
      ];
      const viewOptions = [
        { label: "时间线", value: "timeline" },
        { label: "消息", value: "messages" },
        { label: "上下文", value: "context" },
        { label: "原始", value: "raw" },
      ];

      const rec = computed(() => props.record || {});
      const trace = computed(() => rec.value.trace || []);
      const messages = computed(() => (rec.value.context || {}).messages || []);
      const stages = computed(() => rec.value.stages || []);

      const stageOptions = computed(() => {
        const seen = new Set();
        for (const item of trace.value) if (item.stage) seen.add(item.stage);
        return [{ label: "全部阶段", value: "" }].concat(
          Array.from(seen).map((name) => ({ label: name, value: name })),
        );
      });

      const traceRows = computed(() => {
        const min = LEVEL_RANK[traceFilter.level || "debug"] ?? 0;
        const stage = traceFilter.stage;
        const needle = traceFilter.q.trim().toLowerCase();
        return trace.value
          .filter((item) => (LEVEL_RANK[item.level || "info"] ?? 1) >= min)
          .filter((item) => !stage || item.stage === stage)
          .filter((item) => {
            if (!needle) return true;
            return `${item.stage} ${item.event} ${item.summary}`.toLowerCase().includes(needle);
          })
          .map((item) => {
            const { scalars, texts, blocks } = splitData(item.data);
            const payload = item.data || {};
            const http = payload.http || payload.wire || null;
            const status = http && http.response ? http.response.status : undefined;
            const isObjectScalars = scalars !== null && typeof scalars === "object";
            return {
              ...item,
              texts,
              blocks,
              scalars,
              hasScalars: isObjectScalars && Object.keys(scalars).length > 0,
              scalarText: isObjectScalars ? "" : JSON.stringify(scalars),
              badge: status === undefined || status === null ? "" : `HTTP ${status}`,
            };
          });
      });

      const shadowed = computed(() => traceRows.value.length < trace.value.length);

      function levelType(level) {
        if (level === "error") return "error";
        if (level === "warn") return "warning";
        if (level === "debug") return "default";
        return "info";
      }

      function isOpen(item) {
        if (item.seq in expanded) return expanded[item.seq];
        // 警告与错误默认展开：这条记录出事的那一步不用再点一次
        return (LEVEL_RANK[item.level || "info"] ?? 1) >= 2;
      }

      function toggle(item) {
        expanded[item.seq] = !isOpen(item);
      }

      const contextBlocks = computed(() => {
        const ctx = rec.value.context || {};
        return [
          { key: "system", label: "系统提示词", text: ctx.system || "" },
          { key: "style", label: "群风格块", text: ctx.style || "" },
          { key: "memory", label: "群记忆块", text: ctx.memory || "" },
          { key: "group", label: "群近况块", text: ctx.group || "" },
        ];
      });

      const summaryRows = computed(() => {
        const item = rec.value;
        if (!item.id) return [];
        const user = item.user || {};
        const agent = item.agent || {};
        return [
          ["时间", S.fmtClock(item.ts)],
          ["账号", item.account_name || item.account_id || "—"],
          ["耗时", S.fmtMs(item.ms)],
          ["状态", S.statusMeta(item.status).label],
          ["模式", S.modeMeta(item.mode).label],
          ["来源", item.origin || "—"],
          ["用户", `${user.name || "—"}${user.admin ? "（管理员）" : ""}`],
          ["会话", item.session_key || "—"],
          ["渠道", `${S.channelMeta(item.channel).label}${item.channel_id ? ` · ${S.groupLabel(item.channel_id)}` : ""}`],
          ["消息", item.message_id || "—"],
          ["轮次", String(agent.rounds ?? 0)],
          ["工具", `${(agent.tool_calls || []).length} 次 · 失败 ${(agent.tool_calls || []).filter((call) => !call.ok).length}`],
          ["tokens", String(agent.tokens ?? 0)],
          ["降级", agent.degraded ? agent.reason || "是" : "否"],
          ["事件", `${trace.value.length} 个${rec.value.trace_dropped ? ` · 丢弃 ${rec.value.trace_dropped}` : ""}`],
        ];
      });

      const rawJson = computed(() => {
        if (!props.record) return "";
        try {
          return JSON.stringify(props.record, null, 2);
        } catch {
          return String(props.record);
        }
      });

      function rawOf(data) {
        try {
          return JSON.stringify(data, null, 2);
        } catch {
          return String(data);
        }
      }

      function isWire(key) {
        return WIRE_KEYS.includes(key);
      }

      function blockLabel(key) {
        return BLOCK_LABELS[key] || key;
      }

      // 换一条记录时把页签、过滤与折叠都恢复默认：上一次的折叠状态留着，
      // 会刚好把新记录出事的那一步藏起来。
      watch(
        () => rec.value.id,
        () => {
          for (const key of Object.keys(expanded)) delete expanded[key];
          traceFilter.level = "";
          traceFilter.stage = "";
          traceFilter.q = "";
          view.value = "timeline";
        },
      );

      return {
        traceFilter, view, expanded, viewOptions, levelOptions, stageOptions,
        rec, trace, traceRows, shadowed, messages, stages, contextBlocks, summaryRows, rawJson,
        levelType, isOpen, toggle, rawOf, httpSections, isWire, blockLabel, copyText,
        S,
      };
    },
    template: `
      <div v-if="rec.id" class="stack">
        <n-card size="small">
          <template #header>
            <div class="row row-wrap">
              <n-tag size="small" :bordered="false" :type="S.statusMeta(rec.status).type">
                {{ rec.status_text || S.statusMeta(rec.status).label }}
              </n-tag>
              <n-tag size="small" :bordered="false" :type="S.modeMeta(rec.mode).type">
                {{ S.modeMeta(rec.mode).label }}
              </n-tag>
              <span class="muted mono" style="font-size: 11.5px">{{ rec.id }}</span>
            </div>
          </template>
          <template #header-extra>
            <div class="row" style="gap: 6px">
              <n-button quaternary size="tiny" @click="copyText(rec.id, '记录 ID')">复制 ID</n-button>
              <n-button quaternary size="tiny" @click="copyText(rawJson, '整条记录')">复制 JSON</n-button>
            </div>
          </template>
          <dl class="kv-list kv-compact">
            <template v-for="row in summaryRows" :key="row[0]">
              <dt>{{ row[0] }}</dt><dd class="mono">{{ row[1] }}</dd>
            </template>
          </dl>
          <div v-if="rec.notes && rec.notes.length" class="row row-wrap" style="margin-top: 8px">
            <n-tag v-for="(note, index) in rec.notes" :key="index" size="tiny" :bordered="false" type="warning">{{ note }}</n-tag>
          </div>
          <div v-if="rec.error" class="probe-line err" style="margin-top: 8px">
            {{ rec.error.type || '出错' }} · {{ rec.error.stage || '—' }}：{{ rec.error.message || '' }}
          </div>
          <div v-if="stages.length" class="row row-wrap" style="margin-top: 8px">
            <n-tag v-for="stage in stages" :key="stage.name" size="tiny" :bordered="false">
              {{ stage.name }} {{ S.fmtMs(stage.ms || 0) }}
            </n-tag>
          </div>
        </n-card>

        <div class="row-between row-wrap" style="gap: 8px">
          <div class="seg-bar" role="tablist">
            <button
              v-for="option in viewOptions"
              :key="option.value"
              type="button"
              role="tab"
              class="seg-btn"
              :class="{ 'is-active': view === option.value }"
              :aria-selected="String(view === option.value)"
              @click="view = option.value"
            >
              {{ option.label }}
            </button>
          </div>
          <span class="muted mono" style="font-size: 11.5px">
            {{ trace.length }} 个事件
          </span>
        </div>

        <n-card v-if="view === 'timeline'" size="small">
          <div class="row row-wrap trace-toolbar">
            <n-select v-model:value="traceFilter.level" :options="levelOptions" size="small" style="width: 130px" />
            <n-select v-model:value="traceFilter.stage" :options="stageOptions" size="small" style="width: 130px" />
            <n-input v-model:value="traceFilter.q" size="small" clearable placeholder="搜事件、阶段、摘要" style="flex: 1; min-width: 150px" />
          </div>
          <div class="muted" style="font-size: 11.5px; margin: 6px 0 2px">
            <template v-if="shadowed">{{ traceRows.length }}/{{ trace.length }} 个事件（已过滤）· </template>
            共 {{ trace.length }} 个事件，时间偏移相对收到消息
          </div>

          <div v-if="!trace.length" class="empty-line">
            这条记录没有事件流（记录结构升级前写入）。切到「原始」看已有的字段。
          </div>
          <div v-else-if="!traceRows.length" class="empty-line">没有匹配的事件。</div>
          <div v-else class="trace-list">
            <div
              v-for="item in traceRows"
              :key="item.seq"
              class="trace-row"
              :class="'lv-' + (item.level || 'info')"
            >
              <div class="trace-head" @click="toggle(item)">
                <span class="trace-t mono">+{{ item.t || 0 }}ms</span>
                <n-tag size="tiny" :bordered="false" :type="levelType(item.level)">
                  {{ item.stage }}
                </n-tag>
                <span class="trace-event mono">{{ item.event }}</span>
                <span class="trace-sum">{{ item.summary }}</span>
                <span v-if="item.badge" class="trace-badge mono">{{ item.badge }}</span>
                <span class="trace-caret">{{ isOpen(item) ? '−' : '+' }}</span>
              </div>
              <div v-if="isOpen(item)" class="trace-body">
                <template v-for="part in item.texts" :key="part.key">
                  <div class="trace-label">{{ part.key }}</div>
                  <pre class="code-block trace-text">{{ part.value }}</pre>
                </template>
                <template v-for="block in item.blocks" :key="block.key">
                  <template v-if="isWire(block.key)">
                    <template v-for="section in httpSections(block.value)" :key="section.key">
                      <div class="trace-label">{{ blockLabel(block.key) }} · {{ section.label }}</div>
                      <pre class="code-block trace-text">{{ section.text }}</pre>
                    </template>
                  </template>
                  <template v-else>
                    <div class="trace-label">{{ blockLabel(block.key) }}</div>
                    <pre class="code-block trace-text">{{ rawOf(block.value) }}</pre>
                  </template>
                </template>
                <template v-if="item.hasScalars">
                  <div class="trace-label">字段</div>
                  <pre class="code-block trace-text">{{ rawOf(item.scalars) }}</pre>
                </template>
                <template v-if="item.scalarText">
                  <div class="trace-label">data</div>
                  <pre class="code-block trace-text">{{ item.scalarText }}</pre>
                </template>
                <div
                  v-if="!item.texts.length && !item.blocks.length && !item.hasScalars && !item.scalarText"
                  class="muted"
                  style="font-size: 11.5px"
                >
                  这一步没有附加数据。
                </div>
              </div>
            </div>
          </div>
        </n-card>

        <n-card v-else-if="view === 'messages'" size="small" title="最后一次请求的消息">
          <template #header-extra>
            <n-button
              quaternary
              size="tiny"
              @click="copyText(messages.map((m) => m.role + ': ' + m.content).join('\\n\\n'), '全部消息')"
            >
              复制全部
            </n-button>
          </template>
          <div v-if="!messages.length" class="empty-line">这次没有模型调用（命令、跳过或出错在调用之前）。</div>
          <div v-else class="stack" style="gap: 8px">
            <div v-for="(message, index) in messages" :key="index" class="msg-row">
              <div class="row row-wrap" style="gap: 6px">
                <n-tag size="tiny" :bordered="false">{{ index + 1 }} · {{ message.role }}</n-tag>
                <span class="muted mono" style="font-size: 11px">{{ message.chars }} 字</span>
                <span v-if="message.name" class="muted mono" style="font-size: 11px">name={{ message.name }}</span>
                <span v-if="message.tool_call_id" class="muted mono" style="font-size: 11px">id={{ message.tool_call_id }}</span>
                <span v-if="(message.images || []).length" class="muted" style="font-size: 11px">图 {{ message.images.length }} 张</span>
                <n-button quaternary size="tiny" style="margin-left: auto" @click="copyText(message.content, '消息内容')">复制</n-button>
              </div>
              <pre class="code-block" style="margin-top: 6px; max-height: 260px">{{ message.content || '（空）' }}</pre>
              <div v-if="(message.tool_calls || []).length" class="stack" style="gap: 4px; margin-top: 6px">
                <div v-for="(call, callIndex) in message.tool_calls" :key="callIndex" class="muted mono" style="font-size: 11px">
                  → {{ call.name }}({{ JSON.stringify(call.arguments) }})
                </div>
              </div>
            </div>
          </div>
        </n-card>

        <n-card v-else-if="view === 'context'" size="small" title="上下文块">
          <div class="stack" style="gap: 10px">
            <div class="muted" style="font-size: 11.5px">
              历史 {{ (rec.context || {}).history || 0 }} 条 · 共 {{ (rec.context || {}).history_chars || 0 }} 字
            </div>
            <n-collapse>
              <n-collapse-item
                v-for="block in contextBlocks"
                :key="block.key"
                :name="block.key"
                :title="block.label + ' · ' + block.text.length + ' 字'"
              >
                <template #header-extra>
                  <n-button quaternary size="tiny" @click.stop="copyText(block.text, block.label)">复制</n-button>
                </template>
                <pre class="code-block">{{ block.text || '（没有注入）' }}</pre>
              </n-collapse-item>
            </n-collapse>
          </div>
        </n-card>

        <n-card v-else size="small" title="原始记录">
          <template #header-extra>
            <n-button quaternary size="tiny" @click="copyText(rawJson, '整条记录')">复制</n-button>
          </template>
          <pre class="code-block tall">{{ rawJson }}</pre>
        </n-card>
      </div>
    `,
  };

  S.components = S.components || {};
  // 键名要能让 `<st-record-detail>` 解析到：app.component 注册名 = 标签的 PascalCase
  S.components.StRecordDetail = StRecordDetail;
})();
