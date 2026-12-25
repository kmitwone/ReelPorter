/* ReelPorter frontend */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const STORAGE_KEY = "reelporter-options-v1";
  const PARSE_ABORT_MS = 130000;
  // 上千集的剧一次性渲染所有卡片会卡死页面，分批渲染，数字仍按真实总数显示。
  const GRID_PAGE = 120;
  // 单个任务的集数上限（与服务端 MAX_ITEMS_PER_JOB 对应），超过则按批拆分。
  const BATCH_SIZE = 200;
  // 视频库每页条数。文件会无限增长，不能一次全拉。
  const LIB_PAGE = 60;
  // 补拉页数上限（60 × 200 = 12000 条），防止库异常大时把浏览器拖死。
  const MAX_LIB_PAGES = 200;
  // 一次画多少张卡片。条数再多也只是少画几张，总数和全选仍按真实条数走。
  const LIB_RENDER_STEP = 120;
  // 本地解析历史分页与渲染步进，与视频库保持一致。
  const HIST_PAGE = 60;
  const MAX_HIST_PAGES = 200;
  const HIST_RENDER_STEP = 120;

  const ICONS = {
    download: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 7.5v9l8-4.5z" fill="currentColor"/></svg>',
    layer: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 4 8 4.5-8 4.5-8-4.5L12 4Zm-7.5 8L12 16.5 19.5 12M4.5 16 12 20.5 19.5 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    pack: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v10m0 0 3.5-3.5M12 14 8.5 10.5M5 19h14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    trash: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 7h14M9 7V5h6v2m-8 0 1 12h8l1-12M10 10.5v5M14 10.5v5" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    folder: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7.5a2 2 0 0 1 2-2h3.5l2 2H18a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7.5Z" fill="none" stroke="currentColor" stroke-width="1.7"/></svg>',
    file: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v10m0 0 3.5-3.5M12 14l-3.5-3.5M6 18h12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    chevron: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="11" height="12" rx="2" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2" fill="none" stroke="currentColor" stroke-width="1.7"/></svg>',
  };

  const state = {
    view: "download",
    health: null,
    parsed: null,
    selection: new Set(),
    collapsed: new Set(),
    mergeMode: false,
    queue: [],
    parsing: false,
    submitting: false,
    jobs: [],
    files: [],
    libSelection: new Set(),
    jobSelection: new Set(),
    jobExpanded: new Set(),
    renderSig: {},
    settings: { source: "", cookies: "", cookies_tiktok: "", cookies_hongguo: "", proxy: "", download_workers: 2, item_workers: 4, range_connections: 8 },
    pollTimer: null,
    jobRenderTimer: null,
    libRenderTimer: null,
    parseTimer: null,
    gridLimit: 120,
    batchMode: true,
    libQuery: "",
    libSort: "recent",
    libTotal: 0,
    libShow: LIB_RENDER_STEP,
    histItems: [],
    histTotal: 0,
    histSelection: new Set(),
    histQuery: "",
    histSort: "recent",
    histShow: HIST_RENDER_STEP,
  };

  /* ------------------------------ Helpers ------------------------------ */
  async function api(path, options = {}) {
    const init = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    if (options.signal) init.signal = options.signal;
    let resp;
    try {
      resp = await fetch(path, init);
    } catch (err) {
      if (err && err.name === "AbortError") throw err;
      const error = new Error("无法连接本地服务，请确认控制面板进程仍在运行。");
      error.code = "network";
      throw error;
    }
    let data = null;
    try { data = await resp.json(); } catch (_) { /* non-json */ }
    if (!resp.ok) {
      const error = new Error((data && data.error) || `请求失败（${resp.status}）`);
      error.code = data && data.code;
      error.status = resp.status;
      throw error;
    }
    return data;
  }

  function clampWorkers(value) {
    const n = Number.parseInt(value, 10);
    if (!Number.isFinite(n)) return 2;
    return Math.min(6, Math.max(1, n));
  }

  function clampItemWorkers(value) {
    const n = Number.parseInt(value, 10);
    if (!Number.isFinite(n)) return 4;
    return Math.min(16, Math.max(1, n));
  }

  function clampRangeConnections(value) {
    const n = Number.parseInt(value, 10);
    if (!Number.isFinite(n)) return 8;
    return Math.min(16, Math.max(1, n));
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function formatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return `${n} B`;
    if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1073741824) return `${(n / 1048576).toFixed(1)} MB`;
    return `${(n / 1073741824).toFixed(2)} GB`;
  }

  function formatDuration(seconds) {
    const total = Math.round(Number(seconds) || 0);
    if (total <= 0) return "";
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (v) => String(v).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  }

  // 任务耗时：结束后用 finished_at 定格，运行中按当前时间滚动。
  function jobElapsed(job) {
    const started = Number(job.started_at) || 0;
    if (!started) return "";
    const ended = Number(job.finished_at) || 0;
    const running = ["queued", "running", "cancelling"].includes(job.status);
    const seconds = (ended || (running ? Date.now() / 1000 : 0)) - started;
    if (seconds <= 0) return "";
    const text = formatDuration(seconds);
    if (!text) return "";
    return ended ? `耗时 ${text}` : `已用 ${text}`;
  }

  function formatTime(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    const now = new Date();
    const sameDay = d.toDateString() === now.toDateString();
    const hhmm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    if (sameDay) return `今天 ${hhmm}`;
    return `${d.getMonth() + 1}月${d.getDate()}日 ${hhmm}`;
  }

  // 一部剧的真实总集数：平台给的总数优先，至少不小于已加载条数。
  // 上千集的剧列表可能分批加载，但这里返回的数字永远是完整数量。
  function trueEpisodeTotal(parsed) {
    if (!parsed) return 0;
    const declared = Number(parsed.total_episodes) || 0;
    const loaded = (parsed.items || []).length;
    return Math.max(declared, loaded);
  }

  function toast(message, tone = "info") {
    const wrap = $("#toasts");
    const node = el("div", `toast${tone === "error" ? " is-error" : tone === "success" ? " is-success" : ""}`);
    node.textContent = message;
    wrap.appendChild(node);
    setTimeout(() => {
      node.classList.add("is-leaving");
      setTimeout(() => node.remove(), 260);
    }, 3200);
  }

  function options() {
    return {
      source: state.settings.source || "",
      cookies: state.settings.cookies || "",
      cookies_tiktok: state.settings.cookies_tiktok || "",
      cookies_hongguo: state.settings.cookies_hongguo || "",
      proxy: state.settings.proxy || "",
    };
  }

  // 该平台是否已经有可用的登录 Cookie（平台专用优先，通用兜底）
  function hasCookieFor(platform) {
    if (platform === "tiktok") return Boolean(state.settings.cookies_tiktok || state.settings.cookies);
    if (platform === "hongguo") return Boolean(state.settings.cookies_hongguo || state.settings.cookies);
    return Boolean(state.settings.cookies);
  }

  /* ------------------------------ Navigation ------------------------------ */
  const VIEW_LABELS = { download: "获取视频", tasks: "下载任务", library: "视频库", history: "历史记录" };
  function switchView(name) {
    if (!VIEW_LABELS[name]) return;
    state.view = name;
    $$(".nav-btn").forEach((btn) => {
      const active = btn.dataset.view === name;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    $$(".view").forEach((view) => view.classList.toggle("is-active", view.id === `view-${name}`));
    $("#crumbText").textContent = VIEW_LABELS[name];
    window.scrollTo({ top: 0, behavior: "smooth" });
    if (name === "tasks") loadJobs(true);
    if (name === "library") loadFiles(true);
    if (name === "history") loadHistory(true);
  }

  /* ------------------------------ Health & settings ------------------------------ */
  async function loadHealth(showToast = false) {
    try {
      const data = await api("/api/health");
      state.health = data;
      const verEl = $("#curVersion");
      if (verEl) verEl.textContent = data.version ? `v${data.version}` : "-";
      const sideVerEl = $("#sideVersion");
      if (sideVerEl) sideVerEl.textContent = data.version ? `v${data.version}` : "-";
      const eng = data.engine || {};
      const chip = $("#engineChip");
      chip.classList.toggle("is-error", !eng.ready);
      $("#engineLabel").textContent = eng.ready ? "解析引擎已就绪" : "引擎加载失败";
      $("#engineVersion").textContent = eng.version ? `videodl v${eng.version} · ${eng.platforms.length + eng.common_sources.length} 个解析源` : "请查看解析设置";
      populateSourceOptions();
      renderEnv();
      if (showToast) toast("引擎状态已刷新", "success");
    } catch (err) {
      $("#engineChip").classList.add("is-error");
      $("#engineLabel").textContent = "无法连接本地服务";
      $("#engineVersion").textContent = "请检查终端进程";
    }
  }

  function populateSourceOptions() {
    const select = $("#optSource");
    const eng = state.health && state.health.engine;
    if (!eng || !eng.ready) return;
    const current = state.settings.source || "";
    select.innerHTML = "";
    select.appendChild(new Option("自动匹配（平台专用 → 通用解析）", ""));
    const group1 = document.createElement("optgroup");
    group1.label = "平台专用解析器";
    (eng.platforms || []).forEach((p) => group1.appendChild(new Option(`${p.label} · ${p.id}`, p.id)));
    group1.appendChild(new Option("直链 / 网页媒体嗅探 · WebMediaGrabber", "WebMediaGrabber"));
    select.appendChild(group1);
    const group2 = document.createElement("optgroup");
    group2.label = "通用解析器";
    (eng.common_sources || []).forEach((id) => group2.appendChild(new Option(id, id)));
    select.appendChild(group2);
    select.value = current;
    if (select.value !== current) {
      state.settings.source = "";
      select.value = "";
      persistSettings();
    }
  }

  function renderEnv() {
    const list = $("#envList");
    const eng = state.health && state.health.engine;
    if (!eng) return;
    list.innerHTML = "";
    const rows = [
      ["解析引擎", eng.ready ? `videodl v${eng.version || "?"}` : "未就绪", !eng.ready],
      ["FFmpeg（合并 / 流媒体 / CENC 解密）", eng.ffmpeg || "未安装", !eng.ffmpeg],
      ["N_m3u8DL-RE（可选增强）", (eng.optional && eng.optional["N_m3u8DL-RE"]) || "未安装", !(eng.optional && eng.optional["N_m3u8DL-RE"])],
      ["aria2c（可选加速）", (eng.optional && eng.optional.aria2c) || "未安装", !(eng.optional && eng.optional.aria2c)],
      ["mp4decrypt（可选，部分加密源）", (eng.optional && eng.optional.mp4decrypt) || "未安装", !(eng.optional && eng.optional.mp4decrypt)],
      ["Node.js（部分平台需要）", (eng.optional && eng.optional.node) || "未安装", !(eng.optional && eng.optional.node)],
    ];
    rows.forEach(([label, value, missing]) => {
      const li = el("li", missing ? "is-missing" : "");
      li.appendChild(el("span", "", label));
      li.appendChild(el("code", "", value));
      list.appendChild(li);
    });
  }

  function readSavedSettings() {
    const direct = localStorage.getItem(STORAGE_KEY);
    if (direct) return direct;
    // 项目改名时换过 localStorage 键名，旧键里的 Cookie / 代理设置会读不到。
    // 这里兜底接管任何以 "-options-v1" 结尾的旧键，避免用户设置凭空消失。
    try {
      for (let i = 0; i < localStorage.length; i += 1) {
        const key = localStorage.key(i);
        if (key && key !== STORAGE_KEY && key.endsWith("-options-v1")) {
          const value = localStorage.getItem(key);
          if (value) {
            localStorage.setItem(STORAGE_KEY, value);
            return value;
          }
        }
      }
    } catch (_) { /* storage unavailable */ }
    return null;
  }

  function loadSettings() {
    try {
      const saved = JSON.parse(readSavedSettings() || "{}");
      if (saved && typeof saved === "object") {
        state.settings = {
          source: typeof saved.source === "string" ? saved.source : "",
          cookies: typeof saved.cookies === "string" ? saved.cookies : "",
          cookies_tiktok: typeof saved.cookies_tiktok === "string" ? saved.cookies_tiktok : "",
          cookies_hongguo: typeof saved.cookies_hongguo === "string" ? saved.cookies_hongguo : "",
          proxy: typeof saved.proxy === "string" ? saved.proxy : "",
          download_workers: clampWorkers(saved.download_workers),
          item_workers: clampItemWorkers(saved.item_workers),
          range_connections: clampRangeConnections(saved.range_connections),
        };
      }
    } catch (_) { /* ignore corrupt settings */ }
  }

  function persistSettings() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(state.settings)); } catch (_) { /* storage unavailable */ }
  }

  function openSettings() {
    $("#optSource").value = state.settings.source || "";
    $("#optCookies").value = state.settings.cookies || "";
    $("#optCookiesTiktok").value = state.settings.cookies_tiktok || "";
    $("#optCookiesHongguo").value = state.settings.cookies_hongguo || "";
    $("#optProxy").value = state.settings.proxy || "";
    $("#optWorkers").value = state.settings.download_workers || 2;
    $("#optItemWorkers").value = state.settings.item_workers || 4;
    $("#optRangeConnections").value = state.settings.range_connections || 8;
    $("#settingsOverlay").hidden = false;
    $("#settingsDrawer").classList.add("is-open");
    $("#settingsDrawer").setAttribute("aria-hidden", "false");
  }

  function closeSettings() {
    $("#settingsDrawer").classList.remove("is-open");
    $("#settingsDrawer").setAttribute("aria-hidden", "true");
    $("#settingsOverlay").hidden = true;
  }

  function saveSettings() {
    const proxy = $("#optProxy").value.trim();
    if (proxy && !/^https?:\/\/[^\s/]+/i.test(proxy)) {
      toast("代理地址需以 http:// 或 https:// 开头", "error");
      return;
    }
    state.settings = {
      source: $("#optSource").value || "",
      cookies: $("#optCookies").value.trim(),
      cookies_tiktok: $("#optCookiesTiktok").value.trim(),
      cookies_hongguo: $("#optCookiesHongguo").value.trim(),
      proxy,
      download_workers: clampWorkers($("#optWorkers").value),
      item_workers: clampItemWorkers($("#optItemWorkers").value),
      range_connections: clampRangeConnections($("#optRangeConnections").value),
    };
    persistSettings();
    // 并发是服务端的池子，改完要立刻推给后端；失败不拦住 Cookie 的保存。
    api("/api/settings", {
      method: "PUT",
      body: {
        download_workers: state.settings.download_workers,
        item_workers: state.settings.item_workers,
        range_connections: state.settings.range_connections,
      },
    })
      .then((res) => {
        if (!res) return;
        if (typeof res.download_workers === "number") state.settings.download_workers = res.download_workers;
        if (typeof res.item_workers === "number") state.settings.item_workers = res.item_workers;
        if (typeof res.range_connections === "number") state.settings.range_connections = res.range_connections;
        persistSettings();
      })
      .catch(() => { /* 服务未响应时保留本地值，下次打开再同步 */ });
    if (state.parsed && (hasCookieFor("tiktok") || hasCookieFor("hongguo"))) {
      const warnings = state.parsed.warnings || [];
      const tiktokNeedsCookie = warnings.some((w) => w.includes("播放需要登录"));
      // 红果改走 App 通道后与 Cookie 无关；只有回落网页通道、分集不全时才提示用 Cookie。
      const hongguoNeedsCookie = warnings.some((w) => w.includes("红果网页版仅前"));
      if (tiktokNeedsCookie) {
        state.parsed.warnings = state.parsed.warnings.filter((w) => !w.includes("播放需要登录"));
        if (!state.parsed.warnings.some((w) => w.includes("已保存 TikTok Cookie"))) {
          state.parsed.warnings.push("已保存 TikTok Cookie，下载时将用它获取每集播放地址。");
        }
        state.parsed.requires_login = false;
      }
      if (hongguoNeedsCookie && !state.parsed.warnings.some((w) => w.includes("已保存红果 Cookie"))) {
        state.parsed.warnings.push("已保存红果 Cookie。这部剧目前走的是网页通道（App 通道没取到全量分集），重新解析该链接后才会用上新的 Cookie。");
      }
      renderResult();
    }
    closeSettings();
    toast("解析设置已保存", "success");
  }

  /* ------------------------------ App update ------------------------------ */
  let updatePollTimer = null;

  function setUpdateStatus(text, isError = false) {
    const line = $("#updateLine");
    line.textContent = text || "";
    line.classList.toggle("is-error", Boolean(isError));
    $("#updateResult").hidden = !text;
  }

  async function checkUpdate(force = true) {
    const btn = $("#checkUpdate");
    btn.disabled = true;
    btn.textContent = "检查中…";
    $("#applyUpdate").hidden = true;
    $("#updateNotes").hidden = true;
    $("#updateProgress").hidden = true;
    setUpdateStatus("正在检查最新版本…");
    try {
      const info = await api(`/api/update/check${force ? "?force=1" : ""}`);
      if (!info.has_update) {
        setUpdateStatus(`已是最新版本 v${info.current}`);
        return;
      }
      setUpdateStatus(`发现新版本 v${info.latest}（当前 v${info.current}）`);
      if (info.notes) {
        const notes = $("#updateNotes");
        notes.textContent = info.notes;
        notes.hidden = false;
      }
      if (info.can_apply) {
        const applyBtn = $("#applyUpdate");
        applyBtn.textContent = `立即更新到 v${info.latest}`;
        applyBtn.hidden = false;
      } else {
        setUpdateStatus(
          `发现新版本 v${info.latest}（当前 v${info.current}）：${info.apply_reason || "当前环境不支持自动更新"}`,
          false
        );
      }
    } catch (err) {
      setUpdateStatus(`检查更新失败：${err.message}`, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "检查更新";
    }
  }

  // 启动后静默看一眼有没有新版：有就在侧栏角标上标出来，同一版本只提醒一次。
  async function autoCheckUpdate() {
    try {
      const info = await api("/api/update/check");
      if (!info || !info.has_update) return;
      const badge = $("#sideVersion");
      if (badge) {
        badge.classList.add("has-update");
        badge.title = `发现新版本 v${info.latest}（当前 v${info.current}），点「版本与更新」即可升级`;
      }
      let seen = "";
      try { seen = localStorage.getItem("reelporter.updateSeen") || ""; } catch (_) { /* 无痕模式 */ }
      if (seen !== String(info.latest)) {
        try { localStorage.setItem("reelporter.updateSeen", String(info.latest)); } catch (_) { /* 忽略 */ }
        toast(`发现新版本 v${info.latest}，点左下角「版本与更新」即可升级`, "success");
      }
    } catch (_) {
      // 没网或被 GitHub 限流都无所谓：用户手动点「检查更新」时还会再试一次。
    }
  }

  async function applyUpdate() {
    if (!window.confirm("将下载新版本并重启应用。正在运行的任务会阻止更新，确定继续吗？")) return;
    const btn = $("#applyUpdate");
    btn.disabled = true;
    const progress = $("#updateProgress");
    progress.hidden = false;
    progress.textContent = "正在开始下载…";
    try {
      await api("/api/update/download", { method: "POST" });
      pollUpdate();
    } catch (err) {
      progress.textContent = `更新失败：${err.message}`;
      btn.disabled = false;
    }
  }

  function pollUpdate() {
    if (updatePollTimer) clearTimeout(updatePollTimer);
    const progress = $("#updateProgress");
    updatePollTimer = setTimeout(async () => {
      try {
        const st = await api("/api/update/status");
        if (st.phase === "error") {
          progress.textContent = `更新失败：${st.error || st.message || "未知错误"}`;
          $("#applyUpdate").disabled = false;
          return;
        }
        if (st.phase === "ready") {
          progress.textContent = "更新包已就绪，正在应用并重启…";
          await installUpdate();
          return;
        }
        const pct = Math.round(st.progress || 0);
        progress.textContent = st.message ? `${st.message}（${pct}%）` : `正在准备更新…（${pct}%）`;
        pollUpdate();
      } catch (err) {
        progress.textContent = `读取更新状态失败：${err.message}`;
        pollUpdate();
      }
    }, 700);
  }

  async function installUpdate() {
    const progress = $("#updateProgress");
    try {
      await api("/api/update/install", { method: "POST" });
    } catch (err) {
      progress.textContent = `无法应用更新：${err.message}`;
      $("#applyUpdate").disabled = false;
      return;
    }
    progress.textContent = "正在重启应用，请稍候…";
    await waitForRestart();
  }

  async function waitForRestart() {
    const progress = $("#updateProgress");
    await new Promise((resolve) => setTimeout(resolve, 2500));
    const start = Date.now();
    while (Date.now() - start < 120000) {
      try {
        const health = await api("/api/health");
        if (health && health.ok) {
          location.reload();
          return;
        }
      } catch (_) { /* still restarting */ }
      await new Promise((resolve) => setTimeout(resolve, 1500));
    }
    progress.textContent = "等待重启超时，请手动刷新页面。";
  }

  /* ------------------------------ URL queue ------------------------------ */
  function extractUrls(text) {
    const matches = String(text || "").match(/https?:\/\/[^\s<>"'，。；、）】》]+/gi) || [];
    const seen = new Set();
    const out = [];
    matches.forEach((raw) => {
      const url = raw.replace(/[).,;:!?]+$/, "");
      if (url && !seen.has(url)) { seen.add(url); out.push(url); }
    });
    return out;
  }

  function refreshQueueFromInput() {
    const urls = extractUrls($("#urlInput").value);
    const existing = new Map(state.queue.filter((q) => q.status === "pending").map((q) => [q.url, q]));
    state.queue = urls.map((url) => existing.get(url) || { url, status: "pending" });
    renderQueue();
  }

  function renderQueue() {
    const wrap = $("#urlQueue");
    const chips = state.queue.length > 1 || state.queue.some((q) => q.status !== "pending");
    wrap.hidden = !chips;
    wrap.innerHTML = "";
    state.queue.forEach((entry, index) => {
      if (!chips) return;
      const chip = el("button", `queue-chip is-${entry.status}`);
      chip.type = "button";
      chip.appendChild(el("i", "", entry.status === "done" ? "OK" : entry.status === "error" ? "!" : entry.status === "parsing" ? "…" : String(index + 1).padStart(2, "0")));
      let label = entry.url;
      try {
        const u = new URL(entry.url);
        label = `${u.hostname.replace(/^www\./, "")}${u.pathname.length > 1 ? u.pathname.slice(0, 26) : ""}`;
      } catch (_) { /* keep raw */ }
      chip.appendChild(el("span", "", label));
      chip.title = `${entry.url}\n点击可填回解析框`;
      // 已解析的链接会变成带删除线的灰色芯片，之前点不动就等于链接彻底丢了。
      // 现在任何状态的芯片都能一键把地址填回输入框，方便再次解析。
      chip.addEventListener("click", () => {
        const input = $("#urlInput");
        input.value = entry.url;
        refreshQueueFromInput();
        hideError();
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
        toast("已填回解析框，点击「解析链接」即可重新解析");
      });
      wrap.appendChild(chip);
    });
    const count = state.queue.length;
    $("#queueCounter").textContent = count > 1 ? `已识别 ${count} 条链接，将依次解析` : count === 1 ? "已识别 1 条链接" : "尚未添加链接";
  }

  function setParsingBusy(busy, text) {
    state.parsing = busy;
    const btn = $("#parseBtn");
    btn.disabled = busy;
    btn.classList.toggle("is-busy", busy);
    clearInterval(state.parseTimer);
    state.parseTimer = null;
    if (!busy) {
      btn.querySelector("span").textContent = "解析链接";
      return;
    }
    const base = text || "正在解析";
    const started = Date.now();
    const label = btn.querySelector("span");
    label.textContent = base;
    state.parseTimer = setInterval(() => {
      const secs = Math.floor((Date.now() - started) / 1000);
      label.textContent = `${base} · ${secs}s`;
    }, 1000);
  }

  async function startParse() {
    if (state.parsing) return;
    refreshQueueFromInput();
    const firstIndex = state.queue.findIndex((q) => q.status === "pending");
    if (firstIndex === -1) {
      if (state.queue.length > 0) {
        // Re-parse all completed/failed entries when user explicitly clicks again.
        state.queue.forEach((q) => { q.status = "pending"; });
      } else {
        showError("请先粘贴一个视频或合集链接。");
        $("#urlInput").focus();
        return;
      }
    }
    hideError();
    setParsingBusy(true, "正在解析");
    let successCount = 0;
    const errors = [];
    while (true) {
      const next = state.queue.find((q) => q.status === "pending");
      if (!next) break;
      next.status = "parsing";
      renderQueue();
      const controller = new AbortController();
      const guard = setTimeout(() => controller.abort(), PARSE_ABORT_MS);
      try {
        const data = await api("/api/parse", { method: "POST", body: { url: next.url, options: options() }, signal: controller.signal });
        next.status = "done";
        successCount += 1;
        appendParsed(data);
      } catch (err) {
        next.status = "error";
        if (err && err.name === "AbortError") {
          errors.push(`${shortUrl(next.url)}：等待 ${Math.round(PARSE_ABORT_MS / 1000)} 秒仍未返回结果，已停止等待。可以重试，或在「解析设置」里填写 Cookie 后重新解析。`);
        } else {
          errors.push(`${shortUrl(next.url)}：${err.message}`);
        }
      } finally {
        clearTimeout(guard);
      }
      renderQueue();
    }
    setParsingBusy(false);
    if (successCount > 0) {
      // 每次成功解析都会记进本地历史，解析完成后顺手刷新，切到视频库下方即可看到。
      await loadHistory();
      toast(state.parsed && state.parsed.collection ? "解析完成，已展开选集" : "解析完成", "success");
    }
    if (errors.length) {
      showError(errors.join("\n"), errors.some((e) => e.includes("Cookie")));
    }
    const pending = state.queue.filter((q) => q.status === "pending");
    if (!pending.length && successCount > 0) {
      // Clear the textarea once everything parsed; keep chips as history for this batch.
      $("#urlInput").value = "";
    }
  }

  function shortUrl(url) {
    try {
      const u = new URL(url);
      return `${u.hostname.replace(/^www\./, "")}${u.pathname.length > 1 ? u.pathname.slice(0, 24) : ""}`;
    } catch (_) { return url.slice(0, 36); }
  }

  function appendParsed(data) {
    const groupKey = String(data.url || data.input_url || data.title || "single");
    const incoming = (data.items || []).map((it) => ({
      ...it,
      inputUrl: data.input_url,
      groupTitle: data.title,
      groupKey,
      groupPlatform: data.platform,
      groupSource: data.source,
    }));
    if (!incoming.length) return;
    const knownGroupKeys = new Set((state.parsed ? state.parsed.items.map((it) => it.groupKey) : []));
    const isNewGroup = !knownGroupKeys.has(groupKey);
    const wasMultiGroup = knownGroupKeys.size > 1;
    if (!state.parsed) {
      state.parsed = {
        title: data.title,
        platform: data.platform,
        source: data.source,
        collection: Boolean(data.collection),
        items: [],
        related: data.related_collection || null,
        warnings: [...(data.warnings || [])],
        cover: incoming[0].cover || null,
        requires_login: Boolean(data.requires_login),
        // 平台给出的真实总集数。列表可能分批加载，这个数字不能变。
        total_episodes: Number(data.total_episodes) || incoming.length,
      };
      state.selection.clear();
      state.mergeMode = false;
      state.gridLimit = GRID_PAGE;
      applyMergeMode(false, false);
    } else {
      if (state.parsed.related || data.collection) state.parsed.related = null;
      (data.warnings || []).forEach((w) => { if (!state.parsed.warnings.includes(w)) state.parsed.warnings.push(w); });
      // 多链接追加解析时，总数要累加，而不是被后一次的结果覆盖。
      const declared = Number(data.total_episodes) || 0;
      if (data.collection || declared > 1) {
        state.parsed.total_episodes = (Number(state.parsed.total_episodes) || 0) + Math.max(declared, incoming.length);
      }
      // 首次解析若没有封面（例如纯文字结果），后续解析要把封面补上，否则结果面板会一直停在占位图标。
      if (!state.parsed.cover) {
        const withCover = incoming.find((it) => it.cover);
        if (withCover) state.parsed.cover = withCover.cover;
      }
    }
    const existingTokens = new Set(state.parsed.items.map((it) => it.token));
    incoming.forEach((it) => {
      if (existingTokens.has(it.token)) return;
      state.parsed.items.push(it);
      if (!it.needs_login) state.selection.add(it.token);
    });
    const groups = computeGroups(state.parsed);
    if (isNewGroup && groups.length > 1) {
      // 新解析的剧默认折叠，页面先保持紧凑的总览；点组头即可展开或一键勾选整部剧。
      state.collapsed.add(groupKey);
    }
    if (groups.length > 1) {
      state.parsed.collection = true;
      const firstTitle = groups[0].title || state.parsed.title || "已解析内容";
      state.parsed.title = `${firstTitle} 等 ${groups.length} 部剧`;
      state.parsed.platform = incoming[0].platform || state.parsed.platform;
    } else {
      state.parsed.title = groups[0].title || state.parsed.title;
      state.parsed.platform = incoming[0].platform || state.parsed.platform;
      state.collapsed.clear();
    }
    renderResult();
    const area = $("#resultArea");
    if (area.hidden) {
      area.hidden = false;
      $("#tipsStrip").hidden = true;
      requestAnimationFrame(() => area.scrollIntoView({ behavior: "smooth", block: "nearest" }));
    }
    updateNavCounts();
  }

  function showError(message, withSettings = false) {
    const box = $("#parseError");
    box.innerHTML = "";
    const text = el("div", "", message);
    text.style.whiteSpace = "pre-line";
    box.appendChild(text);
    if (withSettings) {
      const btn = el("button", "link-btn", "打开解析设置");
      btn.type = "button";
      btn.style.flex = "none";
      btn.addEventListener("click", openSettings);
      box.appendChild(btn);
    }
    box.hidden = false;
  }

  function hideError() { $("#parseError").hidden = true; }

  /* ------------------------------ Result rendering ------------------------------ */
  function applyMergeMode(on, render = true) {
    state.mergeMode = Boolean(on);
    $$("#mergeSwitch button").forEach((btn) => btn.classList.toggle("is-active", (btn.dataset.merge === "on") === state.mergeMode));
    $("#mergeBar").hidden = !state.mergeMode;
    if (render) renderResult();
  }

  function renderResult() {
    const parsed = state.parsed;
    const area = $("#resultArea");
    if (!parsed) { area.hidden = true; $("#tipsStrip").hidden = false; return; }
    area.hidden = false;
    $("#tipsStrip").hidden = true;

    // Header
    const isMulti = parsed.items.length > 1;
    const groups = computeGroups(parsed);
    const multiGroup = groups.length > 1;
    const platforms = new Set(groups.map((g) => g.platform).filter(Boolean));
    $("#resultPlatform").textContent = multiGroup
      ? (platforms.size > 1 ? "多平台 · 多部剧" : (groups[0].platform || "多部剧"))
      : (parsed.platform || "videodl");
    $("#resultSource").textContent = multiGroup
      ? (groups.length ? `${groups.length} 个解析结果` : "")
      : (parsed.source || "");
    $("#resultTitle").textContent = parsed.title || (isMulti ? "已解析视频" : parsed.items[0].title);
    $("#resultTitle").title = $("#resultTitle").textContent;
    const totalDuration = parsed.items.reduce((acc, it) => acc + (Number(it.duration) || 0), 0);
    const collectionCount = groups.length;
    const summaryTail = `${totalDuration > 0 ? " · 总时长约 " + formatDuration(totalDuration) : ""}${collectionCount > 1 ? ` · 来自 ${collectionCount} 部剧 / ${collectionCount} 个链接` : ""}`;
    // 真实总数来自平台（total_episodes），列表条数只是"已加载"。上千集的剧
    // 也不会显示成"共 300 集"，数量永远不丢。
    const trueTotal = trueEpisodeTotal(parsed);
    // 短剧按「集」算，主页 / 合集按「个视频」算，不然会出现「已加载 21 集」这种奇怪说法。
    const listUnit = parsed.items.some((item) => item.episode) ? "集" : "个视频";
    const loadedNote = trueTotal > parsed.items.length ? `（已加载 ${parsed.items.length} ${listUnit}）` : "";
    $("#resultSummary").textContent = multiGroup
      ? `多剧解析 · 共 ${collectionCount} 部剧 / ${trueTotal} 集${summaryTail}`
      : isMulti
        ? `${parsed.collection ? "合集 / 批量结果" : "解析结果"} · 共 ${trueTotal} 个视频${loadedNote}${summaryTail}`
        : `单个视频${parsed.items[0].duration ? " · 时长 " + formatDuration(parsed.items[0].duration) : ""} · 来源 ${parsed.items[0].source || parsed.source || "videodl"}`;

    const cover = $("#resultCover");
    cover.innerHTML = "";
    if (parsed.cover) {
      const img = document.createElement("img");
      img.src = parsed.cover;
      img.alt = "";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => { cover.innerHTML = ICONS.play; });
      cover.appendChild(img);
    } else {
      cover.innerHTML = ICONS.play;
    }

    const warn = $("#resultWarning");
    if (parsed.warnings && parsed.warnings.length) {
      warn.innerHTML = "";
      warn.appendChild(el("span", "", parsed.warnings.join(" ")));
      const cookieHintNeeded = (parsed.warnings || []).some(
        (w) => w.includes("播放需要登录") || w.includes("红果网页版仅前"),
      );
      if (cookieHintNeeded) {
        const btn = el("button", "link-btn", hasCookieFor("tiktok") || hasCookieFor("hongguo") || hasCookieFor("generic") ? "更新 Cookie" : "填写 Cookie");
        btn.type = "button";
        btn.addEventListener("click", openSettings);
        warn.appendChild(btn);
      }
      warn.hidden = false;
    } else {
      warn.hidden = true;
    }

    const callout = $("#collectionCallout");
    if (parsed.related && !isMulti) {
      $("#collectionCalloutTitle").textContent = `属于合集「${parsed.related.title}」 · 共 ${parsed.related.count} 集`;
      $("#collectionCalloutText").textContent = "当前只解析了这一个视频。展开合集后可以全选批量下载，或按顺序合并成一部。";
      callout.hidden = false;
      $("#loadCollectionBtn").dataset.url = parsed.related.url;
    } else {
      callout.hidden = true;
    }

    // Grid
    $("#groupActions").hidden = !multiGroup;
    $("#groupList").hidden = !multiGroup;
    $("#videoGrid").hidden = multiGroup;
    if (multiGroup) {
      renderGroups(groups);
    } else {
      renderVideoGrid(groups[0].items);
    }

    updateSelectionUI();
    updateNavCounts();
  }

  function computeGroups(parsed) {
    const groups = [];
    const map = new Map();
    parsed.items.forEach((item) => {
      const key = item.groupKey || item.inputUrl || "single";
      let group = map.get(key);
      if (!group) {
        group = {
          key,
          title: item.groupTitle || item.title,
          platform: item.groupPlatform || item.platform,
          source: item.groupSource || item.source,
          items: [],
        };
        map.set(key, group);
        groups.push(group);
      }
      group.items.push(item);
    });
    return groups;
  }

  // 分批渲染：先画前 N 张卡片，剩下的按需追加。
  // 选择状态是按 token 记的，不依赖 DOM，所以"全选"始终覆盖整部剧。
  function renderVideoGrid(items) {
    const grid = $("#videoGrid");
    grid.innerHTML = "";
    const limit = Math.min(state.gridLimit || GRID_PAGE, items.length);
    const frag = document.createDocumentFragment();
    for (let i = 0; i < limit; i += 1) {
      frag.appendChild(buildCard(items[i], i + 1, { showGroupName: false }));
    }
    grid.appendChild(frag);
    appendGridMore(grid, items, limit);
  }

  function appendGridMore(grid, items, rendered) {
    const old = $("#gridMore");
    if (old) old.remove();
    if (items.length <= rendered) return;
    const btn = el("button", "btn ghost grid-more", `显示更多（还剩 ${items.length - rendered} 集）`);
    btn.type = "button";
    btn.id = "gridMore";
    btn.addEventListener("click", () => {
      const from = rendered;
      const to = Math.min(items.length, from + GRID_PAGE);
      const frag = document.createDocumentFragment();
      for (let i = from; i < to; i += 1) {
        frag.appendChild(buildCard(items[i], i + 1, { showGroupName: false }));
      }
      btn.remove();
      grid.appendChild(frag);
      state.gridLimit = to;
      appendGridMore(grid, items, to);
      updateSelectionUI();
      updateNavCounts();
    });
    grid.appendChild(btn);
  }

  function buildCard(item, episodeIndex, options = {}) {
    const parsed = state.parsed;
    const node = $("#tplVideoCard").content.firstElementChild.cloneNode(true);
    node.dataset.token = item.token;
    const selected = state.selection.has(item.token);
    node.classList.toggle("is-selected", selected);
    node.classList.toggle("is-merged-pick", state.mergeMode);
    const checkbox = $("input", node);
    checkbox.checked = selected;
    checkbox.setAttribute("aria-label", `选择：${item.title}`);
    if (item.needs_login) {
      // 走网页通道时红果只公开前几集的分集地址，其余集数点下载也拿不到地址，
      // 因此直接标记为不可选，避免用户全选后整批失败。App 通道取全量时不会出现这种情况。
      state.selection.delete(item.token);
      node.classList.add("is-locked");
      node.classList.remove("is-selected");
      checkbox.disabled = true;
      checkbox.checked = false;
      node.tabIndex = -1;
      node.setAttribute("aria-disabled", "true");
      const badge = el("span", "card-locked-badge", "需登录");
      $(".card-thumb", node).appendChild(badge);
    }
    const thumb = $(".card-thumb", node);
    if (item.cover) {
      const img = document.createElement("img");
      img.src = item.cover;
      img.alt = "";
      img.loading = "lazy";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => img.remove());
      thumb.insertBefore(img, thumb.firstChild);
    }
    $(".thumb-index", node).textContent = `EP ${String(episodeIndex).padStart(2, "0")}`;
    $(".thumb-duration", node).textContent = formatDuration(item.duration);
    $(".card-title", node).textContent = item.title;
    const sub = `${item.platform || parsed.platform || "视频"}${item.lazy ? " · 下载时解析" : " · 已解析"}`;
    $(".card-sub", node).textContent = options.showGroupName && item.groupTitle
      ? `${item.groupTitle} · ${sub}`
      : sub;
    const order = el("span", "thumb-order", "");
    order.hidden = true;
    thumb.appendChild(order);
    node.addEventListener("click", (event) => {
      event.preventDefault();
      if (item.needs_login) return;
      toggleItem(item.token, node);
    });
    node.addEventListener("keydown", (event) => {
      if (event.key === " " || event.key === "Enter") {
        event.preventDefault();
        if (item.needs_login) return;
        toggleItem(item.token, node);
      }
    });
    node.tabIndex = 0;
    node.setAttribute("role", "checkbox");
    node.setAttribute("aria-checked", selected ? "true" : "false");
    return node;
  }

  function renderGroups(groups) {
    const list = $("#groupList");
    list.innerHTML = "";
    groups.forEach((group, groupIndex) => {
      const collapsed = state.collapsed.has(group.key);
      const section = el("section", "drama-group");
      section.dataset.groupKey = group.key;
      section.classList.toggle("is-collapsed", collapsed);

      const head = el("div", "drama-head");

      const toggle = el("button", "drama-toggle");
      toggle.type = "button";
      toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
      const chevron = el("span", "drama-chevron");
      chevron.innerHTML = ICONS.chevron;
      const titleWrap = el("span", "drama-title-wrap");
      const title = el("span", "drama-title", group.title || `第 ${groupIndex + 1} 部剧`);
      title.title = group.title || "";
      const meta = el("span", "drama-meta");
      const count = el("span", "drama-count", `${group.items.length} 集`);
      const selected = el("span", "drama-selected", "");
      meta.append(count, selected);
      titleWrap.append(title, meta);
      toggle.append(chevron, titleWrap);
      toggle.addEventListener("click", () => toggleGroup(group.key, section));

      const check = el("label", "check-all drama-check");
      check.title = "勾选或取消这部短剧的全部剧集";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.setAttribute("aria-label", `选择整部剧：${group.title || ""}`);
      const custom = el("span", "custom-check");
      const label = el("span", "", "选这部剧");
      check.append(input, custom, label);
      input.addEventListener("change", (event) => {
        event.stopPropagation();
        setGroupSelection(group, input.checked);
      });
      check.addEventListener("click", (event) => event.stopPropagation());

      head.append(toggle, check);

      const body = el("div", "drama-body");
      const grid = el("div", "video-grid");
      group.items.forEach((item, index) => {
        grid.appendChild(buildCard(item, index + 1, { showGroupName: false }));
      });
      body.appendChild(grid);

      section.append(head, body);
      list.appendChild(section);
    });
  }

  function toggleGroup(key, section) {
    const collapsed = !state.collapsed.has(key);
    if (collapsed) state.collapsed.add(key);
    else state.collapsed.delete(key);
    section.classList.toggle("is-collapsed", collapsed);
    const toggle = $(".drama-toggle", section);
    if (toggle) toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
    updateSelectionUI();
  }

  function setGroupSelection(group, on) {
    group.items.forEach((item) => {
      if (on) {
        if (!item.needs_login) state.selection.add(item.token);
      } else {
        state.selection.delete(item.token);
      }
    });
    updateSelectionUI();
  }

  function setAllGroupsCollapsed(collapsed) {
    const groups = state.parsed ? computeGroups(state.parsed) : [];
    if (collapsed) groups.forEach((g) => state.collapsed.add(g.key));
    else state.collapsed.clear();
    $$(".drama-group", $("#groupList")).forEach((section) => {
      section.classList.toggle("is-collapsed", collapsed);
      const toggle = $(".drama-toggle", section);
      if (toggle) toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
    });
    updateSelectionUI();
  }

  function toggleItem(token, card) {
    if (state.selection.has(token)) state.selection.delete(token);
    else state.selection.add(token);
    updateSelectionUI(card);
  }

  function updateSelectionUI() {
    const parsed = state.parsed;
    if (!parsed) return;
    const items = parsed.items;
    const groups = computeGroups(parsed);
    const multiGroup = groups.length > 1;
    const selectable = items.filter((it) => !it.needs_login);
    const locked = items.length - selectable.length;
    const selectedItems = items.filter((it) => state.selection.has(it.token) && !it.needs_login);
    const all = selectable.length > 0 && selectedItems.length === selectable.length;
    const some = selectedItems.length > 0 && selectedItems.length < selectable.length;
    const selectAll = $("#selectAll");
    selectAll.checked = all;
    selectAll.indeterminate = some;
    $("#selectAllLabel").textContent = selectAll.indeterminate
      ? "部分已选"
      : (multiGroup ? "全选所有剧" : (locked ? `全选可下载 ${selectable.length} 集` : "全选"));
    const baseSummary = multiGroup
      ? `已选 ${selectedItems.length} / ${selectable.length} 集 · ${countSelectedGroups(groups)} / ${groups.length} 部剧`
      : `已选 ${selectedItems.length} / ${selectable.length} 项`;
    $("#selectionSummary").textContent = locked ? `${baseSummary} · ${locked} 集需登录不可选` : baseSummary;

    // 超过单任务容量时才提示"自动分批"，否则这个开关没有意义。
    const toggle = $("#batchToggle");
    if (toggle) {
      const needBatch = !state.mergeMode && selectedItems.length > BATCH_SIZE;
      toggle.hidden = !needBatch;
      const box = $("#batchMode");
      if (box && box.checked !== state.batchMode) box.checked = state.batchMode;
      const label = $("#batchSizeLabel");
      if (label) label.textContent = String(BATCH_SIZE);
      if (needBatch) {
        const batches = Math.ceil(selectedItems.length / BATCH_SIZE);
        $("#actionNote").textContent = state.batchMode
          ? `将拆成 ${batches} 个任务，每批最多 ${BATCH_SIZE} 集`
          : "整部剧放进一个任务，中途中断要整批重跑";
      }
    }

    // Cards
    $$(".video-card").forEach((card) => {
      const token = card.dataset.token;
      const selected = state.selection.has(token);
      card.classList.toggle("is-selected", selected);
      const box = $("input", card);
      if (box.checked !== selected) box.checked = selected;
      card.setAttribute("aria-checked", selected ? "true" : "false");
      if (state.mergeMode) {
        card.classList.add("is-merged-pick");
        const order = $(".thumb-order", card);
        const pos = selectedItems.findIndex((it) => it.token === token);
        order.hidden = pos === -1;
        order.textContent = String(pos + 1);
      } else {
        card.classList.remove("is-merged-pick");
        $(".thumb-order", card).hidden = true;
      }
    });

    // Drama group headers
    $$(".drama-group", $("#groupList")).forEach((section) => {
      const group = groups.find((g) => g.key === section.dataset.groupKey);
      if (!group) return;
      const selectableGroup = group.items.filter((it) => !it.needs_login).length;
      const lockedGroup = group.items.length - selectableGroup;
      const picked = group.items.filter((it) => state.selection.has(it.token) && !it.needs_login).length;
      const total = group.items.length;
      const input = $("input", $(".drama-check", section));
      if (input) {
        input.checked = selectableGroup > 0 && picked === selectableGroup;
        input.indeterminate = picked > 0 && picked < selectableGroup;
      }
      const info = $(".drama-selected", section);
      if (info) {
        const suffix = lockedGroup ? ` · ${lockedGroup} 集需登录` : "";
        info.textContent = picked === selectableGroup && selectableGroup > 0
          ? `已全选 ${selectableGroup} 集${suffix}`
          : picked > 0
            ? `已选 ${picked} / ${selectableGroup} 集${suffix}`
            : `${selectableGroup} 集未选${suffix}`;
        info.classList.toggle("is-on", picked > 0);
      }
      section.classList.toggle("is-full-selected", selectableGroup > 0 && picked === selectableGroup);
    });

    // Action bar
    const count = selectedItems.length;
    const totalDuration = selectedItems.reduce((acc, it) => acc + (Number(it.duration) || 0), 0);
    const merge = state.mergeMode;
    const submitBtn = $("#submitBtn");
    const submitLabel = $("#submitLabel");
    const pickedGroups = countSelectedGroups(groups);
    if (merge) {
      $("#actionCount").textContent = multiGroup
        ? `已选 ${count} 集 · 跨 ${pickedGroups} 部剧合并为 1 部`
        : `已选 ${count} 个片段 · 合并为 1 部`;
      $("#actionNote").textContent = count >= 2
        ? `${multiGroup ? "按剧集顺序和编号拼接不同剧会连成一段 · " : ""}按编号顺序拼接${totalDuration > 0 ? " · 预计总时长 " + formatDuration(totalDuration) : ""} · 输出 1 个 MP4`
        : "至少再选 1 个片段才能合并";
      submitLabel.textContent = count >= 2 ? `合并并下载 · ${count} 集` : "请选择至少 2 集";
      submitBtn.disabled = count < 2 || state.submitting;
    } else {
      $("#actionCount").textContent = multiGroup
        ? `已选 ${count} 集 · 来自 ${pickedGroups} 部剧`
        : `已选 ${count} 个片段`;
      $("#actionNote").textContent = count > 1
        ? `将分别保存为 ${count} 个独立文件${totalDuration > 0 ? " · 总时长约 " + formatDuration(totalDuration) : ""}，完成后可一键打包`
        : "将单独保存到视频库";
      submitLabel.textContent = count > 0 ? `下载所选 · ${count} 项` : "请选择视频";
      submitBtn.disabled = count < 1 || state.submitting;
    }
    $("#mergeBarText").textContent = merge
      ? (multiGroup && pickedGroups > 1
        ? `已勾选 ${pickedGroups} 部剧的 ${count} 集：这些剧集会按你选择的顺序首尾连成 1 个文件。只想合并一部剧时，可先取消其他剧的勾选。`
        : count >= 2
          ? `将按上方编号顺序首尾拼接 ${count} 个片段，输出 1 个 MP4 文件。视频参数一致时无损拼接，不一致时自动统一画面与声音后重编码。`
          : "请在上方勾选至少 2 个片段。编号即最终拼接顺序，取消勾选会重新编号。")
      : "将按所选顺序首尾拼接，输出 1 个 MP4 文件。格式一致时无损拼接，不一致时自动重编码统一画面。";
    updateNavCounts();
  }

  function countSelectedGroups(groups) {
    return groups.filter((g) => g.items.some((it) => state.selection.has(it.token))).length;
  }

  function updateNavCounts() {
    const itemCount = state.parsed ? state.parsed.items.length : 0;
    const navItem = $("#navItemCount");
    navItem.hidden = itemCount === 0;
    navItem.textContent = String(itemCount);
    const activeJobs = state.jobs.filter((j) => ["queued", "running", "cancelling"].includes(j.status)).length;
    const navTask = $("#navTaskCount");
    navTask.hidden = activeJobs === 0;
    navTask.textContent = String(activeJobs);
    const navFile = $("#navFileCount");
    navFile.hidden = state.files.length === 0;
    navFile.textContent = state.files.length > 99 ? "99+" : String(state.files.length);
    const histTotal = Math.max(Number(state.histTotal) || 0, state.histItems.length);
    const navHistory = $("#navHistoryCount");
    if (navHistory) {
      navHistory.hidden = histTotal === 0;
      navHistory.textContent = histTotal > 99 ? "99+" : String(histTotal);
    }
  }

  function clearResult() {
    state.parsed = null;
    state.selection.clear();
    state.collapsed.clear();
    $("#groupList").innerHTML = "";
    state.queue = state.queue.filter((q) => q.status === "pending");
    state.mergeMode = false;
    $("#urlInput").value = "";
    renderQueue();
    applyMergeMode(false, false);
    hideError();
    renderResult();
    updateNavCounts();
  }

  /* ------------------------------ Submit job ------------------------------ */
  async function submitJob() {
    if (!state.parsed || state.submitting) return;
    const selected = state.parsed.items.filter((it) => state.selection.has(it.token) && !it.needs_login);
    if (!selected.length) { toast("请先选择至少一个视频", "error"); return; }
    if (state.mergeMode && selected.length < 2) { toast("合并下载至少需要选择 2 个视频", "error"); return; }
    if (selected.some((it) => it.source === "TikTokShortDramaClient") && !hasCookieFor("tiktok")) {
      toast("TikTok 短剧播放需要登录，请先在「解析设置 → TikTok Cookie」填写已登录 TikTok 的浏览器 Cookie", "error");
      openSettings();
      return;
    }
    const toPayloadItem = (it) => ({
      token: it.token,
      title: it.title,
      source: it.source,
      page_url: it.page_url,
      duration: it.duration,
      cover: it.cover,
      // 红果下载阶段要直接用这些字段取播放地址；不传的话任务只会剩一个 page_url。
      vid: it.vid || "",
      series_id: it.series_id || "",
      episode: it.episode,
      lazy: it.lazy,
    });
    const baseTitle = state.mergeMode
      ? state.parsed.title
      : (selected.length === 1 ? selected[0].title : state.parsed.title);
    // 超过单任务容量时按批拆分：每批是独立任务、独立目录，失败只影响一批，
    // 中断后也可以只重跑失败的批次。合并模式不允许拆分（必须一次拼完）。
    const useBatching = state.batchMode && !state.mergeMode && selected.length > BATCH_SIZE;
    const chunks = useBatching
      ? Array.from({ length: Math.ceil(selected.length / BATCH_SIZE) }, (_, index) =>
          selected.slice(index * BATCH_SIZE, (index + 1) * BATCH_SIZE))
      : [selected];

    state.submitting = true;
    updateSelectionUI();
    let created = 0;
    try {
      for (let index = 0; index < chunks.length; index += 1) {
        const chunk = chunks[index];
        const payload = {
          mode: state.mergeMode ? "merge" : "download",
          title: chunks.length > 1 ? `${baseTitle}（${index + 1}/${chunks.length}）` : baseTitle,
          options: options(),
          items: chunk.map(toPayloadItem),
        };
        const data = await api("/api/jobs", { method: "POST", body: payload });
        created += 1;
        if (data.job) upsertJob(data.job, true);
      }
      toast(
        chunks.length > 1
          ? `已拆成 ${chunks.length} 个任务（共 ${selected.length} 集）`
          : (state.mergeMode ? `合并任务已创建（${selected.length} 集）` : `下载任务已创建（${selected.length} 项）`),
        "success",
      );
      // 保留已解析结果：切到任务页后回来仍能看到列表，需要清理时用「清除结果」按钮。
      switchView("tasks");
    } catch (err) {
      toast(created ? `已创建 ${created} 个任务，后续批次失败：${err.message}` : err.message, "error");
      if (created) switchView("tasks");
    } finally {
      state.submitting = false;
      if (state.parsed) updateSelectionUI();
    }
  }

  /* ------------------------------ Jobs ------------------------------ */
  const STATUS_LABELS = {
    queued: "排队中",
    running: "进行中",
    cancelling: "正在取消",
    completed: "已完成",
    partial: "部分完成",
    failed: "失败",
    cancelled: "已取消",
  };

  async function loadJobs(showToast = false) {
    try {
      const data = await api("/api/jobs?limit=40");
      state.jobs = data.jobs || [];
      renderJobs();
      updateNavCounts();
      if (showToast) toast("任务列表已刷新", "success");
    } catch (err) {
      if (showToast) toast(err.message, "error");
    }
  }

  function jobSignature(job) {
    // 运行中的任务耗时每秒都在变，用 5 秒粒度的时间片保证「已用」能滚动，
    // 又不至于让 DOM 反复重建。
    const tick = ["queued", "running", "cancelling"].includes(job.status) ? Math.floor(Date.now() / 5000) : 0;
    return JSON.stringify([
      job.status, job.progress, job.message, job.stage, job.error, job.done_items, job.output_file_id,
      job.started_at, job.finished_at, tick,
      (job.items || []).map((it) => [it.status, Math.round((it.progress || 0) * 20), it.message]),
      (job.files || []).map((f) => f.id),
    ]);
  }

  function scheduleJobRender() {
    if (state.jobRenderTimer) return;
    state.jobRenderTimer = setTimeout(() => {
      state.jobRenderTimer = null;
      renderJobs();
    }, 120);
  }

  function renderJobs() {
    const list = $("#jobsList");
    const jobs = state.jobs;
    $("#jobsEmpty").hidden = jobs.length > 0;
    $("#taskStats").innerHTML = "";
    const active = jobs.filter((j) => ["queued", "running", "cancelling"].includes(j.status)).length;
    const done = jobs.filter((j) => ["completed", "partial"].includes(j.status)).length;
    const failed = jobs.filter((j) => ["failed", "cancelled"].includes(j.status)).length;
    [["进行中", active], ["已完成", done], ["失败 / 取消", failed]].forEach(([label, value]) => {
      const box = el("div", "stat-box");
      box.appendChild(el("strong", "", String(value)));
      box.appendChild(el("span", "", label));
      $("#taskStats").appendChild(box);
    });

    const valid = new Set(jobs.map((j) => j.id));
    state.jobSelection = new Set([...state.jobSelection].filter((id) => valid.has(id)));
    $("#jobsToolbar").hidden = jobs.length === 0;
    updateJobSelectionUI();

    // Replace only when structure changed meaningfully; otherwise update in place to avoid flicker.
    const sig = jobs.map((j) => `${j.id}:${jobSignature(j)}`).join("|");
    if (state.renderSig.jobs === sig && list.childElementCount === jobs.length) return;
    state.renderSig.jobs = sig;
    list.innerHTML = "";
    jobs.forEach((job) => list.appendChild(buildJobCard(job)));
  }

  function updateJobSelectionUI() {
    const total = state.jobs.length;
    const count = state.jobSelection.size;
    const all = total > 0 && count === total;
    const selectAll = $("#jobSelectAll");
    selectAll.checked = all;
    selectAll.indeterminate = count > 0 && count < total;
    $("#jobSelectionSummary").textContent = total === 0 ? "没有任务" : `已选 ${count} / ${total} 项`;
    $("#clearSelectedJobs").disabled = count === 0;
    const clearable = state.jobs.some((j) => !["queued", "running", "cancelling"].includes(j.status));
    $("#clearAllJobs").disabled = !clearable;
    $$(".job-card", $("#jobsList")).forEach((card) => {
      const box = $(".job-check input", card);
      if (box) box.checked = state.jobSelection.has(card.dataset.id);
      card.classList.toggle("is-picked", state.jobSelection.has(card.dataset.id));
    });
  }

  function buildJobCard(job) {
    const card = el("article", `job-card st-${job.status}`);
    card.dataset.id = job.id;
    card.dataset.type = job.type;

    const main = el("div", "job-main");
    const top = el("div", "job-top");
    const check = el("label", "job-check");
    check.title = "选择此任务，用于批量清除";
    check.addEventListener("click", (event) => event.stopPropagation());
    const checkBox = document.createElement("input");
    checkBox.type = "checkbox";
    checkBox.checked = state.jobSelection.has(job.id);
    checkBox.setAttribute("aria-label", `选择任务：${job.title}`);
    checkBox.addEventListener("change", () => {
      if (checkBox.checked) state.jobSelection.add(job.id);
      else state.jobSelection.delete(job.id);
      updateJobSelectionUI();
    });
    check.append(checkBox, el("span", "custom-check"));
    top.appendChild(check);
    const titleWrap = el("div", "job-title-wrap");
    const typeIcon = el("span", `job-type${job.type === "merge" ? " merge" : ""}`);
    typeIcon.innerHTML = job.type === "merge" ? ICONS.layer : ICONS.download;
    titleWrap.appendChild(typeIcon);
    const titleText = el("div", "");
    titleText.style.minWidth = "0";
    titleText.appendChild(el("h3", "job-title", job.title));
    const items = job.items || [];
    const metaParts = [
      job.type === "merge" ? `合并下载 · ${job.total_items} 集` : `批量下载 · ${job.total_items} 项`,
      formatTime(job.created_at),
      job.options_summary || "",
    ].filter(Boolean);
    titleText.appendChild(el("p", "job-sub", metaParts.join(" · ")));
    titleWrap.appendChild(titleText);
    top.appendChild(titleWrap);

    const side = el("div", "job-side");
    side.appendChild(el("span", `status-badge st-${job.status}`, STATUS_LABELS[job.status] || job.status));
    card.dataset.sig = jobSignature(job);
    if (["queued", "running"].includes(job.status)) {
      const cancel = el("button", "btn ghost small", "取消");
      cancel.type = "button";
      cancel.addEventListener("click", () => cancelJob(job.id));
      side.appendChild(cancel);
    }
    top.appendChild(side);
    main.appendChild(top);

    // Progress
    const progRow = el("div", "job-progress-row");
    const track = el("div", "job-progress-track");
    const fill = el("div", "job-progress-fill");
    fill.style.width = `${Math.max(0, Math.min(100, Number(job.progress) || 0))}%`;
    track.appendChild(fill);
    progRow.appendChild(track);
    const progMeta = el("div", "job-progress-meta");
    progMeta.appendChild(el("span", "job-message", job.message || job.stage || "等待开始"));
    const elapsed = jobElapsed(job);
    if (elapsed) progMeta.appendChild(el("span", "job-elapsed", elapsed));
    progMeta.appendChild(el("span", "job-percent", `${Math.round(Number(job.progress) || 0)}%`));
    progRow.appendChild(progMeta);
    main.appendChild(progRow);

    if (job.error && ["failed", "partial", "completed"].includes(job.status) && job.error) {
      main.appendChild(el("div", "job-error", job.error));
    }

    // Per-item progress for active / failed / partial jobs
    const showParts = job.status === "running" || job.status === "partial" || (job.status === "failed" && items.some((it) => it.status !== "queued")) || (job.status === "cancelled");
    if (items.length > 1 && showParts) {
      const expanded = state.jobExpanded.has(job.id);
      const completedCount = items.filter((it) => it.status === "completed").length;
      const failedCount = items.filter((it) => it.status === "failed").length;
      const detail = el("div", expanded ? "job-detail is-open" : "job-detail");

      const toggleDetail = () => {
        if (state.jobExpanded.has(job.id)) state.jobExpanded.delete(job.id);
        else state.jobExpanded.add(job.id);
        state.renderSig.jobs = "";
        scheduleJobRender();
      };

      const head = el("button", "job-detail-head");
      head.type = "button";
      head.setAttribute("aria-expanded", expanded ? "true" : "false");
      const chev = el("span", "job-detail-chevron");
      chev.innerHTML = ICONS.chevron;
      // 列表接口最多带 200 条明细，但任务真实集数在 items_total 里，
      // 这里必须用它，否则上千集的任务会被显示成"共 200 集"。
      const totalItems = Number(job.items_total) || items.length;
      const truncatedNote = job.items_truncated ? `（已加载 ${items.length}）` : "";
      const label = el("span", "job-detail-label", `集数明细 · 共 ${totalItems} 集${truncatedNote}`);
      const tail = el("span", "job-detail-tail", `${completedCount} 完成 · ${failedCount} 失败`);
      head.append(chev, label, tail);
      head.addEventListener("click", toggleDetail);

      const parts = el("div", expanded ? "job-parts is-scroll" : "job-parts");
      // 剧集动辄上百集，默认只露前 3 集，其余收进可滚动区域，避免把整页撑爆。
      const visible = expanded ? items : items.slice(0, 3);
      visible.forEach((it, idx) => {
        const row = el("div", `job-part is-${it.status}`);
        row.appendChild(el("span", "job-part-dot"));
        row.appendChild(el("span", "job-part-title", `${String(idx + 1).padStart(2, "0")} · ${it.title}`));
        const msg = it.status === "failed" ? (it.error || it.message || "失败") : it.status === "completed" ? "已完成" : it.status === "running" ? (it.message || "进行中") : it.status === "cancelled" ? "已取消" : "等待中";
        row.appendChild(el("span", "job-part-msg", msg));
        row.title = it.error || it.message || it.title;
        parts.appendChild(row);
      });
      if (!expanded && items.length > 3) {
        const more = el("button", "job-detail-more", `展开其余 ${items.length - 3} 集`);
        more.type = "button";
        more.addEventListener("click", toggleDetail);
        parts.appendChild(more);
      }
      detail.append(head, parts);
      main.appendChild(detail);
    }
    card.appendChild(main);

    // Actions / files
    const files = (job.files || []).filter((f) => f.kind === "video" || f.kind === "merged");
    const hasActions = files.length > 0 || ["completed", "partial"].includes(job.status);
    if (hasActions) {
      const bar = el("div", "job-actions");
      const fileWrap = el("div", "job-files");
      files.slice(0, 3).forEach((f) => {
        const link = el("a", "job-file-link");
        link.href = f.download_url;
        link.title = `${f.name} · ${formatBytes(f.size)}`;
        link.innerHTML = ICONS.file;
        link.appendChild(el("span", "", f.name));
        fileWrap.appendChild(link);
      });
      if (files.length > 3) {
        fileWrap.appendChild(el("span", "job-file-link", `+${files.length - 3} 个文件`));
      }
      bar.appendChild(fileWrap);

      const btns = el("div", "job-action-btns");
      if (job.type === "merge" && job.output_file_id) {
        const out = files.find((f) => f.id === job.output_file_id);
        if (out) {
          const play = el("button", "btn secondary small", "预览");
          play.type = "button";
          play.addEventListener("click", () => openPlayer(out));
          btns.appendChild(play);
          const dl = el("a", "btn primary small");
          dl.href = out.download_url;
          dl.innerHTML = `${ICONS.download}<span>保存合并视频</span>`;
          btns.appendChild(dl);
        }
      }
      if (files.length > 1) {
        const zip = el("a", "btn secondary small");
        zip.href = `/api/jobs/${job.id}/archive`;
        zip.innerHTML = `${ICONS.pack}<span>打包下载</span>`;
        btns.appendChild(zip);
      } else if (job.type !== "merge" && files.length === 1) {
        const dl = el("a", "btn primary small");
        dl.href = files[0].download_url;
        dl.innerHTML = `${ICONS.download}<span>保存视频</span>`;
        btns.appendChild(dl);
      }
      bar.appendChild(btns);
      card.appendChild(bar);
    }
    return card;
  }

  function upsertJob(job, force = false) {
    const index = state.jobs.findIndex((j) => j.id === job.id);
    if (index === -1) state.jobs.unshift(job);
    else state.jobs[index] = job;
    if (force) state.renderSig.jobs = "";
    scheduleJobRender();
    updateNavCounts();
  }

  async function pollActive(pollTimerRef) {
    const activeJobIds = state.jobs.filter((j) => ["queued", "running", "cancelling"].includes(j.status)).map((j) => j.id);
    if (activeJobIds.length === 0) return;
    // Only refresh active jobs; the full list refreshes on navigation and on completion transitions.
    const results = await Promise.allSettled(activeJobIds.map((id) => api(`/api/jobs/${id}`)));
    results.forEach((res) => {
      if (res.status === "fulfilled" && res.value.job) upsertJob(res.value.job);
    });
  }

  async function cancelJob(jobId) {
    try {
      const data = await api(`/api/jobs/${jobId}/cancel`, { method: "POST" });
      if (data.job) upsertJob(data.job, true);
      toast("已请求取消任务");
    } catch (err) { toast(err.message, "error"); }
  }

  async function clearJobs(all) {
    const ids = all ? null : [...state.jobSelection];
    if (!all && ids.length === 0) return;
    const target = all ? "全部已结束任务" : `选中的 ${ids.length} 个任务`;
    if (!window.confirm(`确定清除${target}吗？\n只清除任务记录，已下载的视频仍保留在视频库。进行中的任务不会被清除。`)) return;
    try {
      const data = await api("/api/jobs", { method: "DELETE", body: all ? { all: true } : { ids } });
      const hidden = Number(data.hidden) || 0;
      const skipped = Number(data.skipped) || 0;
      state.jobSelection.clear();
      state.renderSig.jobs = "";
      await loadJobs();
      if (hidden) toast(`已清除 ${hidden} 个任务`, "success");
      else if (!skipped) toast("没有可清除的任务");
      if (skipped) toast(`${skipped} 个任务仍在进行中，请先取消后再清除`, "error");
    } catch (err) { toast(err.message, "error"); }
  }

  function startPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      if (document.hidden) return;
      if (state.view === "tasks") await pollActiveJobsView();
      else {
        const active = state.jobs.some((j) => ["queued", "running", "cancelling"].includes(j.status));
        if (active) await pollActiveJobsView();
      }
      updateNavCounts();
    }, 1200);
  }

  let pollingNow = false;
  async function pollActiveJobsView() {
    if (pollingNow) return;
    pollingNow = true;
    try {
      const results = await Promise.allSettled(
        state.jobs.filter((j) => ["queued", "running", "cancelling"].includes(j.status)).map((j) => api(`/api/jobs/${j.id}`))
      );
      let anyFinished = false;
      results.forEach((res) => {
        if (res.status !== "fulfilled" || !res.value.job) return;
        const incoming = res.value.job;
        const old = state.jobs.find((j) => j.id === incoming.id);
        if (old && ["queued", "running", "cancelling"].includes(old.status) && !["queued", "running", "cancelling"].includes(incoming.status)) {
          anyFinished = true;
          const tone = incoming.status === "completed" ? "success" : (incoming.status === "failed" ? "error" : "info");
          toast(`${incoming.type === "merge" ? "合并任务" : "下载任务"}${incoming.status === "completed" ? "已完成" : incoming.status === "failed" ? "失败" : "已结束"}：${incoming.title}`, tone);
        }
        upsertJob(incoming);
      });
      if (anyFinished) {
        await loadJobs();
        if (state.view === "library") await loadFiles();
      }
    } finally {
      pollingNow = false;
    }
  }

  /* ------------------------------ Library ------------------------------ */
  async function loadFiles(showToast = false, append = false) {
    try {
      const start = append ? state.files.length : 0;
      let collected = append ? state.files.slice() : [];
      let total = 0;
      let offset = start;
      let guard = 0;
      const buildParams = (off) => {
        const params = new URLSearchParams({ limit: String(LIB_PAGE), offset: String(off) });
        if (state.libQuery) params.set("q", state.libQuery);
        if (state.libSort) params.set("sort", state.libSort);
        return params;
      };
      // 后端每页最多 LIB_PAGE 条，但库里可能更多：一直补拉到「已取条数 >= 总数」，
      // 否则列表条数会小于统计卡片里的真实总数（例如 70 条只显示 60 条）。
      while (guard < MAX_LIB_PAGES) {
        const data = await api(`/api/files?${buildParams(offset).toString()}`);
        const incoming = data.files || [];
        total = Number(data.total) || 0;
        if (!incoming.length) break;
        collected = collected.concat(incoming);
        offset += incoming.length;
        guard += 1;
        if (collected.length >= total) break;
      }
      state.libTotal = total || collected.length;
      state.files = collected;
      if (!append) {
        state.libShow = LIB_RENDER_STEP;
        const valid = new Set(state.files.map((f) => f.id));
        state.libSelection = new Set([...state.libSelection].filter((id) => valid.has(id)));
      }
      renderFiles();
      updateNavCounts();
      if (showToast) toast("视频库已刷新", "success");
    } catch (err) {
      if (showToast) toast(err.message, "error");
    }
  }

  function renderFiles() {
    const grid = $("#libraryGrid");
    const files = state.files;
    const total = Math.max(Number(state.libTotal) || 0, files.length);
    $("#libraryEmpty").hidden = total > 0;
    $("#libraryToolbar").hidden = total === 0;

    const totalSize = files.reduce((acc, f) => acc + (Number(f.size) || 0), 0);
    const mergedCount = files.filter((f) => f.kind === "merged").length;
    $("#libraryStats").innerHTML = "";
    // "全部文件"用服务端返回的真实总数，不受本页条数影响。
    [["全部文件", total], ["合并成片", mergedCount], ["本页占用", formatBytes(totalSize)]].forEach(([label, value]) => {
      const box = el("div", "stat-box");
      box.appendChild(el("strong", "", String(value)));
      box.appendChild(el("span", "", label));
      $("#libraryStats").appendChild(box);
    });

    grid.innerHTML = "";
    // 只画一部分卡片：条数上千时全部画会卡住页面，但总数与全选仍按真实条数算。
    const shown = files.slice(0, Math.max(state.libShow, LIB_RENDER_STEP));
    shown.forEach((file) => grid.appendChild(buildLibraryCard(file)));
    if (shown.length < files.length) {
      const more = el("button", "btn ghost grid-more", `显示更多（已显示 ${shown.length} / ${files.length}）`);
      more.type = "button";
      more.id = "libLoadMore";
      more.addEventListener("click", () => {
        state.libShow += LIB_RENDER_STEP;
        renderFiles();
      });
      grid.appendChild(more);
    } else if (files.length < total) {
      // 极端情况：库里条数超过补拉上限，还没取全，点一下继续向后取。
      const more = el("button", "btn ghost grid-more", `加载更多（已取 ${files.length} / ${total}）`);
      more.type = "button";
      more.id = "libLoadMore";
      more.addEventListener("click", () => {
        more.disabled = true;
        loadFiles(false, true);
      });
      grid.appendChild(more);
    }
    updateLibrarySelectionUI();
  }

  function buildLibraryCard(file) {
    const card = el("article", "library-card");
    card.dataset.id = file.id;
    const selected = state.libSelection.has(file.id);

    const thumb = el("button", "library-thumb");
    thumb.type = "button";
    thumb.title = "预览播放";
    if (file.cover) {
      const img = document.createElement("img");
      img.src = file.cover;
      img.alt = "";
      img.loading = "lazy";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => img.remove());
      thumb.appendChild(img);
    }
    thumb.appendChild(el("span", `lib-kind${file.kind === "merged" ? " merged" : ""}`, file.kind === "merged" ? "合集成片" : "单集视频"));
    if (file.duration) thumb.appendChild(el("span", "lib-duration", formatDuration(file.duration)));
    const overlay = el("span", "play-overlay");
    const circle = el("span");
    circle.innerHTML = ICONS.play;
    overlay.appendChild(circle);
    thumb.appendChild(overlay);
    thumb.addEventListener("click", () => openPlayer(file));

    const check = el("label", "lib-check");
    check.title = "选择用于打包或删除";
    check.addEventListener("click", (event) => event.stopPropagation());
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = selected;
    box.setAttribute("aria-label", `选择文件：${file.name}`);
    box.addEventListener("change", () => {
      if (box.checked) state.libSelection.add(file.id);
      else state.libSelection.delete(file.id);
      updateLibrarySelectionUI();
    });
    check.appendChild(box);
    check.appendChild(el("span", "custom-check"));
    thumb.appendChild(check);
    card.appendChild(thumb);

    const body = el("div", "library-body");
    body.appendChild(el("h4", "", file.title || file.name));
    const meta = el("div", "lib-meta");
    const parts = [formatBytes(file.size)];
    if (file.width && file.height) parts.push(`${file.width}×${file.height}`);
    parts.push(formatTime(file.created_at));
    parts.forEach((p, i) => {
      if (i > 0) meta.appendChild(el("i", "", "·"));
      meta.appendChild(el("span", "", p));
    });
    body.appendChild(meta);
    card.appendChild(body);

    const actions = el("div", "library-actions");
    const dl = el("a", "btn secondary");
    dl.href = file.download_url;
    dl.innerHTML = `${ICONS.download}<span>保存到电脑</span>`;
    // 视频可能已经在资源管理器里被移走或删掉：先探一次，避免下载链接直接把 404 页面甩给用户。
    dl.addEventListener("click", async (ev) => {
      ev.preventDefault();
      try {
        const resp = await fetch(file.download_url, { method: "HEAD" });
        if (!resp.ok) {
          toast("文件已不在磁盘上，已从视频库移除。", "error");
          await loadFiles();
          return;
        }
      } catch (_) { /* 探测失败就照常下载，让服务端给出准确错误 */ }
      window.location.href = file.download_url;
    });
    actions.appendChild(dl);
    // 视频本来就在电脑上，「保存到电脑」只是再导出一份；真正想找文件的人需要的是这个。
    const reveal = el("button", "btn ghost lib-reveal");
    reveal.type = "button";
    reveal.title = "在电脑的文件管理器里打开这个视频所在的文件夹";
    reveal.innerHTML = `${ICONS.folder}<span>打开文件夹</span>`;
    reveal.addEventListener("click", () => revealFile(file));
    actions.appendChild(reveal);
    const del = el("button", "icon-btn");
    del.type = "button";
    del.title = "删除文件";
    del.setAttribute("aria-label", "删除文件");
    del.innerHTML = ICONS.trash;
    del.addEventListener("click", () => deleteFile(file));
    actions.appendChild(del);
    card.appendChild(actions);
    return card;
  }

  function updateLibrarySelectionUI() {
    const count = state.libSelection.size;
    // 分母要用真实总数，否则库里有 70 条时只会显示「已选 0 / 60 项」。
    const total = Math.max(Number(state.libTotal) || 0, state.files.length);
    const all = total > 0 && count === total;
    const some = count > 0 && count < total;
    const selectAll = $("#libSelectAll");
    selectAll.checked = all;
    selectAll.indeterminate = some;
    $("#libSelectionSummary").textContent = `已选 ${count} / ${total} 项`;
    $("#libDownloadZip").disabled = count === 0;
    $("#libDeleteSelected").disabled = count === 0;
    $$(".library-card", $("#libraryGrid")).forEach((card) => {
      const checked = state.libSelection.has(card.dataset.id);
      const box = $("input[type=checkbox]", card);
      if (box) box.checked = checked;
      card.style.borderColor = checked ? "var(--green)" : "";
      card.style.boxShadow = checked ? "0 0 0 3px rgba(31,111,92,.08), var(--shadow-s)" : "";
    });
  }

  // 让本机文件管理器跳到这个文件所在的目录（Windows 会顺带选中它）。
  async function revealFile(file) {
    try {
      const data = await api(`/api/files/${file.id}/reveal`, { method: "POST" });
      toast(data && data.folder ? `已打开：${data.folder}` : "已在电脑上打开所在文件夹", "success");
    } catch (err) {
      toast(err.message, "error");
      // 后端已把这个文件从库里删掉了，前端跟着刷新，卡片不该继续留在列表里。
      if (err.code === "file_missing") await loadFiles();
    }
  }

  async function deleteFile(file) {
    if (!window.confirm(`确定删除「${file.name}」吗？\n文件会从电脑磁盘中移除，无法恢复。`)) return;
    try {
      await api(`/api/files/${file.id}`, { method: "DELETE" });
      state.libSelection.delete(file.id);
      await loadFiles();
      toast("文件已删除");
    } catch (err) { toast(err.message, "error"); }
  }

  async function deleteSelectedFiles() {
    const ids = [...state.libSelection];
    if (!ids.length) return;
    if (!window.confirm(`确定删除选中的 ${ids.length} 个文件吗？\n文件会从电脑磁盘中移除，无法恢复。`)) return;
    let removed = 0;
    const errors = [];
    for (const id of ids) {
      try {
        await api(`/api/files/${id}`, { method: "DELETE" });
        state.libSelection.delete(id);
        removed += 1;
      } catch (err) { errors.push(err.message); }
    }
    await loadFiles();
    if (removed) toast(`已删除 ${removed} 个文件`);
    if (errors.length) toast(errors[0], "error");
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  async function downloadSelectedZip() {
    const ids = [...state.libSelection];
    if (!ids.length) return;
    const btn = $("#libDownloadZip");
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "正在打包…";
    try {
      const resp = await fetch("/api/files/archive", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids }),
      });
      if (!resp.ok) {
        let message = `打包失败（${resp.status}）`;
        try { const data = await resp.json(); if (data.error) message = data.error; } catch (_) { /* ignore */ }
        throw new Error(message);
      }
      const blob = await resp.blob();
      triggerBlobDownload(blob, `ReelPorter-素材-${new Date().toISOString().slice(0, 10)}.zip`);
      toast("压缩包已生成，浏览器开始下载", "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.innerHTML = old;
      updateLibrarySelectionUI();
    }
  }

  /* ------------------------------ Parse history ------------------------------ */
  async function loadHistory(showToast = false, append = false) {
    try {
      const start = append ? state.histItems.length : 0;
      let collected = append ? state.histItems.slice() : [];
      let total = 0;
      let offset = start;
      let guard = 0;
      const buildParams = (off) => {
        const params = new URLSearchParams({ limit: String(HIST_PAGE), offset: String(off) });
        if (state.histQuery) params.set("q", state.histQuery);
        if (state.histSort) params.set("sort", state.histSort);
        return params;
      };
      while (guard < MAX_HIST_PAGES) {
        const data = await api(`/api/history?${buildParams(offset).toString()}`);
        const incoming = data.items || [];
        total = Number(data.total) || 0;
        if (!incoming.length) break;
        collected = collected.concat(incoming);
        offset += incoming.length;
        guard += 1;
        if (collected.length >= total) break;
      }
      state.histTotal = total || collected.length;
      state.histItems = collected;
      if (!append) {
        state.histShow = HIST_RENDER_STEP;
        const valid = new Set(state.histItems.map((r) => r.id));
        state.histSelection = new Set([...state.histSelection].filter((id) => valid.has(id)));
      }
      renderHistory();
      updateNavCounts();
      if (showToast) toast("历史记录已刷新", "success");
    } catch (err) {
      if (showToast) toast(err.message, "error");
    }
  }

  function renderHistory() {
    const grid = $("#historyGrid");
    const items = state.histItems;
    const total = Math.max(Number(state.histTotal) || 0, items.length);
    $("#historyEmpty").hidden = total > 0;
    $("#historyToolbar").hidden = total === 0;

    $("#historyStats").innerHTML = "";
    [["解析记录", total], ["已选", state.histSelection.size]].forEach(([label, value], index) => {
      const box = el("div", "stat-box");
      const strong = el("strong", "", String(value));
      if (index === 1) strong.id = "histSelectedStat";
      box.append(strong, el("span", "", label));
      $("#historyStats").appendChild(box);
    });

    grid.innerHTML = "";
    const shown = items.slice(0, Math.max(state.histShow, HIST_RENDER_STEP));
    shown.forEach((record) => grid.appendChild(buildHistoryCard(record)));
    if (shown.length < items.length) {
      const more = el("button", "btn ghost grid-more", `显示更多（已显示 ${shown.length} / ${items.length}）`);
      more.type = "button";
      more.addEventListener("click", () => {
        state.histShow += HIST_RENDER_STEP;
        renderHistory();
      });
      grid.appendChild(more);
    } else if (items.length < total) {
      const more = el("button", "btn ghost grid-more", `加载更多（已取 ${items.length} / ${total}）`);
      more.type = "button";
      more.addEventListener("click", () => {
        more.disabled = true;
        loadHistory(false, true);
      });
      grid.appendChild(more);
    }
    updateHistorySelectionUI();
  }

  function buildHistoryCard(record) {
    const card = el("article", "library-card history-card");
    card.dataset.id = record.id;
    const selected = state.histSelection.has(record.id);

    const thumb = el("div", "library-thumb");
    thumb.title = "点击复制解析链接";
    if (record.cover) {
      const img = document.createElement("img");
      img.src = record.cover;
      img.alt = "";
      img.loading = "lazy";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => img.remove());
      thumb.appendChild(img);
    } else {
      const fallback = el("span", "thumb-fallback");
      fallback.innerHTML = ICONS.play;
      thumb.appendChild(fallback);
    }
    thumb.appendChild(el("span", "lib-kind", record.platform || "解析链接"));
    thumb.appendChild(el("span", "history-link", shortUrl(record.url)));
    thumb.addEventListener("click", () => copyHistoryLink(record));

    const check = el("label", "lib-check");
    check.title = "选择用于批量删除";
    check.addEventListener("click", (event) => event.stopPropagation());
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = selected;
    box.setAttribute("aria-label", `选择历史记录：${record.title || record.url}`);
    box.addEventListener("change", () => {
      if (box.checked) state.histSelection.add(record.id);
      else state.histSelection.delete(record.id);
      updateHistorySelectionUI();
    });
    check.appendChild(box);
    check.appendChild(el("span", "custom-check"));
    thumb.appendChild(check);
    card.appendChild(thumb);

    const body = el("div", "library-body");
    body.appendChild(el("h4", "", record.title || record.url));
    const meta = el("div", "lib-meta");
    meta.appendChild(el("span", "", formatTime(record.created_at)));
    meta.appendChild(el("i", "", "·"));
    meta.appendChild(el("span", "", shortUrl(record.url)));
    body.appendChild(meta);
    card.appendChild(body);

    const actions = el("div", "library-actions");
    const copy = el("button", "btn secondary");
    copy.type = "button";
    copy.innerHTML = `${ICONS.copy}<span>复制</span>`;
    copy.addEventListener("click", () => copyHistoryLink(record));
    actions.appendChild(copy);
    const del = el("button", "btn ghost danger-text");
    del.type = "button";
    del.innerHTML = `${ICONS.trash}<span>删除</span>`;
    del.addEventListener("click", () => deleteHistoryItem(record));
    actions.appendChild(del);
    card.appendChild(actions);
    return card;
  }

  function updateHistorySelectionUI() {
    const count = state.histSelection.size;
    const total = Math.max(Number(state.histTotal) || 0, state.histItems.length);
    const all = total > 0 && count === total;
    const some = count > 0 && count < total;
    const selectAll = $("#histSelectAll");
    selectAll.checked = all;
    selectAll.indeterminate = some;
    $("#histSelectionSummary").textContent = `已选 ${count} / ${total} 项`;
    $("#histDeleteSelected").disabled = count === 0;
    const stat = $("#histSelectedStat");
    if (stat) stat.textContent = String(count);
    $$(".history-card", $("#historyGrid")).forEach((card) => {
      const checked = state.histSelection.has(card.dataset.id);
      const box = $("input[type=checkbox]", card);
      if (box) box.checked = checked;
      card.style.borderColor = checked ? "var(--green)" : "";
      card.style.boxShadow = checked ? "0 0 0 3px rgba(31,111,92,.08), var(--shadow-s)" : "";
    });
  }

  async function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    if (!ok) throw new Error("浏览器拒绝了复制操作");
  }

  async function copyHistoryLink(record) {
    try {
      await copyText(record.url);
      toast("链接已复制，可粘贴回解析框", "success");
    } catch (err) {
      toast(`复制失败：${err.message}`, "error");
    }
  }

  async function deleteHistoryItem(record) {
    if (!window.confirm(`确定从历史记录中删除「${record.title || shortUrl(record.url)}」吗？\n只删除这条记录，已下载的视频不受影响。`)) return;
    try {
      await api("/api/history", { method: "DELETE", body: { ids: [record.id] } });
      state.histSelection.delete(record.id);
      await loadHistory();
      toast("历史记录已删除");
    } catch (err) { toast(err.message, "error"); }
  }

  async function deleteSelectedHistory() {
    const ids = [...state.histSelection];
    if (!ids.length) return;
    if (!window.confirm(`确定删除选中的 ${ids.length} 条历史记录吗？\n只删除记录，已下载的视频不受影响。`)) return;
    try {
      const data = await api("/api/history", { method: "DELETE", body: { ids } });
      state.histSelection.clear();
      await loadHistory();
      toast(`已删除 ${data.deleted || ids.length} 条历史记录`);
    } catch (err) { toast(err.message, "error"); }
  }

  /* ------------------------------ Player ------------------------------ */
  function openPlayer(file) {
    const modal = $("#playerModal");
    const video = $("#playerVideo");
    $("#playerTitle").textContent = file.title || file.name;
    const metaParts = [formatDuration(file.duration), formatBytes(file.size)];
    if (file.width && file.height) metaParts.splice(1, 0, `${file.width}×${file.height}`);
    $("#playerMeta").textContent = metaParts.filter(Boolean).join(" · ");
    const dl = $("#playerDownload");
    dl.href = file.download_url;
    dl.setAttribute("download", file.name || "");
    video.src = `/api/files/${file.id}/stream`;
    modal.hidden = false;
    document.body.style.overflow = "hidden";
    video.play().catch(() => { /* autoplay may be blocked; user can press play */ });
  }

  function closePlayer() {
    const video = $("#playerVideo");
    video.pause();
    video.removeAttribute("src");
    video.load();
    $("#playerModal").hidden = true;
    document.body.style.overflow = "";
  }

  function openUpdate() {
    $("#updateModal").hidden = false;
    // 打开面板先用缓存结果（10 分钟内不重复请求 GitHub），用户想强制刷新再点「检查更新」。
    checkUpdate(false);
  }

  function closeUpdate() {
    $("#updateModal").hidden = true;
  }

  /* ------------------------------ Events ------------------------------ */
  function bindEvents() {
    $$(".nav-btn").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));
    $$("[data-go]").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.go)));

    $("#urlInput").addEventListener("input", () => { refreshQueueFromInput(); });
    $("#urlInput").addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") { event.preventDefault(); startParse(); }
    });
    $("#parseBtn").addEventListener("click", startParse);
    $("#pasteClipboard").addEventListener("click", async () => {
      try {
        const text = await navigator.clipboard.readText();
        if (!text || !text.trim()) { toast("剪贴板里没有文字内容", "error"); return; }
        const input = $("#urlInput");
        input.value = input.value.trim() ? `${input.value.trim()}\n${text.trim()}` : text.trim();
        refreshQueueFromInput();
        input.focus();
        const n = extractUrls(text).length;
        toast(n ? `已粘贴 ${n} 条链接` : "已粘贴内容");
      } catch (_) {
        toast("浏览器未授权读取剪贴板，请在输入框里按 Ctrl+V 粘贴", "error");
        $("#urlInput").focus();
      }
    });

    $("#clearResult").addEventListener("click", clearResult);
    $("#loadCollectionBtn").addEventListener("click", () => {
      const url = $("#loadCollectionBtn").dataset.url;
      if (!url) return;
      const input = $("#urlInput");
      input.value = url;
      refreshQueueFromInput();
      startParse();
    });
    $("#selectAll").addEventListener("change", (event) => {
      if (!state.parsed) return;
      if (event.target.checked) {
        state.parsed.items.forEach((it) => { if (!it.needs_login) state.selection.add(it.token); });
      } else {
        state.selection.clear();
      }
      updateSelectionUI();
    });
    $("#clearSelection").addEventListener("click", () => {
      state.selection.clear();
      updateSelectionUI();
    });
    $("#batchMode").addEventListener("change", (event) => {
      state.batchMode = Boolean(event.target.checked);
      updateSelectionUI();
    });
    $("#expandAllGroups").addEventListener("click", () => setAllGroupsCollapsed(false));
    $("#collapseAllGroups").addEventListener("click", () => setAllGroupsCollapsed(true));
    $$("#mergeSwitch button").forEach((btn) => btn.addEventListener("click", () => applyMergeMode(btn.dataset.merge === "on")));
    $("#submitBtn").addEventListener("click", submitJob);

    $("#refreshAll").addEventListener("click", async () => {
      const btn = $("#refreshAll");
      btn.classList.add("is-spinning");
      try {
        await Promise.all([loadHealth(), loadJobs(), loadFiles(), loadHistory()]);
        toast("数据已刷新");
      } finally {
        btn.classList.remove("is-spinning");
      }
    });

    $("#openSettings").addEventListener("click", openSettings);
    $("#openUpdate").addEventListener("click", openUpdate);
    $$("[data-close-update]").forEach((node) => node.addEventListener("click", closeUpdate));
    $("#closeSettings").addEventListener("click", closeSettings);
    $("#settingsOverlay").addEventListener("click", closeSettings);
    $("#saveOptions").addEventListener("click", saveSettings);
    $("#checkUpdate").addEventListener("click", () => checkUpdate(true));
    $("#applyUpdate").addEventListener("click", applyUpdate);
    $("#resetOptions").addEventListener("click", () => {
      state.settings = { source: "", cookies: "", cookies_tiktok: "", cookies_hongguo: "", proxy: "" };
      persistSettings();
      $("#optSource").value = "";
      $("#optCookies").value = "";
      $("#optCookiesTiktok").value = "";
      $("#optCookiesHongguo").value = "";
      $("#optProxy").value = "";
      toast("已恢复默认设置");
    });

    $("#jobSelectAll").addEventListener("change", (event) => {
      if (event.target.checked) state.jobs.forEach((j) => state.jobSelection.add(j.id));
      else state.jobSelection.clear();
      updateJobSelectionUI();
    });
    $("#clearSelectedJobs").addEventListener("click", () => clearJobs(false));
    $("#clearAllJobs").addEventListener("click", () => clearJobs(true));

    $("#libSelectAll").addEventListener("change", (event) => {
      if (event.target.checked) state.files.forEach((f) => state.libSelection.add(f.id));
      else state.libSelection.clear();
      updateLibrarySelectionUI();
    });
    // 搜索走服务端（库里可能有上千个文件，只筛已加载的会漏）。
    let libSearchTimer = null;
    $("#libSearch").addEventListener("input", (event) => {
      const value = event.target.value.trim();
      if (libSearchTimer) clearTimeout(libSearchTimer);
      libSearchTimer = setTimeout(() => {
        state.libQuery = value;
        state.libSelection.clear();
        loadFiles();
      }, 280);
    });
    $("#libSort").addEventListener("change", (event) => {
      state.libSort = event.target.value || "recent";
      state.libSelection.clear();
      loadFiles();
    });
    $("#libDownloadZip").addEventListener("click", downloadSelectedZip);
    $("#libDeleteSelected").addEventListener("click", deleteSelectedFiles);

    $("#histSelectAll").addEventListener("change", (event) => {
      if (event.target.checked) state.histItems.forEach((r) => state.histSelection.add(r.id));
      else state.histSelection.clear();
      updateHistorySelectionUI();
    });
    let histSearchTimer = null;
    $("#histSearch").addEventListener("input", (event) => {
      const value = event.target.value.trim();
      if (histSearchTimer) clearTimeout(histSearchTimer);
      histSearchTimer = setTimeout(() => {
        state.histQuery = value;
        state.histSelection.clear();
        loadHistory();
      }, 280);
    });
    $("#histSort").addEventListener("change", (event) => {
      state.histSort = event.target.value || "recent";
      state.histSelection.clear();
      loadHistory();
    });
    $("#histDeleteSelected").addEventListener("click", deleteSelectedHistory);

    // 用户多半是去资源管理器里移走 / 删掉视频，再切回浏览器。
    // 回到页面的这一刻同步一次，卡片和统计数字就跟上磁盘的真实情况。
    window.addEventListener("focus", () => {
      if (state.view === "library") loadFiles();
      if (state.view === "history") loadHistory();
    });

    $$("[data-close-player]").forEach((node) => node.addEventListener("click", closePlayer));
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      if (!$("#playerModal").hidden) closePlayer();
      else if (!$("#updateModal").hidden) closeUpdate();
      else if ($("#settingsDrawer").classList.contains("is-open")) closeSettings();
    });
  }

  async function init() {
    loadSettings();
    bindEvents();
    // Browsers may restore textarea contents on refresh; pick those links back up.
    refreshQueueFromInput();
    // 并发是服务端状态，以服务端为准同步一次，避免本机 localStorage 与服务端不一致。
    syncServerSettings();
    await loadHealth();
    await Promise.all([loadJobs(), loadFiles(), loadHistory()]);
    updateNavCounts();
    // 不阻塞界面：检查更新是网络请求，失败也不该拖慢启动。
    autoCheckUpdate();
    setInterval(autoCheckUpdate, 6 * 60 * 60 * 1000);
    startPolling();
  }

  async function syncServerSettings() {
    try {
      const res = await api("/api/settings");
      if (res && typeof res.download_workers === "number") {
        state.settings.download_workers = clampWorkers(res.download_workers);
        if (typeof res.item_workers === "number") state.settings.item_workers = clampItemWorkers(res.item_workers);
        if (typeof res.range_connections === "number") state.settings.range_connections = clampRangeConnections(res.range_connections);
        persistSettings();
      }
    } catch (_) { /* 服务未就绪时忽略，保存设置时会再次推送 */ }
  }

  init();
})();
