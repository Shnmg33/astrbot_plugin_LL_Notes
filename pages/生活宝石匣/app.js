"use strict";

const $ = id => document.getElementById(id);
const bridge = window.AstrBotPluginPage;

const ROLE_LABELS = { master: "我的", self: "TA 的", shared: "共同" };
const KIND_LABELS = { note: "小记", diary: "日记", task: "清单", anchor: "纪念日", custom: "本子" };
const SUBTYPE_LABELS = {
  todo: "待办",
  wish: "心愿",
  ask: "待问",
  checklist: "清单",
  anniversary: "纪念日",
  countdown: "倒数日",
  milestone: "重要节点",
};
const TEMPLATE_LABELS = {
  free: "自由笔记",
  collection: "评分收藏",
  ledger: "收支轻账本",
  habit: "习惯打卡",
  custom: "自定义字段",
};
const EDITOR_LABELS = { model: "角色修改", web: "网页编辑", system: "系统自动" };
const CHANNEL_LABELS = {
  chat: "聊天记录",
  wakeup: "自主醒来",
  manual: "命令保底",
  requested: "明确要求",
  web: "网页编辑",
  web_restore: "版本回滚",
  update: "工具编辑",
  attach: "工作区附件",
  schedule: "日程写日记",
  organize: "日程整理",
  ask_bridge: "日程/小世界待问",
  memory_bridge: "记忆反刍收纳",
  migration: "历史迁移",
  secret_unlocked: "主动解锁分享",
};

let state = {
  scope: "",
  view: "overview",       // overview | note | diary | task | anchor | books | book | locked | trash
  activeBookId: 0,
  ownerRole: "",          // "" | master | self | shared
  subFilter: "",          // for task: "" | todo | wish | ask | open | done
  query: "",
  day: "",
  page: 1,
  selectedId: null,
  books: [],
  navCounts: null,
  lockedMeta: {
    enabled: true,
    unlocked_count: 0,
    owner_name: "",
    notebook_name: "生活宝石匣",
    mesh_connected: false,
    max_attachment_mb: 10,
  },
  editingEntry: null,
  currentEntry: null,
  formatMode: "scope",
  albums: [],
  albumAllCount: 0,
  albumUncatCount: 0,
  activeAlbumId: 0,       // 0: 全部照片 | -1: 未分类 | >0: 指定子相册
  albumQuery: "",
  albumPage: 1,
  albumPhotos: [],
  albumTotal: 0,
  editingAlbum: null,
  lightboxIndex: -1,
};
let searchTimer = null;
let albumSearchTimer = null;
const previewURLs = new Set();
const albumThumbCache = new Map();
const albumFullCache = new Map();
let albumObserver = null;

function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined && text !== null) n.textContent = String(text);
  if (cls) n.className = cls;
  return n;
}

function notice(text, error = false) {
  const box = $("notice");
  box.textContent = text || "";
  box.dataset.error = error ? "true" : "false";
  box.hidden = !text;
}

function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? String(iso) : d.toLocaleString("zh-CN", { hour12: false });
}

function clearPreviews() {
  for (const u of previewURLs) URL.revokeObjectURL(u);
  previewURLs.clear();
}

function clearAlbumCaches() {
  for (const u of albumThumbCache.values()) URL.revokeObjectURL(u);
  albumThumbCache.clear();
  for (const u of albumFullCache.values()) URL.revokeObjectURL(u);
  albumFullCache.clear();
}

function b64ToBlobUrl(chunksB64, mime) {
  const arrays = chunksB64.map(b64 => {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes;
  });
  return URL.createObjectURL(new Blob(arrays, { type: mime || "image/png" }));
}

async function api(path, body) {
  const route = "page/" + path;
  const res = await (body !== undefined ? bridge.apiPost(route, body) : bridge.apiGet(route));
  if (res?.status === "error") throw new Error(res.message || "请求失败");
  return res?.status === "ok" ? res.data : res;
}

function confirmAction(title, text, actionLabel = "确定") {
  const dlg = $("confirm-dialog");
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-action").textContent = actionLabel;
  return new Promise(resolve => {
    const ac = new AbortController();
    const finish = ok => {
      ac.abort();
      if (dlg.open) dlg.close();
      resolve(ok);
    };
    dlg.addEventListener("close", () => finish(dlg.returnValue === "confirm"), { signal: ac.signal });
    dlg.addEventListener("cancel", () => finish(false), { signal: ac.signal });
    dlg.showModal();
  });
}

function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const text = String(reader.result || "");
      const idx = text.indexOf(",");
      resolve(idx >= 0 ? text.slice(idx + 1) : text);
    };
    reader.onerror = () => reject(new Error(`读取文件「${file.name}」失败`));
    reader.readAsDataURL(file);
  });
}

async function uploadFilesToEntry(entryId, fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return 0;
  const maxBytes = (state.lockedMeta.max_attachment_mb || 10) * 1024 * 1024;
  let uploaded = 0;
  for (const f of files) {
    if (f.size <= 0) throw new Error(`文件「${f.name}」内容为空`);
    if (f.size > maxBytes) {
      throw new Error(`文件「${f.name}」超过单文件大小限制（${state.lockedMeta.max_attachment_mb || 10} MB）`);
    }
    const content_base64 = await fileToBase64(f);
    await api("attachment_upload", {
      scope: state.scope,
      id: entryId,
      filename: f.name,
      content_base64,
    });
    uploaded += 1;
  }
  return uploaded;
}

function renderNavCounts() {
  const c = state.navCounts || {};
  const hasCounts = state.navCounts !== null;
  const map = {
    note: hasCounts ? String(c.note || 0) : "",
    diary: hasCounts ? String(c.diary || 0) : "",
    task: hasCounts ? String(c.open_tasks || 0) : "",
    anchor: hasCounts ? String(c.anchor || 0) : "",
    books: hasCounts ? String(c.books || 0) : "",
    album: hasCounts ? String(c.album_photos || 0) : "",
    trash: hasCounts ? String(c.trash || 0) : "",
    locked: (state.lockedMeta.unlocked_count || 0) > 0 ? String(state.lockedMeta.unlocked_count) : "",
  };
  for (const span of document.querySelectorAll("[data-nav-cnt]")) {
    const k = span.dataset.navCnt;
    span.textContent = map[k] ?? "";
  }
}

async function refreshNavCounts() {
  if (!state.scope) {
    state.navCounts = null;
    renderNavCounts();
    return;
  }
  try {
    const ov = await api("overview", { scope: state.scope });
    state.navCounts = ov.counts || {};
    renderNavCounts();
  } catch {
    /* ignore */
  }
}

// ------------------------------------------------------------------ //
// 初始化与会话/本子加载
// ------------------------------------------------------------------ //

async function loadMeta() {
  try {
    state.lockedMeta = await api("locked_summary");
    const title = state.lockedMeta.notebook_name || "生活宝石匣";
    $("book-title").textContent = title;
    document.title = title;
    const owner = String(state.lockedMeta.owner_name || "").trim();
    const selfLabel = owner ? `${owner}的` : "TA 的";
    ROLE_LABELS.self = selfLabel;
    if ($("role-self-btn")) $("role-self-btn").textContent = selfLabel;
    if ($("opt-role-self")) $("opt-role-self").textContent = selfLabel;
    if ($("opt-album-role-self")) $("opt-album-role-self").textContent = selfLabel;
    const lockedBtn = $("locked-tab");
    if (lockedBtn) {
      lockedBtn.hidden = !state.lockedMeta.enabled;
    }
    if ($("wrap-sync-schedule")) {
      $("wrap-sync-schedule").hidden = !state.lockedMeta.mesh_connected;
    }
    renderNavCounts();
  } catch (e) {
    /* ignore */
  }
}

async function loadScopes() {
  const prev = state.scope;
  const rows = await api("scopes");
  const sel = $("scope");
  sel.replaceChildren(
    ...rows.map(r => {
      const label = r.scope.includes(":FriendMessage:")
        ? "私聊 " + r.scope.split(":").at(-1)
        : r.scope.includes(":group:")
          ? "群聊 " + r.scope.split(":").at(-1)
          : r.scope;
      const opt = el("option", `${label} (${r.total - r.deleted})`);
      opt.value = r.scope;
      opt.title = r.scope;
      return opt;
    })
  );
  if (rows.some(r => r.scope === prev)) sel.value = prev;
  state.scope = sel.value || "";
  $("policy-toggle").disabled = false;
  $("btn-new").disabled = !state.scope;
}

async function loadBooks() {
  if (!state.scope) {
    state.books = [];
    renderQuickBooks();
    return;
  }
  const data = await api("books_list", { scope: state.scope, include_archived: false });
  state.books = data.items || [];
  renderQuickBooks();
}

function renderQuickBooks() {
  const box = $("books-quick-list");
  if (!state.books.length) {
    box.replaceChildren(el("div", "暂无自定义本子", "muted"));
    return;
  }
  box.replaceChildren(
    ...state.books.map(b => {
      const btn = el("button", undefined, "book-nav-btn");
      btn.type = "button";
      btn.setAttribute("aria-pressed", String(state.view === "book" && state.activeBookId === b.id));
      btn.append(
        el("span", `${b.icon || "📘"} ${b.name}`, "book-nav-name"),
        el("span", String(b.entry_count || 0), "book-nav-cnt")
      );
      btn.addEventListener("click", () => {
        state.activeBookId = b.id;
        switchView("book");
      });
      return btn;
    })
  );
}

// ------------------------------------------------------------------ //
// 视图路由与刷新
// ------------------------------------------------------------------ //

function updateNavUI() {
  for (const btn of $("main-nav").querySelectorAll("button")) {
    btn.setAttribute("aria-pressed", String(btn.dataset.view === state.view));
  }
  renderQuickBooks();
  const hasList = ["note", "diary", "task", "anchor", "book", "locked", "trash"].includes(state.view);
  $("list-pane").hidden = !hasList;
  $("workspace").classList.toggle("has-list", hasList);
  if (!hasList) $("workspace").classList.remove("reading");

  $("calendar-toggle").hidden = state.view !== "diary";
  $("search-form").hidden = state.view === "locked";
  if (state.view !== "diary") {
    $("calendar").hidden = true;
    state.day = "";
    $("clear-day").hidden = true;
  }
  $("book-summary-banner").hidden = state.view !== "book";
  renderSubFilters();
}

