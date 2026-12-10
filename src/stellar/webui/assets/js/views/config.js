/* ==========================================================================
   系统配置：左侧段导航 + 右侧当前段表单。
   每段各自成页，搜索命中时切到跨段结果。
   保存只提交 draft 里的路径，servers 仅在真的动过时随请求发出。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, computed, watch, nextTick, onMounted, onBeforeUnmount, h } = Vue;
  const S = window.Stellar;
  const { store } = S;

  const StServerField = {
    name: "StServerField",
    props: {
      field: { type: Object, required: true },
      server: { type: Object, required: true },
      index: { type: Number, required: true },
    },
    setup(props) {
      const path = computed(() => `mcp.servers[${props.index}].${props.field.key}`);
      const error = computed(() => store.errors.get(path.value) || "");
      const value = computed(() => props.server[props.field.key]);
      const set = (next) => setServerField(props.server, props.field.key, next);
      const mono = computed(() => (props.field.mono ? { fontFamily: "var(--mono)" } : {}));
      return { path, error, value, set, mono, store };
    },
    template: `
      <n-form-item
        :label="field.label"
        :validation-status="error ? 'error' : undefined"
        :validation-message="error || undefined"
        :show-feedback="Boolean(error)"
        :required="field.required"
      >
        <n-switch v-if="field.kind === 'bool'" :value="Boolean(value)" @update:value="set" />
        <n-input-number
          v-else-if="field.kind === 'int' || field.kind === 'float'"
          :value="typeof value === 'number' ? value : null"
          :min="field.min ?? undefined"
          :step="field.step || 1"
          :show-button="false"
          style="width: 100%"
          @update:value="(v) => { if (v !== null) set(v); }"
        />
        <n-input
          v-else
          :value="value === null || value === undefined ? '' : String(value)"
          :style="mono"
          spellcheck="false"
          autocomplete="off"
          @update:value="set"
        />
      </n-form-item>
    `,
  };

  function setServerField(server, key, value) {
    server[key] = value;
    server._dirty.add(key);
    store.serverDirty.add(server._key);
    store.serversTouched = true;
  }

  const StConfigView = {
    name: "StConfigView",
    components: { StServerField },
    setup() {
      const current = ref("secrets");
      const query = ref("");
      const searchBox = ref(null);
      const rawOpen = ref(false);
      const rawText = ref("");
      const voiceOpen = ref(false);
      const voiceName = ref("");
      const voiceFile = ref(null);
      const voiceBusy = ref(false);
      const issuesOpen = ref(false);

      const sections = computed(() => store.data?.sections || []);
      const section = computed(() => sections.value.find((item) => item.id === current.value) || sections.value[0]);

      // ---------------------------------------------------------- 导航

      function sectionErrors(id) {
        const target = sections.value.find((item) => item.id === id);
        if (!target) return 0;
        let count = target.fields.filter((field) => store.errors.has(`${id}.${field.key}`)).length;
        if (target.widget === "servers") {
          store.servers.forEach((server, index) => {
            for (const field of store.data.serverFields || []) {
              if (store.errors.has(`mcp.servers[${index}].${field.key}`)) count += 1;
            }
          });
        }
        return count;
      }

      function sectionDirty(id) {
        let count = 0;
        for (const path of store.draft.keys()) {
          if (path.startsWith(`${id}.`)) count += 1;
        }
        const target = sections.value.find((item) => item.id === id);
        if (target?.widget === "servers") count += store.serverDirty.size;
        return count;
      }

      const plainNavOptions = computed(() =>
        sections.value.map((item) => ({ value: item.id, label: item.title })),
      );

      const totalIssues = computed(() => (store.data?.issues || []).length);

      const navOptions = computed(() =>
        sections.value.map((item) => ({
          key: item.id,
          label: () => {
            const errors = sectionErrors(item.id);
            const dirty = sectionDirty(item.id);
            const total = item.widget === "servers" ? store.servers.length : item.fields.length;
            return h("div", { class: "nav-item" }, [
              h("span", { class: "nav-title" }, item.title),
              h("span", { class: "nav-meta" }, [
                errors ? h("i", { class: "dot dot-err", title: `${errors} 项待修正` }) : null,
                dirty ? h("span", { class: "nav-count", title: `${dirty} 项未保存` }, String(dirty)) : null,
                h("span", { class: "nav-total" }, String(total)),
              ]),
            ]);
          },
        })),
      );

      // ---------------------------------------------------------- 搜索

      const searchResults = computed(() => {
        const needle = query.value.trim().toLowerCase();
        if (!needle) return [];
        const out = [];
        for (const item of sections.value) {
          for (const field of item.fields) {
            const haystack = `${field.label} ${field.key} ${field.help || ""} ${item.id}.${field.key}`.toLowerCase();
            if (haystack.includes(needle)) out.push({ section: item, field });
          }
          if (item.widget === "servers") {
            for (const field of store.data?.serverFields || []) {
              const haystack = `${field.label} ${field.key} ${field.help || ""} mcp.servers.${field.key}`.toLowerCase();
              if (haystack.includes(needle)) out.push({ section: item, field, server: true });
            }
          }
        }
        return out;
      });

      function jumpTo(item) {
        current.value = item.section.id;
        query.value = "";
        nextTick(() => {
          const node = document.getElementById(`f-${item.section.id}-${item.field.key}`);
          if (node) node.scrollIntoView({ behavior: "smooth", block: "center" });
        });
      }

      // ---------------------------------------------------------- 字段

      const normalFields = computed(() => {
        const target = section.value;
        if (!target) return [];
        return target.fields.filter((field) => !field.advanced);
      });

      const advancedFields = computed(() => {
        const target = section.value;
        if (!target) return [];
        return target.fields.filter((field) => field.advanced);
      });

      const advancedOpen = computed(
        () => Boolean(query.value.trim()) || store.expanded.has(section.value?.id),
      );

      function toggleAdvanced() {
        const id = section.value?.id;
        if (!id || query.value.trim()) return;
        if (store.expanded.has(id)) store.expanded.delete(id);
        else store.expanded.add(id);
      }


      // ---------------------------------------------------------- 服务端

      function addServer() {
        const defaults = store.data?.serverDefaults || {};
        const server = {
          ...defaults,
          _origin: -1,
          _dirty: new Set(Object.keys(defaults)),
          _key: `new-${Math.random().toString(36).slice(2, 8)}`,
        };
        store.servers.push(server);
        store.serverDirty.add(server._key);
        store.serversTouched = true;
      }

      function removeServer(index) {
        const [server] = store.servers.splice(index, 1);
        if (server) store.serverDirty.delete(server._key);
        store.serversTouched = true;
      }

      function serverErrorCount(index) {
        return (store.data?.serverFields || []).filter((field) =>
          store.errors.has(`mcp.servers[${index}].${field.key}`),
        ).length;
      }

      // ---------------------------------------------------------- 音色

      async function loadVoices(force = false) {
        if (store.voices.loading) return;
        if (store.voices.loaded && !force) return;
        store.voices.loading = true;
        try {
          const { status, data } = await S.request("/api/tts/voices");
          if (status === 401) return;
          if (!data.ok) store.voices.error = data.message || `读取音色失败（HTTP ${status}）`;
          else {
            store.voices.preset = data.preset || [];
            store.voices.custom = data.custom || [];
            store.voices.error = "";
          }
        } catch (error) {
          store.voices.error = String(error);
        } finally {
          store.voices.loading = false;
          store.voices.loaded = true;
          if (store.voices.error) S.toast("读取音色失败", "error", store.voices.error);
        }
      }

      function openVoices() {
        voiceOpen.value = true;
        loadVoices(true);
      }

      function readFileBase64(file) {
        return new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || "").replace(/^data:[^,]*,/, ""));
          reader.onerror = () => reject(reader.error || new Error("读取文件失败"));
          reader.readAsDataURL(file);
        });
      }

      // 平台要求传参考音时长；在浏览器里读元数据，省得服务端解析音频
      function readAudioDuration(file) {
        return new Promise((resolve) => {
          const url = URL.createObjectURL(file);
          const audio = new Audio();
          audio.preload = "metadata";
          audio.onloadedmetadata = () => {
            const seconds = audio.duration;
            URL.revokeObjectURL(url);
            resolve(Number.isFinite(seconds) ? Math.round(seconds * 1000) : 0);
          };
          audio.onerror = () => {
            URL.revokeObjectURL(url);
            resolve(0);
          };
          audio.src = url;
        });
      }

      function onVoiceFile(options) {
        voiceFile.value = options.fileList?.[0]?.file || null;
      }

      async function createVoice() {
        if (voiceBusy.value) return;
        const name = voiceName.value.trim();
        const file = voiceFile.value;
        if (!name) return S.toast("先给音色起个名字", "error");
        if (!file) return S.toast("先选一段参考音", "error");
        voiceBusy.value = true;
        try {
          const duration = await readAudioDuration(file);
          if (!duration) return S.toast("读不出这段音频的时长", "error", "换 wav / mp3 再试");
          const audio = await readFileBase64(file);
          const { status, data } = await S.request("/api/tts/voices/create", {
            method: "POST",
            body: JSON.stringify({ name, filename: file.name, duration_ms: duration, audio }),
          });
          if (status === 401) return;
          if (!data.ok) return S.toast("音色没建成", "error", data.message || `HTTP ${status}`);
          S.setValue("tts.voice_source", "custom");
          S.setValue("tts.voice_id", data.id);
          voiceName.value = "";
          voiceFile.value = null;
          voiceOpen.value = false;
          S.toast("音色已创建", "success", "保存配置后生效");
          await loadVoices(true);
        } catch (error) {
          S.toast("音色没建成", "error", String(error));
        } finally {
          voiceBusy.value = false;
        }
      }

      async function deleteVoice(item) {
        try {
          const { status, data } = await S.request("/api/tts/voices/delete", {
            method: "POST",
            body: JSON.stringify({ id: item.id }),
          });
          if (status === 401) return;
          if (!data.ok) return S.toast("没删掉", "error", data.message || `HTTP ${status}`);
          S.toast("音色已删除", "success");
          await loadVoices(true);
        } catch (error) {
          S.toast("没删掉", "error", String(error));
        }
      }

      S.loadVoices = loadVoices;
      S.openVoices = openVoices;

      // ---------------------------------------------------------- 原文

      async function openRaw() {
        rawOpen.value = true;
        rawText.value = "读取中…";
        try {
          const { data } = await S.request("/api/raw");
          rawText.value = data.text || "（空）";
        } catch (error) {
          rawText.value = String(error);
        }
      }

      // ---------------------------------------------------------- 保存

      function saveToast(title, data) {
        const reload = data.reload || {};
        const backup = data.backup ? " · 备份在 config.yaml.bak" : "";
        const pendingIssues = (data.issues || []).length;
        if (pendingIssues) return S.toast(title, "warning", `还有 ${pendingIssues} 项配置待修正${backup}`);
        if (!reload.available) return S.toast(title, "success", `重启进程后生效${backup}`);
        if (!reload.ok) return S.toast(title, "warning", `${reload.message || "改动已写入文件，重启后生效"}${backup}`);
        const hot = (reload.hot || []).length;
        const pending = (reload.restart || []).reduce((all, item) => all.concat(item.fields || []), []);
        if (pending.length) {
          const shown = pending.slice(0, 3).join("、");
          const more = pending.length > 3 ? ` 等 ${pending.length} 项` : "";
          return S.toast(title, "warning", `${hot ? `${hot} 项已生效 · ` : ""}${shown}${more}需重启${backup}`);
        }
        S.toast(title, "success", hot ? `${hot} 项已即时生效${backup}` : `已写入${backup}`);
      }

      async function save(force = false) {
        if (store.saving) return;
        let values;
        try {
          values = S.collectValues();
        } catch (error) {
          return S.toast("无法保存", "error", error.message);
        }
        store.saving = true;
        try {
          const { status, data } = await S.request("/api/save", {
            method: "POST",
            body: JSON.stringify({ values, servers: S.collectServers(), force }),
          });
          if (status === 401) return;
          if (status === 422) {
            S.applyIssues(data.issues || []);
            store.confirm = {
              open: true,
              message: data.message || "校验没通过。",
              issues: data.issues || [],
              forced: true,
            };
            return;
          }
          if (!data.ok) {
            S.toast("保存失败", "error", data.message || `HTTP ${status}`);
            if (data.failed) for (const item of data.failed) store.errors.set(item.path, item.message);
            return;
          }
          if (!data.changed) {
            S.toast("没有需要写入的改动", "info");
            await S.bootstrap();
            return;
          }
          await S.bootstrap();
          saveToast("已写入 config.yaml", data);
        } catch (error) {
          S.toast("保存失败", "error", String(error));
        } finally {
          store.saving = false;
        }
      }

      async function discard() {
        await S.bootstrap();
        S.toast("已放弃未保存的改动", "info");
      }

      function forceSave() {
        store.confirm.open = false;
        save(true);
      }

      function locateIssue(issue) {
        store.confirm.open = false;
        const path = issue.path || "";
        const sectionId = path.split(".")[0];
        if (!sectionId) return;
        current.value = sectionId;
        nextTick(() => {
          const node = document.getElementById(`f-${path.replace(/\./g, "-").replace(/\[|]/g, "")}`);
          if (node) node.scrollIntoView({ behavior: "smooth", block: "center" });
        });
      }

      // ---------------------------------------------------------- 快捷键

      function onKeydown(event) {
        const meta = event.metaKey || event.ctrlKey;
        if (meta && event.key.toLowerCase() === "k") {
          event.preventDefault();
          searchBox.value?.focus?.();
        } else if (meta && event.key.toLowerCase() === "s") {
          event.preventDefault();
          if (S.dirtyCount.value && !store.saving) save();
        }
      }

      onMounted(() => {
        window.addEventListener("keydown", onKeydown);
        if (sections.value.length && !sections.value.some((item) => item.id === current.value)) {
          current.value = sections.value[0].id;
        }
      });
      onBeforeUnmount(() => window.removeEventListener("keydown", onKeydown));

      watch(sections, (list) => {
        if (list.length && !list.some((item) => item.id === current.value)) current.value = list[0].id;
      });

      const meta = computed(() => store.data?.meta || {});
      const fileNote = computed(() => {
        const value = meta.value;
        const parts = [value.path || "—"];
        if (!value.exists) parts.push(value.seeded_from ? `未创建，保存后按 ${value.seeded_from} 生成` : "未创建");
        else if (value.mtime) parts.push(`上次修改 ${S.fmtClock(value.mtime)}`);
        if (!value.writable) parts.push("目录不可写");
        if (value.parse_error) parts.push(`解析失败：${value.parse_error}`);
        return parts;
      });

      return {
        store, query, current, section, sections, navOptions, plainNavOptions, searchResults, searchBox,
        normalFields, advancedFields, advancedOpen, toggleAdvanced, jumpTo,
        totalIssues, issuesOpen, fileNote,
        addServer, removeServer, serverErrorCount, setServerField,
        isDirty: S.dirtyCount, save, discard, forceSave, locateIssue,
        rawOpen, rawText, openRaw,
        voiceOpen, voiceName, voiceFile, voiceBusy, onVoiceFile, createVoice, deleteVoice, openVoices,
        sectionErrors, sectionDirty,
      };
    },
    template: `
      <div class="view">
        <div class="config-shell">
          <aside class="config-nav">
            <n-input
              ref="searchBox"
              v-model:value="query"
              size="small"
              placeholder="搜索字段"
              clearable
              class="config-search"
            >
              <template #prefix>
                <n-icon>
                  <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
                    <circle cx="11" cy="11" r="7"/><path d="m20 20-3.6-3.6"/>
                  </svg>
                </n-icon>
              </template>
              <template v-if="!query" #suffix>
                <span class="kbd hide-sm">⌘K</span>
              </template>
            </n-input>
            <n-select
              class="config-select"
              :value="current"
              :options="plainNavOptions"
              @update:value="(value) => { current = value; query = ''; }"
            />
            <div class="config-menu">
              <n-menu
                :value="current"
                :options="navOptions"
                :indent="14"
                @update:value="(value) => { current = value; query = ''; }"
              />
            </div>
          </aside>

          <div class="config-body">
            <div class="page-head">
              <div class="config-file-chip mono truncate" :title="fileNote.join(' · ')">
                {{ fileNote.join(' · ') }}
              </div>
              <div class="page-head-actions">
                <n-button quaternary size="small" @click="openRaw">查看原文</n-button>
                <n-button type="primary" size="small" :loading="store.saving" :disabled="!isDirty" @click="save()">
                  保存更改
                  <template #icon v-if="isDirty"><span class="save-dot"></span></template>
                </n-button>
              </div>
            </div>

            <n-alert
              v-if="totalIssues"
              type="warning"
              :bordered="false"
              title="有配置项会让下次启动失败"
            >
              <div class="row row-wrap">
                <span>{{ totalIssues }} 项配置待修正，补齐后才能正常启动。</span>
                <n-button text type="warning" size="tiny" @click="issuesOpen = !issuesOpen">
                  {{ issuesOpen ? '收起' : '看看是哪些' }}
                </n-button>
              </div>
              <div v-if="issuesOpen" class="stack" style="gap: 6px; margin-top: 10px">
                <div v-for="(issue, index) in store.data.issues" :key="index" class="row" style="align-items: flex-start">
                  <n-button v-if="issue.path" text type="primary" size="tiny" @click="locateIssue(issue)">定位</n-button>
                  <span class="mono" style="font-size: 11.5px">{{ issue.path || '—' }}</span>
                  <span class="muted" style="font-size: 12px">{{ issue.message }}</span>
                </div>
              </div>
            </n-alert>

            <div v-if="query.trim()" class="stack">
              <div class="muted" style="font-size: 12.5px">找到 {{ searchResults.length }} 个字段</div>
              <div v-if="!searchResults.length" class="empty-line">没有匹配的字段</div>
              <n-list v-else hoverable clickable>
                <n-list-item v-for="item in searchResults" :key="item.section.id + '.' + item.field.key" @click="jumpTo(item)">
                  <div class="row-between">
                    <div class="grow">
                      <div style="font-weight: 560">{{ item.field.label }}</div>
                      <div class="muted mono" style="font-size: 11px">
                        {{ item.section.title }} · {{ item.field.key }}{{ item.server ? '（服务端字段）' : '' }}
                      </div>
                    </div>
                    <n-tag v-if="item.field.advanced" size="small" :bordered="false">高级</n-tag>
                  </div>
                </n-list-item>
              </n-list>
            </div>

            <n-card v-else-if="section" :title="section.title" size="small">
              <template #header-extra>
                <n-tag size="small" :bordered="false">
                  {{ section.widget === 'servers' ? store.servers.length + ' 个服务端' : section.fields.length + ' 项' }}
                </n-tag>
              </template>

              <div v-if="section.widget === 'servers'" class="stack" style="margin-bottom: 16px">
                <n-card v-for="(server, index) in store.servers" :key="server._key || index" size="small" class="server-card">
                  <template #header>
                    <div class="row">
                      <span class="mono" style="font-weight: 600">{{ server.name || '未命名服务端' }}</span>
                      <n-tag size="tiny" :type="server.enabled ? 'success' : 'default'" :bordered="false">
                        {{ server.enabled ? '启用' : '停用' }}
                      </n-tag>
                      <n-tag v-if="serverErrorCount(index)" size="tiny" type="error" :bordered="false">
                        {{ serverErrorCount(index) }} 项待修正
                      </n-tag>
                    </div>
                  </template>
                  <template #header-extra>
                    <n-popconfirm @positive-click="removeServer(index)">
                      <template #trigger>
                        <n-button size="tiny" quaternary type="error">删除</n-button>
                      </template>
                      删掉这个服务端？保存后其工具立即不可用。
                    </n-popconfirm>
                  </template>
                  <n-form label-placement="top">
                    <div class="field-grid">
                      <st-server-field
                        v-for="field in store.data.serverFields"
                        :key="field.key"
                        :field="field"
                        :server="server"
                        :index="index"
                      />
                    </div>
                  </n-form>
                </n-card>
                <n-button dashed block @click="addServer">添加服务端</n-button>
              </div>

              <n-form label-placement="top">
                <div class="field-grid">
                  <st-field v-for="field in normalFields" :key="field.key" :section="section" :field="field" />
                </div>
              </n-form>

              <div v-if="advancedFields.length" class="advanced-block">
                <button class="advanced-toggle" type="button" :aria-expanded="String(advancedOpen)" @click="toggleAdvanced">
                  <span class="caret" :class="{ 'is-open': advancedOpen }">›</span>
                  高级参数<span class="advanced-count">{{ advancedFields.length }}</span>
                </button>
                <n-form v-show="advancedOpen" label-placement="top">
                  <div class="field-grid">
                    <st-field v-for="field in advancedFields" :key="field.key" :section="section" :field="field" />
                  </div>
                </n-form>
              </div>
            </n-card>
          </div>
        </div>

        <div v-if="isDirty" class="savebar">
          <div class="savebar-inner">
            <div class="row">
              <span class="pulse" aria-hidden="true"></span>
              <span>{{ isDirty }} 项未保存</span>
              <span class="muted hide-sm" style="font-size: 12px">保存后立即生效</span>
              <span class="kbd hide-sm">⌘S</span>
            </div>
            <div class="row">
              <n-button quaternary size="small" @click="discard">放弃更改</n-button>
              <n-button type="primary" size="small" :loading="store.saving" @click="save()">保存更改</n-button>
            </div>
          </div>
        </div>
      </div>

      <n-drawer v-model:show="rawOpen" width="min(760px, 100vw)" placement="right">
        <n-drawer-content title="config.yaml" closable>
          <pre class="code-block tall">{{ rawText }}</pre>
        </n-drawer-content>
      </n-drawer>

      <n-modal v-model:show="voiceOpen" preset="card" title="音色管理" style="max-width: 620px">
        <div class="stack">
          <n-form label-placement="left" label-width="72">
            <n-form-item label="名称">
              <n-input v-model:value="voiceName" placeholder="例如：阿米娅" maxlength="64" />
            </n-form-item>
            <n-form-item label="参考音">
              <n-upload :default-upload="false" :max="1" accept="audio/*" @change="onVoiceFile">
                <n-button size="small">选择音频（≤15 MiB）</n-button>
              </n-upload>
            </n-form-item>
          </n-form>
          <n-button type="primary" :loading="voiceBusy" @click="createVoice">创建音色</n-button>
          <n-divider style="margin: 4px 0" />
          <div class="muted" style="font-size: 12px">自建音色</div>
          <div v-if="store.voices.loading" class="empty-line">读取中…</div>
          <div v-else-if="!store.voices.custom.length" class="empty-line">{{ store.voices.error || '还没有自建音色' }}</div>
          <n-list v-else>
            <n-list-item v-for="item in store.voices.custom" :key="item.id">
              <div class="row-between">
                <div>
                  <div>{{ item.name || item.id }}</div>
                  <div class="muted mono" style="font-size: 11px">{{ item.id }}</div>
                </div>
                <n-popconfirm @positive-click="deleteVoice(item)">
                  <template #trigger><n-button size="tiny" quaternary type="error">删除</n-button></template>
                  删除这个音色？已经指向它的群会改不回声音。
                </n-popconfirm>
              </div>
            </n-list-item>
          </n-list>
        </div>
      </n-modal>

      <n-modal
        :show="store.confirm.open"
        preset="card"
        title="仍要保存？"
        style="max-width: 560px"
        @update:show="(value) => store.confirm.open = value"
      >
        <div class="stack">
          <div>{{ store.confirm.message }}</div>
          <div v-if="store.confirm.issues.length" class="stack" style="gap: 6px">
            <div v-for="(issue, index) in store.confirm.issues" :key="index" class="row" style="align-items: flex-start">
              <n-button v-if="issue.path" text type="primary" size="tiny" @click="locateIssue(issue)">定位</n-button>
              <span class="mono" style="font-size: 11.5px">{{ issue.path || '—' }}</span>
              <span class="muted" style="font-size: 12px">{{ issue.message }}</span>
            </div>
          </div>
        </div>
        <template #footer>
          <div class="row" style="justify-content: flex-end">
            <n-button size="small" @click="store.confirm.open = false">回去修改</n-button>
            <n-button size="small" type="error" @click="forceSave">仍然保存</n-button>
          </div>
        </template>
      </n-modal>
    `,
  };

  S.views = S.views || {};
  S.views.config = StConfigView;
})();
