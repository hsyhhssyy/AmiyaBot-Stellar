/* ==========================================================================
   控制台：一屏回答三件事——它现在好不好、最近跑得怎么样、刚才说了什么。
   数据来自 /api/dashboard（启动期配置 + 记录聚合 + 装配层注入的实时读数）
   与 /api/records（延迟趋势用的逐条摘要），5 秒轮询；页面切走或标签页隐藏
   时停表，不在后台白烧请求。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, computed, onMounted, onBeforeUnmount } = Vue;
  const S = window.Stellar;
  const store = S.store;

  // 趋势取最近这么多条：再多柱子就细得看不出高低，也超出人一眼扫的范围
  const SERIES_LIMIT = 40;
  const SERIES_FETCH = 120;
  // 图表的坐标系是固定的，靠 preserveAspectRatio 横向拉伸；
  // 因此只画线与面（stroke 加 vector-effect），不画圆点，否则会被拉成椭圆
  const CHART_W = 720;
  const CHART_H = 168;
  const CHART_PAD_T = 16;
  const CHART_PAD_B = 12;

  function pathOf(points) {
    if (!points.length) return "";
    return points
      .map((point, index) => `${index ? "L" : "M"} ${point.x.toFixed(2)} ${point.y.toFixed(2)}`)
      .join(" ");
  }

  const StDashboard = {
    name: "StDashboard",
    setup() {
      const data = ref(null);
      const records = ref([]);
      const error = ref("");
      const loading = ref(true);
      let timer = 0;

      async function load(silent = false) {
        if (!silent) loading.value = true;
        try {
          const [dash, reply] = await Promise.all([
            S.request("/api/dashboard"),
            S.request(`/api/records?limit=${SERIES_FETCH}`),
          ]);
          if (dash.status === 401 || reply.status === 401) return;
          const body = dash.data;
          if (!body || !body.status) {
            error.value = body?.message || "读取运行状态失败";
            return;
          }
          data.value = body;
          if (reply.data && Array.isArray(reply.data.records)) records.value = reply.data.records;
          error.value = "";
        } catch (err) {
          error.value = String(err);
        } finally {
          loading.value = false;
        }
      }

      function schedule() {
        window.clearInterval(timer);
        timer = window.setInterval(() => {
          if (!document.hidden) load(true);
        }, 5000);
      }

      onMounted(() => {
        load();
        schedule();
      });
      onBeforeUnmount(() => window.clearInterval(timer));

      const status = computed(() => data.value?.status || {});
      const stats = computed(() => data.value?.stats || {});
      const live = computed(() => data.value?.live || {});
      const system = computed(() => data.value?.system || {});
      const mcp = computed(() => data.value?.mcp || {});
      const features = computed(() => data.value?.features || []);
      const recent = computed(() => data.value?.recent || []);
      const concurrency = computed(() => live.value.concurrency || {});
      const mcpServers = computed(() => mcp.value.servers || []);
      // 累计费用由 /api/dashboard 一并给出（服务端 30 秒缓存），不为一个数字再拉一次账单
      const billing = computed(() => data.value?.billing || {});
      const costNote = computed(() => {
        const value = billing.value;
        if (!value.available) return "计费未装配";
        return `今日 ${S.fmtMoney(value.today, 4)} · 累计 ${value.requests || 0} 次请求`;
      });

      const share = (part, whole) => (whole > 0 ? Math.round((part / whole) * 100) : 0);
      // 5/8 与 3/8 各自四舍五入会凑成 101%，宁可留一位小数也不要假合计
      const shareText = (part, whole) => {
        if (whole <= 0) return "—";
        const value = Math.round((part / whole) * 1000) / 10;
        return `${Number.isInteger(value) ? value : value.toFixed(1)}%`;
      };

      // ------------------------------------------------------------ 指标
      const tiles = computed(() => {
        const st = stats.value;
        const total = st.total || 0;
        const skipped = st.skipped || 0;
        return [
          {
            key: "total",
            label: "处理量",
            value: S.fmtNumber(total),
            sub: `已回复 ${st.answered || 0} · 沉默 ${skipped}`,
            meter: total ? share(st.answered || 0, total) : 0,
            tone: "accent",
          },
          {
            key: "latency",
            label: "平均延迟",
            value: total ? S.fmtMs(st.avg_ms || 0) : "—",
            sub: total ? `p50 ${S.fmtMs(st.p50_ms || 0)} · p95 ${S.fmtMs(st.p95_ms || 0)}` : "还没有记录",
            meter: 0,
            tone: "accent",
          },
          {
            key: "skip",
            label: "沉默率",
            value: total ? shareText(skipped, total) : "—",
            sub: total ? `出错 ${st.errors || 0} · 降级 ${st.degraded || 0}` : "还没有记录",
            meter: total ? share(skipped, total) : 0,
            tone: st.errors ? "bad" : "muted",
          },
          {
            key: "tokens",
            label: "TOKEN",
            value: S.fmtNumber(st.tokens || 0),
            sub: `工具 ${st.tool_calls || 0} 次 · 失败 ${st.tool_failures || 0}`,
            meter: 0,
            tone: "accent",
          },
        ];
      });

      // ------------------------------------------------------------ 体检
      const health = computed(() => {
        const st = status.value;
        const lv = live.value;
        const rows = [];

        rows.push({
          key: "config",
          label: "配置",
          state: st.config_ok ? "ok" : "bad",
          text: st.config_ok ? (st.boot_error ? "已加载 · 有启动告警" : "已加载") : "校验失败",
          to: "config",
        });

        const servers = mcp.value.servers || [];
        if (!servers.length) {
          rows.push({ key: "mcp", label: "MCP", state: "idle", text: "未配置服务端", to: "config" });
        } else {
          const enabled = servers.filter((item) => item.enabled);
          const down = enabled.filter((item) => item.ok === false);
          const unknown = enabled.filter((item) => item.ok !== true && item.ok !== false);
          const tools = enabled.reduce((sum, item) => sum + (item.ok ? Number(item.tools) || 0 : 0), 0);
          rows.push({
            key: "mcp",
            label: "MCP",
            state: down.length ? "bad" : unknown.length ? "warn" : "ok",
            text: down.length
              ? `${down.length} 个不可用 · ${down[0].name}`
              : unknown.length
                ? `${unknown.length} 个尚未探测`
                : `${enabled.length} 个可用 · ${tools} 工具`,
            to: "config",
          });
        }

        const models = features.value.find((item) => item.name === "模型配置");
        if (models) {
          rows.push({
            key: "models",
            label: "模型",
            state: models.state === "on" ? "ok" : models.state === "observe" ? "warn" : "bad",
            text: models.detail,
            to: "profiles",
          });
        }

        const cc = lv.concurrency || {};
        rows.push({
          key: "concurrency",
          label: "并发",
          state: cc.limit ? (cc.active >= cc.limit ? "warn" : "ok") : "idle",
          text: cc.limit ? `占用 ${cc.active}/${cc.limit}${cc.waiting ? ` · 等待 ${cc.waiting}` : ""}` : "未装配",
          to: "config",
        });

        const capacity = stats.value.capacity || 0;
        rows.push({
          key: "journal",
          label: "记录",
          state: capacity ? "ok" : "warn",
          text: capacity ? `内存 ${stats.value.total || 0}/${capacity} 条` : "仅内存，重启即丢",
          to: "records",
        });

        if (typeof lv.kb_ok === "boolean") {
          rows.push({
            key: "kb",
            label: "知识库",
            state: lv.kb_ok ? "ok" : "warn",
            text: lv.kb_ok ? "可用" : "未装配",
            to: "groups",
          });
        }

        return rows;
      });

      // ------------------------------------------------------------ 趋势
      const series = computed(() =>
        records.value
          .slice()
          .sort((a, b) => a.ts - b.ts)
          .slice(-SERIES_LIMIT),
      );

      const chart = computed(() => {
        const items = series.value;
        if (items.length < 2) return null;
        const peak = Math.max(...items.map((item) => Number(item.ms) || 0), 1);
        // 纵轴上界取到整秒：刻度读得懂，折线也不会被压成一条贴底的细线
        const max = Math.max(1000, Math.ceil(peak / 1000) * 1000);
        const inner = CHART_H - CHART_PAD_T - CHART_PAD_B;
        const yOf = (ms) => CHART_H - CHART_PAD_B - (Math.min(Number(ms) || 0, max) / max) * inner;
        const points = items.map((item, index) => ({
          x: (index / (items.length - 1)) * CHART_W,
          y: yOf(item.ms),
        }));
        const line = pathOf(points);
        const st = stats.value;
        const head = items[0];
        const tail = items[items.length - 1];
        // 同一天只显示时刻，跨天才补日期，否则一行里塞两个日期没人看
        const clock = (item) => new Date(item.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
        const sameDay = new Date(head.ts * 1000).toDateString() === new Date(tail.ts * 1000).toDateString();
        return {
          line,
          area: `${line} L ${CHART_W} ${CHART_H - CHART_PAD_B} L 0 ${CHART_H - CHART_PAD_B} Z`,
          p50: st.p50_ms ? yOf(st.p50_ms) : null,
          peak: S.fmtMs(max),
          from: sameDay ? clock(head) : S.fmtClock(head.ts),
          to: sameDay ? clock(tail) : S.fmtClock(tail.ts),
          count: items.length,
        };
      });

      const strip = computed(() =>
        series.value.map((item) => ({
          key: item.id,
          cls: `st-${item.status || "skipped"}`,
          title: `${S.fmtClock(item.ts)} · ${S.statusMeta(item.status).label} · ${S.fmtMs(item.ms)}`,
        })),
      );

      // ------------------------------------------------------------ 构成
      const STATUS_ORDER = ["ok", "degraded", "error", "skipped"];
      const donut = computed(() => {
        const map = stats.value.status || {};
        const total = Object.values(map).reduce((sum, value) => sum + (Number(value) || 0), 0);
        const radius = 52;
        const circumference = 2 * Math.PI * radius;
        let offset = 0;
        const segments = STATUS_ORDER.filter((key) => map[key]).map((key) => {
          const value = Number(map[key]) || 0;
          const length = (value / total) * circumference;
          const seg = {
            key,
            label: S.statusMeta(key).label,
            count: value,
            pct: shareText(value, total),
            dash: `${Math.max(length - 2, 0)} ${circumference - Math.max(length - 2, 0)}`,
            offset: -offset,
            cls: `is-${key}`,
          };
          offset += length;
          return seg;
        });
        return { total, segments, radius, circumference };
      });

      const modes = computed(() => {
        const map = stats.value.mode || {};
        const total = Object.values(map).reduce((sum, value) => sum + (Number(value) || 0), 0);
        return Object.entries(map)
          .sort((a, b) => b[1] - a[1])
          .map(([key, value]) => ({
            key,
            label: S.modeMeta(key).label,
            count: value,
            pct: shareText(value, total),
            pctNum: share(value, total),
          }));
      });

      // ------------------------------------------------------------ 其它
      const featureSummary = computed(() => {
        const list = features.value;
        const on = list.filter((item) => item.state === "on").length;
        const off = list.filter((item) => item.state !== "on");
        return { total: list.length, on, off };
      });

      const infoRows = computed(() => {
        const sys = system.value;
        return [
          ["PID", String(sys.pid || "—")],
          ["Python", sys.python || "—"],
          ["配置", sys.config_path || "—"],
          ["日志", `${(sys.log_level || "—").toUpperCase()} · ${sys.log_file || "仅控制台"}`],
          ["记录文件", sys.records_file || "仅内存"],
        ];
      });

      function openRecord(item) {
        store.recordsFocus = item.id;
        location.hash = "#/records";
      }

      function go(key) {
        location.hash = `#/${key}`;
      }

      return {
        data, error, loading, status, stats, live, system, mcp, mcpServers, features, recent, concurrency,
        billing, costNote,
        tiles, health, series, chart, strip, donut, modes, featureSummary, infoRows,
        openRecord, go,
        refresh: () => load(),
        S,
        groupName: S.groupLabel,
      };
    },
    template: `
      <div class="dash">
        <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>

        <div class="dash-row">
          <section class="dash-hero">
            <div class="hero-main">
              <div class="hero-state" :class="status.config_ok ? 'is-ok' : 'is-bad'">
                <span class="hero-dot"></span>
                {{ status.config_ok ? '运行中' : '配置待修复' }}
              </div>
              <div class="hero-meta">
                <span class="mono">v{{ data && data.version }}</span>
                <span>已运行 {{ S.fmtUptime(status.uptime_s) }}</span>
                <span v-if="system.started_at">{{ S.fmtClock(system.started_at) }} 启动</span>
                <button class="info-link" type="button" :disabled="loading" @click="refresh">
                  {{ loading ? '刷新中…' : '刷新' }}
                </button>
              </div>
            </div>
            <div class="hero-facts">
              <div class="fact">
                <span class="fact-k">并发占用</span>
                <span class="fact-v mono">{{ concurrency.limit ? (concurrency.active || 0) + '/' + concurrency.limit : '—' }}</span>
              </div>
              <div class="fact">
                <span class="fact-k">活跃会话</span>
                <span class="fact-v mono">{{ live.sessions == null ? '—' : live.sessions }}</span>
              </div>
              <div class="fact">
                <span class="fact-k">最近活动</span>
                <span class="fact-v">{{ stats.last_ts ? S.fmtAgo(stats.last_ts) : '—' }}</span>
              </div>
              <button type="button" class="fact fact-btn" :title="costNote" @click="go('billing')">
                <span class="fact-k">总费用</span>
                <span class="fact-v mono">{{ billing.available ? S.fmtMoney(billing.total, 2) : '—' }}</span>
              </button>
            </div>
          </section>

          <section class="dash-card dash-health">
            <div class="card-head"><span class="card-title">体检</span></div>
            <div class="health-list">
              <button v-for="row in health" :key="row.key" class="health-row" @click="go(row.to)">
                <span class="health-dot" :class="'is-' + row.state"></span>
                <span class="health-label">{{ row.label }}</span>
                <span class="health-text" :title="row.text">{{ row.text }}</span>
              </button>
            </div>
          </section>
        </div>

        <div class="dash-tiles">
          <div v-for="item in tiles" :key="item.key" class="dash-tile" :class="'tone-' + item.tone">
            <span class="tile-label">{{ item.label }}</span>
            <span class="tile-value">{{ item.value }}</span>
            <span class="tile-sub" :title="item.sub">{{ item.sub }}</span>
            <span v-if="item.meter" class="tile-meter"><i :style="{ width: item.meter + '%' }"></i></span>
          </div>
        </div>

        <div class="dash-row is-chart">
          <section class="dash-card dash-chart">
            <div class="card-head">
              <span class="card-title">延迟趋势</span>
              <span class="card-note" v-if="chart">最近 {{ chart.count }} 条</span>
              <span class="spacer"></span>
              <span v-if="chart" class="legend"><i class="st-ok"></i>回复<i class="st-skipped"></i>沉默<i class="st-error"></i>出错</span>
            </div>
            <div v-if="!chart" class="empty-line">至少两条记录才会画出趋势。</div>
            <div v-else class="chart-wrap">
              <svg class="chart-svg" :viewBox="'0 0 720 168'" preserveAspectRatio="none" role="img" aria-label="最近回复延迟">
                <defs>
                  <linearGradient id="dash-area" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="var(--accent)" stop-opacity="0.22"/>
                    <stop offset="100%" stop-color="var(--accent)" stop-opacity="0"/>
                  </linearGradient>
                </defs>
                <line v-if="chart.p50" class="chart-ref" x1="0" :y1="chart.p50" x2="720" :y2="chart.p50" vector-effect="non-scaling-stroke"/>
                <path :d="chart.area" fill="url(#dash-area)"/>
                <path :d="chart.line" class="chart-line" vector-effect="non-scaling-stroke"/>
              </svg>
              <div class="chart-strip">
                <span v-for="cell in strip" :key="cell.key" :class="cell.cls" :title="cell.title"></span>
              </div>
              <div class="chart-axis">
                <span class="mono">{{ chart.from }} → {{ chart.to }}</span>
                <span class="mono">p50 {{ S.fmtMs(stats.p50_ms) }} · 峰值 {{ chart.peak }}</span>
              </div>
            </div>
          </section>

          <section class="dash-card dash-donut">
            <div class="card-head"><span class="card-title">回复构成</span><span class="spacer"></span><span class="card-note">自启动</span></div>
            <div v-if="!donut.total" class="empty-line">还没有记录。</div>
            <div v-else class="donut-body">
              <svg class="donut" viewBox="0 0 140 140" role="img" aria-label="回复状态构成">
                <circle cx="70" cy="70" :r="donut.radius" class="donut-rail" fill="none" stroke-width="12"/>
                <circle
                  v-for="seg in donut.segments"
                  :key="seg.key"
                  cx="70" cy="70" :r="donut.radius" fill="none" stroke-width="12"
                  :class="'donut-seg ' + seg.cls"
                  :stroke-dasharray="seg.dash"
                  :stroke-dashoffset="seg.offset"
                  transform="rotate(-90 70 70)"
                >
                  <title>{{ seg.label }} {{ seg.count }}</title>
                </circle>
                <text x="70" y="68" class="donut-total" text-anchor="middle">{{ donut.total }}</text>
                <text x="70" y="86" class="donut-cap" text-anchor="middle">条</text>
              </svg>
              <div class="donut-legend">
                <div v-for="seg in donut.segments" :key="seg.key" class="legend-row">
                  <i :class="seg.cls"></i>
                  <span class="legend-name">{{ seg.label }}</span>
                  <span class="legend-count mono">{{ seg.count }}</span>
                  <span class="legend-pct mono">{{ seg.pct }}</span>
                </div>
              </div>
            </div>
            <div v-if="modes.length" class="mode-bars">
              <div v-for="item in modes" :key="item.key" class="mode-row">
                <span class="mode-name">{{ item.label }}</span>
                <span class="mode-track"><i :style="{ width: Math.max(item.pctNum, 2) + '%' }"></i></span>
                <span class="mode-count mono">{{ item.count }}</span>
              </div>
            </div>
          </section>
        </div>

        <div class="dash-row is-grow">
          <section class="dash-card dash-activity">
            <div class="card-head">
              <span class="card-title">最近活动</span>
              <span class="spacer"></span>
              <n-button quaternary size="tiny" @click="go('records')">全部记录</n-button>
            </div>
            <div v-if="!recent.length" class="empty-line">还没有回复记录。它回应一次就会出现在这里。</div>
            <div v-else class="activity-list">
              <div v-for="item in recent" :key="item.id" class="activity-row" @click="openRecord(item)">
                <span class="activity-time mono">{{ S.fmtClock(item.ts) }}</span>
                <n-tag size="tiny" :bordered="false" :type="S.modeMeta(item.mode).type">{{ S.modeMeta(item.mode).label }}</n-tag>
                <span class="activity-text">{{ item.reply || item.text || '（无内容）' }}</span>
                <span class="activity-ms mono">{{ S.fmtMs(item.ms) }}</span>
              </div>
            </div>
          </section>

          <section class="dash-card dash-info">
            <div class="card-head"><span class="card-title">运行信息</span></div>
            <dl class="kv-list info-kv">
              <template v-for="row in infoRows" :key="row[0]">
                <dt>{{ row[0] }}</dt>
                <dd class="mono truncate" :title="row[1]">{{ row[1] }}</dd>
              </template>
            </dl>
            <div class="info-foot">
              <button v-if="featureSummary.total" class="info-link" @click="go('config')">能力 {{ featureSummary.on }}/{{ featureSummary.total }} 项启用</button>
              <span v-if="featureSummary.off.length" class="info-off">
                未启用 {{ featureSummary.off.map((item) => item.name).join('、') }}
              </span>
            </div>
          </section>

          <section class="dash-card dash-servers">
            <div class="card-head">
              <span class="card-title">MCP 服务端</span>
              <span class="spacer"></span>
              <span class="card-note">{{ mcpServers.length }} 个</span>
            </div>
            <div v-if="!mcpServers.length" class="empty-line">未配置服务端。</div>
            <div v-else class="server-list">
              <div v-for="server in mcpServers" :key="server.name" class="server-item">
                <span class="server-dot" :class="server.ok === true ? 'is-ok' : server.ok === false ? 'is-bad' : 'is-idle'"></span>
                <span class="server-name mono">{{ server.name }}</span>
                <span class="server-state mono">{{ server.ok === true ? server.tools + ' 工具' : server.ok === false ? '不可用' : '未探测' }}</span>
                <span class="server-url truncate" :title="server.error || server.url">{{ server.url || '地址未填' }}</span>
              </div>
            </div>
          </section>
        </div>
      </div>
    `,
  };

  S.views = S.views || {};
  S.views.dashboard = StDashboard;
})();
