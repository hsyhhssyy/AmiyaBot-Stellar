/* ==========================================================================
   模型配置：只配置「模型预设」与「角色配置预设」，不碰业务配置。
   模型预设 = 一组模型参数；角色配置预设 = 一套模型组合（每个角色选一个预设）。
   群怎么用这套组合，在「群聊管理」页。
   密钥不回显：留空 = 保持原值，点「清除」才写空。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, reactive, computed, onMounted } = Vue;
  const S = window.Stellar;

  const PROVIDERS = [
    { label: "OpenAI", value: "openai" },
    { label: "Anthropic", value: "anthropic" },
    { label: "Responses", value: "responses" },
    { label: "Gemini", value: "gemini" },
  ];

  const DEFAULT_BASE_URLS = {
    openai: "https://api.openai.com/v1",
    anthropic: "https://api.anthropic.com/v1",
    responses: "https://api.openai.com/v1",
    gemini: "https://generativelanguage.googleapis.com/v1beta",
  };

  function fieldVisible(field, llm) {
    if (!field.show_if) return true;
    const parts = String(field.show_if.path || "").split(".");
    const key = parts[parts.length - 1];
    return String(llm?.[key] || "") === String(field.show_if.value || "");
  }

  function providerLabel(value) {
    const hit = PROVIDERS.find((item) => item.value === value);
    return hit ? hit.label : value || "—";
  }

  function probeDetail(data) {
    if (!data) return "";
    if (data.ok) {
      const bits = [];
      if (data.model) bits.push(data.model);
      if (data.latency_ms) bits.push(`${data.latency_ms} ms`);
      if (data.endpoint) bits.push(data.endpoint);
      return bits.join(" · ");
    }
    return [data.message, data.hint].filter(Boolean).join(" · ") || "连接失败";
  }

  // 弹窗里的单个字段：kind 决定控件，与系统配置页同一套形状
  const StProfileField = {
    name: "StProfileField",
    props: { field: { type: Object, required: true }, llm: { type: Object, required: true } },
    setup(props) {
      const value = computed(() => props.llm[props.field.key]);
      const set = (next) => {
        props.llm[props.field.key] = next;
      };
      const mono = computed(() => (props.field.mono ? { fontFamily: "var(--mono)" } : {}));
      const options = computed(() => {
        if (props.field.key === "provider") return PROVIDERS;
        return (props.field.options || []).map((item, index) => ({
          value: item,
          label: item === "" ? "默认" : (props.field.option_labels || [])[index] || item,
        }));
      });
      const number = computed(() => {
        const raw = value.value;
        if (raw === "" || raw === null || raw === undefined) return null;
        const parsed = Number(raw);
        return Number.isFinite(parsed) ? parsed : null;
      });
      const precision = computed(() => {
        const step = props.field.step;
        if (!step || props.field.kind === "int") return 0;
        const text = String(step);
        const dot = text.indexOf(".");
        return dot < 0 ? 0 : text.length - dot - 1;
      });
      const placeholder = computed(() => {
        if (props.field.key === "base_url") {
          return DEFAULT_BASE_URLS[props.llm.provider] || props.field.placeholder || "";
        }
        return props.field.placeholder || "";
      });
      return { value, set, mono, options, number, precision, placeholder };
    },
    template: `
      <n-form-item :label="field.label" :show-feedback="Boolean(field.help)" :feedback="field.help || undefined">
        <n-switch v-if="field.kind === 'bool'" :value="Boolean(value)" @update:value="set" />
        <n-input-number
          v-else-if="field.kind === 'int' || field.kind === 'float'"
          :value="number"
          :min="field.min ?? undefined"
          :max="field.max ?? undefined"
          :step="field.step || (field.kind === 'int' ? 1 : 0.1)"
          :precision="precision"
          :show-button="false"
          style="width: 100%"
          @update:value="(v) => { if (v !== null) set(v); }"
        />
        <n-select
          v-else-if="field.kind === 'select'"
          :value="value === null || value === undefined ? '' : String(value)"
          :options="options"
          @update:value="set"
        />
        <n-input
          v-else
          :value="value === null || value === undefined ? '' : String(value)"
          :placeholder="placeholder"
          :style="mono"
          spellcheck="false"
          autocomplete="off"
          @update:value="set"
        />
      </n-form-item>
    `,
  };

  const BLANK_LLM = {
    provider: "openai",
    model: "",
    base_url: "",
    vision_model: "",
    temperature: 0.3,
    max_tokens: 0,
    thinking: "",
    reasoning_effort: "",
    timeout_s: 60,
    max_retries: 2,
    proxy_enabled: false,
    proxy: "",
    cache: false,
    cache_ttl_s: 3600,
    billing_cache_hit: null,
    billing_cache_miss: null,
    billing_output: null,
    billing_offpeak_cache_hit: null,
    billing_offpeak_cache_miss: null,
    billing_offpeak_output: null,
    billing_peak_hours: "",
    billing_peak_days: "",
  };

  function llmDraft(item) {
    const draft = { ...BLANK_LLM };
    for (const key of Object.keys(BLANK_LLM)) {
      const value = item?.[key];
      if (value !== undefined && value !== null) draft[key] = value;
    }
    return draft;
  }

  const StProfilesView = {
    name: "StProfilesView",
    components: { StProfileField },
    setup() {
      const view = ref(null);
      const loading = ref(true);
      const error = ref("");
      const saving = ref(false);
      const testResults = reactive({});

      const modelModal = reactive({
        open: false,
        // true = 编辑默认模型（llm 段），保存写 llm.* 而不是模型预设
        isBase: false,
        id: "",
        name: "",
        llm: { ...BLANK_LLM },
        apiKey: "",
        clearKey: false,
        note: "",
        noteType: "",
        busy: false,
        billingOpen: false,
      });

      const presetModal = reactive({
        open: false,
        id: "",
        name: "",
        roles: {},
        note: "",
        noteType: "",
        busy: false,
      });

      async function load() {
        loading.value = true;
        try {
          const { data } = await S.request("/api/profiles");
          if (!data.ok) {
            error.value = data.message || "读取模型配置失败";
            return;
          }
          view.value = data;
          error.value = "";
          S.needGroupNames((data.bindings || []).map((item) => item.group));
        } catch (err) {
          error.value = String(err);
        } finally {
          loading.value = false;
        }
      }

      onMounted(load);

      // ---------------------------------------------------------------- 展示

      const models = computed(() => view.value?.models || []);
      // 默认模型（llm 段）：所有路由的最后一道网
      const base = computed(() => view.value?.base || {});
      const presets = computed(() => view.value?.role_presets || []);
      const bindings = computed(() => view.value?.bindings || []);
      const activeId = computed(() => view.value?.active || "");
      const activeName = computed(() => presetName(activeId.value));
      const roleLabels = computed(() => view.value?.role_labels || []);
      // api_key 有自己的「留空不改 / 清除」语义，不走通用字段
      const fields = computed(() => (view.value?.fields || []).filter((item) => item.key !== "api_key"));

      function modelName(id) {
        if (!id) return "默认模型";
        const hit = models.value.find((item) => item.id === id);
        return hit ? hit.name || hit.id : id;
      }

      function presetName(id) {
        if (!id) return "默认模型";
        const hit = presets.value.find((item) => item.id === id);
        return hit ? hit.name || hit.id : id;
      }

      function roleLabel(id) {
        const hit = roleLabels.value.find((item) => item.id === id);
        return hit ? hit.label : id;
      }

      function presetGroups(id) {
        const hit = presets.value.find((item) => item.id === id);
        return (hit?.groups || []).length;
      }

      const modelOptions = computed(() => [
        { value: "", label: "不指定（沿用上一层 / 默认模型）" },
        ...models.value.map((item) => ({ value: item.id, label: item.name || item.id })),
      ]);

      // ---------------------------------------------------------------- 保存

      async function saveProfiles(patch, successText) {
        if (saving.value) return false;
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/profiles/save", {
            method: "POST",
            body: JSON.stringify(patch),
          });
          if (status === 401) return false;
          if (!data.ok) {
            const first = (data.issues || [])[0];
            S.toast(
              "模型配置没保存",
              "error",
              first ? `${first.path ? `${first.path}：` : ""}${first.message}` : data.message,
            );
            return false;
          }
          view.value = data.view;
          if (data.changed) S.toast(successText || "已保存", "success", data.backup ? "备份在 config.yaml.bak" : "");
          await S.bootstrap();
          return true;
        } catch (err) {
          S.toast("模型配置没保存", "error", String(err));
          return false;
        } finally {
          saving.value = false;
        }
      }

      // 提交整段模型预设时只带界面管得住的字段；手写的高级字段由后端按 id 合并保留
      function modelsPayload(extra) {
        const list = models.value.map((item) => ({
          id: item.id,
          name: item.name || item.id,
          llm: {
            provider: item.provider,
            model: item.model || "",
            base_url: item.base_url || "",
            vision_model: item.vision_model || "",
            temperature: Number(item.temperature ?? 0.3),
            max_tokens: Number(item.max_tokens ?? 0),
            thinking: item.thinking || "",
            reasoning_effort: item.reasoning_effort || "",
            timeout_s: Number(item.timeout_s ?? 60),
            max_retries: Number(item.max_retries ?? 2),
            proxy_enabled: Boolean(item.proxy_enabled),
            proxy: item.proxy || "",
            cache: Boolean(item.cache),
            cache_ttl_s: Number(item.cache_ttl_s ?? 3600),
            billing_cache_hit: item.billing_cache_hit ?? null,
            billing_cache_miss: item.billing_cache_miss ?? null,
            billing_output: item.billing_output ?? null,
            billing_offpeak_cache_hit: item.billing_offpeak_cache_hit ?? null,
            billing_offpeak_cache_miss: item.billing_offpeak_cache_miss ?? null,
            billing_offpeak_output: item.billing_offpeak_output ?? null,
            billing_peak_hours: item.billing_peak_hours ?? "",
            billing_peak_days: item.billing_peak_days ?? "",
          },
        }));
        if (extra) list.push(extra);
        return list;
      }

      function presetsPayload(extra) {
        const list = presets.value.map((item) => ({
          id: item.id,
          name: item.name || item.id,
          roles: { ...item.roles },
        }));
        if (extra) {
          const index = list.findIndex((item) => item.id === extra.id);
          if (index >= 0) list[index] = extra;
          else list.push(extra);
        }
        return list;
      }

      // ---------------------------------------------------------------- 模型预设

      function openBase() {
        modelModal.open = true;
        modelModal.isBase = true;
        modelModal.id = "";
        modelModal.name = "";
        modelModal.llm = llmDraft(base.value);
        modelModal.apiKey = "";
        modelModal.clearKey = false;
        modelModal.note = "";
        modelModal.noteType = "";
        modelModal.billingOpen = false;
      }

      const editingTitle = computed(() => {
        if (modelModal.isBase) return "编辑默认模型配置";
        return modelModal.id ? "编辑模型预设" : "新建模型预设";
      });

      function openNewModel() {
        modelModal.open = true;
        modelModal.isBase = false;
        modelModal.id = "";
        modelModal.name = "";
        modelModal.llm = { ...BLANK_LLM };
        modelModal.apiKey = "";
        modelModal.clearKey = false;
        modelModal.note = "";
        modelModal.noteType = "";
        modelModal.billingOpen = false;
      }

      function openModel(item) {
        modelModal.open = true;
        modelModal.isBase = false;
        modelModal.id = item.id;
        modelModal.name = item.name || item.id;
        modelModal.llm = llmDraft(item);
        modelModal.apiKey = "";
        modelModal.clearKey = false;
        modelModal.note = "";
        modelModal.noteType = "";
        modelModal.billingOpen = false;
      }

      const editingMask = computed(() => {
        if (modelModal.isBase) return base.value.api_key || {};
        if (!modelModal.id) return {};
        const hit = models.value.find((item) => item.id === modelModal.id);
        return hit?.api_key || {};
      });

      function draftLlm() {
        const llm = { ...modelModal.llm };
        if (modelModal.clearKey) llm.api_key = "";
        else if (modelModal.apiKey.trim()) llm.api_key = modelModal.apiKey.trim();
        return llm;
      }

      async function saveBase() {
        // 默认模型就是 llm 段，走 /api/save 那套逐字段写入
        const values = {};
        for (const [key, value] of Object.entries(draftLlm())) values[`llm.${key}`] = value;
        const { status, data } = await S.request("/api/save", {
          method: "POST",
          body: JSON.stringify({ values, servers: null, force: false }),
        });
        if (status === 401) return false;
        if (!data.ok) {
          const first = (data.issues || [])[0];
          modelModal.note = first ? `${first.path ? `${first.path}：` : ""}${first.message}` : data.message || "保存失败";
          modelModal.noteType = "err";
          return false;
        }
        const pendingIssues = (data.issues || []).length;
        if (data.changed && pendingIssues) {
          S.toast("默认模型配置已更新", "warning", `还有 ${pendingIssues} 项配置待修正`);
        } else {
          S.toast(data.changed ? "默认模型配置已更新" : "没有需要写入的改动", data.changed ? "success" : "info");
        }
        return true;
      }

      async function saveModel() {
        if (modelModal.busy) return;
        modelModal.busy = true;
        modelModal.note = "";
        try {
          let ok = false;
          if (modelModal.isBase) {
            ok = await saveBase();
          } else {
            const entry = {
              id: modelModal.id,
              name: modelModal.name.trim() || modelModal.id,
              llm: draftLlm(),
            };
            ok = await saveProfiles(
              { models: modelsPayload(entry) },
              modelModal.id ? "模型预设已更新" : "模型预设已添加",
            );
          }
          if (ok) {
            modelModal.open = false;
            await load();
            await S.bootstrap();
          }
        } finally {
          modelModal.busy = false;
        }
      }

      async function testDraft() {
        modelModal.busy = true;
        modelModal.note = "正在发起一次最小补全…";
        modelModal.noteType = "";
        try {
          const { status, data } = await S.request("/api/profiles/test", {
            method: "POST",
            body: JSON.stringify({ id: modelModal.isBase ? "" : modelModal.id, llm: draftLlm() }),
          });
          if (status === 401) return;
          modelModal.note = probeDetail(data);
          modelModal.noteType = data.ok ? "ok" : "err";
        } catch (err) {
          modelModal.note = String(err);
          modelModal.noteType = "err";
        } finally {
          modelModal.busy = false;
        }
      }

      async function testBase() {
        testResults[""] = "测试中…";
        try {
          const { data } = await S.request("/api/profiles/test", {
            method: "POST",
            body: JSON.stringify({ id: "", llm: {} }),
          });
          testResults[""] = probeDetail(data);
        } catch (err) {
          testResults[""] = String(err);
        }
      }

      async function testSaved(item) {
        testResults[item.id] = "测试中…";
        try {
          const { data } = await S.request("/api/profiles/test", {
            method: "POST",
            body: JSON.stringify({ id: item.id, llm: {} }),
          });
          testResults[item.id] = probeDetail(data);
        } catch (err) {
          testResults[item.id] = String(err);
        }
      }

      async function removeModel(item) {
        if ((item.used_by || []).length) {
          const names = item.used_by.map((entry) => `${entry.name} · ${roleLabel(entry.role)}`).join("、");
          S.toast("这套模型还在被使用", "warning", `先从这些组合里换掉它：${names}`);
          return;
        }
        await saveProfiles({ models: modelsPayload().filter((entry) => entry.id !== item.id) }, `已删除 ${modelName(item.id)}`);
      }

      // ---------------------------------------------------------------- 角色组合

      function openNewPreset() {
        presetModal.open = true;
        presetModal.id = "";
        presetModal.name = "";
        presetModal.roles = Object.fromEntries(roleLabels.value.map((role) => [role.id, ""]));
        presetModal.note = "";
        presetModal.noteType = "";
      }

      function openPreset(item) {
        presetModal.open = true;
        presetModal.id = item.id;
        presetModal.name = item.name || item.id;
        presetModal.roles = Object.fromEntries(roleLabels.value.map((role) => [role.id, item.roles?.[role.id] || ""]));
        presetModal.note = "";
        presetModal.noteType = "";
      }

      function copyPreset(item) {
        presetModal.open = true;
        presetModal.id = "";
        presetModal.name = `${item.name || item.id} 副本`;
        presetModal.roles = Object.fromEntries(roleLabels.value.map((role) => [role.id, item.roles?.[role.id] || ""]));
        presetModal.note = "";
        presetModal.noteType = "";
      }

      async function savePreset() {
        if (presetModal.busy) return;
        presetModal.busy = true;
        presetModal.note = "";
        try {
          const entry = {
            id: presetModal.id,
            name: presetModal.name.trim(),
            roles: { ...presetModal.roles },
          };
          const ok = await saveProfiles(
            { role_presets: presetsPayload(entry) },
            presetModal.id ? "角色组合已更新" : "角色组合已添加",
          );
          if (ok) presetModal.open = false;
        } finally {
          presetModal.busy = false;
        }
      }

      async function activatePreset(item) {
        if (item.id === activeId.value) return;
        await saveProfiles({ active: item.id }, `默认组合已改为 ${presetName(item.id)}`);
      }

      async function removePreset(item) {
        const nextPresets = presetsPayload().filter((entry) => entry.id !== item.id);
        // 用到这套组合的群一并解绑：留着一条没有组合的绑定只会让保存校验失败
        const nextBindings = bindings.value
          .filter((binding) => binding.preset !== item.id)
          .map((binding) => ({ group: binding.group, preset: binding.preset }));
        const patch = { role_presets: nextPresets, bindings: nextBindings };
        if (activeId.value === item.id) patch.active = "";
        await saveProfiles(patch, `已删除组合 ${presetName(item.id)}`);
      }

      return {
        view, loading, error, saving, testResults,
        models, presets, bindings, activeId, activeName, roleLabels, fields, base,
        testBase,
        modelName, presetName, roleLabel, presetGroups, modelOptions, providerLabel, fieldVisible,
        modelModal, presetModal, editingMask, editingTitle,
        openBase,
        openNewModel, openModel, saveModel, testDraft, testSaved, removeModel,
        openNewPreset, openPreset, copyPreset, savePreset, activatePreset, removePreset,
        load, groupLabel: S.groupLabel,
      };
    },
    template: `
      <div class="stack view-scroll">
        <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>

        <n-card size="small" class="profile-anchor">
          <template #header>
            <div class="row">
              <span>默认模型配置</span>
              <n-tag size="tiny" :bordered="false" type="info">兜底默认</n-tag>
            </div>
          </template>
          <template #header-extra>
            <n-button quaternary size="tiny" :loading="loading" @click="load">刷新</n-button>
          </template>
          <div class="profile-grid">
            <div><span class="muted">模型</span><div class="mono">{{ base.model || '—' }}</div></div>
            <div><span class="muted">协议</span><div>{{ providerLabel(base.provider) }}</div></div>
            <div><span class="muted">端点</span><div class="mono truncate" :title="base.base_url">{{ base.base_url || '官方端点' }}</div></div>
            <div>
              <span class="muted">密钥</span>
              <div>
                <n-tag v-if="base.api_key && base.api_key.set" size="tiny" :bordered="false">已设置 · {{ base.api_key.hint }}</n-tag>
                <n-tag v-else size="tiny" type="info" :bordered="false">未设置</n-tag>
              </div>
            </div>
          </div>
          <div v-if="testResults['']" class="probe-line mono">{{ testResults[''] }}</div>
          <template #action>
            <div class="row">
              <n-button size="small" quaternary :loading="testResults[''] === '测试中…'" @click="testBase">测试连接</n-button>
              <n-button size="small" @click="openBase">编辑</n-button>
            </div>
          </template>
        </n-card>

        <div class="stack" style="gap: 10px">
          <st-section-title title="模型预设">
            <n-button size="small" type="primary" @click="openNewModel">新建</n-button>
          </st-section-title>

          <div v-if="!models.length" class="empty-line">还没有模型预设。</div>
          <div v-else class="profile-cards">
            <n-card v-for="item in models" :key="item.id" size="small">
              <template #header>
                <div class="row">
                  <span style="font-weight: 620">{{ item.name || item.id }}</span>
                  <n-tag v-if="item.provider === 'gemini' && item.cache" size="tiny" type="info" :bordered="false">显式缓存</n-tag>
                </div>
              </template>
              <template #header-extra>
                <span class="muted mono" style="font-size: 11px">{{ item.id }}</span>
              </template>
              <div class="profile-grid">
                <div><span class="muted">模型</span><div class="mono">{{ item.model || '—' }}</div></div>
                <div><span class="muted">协议</span><div>{{ providerLabel(item.provider) }}</div></div>
                <div><span class="muted">端点</span><div class="mono truncate" :title="item.base_url">{{ item.base_url || '官方端点' }}</div></div>
                <div>
                  <span class="muted">密钥</span>
                  <div>
                    <n-tag v-if="item.api_key && item.api_key.set" size="tiny" :bordered="false">已设置 · {{ item.api_key.hint }}</n-tag>
                    <n-tag v-else size="tiny" type="info" :bordered="false">复用默认 key</n-tag>
                  </div>
                </div>
              </div>
              <div v-if="testResults[item.id]" class="probe-line mono">{{ testResults[item.id] }}</div>
              <template #action>
                <div class="row row-wrap">
                  <n-button size="small" quaternary :loading="testResults[item.id] === '测试中…'" @click="testSaved(item)">测试连接</n-button>
                  <n-button size="small" @click="openModel(item)">编辑</n-button>
                  <n-popconfirm @positive-click="removeModel(item)">
                    <template #trigger>
                      <n-button size="small" quaternary type="error">删除</n-button>
                    </template>
                    删除这套模型预设？还在被组合引用时不会删。
                  </n-popconfirm>
                </div>
              </template>
            </n-card>
          </div>
        </div>

        <div class="stack" style="gap: 10px; margin-top: 6px">
          <st-section-title title="角色配置预设">
            <n-button size="small" type="primary" @click="openNewPreset">新建</n-button>
          </st-section-title>

          <div v-if="!presets.length" class="empty-line">还没有角色组合。</div>
          <div v-else class="profile-cards">
            <n-card v-for="item in presets" :key="item.id" size="small">
              <template #header>
                <div class="row">
                  <span style="font-weight: 620">{{ item.name || item.id }}</span>
                  <n-tag v-if="item.id === activeId" size="tiny" type="success" :bordered="false">默认</n-tag>
                  <n-tag v-if="presetGroups(item.id)" size="tiny" :bordered="false">
                    {{ presetGroups(item.id) }} 群
                  </n-tag>
                </div>
              </template>
              <template #header-extra>
                <span class="muted mono" style="font-size: 11px">{{ item.id }}</span>
              </template>
              <div class="role-map-list">
                <div v-for="role in roleLabels" :key="role.id" class="role-map-row">
                  <span class="muted">{{ role.label }}</span>
                  <span class="mono">{{ modelName(item.roles[role.id]) }}</span>
                </div>
              </div>
              <template #action>
                <div class="row row-wrap">
                  <n-button size="small" quaternary :disabled="item.id === activeId" @click="activatePreset(item)">设为默认</n-button>
                  <n-button size="small" @click="openPreset(item)">编辑</n-button>
                  <n-button size="small" quaternary @click="copyPreset(item)">复制</n-button>
                  <n-popconfirm @positive-click="removePreset(item)">
                    <template #trigger>
                      <n-button size="small" quaternary type="error">删除</n-button>
                    </template>
                    删除这套组合？绑了它的群会一并解绑；它是默认组合时改回默认模型。
                  </n-popconfirm>
                </div>
              </template>
            </n-card>
          </div>
        </div>

        <n-modal
          v-model:show="modelModal.open"
          preset="card"
          :title="editingTitle"
          style="width: min(780px, 94vw)"
        >
          <n-form label-placement="top">
            <n-form-item v-if="!modelModal.isBase" label="名称">
              <n-input v-model:value="modelModal.name" placeholder="例如：主力模型 / 便宜模型" maxlength="40" />
            </n-form-item>
            <div class="field-grid">
              <st-profile-field
                v-for="field in fields.filter((item) => !item.key.startsWith('billing_') && fieldVisible(item, modelModal.llm))"
                :key="field.key"
                :field="field"
                :llm="modelModal.llm"
              />
            </div>
            <div class="advanced-block" style="margin-top: 8px; margin-bottom: 12px">
              <button
                class="advanced-toggle"
                type="button"
                :aria-expanded="String(modelModal.billingOpen)"
                @click="modelModal.billingOpen = !modelModal.billingOpen"
              >
                <span class="caret" :class="{ 'is-open': modelModal.billingOpen }">›</span>
                费用计价
              </button>
              <div v-show="modelModal.billingOpen" class="field-grid">
                <st-profile-field
                  v-for="field in fields.filter((item) => item.key.startsWith('billing_'))"
                  :key="field.key"
                  :field="field"
                  :llm="modelModal.llm"
                />
              </div>
            </div>
            <div class="stack" style="gap: 6px; margin-top: 4px">
              <div class="row">
                <n-input
                  v-model:value="modelModal.apiKey"
                  type="password"
                  show-password-on="click"
                  :placeholder="editingMask.set ? '留空表示不修改' : (modelModal.isBase ? '必填' : '未设置（复用顶层 key）')"
                  :disabled="modelModal.clearKey"
                  style="flex: 1"
                />
                <n-button
                  v-if="!modelModal.isBase"
                  size="small"
                  tertiary
                  @click="modelModal.clearKey = !modelModal.clearKey; modelModal.apiKey = ''"
                >
                  {{ modelModal.clearKey ? '取消清除' : '清除' }}
                </n-button>
              </div>
              <n-tag v-if="modelModal.clearKey" size="tiny" type="warning" :bordered="false">保存后清空，改用顶层 key</n-tag>
              <n-tag v-else-if="editingMask.set" size="tiny" :bordered="false">已设置 · {{ editingMask.hint }}</n-tag>
              <n-tag v-else-if="modelModal.isBase" size="tiny" type="warning" :bordered="false">默认模型必须有自己的密钥</n-tag>
            </div>
          </n-form>

          <div v-if="modelModal.note" class="probe-line" :class="modelModal.noteType" style="margin-top: 12px">{{ modelModal.note }}</div>

          <template #footer>
            <div class="row" style="justify-content: space-between">
              <n-button quaternary size="small" :loading="modelModal.busy" @click="testDraft">测试连接</n-button>
              <div class="row">
                <n-button size="small" @click="modelModal.open = false">取消</n-button>
                <n-button size="small" type="primary" :loading="modelModal.busy" @click="saveModel">保存</n-button>
              </div>
            </div>
          </template>
        </n-modal>

        <n-modal
          v-model:show="presetModal.open"
          preset="card"
          :title="presetModal.id ? '编辑角色组合' : '新建角色组合'"
          style="width: min(640px, 94vw)"
        >
          <n-form label-placement="top">
            <n-form-item label="名称">
              <n-input v-model:value="presetModal.name" placeholder="例如：Gemini 对话 + DeepSeek 后台" maxlength="40" />
            </n-form-item>
            <n-form-item v-for="role in roleLabels" :key="role.id" :label="role.label">
              <n-select
                :value="presetModal.roles[role.id] || ''"
                :options="modelOptions"
                @update:value="(value) => (presetModal.roles[role.id] = value)"
              />
            </n-form-item>
          </n-form>

          <div v-if="presetModal.note" class="probe-line" :class="presetModal.noteType" style="margin-top: 12px">{{ presetModal.note }}</div>

          <template #footer>
            <div class="row" style="justify-content: flex-end">
              <n-button size="small" @click="presetModal.open = false">取消</n-button>
              <n-button size="small" type="primary" :loading="presetModal.busy" @click="savePreset">保存</n-button>
            </div>
          </template>
        </n-modal>
      </div>
    `,
  };

  S.views = S.views || {};
  S.views.profiles = StProfilesView;
})();
