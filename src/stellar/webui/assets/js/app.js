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
    dashboard: '<rect x="3.5" y="3.5" width="7" height="7" rx="1.6"/><rect x="13.5" y="3.5" width="7" height="4.5" rx="1.6"/><rect x="13.5" y="11" width="7" height="9.5" rx="1.6"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.6"/>',
    config: '<path d="M4 7h9"/><path d="M17 7h3"/><circle cx="15" cy="7" r="2"/><path d="M4 17h3"/><path d="M11 17h9"/><circle cx="9" cy="17" r="2"/>',
    profiles: '<path d="M12 3.2 20.4 8 12 12.8 3.6 8z"/><path d="M3.6 12.6 12 17.4l8.4-4.8"/><path d="M3.6 16.8 12 21.6l8.4-4.8"/>',
    groups: '<circle cx="9" cy="8" r="3"/><path d="M3.5 19c.6-3.2 2.8-5 5.5-5s4.9 1.8 5.5 5"/><circle cx="17" cy="9.5" r="2.2"/><path d="M16 14.4c2.2.2 3.9 1.7 4.5 4.1"/>',
    billing: '<rect x="3" y="5" width="18" height="14" rx="2.2"/><path d="M3 9.5h18M15.5 15h2.5"/>',
    records: '<path d="M4 6.5h16"/><path d="M4 12h16"/><path d="M4 17.5h10"/>',
    logs: '<rect x="3.5" y="4.5" width="17" height="15" rx="2.2"/><path d="m7.5 10 2 2-2 2"/><path d="M12.5 14h4"/>',
    stickers: '<rect x="3.5" y="3.5" width="17" height="17" rx="4"/><circle cx="9" cy="9.5" r=".8" fill="currentColor"/><circle cx="15" cy="9.5" r=".8" fill="currentColor"/><path d="M8.5 14.2c1.8 2.4 5.2 2.4 7 0"/>',
    menu: '<path d="M4 7h16"/><path d="M4 12h16"/><path d="M4 17h16"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2.5 12h2M19.5 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    moon: '<path d="M19.5 14.5A7.5 7.5 0 0 1 9.5 4.5a7.5 7.5 0 1 0 10 10z"/>',
    auto: '<circle cx="12" cy="12" r="8"/><path d="M12 4v16a8 8 0 0 0 0-16z" fill="currentColor" stroke="none"/>',
  };

  const svgIcon = (name, size = 16) =>
    h("svg", {
      viewBox: "0 0 24 24",
      width: size,
      height: size,
      fill: "none",
      stroke: "currentColor",
      "stroke-width": 1.65,
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      innerHTML: ICONS[name] || "",
    });

  const NAV_GROUPS = [
    {
      label: "运行",
      items: [
        { key: "dashboard", label: "控制台", icon: "dashboard" },
        { key: "billing", label: "费用", icon: "billing" },
        { key: "logs", label: "运行日志", icon: "logs" },
      ],
    },
    {
      label: "管理",
      items: [
        { key: "groups", label: "群聊管理", icon: "groups" },
        { key: "records", label: "回复记录", icon: "records" },
        { key: "profiles", label: "模型配置", icon: "profiles" },
        { key: "stickers", label: "表情包", icon: "stickers" },
        { key: "config", label: "系统配置", icon: "config" },
      ],
    },
  ];

  const TITLES = { dashboard: "控制台", config: "系统配置", profiles: "模型配置", groups: "群聊管理", records: "回复记录", billing: "费用", logs: "运行日志", stickers: "表情包" };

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
          gateError.value = auth.error || "密码不对，再试一次。";
          return;
        }
        try {
          localStorage.setItem(TOKEN_KEY, value);
        } catch (error) {
          /* 隐私模式忽略 */
        }
        auth.error = "";
        gateError.value = "";
        gateInput.value = "";
      }

      function cycleTheme() {
        const order = ["auto", "light", "dark"];
        S.applyScheme(order[(order.indexOf(store.scheme) + 1) % order.length]);
      }

      const schemeLabel = computed(() => ({ auto: "跟随系统", light: "浅色模式", dark: "深色模式" })[store.scheme] || "跟随系统");
      const schemeIconName = computed(() => (store.scheme === "dark" ? "moon" : store.scheme === "light" ? "sun" : "auto"));

      const status = computed(() => store.data?.status || {});
      const issues = computed(() => (store.data?.issues || []).length);

      const navGroups = computed(() =>
        NAV_GROUPS.map((group) => ({
          label: group.label,
          options: group.items.map((item) => ({
            key: item.key,
            label: item.label,
            icon: () => svgIcon(item.icon, 15),
          })),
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

      function onKeydown(event) {
        if (event.key === "Escape" && siderOpen.value) siderOpen.value = false;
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
        window.addEventListener("keydown", onKeydown);
        if (!location.hash) history.replaceState(null, "", "#/dashboard");
        syncRoute();
        await S.bootstrap();
      });

      onBeforeUnmount(() => {
        window.removeEventListener("hashchange", syncRoute);
        window.removeEventListener("resize", onResize);
        window.removeEventListener("keydown", onKeydown);
      });

      const MenuIcon = { render: () => svgIcon("menu", 16) };
      const SchemeIcon = { render: () => svgIcon(schemeIconName.value, 15) };

      return {
        store, auth, view, viewComponent, go, navGroups, siderOpen,
        gateInput, gateError, gateBusy, submitGate,
        cycleTheme, schemeLabel, status, issues,
        titles: TITLES,
        fmtUptime: S.fmtUptime,
        MenuIcon, SchemeIcon,
      };
    },
    template: `
      <div class="shell" v-if="store.data">
        <aside class="sider" :class="{ 'is-open': siderOpen }">
          <div class="sider-brand" @click="go('dashboard')" role="button" tabindex="0" @keydown.enter.prevent="go('dashboard')">
            <span class="sider-mark" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 2.5 20.5 7.4v9.2L12 21.5 3.5 16.6V7.4z"/>
                <path d="M12 7.5 16 9.8v4.4L12 16.5l-4-2.3V9.8z"/>
                <circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/>
              </svg>
            </span>
            <span class="sider-brand-text">
              <span class="sider-name">Stellar</span>
              <span class="sider-sub">Amiya Console</span>
            </span>
          </div>

          <nav class="sider-nav" aria-label="主导航">
            <div v-for="group in navGroups" :key="group.label" class="sider-group">
              <div class="sider-group-label">{{ group.label }}</div>
              <n-menu :value="view" :options="group.options" :indent="14" @update:value="go" />
            </div>
          </nav>

          <div class="sider-foot">
            <div class="sider-status">
              <div class="sider-status-row">
                <span class="sider-status-k">版本</span>
                <span class="sider-status-value truncate">v{{ store.data.version || '—' }}</span>
              </div>
              <div class="sider-status-row">
                <span class="sider-status-k">运行</span>
                <span class="sider-status-value truncate">{{ fmtUptime(status.uptime_s) }}</span>
              </div>
              <div class="sider-status-row">
                <span class="sider-status-k">配置</span>
                <span class="sider-status-value" :class="status.config_ok ? 'is-ok' : 'is-warn'">
                  {{ status.config_ok ? '正常' : '待修复' }}
                </span>
              </div>
            </div>
          </div>
        </aside>

        <div v-if="siderOpen" class="scrim" @click="siderOpen = false"></div>

        <div class="main">
          <header class="topbar">
            <n-button class="menu-toggle" quaternary size="small" aria-label="打开菜单" @click="siderOpen = !siderOpen">
              <template #icon><component :is="MenuIcon" /></template>
            </n-button>
            <div class="topbar-title">
              <h1>{{ titles[view] }}</h1>
            </div>
            <div class="topbar-spacer"></div>
            <div class="topbar-actions">
              <button
                type="button"
                class="status-pill"
                :class="status.config_ok ? 'is-ok' : 'is-warn'"
                @click="go(status.config_ok ? 'dashboard' : 'config')"
              >
                <span class="status-pill-dot"></span>
                <span>{{ status.config_ok ? '运行中' : '配置待修复' }}</span>
              </button>
              <button
                v-if="issues"
                type="button"
                class="status-pill is-bad"
                @click="go('config')"
              >
                <span>{{ issues }} 项问题</span>
              </button>
              <n-tooltip>
                <template #trigger>
                  <button type="button" class="icon-btn" :aria-label="schemeLabel" @click="cycleTheme">
                    <component :is="SchemeIcon" />
                  </button>
                </template>
                {{ schemeLabel }}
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
          <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 2.5 20.5 7.4v9.2L12 21.5 3.5 16.6V7.4z"/>
            <path d="M12 7.5 16 9.8v4.4L12 16.5l-4-2.3V9.8z"/>
            <circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/>
          </svg>
        </div>
        <div class="boot-text">正在读取 config.yaml…</div>
      </div>

      <div v-if="auth.required" class="gate">
        <div class="gate-card">
          <div class="gate-brand">
            <span class="sider-mark" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 2.5 20.5 7.4v9.2L12 21.5 3.5 16.6V7.4z"/>
                <path d="M12 7.5 16 9.8v4.4L12 16.5l-4-2.3V9.8z"/>
                <circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none"/>
              </svg>
            </span>
            <span class="sider-name">Stellar</span>
          </div>
          <h2 class="gate-title">访问验证</h2>
          <p class="gate-desc">输入访问密码以继续。连续输错 5 次将锁定 5 分钟。</p>
          <n-input
            v-model:value="gateInput"
            type="password"
            show-password-on="click"
            placeholder="访问密码"
            @keyup.enter="submitGate"
          />
          <div v-if="gateError" class="gate-error">{{ gateError }}</div>
          <n-button type="primary" block style="margin-top: 14px" :loading="gateBusy" @click="submitGate">
            进入控制台
          </n-button>
        </div>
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