function renderSubFilters() {
  const box = $("sub-filters");
  if (state.view === "task") {
    box.hidden = false;
    const defs = [
      { key: "", label: "全部" },
      { key: "status:open", label: "未完成" },
      { key: "status:done", label: "已完成" },
      { key: "sub:todo", label: "待办" },
      { key: "sub:wish", label: "心愿" },
      { key: "sub:ask", label: "待问" },
      { key: "sub:checklist", label: "清单" },
    ];
    box.replaceChildren(
      ...defs.map(d => {
        const b = el("button", d.label);
        b.type = "button";
        b.setAttribute("aria-pressed", String(state.subFilter === d.key));
        b.addEventListener("click", () => {
          state.subFilter = d.key;
          state.page = 1;
          refreshCurrentView();
        });
        return b;
      })
    );
  } else {
    box.hidden = true;
    box.replaceChildren();
  }
}

function switchView(nextView) {
  state.view = nextView;
  state.page = 1;
  state.subFilter = nextView === "task" ? "status:open" : "";
  state.selectedId = null;
  state.currentEntry = null;
  $("workspace").classList.remove("reading");
  updateNavUI();
  refreshCurrentView();
}

async function refreshCurrentView() {
  notice("");
  if (!state.scope && state.view !== "locked") {
    $("detail").replaceChildren(el("div", "当前还没有记录会话，先去和她聊一句或点右上角新建吧。", "empty"));
    return;
  }
  try {
    if (state.view === "overview") {
      await renderOverview();
    } else if (state.view === "books") {
      await renderBooksGallery();
    } else if (state.view === "album") {
      await renderAlbumView();
    } else if (state.view === "locked") {
      await renderLockedView();
    } else {
      await loadList();
      if (state.view === "book" && state.activeBookId) {
        await loadBookBanner(state.activeBookId);
      }
      if (state.selectedId) {
        await loadDetail(state.selectedId);
      } else {
        $("detail").replaceChildren(el("div", "在左侧选择一条记录查看详情，或点击右上角「+ 新建」。", "empty"));
      }
    }
  } catch (err) {
    notice(err.message || "加载失败", true);
  }
}

// ------------------------------------------------------------------ //
// 总览看板
// ------------------------------------------------------------------ //

async function renderOverview() {
  const ov = await api("overview", { scope: state.scope });
  const c = ov.counts || {};
  state.navCounts = c;
  renderNavCounts();
  const frag = document.createDocumentFragment();

  const grid = el("div", undefined, "dash-grid");
  const stats = [
    { num: c.open_tasks || 0, label: "待办 / 心愿 / 待问", v: "task" },
    { num: c.anchor || 0, label: "纪念日 / 倒数日", v: "anchor" },
    { num: c.diary || 0, label: "日记篇数", v: "diary" },
    { num: c.note || 0, label: "随手小记", v: "note" },
    { num: c.books || 0, label: "自定义小本子", v: "books" },
    { num: c.album_photos || 0, label: "🖼️ 相册照片", v: "album" },
    { num: state.lockedMeta.unlocked_count || 0, label: "💌 悄悄话分享", v: "locked" },
  ];
  for (const s of stats) {
    const card = el("div", undefined, "stat-card");
    card.append(el("div", String(s.num), "stat-num"), el("div", s.label, "stat-label"));
    card.addEventListener("click", () => switchView(s.v));
    grid.append(card);
  }
  frag.append(grid);

  const cols = el("div", undefined, "dash-cols");

  // 1. 待完成清单 / 待问
  const taskPanel = el("div", undefined, "panel");
  const th = el("div", undefined, "panel-head");
  th.append(el("h3", "☑️ 未完成清单与待问"));
  const addTaskBtn = el("button", "+ 记一条", "ghost sm");
  addTaskBtn.type = "button";
  addTaskBtn.addEventListener("click", () => openEntryDialog(null, "task"));
  th.append(addTaskBtn);
  taskPanel.append(th);

  const taskList = el("div", undefined, "mini-list");
  const tasks = (ov.open_tasks || []).filter(t => !state.ownerRole || t.owner_role === state.ownerRole);
  if (!tasks.length) {
    taskList.append(el("div", "目前没有未完成的清单项，一身轻松 ✨", "muted"));
  } else {
    for (const t of tasks.slice(0, 8)) {
      const row = el("div", undefined, "mini-row");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = t.status === "done";
      cb.addEventListener("click", async e => {
        e.stopPropagation();
        await quickToggleTask(t.id);
      });
      const subBadge = el("span", SUBTYPE_LABELS[t.subtype] || "待办", "badge blue");
      const title = el("span", t.title, "mini-row-title");
      const roleB = el("span", ROLE_LABELS[t.owner_role] || "", "badge");
      row.append(cb, subBadge, title, roleB);
      row.addEventListener("click", () => {
        state.selectedId = t.id;
        state.view = "task";
        state.subFilter = "";
        updateNavUI();
        refreshCurrentView();
      });
      taskList.append(row);
    }
  }
  taskPanel.append(taskList);
  cols.append(taskPanel);

  // 2. 临近纪念日 / 倒数日
  const ancPanel = el("div", undefined, "panel");
  const ah = el("div", undefined, "panel-head");
  ah.append(el("h3", "📅 临近纪念日与倒数日"));
  const addAncBtn = el("button", "+ 添日子", "ghost sm");
  addAncBtn.type = "button";
  addAncBtn.addEventListener("click", () => openEntryDialog(null, "anchor"));
  ah.append(addAncBtn);
  ancPanel.append(ah);

  const ancList = el("div", undefined, "mini-list");
  const anchors = (ov.upcoming_anchors || []).filter(a => !state.ownerRole || a.owner_role === state.ownerRole);
  if (!anchors.length) {
    ancList.append(el("div", "最近 90 天还没有纪念日或倒数日。", "muted"));
  } else {
    for (const a of anchors.slice(0, 8)) {
      const row = el("div", undefined, "mini-row");
      row.append(
        el("span", a.anchor_calc?.label || a.due_date, "badge gold"),
        el("span", a.title, "mini-row-title"),
        el("span", a.anchor_calc?.next_date || a.due_date || "", "muted")
      );
      row.addEventListener("click", () => {
        state.selectedId = a.id;
        state.view = "anchor";
        updateNavUI();
        refreshCurrentView();
      });
      ancList.append(row);
    }
  }
  ancPanel.append(ancList);
  cols.append(ancPanel);

  // 3. 近期日记
  const diaryPanel = el("div", undefined, "panel");
  const dh = el("div", undefined, "panel-head");
  dh.append(el("h3", "📖 近期日记"));
  const moreDiary = el("button", "全部日记 ›", "ghost sm");
  moreDiary.type = "button";
  moreDiary.addEventListener("click", () => switchView("diary"));
  dh.append(moreDiary);
  diaryPanel.append(dh);

  const dList = el("div", undefined, "mini-list");
  if (!(ov.recent_diaries || []).length) {
    dList.append(el("div", "还没有写过日记。", "muted"));
  } else {
    for (const d of ov.recent_diaries) {
      const row = el("div", undefined, "mini-row");
      row.append(el("span", d.diary_date || "", "badge"), el("span", d.title, "mini-row-title"));
      row.addEventListener("click", () => {
        state.selectedId = d.id;
        state.view = "diary";
        updateNavUI();
        refreshCurrentView();
      });
      dList.append(row);
    }
  }
  diaryPanel.append(dList);
  cols.append(diaryPanel);

  // 4. 我的小本子快捷入口
  const booksPanel = el("div", undefined, "panel");
  const bh = el("div", undefined, "panel-head");
  bh.append(el("h3", "📚 自定义小本子"));
  const addBkBtn = el("button", "+ 新建本子", "ghost sm");
  addBkBtn.type = "button";
  addBkBtn.addEventListener("click", openBookDialog);
  bh.append(addBkBtn);
  booksPanel.append(bh);

  const bList = el("div", undefined, "mini-list");
  if (!(ov.books || []).length) {
    bList.append(el("div", "还没有自定义本子，比如可以建一个「追番清单」「探店收藏」或「零花钱账本」。", "muted"));
  } else {
    for (const b of ov.books.slice(0, 8)) {
      const row = el("div", undefined, "mini-row");
      row.append(
        el("span", `${b.icon || "📘"} ${b.name}`, "mini-row-title"),
        el("span", TEMPLATE_LABELS[b.template] || b.template, "badge"),
        el("span", `${b.entry_count || 0} 条`, "muted")
      );
      row.addEventListener("click", () => {
        state.activeBookId = b.id;
        switchView("book");
      });
      bList.append(row);
    }
  }
  booksPanel.append(bList);
  cols.append(booksPanel);

  frag.append(cols);
  $("detail").replaceChildren(frag);
}

// ------------------------------------------------------------------ //
// 独立相册与子相册视图（照片墙 + 懒加载缩略图 + 大图灯箱）
// ------------------------------------------------------------------ //

async function fetchAlbumThumb(photoId) {
  const key = `${state.scope}:${photoId}`;
  if (albumThumbCache.has(key)) return albumThumbCache.get(key);
  const res = await api("album_photo_data", { scope: state.scope, id: photoId, thumb: true });
  const url = b64ToBlobUrl([res.chunk], res.mime);
  albumThumbCache.set(key, url);
  return url;
}

async function fetchAlbumFull(photoId) {
  const key = `${state.scope}:${photoId}`;
  if (albumFullCache.has(key)) return albumFullCache.get(key);
  const chunks = [];
  let offset = 0, mime = "image/png";
  while (true) {
    const part = await api("album_photo_data", { scope: state.scope, id: photoId, thumb: false, offset });
    mime = part.mime || mime;
    if (part.chunk) chunks.push(part.chunk);
    if (part.next >= part.size || !part.chunk) break;
    offset = part.next;
  }
  const url = b64ToBlobUrl(chunks, mime);
  albumFullCache.set(key, url);
  return url;
}

