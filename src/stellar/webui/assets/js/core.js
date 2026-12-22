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
    if (response.status === 401 || response.status === 429) {
      auth.error = data?.message || "";
      auth.required = true;
    }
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
    groupNameReasons: {},
    activeAccount: "",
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
      if (status === 401 || status === 429) {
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

  // 一批请求结束后的冷却：只用来合并「几个视图同时要名字」的突发，不再让新 id 干等一分钟
  const GROUP_NAME_COOLDOWN_MS = 3000;
  // 一次问几个群：服务端批量解析有总时限（4 秒）且并发上限 4，几十个群一次问，
  // 慢的那个会把整批拖到超时；切成 4 个一组，每块只等一轮，名字随返回一批批补上。
  const GROUP_NAME_CHUNK = 4;
  let groupNamePending = [];
  let groupNameBusy = false;
  let groupNameCooldownUntil = 0;
  let groupNameFlushTimer = 0;
  // 正在单独优先解析的群：用户点开一个群时不排队等首屏那一批
  const groupNamePriority = new Set();

  function needGroupNames(ids, options = {}) {
    const missing = ids.filter((id) => id && !(id in store.groupNames));
    if (!missing.length) return;
    for (const id of missing) if (!groupNamePending.includes(id)) groupNamePending.push(id);
    if (groupNameBusy) return;  // 进行中的那一批结束后会自动接着问
    const wait = groupNameCooldownUntil - Date.now();
    // force 只给「刷新 / 点开某个群」这类用户显式动作：服务端对失败有 5 分钟缓存，
    // 重试通常只是一次本地查询；但用户动了手还看着短标识，会以为按钮没生效。
    if (wait > 0 && !options.force) {
      scheduleGroupNameFlush(wait);
      return;
    }
    flushGroupNames();
  }

  function scheduleGroupNameFlush(delay) {
    if (groupNameFlushTimer) return;
    groupNameFlushTimer = window.setTimeout(() => {
      groupNameFlushTimer = 0;
      flushGroupNames();
    }, Math.max(0, delay));
  }

  function flushGroupNames() {
    if (groupNameFlushTimer) {
      window.clearTimeout(groupNameFlushTimer);
      groupNameFlushTimer = 0;
    }
    if (groupNameBusy) return;
    const ids = groupNamePending;
    groupNamePending = [];
    if (!ids.length) return;
    groupNameBusy = true;
    groupNameCooldownUntil = Date.now() + GROUP_NAME_COOLDOWN_MS;
    loadGroupNames(ids).finally(() => {
      groupNameBusy = false;
      // 排队期间新来的 id 不能等下一次「谁想起来再叫一声」才问
      if (groupNamePending.length) {
        scheduleGroupNameFlush(Math.max(0, groupNameCooldownUntil - Date.now()));
      }
    });
  }

  function applyGroupNames(data) {
    if (data.names) {
      for (const [id, name] of Object.entries(data.names)) {
        store.groupNames[id] = name;
        delete store.groupNameReasons[id];
      }
    }
    for (const [id, reason] of Object.entries(data.reasons || {})) store.groupNameReasons[id] = reason;
    store.groupNameError = data.error || "";
  }

  async function loadGroupNames(ids) {
    for (let index = 0; index < ids.length; index += GROUP_NAME_CHUNK) {
      const chunk = ids.slice(index, index + GROUP_NAME_CHUNK);
      try {
        const accountPart = store.activeAccount ? `&account=${encodeURIComponent(store.activeAccount)}` : "";
      const { data } = await request(`/api/group-names?ids=${encodeURIComponent(chunk.join(","))}${accountPart}`);
        // 最后一块的错误才留：前一块成功、后一块失败时，提示对应的是还没名字的那些群
        applyGroupNames(data);
      } catch (error) {
        store.groupNameError = String(error);
        return; // 网络断了就停手：剩下的等冷却结束或用户刷新
      }
    }
  }

  async function preferGroupName(id) {
    // 用户点开一个群：单独问它一个，不等首屏那一批（每块要几秒，等他看到 openid 就晚了）
    if (!id || store.groupNames[id] || groupNamePriority.has(id)) return;
    groupNamePriority.add(id);
    try {
      const accountPart = store.activeAccount ? `&account=${encodeURIComponent(store.activeAccount)}` : "";
      const { data } = await request(`/api/group-names?ids=${encodeURIComponent(id)}${accountPart}`);
      applyGroupNames(data);
      groupNamePending = groupNamePending.filter((item) => item !== id);
    } catch (error) {
      // 这里失败不打扰：列表顶部的批量结果会说明原因
    } finally {
      groupNamePriority.delete(id);
    }
  }

  function groupNameReason(id) {
    // 群名为什么没出来：没白名单 / 群已注销 / 超时。展示成 tooltip，不占版面
    return store.groupNameReasons[id] || "";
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

  // 费用金额：小额单次调用会低到 0.0003，最少两位、最多十二位，别把它抹成 0
  function fmtMoney(value, maxDigits = 12) {
    const amount = Number(value || 0);
    if (!Number.isFinite(amount)) return "—";
    return `¥${amount.toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: maxDigits,
    })}`;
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

  // 浅色：素瓷底 + 纯白卡 + 墨黑主操作；星鸢尾色仅用于焦点、激活态与图表。
  const THEME_LIGHT = {
    common: {
      primaryColor: "#18181b",
      primaryColorHover: "#2e3038",
      primaryColorPressed: "#09090b",
      primaryColorSuppl: "#5d4fe0",
      infoColor: "#5d4fe0",
      infoColorSuppl: "#eeecfc",
      successColor: "#15805e",
      successColorSuppl: "#d7f3e8",
      warningColor: "#b46916",
      warningColorSuppl: "#fae9d1",
      errorColor: "#c43345",
      errorColorSuppl: "#fbe0e4",
      textColorBase: "#111215",
      textColor1: "#111215",
      textColor2: "#4a4d57",
      textColor3: "#7a7e8b",
      textColorDisabled: "#a4a8b3",
      placeholderColor: "#8b8f9c",
      borderColor: "rgba(17, 18, 21, 0.10)",
      dividerColor: "rgba(17, 18, 21, 0.07)",
      bodyColor: "#f6f6f4",
      cardColor: "#ffffff",
      modalColor: "#ffffff",
      popoverColor: "#ffffff",
      inputColor: "#ffffff",
      tableColor: "#ffffff",
      tableHeaderColor: "#fafaf9",
      tableColorHover: "#f6f6f4",
      actionColor: "#f1f1ee",
      hoverColor: "#f2f2ef",
      borderRadius: "10px",
      borderRadiusSmall: "7px",
      fontFamily: "var(--font)",
      fontSize: "13.5px",
      // 34/28 的默认高度在配置页一屏放不下几行：整体压 4px，组件间比例不变
      heightSmall: "28px",
      heightMedium: "32px",
    },
    Button: {
      textColorPrimary: "#ffffff",
      textColorHoverPrimary: "#ffffff",
      textColorPressedPrimary: "#ffffff",
      textColorFocusPrimary: "#ffffff",
      colorDisabledPrimary: "rgba(17, 18, 21, 0.10)",
      borderDisabledPrimary: "1px solid rgba(17, 18, 21, 0.08)",
      textColorDisabledPrimary: "#5e626e",
      textColorTextPrimary: "#5d4fe0",
      textColorTextHoverPrimary: "#493bc9",
      textColorTextPressedPrimary: "#3e31b3",
      textColorTextFocusPrimary: "#5d4fe0",
      borderRadiusSmall: "8px",
      borderRadiusMedium: "9px",
      fontWeight: "520",
    },
    Card: {
      borderRadius: "12px",
      paddingSmall: "14px 16px",
      paddingMedium: "18px 20px",
      borderColor: "rgba(17, 18, 21, 0.08)",
      titleFontWeight: "600",
    },
    Menu: {
      borderRadius: "8px",
      itemHeight: "36px",
      itemColorActive: "rgba(93, 79, 224, 0.08)",
      itemColorActiveHover: "rgba(93, 79, 224, 0.12)",
      itemColorHover: "rgba(17, 18, 21, 0.04)",
      itemColorActiveCollapsed: "rgba(93, 79, 224, 0.08)",
      itemTextColor: "#4a4d57",
      itemTextColorHover: "#111215",
      itemTextColorActive: "#111215",
      itemTextColorActiveHover: "#111215",
      itemTextColorChildActive: "#111215",
      itemIconColor: "#7a7e8b",
      itemIconColorHover: "#4a4d57",
      itemIconColorActive: "#5d4fe0",
      itemIconColorActiveHover: "#5d4fe0",
      itemIconColorChildActive: "#5d4fe0",
      arrowColor: "#7a7e8b",
      arrowColorActive: "#5d4fe0",
    },
    Tabs: {
      tabTextColor: "#7a7e8b",
      tabTextColorActiveLine: "#111215",
      tabTextColorHoverLine: "#111215",
      barColor: "#5d4fe0",
      tabFontWeightActive: "600",
    },
    Progress: { fillColor: "#5d4fe0", railColor: "rgba(17, 18, 21, 0.07)" },
    Switch: {
      railColor: "rgba(17, 18, 21, 0.16)",
      railColorActive: "#15805e",
      boxShadowFocus: "0 0 0 3px rgba(93, 79, 224, 0.18)",
    },
    Input: {
      borderRadius: "8px",
      borderHover: "1px solid rgba(17, 18, 21, 0.22)",
      borderFocus: "1px solid #5d4fe0",
      boxShadowFocus: "0 0 0 3px rgba(93, 79, 224, 0.12)",
    },
    InputNumber: {
      borderRadius: "8px",
      peers: {
        Input: {
          borderRadius: "8px",
          borderHover: "1px solid rgba(17, 18, 21, 0.22)",
          borderFocus: "1px solid #5d4fe0",
          boxShadowFocus: "0 0 0 3px rgba(93, 79, 224, 0.12)",
        },
      },
    },
    Select: {
      peers: {
        InternalSelection: {
          borderRadius: "8px",
          borderHover: "1px solid rgba(17, 18, 21, 0.22)",
          borderActive: "1px solid #5d4fe0",
          borderFocus: "1px solid #5d4fe0",
          boxShadowActive: "0 0 0 3px rgba(93, 79, 224, 0.12)",
          boxShadowFocus: "0 0 0 3px rgba(93, 79, 224, 0.12)",
        },
      },
    },
    Alert: { borderRadius: "10px" },
    Tag: { borderRadius: "6px" },
    DataTable: {
      thPaddingSmall: "8px 10px",
      tdPaddingSmall: "8px 10px",
      thPaddingMedium: "10px 12px",
      tdPaddingMedium: "10px 12px",
      thTextColor: "#7a7e8b",
      thFontWeight: "550",
      borderColor: "rgba(17, 18, 21, 0.07)",
    },
  };

  // 深色：哑光曜石底 + 碳灰卡片 + 柔白主操作；星鸢尾色提亮保证对比度。
  const THEME_DARK = {
    common: {
      primaryColor: "#f2f3f5",
      primaryColorHover: "#ffffff",
      primaryColorPressed: "#dcdde2",
      primaryColorSuppl: "#9a8ff6",
      infoColor: "#a499fa",
      infoColorSuppl: "rgba(154, 143, 246, 0.15)",
      successColor: "#4adea8",
      successColorSuppl: "rgba(74, 222, 168, 0.13)",
      warningColor: "#f0b967",
      warningColorSuppl: "rgba(240, 185, 103, 0.13)",
      errorColor: "#f47a8a",
      errorColorSuppl: "rgba(244, 122, 138, 0.14)",
      textColorBase: "#f3f4f6",
      textColor1: "#f3f4f6",
      textColor2: "#a7aab5",
      textColor3: "#737786",
      textColorDisabled: "#525561",
      placeholderColor: "#6e7280",
      borderColor: "rgba(255, 255, 255, 0.09)",
      dividerColor: "rgba(255, 255, 255, 0.07)",
      bodyColor: "#0b0c0f",
      cardColor: "#131419",
      modalColor: "#16181e",
      popoverColor: "#1c1e26",
      inputColor: "#0f1014",
      tableColor: "#131419",
      tableHeaderColor: "#171920",
      tableColorHover: "#1b1d25",
      actionColor: "#1b1d24",
      hoverColor: "#1d1f28",
      borderRadius: "10px",
      borderRadiusSmall: "7px",
      fontFamily: "var(--font)",
      fontSize: "13.5px",
      heightSmall: "28px",
      heightMedium: "32px",
    },
    Button: {
      textColorPrimary: "#111215",
      textColorHoverPrimary: "#111215",
      textColorPressedPrimary: "#111215",
      textColorFocusPrimary: "#111215",
      colorDisabledPrimary: "rgba(255, 255, 255, 0.12)",
      borderDisabledPrimary: "1px solid rgba(255, 255, 255, 0.10)",
      textColorDisabledPrimary: "#a7aab5",
      textColorTextPrimary: "#a89ef8",
      textColorTextHoverPrimary: "#c2bafc",
      textColorTextPressedPrimary: "#9a8ff6",
      textColorTextFocusPrimary: "#a89ef8",
      borderRadiusSmall: "8px",
      borderRadiusMedium: "9px",
      fontWeight: "520",
    },
    Card: {
      borderRadius: "12px",
      paddingSmall: "14px 16px",
      paddingMedium: "18px 20px",
      borderColor: "rgba(255, 255, 255, 0.08)",
      titleFontWeight: "600",
    },
    Menu: {
      borderRadius: "8px",
      itemHeight: "36px",
      itemColorActive: "rgba(154, 143, 246, 0.13)",
      itemColorActiveHover: "rgba(154, 143, 246, 0.18)",
      itemColorHover: "rgba(255, 255, 255, 0.05)",
      itemTextColor: "#a7aab5",
      itemTextColorHover: "#f3f4f6",
      itemTextColorActive: "#f3f4f6",
      itemTextColorActiveHover: "#f3f4f6",
      itemTextColorChildActive: "#f3f4f6",
      itemIconColor: "#737786",
      itemIconColorHover: "#a7aab5",
      itemIconColorActive: "#a89ef8",
      itemIconColorActiveHover: "#a89ef8",
      itemIconColorChildActive: "#a89ef8",
      arrowColor: "#737786",
      arrowColorActive: "#a89ef8",
    },
    Tabs: {
      tabTextColor: "#737786",
      tabTextColorActiveLine: "#f3f4f6",
      tabTextColorHoverLine: "#f3f4f6",
      barColor: "#9a8ff6",
      tabFontWeightActive: "600",
    },
    Progress: { fillColor: "#9a8ff6", railColor: "rgba(255, 255, 255, 0.08)" },
    Switch: {
      railColor: "rgba(255, 255, 255, 0.16)",
      railColorActive: "#2fa97d",
      boxShadowFocus: "0 0 0 3px rgba(154, 143, 246, 0.24)",
    },
    Input: {
      borderRadius: "8px",
      borderHover: "1px solid rgba(255, 255, 255, 0.20)",
      borderFocus: "1px solid #9a8ff6",
      boxShadowFocus: "0 0 0 3px rgba(154, 143, 246, 0.18)",
    },
    InputNumber: {
      borderRadius: "8px",
      peers: {
        Input: {
          borderRadius: "8px",
          borderHover: "1px solid rgba(255, 255, 255, 0.20)",
          borderFocus: "1px solid #9a8ff6",
          boxShadowFocus: "0 0 0 3px rgba(154, 143, 246, 0.18)",
        },
      },
    },
    Select: {
      peers: {
        InternalSelection: {
          borderRadius: "8px",
          borderHover: "1px solid rgba(255, 255, 255, 0.20)",
          borderActive: "1px solid #9a8ff6",
          borderFocus: "1px solid #9a8ff6",
          boxShadowActive: "0 0 0 3px rgba(154, 143, 246, 0.18)",
          boxShadowFocus: "0 0 0 3px rgba(154, 143, 246, 0.18)",
        },
      },
    },
    Alert: { borderRadius: "10px" },
    Tag: { borderRadius: "6px" },
    DataTable: {
      thPaddingSmall: "8px 10px",
      tdPaddingSmall: "8px 10px",
      thPaddingMedium: "10px 12px",
      tdPaddingMedium: "10px 12px",
      thTextColor: "#737786",
      thFontWeight: "550",
      borderColor: "rgba(255, 255, 255, 0.07)",
    },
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
      <div class="section-bar">
        <div>
          <div class="section-bar-title">{{ title }}</div>
          <div v-if="hint" class="section-bar-hint">{{ hint }}</div>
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
    preferGroupName,
    groupLabel,
    groupNameReason,
    fmtUptime,
    fmtClock,
    fmtAgo,
    fmtMs,
    fmtNumber,
    fmtMoney,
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
