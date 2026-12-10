/* 表情包管理，搜索与分页在本地完成。 */
(() => {
  "use strict";

  const { ref, reactive, computed, watch, onMounted, onBeforeUnmount } = Vue;
  const S = window.Stellar;
  const STATUS = {
    pending: { label: "未学习", type: "default" },
    learning: { label: "学习中", type: "info" },
    ready: { label: "可用", type: "success" },
    failed: { label: "失败", type: "error" },
    blocked: { label: "已拉黑", type: "warning" },
  };

  S.views = S.views || {};
  S.views.stickers = {
    name: "StStickersView",
    setup() {
      const items = ref([]);
      const stats = ref({});
      const available = ref(true);
      const reason = ref("");
      const loading = ref(false);
      const busy = ref(false);
      const error = ref("");
      const query = ref("");
      const status = ref("");
      const page = ref(1);
      const input = ref(null);
      const result = ref(null);
      const editing = reactive({ open: false, id: "", meaning: "", emotions: [], scenes: [], tone: "", text_in_image: "", pinned: false });
      let timer = 0;
      let disposed = false;
      let generation = 0;

      async function loadStats() {
        const { data } = await S.request("/api/stickers/stats");
        if (disposed) return;
        if (!data.ok) throw new Error(data.message || "读取失败");
        available.value = data.available;
        reason.value = data.reason || "";
        stats.value = data;
      }

      async function load() {
        const current = ++generation;
        loading.value = true;
        try {
          await loadStats();
          if (!available.value || disposed) return;
          const collected = [];
          let total = 0;
          do {
            const { data } = await S.request(`/api/stickers?offset=${collected.length}&limit=200`);
            if (disposed || current !== generation) return;
            if (!data.ok) throw new Error(data.message || "读取失败");
            const batch = data.items || [];
            total = data.total || 0;
            collected.push(...batch);
            if (!batch.length) break;
          } while (collected.length < total);
          items.value = collected;
          error.value = "";
        } catch (err) {
          if (!disposed && current === generation) error.value = String(err);
        } finally {
          if (!disposed && current === generation) loading.value = false;
        }
      }

      const filters = computed(() => {
        const counts = stats.value.counts || {};
        return [
          { key: "", label: `全部 · ${items.value.length}` },
          { key: "pending", label: `未学习 · ${(counts.pending || 0) + (counts.learning || 0)}` },
          ...["ready", "failed", "blocked"].map((key) => ({ key, label: `${STATUS[key].label} · ${counts[key] || 0}` })),
        ];
      });
      const filtered = computed(() => {
        const needle = query.value.trim().toLowerCase();
        return items.value.filter((item) => {
          if (status.value === "pending" && !["pending", "learning"].includes(item.status)) return false;
          if (status.value && status.value !== "pending" && item.status !== status.value) return false;
          const text = [item.id, item.meaning, item.text_in_image, item.tone, ...(item.emotions || []), ...(item.scenes || [])].join(" ").toLowerCase();
          return !needle || text.includes(needle);
        });
      });
      const visible = computed(() => filtered.value.slice((page.value - 1) * 24, page.value * 24));
      const vocabularies = computed(() => stats.value.vocabularies || {});
      const options = (key) => (vocabularies.value[key] || []).map((value) => ({ value, label: value }));
      const imageUrl = (id) => `/api/stickers/file/${encodeURIComponent(id)}?token=${encodeURIComponent(S.store.token)}`;
      const statusMeta = (value) => STATUS[value] || { label: value, type: "default" };

      watch([query, status], () => { page.value = 1; });
      watch(() => filtered.value.length, (length) => { page.value = Math.min(page.value, Math.max(1, Math.ceil(length / 24))); });

      async function action(name, payload) {
        if (busy.value) return false;
        busy.value = true;
        try {
          const { data } = await S.request(`/api/stickers/${name}`, { method: "POST", body: JSON.stringify(payload) });
          if (!data.ok) {
            S.toast("操作失败", "error", data.message || "");
            return false;
          }
          if (name === "relearn-all") S.toast(`已排队 ${data.queued || 0} 张`, "success");
          await load();
          return true;
        } catch (err) {
          S.toast("操作失败", "error", String(err));
          return false;
        } finally {
          busy.value = false;
        }
      }

      function edit(item) {
        Object.assign(editing, {
          open: true, id: item.id, meaning: item.meaning || "", emotions: [...(item.emotions || [])],
          scenes: [...(item.scenes || [])], tone: item.tone || "", text_in_image: item.text_in_image || "", pinned: Boolean(item.pinned),
        });
      }

      async function save() {
        const { open, ...payload } = editing;
        if (await action("update", payload)) editing.open = false;
      }

      async function upload(event) {
        const files = Array.from(event.target.files || []);
        event.target.value = "";
        if (!files.length || busy.value) return;
        if (files.length > 50) return S.toast("一次最多 50 个文件", "error");
        if (files.some((file) => file.size > 2 * 1024 * 1024)) return S.toast("单文件最大 2MB", "error");
        if (files.reduce((sum, file) => sum + file.size, 0) > 64 * 1024 * 1024) return S.toast("请求体最大 64MB", "error");
        const body = new FormData();
        for (const file of files) body.append("files", file);
        busy.value = true;
        result.value = null;
        try {
          const { data } = await S.request("/api/stickers/import", { method: "POST", body });
          if (!data.ok) return S.toast("导入失败", "error", data.message || "");
          result.value = data;
          await load();
        } catch (err) {
          S.toast("导入失败", "error", String(err));
        } finally {
          busy.value = false;
        }
      }

      async function exportLibrary() {
        busy.value = true;
        try {
          const response = await fetch("/api/stickers/export", { headers: { "X-Stellar-Token": S.store.token }, cache: "no-store" });
          if (response.status === 401) S.auth.required = true;
          if (!response.ok) throw new Error((await response.json()).message || "读取失败");
          const url = URL.createObjectURL(await response.blob());
          const anchor = document.createElement("a");
          anchor.href = url;
          anchor.download = "stickers.zip";
          anchor.click();
          window.setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (err) {
          S.toast("读取失败", "error", String(err));
        } finally {
          busy.value = false;
        }
      }

      onMounted(() => {
        load();
        timer = window.setInterval(async () => {
          try { await loadStats(); } catch (err) { if (!disposed) error.value = String(err); }
        }, 5000);
      });
      onBeforeUnmount(() => { disposed = true; generation += 1; window.clearInterval(timer); });

      return {
        S, items, stats, available, reason, loading, busy, error, query, status, page, input, result, editing,
        filters, filtered, visible, options, imageUrl, statusMeta, load, action, edit, save, upload, exportLibrary,
      };
    },
    template: `
      <div class="view">
        <div class="page-head">
          <div class="sticker-stats">
            <span class="sticker-stat-pill">队列 <strong class="num">{{ stats.queue_size || 0 }}</strong></span>
            <span class="sticker-stat-pill">今日学习 <strong class="num">{{ stats.learned_today || 0 }}</strong></span>
            <span class="sticker-stat-pill">连续失败 <strong class="num">{{ stats.consecutive_failures || 0 }}</strong></span>
          </div>
          <div class="page-head-actions">
            <n-button quaternary size="small" :loading="loading" @click="load">立即刷新</n-button>
            <template v-if="available">
              <input ref="input" type="file" multiple accept="image/gif,image/png,image/webp,image/jpeg" hidden @change="upload" />
              <n-button type="primary" size="small" :loading="busy" @click="input.click()">批量导入</n-button>
              <n-button size="small" :disabled="busy" @click="exportLibrary">整库导出</n-button>
              <n-popconfirm :disabled="busy" @positive-click="action('relearn-all', { confirm: true })">
                <template #trigger><n-button size="small" :disabled="busy">全部重学</n-button></template>
                用当前模型重新学习库里全部表情？逐张调用，耗时取决于每小时学习上限。
              </n-popconfirm>
              <n-popconfirm :disabled="busy" @positive-click="action('clear', { confirm: true })">
                <template #trigger><n-button size="small" type="error" quaternary :disabled="busy">清空</n-button></template>
                清空表情库？不可撤销。
              </n-popconfirm>
            </template>
          </div>
        </div>
        <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>
        <n-alert v-if="!available" type="info" :bordered="false">{{ reason }}</n-alert>
        <n-alert v-if="stats.pause_reason" type="error" :bordered="false">学习已暂停：{{ stats.pause_reason }}</n-alert>
        <n-alert v-if="stats.last_error" type="warning" :bordered="false">上次错误 · {{ stats.last_error }}</n-alert>
        <n-alert v-if="result" type="success" :bordered="false" closable @close="result = null">
          新增 {{ result.added }} · 重复 {{ result.duplicate }} · 拉黑 {{ result.blocked }} · 无效 {{ result.invalid }} · 已满 {{ result.full }}
        </n-alert>
        <div v-if="available" class="sticker-layout">
          <aside class="sticker-filters"><n-menu :value="status" :options="filters" :indent="12" @update:value="status = $event" /></aside>
          <div class="stack sticker-content">
            <n-input v-model:value="query" placeholder="搜索" clearable />
            <n-spin :show="loading" class="sticker-spin">
              <div class="sticker-scroll">
                <div v-if="visible.length" class="sticker-grid">
                  <article v-for="item in visible" :key="item.id" class="sticker-card">
                    <img class="sticker-image" :src="imageUrl(item.id)" :alt="item.meaning || item.id" loading="lazy" referrerpolicy="no-referrer" />
                    <div class="sticker-card-body">
                      <div class="row-between">
                        <n-tag size="small" :type="statusMeta(item.status).type" :bordered="false">{{ statusMeta(item.status).label }}</n-tag>
                        <n-button size="tiny" quaternary :type="item.pinned ? 'primary' : 'default'" :disabled="busy" @click="action('update', { id: item.id, pinned: !item.pinned })">置顶</n-button>
                      </div>
                      <strong class="sticker-meaning">{{ item.meaning || '—' }}</strong>
                      <div class="sticker-tags"><n-tag v-for="tag in [...(item.emotions || []), ...(item.scenes || [])]" :key="tag" size="small" :bordered="false">{{ tag }}</n-tag></div>
                      <div class="muted sticker-counts">使用 {{ S.fmtNumber(item.seen || 0) }} · 被选 {{ S.fmtNumber(item.offered || 0) }} · 发送 {{ S.fmtNumber(item.sent || 0) }}</div>
                      <div v-if="item.error || item.unsafe_reason" class="sticker-error">{{ item.error || item.unsafe_reason }}</div>
                      <div class="sticker-actions">
                        <n-button size="tiny" :disabled="busy" @click="edit(item)">改标签</n-button>
                        <n-button size="tiny" quaternary :disabled="busy || item.status === 'blocked'" @click="action('relearn', { id: item.id })">重新学习</n-button>
                        <n-button size="tiny" quaternary :disabled="busy" @click="action(item.status === 'blocked' ? 'unblock' : 'block', { id: item.id })">{{ item.status === 'blocked' ? '解除' : '拉黑' }}</n-button>
                        <n-popconfirm @positive-click="action('delete', { id: item.id })">
                          <template #trigger><n-button size="tiny" quaternary type="error" :disabled="busy">删除</n-button></template>
                          删除表情？不可撤销。
                        </n-popconfirm>
                      </div>
                    </div>
                  </article>
                </div>
                <div v-else class="empty-line">暂无数据</div>
              </div>
            </n-spin>
            <div class="row-between">
              <span class="muted">{{ filtered.length }} / {{ items.length }}</span>
              <n-pagination v-model:page="page" :item-count="filtered.length" :page-size="24" :page-slot="S.store.narrow ? 3 : 7" />
            </div>
          </div>
        </div>
        <n-modal v-model:show="editing.open" preset="card" title="改标签" style="width: min(560px, calc(100vw - 32px))" :mask-closable="!busy">
          <n-form label-placement="top">
            <n-form-item label="含义"><n-input v-model:value="editing.meaning" :maxlength="20" /></n-form-item>
            <n-form-item label="情绪"><n-select v-model:value="editing.emotions" multiple :max="3" :options="options('emotions')" /></n-form-item>
            <n-form-item label="场景"><n-select v-model:value="editing.scenes" multiple :max="3" :options="options('scenes')" /></n-form-item>
            <n-form-item label="语气"><n-select v-model:value="editing.tone" clearable :options="options('tones')" @update:value="editing.tone = $event || ''" /></n-form-item>
            <n-form-item label="图上的字"><n-input v-model:value="editing.text_in_image" :maxlength="40" /></n-form-item>
            <n-form-item label="置顶"><n-switch v-model:value="editing.pinned" /></n-form-item>
          </n-form>
          <template #footer><div class="row" style="justify-content: flex-end"><n-button :disabled="busy" @click="editing.open = false">取消</n-button><n-button type="primary" :loading="busy" @click="save">保存</n-button></div></template>
        </n-modal>
      </div>
    `,
  };
})();