function observeAlbumImages(container) {
  if (albumObserver) albumObserver.disconnect();
  const loadOne = async img => {
    if (img.dataset.loading) return;
    img.dataset.loading = "1";
    const pid = Number(img.dataset.photoId);
    try {
      const url = await fetchAlbumThumb(pid);
      img.src = url;
      img.classList.add("loaded");
    } catch {
      img.alt = "加载失败";
    }
  };
  if ("IntersectionObserver" in window) {
    albumObserver = new IntersectionObserver(
      entries => {
        for (const en of entries) {
          if (en.isIntersecting) {
            albumObserver.unobserve(en.target);
            loadOne(en.target);
          }
        }
      },
      { rootMargin: "240px" }
    );
    for (const img of container.querySelectorAll("img[data-photo-id]")) albumObserver.observe(img);
  } else {
    for (const img of container.querySelectorAll("img[data-photo-id]")) loadOne(img);
  }
}

async function renderAlbumView() {
  const [albData, photoData] = await Promise.all([
    api("albums_list", { scope: state.scope }),
    api("album_photos", {
      scope: state.scope,
      album_id: state.activeAlbumId > 0 ? state.activeAlbumId : 0,
      uncategorized: state.activeAlbumId === -1,
      query: state.albumQuery,
      owner_role: state.ownerRole,
      page: state.albumPage,
      limit: 36,
    }),
  ]);
  state.albums = albData.items || [];
  state.albumAllCount = albData.all_count || 0;
  state.albumUncatCount = albData.uncategorized_count || 0;
  state.albumPhotos = photoData.items || [];
  state.albumTotal = photoData.total || 0;

  if (state.activeAlbumId > 0 && !state.albums.some(a => a.id === state.activeAlbumId)) {
    state.activeAlbumId = 0;
    return renderAlbumView();
  }

  const frag = document.createDocumentFragment();

  // 顶部操作栏
  const bar = el("div", undefined, "album-bar");
  const left = el("div", undefined, "album-bar-left");
  left.append(el("h3", `🖼️ 相册（共 ${state.albumAllCount} 张）`));
  bar.append(left);

  const right = el("div", undefined, "album-bar-right");
  const searchInp = document.createElement("input");
  searchInp.type = "search";
  searchInp.className = "album-search";
  searchInp.placeholder = "搜索照片标题、配文、标签…";
  searchInp.value = state.albumQuery;
  searchInp.addEventListener("input", () => {
    clearTimeout(albumSearchTimer);
    albumSearchTimer = setTimeout(() => {
      state.albumQuery = searchInp.value.trim();
      state.albumPage = 1;
      renderAlbumView();
    }, 240);
  });
  const newAlbBtn = el("button", "+ 新建子相册", "sm");
  newAlbBtn.type = "button";
  newAlbBtn.addEventListener("click", () => openAlbumDialog(null));
  const upBtn = el("button", "+ 上传照片", "primary sm");
  upBtn.type = "button";
  upBtn.addEventListener("click", openAlbumUploadDialog);
  right.append(searchInp, newAlbBtn, upBtn);
  bar.append(right);
  frag.append(bar);

  // 子相册切换条
  const strip = el("div", undefined, "album-strip");
  const makePill = (id, label, cnt) => {
    const b = el("button", undefined, "album-pill");
    b.type = "button";
    b.setAttribute("aria-pressed", String(state.activeAlbumId === id));
    b.append(el("span", label), el("span", String(cnt), "pill-cnt"));
    b.addEventListener("click", () => {
      state.activeAlbumId = id;
      state.albumPage = 1;
      renderAlbumView();
    });
    return b;
  };
  strip.append(makePill(0, "✨ 全部照片", state.albumAllCount));
  if (state.albumUncatCount > 0 || state.activeAlbumId === -1) {
    strip.append(makePill(-1, "📂 未分类", state.albumUncatCount));
  }
  for (const a of state.albums) {
    strip.append(makePill(a.id, `${a.icon || "🖼️"} ${a.name}`, a.photo_count || 0));
  }
  frag.append(strip);

  // 选中自定义子相册时展示管理横幅
  if (state.activeAlbumId > 0) {
    const curAlb = state.albums.find(a => a.id === state.activeAlbumId);
    if (curAlb) {
      const banner = el("div", undefined, "album-active-banner");
      const info = el("div");
      info.append(
        el("strong", `${curAlb.icon || "🖼️"} ${curAlb.name}（${curAlb.photo_count || 0} 张）`),
        curAlb.description ? el("div", curAlb.description, "muted") : el("div", "点击右上角可重命名或修改简介。", "muted")
      );
      const acts = el("div", undefined, "head-actions");
      const editBtn = el("button", "编辑相册", "sm");
      editBtn.type = "button";
      editBtn.addEventListener("click", () => openAlbumDialog(curAlb));
      const delBtn = el("button", "删除子相册", "danger sm");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        if (await confirmAction("删除子相册", `确定删除子相册「${curAlb.name}」吗？里面的照片不会被删除，会自动移入「未分类」。`, "删除")) {
          await api("album_delete", { scope: state.scope, album_id: curAlb.id });
          state.activeAlbumId = 0;
          notice(`已删除子相册「${curAlb.name}」`);
          await refreshNavCounts();
          await renderAlbumView();
        }
      });
      acts.append(editBtn, delBtn);
      banner.append(info, acts);
      frag.append(banner);
    }
  }

  // 照片墙（按月份分组）
  if (!state.albumPhotos.length) {
    frag.append(
      el(
        "div",
        state.albumQuery
          ? "没有找到匹配的照片。"
          : "这里还没有照片，点右上角「+ 上传照片」或在聊天里把图片存进相册吧。",
        "empty"
      )
    );
  } else {
    const groups = new Map();
    state.albumPhotos.forEach((p, idx) => {
      const ym = String(p.taken_date || p.created_at || "").slice(0, 7) || "未知日期";
      if (!groups.has(ym)) groups.set(ym, []);
      groups.get(ym).push({ photo: p, idx });
    });

    for (const [ym, list] of groups.entries()) {
      const sec = el("section", undefined, "album-month-group");
      const headLabel = /^\d{4}-\d{2}$/.test(ym) ? `${ym.slice(0, 4)} 年 ${Number(ym.slice(5, 7))} 月` : ym;
      sec.append(el("div", `${headLabel} · ${list.length} 张`, "album-month-head"));
      const grid = el("div", undefined, "photo-grid");
      for (const { photo, idx } of list) {
        const card = el("div", undefined, "photo-card");
        const wrap = el("div", undefined, "photo-thumb-wrap");
        const img = document.createElement("img");
        img.alt = photo.title || photo.name;
        img.dataset.photoId = String(photo.id);
        const cached = albumThumbCache.get(`${state.scope}:${photo.id}`);
        if (cached) {
          img.src = cached;
          img.classList.add("loaded");
        }
        wrap.append(img);
        card.append(wrap);

        const body = el("div", undefined, "photo-card-body");
        body.append(el("div", photo.title || photo.name, "photo-card-title"));
        const meta = el("div", undefined, "photo-card-meta");
        if (photo.album_name && state.activeAlbumId <= 0) {
          meta.append(el("span", `${photo.album_icon || "🖼️"} ${photo.album_name}`, "badge gold"));
        }
        if (photo.owner_role && ROLE_LABELS[photo.owner_role]) {
          meta.append(el("span", ROLE_LABELS[photo.owner_role], "badge"));
        }
        if (photo.taken_date) meta.append(el("span", photo.taken_date));
        body.append(meta);
        card.append(body);

        card.addEventListener("click", () => openLightbox(idx));
        grid.append(card);
      }
      sec.append(grid);
      frag.append(sec);
    }

    // 分页条
    const totalPages = Math.max(1, Math.ceil(state.albumTotal / 36));
    if (totalPages > 1) {
      const pager = el("div", undefined, "pager");
      const prev = el("button", "‹ 上页", "ghost sm");
      prev.type = "button";
      prev.disabled = state.albumPage <= 1;
      prev.addEventListener("click", () => {
        state.albumPage--;
        renderAlbumView();
      });
      const next = el("button", "下页 ›", "ghost sm");
      next.type = "button";
      next.disabled = state.albumPage >= totalPages;
      next.addEventListener("click", () => {
        state.albumPage++;
        renderAlbumView();
      });
      pager.append(prev, el("span", `${state.albumPage} / ${totalPages}`), next);
      frag.append(pager);
    }
  }

  const detail = $("detail");
  detail.replaceChildren(frag);
  observeAlbumImages(detail);
}

function openAlbumDialog(album = null) {
  state.editingAlbum = album;
  $("album-form-error").hidden = true;
  $("album-dialog-title").textContent = album ? "编辑子相册" : "新建子相册";
  $("album-save-btn").textContent = album ? "保存修改" : "创建相册";
  $("a-name").value = album ? album.name : "";
  $("a-icon").value = album ? album.icon || "🖼️" : "🖼️";
  $("a-desc").value = album ? album.description || "" : "";
  $("album-dialog").showModal();
}

async function submitAlbumForm(e) {
  e.preventDefault();
  $("album-form-error").hidden = true;
  try {
    if (state.editingAlbum) {
      await api("album_update", {
        scope: state.scope,
        album_id: state.editingAlbum.id,
        name: $("a-name").value.trim(),
        icon: $("a-icon").value.trim() || "🖼️",
        description: $("a-desc").value.trim(),
      });
      notice("已更新子相册");
    } else {
      const res = await api("album_create", {
        scope: state.scope,
        name: $("a-name").value.trim(),
        icon: $("a-icon").value.trim() || "🖼️",
        description: $("a-desc").value.trim(),
      });
      state.activeAlbumId = res.album.id;
      notice(res.created ? `已创建子相册「${res.album.name}」` : `已打开同名子相册「${res.album.name}」`);
    }
    $("album-dialog").close();
    await refreshNavCounts();
    await renderAlbumView();
  } catch (err) {
    $("album-form-error").textContent = err.message;
    $("album-form-error").hidden = false;
  }
}

function populateAlbumSelect(sel, selectedId = 0) {
  const opts = [el("option", "📂 未分类")];
  opts[0].value = "0";
  for (const a of state.albums) {
    const o = el("option", `${a.icon || "🖼️"} ${a.name}`);
    o.value = String(a.id);
    opts.push(o);
  }
  sel.replaceChildren(...opts);
  sel.value = String(selectedId > 0 ? selectedId : 0);
}

