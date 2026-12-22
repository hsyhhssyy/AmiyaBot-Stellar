/* ==========================================================================
   群聊管理单字段控件与通用格式化辅助（在 views/groups.js 之前加载）。
   ========================================================================== */

(() => {
  "use strict";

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
      onLinesUpdate(raw) {
        // 切行放在方法里：写在模板字符串里的正则会被 \r\n 转义成真换行，模板编译直接报错
        const lines = String(raw || "")
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean);
        this.$emit("update:value", lines);
      },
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
            @update:value="onLinesUpdate"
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

  window.StellarGroupField = {
    SETTING_LABELS,
    ROLE_LABELS,
    SELF_TUNE_LABELS,
    JOIN_SIGNAL_LABELS,
    cloneValue,
    observingBadge,
    GmField,
  };
})();
