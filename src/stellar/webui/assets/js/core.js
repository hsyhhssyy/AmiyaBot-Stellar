/* ==========================================================================
   Stellar 控制台 · 内核
   接口封装、响应式状态、字段控件。视图只读这里的 store，不自己发请求。
   状态三层：data（服务端快照）/ draft（未保存改动）/ servers（服务端列表）；
   只有 draft 与 servers 会进保存请求，没动过的字段一个字节都不回写。
   ========================================================================== */

(() => {
  "use strict";

  const { reactive, computed, ref, watch, onMounted, nextTick } = Vue;
  const TOKEN_KEY = "stellar.console.token";
  const THEME_KEY = "stellar.console.theme";

  const Stellar = (window.Stellar = window.Stellar || {});

  // ------------------------------------------------------------------ 接口

  async function request(path, options = {}) {
    const headers = { Accept: "application/json", ...(options.headers || {}) };
    if (options.body && !(options.body instanceof FormData)) headers["Content-Type"] = "application/json";
    if (store.token) headers["X-Stellar-Token"] = store.token;
    const response = await fetch(path, { ...options, headers, cache: "no-store" });
    let data = {};
    try {
      data = await response.json();
    } catch (error) {
      data = { ok: false, message: `响应不是 JSON（HTTP ${response.status}）` };
    }
    if (response.status === 401) auth.required = true;
    return { status: response.status, data };
  }

  const auth = reactive({ required: false, error: "", checking: false });

  // ------------------------------------------------------------------ 状态

  const store = reactive({
    token: "",
    view: "",
    loading: true,
    data: null,
    draft: new Map(),
    cleared: new Set(),
    errors: new Map(),
    servers: [],
    serversTouched: false,
    serverDirty: new Set(),
    expanded: new Set(),
    query: "",
    saving: false,
    confirm: { open: false, message: "", issues: [] },
    voices: { loading: false, loaded: false, error: "", preset: [], custom: [] },
    groupNames: {},
    groupNameError: "",
    theme: "light",
    scheme: "auto",
    narrow: false,
  });

  const metaByPath = new Map();
  const sectionById = new Map();

  const same = (a, b) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);

  function valueOf(path) {
    if (store.draft.has(path)) return store.draft.get(path);
    return store.data?.values?.[path];
  }

  function setValue(path, value) {
    store.errors.delete(path);
    const original = store.data?.values?.[path];
    if (same(value, original)) store.draft.delete(path);
    else store.draft.set(path, value);
  }

  function clearSecret(path) {
    store.errors.delete(path);
    store.cleared.add(path);
    store.draft.set(path, "");
  }

  function onSecretInput(path, value) {
    store.errors.delete(path);
    if (value === "") {
      store.draft.delete(path);
      return;
    }
    store.cleared.delete(path);
    store.draft.set(path, value);
  }

  const dirtyCount = computed(() => store.draft.size + store.serverDirty.size);
  const isDirty = computed(() => dirtyCount.value > 0);

  function indexMeta(data) {
    metaByPath.clear();
    sectionById.clear();
    for (const section of data.sections || []) {
      sectionById.set(section.id, section);
      for (const field of section.fields) metaByPath.set(`${section.id}.${field.key}`, field);
    }
    for (const field of data.serverFields || []) metaByPath.set(`mcp.servers[].${field.key}`, field);
  }

  function adopt(data) {
    store.data = data;
    store.draft.clear();
    store.cleared.clear();
    store.errors.clear();
    store.serversTouched = false;
    store.serverDirty.clear();
    store.servers = (data.servers || []).map((item, index) => ({
      ...item,
      _origin: index,
      _dirty: new Set(),
      _key: `s${index}-${Math.random().toString(36).slice(2, 7)}`,
    }));
    store.voices.loaded = false;
    store.voices.error = "";
    indexMeta(data);
    applyIssues(data.issues || []);
  }

  function applyIssues(issues) {
    store.errors.clear();
    for (const issue of issues) {
      if (issue.path) store.errors.set(issue.path, issue.message);
    }
  }

  async function bootstrap() {
    store.loading = true;
    try {
      const { status, data } = await request("/api/bootstrap");
      if (status === 401) {
        auth.required = true;
        return false;
      }
      if (!data.ok && !data.sections) {
        Stellar.toast("读取配置失败", "error", data.message || "");
        return false;
      }
      adopt(data);
      auth.required = false;
      return true;
    } catch (error) {
      Stellar.toast("读取配置失败", "error", String(error));
      return false;
    } finally {
      store.loading = false;
    }
  }

  // 保存时 json 字段是字符串草稿，服务端要对象；解析失败直接拦在前端
  function collectValues() {
    const out = {};
    for (const [path, value] of store.draft) {
      const meta = metaByPath.get(path);
      if (meta && meta.kind === "json" && typeof value === "string") {
        try {
          out[path] = JSON.parse(value);
        } catch (error) {
          throw new Error(`${meta.label} 不是合法 JSON`);
        }
      } else {
        out[path] = value;
      }
    }
    return out;
  }

  function collectServers() {
    if (!store.serversTouched) return undefined;
    return store.servers.map((server) => {
      const out = { _origin: server._origin };
      for (const key of server._dirty) out[key] = server[key];
      if (server._origin < 0) {
        for (const field of store.data?.serverFields || []) out[field.key] = server[field.key] ?? null;
      }
      return out;
    });
  }

  // ------------------------------------------------------------------ 群名

  const GROUP_NAME_RETRY_MS = 60 * 1000;
  const GROUP_NAME_BATCH_SIZE = 50;
  const groupNameRetryAt = new Map();

  function needGroupNames(ids) {
    const now = Date.now();
    const missing = [...new Set(ids)].filter(id => id && !Object.hasOwn(store.groupNames, id)
      && (groupNameRetryAt.get(id) || 0) <= now);
    for (const id of missing) groupNameRetryAt.set(id, now + GROUP_NAME_RETRY_MS);
    for (let offset = 0; offset < missing.length; offset += GROUP_NAME_BATCH_SIZE) {
      loadGroupNames(missing.slice(offset, offset + GROUP_NAME_BATCH_SIZE));
    }
  }

  async function loadGroupNames(ids) {
    try {
      const { data } = await request(`/api/group-names?ids=${encodeURIComponent(ids.join(","))}`);
      if (data.names) {
        for (const [id, name] of Object.entries(data.names)) store.groupNames[id] = name;
      }
      store.groupNameError = data.error || "";
    } catch (error) {
      store.groupNameError = String(error);
    }
  }

  function groupLabel(id) {
    const name = store.groupNames[id];
    if (name) return name;
    const text = String(id || "");
    return text.length > 12 ? `${text.slice(0, 8)}…${text.slice(-4)}` : text || "未知群";
  }

  // ------------------------------------------------------------------ 展示

  function fmtUptime(seconds) {
    const value = Number(seconds) || 0;
    if (value <= 0) return "—";
    if (value < 60) return `${value} 秒`;
    const minutes = Math.floor(value / 60);
    if (minutes < 60) return `${minutes} 分钟`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours} 小时 ${minutes % 60} 分`;
    return `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`;
  }

  function fmtClock(ts) {
    if (!ts) return "—";
    const date = new Date(ts * 1000);
    return date.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function fmtAgo(ts) {
    if (!ts) return "—";
    const seconds = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (seconds < 60) return `${seconds} 秒前`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
    return `${Math.floor(seconds / 86400)} 天前`;
  }

  function fmtMs(ms) {
    const value = Number(ms) || 0;
    if (value < 1000) return `${value} ms`;
    return `${(value / 1000).toFixed(1)} s`;
  }

  function fmtNumber(value) {
    const number = Number(value) || 0;
    if (number >= 1000000) return `${(number / 1000000).toFixed(1)}M`;
    if (number >= 10000) return `${(number / 1000).toFixed(1)}k`;
    return String(number);
  }

  function fmtBytes(bytes) {
    const value = Number(bytes) || 0;
    if (!value) return "";
    if (value < 1024) return `${value} B`;
    if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
    return `${(value / 1024 / 1024).toFixed(1)} MB`;
  }

  function truncate(text, limit = 160) {
    const value = String(text || "");
    return value.length > limit ? `${value.slice(0, limit)}…` : value;
  }

  // 记录与页面共用的状态色：涨跌之外，这里的语义是「成功/降级/失败」
  const STATUS_META = {
    ok: { type: "success", label: "已回复" },
    degraded: { type: "warning", label: "降级" },
    skipped: { type: "default", label: "未发言" },
    error: { type: "error", label: "出错" },
  };
  const MODE_META = {
    answer: { type: "info", label: "问答" },
    join: { type: "success", label: "主动接话" },
    command: { type: "warning", label: "命令" },
    skip: { type: "default", label: "跳过" },
  };
  const CHANNEL_META = {
    group: { type: "info", label: "群聊" },
    direct: { type: "success", label: "私聊" },
    channel: { type: "warning", label: "频道" },
  };
  const statusMeta = (value) => STATUS_META[value] || { type: "default", label: value || "—" };
  const modeMeta = (value) => MODE_META[value] || { type: "default", label: value || "—" };
  const channelMeta = (value) => CHANNEL_META[value] || { type: "default", label: value || "—" };

  // ------------------------------------------------------------------ 主题

  // 浅色：极浅灰白页 + 纯白卡片，淡紫只做点缀（主按钮 / focus / 选中项）。
  // 淡紫当文字放白底上只有 2.4:1，选中项文字用的是同族加深的 #6b5a91。
  const THEME_LIGHT = {
    common: {
      primaryColor: "#a998c9",
      primaryColorHover: "#b6a6d2",
      primaryColorPressed: "#9784be",
      primaryColorSuppl: "#a998c9",
      infoColor: "#6b5a91",
      infoColorSuppl: "#ede7f5",
      successColor: "#2f6b5e",
      successColorSuppl: "#a1e4d6",
      warningColor: "#8a6a2f",
      warningColorSuppl: "#f3e3c3",
      errorColor: "#9b3b47",
      errorColorSuppl: "#f3d9dc",
      textColorBase: "#1f2937",
      textColor1: "#1f2937",
      textColor2: "#4b5563",
      textColor3: "#6b7280",
      textColorDisabled: "#9ca3af",
      placeholderColor: "#6b7280",
      borderColor: "#e5e7eb",
      dividerColor: "#eef0f2",
      bodyColor: "#f8f9fa",
      cardColor: "#ffffff",
      modalColor: "#ffffff",
      popoverColor: "#ffffff",
      inputColor: "#ffffff",
      tableColor: "#ffffff",
      actionColor: "#f3f4f6",
      hoverColor: "#f5f2fa",
      borderRadius: "10px",
      borderRadiusSmall: "7px",
      fontFamily: "var(--font)",
      fontSize: "13.5px",
    },
    Button: {
      textColorPrimary: "#1f2937",
      textColorHoverPrimary: "#1f2937",
      textColorPressedPrimary: "#1f2937",
      textColorFocusPrimary: "#1f2937",
      textColorTextPrimary: "#6b5a91",
      textColorTextHoverPrimary: "#5a4a7d",
      textColorTextPressedPrimary: "#5a4a7d",
      textColorTextFocusPrimary: "#5a4a7d",
      fontWeight: "500",
    },
    Card: { borderRadius: "14px", paddingMedium: "16px 18px" },
    Menu: {
      itemColorActive: "#f3eff9",
      itemColorActiveHover: "#ece6f5",
      itemColorHover: "#f5f2fa",
      itemColorActiveCollapsed: "#f3eff9",
      itemTextColor: "#4b5563",
      itemTextColorHover: "#1f2937",
      itemTextColorActive: "#6b5a91",
      itemTextColorChildActive: "#6b5a91",
      itemIconColor: "#6b7280",
      itemIconColorHover: "#4b5563",
      itemIconColorActive: "#6b5a91",
      itemIconColorChildActive: "#6b5a91",
      arrowColor: "#6b7280",
      arrowColorActive: "#6b5a91",
    },
    Tabs: {
      tabTextColorActiveLine: "#1f2937",
      tabTextColorHoverLine: "#1f2937",
      barColor: "#a998c9",
      tabFontWeightActive: "600",
    },
    Progress: { fillColor: "#a998c9", railColor: "#eef0f2" },
    Switch: {
      railColorActive: "#a1e4d6",
      boxShadowFocus: "0 0 0 2px rgb(169 152 201 / 35%)",
    },
    Input: { borderRadius: "9px" },
    InputNumber: { borderRadius: "9px" },
    Select: { peers: { InternalSelection: { borderRadius: "9px" } } },
    Alert: { borderRadius: "12px" },
    Tag: { borderRadius: "6px" },
  };

  // 深色：中性炭灰 + 提亮的淡紫；薄荷在深底上要更亮才看得清
  const THEME_DARK = {
    common: {
      primaryColor: "#b9a9d6",
      primaryColorHover: "#c9bbe3",
      primaryColorPressed: "#a291c6",
      primaryColorSuppl: "#b9a9d6",
      infoColor: "#c9bbe3",
      infoColorSuppl: "#332c44",
      successColor: "#8fdccb",
      successColorSuppl: "#1e443c",
      warningColor: "#e3c48c",
      warningColorSuppl: "#3a2f18",
      errorColor: "#eda3ae",
      errorColorSuppl: "#3a2028",
      textColorBase: "#f9fafb",
      textColor1: "#f9fafb",
      textColor2: "#d1d5db",
      textColor3: "#9ca3af",
      textColorDisabled: "#6b7280",
      placeholderColor: "#9ca3af",
      borderColor: "#374151",
      dividerColor: "#2b3544",
      bodyColor: "#111827",
      cardColor: "#1f2937",
      modalColor: "#1f2937",
      popoverColor: "#26303f",
      inputColor: "#111827",
      tableColor: "#1f2937",
      actionColor: "#26303f",
      hoverColor: "#2a3444",
      borderRadius: "10px",
      borderRadiusSmall: "7px",
      fontFamily: "var(--font)",
      fontSize: "13.5px",
    },
    Button: {
      textColorPrimary: "#1f2937",
      textColorHoverPrimary: "#1f2937",
      textColorPressedPrimary: "#1f2937",
      textColorFocusPrimary: "#1f2937",
      textColorTextPrimary: "#c9bbe3",
      textColorTextHoverPrimary: "#d8cdec",
      textColorTextPressedPrimary: "#d8cdec",
      textColorTextFocusPrimary: "#d8cdec",
      fontWeight: "500",
    },
    Card: { borderRadius: "14px", paddingMedium: "16px 18px" },
    Menu: {
      itemColorActive: "#332c44",
      itemColorActiveHover: "#3c3450",
      itemColorHover: "#2a3444",
      itemTextColor: "#d1d5db",
      itemTextColorHover: "#f9fafb",
      itemTextColorActive: "#c9bbe3",
      itemTextColorChildActive: "#c9bbe3",
      itemIconColor: "#9ca3af",
      itemIconColorHover: "#d1d5db",
      itemIconColorActive: "#c9bbe3",
      itemIconColorChildActive: "#c9bbe3",
      arrowColor: "#9ca3af",
      arrowColorActive: "#c9bbe3",
    },
    Tabs: {
      tabTextColorActiveLine: "#f9fafb",
      tabTextColorHoverLine: "#f9fafb",
      barColor: "#b9a9d6",
      tabFontWeightActive: "600",
    },
    Progress: { fillColor: "#b9a9d6", railColor: "#2b3544" },
    Switch: {
      railColorActive: "#8fdccb",
      boxShadowFocus: "0 0 0 2px rgb(185 169 214 / 38%)",
    },
    Input: { borderRadius: "9px" },
    InputNumber: { borderRadius: "9px" },
    Alert: { borderRadius: "12px" },
    Tag: { borderRadius: "6px" },
  };

  function readScheme() {
    try {
      return localStorage.getItem(THEME_KEY) || "auto";
    } catch (error) {
      return "auto";
    }
  }

  function applyScheme(scheme) {
    store.scheme = scheme;
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const dark = scheme === "dark" || (scheme === "auto" && media.matches);
    store.theme = dark ? "dark" : "light";
    document.documentElement.dataset.theme = store.theme;
    try {
      localStorage.setItem(THEME_KEY, scheme);
    } catch (error) {
      /* 隐私模式下写不了，忽略 */
    }
  }

  // ------------------------------------------------------------------ 字段控件

  const el = Vue.h;

  function precisionOf(field) {
    const step = field.step;
    if (!step || field.kind === "int") return 0;
    const text = String(step);
    const dot = text.indexOf(".");
    return dot < 0 ? 0 : text.length - dot - 1;
  }

  function optionList(field) {
    // options_from 表示候选来自运行时数据（模型配置 ID），不是配置里写死的枚举
    if (field.options_from === "profiles") {
      const choices = (store.data && store.data.profileChoices) || [];
      return choices.map((item) => ({ value: item.value, label: item.label }));
    }
    return (field.options || []).map((option, index) => ({
      value: option,
      label:
        option === ""
          ? "默认"
          : ((field.option_labels || [])[index] || option),
    }));
  }

  // 不要覆盖 display：Naive 的输入框靠根节点 inline-flex 撑开内层 input，
  // 改成 block 后容器仍是全宽，但真正接收输入的 <input> 会缩成内容宽度。
  const FIELD_STYLE = { width: "100%" };
  // 多行/结构化字段占满一行；密钥带「清除 + 已设置」两行状态，和普通字段并排会错位
  const WIDE_KINDS = new Set(["json", "lines", "tags", "secret"]);

  // 单字段：kind 决定控件；show_if 与 voice 的特殊显隐在这里统一处理。
  // 外层 div 由组件自己渲染：隐藏时整格消失，否则 grid 里会留下空格把后面的字段顶歪。
  const StField = {
    name: "StField",
    props: { section: { type: Object, required: true }, field: { type: Object, required: true } },
    setup(props) {
      const path = computed(() => `${props.section.id}.${props.field.key}`);
      const value = computed(() => valueOf(path.value));
      const error = computed(() => store.errors.get(path.value) || "");
      const mask = computed(() => (store.data?.secrets || {})[path.value] || {});
      const cleared = computed(() => store.cleared.has(path.value));
      const provider = computed(() => String(valueOf("tts.provider") || "deepseek"));

      const visible = computed(() => {
        const field = props.field;
        if (field.kind === "voice" && provider.value === "amiya") return false;
        if (!field.show_if) return true;
        return String(valueOf(field.show_if.path) || "") === String(field.show_if.value || "");
      });

      const numeric = computed(() => {
        const raw = value.value;
        if (raw === "" || raw === null || raw === undefined) return null;
        const parsed = Number(raw);
        return Number.isFinite(parsed) ? parsed : null;
      });

      const text = computed(() => {
        const raw = value.value;
        return raw === null || raw === undefined ? "" : String(raw);
      });

      const tags = computed(() => (Array.isArray(value.value) ? [...value.value] : []));

      const lines = computed(() => (Array.isArray(value.value) ? value.value.join("\n") : ""));

      const jsonText = computed(() => {
        const raw = value.value;
        if (typeof raw === "string") return raw;
        try {
          return JSON.stringify(raw ?? {}, null, 2);
        } catch (error) {
          return "{}";
        }
      });

      const jsonBroken = computed(() => {
        if (props.field.kind !== "json" || typeof value.value !== "string") return false;
        try {
          JSON.parse(value.value);
          return false;
        } catch (error) {
          return true;
        }
      });

      const monoStyle = computed(() => (props.field.mono ? { fontFamily: "var(--mono)" } : {}));

      const set = (next) => setValue(path.value, next);

      const domId = computed(() => `f-${props.section.id}-${props.field.key}`);
      const wide = computed(() => props.field.wide === true || WIDE_KINDS.has(props.field.kind));

      return {
        path, value, error, mask, cleared, provider, visible, numeric, text, tags, lines,
        jsonText, jsonBroken, monoStyle, set, setValue, onSecretInput, clearSecret,
        optionList, precisionOf, FIELD_STYLE, domId, wide, store, Stellar,
      };
    },
    template: `
      <div v-if="visible" :id="domId" class="field-item" :class="{ 'field-wide': wide }">
      <n-form-item
        :label="field.label"
        :validation-status="error || jsonBroken ? 'error' : undefined"
        :validation-message="error || (jsonBroken ? 'JSON 还没写完整' : undefined)"
        :show-feedback="Boolean(error || jsonBroken || field.help)"
        :required="field.required"
      >
        <!-- 默认 label 会带 for 指向控件；key 放在 feedback 里，排障时才看 -->
        <template #feedback>
          <span class="field-key mono">{{ field.key }}</span>
          <template v-if="field.help"><span class="field-key"> · </span>{{ field.help }}</template>
        </template>

        <n-switch
          v-if="field.kind === 'bool'"
          :value="Boolean(value)"
          @update:value="set"
        />

        <div v-else-if="field.kind === 'int' || field.kind === 'float'" class="row">
          <n-input-number
            :value="numeric"
            :min="field.min ?? undefined"
            :max="field.max ?? undefined"
            :step="field.step || (field.kind === 'int' ? 1 : 0.1)"
            :precision="precisionOf(field)"
            :show-button="false"
            :style="{ flex: 1, minWidth: 0 }"
            @update:value="(v) => { if (v !== null || field.key === 'billing_per_10k_chars') set(v); }"
          />
          <span v-if="field.unit" class="muted" style="flex: none">{{ field.unit }}</span>
        </div>

        <n-radio-group
          v-else-if="field.kind === 'select' && !field.dropdown && !field.options_from && optionList(field).length <= 4"
          :value="text"
          @update:value="set"
        >
          <n-radio-button v-for="item in optionList(field)" :key="item.value" :value="item.value">
            {{ item.label }}
          </n-radio-button>
        </n-radio-group>

        <n-select
          v-else-if="field.kind === 'select'"
          :value="text"
          :options="optionList(field)"
          @update:value="set"
        />

        <StVoiceField v-else-if="field.kind === 'voice'" :field="field" :path="path" />

        <n-dynamic-tags
          v-else-if="field.kind === 'tags'"
          :value="tags"
          style="width: 100%"
          @update:value="set"
        />

        <n-input
          v-else-if="field.kind === 'lines'"
          type="textarea"
          :value="lines"
          :placeholder="field.placeholder || '每行一个'"
          :autosize="{ minRows: 3, maxRows: 10 }"
          :style="monoStyle"
          @update:value="(v) => set(v.split('\\n').filter((line) => line.length > 0))"
        />

        <n-input
          v-else-if="field.kind === 'json'"
          type="textarea"
          :value="jsonText"
          :autosize="{ minRows: 4, maxRows: 14 }"
          :status="jsonBroken ? 'error' : undefined"
          :style="monoStyle"
          @update:value="set"
        />

        <div v-else-if="field.kind === 'secret'" class="stack" style="gap: 6px">
          <div class="row">
            <n-input
              type="password"
              show-password-on="click"
              :value="value"
              :placeholder="mask.set ? '留空表示不修改' : '未设置'"
              :style="[monoStyle, { flex: 1, minWidth: 0 }]"
              autocomplete="new-password"
              @update:value="(v) => onSecretInput(path, v)"
            />
            <n-button v-if="mask.set || cleared" size="small" tertiary @click="clearSecret(path)">
              {{ cleared ? '取消清除' : '清除' }}
            </n-button>
          </div>
          <div v-if="cleared" class="secret-hint is-warn">保存后清空</div>
          <div v-else-if="mask.set" class="secret-hint">已设置 · {{ mask.hint }}</div>
        </div>

        <n-input
          v-else
          :value="text"
          :placeholder="field.placeholder || ''"
          :style="[monoStyle, FIELD_STYLE]"
          spellcheck="false"
          autocomplete="off"
          @update:value="set"
        />
      </n-form-item>
      </div>
    `,
  };

  function voiceOptions(field) {
    const provider = String(valueOf("tts.provider") || "deepseek");
    if (provider !== "modelverse") return optionList(field);
    const { preset, custom, loading, error } = store.voices;
    if (!preset.length && !custom.length) {
      return [{ value: "", label: error || (loading ? "读取中…" : "还没有音色"), disabled: true }];
    }
    const groups = [];
    if (preset.length) {
      groups.push({ type: "group", key: "preset", label: "预设音色", children: preset.map((item) => ({ value: item.id, label: item.name || item.id })) });
    }
    if (custom.length) {
      groups.push({ type: "group", key: "custom", label: "自建音色", children: custom.map((item) => ({ value: item.id, label: item.name || item.id })) });
    }
    return groups;
  }

  const StVoiceField = {
    name: "StVoiceField",
    props: { field: { type: Object, required: true }, path: { type: String, required: true } },
    setup(props) {
      const provider = computed(() => String(valueOf("tts.provider") || "deepseek"));
      const current = computed(() => String(valueOf(props.path) || ""));
      const options = computed(() => voiceOptions(props.field));

      // 换 provider 后旧音色 ID 在这家不成立：回落到第一个合法值，别让下拉显示的和存的不一致
      watch(
        [provider, current],
        () => {
          if (provider.value !== "deepseek" && provider.value !== "amiya") return;
          const allowed = props.field.options || [];
          if (current.value && !allowed.includes(current.value)) setValue(props.path, allowed[0] || "");
        },
        { immediate: true },
      );

      const pick = (next) => {
        if (!next) return;
        const custom = store.voices.custom.some((item) => item.id === next);
        setValue("tts.voice_source", custom ? "custom" : "preset");
        setValue(props.path, next);
      };

      const openDialog = () => Stellar.openVoices();
      const ensure = () => {
        if (provider.value === "modelverse" && !store.voices.loaded && !store.voices.loading) Stellar.loadVoices();
      };
      onMounted(ensure);
      watch(provider, (next) => {
        if (next === "modelverse") ensure();
      });

      return { provider, current, options, pick, openDialog };
    },
    template: `
      <div v-if="provider === 'modelverse'" class="row">
        <n-select :value="current" :options="options" :style="{ flex: 1 }" @update:value="pick" />
        <n-button size="small" tertiary @click="openDialog">管理</n-button>
      </div>
      <n-select v-else :value="current" :options="options" @update:value="pick" style="width: 100%" />
    `,
  };

  // ------------------------------------------------------------------ 通用块

  const StSectionTitle = {
    name: "StSectionTitle",
    props: { title: String, hint: String },
    template: `
      <div class="row-between" style="margin: 2px 0 10px">
        <div>
          <div style="font-size: 14px; font-weight: 620">{{ title }}</div>
          <div v-if="hint" class="muted" style="font-size: 12px">{{ hint }}</div>
        </div>
        <slot />
      </div>
    `,
  };

  // ------------------------------------------------------------------ 导出

  Object.assign(Stellar, {
    request,
    store,
    auth,
    bootstrap,
    valueOf,
    setValue,
    clearSecret,
    onSecretInput,
    dirtyCount,
    isDirty,
    collectValues,
    collectServers,
    adopt,
    applyIssues,
    needGroupNames,
    groupLabel,
    fmtUptime,
    fmtClock,
    fmtAgo,
    fmtMs,
    fmtNumber,
    fmtBytes,
    truncate,
    statusMeta,
    modeMeta,
    channelMeta,
    same,
    metaByPath,
    sectionById,
    themeOverrides: { light: THEME_LIGHT, dark: THEME_DARK },
    readScheme,
    applyScheme,
    THEME_KEY,
    TOKEN_KEY,
    components: { StField, StVoiceField, StSectionTitle },
    toast: () => {},
  });
})();