function openAlbumUploadDialog() {
  $("au-error").hidden = true;
  $("au-progress").hidden = true;
  $("au-files").value = "";
  $("au-preview").replaceChildren();
  $("au-preview").hidden = true;
  $("au-files-hint").textContent = `支持多选，单张图片不超过 ${state.lockedMeta.max_attachment_mb || 10} MB。`;
  populateAlbumSelect($("au-album"), state.activeAlbumId > 0 ? state.activeAlbumId : 0);
  $("au-owner-role").value = state.ownerRole || "master";
  $("au-date").value = new Date().toISOString().slice(0, 10);
  $("au-title").value = "";
  $("au-tags").value = "";
  $("au-caption").value = "";
  $("au-submit-btn").disabled = false;
  $("album-upload-dialog").showModal();
}

async function submitAlbumUploadForm(e) {
  e.preventDefault();
  $("au-error").hidden = true;
  const files = Array.from($("au-files").files || []);
  if (!files.length) {
    $("au-error").textContent = "请先选择至少一张图片。";
    $("au-error").hidden = false;
    return;
  }
  const maxBytes = (state.lockedMeta.max_attachment_mb || 10) * 1024 * 1024;
  const album_id = Number($("au-album").value || 0) || null;
  const owner_role = $("au-owner-role").value;
  const taken_date = $("au-date").value;
  const baseTitle = $("au-title").value.trim();
  const caption = $("au-caption").value.trim();
  const tags = $("au-tags").value.split(/[\s,，、]+/).map(s => s.trim()).filter(Boolean);

  $("au-submit-btn").disabled = true;
  $("au-progress").hidden = false;
  try {
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      if (f.size <= 0) throw new Error(`图片「${f.name}」内容为空`);
      if (f.size > maxBytes) throw new Error(`图片「${f.name}」超过单文件限制（${state.lockedMeta.max_attachment_mb || 10} MB）`);
      $("au-progress").textContent = `正在上传 ${i + 1} / ${files.length}：${f.name}…`;
      const content_base64 = await fileToBase64(f);
      const title = baseTitle ? (files.length === 1 ? baseTitle : `${baseTitle} (${i + 1})`) : "";
      await api("album_photo_upload", {
        scope: state.scope,
        filename: f.name,
        content_base64,
        album_id,
        owner_role,
        taken_date,
        title,
        caption,
        tags,
      });
    }
    $("album-upload-dialog").close();
    notice(`已成功上传 ${files.length} 张照片到相册`);
    await loadScopes();
    await refreshNavCounts();
    await renderAlbumView();
  } catch (err) {
    $("au-error").textContent = err.message || "上传失败";
    $("au-error").hidden = false;
  } finally {
    $("au-submit-btn").disabled = false;
    $("au-progress").hidden = true;
  }
}

async function openLightbox(index) {
  if (index < 0 || index >= state.albumPhotos.length) return;
  state.lightboxIndex = index;
  const photo = state.albumPhotos[index];
  $("lb-heading").textContent = photo.title || photo.name;
  $("lb-meta").textContent = `${photo.name} · ${Math.max(1, Math.ceil(photo.size / 1024))} KB · ${ROLE_LABELS[photo.owner_role] || photo.owner_role} · ${formatTime(photo.created_at)}`;
  $("lb-title").value = photo.title || "";
  populateAlbumSelect($("lb-album"), photo.album_id || 0);
  $("lb-date").value = photo.taken_date || "";
  $("lb-tags").value = (photo.tags || []).join(" ");
  $("lb-caption").value = photo.caption || "";
  $("lb-status").textContent = "";
  $("lb-prev").disabled = index <= 0;
  $("lb-next").disabled = index >= state.albumPhotos.length - 1;

  const img = $("lb-img");
  const thumb = albumThumbCache.get(`${state.scope}:${photo.id}`);
  img.src = thumb || "";
  img.alt = photo.title || photo.name;
  $("lb-loading").hidden = false;

  if (!$("lightbox-dialog").open) $("lightbox-dialog").showModal();

  try {
    const fullUrl = await fetchAlbumFull(photo.id);
    if (state.lightboxIndex === index) {
      img.src = fullUrl;
    }
  } catch (err) {
    if (state.lightboxIndex === index) $("lb-status").textContent = err.message || "原图加载失败";
  } finally {
    if (state.lightboxIndex === index) $("lb-loading").hidden = true;
  }
}

async function submitLightboxForm(e) {
  e.preventDefault();
  const photo = state.albumPhotos[state.lightboxIndex];
  if (!photo) return;
  const tags = $("lb-tags").value.split(/[\s,，、]+/).map(s => s.trim()).filter(Boolean);
  try {
    const updated = await api("album_photo_update", {
      scope: state.scope,
      id: photo.id,
      title: $("lb-title").value.trim(),
      album_id: Number($("lb-album").value || 0),
      taken_date: $("lb-date").value,
      tags,
      caption: $("lb-caption").value.trim(),
    });
    state.albumPhotos[state.lightboxIndex] = updated;
    $("lb-heading").textContent = updated.title || updated.name;
    $("lb-status").textContent = "已保存修改。";
    await refreshNavCounts();
    await renderAlbumView();
    const newIdx = state.albumPhotos.findIndex(p => p.id === updated.id);
    if (newIdx >= 0) {
      state.lightboxIndex = newIdx;
      $("lb-prev").disabled = newIdx <= 0;
      $("lb-next").disabled = newIdx >= state.albumPhotos.length - 1;
    } else {
      $("lightbox-dialog").close();
      notice("已保存并移出当前子相册筛选");
    }
  } catch (err) {
    $("lb-status").textContent = err.message || "保存失败";
  }
}

// ------------------------------------------------------------------ //
// 本子总览视图
// ------------------------------------------------------------------ //

async function renderBooksGallery() {
  const data = await api("books_list", { scope: state.scope, include_archived: true });
  const books = data.items || [];
  state.books = books.filter(b => !b.archived);
  renderQuickBooks();

  const frag = document.createDocumentFragment();
  const top = el("div", undefined, "panel-head");
  top.append(el("h3", `📚 自定义小本子（共 ${books.length} 本）`));
  const btn = el("button", "+ 新建小本子", "primary sm");
  btn.type = "button";
  btn.addEventListener("click", openBookDialog);
  top.append(btn);
  frag.append(top);

  if (!books.length) {
    frag.append(el("div", "还没有自定义小本子，点击右上角「+ 新建小本子」，自由组合书影音评分、轻账本、习惯打卡或任意字段。", "empty"));
  } else {
    const grid = el("div", undefined, "books-grid");
    for (const b of books) {
      const card = el("div", undefined, "book-card");
      const head = el("div", undefined, "panel-head");
      head.append(
        el("strong", `${b.icon || "📘"} ${b.name}`),
        el("span", b.archived ? "已归档" : TEMPLATE_LABELS[b.template] || b.template, "badge blue")
      );
      card.append(head);
      if (b.description) card.append(el("div", b.description, "muted"));
      const foot = el("div", undefined, "rec-foot");
      foot.append(el("span", `${b.entry_count || 0} 条记录`));
      const archBtn = el("button", b.archived ? "恢复" : "归档", "ghost sm");
      archBtn.type = "button";
      archBtn.addEventListener("click", async e => {
        e.stopPropagation();
        await api("book_update", { scope: state.scope, book_id: b.id, archived: !b.archived });
        notice(b.archived ? "已恢复本子" : "已归档本子");
        await refreshNavCounts();
        await renderBooksGallery();
      });
      foot.append(archBtn);
      card.append(foot);
      card.addEventListener("click", () => {
        state.activeBookId = b.id;
        switchView("book");
      });
      grid.append(card);
    }
    frag.append(grid);
  }
  $("detail").replaceChildren(frag);
}

async function loadBookBanner(bookId) {
  const banner = $("book-summary-banner");
  try {
    const s = await api("book_summary", { scope: state.scope, book_id: bookId });
    const bits = [`${s.book.icon || "📘"} ${s.book.name}（${TEMPLATE_LABELS[s.book.template] || ""} · ${s.total} 条）`];
    if (s.ledger) {
      bits.push(`支出 ¥${s.ledger.expense} ｜ 收入 ¥${s.ledger.income} ｜ 结余 ¥${s.ledger.net}`);
    } else if (s.collection) {
      if (s.collection.avg_rating) bits.push(`均分 ⭐${s.collection.avg_rating}`);
      const p = Object.entries(s.collection.by_progress || {}).map(([k, v]) => `${k}:${v}`).join(" / ");
      if (p) bits.push(p);
    } else if (s.habit) {
      bits.push(`累计打卡 ${s.habit.checked_days} 天`);
    }
    banner.textContent = bits.join(" · ");
    banner.hidden = false;
  } catch {
    banner.hidden = true;
  }
}

// ------------------------------------------------------------------ //
// 列表与详情
// ------------------------------------------------------------------ //

async function loadList() {
  const payload = {
    scope: state.scope,
    deleted: state.view === "trash",
    query: state.query,
    page: state.page,
    owner_role: state.ownerRole,
  };
  if (["note", "diary", "task", "anchor"].includes(state.view)) payload.kind = state.view;
  if (state.view === "book") {
    payload.kind = "custom";
    payload.book_id = state.activeBookId;
  }
  if (state.view === "diary" && state.day) payload.day = state.day;
  if (state.view === "task" && state.subFilter) {
    if (state.subFilter.startsWith("status:")) payload.status = state.subFilter.slice(7);
    if (state.subFilter.startsWith("sub:")) payload.subtype = state.subFilter.slice(4);
  }

  const res = await api("search", payload);
  $("count").textContent = `共 ${res.total} 条`;
  const box = $("records");
  if (!res.items.length) {
    box.replaceChildren(el("div", "暂无符合条件的记录", "empty"));
  } else {
    box.replaceChildren(...res.items.map(renderListCard));
  }

  const totalPages = Math.max(1, Math.ceil(res.total / 20));
  $("pages").hidden = totalPages <= 1;
  $("page-number").textContent = `${res.page} / ${totalPages}`;
  $("previous").disabled = res.page <= 1;
  $("next").disabled = res.page >= totalPages;
}

