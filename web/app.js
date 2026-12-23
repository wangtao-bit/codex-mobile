"use strict";
const $ = (id) => document.getElementById(id),
  input = document.querySelector("textarea");
let rows = [],
  projects = [],
  current = null,
  sessions = new Map(),
  multi = false,
  lastOverview = 0,
  state = {},
  next = null,
  prev = null,
  history = [],
  busy = false,
  polling = false,
  stamp = 0,
  lastRead = 0,
  host = "",
  timer,
  liveKey = "",
  view = "all",
  disconnected = false,
  recovering = false,
  needsSync = false,
  retryAt = 0,
  retryDelay = 0,
  lastState = 0,
  historyPending = false,
  historyRevision = null,
  interaction = 0;
const reads = new Set();
const drafts = new Map();
const android = /CodexMobileAndroid/.test(navigator.userAgent);
const installed = navigator.userAgent.match(
  /CodexMobileAndroid\/(\d+\.\d+(?:\.\d+)?)\b/,
)?.[1];
const appVersion =
  installed?.split(".").length === 2 ? installed + ".0" : installed;
let fileUploads = false,
  pendingAttachments = [],
  models = [],
  choice = null,
  preparing = false;
if (!android && "serviceWorker" in navigator)
  navigator.serviceWorker
    .register("/sw.js", { updateViaCache: "none" })
    .then((registration) => {
      if (registration.active && !registration.installing)
        return registration.update();
    })
    .catch(() => {});
let installPrompt;
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  installPrompt = e;
  if (!android && !$("login").hidden) $("install").hidden = false;
});
$("install").onclick = async () => {
  if (installPrompt) {
    await installPrompt.prompt();
    installPrompt = null;
    $("install").hidden = true;
  }
};

function el(tag, text, cls) {
  const n = document.createElement(tag);
  n.textContent = text || "";
  if (cls) n.className = cls;
  return n;
}
function icon(name) {
  const ns = "http://www.w3.org/2000/svg",
    svg = document.createElementNS(ns, "svg"),
    use = document.createElementNS(ns, "use");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}
function notify(s) {
  clearTimeout(timer);
  $("toast").textContent = s;
  $("toast").hidden = false;
  timer = setTimeout(() => ($("toast").hidden = true), 4200);
}
function page(id) {
  for (const n of ["login", "home", "chat"]) $(n).hidden = id !== n;
  $("brand").hidden = id === "chat";
  $("device").hidden = $("refresh").hidden = id !== "home";
  if (id !== "login") $("install").hidden = true;
}
function clear() {
  quotaPending = null;
  quotaNext = 0;
  $("homeQuota").replaceChildren();
  $("chatQuota").replaceChildren();
  resetMigration();
  showWake(null);
  resetComposer();
  stamp++;
  rows = [];
  projects = [];
  view = "all";
  collapsed.clear();
  searchCollapsed.clear();
  expanded.clear();
  drawReply({});
  $("viewer").close();
  closeFiles();
  current = null;
  sessions.clear();
  multi = false;
  for (const d of drafts.values())
    for (const p of d.pendingAttachments) if (p.url) URL.revokeObjectURL(p.url);
  drafts.clear();
  $("editor").close();
  $("accessSheet").close();
  $("sessionsSheet").close();
  $("chatName").value = "";
  for (const k of [
    "chatRoot",
    "chatProject",
    "chatLocation",
    "editHint",
    "editError",
    "switchRows",
  ])
    $(k).replaceChildren();
  state = {};
  history = [];
  input.value = "";
  $("modal").close();
  for (const k of [
    "rows",
    "past",
    "live",
    "approval",
    "error",
    "title",
    "folder",
  ])
    $(k).replaceChildren();
  $("modal").querySelector("pre").textContent = "";
  $("searchBox").value = "";
  $("machine").textContent = "";
  page("login");
}
function online(ok) {
  // A successful state lookup alone doesn't mean the history download worked.
  if (ok && !recovering) retryAt = retryDelay = 0;
  if (ok)
    for (const image of document.querySelectorAll("img[data-retry]")) {
      delete image.dataset.retry;
      image.src = image.src;
    }
  disconnected = !ok;
  if (!ok) {
    needsSync = true;
    $("networkText").textContent = navigator.onLine
      ? "暂时连不上电脑，正在重试"
      : "手机离线，等待网络恢复";
  }
  $("network").hidden = ok;
  $("sceneState").textContent = ok ? "已连接 · 加密传输" : "正在重连";
  $("device").classList.toggle("off", !ok);
  $("connection").classList.toggle("off", !ok);
  releaseBadge();
}
// Use the same authenticated send endpoint and never retry a write automatically.
function sendMultipart(body, signal) {
  return new Promise((resolve, reject) => {
    const req = new XMLHttpRequest();
    req.open("POST", "/api/send");
    const label = $("uploadStatus");
    label.hidden = false;
    label.textContent = "正在上传附件…";
    req.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total)
        label.textContent = "正在上传附件 " + Math.floor(e.loaded / e.total * 100) + "%";
    };
    req.upload.onload = () => { label.textContent = "已上传，正在发送…"; };
    req.onload = () => resolve(new Response(req.responseText, { status: req.status }));
    req.onabort = req.onerror = () => reject(Error("上传中断"));
    signal.addEventListener("abort", () => req.abort(), { once: true });
    req.send(body);
  });
}
async function api(op, data = {}, retry = true) {
  const multipart = op === "send" && data instanceof FormData;
  let r, result;
  const readOnly = [
    "usage",
    "info",
    "state",
    "list",
    "history",
    "process",
    "overview",
    "models",
    "files",
    "file",
  ].includes(op);
  const slow = ["history", "process", "list", "models", "file", "files"].includes(op);
  const ctrl = new AbortController(),
    timeout = setTimeout(
      () => ctrl.abort(),
      multipart ? 360000 : !readOnly ? 60000 : slow ? 45000 : 16000,
    );
  if (readOnly) reads.add(ctrl);
  try {
    r = multipart ? await sendMultipart(data, ctrl.signal) : await fetch("/api/" + op, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
      signal: ctrl.signal,
    });
    // Keep the deadline through the body. A relay may stall after headers.
    if (r.status !== 401) result = await r.json();
  } catch (e) {
    if (op === "usage") throw e; // Account lookup must not trigger chat reconnection.
    // A Wi-Fi/cellular handoff can invalidate the old socket. Retry a single
    // read on the new route, never a write or an expired request.
    if (
      retry &&
      !ctrl.signal.aborted &&
      navigator.onLine &&
      !disconnected &&
      ["state", "overview", "info", "list", "history"].includes(op) &&
      e.name === "TypeError"
    ) {
      return api(op, data, false);
    }
    if (e.name === "SyntaxError" && r && r.status < 500) {
      online(true);
      throw Error(`电脑响应格式异常 (${r.status})`);
    }
    online(false);
    if (!readOnly) historyPending = true;
    throw Error(
      readOnly
        ? "暂时连不上电脑，正在重试"
        : "操作结果未确认，重连后请先核对，避免重复提交。",
    );
  } finally {
    clearTimeout(timeout);
    reads.delete(ctrl);
  }
  if (r.status === 401) {
    online(true);
    needsSync = false;
    clear();
    throw Error("请重新配对");
  }
  if (op !== "usage") online(true);
  if (!r.ok) {
    const error = Error(result.error || "请求失败");
    error.code = result.code;
    throw error;
  }
  if (op === "info") {
    fileUploads = result.fileUploads === true;
    showWake(result.wake);
    const target = result.migrateTo;
    const ready = !android || (appVersion && versionNumber(appVersion) >= versionNumber("3.15.0"));
    $("migration").hidden = !ready || target !== "https://139.155.147.154/";
    if (!$("migration").hidden) $("switchRelay").href = target;
  }
  return result;
}
function showWake(wake) {
  const cards = wake?.devices || [];
  const link = wake?.url || "";
  const valid = /^https:\/\/[a-z0-9-]+\.[a-z0-9-]+\.ts\.net:8744\/$/.test(link) &&
    new URL(link).hostname.split(".").slice(1).join(".") ===
      location.hostname.split(".").slice(1).join(".");
  for (const id of ["wakeNow", "wakePage"]) {
    const a = $(id);
    a.hidden = !valid;
    if (valid) {
      a.href = link;
      // The Android shell opens external main-frame links in the system browser.
      a.target = android ? "_self" : "_blank";
    } else a.removeAttribute("href");
  }
  $("wakeDetails").hidden = !cards.length && !valid;
  $("wakeCards").textContent = cards.map((d) =>
    `${d.name} · ${d.connected ? "已接网线" : "未接网线"}\n${d.mac.toUpperCase()}`,
  ).join("\n");
  $("wakeHint").textContent = valid
    ? "先把唤醒页保存到手机主屏幕。电脑挂起后可从那里发送请求。"
    : cards.length ? "系统已允许网卡唤醒。外出时需要支持远程唤醒的路由器或常开设备，请先在电脑旁实测。" : "";
}
async function run(fn) {
  if (busy) return;
  interaction++;
  busy = true;
  try {
    await fn();
  } catch (e) {
    notify(e.message);
  } finally {
    busy = false;
  }
}
async function modal(title, text, yes = "", no = "关闭") {
  return (await choose(title, text, yes, no)) === "yes";
}
function choose(title, text, yes, no, canFork = false) {
  const box = $("modal");
  box.querySelector("h2").textContent = title;
  box.querySelector("pre").textContent = text;
  $("cancel").textContent = no;
  $("ok").hidden = !yes;
  $("ok").textContent = yes;
  const danger = [
    "放弃",
    "停止任务",
    "退出配对",
    "退出会话",
    "开启完全访问",
    "开启自动审核",
  ].includes(yes);
  box.classList.toggle("danger", danger);
  box.classList.toggle("deviceSheet", !$("updates").hidden);
  $("fork").hidden = !canFork;
  return new Promise((resolve) => {
    box.onclose = () => resolve(box.returnValue);
    $("fork").onclick = () => box.close("fork");
    $("cancel").onclick = () => box.close("no");
    $("ok").onclick = () => box.close("yes");
    box.returnValue = "";
    box.showModal();
  });
}
function age(t) {
  const d = Math.max(0, Date.now() / 1000 - t);
  return d < 60
    ? "刚刚"
    : d < 3600
      ? Math.floor(d / 60) + " 分钟"
      : d < 86400
        ? Math.floor(d / 3600) + " 小时"
        : new Date(t * 1000).toLocaleDateString("zh-CN", {
            month: "numeric",
            day: "numeric",
          });
}
const collapsed = new Set(),
  searchCollapsed = new Set(),
  expanded = new Set();
