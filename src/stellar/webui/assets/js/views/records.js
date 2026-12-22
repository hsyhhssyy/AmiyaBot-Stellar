/* ==========================================================================
   回复记录：紧凑表格 + 行点击抽屉详情。
   这一页是**排障台**，不是汇报页：默认答案不是「它说了什么」，而是
   「第几步、拿到了什么、为什么走了这一支」。详情区是一个独立组件
   （`record_detail.js`），「群聊管理 → 聊天记录」的抽屉复用的就是它。
   列表分页，5 秒轮询当前页；抽屉打开时不轮询——正在读的那一条不该自己跳走。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, reactive, computed, onMounted, onBeforeUnmount, watch, h } = Vue;
  const S = window.Stellar;
  const store = S.store;

  const LIMIT = 60;
  const StRecordsView = {
    name: "StRecordsView",
    setup() {
      const list = ref([]);
      const total = ref(0);
      const enabled = ref(true);
      const capacity = ref(0);
      const file = ref("");
      const loading = ref(false);
      const error = ref("");
      const accounts = ref([]);
      const page = ref(1);
      const selectedId = ref("");
      const drawerOpen = ref(false);
      const detail = ref(null);
      const detailLoading = ref(false);
      const filters = reactive({ status: "", mode: "", channel: "", account: "", q: "" });
      let timer = 0;
      let debounce = 0;

      const statusOptions = [
        { label: "全部状态", value: "" },
        { label: "已回复", value: "ok" },
        { label: "降级", value: "degraded" },
        { label: "未发言", value: "skipped" },
        { label: "出错", value: "error" },
      ];
      const modeOptions = [
        { label: "全部模式", value: "" },
        { label: "问答", value: "answer" },
        { label: "主动接话", value: "join" },
        { label: "命令", value: "command" },
        { label: "跳过", value: "skip" },
      ];
      const channelOptions = [
        { label: "全部渠道", value: "" },
        { label: "群聊", value: "group" },
        { label: "私聊", value: "direct" },
        { label: "频道", value: "channel" },
      ];
      const accountOptions = computed(() => [
        { label: "全部账号", value: "" },
        ...accounts.value.map((item) => ({
          value: item.id,
          label: item.name && item.name !== item.id ? `${item.name}（${item.id}）` : item.id,
        })),
      ]);
      const pageCount = computed(() => Math.max(1, Math.ceil(total.value / LIMIT)));
      const drawerTitle = computed(() => (detail.value?.id ? `回复记录 · ${detail.value.id}` : "回复记录"));

      function query(offset) {
        const params = new URLSearchParams();
        params.set("limit", String(LIMIT));
        params.set("offset", String(offset));
        if (filters.status) params.set("status", filters.status);
        if (filters.mode) params.set("mode", filters.mode);
        if (filters.channel) params.set("channel", filters.channel);
        if (filters.account) params.set("account", filters.account);
        if (filters.q.trim()) params.set("q", filters.q.trim());
        return params.toString();
      }

      async function loadList(silent = false) {
        if (loading.value) return;
        if (!silent) loading.value = true;
        try {
          const offset = (page.value - 1) * LIMIT;
          const { data } = await S.request(`/api/records?${query(offset)}`);
          if (!data.ok) {
            error.value = data.message || "读取记录失败";
            return;
          }
          enabled.value = data.enabled !== false;
          capacity.value = data.capacity || 0;
          file.value = data.file || "";
          total.value = data.total || 0;
          list.value = data.records || [];
          if (Array.isArray(data.accounts)) accounts.value = data.accounts;
          error.value = "";
          S.needGroupNames(list.value.map((item) => item.channel_id).filter(Boolean));
          if (total.value > 0 && page.value > pageCount.value) {
            page.value = pageCount.value;
            if (!silent) loading.value = false;
            loadList(silent);
            return;
          }
        } catch (err) {
          error.value = String(err);
        } finally {
          if (!silent) loading.value = false;
        }
      }

      async function loadDetail(id) {
        if (!id) return;
        detailLoading.value = true;
        try {
          const { status, data } = await S.request(`/api/records/${encodeURIComponent(id)}`);
          if (selectedId.value !== id) return;
          if (status === 404) {
            S.toast("这条记录不在了", "warning", data.message || "");
            detail.value = null;
            return;
          }
          if (!data.ok) {
            error.value = data.message || `HTTP ${status}`;
            return;
          }
          detail.value = data.record || null;
        } catch (err) {
          if (selectedId.value === id) error.value = String(err);
        } finally {
          if (selectedId.value === id) detailLoading.value = false;
        }
      }

      function openRow(row) {
        const id = row && row.id;
        if (!id) return;
        selectedId.value = id;
        detail.value = null;
        drawerOpen.value = true;
        loadDetail(id);
      }

      function closeDrawer() {
        detail.value = null;
        detailLoading.value = false;
        selectedId.value = "";
      }

      function onDrawerShow(show) {
        if (!show) closeDrawer();
      }

      function refresh() {
        loadList();
        if (selectedId.value) loadDetail(selectedId.value);
      }

      async function clearAll() {
        const { data } = await S.request("/api/records/clear", { method: "POST", body: "{}" });
        if (!data.ok) return S.toast("清空失败", "error", data.message);
        drawerOpen.value = false;
        closeDrawer();
        page.value = 1;
        S.toast("已清空内存里的记录", "success", `移除 ${data.removed || 0} 条`);
        await loadList();
      }

      function setPage(next) {
        if (!next || next === page.value) return;
        page.value = next;
        loadList();
      }

      function tag(label, kind) {
        const cls = kind || "default";
        return h("span", { class: `rec-tag is-${cls}` }, label);
      }

      function channelText(row) {
        const meta = S.channelMeta(row.channel);
        const where = row.channel_id ? S.groupLabel(row.channel_id) : "";
        return where ? `${meta.label} · ${where}` : meta.label;
      }

      function userText(row) {
        const user = row.user || {};
        return user.name || user.id || "—";
      }

      function traceText(row) {
        const parts = [];
        if (row.trace) parts.push(`${row.trace} 事件`);
        if (row.warnings) parts.push(`${row.warnings} 警告`);
        if (row.error) parts.push(row.error);
        return parts.join(" · ") || "—";
      }

      const columns = computed(() => [
        {
          title: "时间",
          key: "ts",
          width: 148,
          render: (row) => S.fmtClock(row.ts),
        },
        {
          title: "账号",
          key: "account",
          width: 104,
          ellipsis: { tooltip: true },
          render: (row) => row.account_name || row.account_id || "—",
        },
        {
          title: "状态",
          key: "status",
          width: 78,
          render: (row) => {
            const meta = S.statusMeta(row.status);
            return tag(meta.label, meta.type);
          },
        },
        {
          title: "模式",
          key: "mode",
          width: 78,
          render: (row) => {
            const meta = S.modeMeta(row.mode);
            return tag(meta.label, meta.type);
          },
        },
        {
          title: "渠道 / 群",
          key: "channel",
          width: 150,
          ellipsis: { tooltip: true },
          render: (row) => channelText(row),
        },
        {
          title: "用户",
          key: "user",
          width: 104,
          ellipsis: { tooltip: true },
          render: (row) => userText(row),
        },
        {
          title: "内容",
          key: "text",
          minWidth: 220,
          ellipsis: { tooltip: true },
          render: (row) => row.text || "（无内容）",
        },
        {
          title: "回复",
          key: "reply",
          minWidth: 220,
          ellipsis: { tooltip: true },
          render: (row) => row.reply || "—",
        },
        {
          title: "耗时",
          key: "ms",
          width: 76,
          render: (row) => S.fmtMs(row.ms),
        },
        {
          title: "事件",
          key: "trace",
          width: 128,
          ellipsis: { tooltip: true },
          render: (row) => traceText(row),
        },
      ]);

      function rowProps(row) {
        return {
          style: "cursor: pointer;",
          onClick: () => openRow(row),
        };
      }

      watch(
        () => [filters.status, filters.mode, filters.channel, filters.account],
        () => {
          page.value = 1;
          loadList();
        },
      );
      watch(
        () => filters.q,
        () => {
          window.clearTimeout(debounce);
          debounce = window.setTimeout(() => {
            page.value = 1;
            loadList();
          }, 280);
        },
      );

      onMounted(async () => {
        await loadList();
        if (store.recordsFocus) {
          const target = store.recordsFocus;
          store.recordsFocus = "";
          openRow({ id: target });
        }
        timer = window.setInterval(() => {
          if (!document.hidden && !drawerOpen.value) loadList(true);
        }, 5000);
      });
      onBeforeUnmount(() => {
        window.clearInterval(timer);
        window.clearTimeout(debounce);
      });

      return {
        list, total, enabled, capacity, file, loading, error, page, pageCount,
        accounts, accountOptions, filters, statusOptions, modeOptions, channelOptions,
        columns, rowProps, loadList, refresh, clearAll, setPage,
        drawerOpen, drawerTitle, detail, detailLoading, openRow, closeDrawer, onDrawerShow,
        S, store,
      };
    },
    template: `
      <div class="view">
        <div class="page-head">
          <div>
            <p style="margin: 0">
              <template v-if="enabled">内存 {{ total }}/{{ capacity }} 条 · {{ file || '仅内存' }}</template>
              <template v-else>记录已关闭（webui.record_capacity = 0）</template>
            </p>
          </div>
          <div class="page-head-actions">
            <n-popconfirm @positive-click="clearAll">
              <template #trigger><n-button quaternary size="small" type="error">清空记录</n-button></template>
              清空内存里的记录？归档文件不会删。
            </n-popconfirm>
            <n-button quaternary size="small" :loading="loading" @click="refresh">刷新</n-button>
          </div>
        </div>

        <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>

        <div class="rec-toolbar">
          <n-input v-model:value="filters.q" size="small" clearable placeholder="搜内容、用户、会话" style="min-width: 180px; flex: 1; max-width: 260px" />
          <n-select v-model:value="filters.status" :options="statusOptions" size="small" style="width: 112px" />
          <n-select v-model:value="filters.mode" :options="modeOptions" size="small" style="width: 112px" />
          <n-select v-model:value="filters.channel" :options="channelOptions" size="small" style="width: 112px" />
          <n-select v-model:value="filters.account" :options="accountOptions" size="small" style="width: 148px" />
          <span class="spacer"></span>
          <span class="muted" style="font-size: 11.5px">第 {{ page }} / {{ pageCount }} 页 · 共 {{ total }} 条</span>
        </div>

        <div class="rec-table">
          <n-data-table
            :columns="columns"
            :data="list"
            :loading="loading"
            :row-props="rowProps"
            :pagination="false"
            :bordered="false"
            :single-line="true"
            size="small"
            flex-height
          />
        </div>

        <div class="rec-foot">
          <n-pagination
            v-if="total > 0"
            size="small"
            :page="page"
            :page-size="LIMIT"
            :item-count="total"
            @update:page="setPage"
          />
          <span class="muted" style="font-size: 11.5px">点一行打开完整链路详情</span>
        </div>

        <n-drawer v-model:show="drawerOpen" placement="right" width="min(960px, 95vw)" @update:show="onDrawerShow">
          <n-drawer-content :title="drawerTitle" closable>
            <n-spin v-if="detailLoading" size="large" style="display: block; margin: 60px auto; width: 40px" />
            <st-record-detail v-else-if="detail" :record="detail" />
            <div v-else class="empty-line">这条回复记录不在了（可能已被挤掉或清空）。</div>
          </n-drawer-content>
        </n-drawer>
      </div>
    `,
  };

  S.views = S.views || {};
  S.views.records = StRecordsView;
})();