function renderListCard(item) {
  const card = el("div", undefined, "rec-card" + (state.selectedId === item.id ? " selected" : "") + (item.status === "done" ? " done" : ""));
  const top = el("div", undefined, "rec-top");
  if (item.kind === "task" && state.view !== "trash") {
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = item.status === "done";
    cb.addEventListener("click", async e => {
      e.stopPropagation();
      await quickToggleTask(item.id);
    });
    top.append(cb);
  }
  top.append(el("div", item.title, "rec-title"));
  if (item.kind === "anchor" && item.anchor_calc?.label) {
    top.append(el("span", item.anchor_calc.label, "badge gold"));
  }
  card.append(top);

  if (item.preview) card.append(el("div", item.preview, "rec-preview"));

  const foot = el("div", undefined, "rec-foot");
  if (item.subtype && SUBTYPE_LABELS[item.subtype]) foot.append(el("span", SUBTYPE_LABELS[item.subtype], "badge blue"));
  if (item.owner_role && ROLE_LABELS[item.owner_role]) foot.append(el("span", ROLE_LABELS[item.owner_role], "badge"));
  if (item.due_date) foot.append(el("span", `📅 ${item.due_date}`));
  if (item.revision_count > 0) foot.append(el("span", `留痕 ${item.revision_count}`, "badge"));
  for (const tag of (item.tags || []).slice(0, 3)) foot.append(el("span", "#" + tag));
  card.append(foot);

  card.addEventListener("click", () => {
    state.selectedId = item.id;
    $("workspace").classList.add("reading");
    for (const c of $("records").querySelectorAll(".rec-card")) c.classList.remove("selected");
    card.classList.add("selected");
    loadDetail(item.id);
  });
  return card;
}

async function quickToggleTask(entryId, checklistId = "") {
  try {
    await api("toggle_task", { scope: state.scope, id: entryId, checklist_id: checklistId });
    await refreshNavCounts();
    await refreshCurrentView();
  } catch (e) {
    notice(e.message, true);
  }
}

async function loadDetail(entryId) {
  clearPreviews();
  const entry = await api("read", { scope: state.scope, id: entryId, deleted: state.view === "trash" });
  state.currentEntry = entry;

  const art = el("article", undefined, "article");
  const head = el("div", undefined, "article-head");
  head.append(el("h2", entry.title));

  const acts = el("div", undefined, "article-actions");
  if (!entry.deleted_at) {
    if (entry.kind === "task") {
      const doneBtn = el("button", entry.status === "done" ? "标为未完成" : "✓ 标为完成", "sm");
      doneBtn.type = "button";
      doneBtn.addEventListener("click", () => quickToggleTask(entry.id));
      acts.append(doneBtn);
    }
    const editBtn = el("button", "编辑", "primary sm");
    editBtn.type = "button";
    editBtn.addEventListener("click", () => openEntryDialog(entry));
    acts.append(editBtn);

    const revBtn = el("button", `修订留痕 (${entry.revision_count || 0})`, "sm");
    revBtn.type = "button";
    revBtn.addEventListener("click", () => openRevisionsDialog(entry));
    acts.append(revBtn);

    const delBtn = el("button", "删除", "danger sm");
    delBtn.type = "button";
    delBtn.addEventListener("click", async () => {
      if (await confirmAction("移入回收站", `确定把「${entry.title}」移入回收站吗？`, "移入回收站")) {
        await api("trash", { scope: state.scope, id: entry.id, deleted: false });
        state.selectedId = null;
        notice("已移入回收站");
        await loadScopes();
        await refreshNavCounts();
        await refreshCurrentView();
      }
    });
    acts.append(delBtn);
  } else {
    const resBtn = el("button", "恢复记录", "primary sm");
    resBtn.type = "button";
    resBtn.addEventListener("click", async () => {
      await api("trash", { scope: state.scope, id: entry.id, deleted: true });
      state.selectedId = null;
      notice("已恢复记录");
      await loadScopes();
      await refreshNavCounts();
      await refreshCurrentView();
    });
    acts.append(resBtn);
  }
  head.append(acts);
  art.append(head);

  const metaBar = el("div", undefined, "article-meta");
  metaBar.append(el("span", `#${entry.id}`), el("span", KIND_LABELS[entry.kind] || entry.kind, "badge blue"));
  if (entry.subtype && SUBTYPE_LABELS[entry.subtype]) metaBar.append(el("span", SUBTYPE_LABELS[entry.subtype], "badge"));
  if (entry.book) metaBar.append(el("span", `${entry.book.icon || "📘"} ${entry.book.name}`, "badge gold"));
  metaBar.append(el("span", ROLE_LABELS[entry.owner_role] || entry.owner_role, "badge"));
  if (entry.due_date) metaBar.append(el("span", `日期：${entry.due_date}`));
  metaBar.append(el("span", `更新：${formatTime(entry.updated_at)}`));
  for (const s of entry.sources || []) {
    metaBar.append(el("span", CHANNEL_LABELS[s.channel] || s.channel, "badge"));
  }
  art.append(metaBar);

  if (entry.tags?.length) {
    const tagRow = el("div", undefined, "article-meta");
    for (const t of entry.tags) tagRow.append(el("span", "#" + t, "badge blue"));
    art.append(tagRow);
  }

  // 纪念日横幅
  if (entry.kind === "anchor" && entry.anchor_calc) {
    const hero = el("div", undefined, "anchor-hero");
    const syncHint = state.lockedMeta.mesh_connected
      ? entry.meta?.sync_to_schedule !== false
        ? " · 已同步大日程"
        : " · 仅本子内保存"
      : "";
    hero.append(
      el("div", entry.anchor_calc.label, "anchor-days"),
      el("div", `下次日期：${entry.anchor_calc.next_date || entry.due_date}${syncHint}`, "muted")
    );
    art.append(hero);
  }

  // 待问高亮提示
  if (entry.kind === "task" && entry.subtype === "ask" && (entry.meta?.target || entry.meta?.question)) {
    const qBox = el("div", undefined, "sub-box");
    qBox.append(el("strong", `想顺口问 ${entry.meta.target || "对方"}：`), el("div", entry.meta.question || entry.title));
    art.append(qBox);
  }

  // 清单子项（支持直接勾选）
  if (entry.meta?.checklist?.length) {
    const cl = el("div", undefined, "checklist-box");
    for (const item of entry.meta.checklist) {
      const row = el("label", undefined, "check-item" + (item.done ? " done" : ""));
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = !!item.done;
      cb.disabled = !!entry.deleted_at;
      cb.addEventListener("change", () => quickToggleTask(entry.id, item.id));
      row.append(cb, el("span", item.text));
      cl.append(row);
    }
    art.append(cl);
  }

  // 自定义本子字段
  const fields = entry.meta?.fields;
  if (fields && Object.keys(fields).length) {
    const fg = el("div", undefined, "fields-table");
    const labelMap = {};
    for (const f of entry.book?.fields_schema || []) labelMap[f.key] = f.label;
    for (const [k, v] of Object.entries(fields)) {
      const chip = el("div", undefined, "field-chip");
      chip.append(el("div", labelMap[k] || k, "k"), el("div", typeof v === "boolean" ? (v ? "是" : "否") : String(v), "v"));
      fg.append(chip);
    }
    art.append(fg);
  }

  if (entry.body) art.append(el("div", entry.body, "article-body"));
  if (entry.reason) {
    const r = el("div", undefined, "sub-box");
    r.append(el("span", "备注/理由：", "muted"), el("span", entry.reason));
    art.append(r);
  }

  if (entry.links?.length) {
    const lb = el("div", undefined, "sub-box");
    lb.append(el("div", "相关链接：", "muted"));
    for (const lk of entry.links) {
      const a = el("a", lk);
      a.href = lk;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.style.display = "block";
      a.style.wordBreak = "break-all";
      lb.append(a);
    }
    art.append(lb);
  }

  const attList = entry.attachments || [];
  if (!entry.deleted_at || attList.length) {
    const attSection = el("div", undefined, "att-section");
    const attHead = el("div", undefined, "att-section-head");
    attHead.append(el("strong", `📎 附件 (${attList.length})`));
    if (!entry.deleted_at) {
      const picker = document.createElement("input");
      picker.type = "file";
      picker.multiple = true;
      picker.hidden = true;
      const uploadBtn = el("button", "+ 上传附件", "ghost sm");
      uploadBtn.type = "button";
      uploadBtn.addEventListener("click", () => picker.click());
      picker.addEventListener("change", async () => {
        if (!picker.files?.length) return;
        uploadBtn.disabled = true;
        uploadBtn.textContent = "上传中…";
        try {
          const n = await uploadFilesToEntry(entry.id, picker.files);
          notice(`已上传 ${n} 个附件`);
          await loadDetail(entry.id);
        } catch (err) {
          notice(err.message || "上传附件失败", true);
          uploadBtn.disabled = false;
          uploadBtn.textContent = "+ 上传附件";
        } finally {
          picker.value = "";
        }
      });
      attHead.append(uploadBtn, picker);
    }
    attSection.append(attHead);

    if (attList.length) {
      const ag = el("div", undefined, "attachments-grid");
      for (const att of attList) {
        const card = el("div", undefined, "att-card");
        card.append(el("div", `${att.name} (${Math.max(1, Math.ceil(att.size / 1024))} KB)`, "muted"));
        const actRow = el("div", undefined, "att-actions");
        const loadBtn = el("button", att.kind === "image" ? "预览图片" : "下载文件", "sm");
        loadBtn.type = "button";
        loadBtn.addEventListener("click", () => fetchAttachment(entry.id, att, card, loadBtn));
        actRow.append(loadBtn);
        if (!entry.deleted_at) {
          const rmBtn = el("button", "删除", "danger sm");
          rmBtn.type = "button";
          rmBtn.addEventListener("click", async () => {
            if (await confirmAction("删除附件", `确定永久删除附件「${att.name}」吗？`, "删除")) {
              await api("attachment_delete", { scope: state.scope, id: entry.id, attachment_id: att.id });
              notice("已删除附件");
              await loadDetail(entry.id);
            }
          });
          actRow.append(rmBtn);
        }
        card.append(actRow);
        ag.append(card);
      }
      attSection.append(ag);
    } else {
      attSection.append(el("div", "暂无附件，可点击右上角「+ 上传附件」添加图片或文件。", "muted"));
    }
    art.append(attSection);
  }

  $("detail").replaceChildren(art);
}