function threadTitle(t) {
  return t.forkedFromId ? "分支 · " + t.name : t.name;
}
function threadRow(t, subtitle) {
  const mine = sessions.get(t.id),
    btn = el("button", "", mine ? "row mine" : "row");
  const label = el("span", "", "grow");
  label.append(el("b", threadTitle(t) || "未命名会话"));
  const draft =
    current?.id === t.id ? { text: input.value, pendingAttachments } : drafts.get(t.id);
  const sub = [
    draft && (draft.text || draft.pendingAttachments.length) ? "草稿" : "",
    subtitle,
  ]
    .filter(Boolean)
    .join(" · ");
  if (sub) label.append(el("small", sub));
  if (mine?.pending || mine?.error) btn.classList.add("attention");
  btn.append(
    icon(
      mine ? "smartphone" : t.forkedFromId ? "git-fork" : "message-square-text",
    ),
    label,
    el(
      "time",
      mine?.pending
        ? (mine.needsReply ? "待回复" : "待审批")
        : mine?.error
          ? "任务出错"
          : mine?.active
            ? "执行中"
            : mine
              ? "已加入"
              : age(t.updated),
    ),
  );
  btn.onclick = () => run(() => openChat(t));
  return btn;
}
const views = { all: "我的项目", recent: "最近会话", mineOnly: "手机加入" };
function drawRows() {
  const q = $("searchBox").value.trim().toLowerCase(),
    list = $("rows");
  $("clearSearch").hidden = !$("searchBox").value;
  for (const id of Object.keys(views))
    $(id).setAttribute("aria-pressed", String(view === id));
  $("mineOnly").classList.toggle(
    "activeTask",
    [...sessions.values()].some((c) => c.active || c.pending),
  );
  const names = new Map(projects.map((p) => [p.id, p.name]));
  const sorted = rows
    .filter((t) => view !== "mineOnly" || sessions.has(t.id))
    .filter((t) =>
      [t.name, t.cwd, names.get(t.projectId)]
        .join(" ")
        .toLowerCase()
        .includes(q),
    )
    .sort((a, b) => b.updated - a.updated);
  const grouped = new Map(projects.map((p) => [p.id, []]));
  const other = [];
  for (const t of sorted) (grouped.get(t.projectId) || other).push(t);
  const groups =
    view === "all"
      ? projects
          .map((p) => [p, grouped.get(p.id)])
          .filter(([, items]) => !q || items.length)
      : [];
  if (view === "all" && other.length)
    groups.push([{ id: null, name: "未归类" }, other]);
  $("listTitle").textContent = q ? `搜索结果 · ${sorted.length}` : views[view];
  const fold = $("foldAll");
  fold.hidden = !!q || !groups.length;
  const closed = q ? searchCollapsed : collapsed;
  const someOpen = () => groups.some(([p]) => !closed.has(p.id));
  fold.textContent = someOpen() ? "全部收起" : "全部展开";
  fold.onclick = () => {
    const closeAll = someOpen();
    for (const [p] of groups)
      if (closeAll) closed.add(p.id);
      else closed.delete(p.id);
    drawRows();
  };
  list.replaceChildren();
  for (const [p, items] of groups) {
    const folder = el("div", "", "project"),
      toggle = el("button", "", "projectHead"),
      glyph = el("span", "", "folderGlyph");
    const children = el("div", "", "children");
    toggle.append(
      glyph,
      el("span", p.name, "grow"),
      el("small", String(items.length)),
      icon("chevron-down"),
    );
    function show(open) {
      children.hidden = !open;
      glyph.replaceChildren(icon(open ? "folder-open" : "folder"));
      toggle.setAttribute("aria-expanded", String(open));
    }
    show(!closed.has(p.id));
    toggle.onclick = () => {
      show(children.hidden);
      if (children.hidden) closed.add(p.id);
      else closed.delete(p.id);
      fold.textContent = someOpen() ? "全部收起" : "全部展开";
    };
    const all = q || expanded.has(p.id);
    for (const t of all ? items : items.slice(0, 5))
      children.append(threadRow(t));
    if (!items.length)
      children.append(
        el("small", next ? "加载更多会话后查看" : "暂无会话", "zero"),
      );
    if (!q && items.length > 5) {
      const more = el(
        "button",
        all ? "收起" : `再显示 ${items.length - 5} 条会话`,
        "expand",
      );
      more.append(icon("chevron-down"));
      more.setAttribute("aria-expanded", String(!!all));
      more.onclick = () => {
        if (all) expanded.delete(p.id);
        else expanded.add(p.id);
        drawRows();
      };
      children.append(more);
    }
    const bar = el("div", "", "line projectBar");
    bar.append(toggle);
    if (multi) {
      const add = el("button", "", "ic addProject");
      add.append(icon("plus"));
      add.setAttribute("aria-label", `在${p.name}新建会话`);
      add.onclick = () => editor(false, p.id);
      bar.append(add);
    }
    folder.append(bar, children);
    list.append(folder);
  }
  if (view !== "all" && sorted.length) {
    const panel = el("div", "", "project flat");
    for (const t of sorted)
      panel.append(threadRow(t, names.get(t.projectId) || "未归类"));
    list.append(panel);
  }
  if (!sorted.length && !groups.length) {
    const empty = el("div", "", "empty");
    empty.append(
      icon(
        q
          ? "search"
          : view === "mineOnly"
            ? "smartphone"
            : "message-square-text",
      ),
      el(
        "b",
        q
          ? "没有匹配的会话"
          : view === "mineOnly"
            ? "还没有加入会话"
            : "暂无会话",
      ),
      el(
        "p",
        q
          ? next
            ? "换个关键词，或加载更多会话后再搜。"
            : "试试其他关键词，或清空搜索。"
          : view === "mineOnly"
            ? "在项目里打开会话，点「加入会话」即可。"
            : "点上方「新建会话」开始对话。",
      ),
    );
    if (q || view === "mineOnly") {
      const btn = el("button", q ? "清空搜索" : "查看项目", "soft");
      btn.onclick = () => $(q ? "clearSearch" : "all").click();
      empty.append(btn);
    }
    list.append(empty);
  }
  $("more").hidden = !next || view === "mineOnly";
}
let quotaNext = 0, quotaPending = null;
function showQuota(weekly, fallback = "暂时无法获取") {
  const left = weekly?.remainingPercent;
  const valid = Number.isFinite(left) && left >= 0 && left <= 100;
  const reset = weekly?.resetsAt ? new Date(weekly.resetsAt * 1000) : null;
  for (const box of [$("homeQuota"), $("chatQuota")]) {
    box.classList.toggle("low", valid && left <= 10);
    box.replaceChildren(el("b", "周额度"));
    if (!valid) {
      box.append(el("small", fallback));
      continue;
    }
    box.append(el("strong", `剩余 ${left}%`));
    if (reset && Number.isFinite(reset.getTime())) {
      const time = reset.toLocaleTimeString("zh-CN", {
        hour: "2-digit", minute: "2-digit", hour12: false,
      });
      box.append(el("small", `${reset.getMonth() + 1}月${reset.getDate()}日 ${time} 重置`));
    }
    const bar = el("progress");
    bar.max = 100;
    bar.value = left;
    bar.setAttribute("aria-label", "本周剩余额度");
    box.append(bar);
  }
}
async function refreshQuota(force = false) {
  if (quotaPending || (!force && Date.now() < quotaNext) || document.hidden ||
      disconnected || !$("login").hidden) return;
  if (!$("homeQuota").childElementCount) showQuota(null, "正在读取…");
  const request = quotaPending = api("usage");
  const result = await request.catch(() => null);
  if (quotaPending !== request) return;
  quotaPending = null;
  const weekly = result?.weekly;
  const now = Date.now(), reset = weekly?.resetsAt * 1000;
  const expired = reset > 0 && reset <= now;
  showQuota(expired ? null : weekly, expired ? "正在重置…" : "暂时无法获取");
  quotaNext = weekly && !expired
    ? Math.min(now + 120000, reset || Infinity)
    : now + 30000;
}
async function list(more = false) {
  const version = stamp,
    r = await api("list", { cursor: more ? next : null });
  if (version !== stamp) return;
  lastRead = Date.now();
  syncSessions(r);
  projects = r.projects || [];

  next = r.cursor;

  rows = Array.from(
    new Map([...(more ? rows : []), ...r.rows].map((t) => [t.id, t])).values(),
  );

  drawRows();
}
async function home() {
  stash();
  stamp++;
  current = null;
  state = {};
  history = [];
  input.value = "";
  page("home");
  refreshQuota(true);
  await list();
}
async function start() {
  const info = await api("info");
  host = info.name;
  $("machine").textContent = host;
  online(true);
  await home();
  checkUpdate();
}
$("returnLegacy").hidden = !android || !navigator.userAgent.includes("CodexPrevious/1") ||
  location.origin !== "https://139.155.147.154";
let migrationExpiry;
function resetMigration() {
  clearTimeout(migrationExpiry);
  $("migrationCode").textContent = "";
  $("switchRelay").hidden = true;
  $("getMigration").hidden = false;
}
$("getMigration").onclick = async () => {
  const button = $("getMigration");
  button.disabled = true;
  try {
    const { code } = await api("migrate");
    if (!$("modal").open || !/^\d{10}$/.test(code)) return;
    $("migrationCode").textContent = code.slice(0, 5) + " " + code.slice(5);
    button.hidden = true;
    $("switchRelay").hidden = false;
    migrationExpiry = setTimeout(resetMigration, 295000);
  } catch (error) {
    notify(error.message);
  } finally {
    button.disabled = false;
  }
};
$("modal").addEventListener("close", resetMigration);
$("code").oninput = (e) => {
  e.target.value = e.target.value
    .replace(/\D/g, "")
    .slice(0, 10)
    .replace(/^(\d{5})(\d+)/, "$1 $2");
};
$("pairForm").onsubmit = (e) => {
  e.preventDefault();
  run(async () => {
    const code = $("code").value.replace(/\s/g, "");
    if (code.length !== 10) throw Error("请输入 10 位数字");
    await api("pair", { code });
    $("code").value = "";
    await start();
  });
};
// The installed WebView and the PWA share the same HTTPS release channel.
const webVersion = document.querySelector('meta[name="codex-version"]').content;
const releaseFiles = [
  "/",
  "/app.js",
  "/rich.js",
  "/style.css",
  "/sw.js",
  "/markdown-it.min.js",
  "/purify.min.js",
  "/cjk.min.js",
  "/katex.min.js",
  "/horizon.png",
  "/icon-192.png",
  "/icon-512.png",
];
let available = null,
  appUpdate = null,
  dismissed = null,
  checking = null,
  applying = false;
