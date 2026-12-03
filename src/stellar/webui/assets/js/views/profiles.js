/* ==========================================================================
   模型配置：默认模型 + 多套配置 + 群绑定（有序兜底链）。
   默认模型走 /api/save 的 llm.* 字段；配置与绑定整段重写 profiles。
   密钥不回显：留空 = 保持原值，点「清除」才写空。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, reactive, computed, onMounted, watch } = Vue;
  const S = window.Stellar;
  const store = S.store;

  const PROVIDERS = [
    { label: "DeepSeek", value: "deepseek" },
    { label: "Gemini", value: "gemini" },
    { label: "豆包", value: "doubao" },
    { label: "OpenAI", value: "openai" },
    { label: "AstraFlow Gemini", value: "astraflow_gemini" },
  ];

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

  const StProfileField = {
    name: "StProfileField",
    props: { field: { type: Object, required: true }, llm: { type: Object, required: true }, base: { type: Object, default: null } },
    setup(props) {
      const value = computed(() => props.llm[props.field.key]);
      const set = (next) => {
        props.llm[props.field.key] = next;
      };
      const mono = computed(() => (props.field.mono ? { fontFamily: "var(--mono)" } : {}));
      const options = computed(() => {
        if (props.field.key === "provider") return PROVIDERS;
        const list = (props.field.options || []).map((item, index) => ({
          value: item,
          label: item === "" ? "默认" : (props.field.option_labels || [])[index] || item,
        }));
        return list;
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
      return { value, set, mono, options, number, precision, store };
    },
    template: `
      <n-form-item :label="field.label" :show-feedback="!field.help" :feedback="field.help">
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
          @update:value="(v) => { if (v !== null || field.key.startsWith('billing_')) set(v); }"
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
          :placeholder="field.placeholder || ''"
          :style="mono"
          spellcheck="false"
          autocomplete="off"
          @update:value="set"
        />
      </n-form-item>
    `,
  };

  const StProfilesView = {
    name: "StProfilesView",
    components: { StProfileField },
    setup() {
      const view = ref(null);
      const loading = ref(true);
      const error = ref("");
      const tab = ref("models");
      const saving = ref(false);
      const testResults = reactive({});

      const editing = reactive({
        open: false,
        isBase: false,
        id: "",
        name: "",
        llm: {},
        apiKey: "",
        clearKey: false,
        note: "",
        noteType: "",
        busy: false,
      });

      const manualGroup = ref("");
      const newBindingGroup = ref("");
      const newBindingProfile = ref("");
      const bindingBusy = ref(false);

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
          S.needGroupNames([...(data.bindings || []).map((item) => item.group), ...(data.style_groups || []).map((item) => item.id)]);
        } catch (err) {
          error.value = String(err);
        } finally {
          loading.value = false;
        }
      }

      onMounted(load);

      // ---------------------------------------------------------- 展示

      const profiles = computed(() => view.value?.profiles || []);
      const bindings = computed(() => view.value?.bindings || []);
      const base = computed(() => view.value?.base || {});
      // api_key 不走通用字段：它有自己的「留空不改 / 清除」语义
      const fields = computed(() => (view.value?.fields || []).filter((item) => item.key !== "api_key"));
      const defaultId = computed(() => view.value?.default || "");

      const defaultName = computed(() => {
        const hit = profiles.value.find((item) => item.id === defaultId.value);
        return hit ? hit.name || hit.id : "顶层默认模型";
      });

      const kpis = computed(() => [
        { label: "配置套数", value: String(profiles.value.length + 1), sub: "含默认模型" },
        { label: "默认", value: defaultName.value, sub: defaultId.value ? "未绑定群用它" : "顶层 llm 段" },
        { label: "绑定群", value: String(bindings.value.length), sub: "按兜底链使用" },
      ]);

      function profileName(id) {
        if (!id) return "默认模型";
        const hit = profiles.value.find((item) => item.id === id);
        return hit ? hit.name || hit.id : id;
      }

      const boundGroups = computed(() => (item) => {
        const ids = item.bound || [];
        if (!ids.length) return "没有群使用";
        return ids.map((id) => S.groupLabel(id)).join("、");
      });

      const styleGroupOptions = computed(() => {
        const taken = new Set(bindings.value.map((item) => item.group));
        return (view.value?.style_groups || [])
          .filter((item) => !taken.has(item.id))
          .map((item) => ({
            value: item.id,
            label: [S.groupLabel(item.id), item.level_text, item.messages ? `${item.messages} 条` : ""].filter(Boolean).join(" · "),
          }));
      });

      const canAddBinding = computed(() => Boolean(newBindingGroup.value && newBindingProfile.value && profiles.value.length));

      // ---------------------------------------------------------- 编辑

      function openBase() {
        editing.isBase = true;
        editing.id = "";
        editing.name = "";
        editing.llm = {
          provider: base.value.provider || "deepseek",
          model: base.value.model || "",
          base_url: base.value.base_url || "",
          vision_model: base.value.vision_model || "",
          temperature: base.value.temperature ?? 0.3,
          max_tokens: base.value.max_tokens ?? 0,
          thinking: base.value.thinking || "",
          reasoning_effort: base.value.reasoning_effort || "",
          timeout_s: base.value.timeout_s ?? 60,
          max_retries: base.value.max_retries ?? 2,
          proxy_enabled: Boolean(base.value.proxy_enabled),
          proxy: base.value.proxy || "",
          billing_cache_hit: base.value.billing_cache_hit ?? null,
          billing_cache_miss: base.value.billing_cache_miss ?? null,
          billing_output: base.value.billing_output ?? null,
          billing_offpeak_cache_hit: base.value.billing_offpeak_cache_hit ?? null,
          billing_offpeak_cache_miss: base.value.billing_offpeak_cache_miss ?? null,
          billing_offpeak_output: base.value.billing_offpeak_output ?? null,
          billing_peak_hours: base.value.billing_peak_hours ?? "",
          billing_peak_days: base.value.billing_peak_days ?? "",
        };
        editing.apiKey = "";
        editing.clearKey = false;
        editing.note = "";
        editing.noteType = "";
        editing.open = true;
      }

      function openProfile(item) {
        editing.isBase = false;
        editing.id = item.id;
        editing.name = item.name || item.id;
        editing.llm = {
          provider: item.provider || "deepseek",
          model: item.model || "",
          base_url: item.base_url || "",
          vision_model: item.vision_model || "",
          temperature: item.temperature ?? 0.3,
          max_tokens: item.max_tokens ?? 0,
          thinking: item.thinking || "",
          reasoning_effort: item.reasoning_effort || "",
          timeout_s: item.timeout_s ?? 60,
          max_retries: item.max_retries ?? 2,
          proxy_enabled: Boolean(item.proxy_enabled),
          proxy: item.proxy || "",
          billing_cache_hit: item.billing_cache_hit ?? null,
          billing_cache_miss: item.billing_cache_miss ?? null,
          billing_output: item.billing_output ?? null,
          billing_offpeak_cache_hit: item.billing_offpeak_cache_hit ?? null,
          billing_offpeak_cache_miss: item.billing_offpeak_cache_miss ?? null,
          billing_offpeak_output: item.billing_offpeak_output ?? null,
          billing_peak_hours: item.billing_peak_hours ?? "",
          billing_peak_days: item.billing_peak_days ?? "",
        };
        editing.apiKey = "";
        editing.clearKey = false;
        editing.note = "";
        editing.noteType = "";
        editing.open = true;
      }

      function openNew() {
        editing.isBase = false;
        editing.id = "";
        editing.name = "";
        editing.llm = {
          provider: "deepseek",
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
          billing_cache_hit: null,
          billing_cache_miss: null,
          billing_output: null,
          billing_offpeak_cache_hit: null,
          billing_offpeak_cache_miss: null,
          billing_offpeak_output: null,
          billing_peak_hours: "",
          billing_peak_days: "",
        };
        editing.apiKey = "";
        editing.clearKey = false;
        editing.note = "";
        editing.noteType = "";
        editing.open = true;
      }

      const editingMask = computed(() => {
        if (editing.isBase) return base.value.api_key || {};
        const hit = profiles.value.find((item) => item.id === editing.id);
        return hit?.api_key || {};
      });

      function payloadLlm() {
        const llm = { ...editing.llm };
        if (editing.clearKey) llm.api_key = "";
        else if (editing.apiKey.trim()) llm.api_key = editing.apiKey.trim();
        return llm;
      }

      async function saveEditing() {
        if (editing.busy) return;
        editing.busy = true;
        editing.note = "";
        try {
          if (editing.isBase) {
            const values = {};
            for (const [key, value] of Object.entries(payloadLlm())) values[`llm.${key}`] = value;
            const { status, data } = await S.request("/api/save", {
              method: "POST",
              body: JSON.stringify({ values, servers: null, force: false }),
            });
            if (status === 401) return;
            if (!data.ok) {
              editing.note = ((data.issues || [])[0]?.message) || data.message || "保存失败";
              editing.noteType = "err";
              return;
            }
            editing.open = false;
            const pendingIssues = (data.issues || []).length;
            if (data.changed && pendingIssues) {
              S.toast("默认模型已写入 config.yaml", "warning", `还有 ${pendingIssues} 项配置待修正`);
            } else {
              S.toast(data.changed ? "默认模型已写入 config.yaml" : "没有需要写入的改动", data.changed ? "success" : "info");
            }
            await load();
            await S.bootstrap();
            return;
          }

          const list = profiles.value.map((item) => {
            const llm = {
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
            };
            return { id: item.id, name: item.name || item.id, llm };
          });
          const target = { id: editing.id, name: editing.name.trim() || editing.id, llm: payloadLlm() };
          const index = list.findIndex((item) => item.id === editing.id);
          if (index >= 0) list[index] = { ...list[index], ...target, llm: { ...list[index].llm, ...target.llm } };
          else list.push(target);

          const { status, data } = await S.request("/api/profiles/save", {
            method: "POST",
            body: JSON.stringify({
              default: view.value.default || "",
              profiles: list,
              bindings: bindings.value.map((item) => ({ group: item.group, profiles: [...(item.profiles || [])] })),
            }),
          });
          if (status === 401) return;
          if (!data.ok) {
            editing.note = ((data.issues || [])[0]?.message) || data.message || "保存失败";
            editing.noteType = "err";
            return;
          }
          editing.open = false;
          if (data.changed) {
            S.toast("模型配置已写入 config.yaml", "success", data.backup ? "备份在 config.yaml.bak" : "");
          } else {
            S.toast("没有需要写入的改动", "info");
          }
          view.value = data.view;
          await S.bootstrap();
        } catch (err) {
          editing.note = String(err);
          editing.noteType = "err";
        } finally {
          editing.busy = false;
        }
      }

      async function testEditing() {
        editing.busy = true;
        editing.note = "正在发起一次最小补全…";
        editing.noteType = "";
        try {
          const { status, data } = await S.request("/api/profiles/test", {
            method: "POST",
            body: JSON.stringify({ id: editing.isBase ? "" : editing.id, llm: payloadLlm() }),
          });
          if (status === 401) return;
          editing.note = probeDetail(data);
          editing.noteType = data.ok ? "ok" : "err";
        } catch (err) {
          editing.note = String(err);
          editing.noteType = "err";
        } finally {
          editing.busy = false;
        }
      }

      async function testSaved(item, isBase) {
        const key = isBase ? "base" : item.id;
        testResults[key] = "测试中…";
        try {
          const { data } = await S.request("/api/profiles/test", {
            method: "POST",
            body: JSON.stringify({ id: isBase ? "" : item.id, llm: {} }),
          });
          testResults[key] = probeDetail(data);
        } catch (err) {
          testResults[key] = String(err);
        }
      }

      // ---------------------------------------------------------- 配置操作

      async function saveProfiles(payload, successText) {
        if (saving.value) return false;
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/profiles/save", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          if (status === 401) return false;
          if (!data.ok) {
            const first = (data.issues || [])[0];
            S.toast("模型配置没保存", "error", first ? `${first.path ? `${first.path}：` : ""}${first.message}` : data.message);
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

      function fullPayload(nextProfiles, nextBindings, nextDefault) {
        return {
          default: nextDefault !== undefined ? nextDefault : (view.value.default || ""),
          profiles: nextProfiles,
          bindings: nextBindings,
        };
      }

      function currentProfiles() {
        return profiles.value.map((item) => ({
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
          },
        }));
      }

      function currentBindings() {
        return bindings.value.map((item) => ({ group: item.group, profiles: [...(item.profiles || [])] }));
      }

      async function setDefault(item) {
        await saveProfiles(
          { default: item.id },
          `默认模型已改为 ${item.name || item.id}`,
        );
      }

      async function removeProfile(item) {
        const list = currentProfiles().filter((entry) => entry.id !== item.id);
        const nextBindings = currentBindings()
          .map((binding) => ({ ...binding, profiles: binding.profiles.filter((id) => id !== item.id) }))
          .filter((binding) => binding.profiles.length);
        const nextDefault = defaultId.value === item.id ? "" : defaultId.value;
        const ok = await saveProfiles(fullPayload(list, nextBindings, nextDefault), `已删除 ${item.name || item.id}`);
        if (ok) S.toast("已从所有兜底链里移除这套配置", "info");
      }

      // ---------------------------------------------------------- 绑定操作

      async function addBinding() {
        if (!canAddBinding.value) return;
        bindingBusy.value = true;
        const next = currentBindings();
        next.push({ group: newBindingGroup.value, profiles: [newBindingProfile.value] });
        const ok = await saveProfiles(fullPayload(currentProfiles(), next));
        bindingBusy.value = false;
        if (ok) {
          newBindingGroup.value = "";
          newBindingProfile.value = "";
        }
      }

      async function addManualBinding() {
        const group = manualGroup.value.trim();
        if (!group || !newBindingProfile.value) return;
        if (bindings.value.some((item) => item.group === group)) {
          S.toast("这个群已经绑定了", "warning");
          return;
        }
        bindingBusy.value = true;
        const next = currentBindings();
        next.push({ group, profiles: [newBindingProfile.value] });
        const ok = await saveProfiles(fullPayload(currentProfiles(), next));
        bindingBusy.value = false;
        if (ok) manualGroup.value = "";
      }

      async function removeBinding(binding) {
        const next = currentBindings().filter((item) => item.group !== binding.group);
        await saveProfiles(fullPayload(currentProfiles(), next), "已解绑");
      }

      async function moveChain(binding, index, delta) {
        const next = currentBindings();
        const target = next.find((item) => item.group === binding.group);
        if (!target) return;
        const to = index + delta;
        if (to < 0 || to >= target.profiles.length) return;
        const [item] = target.profiles.splice(index, 1);
        target.profiles.splice(to, 0, item);
        await saveProfiles(fullPayload(currentProfiles(), next));
      }

      async function removeChainSlot(binding, index) {
        const next = currentBindings();
        const target = next.find((item) => item.group === binding.group);
        if (!target) return;
        target.profiles.splice(index, 1);
        const filtered = next.filter((item) => item.profiles.length);
        await saveProfiles(fullPayload(currentProfiles(), filtered), "已移除这一档");
      }

      async function addChainSlot(binding, profileId) {
        if (!profileId) return;
        const next = currentBindings();
        const target = next.find((item) => item.group === binding.group);
        if (!target || target.profiles.includes(profileId)) return;
        target.profiles.push(profileId);
        await saveProfiles(fullPayload(currentProfiles(), next));
      }

      function spareProfiles(binding) {
        const taken = new Set(binding.profiles || []);
        return profiles.value.filter((item) => !taken.has(item.id)).map((item) => ({ value: item.id, label: item.name || item.id }));
      }

      function chainPicker(binding) {
        return {
          value: null,
          options: spareProfiles(binding),
        };
      }

      watch(profiles, (list) => {
        if (!newBindingProfile.value && list.length) newBindingProfile.value = list[0].id;
        if (newBindingProfile.value && !list.some((item) => item.id === newBindingProfile.value)) {
          newBindingProfile.value = list[0]?.id || "";
        }
      }, { immediate: true });

      return {
        view, loading, error, tab, saving, testResults, editing, editingMask,
        profiles, bindings, base, fields, defaultId, defaultName, kpis,
        profileName, boundGroups, styleGroupOptions, canAddBinding,
        newBindingGroup, newBindingProfile, manualGroup, bindingBusy,
        openBase, openNew, openProfile, saveEditing, testEditing, testSaved,
        setDefault, removeProfile,
        addBinding, addManualBinding, removeBinding, moveChain, removeChainSlot, addChainSlot, spareProfiles, chainPicker,
        load, groupLabel: S.groupLabel, S,
      };
    },
    template: `
      <div class="stack">
        <div class="page-head">
          <div>
            <p style="margin: 0">
              默认模型 {{ defaultName }} · {{ profiles.length }} 套自定义配置 · {{ bindings.length }} 个群按兜底链使用
            </p>
          </div>
          <div class="page-head-actions">
            <n-button quaternary size="small" :loading="loading" @click="load">刷新</n-button>
            <n-button type="primary" size="small" @click="openNew">新建模型配置</n-button>
          </div>
        </div>

        <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>

        <div class="kpi-grid">
          <div v-for="item in kpis" :key="item.label" class="kpi-card">
            <div class="kpi-label">{{ item.label }}</div>
            <div class="kpi-value">{{ item.value }}</div>
            <div class="kpi-sub">{{ item.sub }}</div>
          </div>
        </div>

        <n-tabs v-model:value="tab" type="line">
          <n-tab-pane name="models" tab="模型配置">
            <n-card size="small" title="默认模型" style="margin-bottom: 12px">
              <template #header-extra>
                <n-tag size="tiny" :bordered="false">未绑定群使用 · 顶层 llm 段</n-tag>
              </template>
              <div class="profile-grid">
                <div><span class="muted">模型</span><div class="mono">{{ base.model || '—' }}</div></div>
                <div><span class="muted">提供商</span><div>{{ base.provider || '—' }}</div></div>
                <div><span class="muted">端点</span><div class="mono truncate" :title="base.base_url">{{ base.base_url || '官方端点' }}</div></div>
                <div>
                  <span class="muted">密钥</span>
                  <div>
                    <n-tag v-if="base.api_key && base.api_key.set" size="tiny" :bordered="false">已设置 · {{ base.api_key.hint }}</n-tag>
                    <span v-else class="muted">未设置</span>
                  </div>
                </div>
              </div>
              <div v-if="testResults.base" class="probe-line mono">{{ testResults.base }}</div>
              <template #action>
                <div class="row">
                  <n-button size="small" quaternary :loading="testResults.base === '测试中…'" @click="testSaved({}, true)">测试连接</n-button>
                  <n-button size="small" @click="openBase">编辑</n-button>
                </div>
              </template>
            </n-card>

            <div v-if="!profiles.length" class="empty-line">
              还没有自定义模型配置。新建一套可以给指定群换模型；未绑定的群继续用默认模型。
            </div>
            <div v-else class="profile-cards">
              <n-card v-for="item in profiles" :key="item.id" size="small">
                <template #header>
                  <div class="row">
                    <span style="font-weight: 620">{{ item.name || item.id }}</span>
                    <n-tag v-if="item.id === defaultId" size="tiny" type="success" :bordered="false">默认</n-tag>
                    <n-tag v-if="item.bound && item.bound.length" size="tiny" :bordered="false">
                      {{ item.bound.length }} 群
                    </n-tag>
                  </div>
                </template>
                <template #header-extra>
                  <span class="muted mono" style="font-size: 11px">{{ item.id }}</span>
                </template>
                <div class="profile-grid">
                  <div><span class="muted">模型</span><div class="mono">{{ item.model || '—' }}</div></div>
                  <div><span class="muted">提供商</span><div>{{ item.provider }}</div></div>
                  <div><span class="muted">思考</span><div>{{ item.thinking || '服务端默认' }}{{ item.reasoning_effort ? ' · ' + item.reasoning_effort : '' }}</div></div>
                  <div>
                    <span class="muted">密钥</span>
                    <div>
                      <n-tag v-if="item.api_key && item.api_key.set" size="tiny" :bordered="false">已设置 · {{ item.api_key.hint }}</n-tag>
                      <n-tag v-else size="tiny" type="info" :bordered="false">复用默认 key</n-tag>
                    </div>
                  </div>
                </div>
                <div class="muted" style="font-size: 11.5px; margin-top: 6px">使用它的群：{{ boundGroups(item) }}</div>
                <div v-if="testResults[item.id]" class="probe-line mono">{{ testResults[item.id] }}</div>
                <template #action>
                  <div class="row row-wrap">
                    <n-button size="small" quaternary :loading="testResults[item.id] === '测试中…'" @click="testSaved(item, false)">测试连接</n-button>
                    <n-button size="small" quaternary :disabled="item.id === defaultId" @click="setDefault(item)">设为默认</n-button>
                    <n-button size="small" @click="openProfile(item)">编辑</n-button>
                    <n-popconfirm @positive-click="removeProfile(item)">
                      <template #trigger>
                        <n-button size="small" quaternary type="error">删除</n-button>
                      </template>
                      删除这套配置？它会从所有兜底链里移除，已经指向它的群改回默认模型。
                    </n-popconfirm>
                  </div>
                </template>
              </n-card>
            </div>
          </n-tab-pane>

          <n-tab-pane name="bindings" tab="群绑定">
            <div v-if="!profiles.length" class="empty-line" style="margin-bottom: 12px">
              先在「模型配置」里新建一套模型，才能给群绑定。
            </div>

            <n-card v-for="binding in bindings" :key="binding.group" size="small" class="binding-card">
              <template #header>
                <div>
                  <div style="font-weight: 620">{{ groupLabel(binding.group) }}</div>
                  <div class="muted mono" style="font-size: 11px">{{ binding.group }}</div>
                </div>
              </template>
              <template #header-extra>
                <n-popconfirm @positive-click="removeBinding(binding)">
                  <template #trigger><n-button size="tiny" quaternary type="error">解绑</n-button></template>
                  解绑这个群？它会改回默认模型。
                </n-popconfirm>
              </template>

              <div class="stack" style="gap: 6px">
                <div v-for="(profileId, index) in binding.profiles" :key="profileId + index" class="chain-row">
                  <span class="chain-index">{{ index + 1 }}</span>
                  <span class="grow">{{ profileName(profileId) }}</span>
                  <n-button size="tiny" quaternary :disabled="index === 0" @click="moveChain(binding, index, -1)">↑</n-button>
                  <n-button size="tiny" quaternary :disabled="index === binding.profiles.length - 1" @click="moveChain(binding, index, 1)">↓</n-button>
                  <n-button size="tiny" quaternary type="error" @click="removeChainSlot(binding, index)">✕</n-button>
                </div>
                <div v-if="spareProfiles(binding).length" class="row">
                  <n-select
                    :options="spareProfiles(binding)"
                    placeholder="再加一档兜底"
                    size="small"
                    style="max-width: 260px"
                    @update:value="(value) => addChainSlot(binding, value)"
                  />
                </div>
                <div class="muted" style="font-size: 11.5px">
                  被叫到时先试第 1 档，模型侧失败（鉴权、超时、5xx）自动换下一档，链尾固定补默认模型。
                </div>
              </div>
            </n-card>

            <n-card v-if="profiles.length" size="small" title="绑定一个群">
              <div class="row row-wrap" style="align-items: flex-end; gap: 10px">
                <div style="min-width: 240px; flex: 1">
                  <div class="muted" style="font-size: 11.5px; margin-bottom: 4px">群</div>
                  <n-select
                    v-model:value="newBindingGroup"
                    :options="styleGroupOptions"
                    :placeholder="styleGroupOptions.length ? '选择群' : '群风格还没有记录任何群'"
                    :disabled="!styleGroupOptions.length"
                    filterable
                    size="small"
                  />
                </div>
                <div style="min-width: 200px">
                  <div class="muted" style="font-size: 11.5px; margin-bottom: 4px">首选模型</div>
                  <n-select
                    v-model:value="newBindingProfile"
                    :options="profiles.map((item) => ({ value: item.id, label: item.name || item.id }))"
                    size="small"
                  />
                </div>
                <n-button type="primary" size="small" :disabled="!canAddBinding" :loading="bindingBusy" @click="addBinding">添加</n-button>
              </div>
              <div class="muted" style="font-size: 11.5px; margin-top: 8px">
                只列「群风格」已经记录过的群，避免手填错 openid。没有档案的群先在群里聊几句。
              </div>
              <div class="row" style="margin-top: 10px; gap: 8px">
                <n-input v-model:value="manualGroup" size="small" placeholder="或手填群 openid" style="max-width: 300px" />
                <n-button size="small" :disabled="!manualGroup.trim() || !newBindingProfile" @click="addManualBinding">按 openid 绑定</n-button>
              </div>
            </n-card>
          </n-tab-pane>
        </n-tabs>

        <n-modal
          v-model:show="editing.open"
          preset="card"
          :title="editing.isBase ? '编辑默认模型' : (editing.id ? '编辑模型配置' : '新建模型配置')"
          style="width: min(780px, 94vw)"
        >
          <n-form label-placement="top">
            <n-form-item v-if="!editing.isBase" label="名称">
              <n-input v-model:value="editing.name" placeholder="例如：便宜模型 / 群友专用" maxlength="40" />
            </n-form-item>
            <div class="field-grid">
              <st-profile-field v-for="field in fields.filter(item => !item.key.startsWith('billing_'))" :key="field.key" :field="field" :llm="editing.llm" :base="base" />
            </div>
            <details style="margin-bottom: 12px">
              <summary>高级设置 · 费用计价</summary>
              <div class="field-grid">
                <st-profile-field v-for="field in fields.filter(item => item.key.startsWith('billing_'))" :key="field.key" :field="field" :llm="editing.llm" :base="base" />
              </div>
            </details>
            <div class="stack" style="gap: 6px; margin-top: 4px">
              <div class="row">
                <n-input
                  v-model:value="editing.apiKey"
                  type="password"
                  show-password-on="click"
                  :placeholder="editingMask.set ? '留空表示不修改' : '未设置'"
                  :disabled="editing.clearKey"
                  style="flex: 1"
                />
                <n-button size="small" tertiary @click="editing.clearKey = !editing.clearKey; editing.apiKey = ''">
                  {{ editing.clearKey ? '取消清除' : '清除' }}
                </n-button>
              </div>
              <n-tag v-if="editing.clearKey" size="tiny" type="warning" :bordered="false">保存后清空，改用默认模型的 key</n-tag>
              <n-tag v-else-if="editingMask.set" size="tiny" :bordered="false">已设置 · {{ editingMask.hint }}</n-tag>
              <n-tag v-else-if="!editing.isBase && base.api_key && base.api_key.set" size="tiny" type="info" :bordered="false">
                留空即复用默认模型的 key
              </n-tag>
            </div>
          </n-form>

          <div v-if="editing.note" class="probe-line" :class="editing.noteType" style="margin-top: 12px">{{ editing.note }}</div>

          <template #footer>
            <div class="row" style="justify-content: space-between">
              <n-button quaternary size="small" :loading="editing.busy" @click="testEditing">测试连接</n-button>
              <div class="row">
                <n-button size="small" @click="editing.open = false">取消</n-button>
                <n-button size="small" type="primary" :loading="editing.busy" @click="saveEditing">保存</n-button>
              </div>
            </div>
          </template>
        </n-modal>
      </div>
    `,
  };

  S.views = S.views || {};
  S.views.profiles = StProfilesView;
})();
