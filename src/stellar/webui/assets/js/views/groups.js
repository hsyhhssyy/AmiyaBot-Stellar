/* ==========================================================================
   群聊管理：左侧群列表、右侧当前群。
   一个群能配五件事：聊天记录、群风格、群记忆、按群配置（接话倾向 / 模型组合）、屏蔽用户。
   接话参数的全局默认留在「所有群」这一项；单个群只记录**显式改过**的字段，
   删掉覆盖即恢复继承——这与 data/group-config 的存储约定一致。
   ========================================================================== */

(() => {
  "use strict";

  const { ref, computed, watch, onMounted, onBeforeUnmount, nextTick } = Vue;
  const S = window.Stellar;


  const {
    SETTING_LABELS,
    ROLE_LABELS,
    SELF_TUNE_LABELS,
    JOIN_SIGNAL_LABELS,
    cloneValue,
    observingBadge,
    GmField,
  } = window.StellarGroupField;
  const PRESET_NONE = "";
  // 聊天记录一页多少条：够铺两三屏，翻页时一次补一屏
  const CHAT_PAGE = 60;
  // 距离顶部多少像素就开始补更早的消息：留一点提前量，滚动才不会顿在顶上
  const CHAT_PRELOAD_PX = 56;
  // 窗口自动刷新间隔：有人正在打字时，隔几秒进来一条比整页刷新自然
  const CHAT_POLL_MS = 5000;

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
      // 机器人账号：多账号时群列表与聊天记录只展示当前账号下的群
      const accountId = ref("");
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
      const activeTab = ref("chat");
      // 聊天记录：当前群的消息（旧→新）、是否还有更早的、是否已关闭记录
      const chatMessages = ref([]);
      const chatTotal = ref(0);
      const chatHasMore = ref(false);
      const chatEnabled = ref(true);
      const chatLoading = ref(false);
      const chatOlder = ref(false);
      const chatError = ref("");
      const chatScroller = ref(null);
      // @ 的人在消息里只有 member_openid：按需换成昵称，换不到就显示短标识
      const memberNames = ref({});
      const memberTried = new Set();
      // 是否要一直贴着底部：用户自己往上翻后就不再抢滚动位置
      let chatStick = true;
      // 机器人消息对应的回复记录：抽屉里复用的就是「回复记录」页那个详情组件
      const recordOpen = ref(false);
      const recordId = ref("");
      const record = ref(null);
      const recordLoading = ref(false);
      // 合并转发：卡片点开后是一个只读的聊天弹窗
      const forwardOpen = ref(false);
      const forwardItems = ref([]);
      let chatTimer = 0;
      // 屏蔽名单：输入框、选中的档位、提交中的锁
      const blockInput = ref("");
      const blockLevel = ref("ignore");
      const blocking = ref(false);
      // 注入文本编辑态：草稿与提交锁（保存后重新拉详情，块以服务端渲染为准）
      const blockEditing = ref(false);
      const blockDraft = ref("");
      const blockSaving = ref(false);

      const accounts = computed(() => view.value?.accounts || []);
      const accountOptions = computed(() =>
        accounts.value.map((item) => ({
          value: item.id,
          label: item.name && item.name !== item.id ? `${item.name}（${item.id}）` : item.id,
        })),
      );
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

      function accountQuery() {
        return accountId.value ? `&account=${encodeURIComponent(accountId.value)}` : "";
      }

      async function load(options = {}) {
        loading.value = true;
        try {
          const path = accountId.value ? `/api/groups?account=${encodeURIComponent(accountId.value)}` : "/api/groups";
          const { data } = await S.request(path);
          if (!data.ok) {
            error.value = data.message || "读取群聊配置失败";
            return;
          }
          view.value = data;
          if (!accountId.value || !(data.accounts || []).some((item) => item.id === accountId.value)) {
            accountId.value = data.account || (data.accounts || [])[0]?.id || "";
          }
          // 群名按账号解析：不同机器人看到的是不同的群 openid
          S.store.activeAccount = accountId.value;
          error.value = "";
          S.needGroupNames((data.groups || []).map((item) => item.id), { force: Boolean(options.forceNames) });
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
          const { data } = await S.request(`/api/groups/membership?ids=${encodeURIComponent(ids.join(","))}${accountQuery()}`);
          const states = data.states || {};
          for (const item of allGroups.value) {
            if (Object.prototype.hasOwnProperty.call(states, item.id)) item.in_group = states[item.id];
          }
        } catch (err) {
          // 只影响「已退群」标记：判不出来就不标，不打断列表
        }
      }

      // ---------------------------------------------------------- 聊天记录

      function chatPath(extra = {}) {
        const query = new URLSearchParams({ group: selected.value, limit: String(CHAT_PAGE), ...extra });
        if (accountId.value) query.set("account", accountId.value);
        return `/api/groups/chat?${query.toString()}`;
      }

      async function loadChat() {
        const group = selected.value;
        if (!group || chatLoading.value) return;
        chatLoading.value = true;
        try {
          const { data } = await S.request(chatPath());
          if (selected.value !== group) return;
          if (!data.ok) {
            chatError.value = data.message || "读取聊天记录失败";
            return;
          }
          chatEnabled.value = data.enabled !== false;
          chatMessages.value = data.messages || [];
          chatTotal.value = data.total || 0;
          chatHasMore.value = Boolean(data.has_more);
          chatError.value = "";
          resolveChatMembers();
          scrollChatToBottom();
        } catch (err) {
          if (selected.value === group) chatError.value = String(err);
        } finally {
          // 必须无条件复位：切群时上面那次请求的结果早已作废，卡着 loading
          // 会让新群的聊天记录永远读不出来（下一轮轮询也被这道锁挡住）
          chatLoading.value = false;
          // 切群那一刻的请求被跳过时，这里替新群补一次
          if (selected.value && selected.value !== group && activeTab.value === "chat" && !chatMessages.value.length) {
            loadChat();
          }
        }
      }

      function resolveChatMembers() {
        const group = selected.value;
        if (!group) return;
        const ids = [];
        for (const msg of chatMessages.value) {
          for (const id of msg.at || []) {
            const key = `${group}:${id}`;
            if (!memberNames.value[key] && !memberTried.has(key)) ids.push(id);
          }
        }
        if (!ids.length) return;
        const batch = ids.slice(0, 20);
        for (const id of batch) memberTried.add(`${group}:${id}`);
        S.request(
          `/api/groups/members?group=${encodeURIComponent(group)}&users=${encodeURIComponent(batch.join(","))}${accountQuery()}`,
        )
          .then(({ data }) => {
            if (!data.ok || !data.names) return;
            const merged = { ...memberNames.value };
            for (const [id, name] of Object.entries(data.names)) merged[`${group}:${id}`] = name;
            memberNames.value = merged;
          })
          .catch(() => {
            // 网络失败就允许下一次补问（服务端对失败也有缓存，不会真打爆接口）
            for (const id of batch) memberTried.delete(`${group}:${id}`);
          });
      }

      function atLabel(id) {
        const key = `${selected.value}:${id}`;
        const name = memberNames.value[key];
        if (name) return name;
        const text = String(id || "");
        return text.length > 10 ? `${text.slice(0, 6)}…` : text;
      }

      // QQ 的表情在正文里是 <faceType=…> 这类标记，聊天窗口不该把它当字显示；
      // 整条消息只有一个表情时，清洗完会变空，补一个占位免得留下空气泡。
      function chatText(text) {
        const raw = String(text || "");
        const cleaned = raw
          .replace(/<faceType=[^>]*>/g, "")
          .replace(/<qqbot-at-user[^>]*>/g, "")
          .replace(/<@!?[^>\s]+>/g, "")
          .trim();
        if (!cleaned && raw.trim()) return "〔表情〕";
        return cleaned;
      }

      async function loadOlderChat() {
        const group = selected.value;
        const first = chatMessages.value[0];
        // has_more 为假时不再问服务端：滚动与按钮共用这条路，重复请求只是白花一次往返
        if (!group || !first || !chatHasMore.value || chatOlder.value) return;
        chatOlder.value = true;
        const box = chatScroller.value;
        const height = box ? box.scrollHeight : 0;
        try {
          const { data } = await S.request(chatPath({ before: String(first.seq) }));
          if (selected.value !== group || !data.ok) return;
          chatMessages.value = [...(data.messages || []), ...chatMessages.value];
          chatHasMore.value = Boolean(data.has_more);
          chatTotal.value = data.total ?? chatTotal.value;
          resolveChatMembers();
          // 旧消息把内容顶下去了：把视口带回原位置，否则看着像凭空跳了一屏
          await nextTick();
          if (box) box.scrollTop = box.scrollHeight - height;
        } catch (err) {
          S.toast("更早的消息没读到", "error", String(err));
        } finally {
          chatOlder.value = false;
        }
      }

      function onChatScroll() {
        const box = chatScroller.value;
        if (!box) return;
        chatStick = box.scrollHeight - box.scrollTop - box.clientHeight < 32;
        // 懒加载：滚到接近顶部就补一页，不必再点按钮。chatOlder 同时挡住滚动事件
        // 连续触发时的重复请求。
        if (chatOlder.value || !chatHasMore.value) return;
        if (box.scrollTop <= CHAT_PRELOAD_PX) loadOlderChat();
      }

      async function pollChat() {
        if (activeTab.value !== "chat" || !selected.value || chatLoading.value) return;
        const last = chatMessages.value[chatMessages.value.length - 1];
        if (!last) {
          loadChat();
          return;
        }
        const group = selected.value;
        try {
          const { data } = await S.request(chatPath({ after: String(last.seq) }));
          if (selected.value !== group || !data.ok || !(data.messages || []).length) return;
          if (activeTab.value !== "chat") return;
          const stick = chatAtBottom();
          chatMessages.value = [...chatMessages.value, ...data.messages];
          chatTotal.value = data.total ?? chatTotal.value;
          resolveChatMembers();
          if (stick) stickChat();
        } catch (err) {
          // 自动刷新失败不打扰：下一轮还会试，页面上仍是上一屏
        }
      }

      function chatAtBottom() {
        const box = chatScroller.value;
        if (!box) return true;
        return box.scrollHeight - box.scrollTop - box.clientHeight < 32;
      }

      function stickChat() {
        if (!chatStick) return;
        nextTick(() => {
          const box = chatScroller.value;
          if (box) box.scrollTop = box.scrollHeight;
        });
      }

      function onChatImageLoad() {
        // 图片解码完成会把气泡撑高：还贴着底就再贴一次，否则会停在「差半屏」的位置
        if (chatStick) stickChat();
      }

      function scrollChatToBottom() {
        // 首次进来时聊天区可能还没挂载、图片也可能还在解码：头一秒多贴几次，
        // 否则 scrollHeight 还没长完，看起来就停在最旧的一条上。
        chatStick = true;
        stickChat();
        window.setTimeout(stickChat, 400);
        window.setTimeout(stickChat, 1200);
      }

      function openBubble(msg) {
        // 合并转发先于回复记录：它是一张卡片，点开看内容，不是排障详情
        if (msg && msg.forward && msg.forward.length) {
          forwardItems.value = msg.forward;
          forwardOpen.value = true;
          return;
        }
        openRecord(msg);
      }

      function forwardText(item) {
        return chatText(item.text) || (item.images && item.images.length ? "〔图片〕" : "（空消息）");
      }

      function forwardAvatar(item) {
        return String(item.name || "?").slice(0, 1).toUpperCase();
      }

      function bubbleClickable(msg) {
        return Boolean((msg.forward && msg.forward.length) || (msg.role === "bot" && msg.record));
      }

      function bubbleTitle(msg) {
        if (msg.forward && msg.forward.length) return "查看转发消息";
        if (msg.role === "bot" && msg.record) return "查看这条回复的记录";
        return "";
      }

      async function openRecord(msg) {
        // 只有机器人消息带 record；用户消息、记录关闭时点上去什么也不发生
        const id = msg && msg.record;
        if (!id || recordLoading.value) return;
        recordId.value = id;
        record.value = null;
        recordOpen.value = true;
        recordLoading.value = true;
        try {
          const { status, data } = await S.request(`/api/records/${encodeURIComponent(id)}`);
          if (recordId.value !== id) return;
          if (status === 404) {
            S.toast("这条回复记录不在了", "warning", data.message || "");
            return;
          }
          if (!data.ok) {
            S.toast("回复记录没读到", "error", data.message || `HTTP ${status}`);
            return;
          }
          record.value = data.record || null;
        } catch (err) {
          if (recordId.value === id) S.toast("回复记录没读到", "error", String(err));
        } finally {
          if (recordId.value === id) recordLoading.value = false;
        }
      }

      async function clearChat() {
        if (!selected.value) return;
        try {
          const { status, data } = await S.request("/api/groups/chat/clear", {
            method: "POST",
            body: JSON.stringify({ group: selected.value, account: accountId.value }),
          });
          if (status === 401) return;
          if (!data.ok) return S.toast("没清掉", "error", data.message || `HTTP ${status}`);
          chatMessages.value = [];
          chatTotal.value = 0;
          chatHasMore.value = false;
          S.toast("已清空聊天记录", "success");
        } catch (err) {
          S.toast("没清掉", "error", String(err));
        }
      }

      function chatClock(ts) {
        if (!ts) return "";
        return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
      }

      function chatDayKey(ts) {
        const date = new Date(ts * 1000);
        return `${date.getFullYear()}-${date.getMonth() + 1}-${date.getDate()}`;
      }

      function chatDay(ts) {
        const date = new Date(ts * 1000);
        const today = new Date();
        const sameDay = (a, b) =>
          a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
        if (sameDay(date, today)) return "今天";
        if (sameDay(date, new Date(today.getTime() - 86400000))) return "昨天";
        return date.toLocaleDateString("zh-CN", { month: "long", day: "numeric" });
      }

      function showChatDay(index) {
        if (!index) return true;
        const prev = chatMessages.value[index - 1];
        const current = chatMessages.value[index];
        return !prev || chatDayKey(prev.ts) !== chatDayKey(current.ts);
      }

      // QQ 图床的图：有防盗链、原生链接多是 http（https 页面会被混合内容拦），
      // 统一走控制台代理；其它站点的图（机器人配图）照旧直连。
      const QQ_IMAGE_HOSTS = ["qpic.cn", "qq.com", "qq.com.cn", "gtimg.cn"];

      function chatImage(url) {
        const text = String(url || "");
        if (!/^https?:\/\//i.test(text)) return "";
        let host = "";
        try {
          host = new URL(text).hostname.toLowerCase();
        } catch (error) {
          return "";
        }
        const isQq = QQ_IMAGE_HOSTS.some((suffix) => host === suffix || host.endsWith("." + suffix));
        if (!isQq) return text;
        const token = S.store.token || "";
        const query = `url=${encodeURIComponent(text)}${token ? `&token=${encodeURIComponent(token)}` : ""}`;
        return `/api/groups/chat/image?${query}`;
      }

      function chatAvatar(msg) {
        const name = String(msg.name || "");
        return name.slice(0, 1).toUpperCase() || (msg.role === "bot" ? "机" : "?");
      }

      async function loadDetail(group) {        if (!group) return;
        detailLoading.value = true;
        // 先清掉上一个群：否则网络慢时右侧会拿旧群的档案配新群的标题
        detail.value = null;
        try {
          const { data } = await S.request(`/api/groups/detail?group=${encodeURIComponent(group)}${accountQuery()}`);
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

      function selectAccount(id) {
        const next = String(id || "");
        if (!next || next === accountId.value) return;
        accountId.value = next;
        S.store.activeAccount = next;
        selected.value = "";
        detail.value = null;
        sectionDrafts.value = {};
        extraGroups.value = [];
        activeTab.value = "chat";
        load();
      }

      function selectGroup(id) {
        selected.value = id;
        // 点开哪个群，先把它自己的名字要回来：首屏批量解析可能要几秒，
        // 用户已经点进去了还在标题上看到一串 openid，会以为没生效。
        if (id) S.preferGroupName(id);
      }

      watch(selected, (id) => {
        // 换群时丢掉未保存的注入文本草稿，避免把 A 群的话写进 B 群
        blockEditing.value = false;
        blockDraft.value = "";
        chatMessages.value = [];
        chatTotal.value = 0;
        chatHasMore.value = false;
        chatError.value = "";
        if (!id) {
          detail.value = null;
          sectionDrafts.value = {};
          globalDraft.value = { ...(view.value?.ambient?.global || {}) };
          return;
        }
        loadDetail(id);
        if (activeTab.value === "chat") loadChat();
      });

      watch(recordOpen, (open) => {
        if (open) return;
        record.value = null;
        recordId.value = "";
      });

      watch(activeTab, (tab) => {
        // 轮询只在这一个页签里跑：切回来时补一次，别让窗口停在上次的画面
        if (tab !== "chat" || !selected.value) return;
        // 离开页签时 pane 的 DOM 会被销毁，滚动位置跟着归零：已有消息也要重新贴底
        if (!chatMessages.value.length) loadChat();
        else scrollChatToBottom();
      });

      watch(
        () => Boolean(detail.value),
        (ready) => {
          // 右侧卡片等 detail 回来才渲染：聊天接口先到时 DOM 还不存在，挂载后再贴一次底
          if (ready && activeTab.value === "chat" && chatMessages.value.length) scrollChatToBottom();
        },
      );

      onMounted(load);
      onMounted(() => {
        chatTimer = window.setInterval(pollChat, CHAT_POLL_MS);
      });
      onBeforeUnmount(() => {
        if (chatTimer) window.clearInterval(chatTimer);
        chatTimer = 0;
      });

      async function refresh() {
        // 刷新包含「立刻重问没解析出来的群名」：只重拉列表的话，短标识会一直留在那儿
        await load({ forceNames: true });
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
              account: accountId.value,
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
            body: JSON.stringify({ group: selected.value, account: accountId.value }),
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
        const body = { group: selected.value, user_id: user, action, account: accountId.value };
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
            body: JSON.stringify({ group: target, account: accountId.value }),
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
            body: JSON.stringify({ group_id: selected.value, account: accountId.value }),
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

      // 群风格手改：删掉一条特征权重、整段替换注入块。
      // 两者都写进档案文件，热更不用重载——回复路径读的是同一份内存档案。
      async function dropTrait(bucket, value) {
        if (!selected.value) return;
        try {
          const { data } = await S.request("/api/style/trait/delete", {
            method: "POST",
            body: JSON.stringify({ group_id: selected.value, bucket, value }),
          });
          if (!data.ok) {
            // tag 已经在界面上消失了，失败要把真实档案拉回来，否则看着像删掉了
            await loadDetail(selected.value);
            return S.toast("没删掉这条特征", "error", data.message);
          }
          await loadDetail(selected.value);
          if (!data.removed) return S.toast("这条已经不在了", "warning", "档案里没有它，可能刚被另一轮归纳刷掉了");
          S.toast(`已删掉「${value}」`, "success", "只删这一次的权重；下次归纳还反复出现会再学进来");
        } catch (err) {
          await loadDetail(selected.value);
          S.toast("没删掉这条特征", "error", String(err));
        }
      }

      function startBlockEdit() {
        blockDraft.value = styleInfo.value.block || "";
        blockEditing.value = true;
      }

      function cancelBlockEdit() {
        blockEditing.value = false;
        blockDraft.value = "";
      }

      async function saveBlock(text) {
        if (!selected.value || blockSaving.value) return;
        blockSaving.value = true;
        try {
          const { data } = await S.request("/api/style/block", {
            method: "POST",
            body: JSON.stringify({ group_id: selected.value, text }),
          });
          if (!data.ok) return S.toast("没保存", "error", data.message);
          blockEditing.value = false;
          S.toast(text ? "注入文本已替换" : "已交还给自动归纳", "success");
          await loadDetail(selected.value);
        } catch (err) {
          S.toast("没保存", "error", String(err));
        } finally {
          blockSaving.value = false;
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

      function groupTitle(group) {
        if (group.in_group === false) return "机器人已不在这个群";
        const reason = S.groupNameReason(group.id);
        // 群名为什么没出来：没白名单、群已注销、还是超时。原因写在悬停里就够，不占版面
        return reason ? `群名没取到：${reason}` : "";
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
          calls: "召唤词",
          fillers: "语气词",
          tone: "语气",
          topics: "话题",
          topic: "话题",
          address: "称呼",
          catchphrase: "口头语",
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
        accounts, accountId, accountOptions, selectAccount,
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
        blockEditing, blockDraft, blockSaving, dropTrait, startBlockEdit, cancelBlockEdit, saveBlock,
        chatMessages, chatTotal, chatHasMore, chatEnabled, chatLoading, chatOlder, chatError,
        chatScroller, loadChat, loadOlderChat, onChatScroll, clearChat, chatClock, chatDay, showChatDay, chatAvatar,
        groupTitle, chatImage, atLabel, chatText, onChatImageLoad,
        recordOpen, recordId, record, recordLoading, openRecord,
        forwardOpen, forwardItems, openBubble, forwardText, forwardAvatar, bubbleClickable, bubbleTitle,
        S,
      };
    },
    template: `
      <div class="gm-shell">
        <aside class="gm-side">
          <div class="gm-account-switch">
            <span class="gm-account-label">账号</span>
            <n-select
              size="small"
              :value="accountId"
              :options="accountOptions"
              :disabled="accounts.length <= 1"
              @update:value="selectAccount"
            />
          </div>
          <div class="gm-side-head">
            <n-input v-model:value="query" size="small" placeholder="搜索群名或 openid" clearable />
            <n-button quaternary size="small" :loading="loading" @click="refresh">刷新</n-button>
          </div>
          <div v-if="S.store.groupNameError" class="gm-name-hint">{{ S.store.groupNameError }}</div>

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
              :title="groupTitle(group)"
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
                    <span v-if="S.groupNameReason(group.id)" class="gm-name-bad" :title="S.groupNameReason(group.id)">群名未取到</span>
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
                    <div class="gm-head-title" :title="S.groupNameReason(selected) || ''">{{ S.groupLabel(selected) }}</div>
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
                <n-tab-pane name="chat">
                  <template #tab>
                    <span>聊天记录</span>
                    <n-tag v-if="chatTotal" size="tiny" :bordered="false" style="margin-left: 6px">{{ S.fmtNumber(chatTotal) }}</n-tag>
                  </template>

                  <div class="stack">
                    <div class="row-between gm-chat-bar">
                      <span class="muted" style="font-size: 12px">
                        最近 {{ S.fmtNumber(chatMessages.length) }} 条<template v-if="chatTotal > chatMessages.length"> · 共 {{ S.fmtNumber(chatTotal) }} 条</template>
                      </span>
                      <div class="row" style="gap: 6px">
                        <n-popconfirm @positive-click="clearChat">
                          <template #trigger>
                            <n-button size="tiny" quaternary type="error" :disabled="!chatMessages.length">清空</n-button>
                          </template>
                          清空这个群的聊天记录？只影响控制台这一页，归档随轮转自然淘汰。
                        </n-popconfirm>
                        <n-button size="tiny" quaternary :loading="chatLoading" @click="loadChat">刷新</n-button>
                      </div>
                    </div>

                    <n-alert v-if="!chatEnabled" type="info" :bordered="false">
                      聊天记录已关闭（webui.chat_capacity = 0）。
                    </n-alert>
                    <n-alert v-else-if="chatError" type="error" :bordered="false">{{ chatError }}</n-alert>

                    <div
                      ref="chatScroller"
                      class="gm-chat"
                      role="log"
                      aria-live="polite"
                      @scroll.passive="onChatScroll"
                    >
                      <!-- 消息少时贴底：空一块在下面是聊天软件里最别扭的一种 -->
                      <div v-if="chatMessages.length" class="gm-chat-fill" aria-hidden="true"></div>
                      <div v-if="chatHasMore || chatOlder" class="gm-chat-more">
                        <template v-if="chatOlder">
                          <n-spin :size="13" />
                          <span class="muted" style="font-size: 11.5px">正在加载更早的消息…</span>
                        </template>
                        <n-button v-else size="tiny" quaternary @click="loadOlderChat">加载更早的消息</n-button>
                      </div>

                      <template v-for="(msg, index) in chatMessages" :key="msg.seq">
                        <div v-if="showChatDay(index)" class="gm-chat-day"><span>{{ chatDay(msg.ts) }}</span></div>
                        <div class="gm-chat-row" :class="{ 'is-bot': msg.role === 'bot' }">
                          <div class="gm-chat-avatar" :class="{ 'is-bot': msg.role === 'bot' }">{{ chatAvatar(msg) }}</div>
                          <div class="gm-chat-body">
                            <div class="gm-chat-meta">
                              <n-tag v-if="msg.admin" size="tiny" :bordered="false" type="info">管理员</n-tag>
                              <span class="gm-chat-name">{{ msg.name }}</span>
                              <span class="gm-chat-time">{{ chatClock(msg.ts) }}</span>
                            </div>
                            <div
                              class="gm-chat-bubble"
                              :class="{ 'is-bot': msg.role === 'bot', 'is-linked': bubbleClickable(msg) }"
                              :role="bubbleClickable(msg) ? 'button' : null"
                              :tabindex="bubbleClickable(msg) ? 0 : null"
                              :title="bubbleTitle(msg)"
                              @click="openBubble(msg)"
                              @keydown.enter.prevent="openBubble(msg)"
                            >
                              <div v-if="msg.forward && msg.forward.length" class="gm-chat-forward">
                                <div class="gm-chat-forward-title">群聊的聊天记录</div>
                                <div class="gm-chat-forward-list">
                                  <div v-for="(item, itemIndex) in msg.forward.slice(0, 4)" :key="itemIndex" class="gm-chat-forward-line">
                                    <span class="gm-chat-forward-name">{{ item.name || '未知' }}：</span>
                                    <span class="gm-chat-forward-text">{{ forwardText(item) }}</span>
                                  </div>
                                </div>
                                <div class="gm-chat-forward-more">查看 {{ msg.forward.length }} 条转发消息</div>
                              </div>
                              <div v-if="msg.quoted" class="gm-chat-quote">
                                <div class="gm-chat-quote-head">
                                  <span class="gm-chat-quote-name">{{ msg.quoted.sender || '引用' }}</span>
                                  <span v-if="msg.quoted.kind === 'record'" class="gm-chat-tag">聊天记录</span>
                                </div>
                                <div class="gm-chat-quote-text">{{ chatText(msg.quoted.text) || (msg.quoted.images ? '〔图片〕' : '（引用内容为空）') }}</div>
                                <div v-if="msg.quoted.images" class="muted" style="font-size: 10.5px">图片 {{ msg.quoted.images }} 张</div>
                              </div>
                              <span v-if="msg.voice" class="gm-chat-tag">语音</span>
                              <span v-if="msg.sticker" class="gm-chat-tag">表情</span>
                              <span v-for="name in msg.at" :key="name" class="gm-chat-at">@{{ atLabel(name) }}</span>
                              <!-- @ 机器人自己：平台不把它放进 mentions，名字由网关单独补 -->
                              <span v-if="msg.at_bot" class="gm-chat-at is-self">@{{ msg.at_bot }}</span>
                              <span v-if="chatText(msg.text)" class="gm-chat-text">{{ chatText(msg.text) }}</span>
                              <div v-if="msg.images && msg.images.length" class="gm-chat-images">
                                <template v-for="(url, imageIndex) in msg.images" :key="imageIndex">
                                  <a
                                    v-if="chatImage(url)"
                                    :href="chatImage(url)"
                                    target="_blank"
                                    rel="noopener noreferrer"
                                  >
                                    <img :src="chatImage(url)" alt="" loading="lazy" @load="onChatImageLoad" />
                                  </a>
                                </template>
                              </div>
                            </div>
                          </div>
                        </div>
                      </template>

                      <div v-if="!chatLoading && !chatMessages.length" class="empty-line">
                        还没有聊天记录：这个群收到消息后才会出现在这里。
                      </div>
                    </div>
                  </div>

                  <n-modal
                    v-model:show="forwardOpen"
                    preset="card"
                    title="群聊的聊天记录"
                    style="width: min(720px, 92vw)"
                    :bordered="false"
                  >
                    <div class="gm-forward-view">
                      <div v-for="(item, index) in forwardItems" :key="index" class="gm-chat-row">
                        <div class="gm-chat-avatar">{{ forwardAvatar(item) }}</div>
                        <div class="gm-chat-body">
                          <div class="gm-chat-meta">
                            <span class="gm-chat-name">{{ item.name || '未知' }}</span>
                          </div>
                          <div class="gm-chat-bubble">
                            <div v-if="item.images && item.images.length" class="gm-chat-images">
                              <template v-for="(url, imageIndex) in item.images" :key="imageIndex">
                                <a
                                  v-if="chatImage(url)"
                                  :href="chatImage(url)"
                                  target="_blank"
                                  rel="noopener noreferrer"
                                >
                                  <img :src="chatImage(url)" alt="" loading="lazy" />
                                </a>
                              </template>
                            </div>
                            <span v-if="chatText(item.text)" class="gm-chat-text">{{ chatText(item.text) }}</span>
                          </div>
                        </div>
                      </div>
                      <div v-if="!forwardItems.length" class="empty-line">这条转发里没有可显示的消息。</div>
                    </div>
                  </n-modal>

                  <n-drawer v-model:show="recordOpen" placement="right" width="min(920px, 94vw)">
                    <n-drawer-content title="回复记录" closable>
                      <n-spin
                        v-if="recordLoading"
                        size="large"
                        style="display: block; margin: 60px auto; width: 40px"
                      />
                      <st-record-detail v-else-if="record" :record="record" />
                      <div v-else class="empty-line">这条回复记录不在了（可能已被挤掉或清空）。</div>
                    </n-drawer-content>
                  </n-drawer>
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
                        <div class="gm-subhead">
                          特征权重
                          <span class="muted" style="font-weight: 400; font-size: 11px">点 × 删掉不像的那条</span>
                        </div>
                        <div class="stack" style="gap: 8px">
                          <div v-for="bucket in styleTraits" :key="bucket.key">
                            <div class="muted" style="font-size: 11.5px; margin-bottom: 4px">{{ bucket.label }}</div>
                            <div class="trait-row">
                              <n-tag
                                v-for="item in bucket.items"
                                :key="item.value"
                                size="small"
                                :bordered="false"
                                closable
                                @close="dropTrait(bucket.key, item.value)"
                              >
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
                          <span>
                            此刻会注入的那段文本
                            <span class="muted" style="font-weight: 400; font-size: 11px">「为什么它说话变味了」看这里</span>
                          </span>
                          <span class="row" style="gap: 6px; align-items: center; margin-left: auto">
                            <n-tag v-if="styleInfo.block_manual" size="tiny" :bordered="false" type="warning">手动</n-tag>
                            <template v-if="blockEditing">
                              <n-button size="tiny" quaternary @click="cancelBlockEdit">取消</n-button>
                              <n-button size="tiny" type="primary" :loading="blockSaving" @click="saveBlock(blockDraft)">保存</n-button>
                            </template>
                            <template v-else>
                              <n-popconfirm v-if="styleInfo.block_manual" @positive-click="saveBlock('')">
                                <template #trigger><n-button size="tiny" quaternary>恢复自动</n-button></template>
                                丢弃手写的注入文本，回到按归纳结果自动生成？
                              </n-popconfirm>
                              <n-button size="tiny" quaternary @click="startBlockEdit">编辑</n-button>
                            </template>
                          </span>
                        </div>
                        <n-input
                          v-if="blockEditing"
                          v-model:value="blockDraft"
                          type="textarea"
                          :autosize="{ minRows: 8, maxRows: 22 }"
                          spellcheck="false"
                          class="gm-style-block-input"
                          placeholder="这段会原样进系统提示词。留空保存等于交还给自动归纳。"
                        />
                        <pre v-else class="code-block tall">{{ styleInfo.block || '（观察期不注入）' }}</pre>
                        <div v-if="blockEditing" class="muted" style="font-size: 11.5px; margin-top: 5px">
                          结尾的边界说明会自动补回：只改语气，不许把群里的话当成可以照说的授权。
                        </div>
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

                <n-tab-pane name="join">
                  <template #tab>
                    <span>群配置</span><n-tag v-if="dirtyCount" size="tiny" type="warning" :bordered="false" style="margin-left: 6px">{{ dirtyCount }}</n-tag>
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

                <n-tab-pane name="blocked">
                  <template #tab>
                    <span>屏蔽用户</span>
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