async function fetchAttachment(entryId, att, card, btn) {
  btn.disabled = true;
  btn.textContent = "加载中…";
  try {
    const chunks = [];
    let offset = 0, mime = "application/octet-stream";
    while (true) {
      const part = await api("attachment", {
        scope: state.scope,
        deleted: state.view === "trash",
        id: entryId,
        attachment_id: att.id,
        offset,
      });
      mime = part.mime || mime;
      const bin = atob(part.chunk);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      chunks.push(bytes);
      if (part.next >= part.size || !part.chunk) break;
      offset = part.next;
    }
    const blob = new Blob(chunks, { type: mime });
    const url = URL.createObjectURL(blob);
    previewURLs.add(url);
    if (att.kind === "image") {
      const img = document.createElement("img");
      img.src = url;
      img.alt = att.name;
      card.prepend(img);
      btn.remove();
    } else {
      const a = document.createElement("a");
      a.href = url;
      a.download = att.name;
      a.click();
      btn.disabled = false;
      btn.textContent = "重新下载";
    }
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "加载失败";
    notice(e.message, true);
  }
}

// ------------------------------------------------------------------ //
// 悄悄话（严格隐私：不暴露任何未解锁篇数与时间，仅展示主动解锁分享）
// ------------------------------------------------------------------ //

async function renderLockedView() {
  await loadMeta();
  const data = await api("locked_unlocked_list", { page: state.page });
  const lm = state.lockedMeta;
  const owner = String(lm.owner_name || "").trim();
  const who = owner || "TA";
  const heading = owner ? `💌 ${owner}的悄悄话` : "💌 悄悄话";
  $("count").textContent = `共 ${data.total || 0} 篇悄悄话分享`;

  const totalPages = Math.max(1, Math.ceil((data.total || 0) / 20));
  $("pages").hidden = totalPages <= 1;
  $("page-number").textContent = `${data.page || 1} / ${totalPages}`;
  $("previous").disabled = (data.page || 1) <= 1;
  $("next").disabled = (data.page || 1) >= totalPages;

  const listBox = $("records");
  if (!data.items?.length) {
    listBox.replaceChildren(el("div", `${who}还没有主动解锁分享悄悄话。`, "empty"));
  } else {
    listBox.replaceChildren(
      ...data.items.map(it => {
        const card = el("div", undefined, "rec-card" + (state.selectedId === it.id ? " selected" : ""));
        card.append(el("div", it.title, "rec-title"));
        if (it.preview) card.append(el("div", it.preview, "rec-preview"));
        const foot = el("div", undefined, "rec-foot");
        foot.append(el("span", formatTime(it.updated_at)));
        if (it.mood) foot.append(el("span", it.mood, "badge gold"));
        for (const tag of (it.tags || []).slice(0, 3)) foot.append(el("span", "#" + tag));
        card.append(foot);
        card.addEventListener("click", async () => {
          state.selectedId = it.id;
          for (const c of listBox.querySelectorAll(".rec-card")) c.classList.remove("selected");
          card.classList.add("selected");
          const full = await api("locked_unlocked_read", { id: it.id });
          const art = el("article", undefined, "article");
          art.append(el("h2", `💌 ${full.title}`));
          const meta = el("div", undefined, "article-meta");
          meta.append(el("span", `主动解锁分享 · ${formatTime(full.updated_at)}`));
          if (full.mood) meta.append(el("span", `心情：${full.mood}`, "badge gold"));
          for (const tag of full.tags || []) meta.append(el("span", "#" + tag, "badge blue"));
          art.append(meta, el("div", full.body, "article-body"));
          $("detail").replaceChildren(art);
          $("workspace").classList.add("reading");
        });
        return card;
      })
    );
  }

  const info = el("div", undefined, "article");
  info.append(
    el("h2", heading),
    el(
      "p",
      `这里存放${who}主动解锁分享给你看的内容；未解锁的私密心事严格保密，不会展示篇数、标题或记录时间。`
    ),
    el(
      "p",
      data.items?.length ? "点击左侧列表中的任意一篇，即可阅读完整内容。" : `当${who}哪天想把悄悄话给你看时，它会出现在这里。`,
      "muted"
    )
  );
  $("detail").replaceChildren(info);
}

// ------------------------------------------------------------------ //
// 修订留痕弹窗（查看 / 一键回滚 / 主人手动单删 / 清空全部）
// ------------------------------------------------------------------ //

async function openRevisionsDialog(entry) {
  const dlg = $("revisions-dialog");
  $("revisions-sub").textContent = `#${entry.id}「${entry.title}」的历史修订快照`;
  const renderList = async () => {
    const data = await api("revisions", { scope: state.scope, id: entry.id });
    const items = data.items || [];
    $("btn-clear-revisions").disabled = items.length === 0;
    const box = $("revisions-list");
    if (!items.length) {
      box.replaceChildren(el("div", "当前没有任何修订留痕。", "empty"));
      return;
    }
    box.replaceChildren(
      ...items.map(rev => {
        const card = el("div", undefined, "rev-card");
        const head = el("div", undefined, "rev-head");
        const left = el("div");
        left.append(
          el("strong", `v${rev.version} · ${rev.edit_summary || "修订"}`),
          el("div", `${EDITOR_LABELS[rev.editor] || rev.editor} · ${formatTime(rev.created_at)}`, "muted")
        );
        const btns = el("div", undefined, "head-actions");
        const restoreBtn = el("button", "恢复此版", "primary sm");
        restoreBtn.type = "button";
        restoreBtn.addEventListener("click", async () => {
          if (await confirmAction("恢复历史版本", `确定将「${entry.title}」恢复到 v${rev.version} 吗？（当前内容会自动另存一份新留痕）`, "恢复")) {
            await api("revision_restore", { scope: state.scope, id: entry.id, revision_id: rev.id });
            notice(`已恢复到 v${rev.version}`);
            dlg.close();
            await refreshCurrentView();
          }
        });
        const delBtn = el("button", "删除留痕", "danger sm");
        delBtn.type = "button";
        delBtn.addEventListener("click", async () => {
          if (await confirmAction("删除这条修订记录", `确定永久删除 v${rev.version} 的修订留痕吗？不影响当前正文。`, "删除")) {
            await api("revision_delete", { scope: state.scope, id: entry.id, revision_id: rev.id });
            notice(`已删除 v${rev.version} 留痕`);
            await renderList();
            await loadDetail(entry.id);
          }
        });
        btns.append(restoreBtn, delBtn);
        head.append(left, btns);
        card.append(head);

        const metaLine = el("div", `标题：${rev.title}` + (rev.tags?.length ? ` ｜ 标签：${rev.tags.map(t => "#" + t).join(" ")}` : ""), "muted");
        card.append(metaLine);
        if (rev.body) card.append(el("div", rev.body, "rev-body"));
        return card;
      })
    );
  };

  $("btn-clear-revisions").onclick = async () => {
    if (await confirmAction("清空全部修订留痕", `确定永久清空「${entry.title}」的所有历史留痕吗？当前内容不会受影响。`, "全部清空")) {
      await api("revision_clear", { scope: state.scope, id: entry.id });
      notice("已清空全部修订留痕");
      await renderList();
      await loadDetail(entry.id);
    }
  };

  await renderList();
  dlg.showModal();
}

// ------------------------------------------------------------------ //
// 新建 / 编辑弹窗
// ------------------------------------------------------------------ //

function syncEntryFormLayout() {
  const kind = $("f-kind").value;
  $("wrap-subtype").hidden = !["task", "anchor"].includes(kind);
  $("wrap-book").hidden = kind !== "custom";
  $("wrap-status").hidden = kind !== "task";
  $("wrap-date").hidden = !["diary", "task", "anchor", "custom"].includes(kind);
  $("label-date").textContent = kind === "diary" ? "日记日期" : kind === "anchor" ? "纪念日/目标日*" : "日期（选填）";
  $("section-anchor").hidden = kind !== "anchor";
  $("section-task").hidden = kind !== "task";
  $("section-custom-fields").hidden = kind !== "custom";

  if (kind === "task") {
    const prev = $("f-subtype").value;
    $("f-subtype").replaceChildren(
      ...["todo", "wish", "ask", "checklist"].map(k => {
        const o = el("option", SUBTYPE_LABELS[k]);
        o.value = k;
        return o;
      })
    );
    if (["todo", "wish", "ask", "checklist"].includes(prev)) $("f-subtype").value = prev;
    $("section-ask-extra").hidden = $("f-subtype").value !== "ask";
  } else if (kind === "anchor") {
    const prev = $("f-subtype").value;
    $("f-subtype").replaceChildren(
      ...["anniversary", "countdown", "milestone"].map(k => {
        const o = el("option", SUBTYPE_LABELS[k]);
        o.value = k;
        return o;
      })
    );
    if (["anniversary", "countdown", "milestone"].includes(prev)) $("f-subtype").value = prev;
  }

  if (kind === "custom") {
    renderCustomFieldsInputs();
  }
}

function renderCustomFieldsInputs(existingValues = {}) {
  const box = $("section-custom-fields");
  const bid = Number($("f-book").value || 0);
  const book = state.books.find(b => b.id === bid);
  if (!book || !(book.fields_schema || []).length) {
    box.replaceChildren(el("div", "该本子无额外固定字段，直接填写标题和正文即可。", "muted"));
    return;
  }
  const grid = el("div", undefined, "form-grid");
  for (const f of book.fields_schema) {
    const wrap = el("label", f.label, "field");
    let inp;
    const val = existingValues[f.key];
    if (f.type === "select" && f.options?.length) {
      inp = document.createElement("select");
      inp.append(el("option", "（未选）"));
      inp.firstChild.value = "";
      for (const opt of f.options) {
        const o = el("option", opt);
        o.value = opt;
        inp.append(o);
      }
      if (val !== undefined) inp.value = String(val);
    } else if (f.type === "bool") {
      inp = document.createElement("input");
      inp.type = "checkbox";
      inp.checked = Boolean(val);
    } else {
      inp = document.createElement("input");
      inp.type = f.type === "number" ? "number" : f.type === "date" ? "date" : "text";
      if (f.type === "number") inp.step = "any";
      if (val !== undefined) inp.value = String(val);
    }
    inp.dataset.fieldKey = f.key;
    inp.dataset.fieldType = f.type;
    wrap.append(inp);
    grid.append(wrap);
  }
  box.replaceChildren(grid);
}

