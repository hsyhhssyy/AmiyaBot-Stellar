/* ==========================================================================
   运行日志：本次进程的内存日志环（默认）与 logs/stellar.log 尾部。
   这一页是「刚才那一下到底报了什么」的现场，不是日志分析器：
   一行一条、按新到旧、级别着色，级别 / 阶段 / 会话 / 关键词就地筛。
   两处懒加载：列表先给一屏，滚到底再取更早的；单条正文与堆栈只给预览，
   展开时才按 id 取全文。轮询只在「人停在顶部」时刷新第一页，不打断往下读的人。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, reactive, computed, onMounted, onBeforeUnmount, watch } = Vue;
  const S = window.Stellar;
  const store = S.store;

  const LIMIT = 100;
  const POLL_MS = 3000;
  // 滚过这个距离就认为「人在读历史」，暂停跟随
  const FOLLOW_SLACK = 24;
  // 离底部这么近就取下一页
  const LOAD_AHEAD = 240;
  // 翻出来的旧条目上限：再多就该换「日志文件」来源了
  const LOAD_CAP = 1000;
  // 预览不满两行就没必要展开，省得每行都挂个按钮
  const CLAMP_CHARS = 180;

  const levelOptions = [
    { label: "全部级别", value: "" },
    { label: "info 以上", value: "info" },
    { label: "警告以上", value: "warn" },
    { label: "仅错误", value: "error" },
  ];
  const sourceOptions = [
    { label: "本次进程", value: "memory" },
    { label: "日志文件", value: "file" },
  ];
  const LEVEL_TYPE = { error: "error", warn: "warning", info: "info", debug: "default" };

  function copyText(text, label) {
    const body = String(text ?? "");
    const done = () => S.toast(`${label}已复制`, "success");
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
        S.toast("复制失败，请手动选中", "error");
      }
    }
  }

  const StLogsView = {
    name: "StLogsView",
    setup() {
      const entries = ref([]);
      const total = ref(0);
      const matched = ref(0);
      const capacity = ref(0);
      const file = ref("");
      const levelName = ref("");
      const stages = ref([]);
      const unavailable = ref("");
      const loading = ref(false);
      const loadingMore = ref(false);
      const error = ref("");
      const paused = ref(false);
      const following = ref(true);
      const filters = reactive({ level: "", stage: "", session: "", q: "" });
      const source = ref("memory");
      // 展开后的全文与堆栈按 id 缓存；正在取的那几条单独记
      const full = reactive({});
      const loadingFull = reactive({});
      const expanded = reactive({});
      let timer = 0;
      let debounce = 0;
      let scrollTimer = 0;

      const stageOptions = computed(() => [{ label: "全部阶段", value: "" }].concat(
        stages.value.map((name) => ({ label: name, value: name })),
      ));
      const hasMore = computed(() => entries.value.length < matched.value);

      const summary = computed(() => {
        if (source.value === "file") return file.value || "没有可读的日志文件";
        return capacity.value ? `内存 ${total.value}/${capacity.value} 条 · 级别 ${levelName.value || "—"}` : `内存 ${total.value} 条`;
      });

      function query(offset) {
        const params = new URLSearchParams();
        params.set("source", source.value);
        params.set("limit", String(LIMIT));
        params.set("offset", String(offset));
        if (filters.level) params.set("level", filters.level);
        if (filters.stage) params.set("stage", filters.stage);
        if (filters.session.trim()) params.set("session", filters.session.trim());
        if (filters.q.trim()) params.set("q", filters.q.trim());
        return params.toString();
      }

      function adopt(data) {
        unavailable.value = data.available === false ? data.reason || "这个来源不可用" : "";
        total.value = data.total || 0;
        matched.value = data.matched || 0;
        capacity.value = data.capacity || 0;
        file.value = data.file || "";
        levelName.value = data.level_name || "";
        stages.value = data.stages || [];
        error.value = "";
      }

      async function fetchPage(offset) {
        const { data } = await S.request(`/api/logs?${query(offset)}`);
        if (!data.ok) throw new Error(data.message || "读取日志失败");
        return data;
      }

      async function load() {
        if (loading.value) return;
        loading.value = true;
        try {
          const data = await fetchPage(0);
          adopt(data);
          entries.value = data.entries || [];
        } catch (err) {
          error.value = String(err && err.message ? err.message : err);
        } finally {
          loading.value = false;
        }
      }

      async function loadMore() {
        if (loading.value || loadingMore.value || !hasMore.value) return;
        loadingMore.value = true;
        try {
          const data = await fetchPage(entries.value.length);
          adopt(data);
          const known = new Set(entries.value.map((item) => item.id));
          entries.value = entries.value
            .concat((data.entries || []).filter((item) => !known.has(item.id)))
            .slice(0, LOAD_CAP);
        } catch (err) {
          error.value = String(err && err.message ? err.message : err);
        } finally {
          loadingMore.value = false;
        }
      }

      async function poll() {
        if (loading.value) return;
        try {
          const data = await fetchPage(0);
          const fresh = data.entries || [];
          const ids = new Set(fresh.map((item) => item.id));
          const older = entries.value.filter((item) => !ids.has(item.id));
          adopt(data);
          entries.value = fresh.concat(older).slice(0, LOAD_CAP);
        } catch (err) {
          error.value = String(err && err.message ? err.message : err);
        }
      }

      function tick() {
        if (paused.value || document.hidden || !following.value) return;
        poll();
      }

      function onScroll(event) {
        const target = event.target;
        window.clearTimeout(scrollTimer);
        scrollTimer = window.setTimeout(() => {
          following.value = (target.scrollTop || 0) <= FOLLOW_SLACK;
          if (target.scrollHeight - target.scrollTop - target.clientHeight <= LOAD_AHEAD) loadMore();
        }, 60);
      }

      function entryKey(entry) {
        return entry.id || `${entry.ts}-${entry.logger}-${entry.stage}`;
      }

      function isOpen(entry) {
        return Boolean(expanded[entryKey(entry)]);
      }

      function needsMore(entry) {
        return Boolean(entry.clipped || entry.exc_chars);
      }

      function needsClamp(entry) {
        if (isOpen(entry)) return false;
        return Boolean(entry.clipped || entry.exc_chars || (entry.chars || 0) > CLAMP_CHARS);
      }

      function msgOf(entry) {
        const loaded = full[entryKey(entry)];
        return loaded && loaded.msg ? loaded.msg : entry.msg;
      }

      function excOf(entry) {
        const loaded = full[entryKey(entry)];
        return loaded && loaded.exc ? loaded.exc : "";
      }

      function fullError(entry) {
        const loaded = full[entryKey(entry)];
        return loaded && loaded.error ? loaded.error : "";
      }

      async function ensureFull(entry) {
        const key = entryKey(entry);
        if (full[key] || loadingFull[key]) return;
        loadingFull[key] = true;
        try {
          const { data } = await S.request(
            `/api/logs/entry?source=${source.value}&id=${encodeURIComponent(entry.id || "")}`,
          );
          if (data.ok && data.entry) {
            full[key] = { msg: data.entry.msg, exc: data.entry.exc || "" };
          } else {
            // 取不到就退到预览：展开还能看到已有那段，不给一屏空白
            full[key] = { msg: entry.msg, exc: "", error: data.message || "读取全文失败" };
          }
        } catch (err) {
          full[key] = { msg: entry.msg, exc: "", error: String(err) };
        } finally {
          loadingFull[key] = false;
        }
      }

      function toggle(entry) {
        const key = entryKey(entry);
        expanded[key] = !expanded[key];
        if (expanded[key]) ensureFull(entry);
      }

      function levelType(level) {
        return LEVEL_TYPE[level] || "default";
      }

      function copyAll() {
        const text = entries.value
          .map((entry) => `${S.fmtClock(entry.ts)} ${entry.level.toUpperCase()} ${entry.logger} session=${entry.session} stage=${entry.stage} ${msgOf(entry)}${excOf(entry) ? `\n${excOf(entry)}` : ""}`)
          .join("\n");
        copyText(text, `${entries.value.length} 条日志`);
      }

      async function copyOne(entry) {
        if (needsMore(entry) && !full[entryKey(entry)]) await ensureFull(entry);
        copyText(
          `${S.fmtClock(entry.ts)} ${entry.logger} session=${entry.session} stage=${entry.stage} ${msgOf(entry)}${excOf(entry) ? `\n${excOf(entry)}` : ""}`,
          "这条日志",
        );
      }

      watch(source, () => {
        for (const key of Object.keys(expanded)) delete expanded[key];
        for (const key of Object.keys(full)) delete full[key];
        load();
      });
      watch(
        () => [filters.level, filters.stage],
        () => load(),
      );
      watch(
        () => [filters.session, filters.q],
        () => {
          window.clearTimeout(debounce);
          debounce = window.setTimeout(() => load(), 280);
        },
      );

      onMounted(() => {
        load();
        timer = window.setInterval(tick, POLL_MS);
      });
      onBeforeUnmount(() => {
        window.clearInterval(timer);
        window.clearTimeout(debounce);
        window.clearTimeout(scrollTimer);
      });

      return {
        entries, total, matched, capacity, file, levelName, stages, unavailable, loading, loadingMore,
        error, paused, following, filters, source, stageOptions, levelOptions, sourceOptions, summary, hasMore,
        load, loadMore, onScroll, toggle, isOpen, needsMore, needsClamp, msgOf, excOf, fullError, loadingFull,
        levelType, copyAll, copyOne,
        S, store,
      };
    },
    template: `
      <div class="view">
        <div class="page-head">
          <div>
            <p>{{ summary }} · 显示 {{ entries.length }}<template v-if="matched > entries.length">/{{ matched }}</template> 条</p>
          </div>
          <div class="page-head-actions">
            <n-button quaternary size="small" @click="paused = !paused">
              {{ paused ? '继续跟随' : '暂停跟随' }}
            </n-button>
            <n-button quaternary size="small" @click="copyAll">复制全部</n-button>
            <n-button quaternary size="small" :loading="loading" @click="load">刷新</n-button>
          </div>
        </div>

        <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>
        <n-alert v-else-if="unavailable" type="info" :bordered="false">{{ unavailable }}</n-alert>

        <div class="row row-wrap log-toolbar">
          <n-radio-group v-model:value="source" size="small">
            <n-radio-button v-for="item in sourceOptions" :key="item.value" :value="item.value">
              {{ item.label }}
            </n-radio-button>
          </n-radio-group>
          <n-select v-model:value="filters.level" :options="levelOptions" size="small" style="width: 128px" />
          <n-select v-model:value="filters.stage" :options="stageOptions" size="small" style="width: 128px" />
          <n-input v-model:value="filters.session" size="small" clearable placeholder="会话或 logger" style="width: 180px" />
          <n-input v-model:value="filters.q" size="small" clearable placeholder="搜内容、阶段" style="flex: 1; min-width: 150px" />
          <span v-if="!following" class="muted" style="font-size: 11.5px">已暂停跟随（滚回顶部继续）</span>
        </div>

        <div class="log-scroll" @scroll="onScroll">
          <div v-if="!entries.length" class="empty-line">
            <template v-if="source === 'file'">这个文件还没有内容。启动一次之后就有。</template>
            <template v-else>还没有日志。机器人跑起来之后这里会一行行出现。</template>
          </div>
          <template v-else>
            <div
              v-for="entry in entries"
              :key="entry.id"
              class="log-row"
              :class="'lv-' + entry.level"
            >
              <span class="log-time mono">{{ S.fmtClock(entry.ts) }}</span>
              <n-tag class="log-level" size="tiny" :bordered="false" :type="levelType(entry.level)">
                {{ entry.level }}
              </n-tag>
              <span class="log-stage mono" :title="entry.stage">{{ entry.stage === '-' ? '' : entry.stage }}</span>
              <span class="log-logger mono" :title="entry.logger">{{ entry.logger }}</span>
              <span class="log-session mono" :title="entry.session">{{ entry.session === '-' ? '' : entry.session }}</span>
              <span class="log-msg" :class="{ 'is-open': isOpen(entry) }">
                <span class="log-text" :class="{ 'is-clamped': needsClamp(entry) }">{{ msgOf(entry) }}</span>
                <template v-if="isOpen(entry)">
                  <div v-if="loadingFull[entry.id]" class="muted log-note">读取全文…</div>
                  <pre v-if="excOf(entry)" class="code-block log-exc">{{ excOf(entry) }}</pre>
                  <div v-if="fullError(entry)" class="log-note" style="color: var(--danger)">{{ fullError(entry) }}</div>
                </template>
                <button v-if="needsMore(entry)" type="button" class="link log-more" @click="toggle(entry)">
                  {{ isOpen(entry) ? '收起' : '展开全文（' + entry.chars + ' 字）' }}
                </button>
              </span>
              <n-button class="log-copy" quaternary size="tiny" @click="copyOne(entry)">复制</n-button>
            </div>

            <div class="log-foot">
              <n-button v-if="hasMore" block quaternary size="small" :loading="loadingMore" @click="loadMore">
                加载更早的日志（{{ entries.length }}/{{ matched }}）
              </n-button>
              <span v-else class="muted" style="font-size: 11.5px">已到最早一条 · 共 {{ matched }} 条</span>
            </div>
          </template>
        </div>
      </div>
    `,
  };

  S.views = S.views || {};
  S.views.logs = StLogsView;
})();
