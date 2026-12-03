/* ==========================================================================
   外壳：侧栏导航、顶栏、口令门、主题与 hash 路由。
   视图各自放在 js/views/ 下，通过 Stellar.views.<name> 注册。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, computed, onMounted, onBeforeUnmount, h } = Vue;
  const S = window.Stellar;
  const store = S.store;
  const auth = S.auth;

  const TOKEN_KEY = S.TOKEN_KEY;

  const ICONS = {
    dashboard: '<rect x="3.5" y="3.5" width="7" height="7" rx="1.4"/><rect x="13.5" y="3.5" width="7" height="4.5" rx="1.4"/><rect x="13.5" y="11" width="7" height="9.5" rx="1.4"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.4"/>',
    config: '<path d="M4 7h9"/><path d="M17 7h3"/><circle cx="15" cy="7" r="2"/><path d="M4 17h3"/><path d="M11 17h9"/><circle cx="9" cy="17" r="2"/>',
    profiles: '<path d="M12 3.2 20.4 8 12 12.8 3.6 8z"/><path d="M3.6 12.6 12 17.4l8.4-4.8"/><path d="M3.6 16.8 12 21.6l8.4-4.8"/>',
    billing: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 9h18M16 15h2"/>',
    records: '<path d="M4 6h16"/><path d="M4 12h16"/><path d="M4 18h10"/>',
    kb: '<path d="M5 4.5A1.5 1.5 0 0 1 6.5 3H19v18H6.5A1.5 1.5 0 0 1 5 19.5z"/><path d="M9 3v18"/>',
    stickers: '<rect x="3" y="3" width="18" height="18" rx="4"/><circle cx="8.5" cy="9" r=".7"/><circle cx="15.5" cy="9" r=".7"/><path d="M8 14c2 3 6 3 8 0"/>',
    style: '<path d="M12 3.2a8.8 8.8 0 0 0 0 17.6h1.6a2 2 0 0 0 0-4h-.8a2 2 0 0 1 0-4H18a3 3 0 0 0 3-3 6.8 6.8 0 0 0-9-6.6z"/><circle cx="8.6" cy="9" r="1"/><circle cx="12" cy="7" r="1"/><circle cx="15.4" cy="9" r="1"/>',
  };

  const svgIcon = (name) =>
    h("svg", {
      viewBox: "0 0 24 24",
      width: 16,
      height: 16,
      fill: "none",
      stroke: "currentColor",
      "stroke-width": 1.7,
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      innerHTML: ICONS[name] || "",
    });

  const NAV = [
    { key: "dashboard", label: "控制台", icon: "dashboard" },
    { key: "config", label: "系统配置", icon: "config" },
    { key: "profiles", label: "模型配置", icon: "profiles" },
    { key: "records", label: "回复记录", icon: "records" },
    { key: "billing", label: "费用", icon: "billing" },
    { key: "kb", label: "知识库", icon: "kb" },
    { key: "style", label: "群风格", icon: "style" },
    { key: "stickers", label: "表情包", icon: "stickers" },
  ];

  const TITLES = { dashboard: "控制台", config: "系统配置", profiles: "模型配置", records: "回复记录", billing: "费用", kb: "群知识库", style: "群风格", stickers: "表情包" };
  const KICKERS = {
    dashboard: "LIVE STATUS",
    config: "SYSTEM CONFIG",
    profiles: "MODEL PROFILES",
    records: "REPLY JOURNAL",
    billing: "API BILLING",
    kb: "GROUP KNOWLEDGE",
    style: "STYLE ADAPTATION",
    stickers: "",
  };

  function currentFromHash() {
    const raw = (location.hash || "").replace(/^#\/?/, "").trim();
    const key = raw.split("?")[0];
    return TITLES[key] ? key : "dashboard";
  }

  const Shell = {
    name: "Shell",
    setup() {
      const message = window.naive.useMessage();
      const gateInput = ref("");
      const gateError = ref("");
      const gateBusy = ref(false);
      const siderOpen = ref(false);

      S.toast = (text, type = "info", detail = "") => {
        const fn = message[type] || message.info;
        fn(
          () =>
            h("div", { style: "line-height:1.5" }, [
              h("div", null, text),
              detail ? h("div", { style: "font-size:12px;opacity:.72;margin-top:2px" }, detail) : null,
            ]),
          { duration: type === "error" ? 6000 : 3600 },
        );
      };

      const view = computed(() => store.view || "dashboard");
      const viewComponent = computed(() => (S.views || {})[view.value] || null);

      function go(key) {
        if (!TITLES[key]) return;
        location.hash = `#/${key}`;
        siderOpen.value = false;
      }

      function syncRoute() {
        store.view = currentFromHash();
        store.query = "";
      }

      async function submitGate() {
        const value = gateInput.value.trim();
        if (!value || gateBusy.value) return;
        gateBusy.value = true;
        store.token = value;
        const ok = await S.bootstrap();
        gateBusy.value = false;
        if (!ok) {
          gateError.value = "口令不对，再试一次。";
          return;
        }
        try {
          localStorage.setItem(TOKEN_KEY, value);
        } catch (error) {
          /* 隐私模式忽略 */
        }
        gateError.value = "";
        gateInput.value = "";
      }

      function cycleTheme() {
        const order = ["auto", "light", "dark"];
        S.applyScheme(order[(order.indexOf(store.scheme) + 1) % order.length]);
      }

      const schemeLabel = computed(() => ({ auto: "跟随系统", light: "浅色", dark: "深色" })[store.scheme] || "跟随系统");
      const schemeIcon = computed(() => (store.scheme === "dark" ? "☾" : store.scheme === "light" ? "☀" : "◐"));

      const status = computed(() => store.data?.status || {});
      const issues = computed(() => (store.data?.issues || []).length);

      const navOptions = computed(() =>
        NAV.map((item) => ({
          key: item.key,
          label: item.label,
          icon: () => svgIcon(item.icon),
        })),
      );

      let resizeTimer = 0;
      function onResize() {
        window.clearTimeout(resizeTimer);
        resizeTimer = window.setTimeout(() => {
          store.narrow = window.innerWidth <= 960;
          if (!store.narrow) siderOpen.value = false;
        }, 80);
      }

      onMounted(async () => {
        try {
          store.token = localStorage.getItem(TOKEN_KEY) || "";
        } catch (error) {
          store.token = "";
        }
        S.applyScheme(S.readScheme());
        store.narrow = window.innerWidth <= 960;
        window.addEventListener("hashchange", syncRoute);
        window.addEventListener("resize", onResize);
        if (!location.hash) history.replaceState(null, "", "#/dashboard");
        syncRoute();
        await S.bootstrap();
      });

      onBeforeUnmount(() => {
        window.removeEventListener("hashchange", syncRoute);
        window.removeEventListener("resize", onResize);
      });

      return {
        store, auth, view, viewComponent, go, navOptions, siderOpen,
        gateInput, gateError, gateBusy, submitGate,
        cycleTheme, schemeLabel, schemeIcon, status, issues,
        titles: TITLES, kickers: KICKERS,
        fmtUptime: S.fmtUptime,
        cssVar: (name) => `var(--${name})`,
      };
    },
    template: `
      <div class="shell" v-if="store.data">
        <aside class="sider" :class="{ 'is-open': siderOpen }">
          <div class="sider-brand">
            <span class="sider-mark">
              <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 2.6 20.4 7v10L12 21.4 3.6 17V7z"/>
                <path d="M12 7.2 16.6 9.8v4.4L12 16.8l-4.6-2.6V9.8z"/>
              </svg>
            </span>
            <span class="sider-brand-text">
              <span class="sider-name">AMIYA / STELLAR</span>
              <span class="sider-sub">OPERATIONS CONSOLE</span>
            </span>
          </div>

          <div class="sider-nav">
            <n-menu :value="view" :options="navOptions" :indent="16" @update:value="go" />
          </div>

          <div class="sider-foot">
            <div class="sider-status">
              <div class="sider-status-row">
                <span>版本</span>
                <span class="sider-status-value">{{ store.data.version || '—' }}</span>
              </div>
              <div class="sider-status-row">
                <span>运行</span>
                <span class="sider-status-value">{{ fmtUptime(status.uptime_s) }}</span>
              </div>
              <div class="sider-status-row">
                <span>配置</span>
                <span class="sider-status-value">{{ status.config_ok ? '已加载' : '待修复' }}</span>
              </div>
            </div>
          </div>
        </aside>

        <div v-if="siderOpen" class="scrim" @click="siderOpen = false"></div>

        <div class="main">
          <header class="topbar">
            <n-button class="menu-toggle" quaternary size="small" @click="siderOpen = !siderOpen">菜单</n-button>
            <div class="topbar-title">
              <h1>{{ titles[view] }}</h1>
              <span class="kicker hide-sm">{{ kickers[view] }}</span>
            </div>
            <div class="topbar-spacer"></div>
            <div class="topbar-actions">
              <n-tag v-if="status.config_ok" size="small" type="success" :bordered="false">运行中</n-tag>
              <n-tag v-else size="small" type="warning" :bordered="false">配置待修复</n-tag>
              <n-tag v-if="issues" size="small" type="error" :bordered="false">{{ issues }} 项问题</n-tag>
              <n-tag v-if="status.model" size="small" :bordered="false" class="hide-sm">
                <span class="mono">{{ status.model }}</span>
              </n-tag>
              <n-tooltip>
                <template #trigger>
                  <n-button quaternary size="small" @click="cycleTheme">{{ schemeIcon }}</n-button>
                </template>
                {{ schemeLabel }}（点一下切换）
              </n-tooltip>
            </div>
          </header>

          <main class="content">
            <div class="content-inner">
              <component v-if="viewComponent" :is="viewComponent" />
              <div v-else class="empty-line">这个视图还没注册</div>
            </div>
          </main>
        </div>
      </div>

      <div v-else-if="!auth.required" class="boot">
        <div class="boot-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 2.6 20.4 7v10L12 21.4 3.6 17V7z"/>
            <path d="M12 7.2 16.6 9.8v4.4L12 16.8l-4.6-2.6V9.8z"/>
          </svg>
        </div>
        <div class="boot-text">正在读取 config.yaml…</div>
      </div>

      <div v-if="auth.required" class="gate">
        <n-card class="gate-card" :bordered="false">
          <div class="kicker mono" style="font-size: 10px; letter-spacing: 0.16em; color: var(--ink-3)">ACCESS CONTROL</div>
          <h2 style="margin: 6px 0 4px; font-size: 20px">需要访问口令</h2>
          <p class="muted" style="margin: 0 0 14px; font-size: 12.5px">
            这个界面能修改全部凭据、也能看到全部回复记录。输入 <code>webui.token</code> 后继续。
          </p>
          <n-input
            v-model:value="gateInput"
            type="password"
            show-password-on="click"
            placeholder="访问口令"
            @keyup.enter="submitGate"
          />
          <div v-if="gateError" style="margin-top: 8px; color: var(--danger); font-size: 12.5px">{{ gateError }}</div>
          <n-button type="primary" block style="margin-top: 12px" :loading="gateBusy" @click="submitGate">
            进入控制台
          </n-button>
        </n-card>
      </div>
    `,
  };

  // NMessageProvider 必须包在 useMessage 的外层，所以 provider 与 Shell 分两个组件
  const Root = {
    name: "Root",
    components: { Shell },
    setup() {
      const theme = computed(() => (store.theme === "dark" ? window.naive.darkTheme : null));
      const overrides = computed(() => S.themeOverrides[store.theme] || S.themeOverrides.light);
      return {
        theme,
        overrides,
        zhCN: window.naive.zhCN,
        dateZhCN: window.naive.dateZhCN,
      };
    },
    template: `
      <n-config-provider
        :theme="theme"
        :theme-overrides="overrides"
        :locale="zhCN"
        :date-locale="dateZhCN"
        abstract
      >
        <n-message-provider>
          <shell />
        </n-message-provider>
      </n-config-provider>
    `,
  };

  function mount() {
    const app = window.Vue.createApp(Root);
    if (window.naive.install) app.use(window.naive);
    for (const [name, component] of Object.entries(S.components || {})) app.component(name, component);
    app.mount("#app");
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount);
  else mount();
})();