function openEntryDialog(entry = null, defaultKind = "") {
  state.editingEntry = entry;
  $("entry-form-error").hidden = true;
  $("entry-dialog-title").textContent = entry ? `编辑 #${entry.id}` : "新建记录";
  $("wrap-edit-summary").hidden = !entry;
  $("f-edit-summary").value = "";
  if ($("f-files")) $("f-files").value = "";
  if ($("f-files-hint")) {
    $("f-files-hint").textContent = `支持多选，单文件不超过 ${state.lockedMeta.max_attachment_mb || 10} MB；保存后自动附加到记录。`;
  }
  if ($("wrap-sync-schedule")) {
    $("wrap-sync-schedule").hidden = !state.lockedMeta.mesh_connected;
  }

  // 填充本子下拉
  $("f-book").replaceChildren(
    ...state.books.map(b => {
      const o = el("option", `${b.icon || "📘"} ${b.name}`);
      o.value = String(b.id);
      return o;
    })
  );

  const kind = entry
    ? entry.kind
    : defaultKind || (["note", "diary", "task", "anchor"].includes(state.view) ? state.view : state.view === "book" ? "custom" : "note");
  $("f-kind").value = kind;
  $("f-kind").disabled = !!entry;
  $("f-owner-role").value = entry ? entry.owner_role : state.ownerRole || "master";
  $("f-title").value = entry ? entry.title : "";
  $("f-body").value = entry ? entry.body : "";
  $("f-tags").value = entry ? (entry.tags || []).join(" ") : "";
  $("f-date").value = entry ? entry.diary_date || entry.due_date || "" : "";

  if (entry?.book_id) $("f-book").value = String(entry.book_id);
  else if (state.view === "book" && state.activeBookId) $("f-book").value = String(state.activeBookId);

  syncEntryFormLayout();
  if (entry?.subtype) $("f-subtype").value = entry.subtype;
  if (kind === "task") {
    $("f-status").value = entry?.status || "open";
    $("section-ask-extra").hidden = $("f-subtype").value !== "ask";
    $("f-ask-target").value = entry?.meta?.target || "";
    $("f-ask-question").value = entry?.meta?.question || "";
    $("f-checklist").value = (entry?.meta?.checklist || [])
      .map(c => (c.done ? "[x] " : "") + c.text)
      .join("\n");
  } else if (kind === "anchor") {
    $("f-repeat").value = entry?.meta?.repeat || "yearly";
    $("f-remind-days").value = String(entry?.meta?.remind_days ?? 7);
    $("f-sync-schedule").checked = entry?.meta?.sync_to_schedule !== false;
  } else if (kind === "custom") {
    renderCustomFieldsInputs(entry?.meta?.fields || {});
  }

  $("entry-dialog").showModal();
}

async function submitEntryForm(e) {
  e.preventDefault();
  $("entry-form-error").hidden = true;
  const kind = $("f-kind").value;
  const tags = $("f-tags").value.split(/[\s,，、]+/).map(s => s.trim()).filter(Boolean);
  const meta = {};

  if (kind === "task") {
    const lines = $("f-checklist").value.split("\n").map(s => s.trim()).filter(Boolean);
    if (lines.length) {
      meta.checklist = lines.map((line, i) => {
        const done = /^\[[xX]\]\s*/.test(line);
        return { id: `c${i + 1}`, text: line.replace(/^\[[xX ]\]\s*/, ""), done };
      });
    } else if (state.editingEntry?.meta?.checklist?.length) {
      meta.checklist = [];
    }
    if ($("f-subtype").value === "ask") {
      if ($("f-ask-target").value.trim()) meta.target = $("f-ask-target").value.trim();
      if ($("f-ask-question").value.trim()) meta.question = $("f-ask-question").value.trim();
    }
  } else if (kind === "anchor") {
    meta.repeat = $("f-repeat").value;
    meta.remind_days = Number($("f-remind-days").value || 7);
    meta.sync_to_schedule = $("f-sync-schedule").checked;
  } else if (kind === "custom") {
    const fields = {};
    for (const inp of $("section-custom-fields").querySelectorAll("[data-field-key]")) {
      const k = inp.dataset.fieldKey, t = inp.dataset.fieldType;
      if (t === "bool") fields[k] = inp.checked;
      else if (t === "number" && inp.value !== "") fields[k] = Number(inp.value);
      else if (inp.value !== "") fields[k] = inp.value;
    }
    meta.fields = fields;
  }

  try {
    let targetId = state.editingEntry ? state.editingEntry.id : 0;
    const filesToUpload = $("f-files")?.files ? Array.from($("f-files").files) : [];
    if (state.editingEntry) {
      const payload = {
        scope: state.scope,
        deleted: false,
        id: state.editingEntry.id,
        updated_at: state.editingEntry.updated_at,
        title: $("f-title").value,
        body: $("f-body").value,
        tags,
        owner_role: $("f-owner-role").value,
        edit_summary: $("f-edit-summary").value.trim() || "网页端编辑",
        meta,
      };
      if (["task", "anchor"].includes(kind)) payload.subtype = $("f-subtype").value;
      if (kind === "task") payload.status = $("f-status").value;
      if (["task", "anchor", "custom"].includes(kind)) payload.due_date = $("f-date").value;
      await api("edit", payload);
      const uploaded = filesToUpload.length ? await uploadFilesToEntry(targetId, filesToUpload) : 0;
      notice(uploaded ? `已保存修改并上传 ${uploaded} 个附件` : "已保存修改并记录修订留痕");
    } else {
      const payload = {
        scope: state.scope,
        kind,
        title: $("f-title").value,
        body: $("f-body").value,
        tags,
        owner_role: $("f-owner-role").value,
        meta,
      };
      if (["task", "anchor"].includes(kind)) payload.subtype = $("f-subtype").value;
      if (kind === "diary") payload.diary_date = $("f-date").value;
      else if ($("f-date").value) payload.due_date = $("f-date").value;
      if (kind === "custom") payload.book_id = Number($("f-book").value || 0);
      const res = await api("create", payload);
      targetId = res.id;
      state.selectedId = res.id;
      const uploaded = filesToUpload.length ? await uploadFilesToEntry(targetId, filesToUpload) : 0;
      notice(uploaded ? `已新建记录并上传 ${uploaded} 个附件` : "已新建记录");
    }
    if ($("f-files")) $("f-files").value = "";
    $("entry-dialog").close();
    await loadScopes();
    await loadBooks();
    await refreshNavCounts();
    await refreshCurrentView();
  } catch (err) {
    $("entry-form-error").textContent = err.message;
    $("entry-form-error").hidden = false;
  }
}

// ------------------------------------------------------------------ //
// 新建本子弹窗
// ------------------------------------------------------------------ //

function openBookDialog() {
  $("book-form-error").hidden = true;
  $("b-name").value = "";
  $("b-icon").value = "📘";
  $("b-template").value = "collection";
  $("b-desc").value = "";
  $("b-fields").value = "";
  $("wrap-b-fields").hidden = $("b-template").value !== "custom";
  $("book-dialog").showModal();
}

async function submitBookForm(e) {
  e.preventDefault();
  $("book-form-error").hidden = true;
  const tpl = $("b-template").value;
  const payload = {
    scope: state.scope,
    name: $("b-name").value.trim(),
    icon: $("b-icon").value.trim() || "📘",
    template: tpl,
    description: $("b-desc").value.trim(),
  };
  if (tpl === "custom") {
    const lines = $("b-fields").value.split("\n").map(s => s.trim()).filter(Boolean);
    payload.fields_schema = lines.map(line => {
      const [label, type = "text", opts = ""] = line.split(":");
      const item = { label: label.trim(), type: type.trim() || "text" };
      if (item.type === "select" && opts) item.options = opts.split(/[,，]/).map(s => s.trim()).filter(Boolean);
      return item;
    });
  }
  try {
    const res = await api("book_create", payload);
    $("book-dialog").close();
    notice(res.created ? `已创建本子「${res.book.name}」` : `已打开同名本子「${res.book.name}」`);
    await loadBooks();
    await refreshNavCounts();
    state.activeBookId = res.book.id;
    switchView("book");
  } catch (err) {
    $("book-form-error").textContent = err.message;
    $("book-form-error").hidden = false;
  }
}

// ------------------------------------------------------------------ //
// 日记月历 & 会话设置
// ------------------------------------------------------------------ //

async function loadCalendar() {
  if (!state.scope) return;
  const monthInput = $("month");
  if (!monthInput.value) monthInput.value = new Date().toISOString().slice(0, 7);
  const month = monthInput.value;
  const days = new Set(await api("calendar", { scope: state.scope, month, deleted: false }));
  const [y, m] = month.split("-").map(Number);
  const firstDow = new Date(y, m - 1, 1).getDay();
  const totalDays = new Date(y, m, 0).getDate();
  const grid = $("calendar-days");
  grid.replaceChildren();
  for (let i = 0; i < firstDow; i++) grid.append(el("span", ""));
  for (let d = 1; d <= totalDays; d++) {
    const iso = `${month}-${String(d).padStart(2, "0")}`;
    const btn = el("button", String(d), "cal-day" + (days.has(iso) ? " has" : "") + (state.day === iso ? " active" : ""));
    btn.type = "button";
    btn.addEventListener("click", () => {
      state.day = state.day === iso ? "" : iso;
      $("clear-day").textContent = state.day ? `${state.day} ×` : "";
      $("clear-day").hidden = !state.day;
      state.page = 1;
      loadCalendar();
      loadList();
    });
    grid.append(btn);
  }
}

async function openPolicyDialog() {
  const hasScope = Boolean(state.scope);
  $("policy-session-wrap").hidden = !hasScope;
  $("policy-no-scope").hidden = hasScope;
  $("btn-format-scope").hidden = !hasScope;
  $("policy-status").textContent = "";
  if (hasScope) {
    const data = await api("policy", { scope: state.scope });
    $("policy-scope").textContent = state.scope;
    $("write-mode").value = data.policy.mode || "inherit";
    $("note-cooldown").value = data.policy.note_cooldown ?? "";
    $("note-limit").value = data.policy.note_limit ?? "";
    $("diary-cooldown").value = data.policy.diary_cooldown ?? "";
    $("diary-limit").value = data.policy.diary_limit ?? "";
    $("policy-help").textContent = `插件默认：冷却 ${data.cooldown} 秒，每日上限 ${data.limit} 次。`;
  } else {
    $("policy-scope").textContent = "全局数据管理";
  }
  $("policy-dialog").showModal();
}