function versionNumber(version) {
  if (
    typeof version !== "string" ||
    !/^(0|[1-9]\d{0,3})(\.(0|[1-9]\d{0,3})){2}$/.test(version)
  )
    throw Error("版本号无效，请检查电脑端发布文件。");
  return version.split(".").reduce((n, part) => n * 10000 + Number(part), 0);
}
function releaseBadge() {
  const btn = $("device");
  const update = appUpdate || available;
  const label = disconnected
    ? "正在重连"
    : appUpdate
      ? "App 更新"
      : available
        ? "发现新版"
        : "连接详情";
  if (btn.textContent !== label) {
    btn.textContent = label;
    if (document.createElementNS)
      btn.prepend(icon(update ? "cloud-download" : "settings-2"));
  }
  btn.setAttribute(
    "aria-label",
    update ? "发现新版，查看连接详情和更新" : "查看连接详情与更新",
  );
  btn.classList.toggle("hasUpdate", !!update && !disconnected);
  $("appNotice").hidden =
    !appUpdate || disconnected || dismissed === appUpdate.version;
}
$("later").onclick = () => {
  dismissed = appUpdate.version;
  releaseBadge();
};
$("showAppUpdate").onclick = () => $("device").click();
async function download(path, json = false) {
  const ctrl = new AbortController(),
    timeout = setTimeout(() => ctrl.abort(), json ? 18000 : 45000);
  try {
    // A query bypasses even the v3.0 worker's offline shell fallback.
    const response = await fetch(path + "?update=1", {
      cache: "no-store",
      redirect: "error",
      credentials: "omit",
      signal: ctrl.signal,
    });
    if (!response.ok) throw Error();
    return await (json ? response.json() : response.arrayBuffer());
  } catch {
    throw Error("更新源暂时不可用，请检查电脑和网络后重试。");
  } finally {
    clearTimeout(timeout);
  }
}
async function getRelease() {
  const { codex } = await download("/app.webmanifest", true);
  const number = versionNumber(codex?.version);
  if (number < versionNumber(webVersion))
    throw Error("电脑端版本更低，已取消更新。");
  if (
    typeof codex.notes !== "string" ||
    codex.notes.length > 500 ||
    !releaseFiles.every((path) => /^[0-9a-f]{64}$/.test(codex.sha256?.[path]))
  )
    throw Error("新版文件清单不完整，请稍后重试。");
  return number === versionNumber(webVersion) ? null : codex;
}
async function checkAndroid() {
  if (!android) return;
  $("androidUpdate").hidden = false;
  $("appVersion").textContent = `安卓 App ${installed || "版本未知"}`;
  const link = $("downloadApp");
  try {
    const release = await download("/android-release.json", true);
    if (!/^[0-9a-f]{64}$/.test(release?.sha256)) throw Error();
    appUpdate =
      versionNumber(release.version) > versionNumber(appVersion)
        ? release
        : null;
    if (appUpdate) {
      $("showAppUpdate").textContent =
        `安卓 App ${release.version} 可用，点击更新`;
      $("appStatus").textContent =
        (needsFileUpdate ? "发送文件需要更新 App。" : "") +
        "请先保存草稿。在浏览器下载后打开 APK，选择「更新」，无需卸载。";
      // A real same-frame link lets even the original WebView forward the tap
      // to Android's browser without sharing the paired session.
      link.href = `/Codex-Mobile.apk?sha256=${release.sha256}`;
      link.textContent = `下载 App ${release.version}`;
    } else {
      $("appStatus").textContent = "App 已是最新版本";
    }
  } catch {
    appUpdate = null;
    $("appStatus").textContent =
      "无法检查安卓安装包，请确认电脑端服务已更新后重试。";
  }
  link.hidden = !appUpdate;
  releaseBadge();
}
$("downloadApp").onclick = (event) => {
  try {
    if (applying || disconnected || !appUpdate)
      throw Error("请联网后重新检查更新。");
    assertIdle({ ...state, sessions: [...sessions.values()] });
  } catch (error) {
    event.preventDefault();
    $("appStatus").textContent = error.message;
  }
};
function displayUpdate(message) {
  $("releaseStatus").textContent =
    message ??
    (available
      ? `网页新版 ${available.version}\n${available.notes}\n更新后返回列表，保留有效配对。`
      : "网页已是最新版本");
  $("applyUpdate").hidden = !available;
}
async function checkUpdate(manual = false) {
  if (
    applying ||
    !$("login").hidden ||
    (!manual && (document.hidden || disconnected || state.active))
  )
    return;
  if (!checking)
    checking = Promise.all([getRelease(), checkAndroid()])
      .then(([web]) => web)
      .finally(() => {
        checking = null;
      });
  if (manual) {
    $("checkUpdate").disabled = true;
    $("applyUpdate").disabled = true;
    displayUpdate("正在检查更新…");
  }
  try {
    const before = available?.version;
    available = await checking;
    releaseBadge();
    if (manual || (before !== available?.version && !$("updates").hidden))
      displayUpdate();
  } catch (error) {
    if (manual) displayUpdate(error.message);
  } finally {
    if (manual) {
      $("checkUpdate").disabled = false;
      $("applyUpdate").disabled = false;
    }
  }
}
async function verifyRelease(release) {
  await Promise.all(
    releaseFiles.map(async (path) => {
      const bytes = await download(path);
      const digest = await crypto.subtle.digest("SHA-256", bytes);
      const hex = Array.from(new Uint8Array(digest), (b) =>
        b.toString(16).padStart(2, "0"),
      ).join("");
      if (hex !== release.sha256[path])
        throw Error("文件校验失败，未刷新。请重新检查更新。");
    }),
  );
  const latest = await getRelease();
  if (
    latest?.version !== release.version ||
    releaseFiles.some((path) => latest.sha256[path] !== release.sha256[path])
  )
    throw Error("电脑端版本已变化，请重新检查更新。");
}
function assertIdle(s) {
  if (
    input.value ||
    pendingAttachments.length ||
    preparing ||
    [...drafts.values()].some((d) => d.text || d.pendingAttachments.length)
  )
    throw Error("还有未发送的草稿，请先发送或清空后再更新。");
  if (s.approvals?.length || s.sessions?.some((c) => c.pending))
    throw Error("请先处理提问或审批，再更新。");
  if (s.active || s.sessions?.some((c) => c.active))
    throw Error("任务执行中，请等任务结束后再更新。");
}
$("checkUpdate").onclick = () => checkUpdate(true);
$("applyUpdate").onclick = async () => {
  if (applying || checking || !available) return;
  applying = true;
  for (const id of ["checkUpdate", "applyUpdate", "ok", "cancel"])
    $(id).disabled = true;
  try {
    assertIdle({});
    assertIdle(await api("list", { cursor: null }));
    displayUpdate("正在校验新版文件…");
    await verifyRelease(available);
    // Recheck every session after the download, including background tasks.
    const summary = await api("list", { cursor: null });
    assertIdle(summary);
    if (!summary.sessions && summary.owned)
      assertIdle(await api("state", { id: summary.owned }));
    if (
      document.hidden ||
      !navigator.onLine ||
      disconnected ||
      !$("modal").open ||
      !$("login").hidden
    )
      throw Error("已暂停更新，请在联网后回到前台重试。");
    displayUpdate("校验通过，正在加载新版…");
    location.reload();
  } catch (error) {
    displayUpdate(error.message);
  } finally {
    applying = false;
    for (const id of ["checkUpdate", "applyUpdate", "ok", "cancel"])
      $(id).disabled = false;
  }
};
$("modal").addEventListener("cancel", (e) => {
  if (applying) e.preventDefault();
});
$("device").onclick = () =>
  run(async () => {
    const startTime = performance.now();
    const { mode, ttl, persistent, compactSync, shared } = await api("info");
    const elapsed = Math.round(performance.now() - startTime);
    const minutes = Math.max(0, Math.ceil(ttl / 60));
    const remaining = `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
    $("webVersion").textContent = `网页版本 ${webVersion}`;
    $("updates").hidden = false;
    displayUpdate();
    checkUpdate(true);
    const exit = await modal(
      host,
      `${mode} · 已加密${shared ? " · 双端共享已启用" : ""}\n本次连接耗时 ${elapsed} 毫秒${compactSync ? " · 已启用增量同步" : ""}\n${persistent ? "已信任此手机 · 长期有效" : `授权剩余约 ${remaining}`}`,
      "退出配对",
      "关闭",
    );
    $("updates").hidden = true;
    if (
      exit &&
      (await modal(
        "退出配对？",
        persistent
          ? "退出会撤销此手机的长期授权并清空草稿。重新绑定需在电脑上运行 bash start.sh pair。不会中止已提交的任务。"
          : "退出不会中止任务，但会清空草稿。重新配对需要在电脑终端按回车换码。",
        "退出配对",
        "取消",
      ))
    ) {
      await api("logout");
      clear();
    }
  });
setInterval(() => checkUpdate(), 60000);
$("connection").onclick = () => $("device").click();
for (const tab of Object.keys(views))
  $(tab).onclick = () => {
    view = tab;
    drawRows();
  };
$("searchBox").oninput = () => {
  searchCollapsed.clear();
  drawRows();
};
$("clearSearch").onclick = () => {
  searchCollapsed.clear();
  $("searchBox").value = "";
  drawRows();
};
let refreshTimer;
$("refresh").onclick = () =>
  run(async () => {
    const btn = $("refresh");
    const reset = () => {
      btn.replaceChildren(icon("refresh-cw"));
      btn.setAttribute("aria-label", "刷新会话");
    };
    clearTimeout(refreshTimer);
    reset();
    btn.disabled = true;
    try {
      refreshQuota(true);
      await list();
      btn.replaceChildren(icon("check"));
      btn.setAttribute("aria-label", "会话已刷新");
      refreshTimer = setTimeout(reset, 1400);
    } finally {
      btn.disabled = false;
    }
  });
$("more").onclick = () => run(() => list(true));
$("backBtn").onclick = () => run(home);
const viewer = $("viewer");
function zoomPhoto(img) {
  const large = viewer.querySelector("img");
  large.alt = img.alt;
  large.onerror = () => {
    if (!viewer.open) return;
    viewer.close();
    if (fileSheet.open)
      $("fileStatus").textContent = "大图加载失败，请刷新重试";
    else notify("大图加载失败，请重新打开");
  };
  large.src = img.src;
  viewer.showModal();
}
viewer.onclick = () => viewer.close();
viewer.onclose = () => {
  const img = viewer.querySelector("img");
  img.onerror = null;
  img.removeAttribute("src");
};
// Keep unchanged DOM nodes (including open tool output, image and scroll state).
function reconcile(parent, entries) {
  const existing = new Map([...parent.children].map((n) => [n.dataset.key, n]));
  let cursor = parent.firstElementChild;
  for (const [key, item] of entries) {
    const old = existing.get(key),
      signature = JSON.stringify(item);
    let node = old;
    if (old?.signature !== signature) {
      node =
        item.kind === "notice"
          ? el("small", item.text, item.cls)
          : renderItem(item);
      node.dataset.key = key;
      node.signature = signature;
      if (old && old.tagName === "DETAILS") {
        node.open = old.open;
        const pre = node.querySelector("pre");
        if (pre) pre.scrollTop = old.querySelector("pre")?.scrollTop || 0;
      }
    }
    if (node !== cursor) parent.insertBefore(node, cursor);
    if (old && node !== old) old.remove();
    cursor = node.nextElementSibling;
    existing.delete(key);
  }
  for (const node of existing.values()) node.remove();
}
function showJump() {
  $("toBottom").hidden = !current || nearBottom();
}
$("timeline").addEventListener("scroll", showJump, { passive: true });
if (window.ResizeObserver) {
  const observer = new ResizeObserver(showJump);
  for (const id of ["timeline", "past", "live"]) observer.observe($(id));
}
$("toBottom").onclick = () => bottom();
const bottom = () => {
  $("timeline").scrollTop = $("timeline").scrollHeight;
};
function nearBottom() {
  const n = $("timeline");
  return n.scrollHeight - n.scrollTop - n.clientHeight < 110;
}
function appendTurn(entries, turn) {
  const isReply = (item) =>
    item.kind === "agentMessage" && item.phase !== "commentary";
  const fold =
    turn.status === "completed" &&
    !turn.error &&
    !turn.uncertain &&
    turn.items.some((item) => isReply(item) && item.text?.trim());
  // A follow-up from the user or a deliverable splits the process in place.
  let group;
  turn.items.forEach((item, i) => {
    const key = turn.id + ":" + (item.id || i);
    if (
      !fold ||
      item.kind === "turnProcess" ||
      isReply(item) ||
      ["userMessage", "imageGeneration", "exitedReviewMode"].includes(item.kind)
    ) {
      group = null;
      entries.push([key, item]);
    } else {
      if (!group) {
        group = { kind: "turnProcess", items: [] };
        entries.push(["process:" + key, group]);
      }
      group.items.push(item);
    }
  });
}
function drawPast() {
  const entries = [];
  $("older").hidden = !prev;
  for (const t of history) {
    if (state.active && t.id === state.active) continue;
    appendTurn(entries, t);
    if (t.error || (!t.uncertain && t.status === "interrupted"))
      entries.push([
        t.id + ":notice",
        {
          kind: "notice",
          text: t.error || "任务已停止",
          cls: t.error ? "bad" : "",
        },
      ]);
  }
  if (!entries.length && !state.active)
    entries.push([
      "empty",
      { kind: "notice", text: "在下方发送第一条任务", cls: "empty" },
    ]);
  reconcile($("past"), entries);
}
async function read(older = false, background = false) {
  const id = current.id,
    version = stamp,
    action = interaction,
    r = await api("history", {
      id,
      cursor: older ? prev : null,
      deferProcess: true,
      compact: !older,
      revision: older ? null : historyRevision,
    });
  if (version !== stamp || (background && action !== interaction)) return;
  if (!older) {
    historyPending = false;
    historyRevision = r.revision || null;
  }
  lastRead = Date.now();
  if (r.unchanged) return;
  const panel = $("timeline"),
    before = panel.scrollHeight,
    follow = nearBottom();
  const overlap =
    !older && r.turns.some((t) => t.id === history[history.length - 1]?.id);
  const keep = overlap
    ? history.slice(
        0,
        Math.max(
          0,
          history.findIndex((t) => t.id === r.turns[0].id),
        ),
      )
    : [];
  history = Array.from(
    new Map(
      (older ? [...r.turns, ...history] : [...keep, ...r.turns]).map((t) => [
        t.id,
        t,
      ]),
    ).values(),
  );
  if (!keep.length) prev = r.cursor;
  drawPast();
  if (older) panel.scrollTop += panel.scrollHeight - before;
  else if (follow) bottom();
}
function resetComposer() {
  $("attachmentSheet").close();
  $("picker").close();
  $("modelOptions").replaceChildren();
  choice = null;
  models = [];
  clearAttachments();
}
function effortName(value) {
  return (
    {
      none: "无",
      minimal: "极低",
      low: "轻度",
      medium: "中",
      high: "高",
      xhigh: "极高",
      max: "Max",
      ultra: "Ultra",
      persistent: "持续",
    }[value] ||
    value ||
    "默认"
  );
}
function selectedModel() {
  return models.find((m) => m.model === (choice || current).model);
}
function updateSend() {
  $("send").disabled =
    !!state.active ||
    !!state.approvals?.length ||
    state.access === "unknown" ||
    preparing ||
    $("composer").hasAttribute("aria-busy") ||
    (!input.value.trim() && !pendingAttachments.length);
}
input.oninput = updateSend;
function drawTools() {
  updateSend();
  const model = selectedModel(),
    settings = choice || current;
  $("modelName").textContent = model?.name || settings.model || "模型";
  $("strength").textContent = effortName(
    settings.effort || model?.defaultEffort,
  );
  $("chooseModel").disabled = !!state.active;
  $("attach").disabled = preparing;
  $("attach").title = "添加照片或文件";
}
async function loadModels() {
  const version = stamp;
  const data = await api("models", { id: current.id });
  if (version !== stamp || !current || state.owned !== current.id) return;
  models = data.models;
  drawTools();
}
function drawPicker() {
  const model = selectedModel();
  $("modelOptions").replaceChildren(
    ...models.map((m) => {
      const btn = el("button", m.name);
      btn.setAttribute("aria-pressed", String(m === model));
      if (!m.images) btn.append(el("small", "仅文字"));
      if (m === model) btn.append(icon("check"));
      btn.onclick = () => {
        if (m === model) return;
        const effort = (choice || current).effort;
        choice = { model: m.model };
        if (m.efforts.length)
          choice.effort = m.efforts.includes(effort) ? effort : m.defaultEffort;
        drawTools();
        drawPicker();
      };
      return btn;
    }),
  );
  const levels = model?.efforts || [];
  $("effortPanel").hidden = !levels.length;
  if (!levels.length) return;
  const slider = $("effort");
  slider.max = levels.length - 1;
  slider.disabled = levels.length === 1;
  const effort = (choice || current).effort;
  slider.value = Math.max(
    0,
    levels.indexOf(levels.includes(effort) ? effort : model.defaultEffort),
  );
  $("ticks").replaceChildren(
    ...levels.map((level, i) => {
      const tick = el("button", effortName(level));
      tick.onclick = () => {
        slider.value = i;
        slider.oninput();
      };
      return tick;
    }),
  );
  const highlight = () => {
    const label = effortName(levels[slider.value]);
    $("effortValue").textContent = label;
    slider.setAttribute("aria-valuetext", label);
    Array.from($("ticks").children).forEach((tick, i) =>
      tick.setAttribute("aria-pressed", String(i === slider.valueAsNumber)),
    );
  };
  slider.oninput = () => {
    choice = { model: model.model, effort: levels[slider.value] };
    highlight();
    drawTools();
  };
  highlight();
}
$("chooseModel").onclick = () =>
  run(async () => {
    if (!state.settings) throw Error("请先更新并重启电脑端服务");
    if (!models.length) await loadModels();
    if (!models.length) throw Error("电脑端暂未提供可选模型，请稍后重试");
    drawPicker();
    $("picker").showModal();
    $("modelOptions")
      .querySelector('[aria-pressed="true"]')
      ?.scrollIntoView({ block: "nearest" });
  });
$("done").onclick = () => $("picker").close();
$("picker").onclick = (e) => {
  if (e.target === $("picker")) {
    const r = e.target.getBoundingClientRect();
    if (
      e.clientX < r.left ||
      e.clientX > r.right ||
      e.clientY < r.top ||
      e.clientY > r.bottom
    )
      e.target.close();
  }
};

function clearAttachments() {
  for (const p of pendingAttachments) if (p.url) URL.revokeObjectURL(p.url);
  pendingAttachments = [];
  $("photos").value = $("documents").value = "";
  drawAttachments();
}
function drawAttachments() {
  updateSend();
  $("attachments").hidden = !pendingAttachments.length;
  $("attachments").replaceChildren(
    ...pendingAttachments.map((p, i) => {
      const tile = el("div"), remove = el("button", "", "removeAttachment");
      remove.type = "button";
      if (p.url) {
        const show = el("button"), img = el("img");
        show.type = "button";
        img.src = p.url;
        img.alt = `图片 ${i + 1}`;
        show.append(img);
        show.onclick = () => {
          viewer.querySelector("img").src = p.url;
          viewer.showModal();
        };
        tile.append(show);
      } else {
        tile.className = "docTile";
        const label = el("span");
        label.append(el("b", p.file.name), el("small", fileSize(p.file.size)));
        tile.title = p.file.name;
        tile.append(icon("doc"), label);
      }
      remove.append(icon("x"));
      remove.setAttribute("aria-label", p.url ? `移除图片 ${i + 1}` : "移除文件 " + p.file.name);
      remove.onclick = () => {
        if (busy || preparing) return;
        pendingAttachments.splice(i, 1);
        if (p.url) URL.revokeObjectURL(p.url);
        drawAttachments();
      };
      tile.append(remove);
      return tile;
    }),
  );
}
function dataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(Error("图片读取失败，请重新选择"));
    reader.readAsDataURL(file);
  });
}
async function preparePhoto(file) {
  if (!file.size || file.size > 24 * 1024 * 1024)
    throw Error("请选择不超过 24 MiB 的图片");
  if (!/^image\/(png|jpeg|webp|gif|heic|heif)$/i.test(file.type))
    throw Error("请选择 PNG、JPEG、WebP 或 GIF 图片");
  const url = URL.createObjectURL(file);
  try {
    const img = new Image();
    img.src = url;
    await img.decode().catch(() => {
      throw Error("无法读取图片，请转换为 JPEG 或 PNG 后重试");
    });
    const scale = Math.min(
      1,
      2560 / Math.max(img.naturalWidth, img.naturalHeight),
    );
    if (
      file.type === "image/gif" ||
      (scale === 1 &&
        file.size <= 2 * 1024 * 1024 &&
        !file.type.startsWith("image/hei"))
    )
      return file;
    const canvas = el("canvas");
    canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "white";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    const result = await new Promise((resolve) =>
      canvas.toBlob(resolve, "image/jpeg", 0.88),
    );
    if (!result) throw Error("图片压缩失败，请重选");
    return result;
  } finally {
    URL.revokeObjectURL(url);
  }
}
async function addAttachments(files, asFiles = false) {
  if (busy || preparing || !files.length) return;
  const version = stamp;
  preparing = true;
  $("send").disabled = true;
  drawTools();
  try {
    if (!state.settings) throw Error("请先更新并重启电脑端服务");
    if (pendingAttachments.length + files.length > 6) throw Error("每次最多发送 6 个附件");
    if (asFiles && !fileUploads) throw Error("请等待电脑端更新后再试");
    if (!asFiles && selectedModel()?.images === false) throw Error("当前模型不支持图片");
    const batch = [];
    for (const file of files) {
      batch.push(asFiles ? file : await preparePhoto(file));
      if (version !== stamp || state.owned !== current?.id) return;
    }
    const previous = pendingAttachments.filter(p => asFiles ? !p.url : !!p.url).map(p => p.file);
    const size = [...previous, ...batch].reduce((sum, file) => sum + file.size, 0);
    if (size > (asFiles ? 64 : 6) * 1024 * 1024)
      throw Error(asFiles ? "文件合计超过 64 MiB，请分批发送" : "图片压缩后合计超过 6 MiB，请分批发送");
    pendingAttachments.push(...batch.map(file =>
      asFiles ? { file } : { file, url: URL.createObjectURL(file) }
    ));
    drawAttachments();
    bottom();
  } catch (e) {
    notify(e.message);
  } finally {
    preparing = false;
    if (current) drawTools();
  }
}
const needsFileUpdate = android && (!appVersion || versionNumber(appVersion) < versionNumber("3.17.0"));
let pickerThread;
$("attach").onclick = () => {
  if (busy) return;
  if (!state.settings) return notify("请先更新并重启电脑端服务");
  if (appVersion === "3.0.0") return $("device").click();
  $("pickPhoto").disabled = selectedModel()?.images === false;
  if (needsFileUpdate) $("pickFileHint").textContent = "点此更新安卓 App 至 3.17.0 后选择文件";
  $("attachmentSheet").showModal();
};
$("closeAttachment").onclick = () => $("attachmentSheet").close();
for (const [source, field] of [["pickPhoto", "photos"], ["pickFile", "documents"]]) {
  const asFiles = field === "documents";
  $(source).onclick = async () => {
    $("attachmentSheet").close();
    if (asFiles && needsFileUpdate) return $("device").click();
    if (asFiles && !fileUploads) {
      try { await api("info"); } catch (e) { return notify(e.message); }
      return notify(fileUploads ? "文件发送已就绪，请再次选择文件" : "电脑端正在更新，请稍后再试");
    }
    pickerThread = current?.id;
    $(field).click();
  };
  $(field).onchange = (e) => {
    const files = Array.from(e.target.files);
    e.target.value = "";
    if (pickerThread === current?.id) addAttachments(files, asFiles);
  };
}
input.onpaste = (e) => {
  const files = Array.from(e.clipboardData?.files || []);
  if (files.length) {
    e.preventDefault();
    addAttachments(files, files.some(f => !f.type.startsWith("image/")));
  }
};

const accessModes = {
  read: ["只读", "eye", "可查看文件和分析代码，沙箱内不能写入或联网。"],
  default: [
    "默认权限",
    "shield-check",
    "可编辑工作区文件，需要额外权限时向你申请。",
  ],
  auto: [
    "自动审核",
    "brain",
    "可编辑工作区文件。由 Codex 评估并处理额外权限申请。",
    "Codex 可能在不询问你的情况下批准工作区外的操作或联网请求。自动审核也可能判断错误。",
  ],
  full: [
    "完全访问",
    "circle-alert",
    "不受工作区限制，可联网并执行命令，无需逐次批准。",
    "Codex 将能以你的 Ubuntu 账户权限读写工作区外的文件、联网和执行命令，不再逐次询问。可能造成数据丢失或泄露。仅对可信任务开启。",
  ],
};
function drawAccess(s, mine) {
  const button = $("chooseAccess"),
    label = accessModes[s.access]?.[0] || "核对权限";
  button.hidden = !mine;
  button.disabled = !!s.active || !!s.approvals.length;
  button.dataset.mode = s.access || "";
  $("accessName").textContent = s.access ? label : "访问权限";
  button.setAttribute("aria-label", `访问权限：${$("accessName").textContent}`);
  button
    .querySelector("use")
    .setAttribute(
      "href",
      "#i-" + (accessModes[s.access]?.[1] || "circle-alert"),
    );
  const sheet = $("accessSheet");
  if (button.hidden || button.disabled || sheet.dataset.mode !== s.access)
    sheet.close();
}
$("closeAccess").onclick = () => $("accessSheet").close();
$("chooseAccess").onclick = () => {
  if (busy) return;
  if (!state.access) return notify("请先重启电脑端新版服务");
  const sheet = $("accessSheet"),
    previous = state.access,
    id = current.id;
  sheet.dataset.mode = previous;
  $("accessScope").textContent = threadTitle(current);
  $("accessOptions").replaceChildren(
    ...Object.entries(accessModes).map(
      ([mode, [label, glyph, description, warning]]) => {
        const button = el("button"),
          text = el("span", "", "grow");
        button.dataset.mode = mode;
        button.setAttribute("aria-pressed", String(mode === previous));
        text.append(el("b", label), el("small", description));
        button.append(icon(glyph), text);
        if (mode === previous) button.append(icon("check"));
        button.onclick = () =>
          run(async () => {
            sheet.close();
            if (mode === previous) return;
            if (
              warning &&
              !(await modal(
                `开启${label}？`,
                `仅限「${threadTitle(current)}」\n\n${warning}\n\n切换会话或关闭手机不会撤销授权。`,
                `开启${label}`,
                "取消",
              ))
            )
              return;
            try {
              const s = await api("access", {
                id,
                mode,
                previous,
                confirmed: !!warning,
              });
              if (current?.id !== id) return;
              drawState(s);
              notify(`已切换为${label}`);
            } catch (error) {
              if (current?.id === id) needsSync = true;
              throw error;
            }
          });
        return button;
      },
    ),
  );
  sheet.showModal();
};

function clearReply() {
  const sheet = $("replySheet");
  sheet.close();
  delete sheet.dataset.key;
  $("replyFields").replaceChildren();
  $("replyForm").onsubmit = null;
  $("replyError").textContent = "";
}
$("replyLater").onclick = () => $("replySheet").close();
$("replyForm").oninput = () => ($("replyError").textContent = "");
$("replySheet").onclose = () => {
  for (const secret of $("replyFields").querySelectorAll('input[type=password]'))
    secret.value = "";
};

function drawReply(s) {
  const button = $("replyPrompt"), sheet = $("replySheet"), prompt = s.prompts?.[0];
  if (!prompt && !button.dataset.key) return;
  button.hidden = !prompt;
  if (sheet.dataset.key && sheet.dataset.key !== prompt?.id) clearReply();
  if (!prompt) {
    delete button.dataset.key;
    button.replaceChildren();
    button.onclick = null;
    return;
  }
  if (button.dataset.key === prompt.id) return;
  button.dataset.key = prompt.id;
  const title = prompt.questions[0].question, turn = s.active;
  button.replaceChildren(icon("circle-help"), el("span", "待回复 · " + title), icon("chevron-right"));
  button.onclick = () => {
    if (sheet.dataset.key !== prompt.id) {
      clearReply();
      sheet.dataset.key = prompt.id;
      const id = current.id, key = prompt.id;
      const fields = prompt.questions.map((q, i) => {
        const group = el("fieldset");
        const legend = el("legend");
        legend.append(el("small", [`${i + 1} / ${prompt.questions.length}`, q.header].filter(Boolean).join(" · ")), el("strong", q.question));
        group.append(legend);
        const options = q.options || [];
        for (const o of options) {
          const label = el("label"), radio = el("input"), body = el("span");
          radio.type = "radio";
          radio.name = "choice" + i;
          radio.value = o.label;
          body.append(el("b", o.label));
          if (o.description) body.append(el("small", o.description));
          label.append(radio, body);
          group.append(label);
        }
        const text = el(q.isSecret ? "input" : "textarea");
        if (!options.length || q.isOther) {
          if (q.isSecret) text.type = "password";
          text.autocomplete = "off";
          text.maxLength = 16000;
          text.placeholder = options.length ? "或输入其他回答…" : "输入你的回答…";
          text.setAttribute("aria-label", q.question);
          text.oninput = () => {
            const selected = group.querySelector(":checked");
            if (selected) selected.checked = false;
          };
          group.onchange = (event) => {
            if (event.target.type === "radio") text.value = "";
          };
          group.append(text);
        }
        $("replyFields").append(group);
        return () => group.querySelector(":checked")?.value ?? text.value;
      });
      $("replyForm").onsubmit = (event) => {
        event.preventDefault();
        run(async () => {
          const answers = fields.map((read) => read());
          const error = $("replyError");
          const missing = answers.findIndex((a) => !a.trim());
          if (missing !== -1) {
            error.textContent = `请先回答第 ${missing + 1} 题`;
            return;
          }
          error.textContent = "";
          $("submitReply").disabled = true;
          try {
            const nextState = await api("answer", { id, turn, key, answers });
            if (id === current?.id) {
              drawState(nextState);
              notify("已提交回答");
            }
          } catch (e) {
            needsSync = true;
            if (sheet.open) error.textContent = e.message;
            else notify(e.message);
          } finally {
            $("submitReply").disabled = false;
          }
        });
      };
    }
    sheet.showModal();
  };
}

function drawState(s) {
  const mine = s.owned === current.id,
    running = !!s.active,
    uncertain = history.at(-1)?.uncertain,
    follow = nearBottom();
  state = s;
  syncSessions(s);
  const blocked = !multi && !!s.owned;
  if (running) $("past").querySelector(".empty")?.remove();
  $("handoff").hidden = mine;
  $("composer").hidden = !mine;
  drawAccess(s, mine);
  $("release").hidden = !mine || running || !!s.approvals.length;
  $("stop").hidden = !running || !!s.desktopTurn;
  $("diff").hidden = !s.diff;
  $("take").disabled = blocked || !!uncertain || !!s.desktopTurn;
  $("new").disabled = blocked;
  $("status").classList.toggle("owned", mine);
  const desktopBusy =
    s.desktopTurn || (!mine && history.at(-1)?.status === "inProgress");
  $("status").classList.toggle("running", running || desktopBusy);
  $("status").textContent = desktopBusy
    ? "电脑正在回复"
    : mine
      ? running
        ? "正在回复"
        : s.shared
          ? "已加入 · 双端共享"
          : "手机已加入"
      : blocked
        ? "请先退出另一个会话"
        : uncertain
          ? "可能仍在运行 · 暂时只读"
          : "只读预览";
  if (s.prompts?.length) $("status").textContent = "有问题待回复";
  input.placeholder = running
    ? "可以写草稿，回复结束后发送"
    : "给 Codex 发送消息…";
  if (s.settings) Object.assign(current, s.settings);
  if (!mine || running) {
    choice = null;
    $("picker").close();
  }
  if (mine) drawTools();
  const key = s.revisions
    ? "rev:" + s.revisions.join(",")
    : JSON.stringify(s.live);
  if (liveKey !== key) {
    liveKey = key;
    reconcile(
      $("live"),
      s.live.map((item, i) => [item.id || String(i), item]),
    );
    if (follow) bottom();
  }
  $("error").textContent = s.error || "";
  drawReply(s);
  const box = $("approval"),
    a = s.approvals[0];
  box.hidden = !a;
  if (a && box.dataset.key !== a.id) {
    box.dataset.key = a.id;
    const btn = el("button", `待审批 ${s.approvals.length} 项 · 查看请求`);
    btn.onclick = () =>
      run(async () => {
        const id = current.id,
          allow = await modal(
            "本次操作审批",
            [a.reason, a.cwd, a.detail].filter(Boolean).join("\n\n"),
            "仅允许一次",
            "拒绝",
          );
        drawState(
          await api("approve", {
            id,
            key: a.id,
            decision: allow ? "accept" : "decline",
          }),
        );
      });
    box.replaceChildren(btn);
  }
}
function projectName(t) {
  return projects.find((p) => p.id === t.projectId)?.name || "项目外";
}
function syncSessions(r) {
  multi = Array.isArray(r.sessions);
  const list = multi
    ? r.sessions
    : r.owned
      ? [{ id: r.owned, active: r.active }]
      : [];
  const previous = sessions;
  sessions = new Map(list.map((s) => [s.id, s]));
  const waiting = list.filter((s) => s.pending && s.id !== current?.id);
  $("switchChats").hidden = !multi;
  $("sessionCount").hidden = !list.length;
  $("sessionCount").textContent = waiting.length ? "!" : list.length;
  $("sessionCount").classList.toggle("waiting", !!waiting.length);
  if (current && waiting.some((s) => !previous.get(s.id)?.pending))
    notify("其他会话有待处理请求，点右上角查看");
  const changed =
    JSON.stringify([...previous]) !== JSON.stringify([...sessions]);
  if (changed && $("sessionsSheet").open) drawSwitch();
  return changed;
}
function stash() {
  if (preparing) throw Error("请等待附件处理完成");
  if (
    current &&
    state.owned === current.id &&
    (input.value || pendingAttachments.length || choice)
  ) {
    drafts.set(current.id, { text: input.value, pendingAttachments, choice });
    pendingAttachments = [];
  }
  resetComposer();
  input.value = "";
}
function restoreDraft() {
  const d = drafts.get(current.id);
  if (!d || state.owned !== current.id) return;
  drafts.delete(current.id);
  input.value = d.text;
  pendingAttachments = d.pendingAttachments;
  choice = d.choice;
  drawAttachments();
}
function drawSwitch() {
  const list = $("switchRows");
  list.replaceChildren();
  const order = rows
    .filter((t) => sessions.has(t.id))
    .sort(
      (a, b) =>
        Number(!!sessions.get(b.id).pending) -
          Number(!!sessions.get(a.id).pending) || b.updated - a.updated,
    );
  for (const t of order) {
    const here = current?.id === t.id;
    const btn = threadRow(t, (here ? "当前 · " : "") + projectName(t));
    if (here) btn.setAttribute("aria-current", "true");
    btn.onclick = () =>
      run(async () => {
        $("sessionsSheet").close();
        if (!here) await openChat(t);
      });
    list.append(btn);
  }
}
$("switchChats").onclick = () =>
  run(() => {
    if (preparing) throw Error("请等待附件处理完成");
    drawSwitch();
    $("sessionsSheet").showModal();
  });
$("closeSessions").onclick = () => $("sessionsSheet").close();
$("showAll").onclick = () =>
  run(async () => {
    $("sessionsSheet").close();
    view = "all";
    $("searchBox").value = "";
    await home();
  });
function chatHeading() {
  $("title").textContent = threadTitle(current);
  $("folder").textContent =
    projects.find((p) => p.id === current.projectId)?.name || current.cwd;
}
function updateLocation() {
  const p = projects.find((p) => p.id === $("chatProject").value),
    editing = $("editor").dataset.mode === "edit";
  const roots = p?.roots || [];
  $("rootField").hidden = editing || roots.length < 2;
  $("chatRoot").replaceChildren(...roots.map((root) => new Option(root, root)));
  $("chatLocation").textContent = editing
    ? current.cwd
    : p
      ? roots[0] || "项目没有可用的本机工作目录"
      : "~/Codex/Mobile/ · 每个会话使用独立文件夹";
  $("saveChat").disabled = !editing && !!p && !roots.length;
  $("editHint").textContent = editing
    ? `移动只更改归类，不移动文件，也不改变工作目录。\n模型：${current.model || "沿用本机配置"}${current.effort ? " · " + effortName(current.effort) : ""}${current.forkedFromId ? "\n分支消息不会同步回原会话。" : ""}\n双端共享时，同一会话等本轮结束后再发送。不同会话可同时进行。`
    : p
      ? "新会话不继承聊天记录。多个任务共用项目文件，请避免同时修改同一文件。"
      : "不关联现有项目。以后可以在会话详情中更改归类。";
  $("editError").textContent = "";
}
$("chatRoot").onchange = () => {
  $("chatLocation").textContent = $("chatRoot").value;
};
$("chatProject").onchange = updateLocation;
function editor(editing = false, pid = "") {
  if (busy) return;
  if (preparing) return notify("请等待附件处理完成");
  if (!multi) return notify("请先在电脑上重启新版手机服务，再刷新会话列表");
  $("sessionsSheet").close();
  const box = $("editor");
  box.dataset.mode = editing ? "edit" : "create";
  $("editTitle").textContent = editing ? "会话详情" : "新建会话";
  $("saveChat").textContent = editing ? "保存更改" : "创建并打开";
  $("nameField").hidden = !editing;
  $("chatName").value = editing ? current.name : "";
  $("chatProject").replaceChildren(
    new Option("项目外（不归类）", ""),
    ...projects.map((p) => new Option(p.name, p.id)),
  );
  $("chatProject").value = projects.some((p) => p.id === pid) ? pid : "";
  updateLocation();
  box.showModal();
  refreshQuota(true);
}
$("createChat").onclick = () => editor();
$("quickCreate").onclick = () => editor(false, current?.projectId);
$("closeEditor").onclick = () => {
  if (!busy) $("editor").close();
};
$("editor").oncancel = (e) => {
  if (busy) e.preventDefault();
};
$("editForm").onsubmit = (e) => {
  e.preventDefault();
  run(async () => {
    const editing = $("editor").dataset.mode === "edit",
      projectId = $("chatProject").value,
      name = $("chatName").value.trim();
    $("editError").textContent = "";
    const controls = [...$("editForm").elements];
    controls.forEach((el) => (el.disabled = true));
    try {
      if (editing) {
        if (!name) throw Error("请输入会话名称");
        const id = current.id;
        if (name !== current.name) {
          Object.assign(current, await api("rename", { id, name }));
          chatHeading();
        }
        if (projectId !== (current.projectId || "")) {
          Object.assign(current, await api("move", { id, projectId }));
          chatHeading();
          collapsed.delete(current.projectId);
        }
        $("editor").close();
        notify("已保存会话");
      } else {
        const t = await api("create", {
          projectId,
          ...(projectId ? { root: $("chatRoot").value } : {}),
        });
        rows.unshift(t);
        collapsed.delete(t.projectId);
        $("editor").close();
        await openChat(t);
      }
    } catch (err) {
      if ($("editor").open) $("editError").textContent = err.message;
      else throw err;
    } finally {
      controls.forEach((el) => (el.disabled = false));
    }
  });
};

async function openChat(t) {
  if (preparing) throw Error("请等待附件处理完成");
  const version = ++stamp;
  const [s, first] = await Promise.all([
    fetchState(t.id),
    api("history", { id: t.id, cursor: null, compact: true, deferProcess: true }),
  ]);
  if (version !== stamp) return;
  stash();
  current = t;
  const i = rows.findIndex((r) => r.id === t.id);
  if (i >= 0) rows[i] = t;
  else rows.unshift(t);
  state = s;
  history = first.turns;
  historyRevision = first.revision || null;
  historyPending = false;
  lastState = lastOverview = Date.now();
  prev = first.cursor;
  lastRead = Date.now();
  liveKey = "";
  $("past").replaceChildren();
  $("live").replaceChildren();
  $("approval").replaceChildren();
  delete $("approval").dataset.key;
  chatHeading();
  restoreDraft();
  drawPast();
  drawState(s);
  page("chat");
  if (s.owned === t.id && s.settings)
    loadModels().catch((e) => {
      if (current === t) notify(e.message);
    });
  bottom();
  requestAnimationFrame(bottom);
}
$("older").onclick = () => run(() => read(true));
$("manage").onclick = () =>
  multi
    ? editor(true, current.projectId)
    : run(() =>
        modal(
          "会话详情",
          threadTitle(current) +
            (current.forkedFromId ? "\n分支消息不会同步回原会话。" : "") +
            "\n\n工作目录\n" +
            current.cwd +
            "\n\n模型\n" +
            (current.model || "沿用本机配置") +
            (current.effort ? " · " + effortName(current.effort) : "") +
            "\n\n双端共享时，同一会话等本轮结束后再发送。不同会话可同时进行。",
        ),
      );
$("diff").onclick = () => run(() => modal("本轮变更", state.diff));
async function takeThread(id, last) {
  try {
    return await api("take", { id, confirmed: true });
  } catch (e) {
    if (e.code !== "writer_busy") throw e;
    const canFork = last?.status === "completed" && !!last.id;
    const action = await choose(
      "其他客户端正在使用这条会话",
      "可以稍后重试，或先使用其他会话。电脑端请从 Ubuntu 应用菜单打开 ChatGPT。" +
        (canFork
          ? "\n\n创建分支会保留已有历史，后续消息独立，项目文件共用。"
          : ""),
      "重试",
      "取消",
      canFork,
    );
    if (action === "fork" && canFork)
      return api("fork", { id, confirmed: true, lastTurnId: last.id });
    if (action === "yes") return api("take", { id, confirmed: true });
    return null;
  }
}
for (const op of ["take", "new"])
  $(op).onclick = () =>
    run(async () => {
      const isTake = op === "take";
      if (
        !(await modal(
          isTake ? "加入这个会话？" : "同目录新建会话？",
          current.cwd +
            "\n\n" +
            (isTake
              ? "加入后保留原会话历史。双端共享时，等本轮结束后任一端都能发送。请先核对会话权限。"
              : "新会话不继承原聊天内容，但共用项目文件。避免与电脑端同时修改相同文件。"),
          "确认继续",
          "取消",
        ))
      )
        return;
      const t = isTake
        ? await takeThread(current.id, history.at(-1))
        : await api("new", { id: current.id, confirmed: true });
      if (!t) return;
      if (t.id !== current.id) rows.unshift(t);
      await openChat(t);
    });
$("release").onclick = () =>
  run(async () => {
    if (
      (pendingAttachments.length || input.value.trim()) &&
      !(await modal(
        "放弃草稿？",
        "退出会清空尚未发送的文字和附件。",
        "退出会话",
        "继续编辑",
      ))
    )
      return;
    if (preparing) throw Error("请等待附件处理完成");
    drawState(await api("release", { id: current.id }));
    resetComposer();
    input.value = "";
    notify("已退出，原会话和历史已保留");
  });
$("composer").onsubmit = (e) => {
  e.preventDefault();
  run(async () => {
    const text = input.value,
      turn = state.active;
    if (turn || state.approvals?.length) return notify("请等本轮结束后再发送");
    if (preparing || (!text.trim() && !pendingAttachments.length)) return;
    const images = pendingAttachments.filter(p => p.url);
    const docs = pendingAttachments.filter(p => !p.url);
    if (images.length && selectedModel()?.images === false)
      throw Error("当前模型不支持图片，请选择其他模型");
    const data = {
      id: current.id,
      turn,
      text,
      access: state.access,
      ...(!turn && choice),
    };
    let s;
    $("send").disabled = true;
    $("composer").setAttribute("aria-busy", "true");
    try {
      if (images.length) data.images = await Promise.all(images.map(p => dataUrl(p.file)));
      if (docs.length) {
        const body = new FormData();
        data.attachments = docs.map(({ file }) => ({ name: file.name, size: file.size }));
        body.append("message", JSON.stringify(data));
        for (const { file } of docs) body.append("file", file, "attachment");
        s = await api("send", body);
      } else {
        s = await api("send", data);
      }
    } finally {
      $("uploadStatus").hidden = true;
      $("composer").removeAttribute("aria-busy");
      updateSend();
    }
    if (!turn && !history.length && current.name === "新会话" && text.trim()) {
      // Local preview only: leave automatic naming to the App Server.
      current.name = Array.from(text.trim().split(/\r?\n/)[0])
        .slice(0, 60)
        .join("");
      chatHeading();
    }
    choice = null;
    clearAttachments();
    if (input.value === text) input.value = "";
    drawState(s);
    if (!s.active) {
      historyPending = true;
      await read();
      drawState(s);
    }
    bottom();
  });
};
$("stop").onclick = () =>
  run(async () => {
    const turn = state.active;
    if (
      await modal(
        "停止当前任务？",
        "已写入的文件不会自动回滚。",
        "停止任务",
        "返回",
      )
    ) {
      await api("stop", { id: current.id, turn });
      notify("已请求停止");
    }
  });
// The bridge can omit unchanged items. Older bridges ignore these hints and
// return the original full state, so an update never requires a new pairing.
async function fetchState(id, base = null) {
  const s = await api("state", {
    id,
    compact: true,
    // Keep the request within the bridge's 100 KB limit even on huge turns.
    known: base?.revisions?.slice(0, 3000),
    diffRevision: base?.diffRevision,
  });
  if (s.revisions && base) {
    s.live = s.live.map((item, i) => item ?? base.live[i]);
    if (s.diff === null) s.diff = base.diff;
  }
  return s;
}
async function syncChat(resume = false) {
  const version = stamp,
    action = interaction,
    id = current.id;
  const stale = () => version !== stamp || action !== interaction || busy;
  const now = Date.now();
  if (
    !resume &&
    !state.active &&
    !state.desktopTurn &&
    !historyPending &&
    !state.approvals.length &&
    multi &&
    now - lastState < 30000
  ) {
    // Idle state may include a multi-megabyte diff. Only check session flags.
    if (now - lastOverview < 4000) return;
    const overview = await api("overview");
    if (stale()) return;
    lastOverview = Date.now();
    const previous = sessions.get(id);
    syncSessions(overview);
    state.sessions = overview.sessions;
    const chat = sessions.get(id);
    if (
      !!chat === !!state.owned &&
      !chat?.active &&
      !chat?.pending &&
      (!chat ||
        ((chat.finished === undefined || chat.finished === state.finished) &&
          (chat.access === undefined || chat.access === state.access))) &&
      chat?.error === previous?.error
    ) {
      if (
        !chat &&
        (history.at(-1)?.uncertain || (now - lastRead >= 12000 && nearBottom()))
      ) {
        await read(false, true);
        if (!stale()) drawState(state);
      }
      return;
    }
  }
  const s = await fetchState(id, state);
  if (stale()) return;
  lastState = lastOverview = Date.now();
  const ended = state.active && state.active !== s.active;
  if (
    ended ||
    state.owned !== s.owned ||
    (s.finished &&
      s.finished !== state.finished &&
      s.finished !== history.at(-1)?.id)
  )
    historyPending = true;
  drawState(s);
  if (
    historyPending ||
    (!s.owned &&
      (resume ||
        s.desktopTurn ||
        history.at(-1)?.uncertain ||
        (now - lastRead >= 12000 && nearBottom())))
  ) {
    await read(false, true);
    if (stale()) return;
    drawState(s);
    if (ended && !s.active)
      notify(s.error ? "任务出错，请查看详情" : "本轮已结束");
  }
}
function syncFailure(e) {
  if (e.message === "请重新配对") return;
  if (disconnected) {
    retryDelay = Math.min(12000, retryDelay ? retryDelay * 2 : 1000);
    retryAt = Date.now() + retryDelay;
  } else {
    // A reachable service can reject a stale thread or report an RPC error.
    needsSync = false;
    retryAt = Date.now() + 8000;
    notify(e.message);
  }
}
async function poll() {
  if (document.hidden || busy || polling || recovering) return;
  if (Date.now() < retryAt) return;
  if (disconnected || needsSync) return recover();
  if (!$("login").hidden) return;
  if (!current || $("editor").open) refreshQuota();
  polling = true;
  const version = stamp;
  try {
    if (!current) {
      if (
        (!next || $("device").classList.contains("off")) &&
        Date.now() - lastRead > 12000
      ) {
        await list();
        lastRead = Date.now();
      } else if (multi && Date.now() - lastOverview > 3000) {
        lastOverview = Date.now();
        const r = await api("overview");
        if (version === stamp && !busy && syncSessions(r)) drawRows();
      }
      return;
    }
    await syncChat();
  } catch (e) {
    if (version === stamp) syncFailure(e);
  } finally {
    polling = false;
  }
}
// Only reconnect with reads. Never replay a task, approval, or stop request.
async function recover() {
  if (recovering || polling || busy || document.hidden) return;
  if (!navigator.onLine) {
    online(false);
    return;
  }
  recovering = true;
  needsSync = false;
  try {
    if (!$("login").hidden) await start();
    else if (current) await syncChat(true);
    else if (next) {
      await api("info");
    } else await list();
    if (!disconnected) retryAt = retryDelay = 0;
  } catch (e) {
    syncFailure(e);
  } finally {
    recovering = false;
  }
}
setInterval(poll, 1000);
function wake() {
  if (!document.hidden) {
    needsSync = true;
    retryAt = retryDelay = 0;
    poll();
  }
}
document.addEventListener("visibilitychange", wake);
window.addEventListener("offline", () => {
  for (const ctrl of reads) ctrl.abort();
  online(false);
});
window.addEventListener("online", wake);
$("retryNow").onclick = wake;

// The sheet keeps no file contents or URLs after closing or losing pairing.
const fileSheet = $("fileSheet"),
  fileList = $("fileRows"),
  fileBody = $("filePreview");
let fileStack = [],
  fileRequest = 0,
  searchDelay;
function openChatFile({ path, line }) {
  const cwd = current?.cwd || "";
  if (!path.startsWith("/") && !path.startsWith("~/")) {
    if (!cwd.startsWith("/")) return notify("无法确定会话目录，请使用完整路径");
    path = cwd + "/" + path;
  }
  fileStack = [
    { name: path.split("/").at(-1), link: path, line, folder: false, query: "" },
  ];
  fileSheet.showModal();
  showFiles();
}
async function chatLocation(path) {
  const listing = await api("files");
  if (path.startsWith("~/")) {
    const home = listing.home || current?.cwd?.match(/^\/home\/[^/]+(?=\/|$)/)?.[0];
    if (!home) throw Error("无法确定电脑主目录");
    path = home + path.slice(1);
  }
  const parts = [];
  for (const part of path.split("/")) {
    if (!part || part === ".") continue;
    if (part === "..") parts.pop();
    else parts.push(part);
  }
  if (!parts.length || parts.length > 256) throw Error("文件路径无效或层级过深");
  // Keep matching project roots on older servers, falling back to / on 3.14+.
  const roots = new Set(listing.items.map((r) => r.root));
  const encoder = new TextEncoder();
  for (let i = parts.length - 1; i >= 0; i--) {
    const bytes = encoder.encode("/" + parts.slice(0, i).join("/"));
    const hash = await crypto.subtle.digest("SHA-256", bytes);
    const root = Array.from(new Uint8Array(hash, 0, 12), (b) =>
      b.toString(16).padStart(2, "0"),
    ).join("");
    if (roots.has(root)) return { root, parts: parts.slice(i) };
  }
  throw Error("文件不在已开放的电脑目录中，或目录已移动。");
}
function fileSize(bytes) {
  const scale = Math.min(
    4,
    Math.floor(Math.log(Math.max(1, bytes)) / Math.log(1024)),
  );
  return (
    (bytes / 1024 ** scale).toFixed(scale ? 1 : 0) +
    " " +
    ["B", "KB", "MB", "GB", "TB"][scale]
  );
}
function resetFiles(searching = false) {
  clearTimeout(searchDelay);
  fileRequest++;
  for (const img of fileBody.querySelectorAll("img")) img.removeAttribute("src");
  for (const media of fileBody.querySelectorAll("video,audio")) {
    media.pause();
    media.removeAttribute("src");
    media.load();
  }
  fileBody.replaceChildren();
  fileList.replaceChildren();
  fileSheet.classList.remove("reading");
  $("fileTools").replaceChildren();
  $("fileTools").hidden = true;
  $("fileSave").removeAttribute("href");
  for (const id of ["fileSave", "fileUpgrade", "fileMore"]) $(id).hidden = true;
  for (const id of ["fileTitle", "fileStatus", "fileTrail"])
    $(id).textContent = "";
  if (!searching) {
    $("fileSearch").hidden = true;
    $("fileQuery").value = "";
  }
}
function closeFiles() {
  if (!fileSheet.open) return;
  fileSheet.close();
  fileStack = [];
  resetFiles();
}
function fileBack() {
  if (fileStack.length <= 1) return closeFiles();
  fileStack.pop();
  showFiles();
}
function fileRow(item) {
  const row = el("button"),
    label = el("span", item.name, "grow");
  const modified = new Date(item.updated * 1000).toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
  label.append(
    el(
      "small",
      item.group ||
        (item.folder ? "文件夹" : fileSize(item.size)) + " · " + modified,
    ),
  );
  const symbol = item.folder
    ? "folder"
    : /\.(mp4|mov|webm|m4v|mp3|wav|flac|ogg|m4a)$/i.test(item.name)
      ? "play"
      : /\.(py|js|cpp|c|go|rs|java|sh|ts)$/i.test(item.name)
        ? "terminal"
        : "files";
  row.append(icon(symbol), label, icon("chevron-right"));
  row.onclick = () => {
    const parent = fileStack.at(-1);
    parent.scroll = $("fileContents").scrollTop;
    fileStack.push({
      name: item.name,
      root: item.root || parent.root,
      parts: item.root ? [] : [...parent.parts, item.name],
      folder: item.folder,
      query: "",
    });
    showFiles();
  };
  return row;
}
function previewPdf(item, result, request) {
  const status = $("fileStatus"),
    bar = el("div", "", "pdfBar"),
    prev = el("button", "上一页"),
    nextPage = el("button", "下一页"),
    input = el("input"),
    frame = el("div", "", "pdfFrame"),
    retry = el("button", "重新加载本页", "link wide");
  input.inputMode = "numeric";
  input.enterKeyHint = "go";
  input.maxLength = String(result.pages).length;
  input.setAttribute("aria-label", "跳至页码");
  input.onfocus = () => input.select();
  input.onkeydown = (e) => {
    if (e.key === "Enter") input.blur();
  };
  bar.append(prev, input, el("span", "/ " + result.pages), nextPage);
  fileBody.append(bar, frame, retry);
  let page = 0;
  function load(n) {
    if (request !== fileRequest) return;
    page = item.page = n;
    input.value = String(page);
    prev.disabled = page === 1;
    nextPage.disabled = page === result.pages;
    retry.hidden = true;
    $("fileContents").scrollTop = 0;
    status.textContent = `正在加载第 ${page} 页…`;
    const btn = el("button", "", "enlarge"), img = el("img");
    btn.hidden = true;
    btn.setAttribute("aria-label", "放大本页");
    btn.onclick = (e) => {
      const rect = img.getBoundingClientRect();
      const x = e.detail ? (e.clientX - rect.left) / rect.width : 0.5;
      const y = e.detail ? (e.clientY - rect.top) / rect.height : 0.5;
      const large = btn.classList.toggle("zoomed");
      btn.setAttribute("aria-label", large ? "缩小本页" : "放大本页");
      frame.scrollLeft = large ? x * img.width - frame.clientWidth / 2 : 0;
      frame.scrollTop = large ? y * img.height - frame.clientHeight / 2 : 0;
    };
    img.alt = `${item.name} 第 ${page} 页`;
    img.onload = () => {
      if (request !== fileRequest || !frame.contains(img)) return;
      btn.hidden = false;
      status.textContent = fileSize(result.size) + " · 点页码跳转，点页面缩放";
    };
    img.onerror = () => {
      if (request !== fileRequest || !frame.contains(img)) return;
      status.textContent = "本页加载失败，请重试或刷新文件";
      retry.hidden = false;
    };
    frame.querySelector("img")?.removeAttribute("src");
    btn.append(img);
    frame.replaceChildren(btn);
    img.src = `/files/preview/${result.token}?page=${page}`;
  }
  input.onchange = () => {
    const n = Number(input.value);
    if (Number.isInteger(n) && n >= 1 && n <= result.pages) load(n);
    else {
      input.value = String(page);
      status.textContent = `请输入 1 到 ${result.pages} 之间的页码`;
    }
  };
  prev.onclick = () => load(page - 1);
  nextPage.onclick = () => load(page + 1);
  retry.onclick = () => load(page);
  load(Math.min(item.page || 1, result.pages));
}
// Follow links relative to the open document, even when there is no active chat.
// Keep only navigation metadata so Back can reopen the original reading position.
function followFile(item, { path, line }) {
  const next = { name: path.split("/").at(-1), line, folder: false, query: "" };
  if (path.startsWith("/") || path.startsWith("~/")) next.link = path;
  else if (item.link)
    next.link = item.link.slice(0, item.link.lastIndexOf("/") + 1) + path;
  else {
    next.root = item.root;
    next.parts = item.parts.slice(0, -1);
    for (const part of path.split("/")) {
      if (!part || part === ".") continue;
      if (part !== "..") next.parts.push(part);
      else if (next.parts.length) next.parts.pop();
      else {
        $("fileStatus").textContent = "链接超出当前目录，请从文件系统打开";
        return;
      }
    }
  }
  item.scroll = $("fileContents").scrollTop;
  fileStack.push(next);
  showFiles();
}
function fileText(result, line) {
  const pre = el("pre", result.text || "空文件", result.kind);
  if (line) {
    const lines = result.text.split("\n");
    const selected = el("mark", lines[line - 1] || " ");
    pre.replaceChildren(
      line > 1 ? lines.slice(0, line - 1).join("\n") + "\n" : "",
      selected,
      line < lines.length ? "\n" + lines.slice(line).join("\n") : "",
    );
  }
  return pre;
}
function scrollFileTo(target, inset = 8) {
  const panel = $("fileContents");
  panel.scrollTop +=
    target.getBoundingClientRect().top - panel.getBoundingClientRect().top - inset;
}
function prepareFileTables(doc) {
  // Stack wide rows on phones when every column has a meaningful label.
  for (const table of doc.querySelectorAll("table")) {
    const labels = Array.from(table.querySelectorAll("th"), (h) =>
      h.textContent.trim(),
    );
    if (
      labels.length < 3 || labels.length > 6 || !table.querySelector("td") ||
      table.querySelector("th :is(a,button,.formula)") ||
      labels.some((s) => !s || s.length > 24)
    ) continue;
    table.classList.add("stackable");
    for (const cell of table.querySelectorAll("td")) {
      const value = el("div");
      value.append(...cell.childNodes);
      cell.dataset.label = labels[cell.cellIndex];
      cell.append(value);
    }
  }
}
function previewMarkdown(item, result, line) {
  const panel = $("fileContents"), tools = $("fileTools");
  const sections = new Map();
  const doc = rich({ text: result.text }, {
    line,
    openFile: (target) => followFile(item, target),
    jump: (anchor) => {
      const heading = sections.get(anchor.toLowerCase());
      if (heading) scrollFileTo(heading);
    },
  });
  doc.classList.add("fileDocument");
  prepareFileTables(doc);
  const headings = Array.from(doc.querySelectorAll("h1,h2,h3,h4,h5,h6"));
  const outline = el("label", "目录", "fileOutline"), select = el("select");
  select.setAttribute("aria-label", "跳转到章节");
  select.add(new Option("目录", "", true, true));
  select.options[0].disabled = true;
  headings.forEach((h, i) => {
    const name = h.textContent.trim();
    const slug = name.toLowerCase()
      .replace(/[^\p{L}\p{N}\s_-]/gu, "").replace(/\s/g, "-");
    if (!sections.has(slug)) sections.set(slug, h);
    select.add(new Option((h.matches("h3,h4,h5,h6") ? "　" : "") + name, i));
  });
  select.onchange = () => {
    scrollFileTo(headings[Number(select.value)]);
    select.selectedIndex = 0;
  };
  outline.append(icon("chevron-down"), select);
  const modes = el("div", "", "fileModes"),
    preview = el("button", "预览"), source = el("button", "源码");
  preview.prepend(icon("eye"));
  source.prepend(icon("terminal"));
  modes.setAttribute("role", "group");
  modes.setAttribute("aria-label", "文档视图");
  modes.append(preview, source);
  tools.append(modes, outline);
  tools.hidden = false;
  fileSheet.classList.add("reading");
  if (item.link) $("fileTrail").textContent = item.link.replace(/\/\.\//g, "/");
  let raw, active;
  const positions = new Map();
  if (item.scroll != null) positions.set(doc, item.scroll);
  function display(view) {
    if (active === view) return;
    if (active) {
      positions.set(active, panel.scrollTop);
      active.hidden = true;
    }
    preview.setAttribute("aria-pressed", String(view === doc));
    source.setAttribute("aria-pressed", String(view !== doc));
    outline.hidden = view !== doc || headings.length < 2;
    active = view;
    if (!view.parentNode) fileBody.append(view);
    view.hidden = false;
    panel.scrollTop = positions.get(view) || 0;
    if (line && !positions.has(view)) {
      const target = view.querySelector("[data-source-line],mark");
      if (target) scrollFileTo(target, panel.clientHeight / 3);
    }
  }
  preview.onclick = () => display(doc);
  source.onclick = () => {
    raw ??= fileText(result, line);
    display(raw);
  };
  display(doc);
}
function previewFile(item, result, request) {
  const status = $("fileStatus"),
    save = $("fileSave");
  const url = "/files/download/" + result.token;
  if (
    android &&
    (!appVersion || versionNumber(appVersion) < versionNumber("3.8.0"))
  )
    $("fileUpgrade").hidden = false;
  else {
    if (android) save.href = url + "?name=" + encodeURIComponent(item.name);
    else {
      save.href = url;
      save.download = item.name;
    }
    save.hidden = false;
  }
  status.textContent = fileSize(result.size);
  if (result.kind === "pdf") return previewPdf(item, result, request);
  if (["video", "audio", "image"].includes(result.kind)) {
    const media = el(result.kind === "image" ? "img" : result.kind);
    if (result.kind === "image") {
      media.alt = item.name;
      const button = el("button", "", "enlarge");
      button.setAttribute("aria-label", "放大图片");
      button.onclick = () => {
        if (media.naturalWidth) zoomPhoto(media);
      };
      button.append(media);
      fileBody.append(button);
    } else {
      media.controls = true;
      media.preload = "metadata";
      media.playsInline = true;
      fileBody.append(media);
    }
    media.onerror = () => {
      if (request === fileRequest)
        status.textContent = "无法预览，请下载后打开";
    };
    media.src = "/files/preview/" + result.token;
  } else if (result.kind === "text" || result.kind === "document") {
    if (result.kind === "document")
      status.textContent += /\.pdf$/i.test(item.name)
        ? " · 前 5 页文字预览"
        : " · 文档文字预览";
    if (result.truncated) status.textContent += " · 仅显示前 256 KB";
    let line = 0;
    if (item.line && result.text && result.kind === "text") {
      if (item.line <= result.text.split("\n").length) {
        line = item.line;
        status.textContent += " · 第 " + item.line + " 行";
      } else status.textContent += " · 预览中没有第 " + item.line + " 行";
    }
    if (
      result.kind === "text" && result.text &&
      /\.(md|markdown|mdown|mkdn?|mkdown)$/i.test(item.name)
    ) {
      try {
        return previewMarkdown(item, result, line);
      } catch {
        fileBody.replaceChildren();
        fileSheet.classList.remove("reading");
        $("fileTools").replaceChildren();
        $("fileTools").hidden = true;
        status.textContent += " · 排版失败，显示原文";
      }
    }
    const pre = fileText(result, line);
    fileBody.append(pre);
    if (line) scrollFileTo(pre.querySelector("mark"), $("fileContents").clientHeight / 3);
  } else status.textContent += " · 暂不支持预览，请下载后打开";
}
async function showFiles(more = false, searching = false) {
  const item = fileStack.at(-1);
  if (!item) return;
  if (!more) {
    resetFiles(searching);
    $("fileTitle").textContent = item.name;
    $("fileTrail").textContent = item.link
      ? item.link
      : item.root
        ? fileStack
            .slice(0, -1)
            .map((d) => d.name)
            .join(" / ")
        : host + " · 只读";
    $("fileBack").hidden = fileStack.length < 2;
    $("fileSearch").hidden = !item.root || !item.folder;
    if (!searching) $("fileQuery").value = item.query;
    $("fileContents").scrollTop = 0;
  }
  const request = ++fileRequest,
    status = $("fileStatus");
  $("fileMore").hidden = true;
  status.textContent = "正在读取…";
  const data = {
    root: item.root,
    pageView: !item.folder,
    parts: item.parts,
    query: item.query,
    offset: more ? fileList.childElementCount : 0,
  };
  try {
    if (item.link) {
      Object.assign(data, await chatLocation(item.link));
      if (request !== fileRequest) return;
    } else if (!item.root) {
      const info = await api("info");
      if (request !== fileRequest) return;
      if (!info.computerFiles)
        throw Error("请先更新并重启电脑端服务，再刷新文件列表");
    }
    const result = await api(item.folder ? "files" : "file", data);
    if (request !== fileRequest) return;
    if (!item.folder) return previewFile(item, result, request);
    fileList.append(...result.items.map(fileRow));
    status.textContent = fileList.childElementCount
      ? ""
      : item.query
        ? "没有匹配的文件"
        : item.root
          ? "文件夹为空"
          : "没有可用目录";
    $("fileMore").hidden = !result.more;
    if (!more) $("fileContents").scrollTop = item.scroll || 0;
  } catch (e) {
    if (request !== fileRequest) return;
    status.textContent = e.message;
    if (more) $("fileMore").hidden = false;
  }
}
$("computerFiles").onclick = () => {
  fileStack = [{ name: "电脑文件", folder: true, parts: [], query: "" }];
  fileSheet.showModal();
  showFiles();
};
$("fileClose").onclick = closeFiles;
$("fileBack").onclick = fileBack;
fileSheet.oncancel = (e) => {
  e.preventDefault();
  fileBack();
};
$("fileRefresh").onclick = () => showFiles();
$("fileMore").onclick = () => showFiles(true);
$("fileQuery").oninput = () => {
  const item = fileStack.at(-1);
  item.query = $("fileQuery").value;
  item.scroll = 0;
  fileRequest++;
  clearTimeout(searchDelay);
  $("fileMore").hidden = true;
  searchDelay = setTimeout(() => showFiles(false, true), 300);
};
$("fileUpgrade").onclick = () => {
  closeFiles();
  $("device").click();
};
// The native switcher remains available even if the selected host is offline.
window.codexSwitchState = () => {
  if (busy || preparing || applying) return 2;
  if ($("replySheet").open) return 2;
  if ([...$("replyFields").querySelectorAll("textarea,input:not([type=radio]),:checked")].some(t => t.value)) return 1;
  return input.value || pendingAttachments.length || choice || drafts.size ? 1 : 0;
};
if (!android) {
  const primary = "https://139.155.147.154/";
  const key = "codex-mobile-computers-1";
  const here = location.hostname.match(/^cm-([0-9]{12})\.139-155-147-154\.sslip\.io$/)?.[1];
  const url = id => id === "main" ? primary : "https://cm-" + id + ".139-155-147-154.sslip.io/";
  const valid = id => /^[0-9]{12}$/.test(id);
  const panel = $("computerPanel");
  let saved = new Map();
  try {
    for (const [id, name] of Object.entries(JSON.parse(localStorage.getItem(key) || "{}")))
      if (valid(id) && typeof name === "string") saved.set(id, name.slice(0, 24));
  } catch {}
  function save() {
    try {
      localStorage.setItem(key, JSON.stringify(Object.fromEntries(saved)));
    } catch { notify("浏览器无法保存电脑列表"); }
  }
  function draw() {
    const list = $("computerList");
    list.replaceChildren();
    const entries = new Map([["main", "主电脑"], ...saved]);
    if (here && !entries.has(here)) entries.set(here, host || "当前电脑");
    for (const [id, name] of entries) {
      const active = location.origin + "/" === url(id);
      const row = el("div", "", "line computerRow");
      const link = el(active ? "span" : "a", "", "grow");
      link.append(el("b", name), el("small", (active ? "当前 · " : "") +
        (id === "main" ? "原电脑" : id.match(/.{4}/g).join(" "))));
      if (!active) {
        link.href = url(id);
        link.target = "_blank";
        link.rel = "noopener noreferrer";
      } else row.classList.add("selected");
      row.append(link);
      if (saved.has(id)) {
        const forget = el("button", "移除", "link");
        forget.onclick = () => { saved.delete(id); save(); draw(); };
        row.append(forget);
      }
      list.append(row);
    }
  }
  for (const id of ["switchComputer", "loginSwitch"]) {
    $(id).hidden = false;
    $(id).onclick = () => { draw(); panel.showModal(); };
  }
  $("closeComputers").onclick = () => panel.close();
  $("addComputer").onsubmit = e => {
    e.preventDefault();
    const id = $("computerNumber").value.replace(/[ -]/g, "");
    if (!valid(id)) {
      $("computerProblem").textContent = "请输入 12 位电脑编号，配对码在打开电脑后输入。";
      return;
    }
    saved.set(id, $("computerName").value.trim() || saved.get(id) || "电脑 " + id.slice(-4));
    save();
    e.target.reset();
    $("computerProblem").textContent = "";
    draw();
    panel.scrollTop = 0;
  };
}

window.codexBack = () => {
  if (applying) return true;
  if (viewer.open) {
    viewer.close();
    return true;
  }
  if (fileSheet.open) {
    fileBack();
    return true;
  }
  if ($("replySheet").open) $("replySheet").close();
  else if ($("attachmentSheet").open) $("attachmentSheet").close();
  else if ($("editor").open) {
    if (!busy) $("editor").close();
  } else if ($("sessionsSheet").open) $("sessionsSheet").close();
  else if ($("accessSheet").open) $("accessSheet").close();
  else if ($("picker").open) $("picker").close();
  else if ($("modal").open) $("modal").close("no");
  else if (!$("chat").hidden) $("backBtn").click();
  else if (!$("home").hidden && $("searchBox").value) $("clearSearch").click();
  else return false;
  return true;
};
recover();
