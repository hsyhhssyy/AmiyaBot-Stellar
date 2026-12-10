/* ==========================================================================
   群聊管理：左侧群列表、右侧当前群。
   一个群能配四件事：用哪套模型组合、接话倾向（本页的覆盖值）、群风格、群记忆。
   接话参数的全局默认留在「所有群」这一项；单个群只记录**显式改过**的字段，
   删掉覆盖即恢复继承——这与 data/group-config 的存储约定一致。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, computed, watch, onMounted } = Vue;
  const S = window.Stellar;

  const SETTING_LABELS = {
    all: "全部消息",
    only_mention: "仅 @ 机器人",
    mention_and_context: "@ 与上下文",
  };
  const ROLE_LABELS = { member: "普通成员", owner: "群主", admin: "管理员" };
  const PRESET_NONE = "";

  const SELF_TUNE_LABELS = {
    proactive_level: "主动性",
    question_sensitivity: "问句敏感度",
    followup_level: "连续粘性",
  };
  const JOIN_SIGNAL_LABELS = {
    why_question: "为什么/为啥问句",
  };

  function cloneValue(value) {
    if (value === undefined) return undefined;
    return JSON.parse(JSON.stringify(value));
  }

  function observingBadge(obs) {
    if (!obs || typeof obs !== "object") return null;
    if (obs.observe_only) return { label: "仅观察", type: "warning" };
    if (obs.active) return { label: `观察期 ${obs.seen || 0}/${obs.target || 0}`, type: "warning" };
    if (Number(obs.target) > 0) {
      return { label: `观察已满 ${obs.seen || 0}/${obs.target}`, type: "success" };
    }
    return null;
  }

  // 单字段控件：值、是否被本群覆盖、以及「覆盖 / 恢复继承」的切换都在这一行里
  const GmField = {
    name: "GmField",
    props: {
      field: { type: Object, required: true },
      value: { default: null },
      overridden: { type: Boolean, default: false },
      toggleable: { type: Boolean, default: true },
    },
    emits: ["update:value", "toggle"],
    data() {
      return {
        jsonDraft: "",
        jsonError: "",
      };
    },
    watch: {
      value: {
        immediate: true,
        deep: true,
        handler(val) {
          if (this.field?.kind !== "json") return;
          const next = JSON.stringify(val && typeof val === "object" ? val : {}, null, 2);
          try {
            if (this.jsonDraft && JSON.stringify(JSON.parse(this.jsonDraft)) === JSON.stringify(val ?? {})) {
              this.jsonError = "";
              return;
            }
          } catch (_) {
            // 外部刷新时覆写本地未闭合文本
          }
          this.jsonDraft = next;
          this.jsonError = "";
        },
      },
    },
    computed: {
      numeric() {
        const parsed = Number(this.value);
        return Number.isFinite(parsed) ? parsed : null;
      },
      text() {
        return this.value === null || this.value === undefined ? "" : String(this.value);
      },
      tags() {
        return Array.isArray(this.value) ? this.value : [];
      },
      linesText() {
        return Array.isArray(this.value) ? this.value.join("\n") : "";
      },
      selectOptions() {
        const opts = this.field.options || [];
        const labels = this.field.option_labels || [];
        return opts.map((opt, idx) => ({ value: opt, label: labels[idx] || String(opt) }));
      },
    },
    methods: {
      onJsonUpdate(raw) {
        this.jsonDraft = raw;
        const trimmed = String(raw || "").trim();
        if (!trimmed) {
          this.jsonError = "";
          this.$emit("update:value", {});
          return;
        }
        try {
          const parsed = JSON.parse(trimmed);
          if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
            this.jsonError = "需填写 JSON 对象，例如 {\"why_question\": 0.1}";
            return;
          }
          this.jsonError = "";
          this.$emit("update:value", parsed);
        } catch (_) {
          this.jsonError = "JSON 格式无效";
        }
      },
    },
    template: `
      <div class="gm-field" :class="{ 'is-inherited': toggleable && !overridden, 'is-global': !toggleable }">
        <div class="gm-field-head">
          <span class="gm-field-label">{{ field.label }}</span>
          <span class="gm-field-key mono">{{ field.key }}</span>
          <button
            v-if="toggleable"
            type="button"
            class="gm-field-toggle"
            @click="$emit('toggle')"
          >{{ overridden ? '恢复继承' : '单独设置' }}</button>
          <span v-else-if="field.unit" class="gm-field-unit">{{ field.unit }}</span>
        </div>
        <div class="gm-field-control">
          <n-switch
            v-if="field.kind === 'bool'"
            :value="Boolean(value)"
            :disabled="!overridden && toggleable"
            @update:value="(v) => $emit('update:value', v)"
          />
          <n-select
            v-else-if="field.kind === 'select'"
            size="small"
            :value="value ?? null"
            :options="selectOptions"
            :disabled="!overridden && toggleable"
            @update:value="(v) => $emit('update:value', v)"
          />
          <div v-else-if="field.kind === 'int' || field.kind === 'float'" class="row" style="gap: 6px">
            <n-input-number
              :value="numeric"
              :min="field.min ?? undefined"
              :max="field.max ?? undefined"
              :step="field.step || (field.kind === 'int' ? 1 : 0.1)"
              :show-button="false"
              :disabled="!overridden && toggleable"
              :style="{ flex: 1, minWidth: 0 }"
              @update:value="(v) => { if (v !== null) $emit('update:value', v); }"
            />
            <span v-if="field.unit" class="muted" style="flex: none">{{ field.unit }}</span>
          </div>
          <n-dynamic-tags
            v-else-if="field.kind === 'tags'"
            :value="tags"
            :disabled="!overridden && toggleable"
            style="width: 100%"
            @update:value="(v) => $emit('update:value', v)"
          />
          <n-input
            v-else-if="field.kind === 'lines'"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 5 }"
            :value="linesText"
            :disabled="!overridden && toggleable"
            spellcheck="false"
            @update:value="(v) => $emit('update:value', String(v || '').split(/\r?\n/).map((s) => s.trim()).filter(Boolean))"
          />
          <div v-else-if="field.kind === 'json'" class="stack" style="gap: 4px; width: 100%">
            <n-input
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 5 }"
              :value="jsonDraft"
              :disabled="!overridden && toggleable"
              spellcheck="false"
              @update:value="onJsonUpdate"
            />
            <span v-if="jsonError" style="color: var(--n-color-error, #d03050); font-size: 11px">{{ jsonError }}</span>
          </div>
          <n-input
            v-else
            :value="text"
            :placeholder="field.placeholder || ''"
            :disabled="!overridden && toggleable"
            spellcheck="false"
            autocomplete="off"
            @update:value="(v) => $emit('update:value', v)"
          />
        </div>
      </div>
    `,
  };

  const StGroupsView = {
    name: "StGroupsView",
    components: { GmField },
    setup() {
      const view = ref(null);
      const detail = ref(null);
      const loading = ref(true);
      const detailLoading = ref(false);
      const saving = ref(false);
      const error = ref("");
      const query = ref("");
      const selected = ref("");
      const manualOpenid = ref("");
      // 手填 openid 打开的群：本地先占一个位置，保存覆盖后才会出现在后端列表里
      const extraGroups = ref([]);
      // 本群分段覆盖草稿（{ section: { field: value } }）；空表 = 全部继承
      const sectionDrafts = ref({});
      const activeSection = ref("ambient");
      // 全局默认的草稿：只用来显示与保存，不参与任何合并
      const globalDraft = ref({});
      const advancedOpen = ref(false);
      const styleOpen = ref(false);
      const activeTab = ref("join");
      // 屏蔽名单：输入框、选中的档位、提交中的锁
      const blockInput = ref("");
      const blockLevel = ref("ignore");
      const blocking = ref(false);

      const groups = computed(() => view.value?.groups || []);
      const allGroups = computed(() => {
        const ids = new Set(groups.value.map((item) => item.id));
        return [...groups.value, ...extraGroups.value.filter((item) => !ids.has(item.id))];
      });
      const presets = computed(() => view.value?.presets || []);
      const fields = computed(() => detail.value?.ambient?.fields || view.value?.ambient?.fields || []);
      const groupSections = computed(() => {
        const raw = detail.value?.group_sections || view.value?.sections;
        if (Array.isArray(raw) && raw.length) return raw;
        return [{ id: "ambient", title: "旁听与接话", fields: fields.value }];
      });
      const currentSection = computed(
        () => groupSections.value.find((sec) => sec.id === activeSection.value) || groupSections.value[0],
      );
      const sectionOptions = computed(() =>
        groupSections.value.map((sec) => {
          const cnt = Object.keys(sectionDrafts.value[sec.id] || {}).length;
          return {
            value: sec.id,
            label: cnt ? `${sec.title} (${cnt})` : sec.title,
          };
        }),
      );
      const isDefault = computed(() => selected.value === "");
      const editable = computed(() => Boolean(view.value?.ambient?.editable));

      const filtered = computed(() => {
        const needle = query.value.trim().toLowerCase();
        if (!needle) return allGroups.value;
        return allGroups.value.filter(
          (item) =>
            item.id.toLowerCase().includes(needle) ||
            String(S.groupLabel(item.id)).toLowerCase().includes(needle),
        );
      });

      // 主开关之外的参数折叠起来：一屏放得下「频率」，细调才展开
      const coreKeys = [
        "enabled",
        "observe_only",
        "observe_follow_style",
        "observe_min_messages",
        "cooldown_s",
        "quota_per_hour",
        "quota_per_day",
        "join_confidence",
      ];
      const coreFields = computed(() => {
        const sec = currentSection.value;
        const list = sec?.fields || [];
        if (sec?.id === "ambient") return list.filter((field) => coreKeys.includes(field.key));
        return list.filter((field) => !field.advanced);
      });
      const advancedFields = computed(() => {
        const sec = currentSection.value;
        const list = sec?.fields || [];
        if (sec?.id === "ambient") return list.filter((field) => !coreKeys.includes(field.key));
        return list.filter((field) => Boolean(field.advanced));
      });

      const totalOverrideCount = computed(() =>
        Object.values(sectionDrafts.value).reduce((sum, sec) => sum + Object.keys(sec || {}).length, 0),
      );

      const dirtyCount = computed(() => {
        if (isDefault.value) {
          const base = view.value?.ambient?.global || {};
          const current = globalDraft.value;
          const keys = new Set([...Object.keys(base), ...Object.keys(current)]);
          let count = 0;
          for (const key of keys) {
            if (JSON.stringify(base[key] ?? null) !== JSON.stringify(current[key] ?? null)) count += 1;
          }
          return count;
        }
        const baseSecs = detail.value?.section_overrides || {};
        const currSecs = sectionDrafts.value || {};
        const secNames = new Set([...Object.keys(baseSecs), ...Object.keys(currSecs)]);
        let count = 0;
        for (const sec of secNames) {
          const base = baseSecs[sec] || {};
          const curr = currSecs[sec] || {};
          const keys = new Set([...Object.keys(base), ...Object.keys(curr)]);
          for (const key of keys) {
            const hasBase = Object.prototype.hasOwnProperty.call(base, key);
            const hasCurr = Object.prototype.hasOwnProperty.call(curr, key);
            if (hasBase !== hasCurr || JSON.stringify(base[key]) !== JSON.stringify(curr[key])) count += 1;
          }
        }
        return count;
      });

      function presetOptions() {
        return [
          { value: PRESET_NONE, label: "不指定：用默认组合" },
          ...presets.value.map((item) => ({ value: item.id, label: item.name || item.id })),
        ];
      }

      function valueOf(field, sectionId = currentSection.value?.id || "ambient") {
        if (isDefault.value) return globalDraft.value[field.key];
        const secDraft = sectionDrafts.value[sectionId] || {};
        if (Object.prototype.hasOwnProperty.call(secDraft, field.key)) return secDraft[field.key];
        const eff = detail.value?.effective_sections?.[sectionId];
        if (eff && Object.prototype.hasOwnProperty.call(eff, field.key)) return eff[field.key];
        if (sectionId === "ambient") return detail.value?.ambient?.effective?.[field.key];
        return detail.value?.global_sections?.[sectionId]?.[field.key];
      }

      function isOverridden(field, sectionId = currentSection.value?.id || "ambient") {
        return Object.prototype.hasOwnProperty.call(sectionDrafts.value[sectionId] || {}, field.key);
      }

      async function load() {
        loading.value = true;
        try {
          const { data } = await S.request("/api/groups");
          if (!data.ok) {
            error.value = data.message || "读取群聊配置失败";
            return;
          }
          view.value = data;
          error.value = "";
          S.needGroupNames((data.groups || []).map((item) => item.id));
          if (!selected.value && data.groups?.length) selected.value = data.groups[0].id;
          if (isDefault.value) globalDraft.value = { ...(data.ambient?.global || {}) };
          else if (detail.value?.group === selected.value) {
            sectionDrafts.value = cloneValue(detail.value?.section_overrides || {});
          }
          // 在群状态单独请求：不拖慢列表首屏，标记到了再染红
          loadMembership();
        } catch (err) {
          error.value = String(err);
        } finally {
          loading.value = false;
        }
      }

      async function loadMembership() {
        const ids = allGroups.value.map((item) => item.id).slice(0, 24);
        if (!ids.length) return;
        try {
          const { data } = await S.request(`/api/groups/membership?ids=${encodeURIComponent(ids.join(","))}`);
          const states = data.states || {};
          for (const item of allGroups.value) {
            if (Object.prototype.hasOwnProperty.call(states, item.id)) item.in_group = states[item.id];
          }
        } catch (err) {
          // 只影响「已退群」标记：判不出来就不标，不打断列表
        }
      }

      async function loadDetail(group) {
        if (!group) return;
        detailLoading.value = true;
        // 先清掉上一个群：否则网络慢时右侧会拿旧群的档案配新群的标题
        detail.value = null;
        try {
          const { data } = await S.request(`/api/groups/detail?group=${encodeURIComponent(group)}`);
          // 期间又切了群：这次的结果过期了，丢掉，别覆盖新群
          if (selected.value !== group) return;
          if (!data.ok) {
            error.value = data.message || "读取这个群的配置失败";
            return;
          }
          detail.value = data;
          const initialSections =
            data.section_overrides && Object.keys(data.section_overrides).length
              ? data.section_overrides
              : data.overrides && Object.keys(data.overrides).length
                ? { ambient: data.overrides }
                : {};
          sectionDrafts.value = cloneValue(initialSections);
          if (data.info?.name) S.store.groupNames[group] = data.info.name;
          error.value = "";
        } catch (err) {
          if (selected.value === group) error.value = String(err);
        } finally {
          if (selected.value === group) detailLoading.value = false;
        }
      }

      function selectGroup(id) {
        selected.value = id;
      }

      watch(selected, (id) => {
        if (!id) {
          detail.value = null;
          sectionDrafts.value = {};
          globalDraft.value = { ...(view.value?.ambient?.global || {}) };
          return;
        }
        loadDetail(id);
      });

      onMounted(load);

      async function refresh() {
        await load();
        if (selected.value) await loadDetail(selected.value);
      }

      // ---------------------------------------------------------- 保存

      function saveToast(title, detailText) {
        S.toast(title, "success", detailText || "");
      }

      async function saveGroupConfig() {
        if (saving.value || !selected.value) return;
        const baseSecs = detail.value?.section_overrides || {};
        const currSecs = sectionDrafts.value || {};
        const secNames = new Set([...Object.keys(baseSecs), ...Object.keys(currSecs)]);
        const setPayload = {};
        const deletePayload = {};
        for (const sec of secNames) {
          const base = baseSecs[sec] || {};
          const curr = currSecs[sec] || {};
          const keys = new Set([...Object.keys(base), ...Object.keys(curr)]);
          for (const key of keys) {
            const hasBase = Object.prototype.hasOwnProperty.call(base, key);
            const hasCurr = Object.prototype.hasOwnProperty.call(curr, key);
            if (!hasCurr && hasBase) {
              (deletePayload[sec] = deletePayload[sec] || []).push(key);
            } else if (hasCurr && (!hasBase || JSON.stringify(base[key]) !== JSON.stringify(curr[key]))) {
              (setPayload[sec] = setPayload[sec] || {})[key] = curr[key];
            }
          }
        }
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/groups/config", {
            method: "POST",
            body: JSON.stringify({
              group: selected.value,
              version: detail.value?.version ?? null,
              set: setPayload,
              delete: deletePayload,
            }),
          });
          if (status === 401) return;
          if (status === 409) {
            S.toast("配置已被其他来源更新", "warning", "已刷新最新配置，请检查后再保存");
            await loadDetail(selected.value);
            return;
          }
          if (!data.ok) return S.toast("群聊配置没保存", "error", data.message || `HTTP ${status}`);
          view.value = data.view || view.value;
          await loadDetail(selected.value);
          const count = totalOverrideCount.value;
          saveToast(
            count ? "已保存这个群的配置" : "已恢复全部继承",
            `${count} 项覆盖 · 立即生效`,
          );
        } catch (err) {
          S.toast("群聊配置没保存", "error", String(err));
        } finally {
          saving.value = false;
        }
      }

      async function saveGlobalAmbient() {
        if (saving.value) return;
        const base = view.value?.ambient?.global || {};
        const values = {};
        for (const [key, value] of Object.entries(globalDraft.value)) {
          if (JSON.stringify(value ?? null) !== JSON.stringify(base[key] ?? null)) values[`ambient.${key}`] = value;
        }
        if (!Object.keys(values).length) return S.toast("没有改动", "info");
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/save", {
            method: "POST",
            body: JSON.stringify({ values, servers: undefined, force: false }),
          });
          if (status === 401) return;
          if (status === 422) {
            const first = (data.issues || [])[0];
            return S.toast("默认值没保存", "error", first ? `${first.path}：${first.message}` : data.message);
          }
          if (!data.ok) return S.toast("默认值没保存", "error", data.message || `HTTP ${status}`);
          await S.bootstrap();
          await load();
          await S.toast("已保存全局默认", "success", "没单独设置的群按这个生效");
        } catch (err) {
          S.toast("默认值没保存", "error", String(err));
        } finally {
          saving.value = false;
        }
      }

      function resetGlobalAmbient() {
        globalDraft.value = { ...(view.value?.ambient?.global || {}) };
        S.toast("已恢复成文件里的值", "info");
      }

      function toggleField(field, sectionId = currentSection.value?.id || "ambient") {
        if (isDefault.value) return;
        const next = cloneValue(sectionDrafts.value || {});
        const sec = { ...(next[sectionId] || {}) };
        if (Object.prototype.hasOwnProperty.call(sec, field.key)) {
          delete sec[field.key];
          if (Object.keys(sec).length) next[sectionId] = sec;
          else delete next[sectionId];
          sectionDrafts.value = next;
          return;
        }
        // 单独设置时以「当前生效值」为起点：从继承值开始改，不会跳变
        const fallback =
          detail.value?.effective_sections?.[sectionId]?.[field.key] ??
          detail.value?.global_sections?.[sectionId]?.[field.key] ??
          detail.value?.ambient?.effective?.[field.key] ??
          null;
        sec[field.key] = cloneValue(fallback);
        next[sectionId] = sec;
        sectionDrafts.value = next;
      }

      function setField(field, value, sectionId = currentSection.value?.id || "ambient") {
        if (isDefault.value) {
          globalDraft.value = { ...globalDraft.value, [field.key]: value };
          return;
        }
        if (!isOverridden(field, sectionId)) return;
        const next = cloneValue(sectionDrafts.value || {});
        next[sectionId] = { ...(next[sectionId] || {}), [field.key]: value };
        sectionDrafts.value = next;
      }

      async function resetGroupConfig() {
        if (!selected.value) return;
        sectionDrafts.value = {};
        await saveGroupConfig();
      }

      async function resetSelfTune() {
        if (saving.value || !selected.value) return;
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/groups/self-tune/reset", {
            method: "POST",
            body: JSON.stringify({ group: selected.value }),
          });
          if (status === 401) return;
          if (!data.ok) return S.toast("撤销自动调节失败", "error", data.message || `HTTP ${status}`);
          view.value = data.view || view.value;
          await loadDetail(selected.value);
          S.toast("已撤销自动调节", "success", "保留管理员手工覆盖，立即生效");
        } catch (err) {
          S.toast("撤销自动调节失败", "error", String(err));
        } finally {
          saving.value = false;
        }
      }

      // ---------------------------------------------------------- 模型组合

      function currentBindings() {
        return (view.value?.bindings || []).map((item) => ({ group: item.group, preset: item.preset || "" }));
      }

      async function setPreset(value) {
        if (saving.value || isDefault.value) return;
        const next = currentBindings().filter((item) => item.group !== selected.value);
        if (value) next.push({ group: selected.value, preset: value });
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/profiles/save", {
            method: "POST",
            body: JSON.stringify({ bindings: next }),
          });
          if (status === 401) return;
          if (!data.ok) {
            const first = (data.issues || [])[0];
            return S.toast("模型组合没保存", "error", first ? `${first.path}：${first.message}` : data.message);
          }
          if (detail.value) {
            detail.value.preset = value;
            detail.value.preset_name = value
              ? presets.value.find((item) => item.id === value)?.name || value
              : "默认模型";
          }
          await refresh();
          await S.bootstrap();
          S.toast("这个群已改用新组合", "success", data.backup ? "备份在 config.yaml.bak" : "");
        } catch (err) {
          S.toast("模型组合没保存", "error", String(err));
        } finally {
          saving.value = false;
        }
      }

      async function setActivePreset(value) {
        if (saving.value) return;
        if ((value || "") === (view.value?.active || "")) return;
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/profiles/save", {
            method: "POST",
            body: JSON.stringify({ active: value || "" }),
          });
          if (status === 401) return;
          if (!data.ok) return S.toast("默认组合没保存", "error", data.message);
          await refresh();
          await S.bootstrap();
          S.toast("默认组合已更新", "success");
        } catch (err) {
          S.toast("默认组合没保存", "error", String(err));
        } finally {
          saving.value = false;
        }
      }

      // ---------------------------------------------------------- 屏蔽名单

      function shortUser(user) {
        return user.length > 14 ? `${user.slice(0, 6)}…${user.slice(-4)}` : user;
      }

      function applyBlocked(users) {
        const list = users || [];
        if (detail.value) {
          detail.value.blocked = { ...(detail.value.blocked || {}), users: list };
        }
        const item = allGroups.value.find((entry) => entry.id === selected.value);
        if (item) item.blocked_count = list.length;
      }

      async function blockRequest(action, user, level) {
        if (!selected.value) return null;
        const body = { group: selected.value, user_id: user, action };
        if (level) body.level = level;
        const { status, data } = await S.request("/api/groups/blocked", {
          method: "POST",
          body: JSON.stringify(body),
        });
        if (status === 401) return null;
        if (!data.ok) {
          S.toast("屏蔽名单没保存", "error", data.message || `HTTP ${status}`);
          return null;
        }
        return data;
      }

      async function addBlocked() {
        const user = blockInput.value.trim();
        if (!user || blocking.value) return;
        blocking.value = true;
        try {
          const data = await blockRequest("set", user, blockLevel.value);
          if (!data) return;
          applyBlocked(data.users);
          blockInput.value = "";
          S.toast("已加入屏蔽名单", "success", `${shortUser(user)} · ${BLOCK_LABELS[blockLevel.value]}`);
        } catch (err) {
          S.toast("屏蔽名单没保存", "error", String(err));
        } finally {
          blocking.value = false;
        }
      }

      async function setBlockedLevel(user, level) {
        if (blocking.value) return;
        blocking.value = true;
        try {
          const data = await blockRequest("set", user, level);
          if (!data) return;
          applyBlocked(data.users);
          S.toast("已更新屏蔽等级", "success", `${shortUser(user)} · ${BLOCK_LABELS[level]}`);
        } catch (err) {
          S.toast("屏蔽名单没保存", "error", String(err));
        } finally {
          blocking.value = false;
        }
      }

      async function removeBlocked(user) {
        if (blocking.value) return;
        blocking.value = true;
        try {
          const data = await blockRequest("remove", user);
          if (!data) return;
          applyBlocked(data.users);
          S.toast("已从屏蔽名单移除", "success", shortUser(user));
        } catch (err) {
          S.toast("屏蔽名单没保存", "error", String(err));
        } finally {
          blocking.value = false;
        }
      }

      // ---------------------------------------------------------- 记忆与风格与删除

      async function deleteGroup() {
        if (!selected.value || saving.value) return;
        const target = selected.value;
        saving.value = true;
        try {
          const { status, data } = await S.request("/api/groups/delete", {
            method: "POST",
            body: JSON.stringify({ group: target }),
          });
          if (status === 401) return;
          if (!data.ok) return S.toast("没删掉", "error", data.message || `HTTP ${status}`);
          if (data.view) view.value = data.view;
          if (selected.value === target) selected.value = "";
          else await load();
          S.toast("已删除这个群", "success", "模型绑定、分群覆盖、群风格与群记忆已清理");
        } catch (err) {
          S.toast("没删掉", "error", String(err));
        } finally {
          saving.value = false;
        }
      }

      async function resetArchive(kind) {
        if (!selected.value) return;
        const path = kind === "kb" ? "/api/kb/reset" : "/api/style/reset";
        saving.value = true;
        try {
          const { data } = await S.request(path, {
            method: "POST",
            body: JSON.stringify({ group_id: selected.value }),
          });
          if (!data.ok) return S.toast("重置失败", "error", data.message);
          S.toast(kind === "kb" ? "已忘掉这个群的记忆" : "已忘掉这个群的风格", "success");
          await loadDetail(selected.value);
        } catch (err) {
          S.toast("重置失败", "error", String(err));
        } finally {
          saving.value = false;
        }
      }

      // ---------------------------------------------------------- 展示

      function addManualGroup() {
        const id = manualOpenid.value.trim();
        if (!id) return;
        if (!allGroups.value.some((item) => item.id === id)) {
          extraGroups.value = [...extraGroups.value, { id, messages: 0, notes: 0, preset: "", override_count: 0 }];
          S.needGroupNames([id]);
        }
        selected.value = id;
        manualOpenid.value = "";
      }

      function avatarText(id) {
        const name = String(S.groupLabel(id) || "");
        return name.slice(0, 1).toUpperCase() || "#";
      }

      const info = computed(() => detail.value?.info || {});
      const botState = computed(() => info.value.bot || {});
      const infoTags = computed(() => {
        const tags = [];
        const setting = botState.value.recv_msg_setting;
        if (setting) tags.push({ label: SETTING_LABELS[setting] || setting, type: setting === "all" ? "success" : "default" });
        if (botState.value.allow_proactive_msg === true) tags.push({ label: "可主动推送", type: "info" });
        if (botState.value.allow_proactive_msg === false) tags.push({ label: "不可主动推送", type: "warning" });
        if (botState.value.member_role) tags.push({ label: ROLE_LABELS[botState.value.member_role] || botState.value.member_role, type: "default" });
        return tags;
      });

      function fmtJoined(value) {
        if (!value) return "—";
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return value;
        return date.toLocaleString("zh-CN", { hour12: false });
      }

      const selfTune = computed(() => detail.value?.self_tune || {});
      const selfTuneLevels = computed(() =>
        Object.entries(selfTune.value.levels || {}).map(([key, val]) => ({
          key,
          label: SELF_TUNE_LABELS[key] || key,
          value: typeof val === "number" ? val.toFixed(2) : String(val),
        })),
      );
      const selfTuneHistory = computed(() => (selfTune.value.history || []).slice(-3).reverse());
      const selfTuneCanReset = computed(() =>
        Boolean((selfTune.value.managed_fields || []).length || (selfTune.value.history || []).length),
      );

      const styleInfo = computed(() => detail.value?.style || {});
      const joinScoreItems = computed(() =>
        Object.entries(styleInfo.value.join_scores || {}).map(([signal, entry]) => ({
          signal,
          label: JOIN_SIGNAL_LABELS[signal] || signal,
          ...entry,
        })),
      );
      const styleSurface = computed(() => {
        const surface = styleInfo.value.surface || {};
        const labels = {
          avg_chars: "平均字数",
          short_ratio: "短句比例",
          emoji_ratio: "表情比例",
          split_ratio: "分条比例",
          question_ratio: "问句比例",
          exclaim_ratio: "感叹比例",
          newline_ratio: "换行比例",
        };
        return Object.entries(surface).map(([key, value]) => ({
          label: labels[key] || key,
          value: typeof value === "number" ? (value <= 1 ? `${Math.round(value * 100)}%` : value.toFixed(1)) : String(value),
        }));
      });
      const styleTraits = computed(() => {
        const traits = styleInfo.value.traits || {};
        const labels = {
          address: "称呼",
          catchphrase: "口头语",
          tone: "语气",
          topic: "话题",
          calls: "召唤词",
          fillers: "语气词",
        };
        return Object.entries(traits)
          .map(([key, items]) => ({ key, label: labels[key] || key, items: items || [] }))
          .filter((bucket) => bucket.items.length);
      });
      const notes = computed(() => detail.value?.kb?.notes || []);
      const levelPercent = computed(() => {
        const item = styleInfo.value;
        if (!item.messages_seen) return 0;
        if (item.level >= 2) return 100;
        const config = view.value?.style?.config || {};
        const total = item.level === 0 ? config.min_messages : config.full_after_messages;
        if (!total) return 0;
        return Math.min(100, Math.round((item.messages_seen / total) * 100));
      });
      const levelGap = computed(() => {
        const item = styleInfo.value;
        if (!item.messages_seen || item.level >= 2) return "";
        const target = item.next_level_at || 0;
        if (!target) return "";
        return `距下一档还差 ${Math.max(0, target - item.messages_seen)} 条`;
      });

      const BLOCK_LABELS = { ignore: "接收但不回应", drop: "不接收消息" };
      const blockedUsers = computed(() => detail.value?.blocked?.users || []);
      const blockLevelOptions = [
        { value: "ignore", label: "接收但不回应" },
        { value: "drop", label: "不接收消息" },
      ];
      const blockHint = computed(() =>
        blockLevel.value === "drop"
          ? "消息不进上下文、不学风格与记忆、不回复，附图也不会抓取。"
          : "消息仍进上下文（旁听与记录照旧），但不学风格与记忆，也不会回复这个人。",
      );

      return {
        view, detail, loading, detailLoading, saving, error, query, selected, manualOpenid,
        sectionDrafts, activeSection, currentSection, sectionOptions, totalOverrideCount,
        globalDraft, advancedOpen, styleOpen,
        groups, presets, fields, groupSections, coreFields, advancedFields, filtered, isDefault, editable,
        dirtyCount, presetOptions, valueOf, isOverridden, observingBadge,
        selfTune, selfTuneLevels, selfTuneHistory, selfTuneCanReset, joinScoreItems,
        activeTab, blockInput, blockLevel, blocking, blockedUsers, blockLevelOptions, blockHint, BLOCK_LABELS,
        load, refresh, loadMembership, selectGroup, saveGroupConfig, saveGlobalAmbient, resetGlobalAmbient,
        resetGroupConfig, resetSelfTune, toggleField, setField, setPreset, setActivePreset, resetArchive,
        deleteGroup, addBlocked, setBlockedLevel, removeBlocked, shortUser,
        addManualGroup, avatarText, info, botState, infoTags, fmtJoined,
        styleInfo, styleSurface, styleTraits, notes, levelPercent, levelGap,
        S,
      };
    },
    template: `
      <div class="gm-shell">
        <aside class="gm-side">
          <div class="gm-side-head">
            <n-input v-model:value="query" size="small" placeholder="搜索群名或 openid" clearable />
            <n-button quaternary size="small" :loading="loading" @click="refresh">刷新</n-button>
          </div>

          <div class="list-scroll gm-list">
            <div
              class="gm-item"
              :class="{ 'is-active': isDefault }"
              role="button"
              tabindex="0"
              :aria-current="isDefault ? 'true' : undefined"
              @click="selectGroup('')"
              @keydown.enter.prevent="selectGroup('')"
              @keydown.space.prevent="selectGroup('')"
            >
              <div class="gm-avatar is-default">默</div>
              <div class="gm-item-main">
                <div class="gm-item-row">
                  <span class="gm-item-title">所有群 · 默认</span>
                </div>
                <div class="gm-item-sub">没单独设置的群都按这里</div>
              </div>
            </div>

            <div
              v-for="group in filtered"
              :key="group.id"
              class="gm-item"
              :class="{ 'is-active': group.id === selected, 'is-left': group.in_group === false }"
              role="button"
              tabindex="0"
              :aria-current="group.id === selected ? 'true' : undefined"
              :title="group.in_group === false ? '机器人已不在这个群' : ''"
              @click="selectGroup(group.id)"
              @keydown.enter.prevent="selectGroup(group.id)"
              @keydown.space.prevent="selectGroup(group.id)"
            >
              <div class="gm-avatar" :class="{ 'is-left': group.in_group === false }">{{ avatarText(group.id) }}</div>
              <div class="gm-item-main">
                <div class="gm-item-row">
                  <span class="gm-item-title truncate">{{ S.groupLabel(group.id) }}</span>
                  <n-tag v-if="group.in_group === false" size="tiny" type="error" :bordered="false">已退群</n-tag>
                  <n-tag
                    v-else-if="observingBadge(group.observing)"
                    size="tiny"
                    :type="observingBadge(group.observing).type"
                    :bordered="false"
                  >{{ observingBadge(group.observing).label }}</n-tag>
                  <n-tag v-if="group.in_group !== false && group.override_count" size="tiny" :bordered="false" type="info">
                    {{ group.override_count }}
                  </n-tag>
                </div>
                <div class="gm-item-sub">
                  <span v-if="group.in_group === false" class="gm-left-note">机器人已不在群内</span>
                  <template v-else>
                    <span>{{ group.preset ? group.preset_name : '默认组合' }}</span>
                    <span v-if="group.messages"> · {{ S.fmtNumber(group.messages) }} 条</span>
                  </template>
                </div>
              </div>
            </div>

            <div v-if="query && !filtered.length" class="empty-line" style="margin-top: 10px">没有匹配的群</div>
          </div>

          <div class="gm-add">
            <n-input v-model:value="manualOpenid" size="tiny" placeholder="手填群 openid" @keyup.enter="addManualGroup" />
            <n-button size="tiny" secondary :disabled="!manualOpenid.trim()" @click="addManualGroup">打开</n-button>
          </div>
        </aside>

        <section class="gm-main">
          <n-alert v-if="error" type="error" :bordered="false">{{ error }}</n-alert>

          <!-- 所有群：只放全局默认，单个群的覆盖在右边各自的详情里 -->
          <div v-if="isDefault" class="stack">
            <n-card size="small" title="全局默认">
              <template #header-extra>
                <span class="muted" style="font-size: 11.5px">没单独设置的群按这里生效</span>
              </template>
              <div class="stack">
                <div class="row" style="gap: 10px; align-items: flex-end; flex-wrap: wrap">
                  <div style="min-width: 240px; flex: 1; max-width: 360px">
                    <div class="muted" style="font-size: 11.5px; margin-bottom: 4px">默认模型组合</div>
                    <n-select
                      size="small"
                      :value="view?.active || ''"
                      :options="[{ value: '', label: '不指定：直接用默认模型' }, ...presets.map((item) => ({ value: item.id, label: item.name || item.id }))]"
                      @update:value="setActivePreset"
                    />
                  </div>
                  <n-button size="small" :loading="saving" @click="resetGlobalAmbient">撤销改动</n-button>
                  <n-button type="primary" size="small" :loading="saving" :disabled="!dirtyCount" @click="saveGlobalAmbient">
                    保存默认值
                  </n-button>
                </div>

                <n-divider style="margin: 2px 0" />

                <div class="gm-fields">
                  <gm-field
                    v-for="field in fields"
                    :key="field.key"
                    :field="field"
                    :value="valueOf(field)"
                    :toggleable="false"
                    @update:value="(v) => setField(field, v)"
                  />
                </div>

                <div class="muted" style="font-size: 12px">
                  旁听窗口、是否落盘与存档目录在「系统配置 → 旁听存储」；这里只调开口倾向。
                </div>
              </div>
            </n-card>
          </div>

          <!-- 单个群 -->
          <div v-else-if="detail" class="stack">
            <n-card size="small" class="gm-head-card">
              <template #header>
                <div class="gm-head">
                  <div class="gm-avatar is-large" :class="{ 'is-left': detail.in_group === false }">{{ avatarText(selected) }}</div>
                  <div class="gm-head-text">
                    <div class="gm-head-title">{{ S.groupLabel(selected) }}</div>
                    <div class="mono muted" style="font-size: 11px">{{ selected }}</div>
                    <div class="row row-wrap" style="gap: 6px; margin-top: 4px">
                      <n-tag v-if="detail.in_group === false" size="tiny" type="error" :bordered="false">机器人已退群</n-tag>
                      <n-tag
                        v-if="observingBadge(detail.observing)"
                        size="tiny"
                        :type="observingBadge(detail.observing).type"
                        :bordered="false"
                      >{{ observingBadge(detail.observing).label }}</n-tag>
                      <n-tag v-for="tag in infoTags" :key="tag.label" size="tiny" :type="tag.type" :bordered="false">
                        {{ tag.label }}
                      </n-tag>
                    </div>
                  </div>
                </div>
              </template>
              <template #header-extra>
                <div class="row" style="gap: 8px">
                  <n-popconfirm @positive-click="deleteGroup">
                    <template #trigger>
                      <n-button size="tiny" quaternary type="error">删除这个群</n-button>
                    </template>
                    删除后不可撤销：模型绑定、分群覆盖、群风格、群记忆与屏蔽名单都会一起清掉。
                  </n-popconfirm>
                  <n-button quaternary size="tiny" :loading="detailLoading" @click="refresh">刷新</n-button>
                </div>
              </template>

              <n-alert
                v-if="detail.in_group === false"
                type="error"
                :bordered="false"
                title="机器人已不在这个群"
                style="margin-bottom: 10px"
              >
                <div class="row-between" style="gap: 12px; align-items: center; flex-wrap: wrap">
                  <div style="min-width: 0">
                    <div style="font-size: 12.5px">
                      它收不到这里的消息，也不会再回复。可以删掉这个群：解绑模型组合，并清掉分群覆盖、群风格、群记忆与屏蔽名单。
                    </div>
                    <div v-if="detail.info_error" class="mono" style="font-size: 11px; margin-top: 4px; opacity: .8">
                      {{ detail.info_error }}
                    </div>
                  </div>
                  <n-popconfirm @positive-click="deleteGroup">
                    <template #trigger>
                      <n-button size="small" type="error" secondary>删除这个群</n-button>
                    </template>
                    删除后不可撤销：模型绑定、分群覆盖、群风格、群记忆与屏蔽名单都会一起清掉。
                  </n-popconfirm>
                </div>
              </n-alert>

              <!-- 已退群时原因已经在红条里，不再重复一条黄条 -->
              <n-alert
                v-if="detail.info_error && detail.in_group !== false"
                type="warning"
                :bordered="false"
                style="margin-bottom: 10px"
              >
                {{ detail.info_error }}
              </n-alert>

              <dl class="kv-list kv-compact">
                <dt>群名称</dt><dd>{{ info.name || '—' }}</dd>
                <dt>成员数</dt><dd>{{ info.member_num ?? '—' }}</dd>
                <dt>分类</dt><dd>{{ info.class_text || '—' }}</dd>
                <dt>简介</dt><dd>{{ info.memo || '—' }}</dd>
                <dt>标签</dt>
                <dd>
                  <template v-if="info.tags && info.tags.length">
                    <n-tag v-for="tag in info.tags" :key="tag" size="tiny" :bordered="false" style="margin-right: 4px">{{ tag }}</n-tag>
                  </template>
                  <span v-else>—</span>
                </dd>
                <dt>入群时间</dt><dd>{{ fmtJoined(botState.joined_at) }}</dd>
              </dl>
            </n-card>

            <n-card size="small" class="gm-tabs-card">
              <n-tabs v-model:value="activeTab" type="line" animated pane-style="padding-top: 14px">
                <n-tab-pane name="join">
                  <template #tab>
                    <span>分群配置</span><n-tag v-if="dirtyCount" size="tiny" type="warning" :bordered="false" style="margin-left: 6px">{{ dirtyCount }}</n-tag>
                  </template>

                  <div class="stack">
                    <div class="row-between" style="gap: 12px; align-items: flex-end; flex-wrap: wrap">
                      <div style="min-width: 220px; flex: 1; max-width: 360px">
                        <div class="muted" style="font-size: 11.5px; margin-bottom: 4px">模型组合</div>
                        <n-select
                          size="small"
                          :value="detail.preset || ''"
                          :options="presetOptions()"
                          :loading="saving"
                          @update:value="setPreset"
                        />
                      </div>
                      <span class="muted" style="font-size: 11.5px">调用失败由链尾默认模型接手</span>
                    </div>

                    <div v-if="groupSections.length > 1" class="row-between" style="gap: 12px; align-items: flex-end; flex-wrap: wrap">
                      <div style="min-width: 220px; flex: 1; max-width: 360px">
                        <div class="muted" style="font-size: 11.5px; margin-bottom: 4px">配置段</div>
                        <n-select
                          v-model:value="activeSection"
                          size="small"
                          :options="sectionOptions"
                        />
                      </div>
                      <span class="muted" style="font-size: 11.5px">共 {{ totalOverrideCount }} 项分群覆盖</span>
                    </div>

                    <n-alert v-if="!editable" type="warning" :bordered="false">
                      分群配置未就绪（救援模式或没装配接话组件），现在只能看全局值。
                    </n-alert>

                    <div
                      v-if="currentSection?.id === 'ambient' && (selfTune.enabled || selfTuneCanReset)"
                      class="surface-grid"
                      style="padding: 10px 12px; border: 1px solid var(--line); border-radius: 8px; display: block"
                    >
                      <div class="row-between" style="gap: 8px; align-items: center; flex-wrap: wrap">
                        <div class="row" style="gap: 6px; align-items: center; flex-wrap: wrap">
                          <span style="font-weight: 600; font-size: 12.5px">工具自调节状态</span>
                          <n-tag size="tiny" :bordered="false" :type="selfTune.enabled ? 'success' : 'default'">
                            {{ selfTune.enabled ? '已开启' : '未开启' }}
                          </n-tag>
                          <n-tag v-for="item in selfTuneLevels" :key="item.key" size="tiny" :bordered="false">
                            {{ item.label }} {{ item.value }}
                          </n-tag>
                        </div>
                        <n-popconfirm v-if="selfTuneCanReset" @positive-click="resetSelfTune">
                          <template #trigger>
                            <n-button size="tiny" secondary type="warning" :loading="saving">撤销自动调节</n-button>
                          </template>
                          只清除工具写入的调节参数，保留其余手工配置？
                        </n-popconfirm>
                      </div>
                      <div v-if="selfTuneHistory.length" class="muted" style="font-size: 11.5px; margin-top: 6px">
                        最近记录：<span v-for="(entry, idx) in selfTuneHistory" :key="idx" style="margin-right: 10px">{{ entry.action || 'set' }} · {{ entry.reason || '无说明' }}</span>
                      </div>
                    </div>

                    <div class="gm-fields">
                      <gm-field
                        v-for="field in coreFields"
                        :key="currentSection.id + '.' + field.key"
                        :field="field"
                        :value="valueOf(field)"
                        :overridden="isOverridden(field)"
                        @toggle="toggleField(field)"
                        @update:value="(v) => setField(field, v)"
                      />
                    </div>

                    <div v-if="advancedFields.length" class="advanced-block" style="margin-top: 4px">
                      <button class="advanced-toggle" type="button" :aria-expanded="String(advancedOpen)" @click="advancedOpen = !advancedOpen">
                        <span class="caret" :class="{ 'is-open': advancedOpen }">›</span>
                        更多参数<span class="advanced-count">{{ advancedFields.length }}</span>
                      </button>
                      <div v-show="advancedOpen" class="gm-fields" style="margin-top: 8px">
                        <gm-field
                          v-for="field in advancedFields"
                          :key="currentSection.id + '.' + field.key"
                          :field="field"
                          :value="valueOf(field)"
                          :overridden="isOverridden(field)"
                          @toggle="toggleField(field)"
                          @update:value="(v) => setField(field, v)"
                        />
                      </div>
                    </div>

                    <div class="gm-tab-actions">
                      <n-tag size="tiny" :bordered="false" :type="totalOverrideCount ? 'info' : 'default'">
                        {{ totalOverrideCount ? totalOverrideCount + ' 项覆盖' : '全部继承全局' }}
                      </n-tag>
                      <n-popconfirm @positive-click="resetGroupConfig">
                        <template #trigger>
                          <n-button size="small" quaternary>恢复全部继承</n-button>
                        </template>
                        清掉这个群的全部覆盖？之后它重新跟随全局默认。
                      </n-popconfirm>
                      <n-button type="primary" size="small" :loading="saving" :disabled="!dirtyCount || !editable" @click="saveGroupConfig">
                        保存本群配置
                      </n-button>
                    </div>
                  </div>
                </n-tab-pane>

                <n-tab-pane name="style">
                  <template #tab>
                    <span>群风格</span>
                    <n-tag v-if="styleInfo.level_text" size="tiny" :bordered="false" :type="styleInfo.level >= 2 ? 'success' : styleInfo.level === 1 ? 'info' : 'default'" style="margin-left: 6px">
                      {{ styleInfo.level_text }}
                    </n-tag>
                  </template>

                  <div class="stack">
                    <div class="row-between" style="gap: 12px; align-items: center; flex-wrap: wrap">
                      <span class="muted" style="font-size: 12px">
                        观察 {{ S.fmtNumber(styleInfo.messages_seen || 0) }} 条 · 归纳 {{ styleInfo.distilled || 0 }} 次
                        <template v-if="styleInfo.inflight"> · 归纳中</template>
                      </span>
                      <n-popconfirm @positive-click="resetArchive('style')">
                        <template #trigger><n-button size="tiny" quaternary type="error">忘掉风格</n-button></template>
                        清空这个群学到的风格？等价于群里发 /style reset，不可撤销。
                      </n-popconfirm>
                    </div>

                    <div v-if="!styleInfo.messages_seen" class="empty-line">
                      还没学到风格：观察期满（默认 {{ view?.style?.config?.min_messages ?? '若干' }} 条）后才会形成档案。
                    </div>
                    <template v-else>
                      <dl class="kv-list kv-compact">
                        <dt>消息</dt><dd>{{ S.fmtNumber(styleInfo.messages_seen) }} 条</dd>
                        <dt>归纳</dt><dd>{{ styleInfo.distilled }} 次</dd>
                        <dt>档位</dt><dd>{{ styleInfo.level_text }}（{{ styleInfo.level }}/2）</dd>
                        <dt>更新时间</dt><dd>{{ styleInfo.updated_at ? S.fmtClock(styleInfo.updated_at) : '—' }}</dd>
                        <template v-if="styleInfo.pending">
                          <dt>待归纳</dt><dd>{{ styleInfo.pending }} 条</dd>
                        </template>
                      </dl>

                      <div class="level-progress">
                        <n-progress
                          type="line"
                          :percentage="levelPercent"
                          :height="8"
                          :show-indicator="false"
                          :color="styleInfo.level >= 2 ? 'var(--mint)' : 'var(--accent)'"
                        />
                        <div class="muted" style="font-size: 11.5px">
                          <span v-if="styleInfo.level >= 2">已到最高档：称呼与口癖都会进注入块</span>
                          <span v-else>
                            {{ levelGap || '继续观察中' }}（{{ styleInfo.messages_seen }} / {{ styleInfo.level === 0 ? (view?.style?.config?.min_messages ?? '—') : (view?.style?.config?.full_after_messages ?? '—') }} 条）
                          </span>
                        </div>
                      </div>

                      <div>
                        <div class="gm-subhead">表层统计</div>
                        <div v-if="!styleSurface.length" class="empty-line">还没有统计：观察期的消息不进表层。</div>
                        <div v-else class="surface-grid">
                          <div v-for="row in styleSurface" :key="row.label">
                            <span class="muted" style="font-size: 11px; display: block">{{ row.label }}</span>
                            <span class="mono">{{ row.value }}</span>
                          </div>
                        </div>
                      </div>

                      <div>
                        <div class="gm-subhead">特征权重</div>
                        <div class="stack" style="gap: 8px">
                          <div v-for="bucket in styleTraits" :key="bucket.key">
                            <div class="muted" style="font-size: 11.5px; margin-bottom: 4px">{{ bucket.label }}</div>
                            <div class="trait-row">
                              <n-tag v-for="item in bucket.items" :key="item.value" size="small" :bordered="false">
                                {{ item.value }}<span class="trait-weight">{{ item.weight }}</span>
                              </n-tag>
                            </div>
                          </div>
                          <div v-if="!styleTraits.length" class="muted" style="font-size: 12px">还没有稳定特征：需要连续多轮出现才会进权重表。</div>
                        </div>
                      </div>

                      <div v-if="joinScoreItems.length">
                        <div class="gm-subhead">接话信号学习</div>
                        <div class="surface-grid">
                          <div v-for="item in joinScoreItems" :key="item.signal">
                            <span class="muted" style="font-size: 11px; display: block">
                              {{ item.label }} · 样本 {{ item.inviting_count || 0 }}/{{ item.sample_count || 0 }}
                            </span>
                            <span class="mono">
                              {{ Number(item.group_bonus) >= 0 ? '+' : '' }}{{ Number(item.group_bonus || 0).toFixed(2) }}
                              （默认 {{ Number(item.default_bonus || 0).toFixed(2) }}）
                            </span>
                          </div>
                        </div>
                      </div>

                      <div>
                        <div class="gm-subhead">
                          此刻会注入的那段文本
                          <span class="muted" style="font-weight: 400; font-size: 11px">「为什么它说话变味了」看这里</span>
                        </div>
                        <pre class="code-block tall">{{ styleInfo.block || '（观察期不注入）' }}</pre>
                      </div>
                    </template>
                  </div>
                </n-tab-pane>

                <n-tab-pane name="kb">
                  <template #tab>
                    <span>群知识库</span>
                    <n-tag v-if="notes.length" size="tiny" :bordered="false" style="margin-left: 6px">{{ notes.length }}</n-tag>
                  </template>

                  <div class="stack">
                    <div class="row-between" style="gap: 12px; align-items: center; flex-wrap: wrap">
                      <span class="muted" style="font-size: 12px">
                        {{ notes.length }} 条记忆 · 观察 {{ S.fmtNumber(detail?.kb?.group?.messages_seen || 0) }} 条
                      </span>
                      <n-popconfirm @positive-click="resetArchive('kb')">
                        <template #trigger><n-button size="tiny" quaternary type="error">忘掉这个群</n-button></template>
                        清空这个群的全部记忆？等价于群里发 /memory reset，不可撤销。
                      </n-popconfirm>
                    </div>

                    <div v-if="!notes.length" class="empty-line">
                      这个群还没有归纳出记忆。一段对话至少 {{ view?.kb?.config?.min_messages ?? '若干' }} 条才会总结出一条。
                    </div>
                    <div v-else class="stack" style="gap: 10px">
                      <div v-for="note in notes" :key="note.note_id" class="note-card">
                        <div class="row-between">
                          <div style="font-weight: 600; font-size: 13px">{{ note.title || '（无标题）' }}</div>
                          <span class="muted" style="font-size: 11px">
                            {{ S.fmtClock(note.start_at) }}<template v-if="note.end_at"> — {{ S.fmtClock(note.end_at) }}</template>
                          </span>
                        </div>
                        <div style="margin-top: 5px; font-size: 12.5px">{{ note.summary }}</div>
                        <ul v-if="note.points && note.points.length" class="note-points">
                          <li v-for="(point, index) in note.points" :key="index">{{ point }}</li>
                        </ul>
                        <div class="row row-wrap" style="margin-top: 6px; gap: 6px; align-items: center">
                          <n-tag v-for="word in note.keywords || []" :key="word" size="tiny" :bordered="false">{{ word }}</n-tag>
                          <span v-if="note.speakers && note.speakers.length" class="muted" style="font-size: 11px">
                            发言者 {{ note.speakers.join('、') }}
                          </span>
                          <span v-if="note.messages" class="muted" style="font-size: 11px">覆盖 {{ note.messages }} 条</span>
                        </div>
                      </div>
                    </div>
                  </div>
                </n-tab-pane>

                <n-tab-pane name="blocked">
                  <template #tab>
                    <span>用户屏蔽</span>
                    <n-tag v-if="blockedUsers.length" size="tiny" type="error" :bordered="false" style="margin-left: 6px">{{ blockedUsers.length }}</n-tag>
                  </template>

                  <div class="stack">
                    <div class="gm-block-intro">
                      <div><code class="mono">接收但不回应</code>：消息仍进上下文，但这个人永远不会得到回复，也不参与风格与记忆的学习。</div>
                      <div><code class="mono">不接收消息</code>：消息不进上下文、不学习、不回复，附图也不会抓取。</div>
                    </div>

                    <div class="gm-block-form">
                      <n-input
                        v-model:value="blockInput"
                        size="small"
                        placeholder="群成员 openid（回复记录里的 user_id）"
                        clearable
                        @keyup.enter="addBlocked"
                      />
                      <n-select
                        v-model:value="blockLevel"
                        size="small"
                        :options="blockLevelOptions"
                        style="width: 150px"
                      />
                      <n-button type="primary" size="small" :loading="blocking" :disabled="!blockInput.trim()" @click="addBlocked">
                        添加
                      </n-button>
                    </div>
                    <div class="muted" style="font-size: 11.5px">{{ blockHint }}</div>

                    <div v-if="!blockedUsers.length" class="empty-line">
                      还没有屏蔽任何人。被屏蔽的人不会收到回复，也不会出现在风格与记忆里。
                    </div>
                    <div v-else class="stack" style="gap: 8px">
                      <div v-for="user in blockedUsers" :key="user.user_id" class="gm-block-row">
                        <div class="gm-block-id">
                          <span class="mono" :title="user.user_id">{{ shortUser(user.user_id) }}</span>
                          <span class="muted">加入于 {{ S.fmtClock(user.added_at) }}</span>
                        </div>
                        <n-select
                          size="tiny"
                          :value="user.level"
                          :options="blockLevelOptions"
                          :loading="blocking"
                          style="width: 140px"
                          @update:value="(v) => setBlockedLevel(user.user_id, v)"
                        />
                        <n-button size="tiny" quaternary type="error" :loading="blocking" @click="removeBlocked(user.user_id)">
                          移除
                        </n-button>
                      </div>
                    </div>
                  </div>
                </n-tab-pane>
              </n-tabs>
            </n-card>
          </div>

          <div v-else-if="detailLoading" class="empty-line" style="padding: 40px 0">读取这个群…</div>
          <div v-else class="empty-line">选一个群</div>
        </section>
      </div>
    `,
  };

  S.views = S.views || {};
  S.views.groups = StGroupsView;
})();
