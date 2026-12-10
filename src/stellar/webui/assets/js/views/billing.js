/* Stellar 控制台 · API 费用账单
   筛选只占一行：日期、聚合与两个常用维度直接可见，其余维度折叠；
   高度全部让给表格，表格自己滚动。累计费用另在控制台首屏展示。 */

(() => {
  "use strict";
  const { ref, reactive, computed, watch, onMounted, h } = Vue;
  const S = window.Stellar;
  const LIMIT = 100;
  const costTitles = { detail: "费用（人民币）", total: "总费用（人民币）" };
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
  // 常用的两个维度留在工具栏，其余进「更多筛选」
  const PRIMARY_KEYS = new Set(["key_id", "channel"]);
  const primaryDefs = filterDefs.filter(([key]) => PRIMARY_KEYS.has(key));
  const moreDefs = filterDefs.filter(([key]) => !PRIMARY_KEYS.has(key));
  const money = (value) => S.fmtMoney(value);
  function localDay(offset = 0) {
    return new Date(Date.now() + 8 * 3600000 + offset * 86400000).toISOString().slice(0, 10);
  }
  function billingGroupLabel(id) {
    return `${S.store.groupNames[id] || labels.group}(${id.slice(0, 5)})`;
  }
  function scope(row) {
    if (row.channel === "public") return "公共任务";
    if (!row.channel) return "—";
    if (row.channel === "group" && row.channel_id) return billingGroupLabel(row.channel_id);
    return (labels[row.channel] || row.channel) + (row.channel_id ? " · " + row.channel_id : "");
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
      const filters = reactive(Object.fromEntries(filterDefs.map(([key]) => [key, null])));
      const range = ref([localDay(-6), localDay()]);
      const groupBy = ref("key_scope");
      const moreOpen = ref(false);
      const result = ref({
        items: [], total: 0, cost: "0", requests: 0, unknown: 0, unpriced: 0,
        options: {}, keys: {}, group_ids: [],
      });
      const groupIds = computed(() => new Set(result.value.group_ids));
      const page = ref(1);
      const loading = ref(false);
      const error = ref("");
      const detail = ref(null);
      let requestNo = 0;
      const moreCount = computed(() => moreDefs.filter(([key]) => filters[key]).length);
      function options(key) {
        return (result.value.options[key] || []).map(value => {
          let label = labels[value] || value;
          if (key === "key_id") label = result.value.keys[value] || value.slice(0, 8);
          if (key === "channel_id") label = groupIds.value.has(value) ? billingGroupLabel(value) : value;
          return { value, label };
        });
      }
      async function load(reset = false) {
        if (reset) page.value = 1;
        const current = ++requestNo;
        loading.value = true;
        error.value = "";
        const [start, end] = range.value && range.value[0] && range.value[1]
          ? range.value
          : [localDay(-6), localDay()];
        try {
          const params = new URLSearchParams({
            start, end, group_by: groupBy.value,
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
        for (const [key] of filterDefs) filters[key] = null;
        range.value = [localDay(-6), localDay()];
        groupBy.value = "key_scope";
        moreOpen.value = false;
        load(true);
      }
      function setPage(next) { page.value = next; load(); }
      // 聚合方式决定列，换了就必须重取；筛选与日期仍等「查询」再应用
      watch(groupBy, () => load(true));
      const columns = computed(() => {
        const mode = groupBy.value;
        const isDetail = mode === "detail";
        const cols = [{ title: isDetail ? "请求时间 (北京时间)" : "日期", key: "day", width: isDetail ? 172 : 108,
          render: row => isDetail ? dateTime(row) : row.day }];
        if (["key", "key_scope", "detail"].includes(mode)) cols.push({
          title: "API Key", key: "key_label", width: 150, ellipsis: { tooltip: true },
          render: row => row.key_label || "—",
        });
        if (["scope", "key_scope", "detail"].includes(mode)) cols.push({
          title: "归属", key: "channel", width: 132, ellipsis: { tooltip: true }, render: scope,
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
          { title: "请求数", key: "requests", width: 64 },
          { title: "输入 Token", key: "input_tokens", width: 90 },
          { title: "缓存命中", key: "cache_hit_tokens", width: 90 },
          { title: "输出 Token", key: "output_tokens", width: 90 },
          { title: "未知费用", key: "unknown", width: 84 },
          { title: "未定价", key: "unpriced", width: 70 },
        );
        cols.push({
          title: isDetail ? costTitles.detail : costTitles.total, key: "cost", width: 136,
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
        filters, primaryDefs, moreDefs, moreCount, moreOpen, range, groupBy, groupings, result, page,
        loading, error, detail, options, load, reset, setPage, columns, scrollWidth, money, scope, dateTime,
        displayPrice, labels, LIMIT,
      };
    },
    template: `
      <div class="view">
        <div class="bill-bar">
          <n-date-picker
            v-model:formatted-value="range"
            type="daterange"
            value-format="yyyy-MM-dd"
            size="small"
            :clearable="false"
            class="bill-range"
          />
          <n-select v-model:value="groupBy" :options="groupings" size="small" class="bill-group" />
          <n-select
            v-for="[key, label] in primaryDefs"
            :key="key"
            v-model:value="filters[key]"
            :options="options(key)"
            :placeholder="label"
            size="small"
            clearable
            filterable
            :class="key === 'key_id' ? 'bill-key' : 'bill-channel'"
          />
          <n-button size="small" secondary :type="moreCount ? 'primary' : 'default'" @click="moreOpen = !moreOpen">
            更多筛选<span v-if="moreCount"> · {{ moreCount }}</span>
          </n-button>
          <span class="spacer"></span>
          <n-button type="primary" size="small" :loading="loading" @click="load(true)">查询</n-button>
          <n-button size="small" secondary @click="reset">重置</n-button>
        </div>

        <div v-if="moreOpen" class="bill-more">
          <n-select
            v-for="[key, label] in moreDefs"
            :key="key"
            v-model:value="filters[key]"
            :options="options(key)"
            :placeholder="label"
            size="small"
            clearable
            filterable
          />
        </div>

        <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>

        <div class="bill-stats">
          <div class="bill-stat is-main"><span>总费用</span><strong class="mono">{{ money(result.cost) }}</strong></div>
          <div class="bill-stat"><span>请求次数</span><strong class="mono">{{ result.requests }}</strong></div>
          <div class="bill-stat"><span>未知费用</span><strong class="mono">{{ result.unknown }}</strong></div>
          <div class="bill-stat"><span>未定价</span><strong class="mono">{{ result.unpriced }}</strong></div>
          <n-pagination
            class="bill-pager"
            size="small"
            :page="page"
            :page-size="LIMIT"
            :item-count="result.total"
            @update:page="setPage"
          />
        </div>

        <div class="bill-table">
          <n-data-table
            :columns="columns"
            :data="result.items"
            :loading="loading"
            :pagination="false"
            :scroll-x="scrollWidth"
            size="small"
            flex-height
          />
        </div>

        <n-modal :show="Boolean(detail)" preset="card" title="请求计费详情" style="width:min(680px,94vw)"
          @update:show="value => { if (!value) detail = null; }">
          <dl v-if="detail" class="kv-list">
            <dt>时间</dt><dd class="mono">{{ dateTime(detail) }}</dd>
            <dt>归属</dt><dd>{{ scope(detail) }}</dd>
            <dt>模型</dt><dd class="mono">{{ detail.provider }} · {{ detail.model }}</dd>
            <dt>API Key</dt><dd class="mono">{{ detail.key_label || '—' }}</dd>
            <dt>用途</dt><dd>{{ labels[detail.purpose] || detail.purpose }}（第 {{ detail.attempt }} 次尝试）</dd>
            <dt>费用</dt><dd class="mono">{{ money(detail.cost) }} · {{ labels[detail.billing_status] || detail.billing_status }}</dd>
            <dt>单价快照</dt><dd class="mono">{{ displayPrice(detail) }}<template v-if="detail.pricing?.period"> · {{ detail.pricing.period }}</template><template v-if="detail.pricing?.source"> · {{ detail.pricing.source }}</template></dd>
            <dt>计费数量</dt><dd class="mono">{{ detail.quantity ?? '—' }} · {{ detail.latency_ms }} ms</dd>
            <dt>用量</dt><dd><pre class="code-block" style="max-height: 180px">{{ JSON.stringify(detail.usage, null, 2) }}</pre></dd>
          </dl>
        </n-modal>
      </div>
    `,
  };
  S.views = S.views || {};
  S.views.billing = StBillingView;
})();
