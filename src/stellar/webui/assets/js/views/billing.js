/* Stellar 控制台 · API 费用账单 */

(() => {
  "use strict";
  const { ref, reactive, computed, onMounted, h } = Vue;
  const S = window.Stellar;
  const LIMIT = 100;
  const filterToggle = { open: "收起筛选", closed: "展开筛选" };
  const groupings = [
    ["key_scope", "每日 · API Key · 群/私聊"],
    ["key", "每日 · API Key"],
    ["scope", "每日 · 群/私聊"],
    ["day", "每日总消费"],
    ["detail", "不聚合 · 请求明细"],
  ].map(([value, label]) => ({ value, label }));
  const labels = {
    answer: "对话回复", join: "主动接话", judge: "主动插话判断", vision: "识图",
    sticker: "表情包学习", style: "群风格学习", groupkb: "群知识库学习",
    web_search: "联网搜索", web_fetch: "网页抓取", tts: "语音合成", probe: "连接测试",
    group: "群聊", direct: "私聊", channel: "频道", public: "公共任务",
    known: "已计费", unknown: "费用未知", unpriced: "未配置价格",
    success: "成功", rejected: "拒绝",
  };
  const filterDefs = [
    ["key_id", "API Key"], ["channel", "渠道"], ["channel_id", "群聊 / 私聊 ID"],
    ["provider", "供应商"], ["model", "模型"], ["purpose", "调用用途"],
    ["status", "请求状态"], ["billing_status", "计费状态"],
  ];
  const money = (value) => {
    const amount = Number(value || 0);
    return Number.isFinite(amount) ? "¥" + amount.toLocaleString("zh-CN", {
      minimumFractionDigits: 2, maximumFractionDigits: 12,
    }) : "—";
  };
  function localDay(offset = 0) {
    return new Date(Date.now() + 8 * 3600000 + offset * 86400000).toISOString().slice(0, 10);
  }
  function scope(row) {
    if (row.channel === "public") return "公共任务";
    if (!row.channel) return "—";
    if (row.channel === "group" && row.channel_id) return billingGroupLabel(row.channel_id);
    return (labels[row.channel] || row.channel) + (row.channel_id ? " · " + row.channel_id : "");
  }
  function billingGroupLabel(id) {
    return `${S.store.groupNames[id] || labels.group}(${id.slice(0, 5)})`;
  }
  function dateTime(row) {
    return new Date(row.timestamp * 1000).toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai", hour12: false,
    });
  }
  function displayPrice(row) {
    const p = row.pricing || {};
    if (p.unit === "million_tokens") return [p.cache_hit, p.cache_miss, p.output].join(" / ") + " 元/百万";
    if (p.unit === "10000_chars") return (p.rate || "0") + " 元/万字符";
    return (p.rate || "0") + " 元/次";
  }
  const StBillingView = {
    name: "StBillingView",
    setup() {
      const filters = reactive(Object.fromEntries(filterDefs.map(([key]) => [key, ""])));
      const start = ref(localDay(-6));
      const end = ref(localDay());
      const groupBy = ref("key_scope");
      const result = ref({ items: [], total: 0, cost: "0", requests: 0, unknown: 0, unpriced: 0, options: {}, keys: {}, group_ids: [] });
      const groupIds = computed(() => new Set(result.value.group_ids));
      const filtersOpen = ref(true);
      const page = ref(1);
      const loading = ref(false);
      const error = ref("");
      const detail = ref(null);
      let requestNo = 0;
      function options(key) {
        return [{ label: "全部", value: "" }, ...(result.value.options[key] || []).map(value => {
          let label = labels[value] || value;
          if (key === "key_id") label = result.value.keys[value] || value.slice(0, 8);
          if (key === "channel_id") label = groupIds.value.has(value) ? billingGroupLabel(value) : value;
          return { value, label };
        })];
      }
      async function load(reset = false) {
        if (reset) page.value = 1;
        const current = ++requestNo;
        loading.value = true;
        error.value = "";
        try {
          const params = new URLSearchParams({
            start: start.value, end: end.value, group_by: groupBy.value,
            offset: String((page.value - 1) * LIMIT), limit: String(LIMIT),
          });
          for (const [key, value] of Object.entries(filters)) if (value) params.set(key, value);
          const { data } = await S.request("/api/billing?" + params.toString());
          if (current !== requestNo) return;
          if (!data.ok) {
            error.value = data.message || "读取费用失败";
            return;
          }
          result.value = data;
          S.needGroupNames(data.group_ids || []);
        } catch (err) {
          if (current === requestNo) error.value = String(err);
        } finally {
          if (current === requestNo) loading.value = false;
        }
      }
      function reset() {
        for (const [key] of filterDefs) filters[key] = "";
        start.value = localDay(-6);
        end.value = localDay();
        groupBy.value = "key_scope";
        load(true);
      }
      function setPage(next) { page.value = next; load(); }
      const columns = computed(() => {
        const mode = groupBy.value;
        const isDetail = mode === "detail";
        const cols = [{ title: isDetail ? "请求时间 (北京时间)" : "日期", key: "day", width: isDetail ? 172 : 110,
          render: row => isDetail ? dateTime(row) : row.day }];
        if (["key", "key_scope", "detail"].includes(mode)) cols.push({
          title: "API Key", key: "key_label", minWidth: 185, ellipsis: { tooltip: true },
          render: row => row.key_label || "—",
        });
        if (["scope", "key_scope", "detail"].includes(mode)) cols.push({
          title: "归属", key: "channel", minWidth: 150, ellipsis: { tooltip: true }, render: scope,
        });
        if (isDetail) cols.push(
          { title: "用途", key: "purpose", width: 118, render: row => labels[row.purpose] || row.purpose },
          { title: "模型", key: "model", minWidth: 132, ellipsis: { tooltip: true } },
          { title: "输入 / 缓存 / 输出", key: "usage", width: 160,
            render: row => [row.usage?.prompt_tokens, row.usage?.cache_hit_tokens, row.usage?.completion_tokens].map(v => v ?? "—").join(" / ") },
          { title: "状态", key: "billing_status", width: 100, render: row => labels[row.billing_status] || row.billing_status },
          { title: "重试序号", key: "attempt", width: 90 },
        );
        else cols.push(
          { title: "请求数", key: "requests", width: 85 },
          { title: "输入 Token", key: "input_tokens", width: 120 },
          { title: "缓存命中", key: "cache_hit_tokens", width: 110 },
          { title: "输出 Token", key: "output_tokens", width: 110 },
          { title: "未知费用", key: "unknown", width: 100 },
          { title: "未定价", key: "unpriced", width: 85 },
        );
        cols.push({
          title: isDetail ? "费用（人民币）" : "总费用（人民币）", key: "cost", width: 150,
          fixed: isDetail ? undefined : "right", render: row => money(row.cost),
        });
        if (isDetail) cols.push({
          title: "详情", key: "detail", width: 75,
          render: row => h("button", { class: "link", onClick: () => { detail.value = row; } }, "查看"),
        });
        return cols;
      });
      const scrollWidth = computed(() => columns.value.reduce((width, col) => width + (col.width ?? col.minWidth), 0));
      onMounted(() => load(true));
      return {
        filters, filterDefs, filtersOpen, filterToggle, start, end, groupBy, groupings, result, page, loading, error, detail,
        options, load, reset, setPage, columns, scrollWidth, money, scope, dateTime, displayPrice, labels, LIMIT,
      };
    },
    template: `
      <div class="stack">
        <n-card title="费用账单" size="small">
          <template #header-extra>
            <n-button size="small" text :aria-expanded="filtersOpen" aria-controls="billing-filters"
              @click="filtersOpen = !filtersOpen">{{ filtersOpen ? filterToggle.open : filterToggle.closed }}</n-button>
          </template>
          <div v-show="filtersOpen" id="billing-filters">
            <div class="field-grid">
              <n-form-item label="开始日期（北京时间）"><n-input v-model:value="start" placeholder="YYYY-MM-DD" /></n-form-item>
              <n-form-item label="结束日期（北京时间）"><n-input v-model:value="end" placeholder="YYYY-MM-DD" /></n-form-item>
              <n-form-item v-for="[key,label] in filterDefs" :key="key" :label="label">
                <n-select v-model:value="filters[key]" :options="options(key)" filterable />
              </n-form-item>
              <n-form-item label="聚合方式"><n-select v-model:value="groupBy" :options="groupings" /></n-form-item>
            </div>
            <div class="row" style="gap:8px">
              <n-button type="primary" :loading="loading" @click="load(true)">查询</n-button>
              <n-button secondary @click="reset">重置</n-button>
            </div>
          </div>
        </n-card>
        <n-alert v-if="error" type="error">{{ error }}</n-alert>
        <n-card size="small">
          <div class="row row-wrap" style="gap:24px">
            <div><div class="muted">已统计总费用</div><strong>{{ money(result.cost) }}</strong></div>
            <div><div class="muted">请求次数</div><strong>{{ result.requests }}</strong></div>
            <div><div class="muted">未知费用（按 0）</div><strong>{{ result.unknown }}</strong></div>
            <div><div class="muted">未定价（按 0）</div><strong>{{ result.unpriced }}</strong></div>
          </div>
        </n-card>
        <n-card title="请求及计费明细" size="small">
          <n-data-table :columns="columns" :data="result.items" :loading="loading" :pagination="false"
            :scroll-x="scrollWidth" size="small" />
          <div class="row row-wrap" style="justify-content:space-between;margin-top:12px">
            <span class="muted">共 {{ result.total }} 条</span>
            <n-pagination :page="page" :page-size="LIMIT" :item-count="result.total" @update:page="setPage" />
          </div>
        </n-card>
        <n-modal :show="Boolean(detail)" preset="card" title="请求计费详情" style="width:min(720px,94vw)"
          @update:show="value => { if (!value) detail = null; }">
          <div v-if="detail" class="stack">
            <div>{{ dateTime(detail) }} · {{ scope(detail) }}</div>
            <div>{{ detail.key_label }} · {{ detail.provider }} · {{ detail.model }}</div>
            <div>用途：{{ labels[detail.purpose] || detail.purpose }} · 重试序号：{{ detail.attempt }}</div>
            <div>费用：{{ money(detail.cost) }}（{{ labels[detail.billing_status] || detail.billing_status }}）</div>
            <div>单价快照：{{ displayPrice(detail) }} · {{ detail.pricing?.period || "" }} · {{ detail.pricing?.source }}</div>
            <div>用量：{{ JSON.stringify(detail.usage) }}</div>
            <div>计费数量：{{ detail.quantity ?? "—" }} · 耗时：{{ detail.latency_ms }} ms</div>
          </div>
        </n-modal>
      </div>
    `,
  };
  S.views = S.views || {};
  S.views.billing = StBillingView;
})();