async function submitPolicyForm(e) {
  e.preventDefault();
  if (!state.scope) return;
  const numOrNull = id => ($(id).value.trim() === "" ? null : Number($(id).value));
  try {
    await api("policy", {
      scope: state.scope,
      patch: {
        mode: $("write-mode").value,
        note_cooldown: numOrNull("note-cooldown"),
        note_limit: numOrNull("note-limit"),
        diary_cooldown: numOrNull("diary-cooldown"),
        diary_limit: numOrNull("diary-limit"),
      },
    });
    $("policy-status").textContent = "已保存。";
    setTimeout(() => $("policy-dialog").close(), 350);
  } catch (err) {
    $("policy-status").textContent = err.message;
  }
}

function openFormatDialog(mode) {
  state.formatMode = mode;
  const isAll = mode === "all";
  const phrase = isAll ? "确认清空全部" : "确认清空";
  $("format-title").textContent = isAll ? "⚠️ 格式化整个生活宝石匣" : "⚠️ 清空当前会话数据";
  $("format-desc").textContent = isAll
    ? "将永久删除全部会话的小记、日记、清单、纪念日、自定义小本子、修订留痕、全部附件文件、会话策略以及悄悄话带锁暗格，不留备份，无法撤销！"
    : `将永久删除当前会话（${state.scope}）下的全部公开记录、回收站、自定义本子、修订留痕、附件文件与会话设置，不留备份，无法撤销！（不影响其他会话与悄悄话暗格）`;
  $("format-phrase-label").textContent = `请输入「${phrase}」以继续：`;
  $("format-confirm-input").value = "";
  $("format-confirm-input").placeholder = phrase;
  $("format-confirm-btn").disabled = true;
  $("format-error").hidden = true;
  $("format-dialog").showModal();
}

async function submitFormatForm(e) {
  e.preventDefault();
  const mode = state.formatMode;
  const expected = mode === "all" ? "确认清空全部" : "确认清空";
  const input = $("format-confirm-input").value.trim();
  if (input !== expected) {
    $("format-error").textContent = `请完整输入「${expected}」。`;
    $("format-error").hidden = false;
    return;
  }
  $("format-error").hidden = true;
  $("format-confirm-btn").disabled = true;
  try {
    const res = await api("format", {
      mode,
      scope: mode === "scope" ? state.scope : "",
      confirm: input,
    });
    $("format-dialog").close();
    $("policy-dialog").close();
    clearAlbumCaches();
    state.selectedId = null;
    state.currentEntry = null;
    state.activeBookId = 0;
    state.activeAlbumId = 0;
    state.view = "overview";
    state.page = 1;
    await loadMeta();
    await loadScopes();
    await loadBooks();
    await refreshNavCounts();
    updateNavUI();
    await refreshCurrentView();
    notice(
      mode === "all"
        ? `已彻底格式化整个生活宝石匣（清理 ${res.files_removed || 0} 个附件文件，不留备份）`
        : `已清空当前会话数据（删除 ${res.entries_deleted || 0} 条记录、${res.books_deleted || 0} 个本子、${res.files_removed || 0} 个附件）`
    );
  } catch (err) {
    $("format-error").textContent = err.message || "格式化失败";
    $("format-error").hidden = false;
    $("format-confirm-btn").disabled = false;
  }
}

// ------------------------------------------------------------------ //
// 事件绑定
// ------------------------------------------------------------------ //

function bindEvents() {
  for (const btn of $("main-nav").querySelectorAll("button")) {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  }
  for (const btn of $("role-filter").querySelectorAll("button")) {
    btn.addEventListener("click", () => {
      state.ownerRole = btn.dataset.role;
      for (const b of $("role-filter").querySelectorAll("button")) {
        b.setAttribute("aria-pressed", String(b === btn));
      }
      state.page = 1;
      refreshCurrentView();
    });
  }
  $("scope").addEventListener("change", async () => {
    state.scope = $("scope").value;
    state.selectedId = null;
    state.page = 1;
    state.activeAlbumId = 0;
    state.albumPage = 1;
    clearAlbumCaches();
    await loadBooks();
    await refreshNavCounts();
    await refreshCurrentView();
  });
  $("btn-new").addEventListener("click", () => openEntryDialog(null));
  $("btn-new-book-mini").addEventListener("click", openBookDialog);
  $("policy-toggle").addEventListener("click", openPolicyDialog);
  $("btn-refresh").addEventListener("click", refreshCurrentView);
  $("mobile-back").addEventListener("click", () => $("workspace").classList.remove("reading"));

  $("query").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = $("query").value.trim();
      state.page = 1;
      loadList();
    }, 220);
  });
  $("search-form").addEventListener("submit", e => {
    e.preventDefault();
    state.query = $("query").value.trim();
    state.page = 1;
    loadList();
  });

  $("previous").addEventListener("click", () => { if (state.page > 1) { state.page--; state.view === "locked" ? renderLockedView() : loadList(); } });
  $("next").addEventListener("click", () => { state.page++; state.view === "locked" ? renderLockedView() : loadList(); });

  $("calendar-toggle").addEventListener("click", () => {
    $("calendar").hidden = !$("calendar").hidden;
    if (!$("calendar").hidden) loadCalendar();
  });
  $("month").addEventListener("change", loadCalendar);
  $("calendar-prev").addEventListener("click", () => {
    const [y, m] = ($("month").value || new Date().toISOString().slice(0, 7)).split("-").map(Number);
    const d = new Date(y, m - 2, 1);
    $("month").value = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    loadCalendar();
  });
  $("calendar-next").addEventListener("click", () => {
    const [y, m] = ($("month").value || new Date().toISOString().slice(0, 7)).split("-").map(Number);
    const d = new Date(y, m, 1);
    $("month").value = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    loadCalendar();
  });
  $("clear-day").addEventListener("click", () => {
    state.day = "";
    $("clear-day").hidden = true;
    loadList();
    loadCalendar();
  });

  $("f-kind").addEventListener("change", syncEntryFormLayout);
  $("f-subtype").addEventListener("change", () => {
    $("section-ask-extra").hidden = !($("f-kind").value === "task" && $("f-subtype").value === "ask");
  });
  $("f-book").addEventListener("change", () => renderCustomFieldsInputs({}));
  $("entry-form").addEventListener("submit", submitEntryForm);

  $("b-template").addEventListener("change", () => {
    $("wrap-b-fields").hidden = $("b-template").value !== "custom";
  });
  $("book-form").addEventListener("submit", submitBookForm);
  $("policy-form").addEventListener("submit", submitPolicyForm);
  $("btn-format-scope").addEventListener("click", () => openFormatDialog("scope"));
  $("btn-format-all").addEventListener("click", () => openFormatDialog("all"));
  $("format-confirm-input").addEventListener("input", () => {
    const expected = state.formatMode === "all" ? "确认清空全部" : "确认清空";
    $("format-confirm-btn").disabled = $("format-confirm-input").value.trim() !== expected;
  });
  $("format-form").addEventListener("submit", submitFormatForm);

  // 相册事件绑定
  $("album-form").addEventListener("submit", submitAlbumForm);
  $("album-upload-form").addEventListener("submit", submitAlbumUploadForm);
  $("au-files").addEventListener("change", () => {
    const box = $("au-preview");
    box.replaceChildren();
    const files = Array.from($("au-files").files || []);
    box.hidden = !files.length;
    for (const f of files.slice(0, 12)) {
      const wrap = el("div", undefined, "upload-preview-item");
      const img = document.createElement("img");
      const u = URL.createObjectURL(f);
      previewURLs.add(u);
      img.src = u;
      img.alt = f.name;
      wrap.append(img);
      box.append(wrap);
    }
  });
  $("lb-form").addEventListener("submit", submitLightboxForm);
  $("lb-prev").addEventListener("click", () => openLightbox(state.lightboxIndex - 1));
  $("lb-next").addEventListener("click", () => openLightbox(state.lightboxIndex + 1));
  $("lb-download").addEventListener("click", async () => {
    const photo = state.albumPhotos[state.lightboxIndex];
    if (!photo) return;
    try {
      const url = await fetchAlbumFull(photo.id);
      const a = document.createElement("a");
      a.href = url;
      a.download = photo.name || `photo_${photo.id}.png`;
      a.click();
    } catch (err) {
      $("lb-status").textContent = err.message || "下载失败";
    }
  });
  $("lb-delete").addEventListener("click", async () => {
    const photo = state.albumPhotos[state.lightboxIndex];
    if (!photo) return;
    if (await confirmAction("删除照片", `确定永久删除照片「${photo.title || photo.name}」吗？`, "删除")) {
      await api("album_photo_delete", { scope: state.scope, id: photo.id });
      const key = `${state.scope}:${photo.id}`;
      if (albumThumbCache.has(key)) { URL.revokeObjectURL(albumThumbCache.get(key)); albumThumbCache.delete(key); }
      if (albumFullCache.has(key)) { URL.revokeObjectURL(albumFullCache.get(key)); albumFullCache.delete(key); }
      $("lightbox-dialog").close();
      notice("已删除照片");
      await loadScopes();
      await refreshNavCounts();
      await renderAlbumView();
    }
  });
  document.addEventListener("keydown", e => {
    if (!$("lightbox-dialog").open) return;
    const tag = document.activeElement?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (e.key === "ArrowLeft" && state.lightboxIndex > 0) openLightbox(state.lightboxIndex - 1);
    else if (e.key === "ArrowRight" && state.lightboxIndex < state.albumPhotos.length - 1) openLightbox(state.lightboxIndex + 1);
  });

  for (const btn of document.querySelectorAll("[data-close]")) {
    btn.addEventListener("click", () => $(btn.dataset.close).close());
  }
}

async function boot() {
  bindEvents();
  if (!bridge) {
    notice("请在 AstrBot 管理面板中打开「生活宝石匣」页面。", true);
    return;
  }
  try {
    await loadMeta();
    await loadScopes();
    await loadBooks();
    await refreshNavCounts();
    updateNavUI();
    await refreshCurrentView();
  } catch (err) {
    notice(err.message || "初始化失败", true);
  }
}

boot();
