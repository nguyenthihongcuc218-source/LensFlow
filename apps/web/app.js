const $ = (id) => document.getElementById(id);

const DEFAULT_MATERIAL_ROOT = "\\\\192.168.1.7\\00\\素材（裁剪后）";
const MATERIAL_ROOT_DEFAULT_VERSION = "2026-07-03-material-root-v3";
const LEGACY_MATERIAL_ROOTS = new Set([
  "",
  "C:\\",
  "\\\\192.168.1.7\\00\\素材（4.18以后拍摄镜头统一上传）\\新清牙器素材",
  "Z:\\素材（4.18以后拍摄镜头统一上传）\\新清牙器素材",
]);
const savedMaterialRoot = (localStorage.getItem("materialRoot") || "").trim();
const shouldUpgradeMaterialRoot = localStorage.getItem("materialRootDefaultVersion") !== MATERIAL_ROOT_DEFAULT_VERSION;
const initialMaterialRoot = shouldUpgradeMaterialRoot || LEGACY_MATERIAL_ROOTS.has(savedMaterialRoot)
  ? DEFAULT_MATERIAL_ROOT
  : savedMaterialRoot;

const state = {
  page: "materials",
  materialRoot: initialMaterialRoot,
  materials: [],
  materialFolders: [],
  storyboardId: null,
  storyboard: null,
  batchResult: null,
  batchReview: { mode: "", items: [], index: 0, reviewedIds: [] },
  settings: null,
  picker: { mode: "folder", target: null, current: "", parent: "" },
};

const PAGE_INFO = {
  materials: ["素材", "选择一个目录，按人工文件夹结构组织素材"],
  create: ["创作", "把产品要求转成台词、画面意图和匹配规则"],
  storyboard: ["分镜", "逐句确认候选画面，保留人的最终判断"],
  export: ["导出", "组合配音、字幕与画面，生成最终成片"],
};

function formatApiError(detail, fallback = "") {
  if (detail == null || detail === "") return fallback;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      if (typeof item === "string") return item;
      const loc = Array.isArray(item?.loc) ? item.loc.filter((part) => part !== "body").join(".") : "";
      const msg = item?.msg || item?.message || JSON.stringify(item);
      return loc ? `${loc}: ${msg}` : msg;
    }).join("；") || fallback;
  }
  if (typeof detail === "object") return detail.msg || detail.message || JSON.stringify(detail);
  return String(detail);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await response.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
  if (!response.ok) {
    const detail = formatApiError(data.detail, data.message || `请求失败（${response.status}）`);
    if (response.status === 404 && /action-index|continuity-check|export-preflight/.test(path)) {
      throw new Error("后端服务还是旧版本，请关闭 start.ps1 窗口后重新运行 start.ps1 或 restart.ps1");
    }
    throw new Error(detail);
  }
  return data;
}

async function ensureActionContinuityApi() {
  const health = await api("/api/health");
  if (!health.features?.action_index) {
    throw new Error("后端服务还是旧版本，请关闭 start.ps1 窗口后重新运行 start.ps1 或 restart.ps1");
  }
  return health;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
  }[char]));
}

function toast(message, type = "", options = {}) {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast ${type}`.trim();
  el.hidden = false;
  clearTimeout(toast.timer);
  if (!options.persist) {
    toast.timer = setTimeout(() => { el.hidden = true; }, 3200);
  }
}

function setBusy(button, busy, label = "处理中…") {
  if (!button) return;
  if (busy) {
    button.dataset.originalText = button.textContent;
    button.textContent = label;
    button.disabled = true;
  } else {
    button.textContent = button.dataset.originalText || button.textContent;
    button.disabled = false;
  }
}

function navigate(page) {
  if (!PAGE_INFO[page]) return;
  if (page === "export" && isBatchReviewActive()) {
    const reviewed = new Set(state.batchReview.reviewedIds.map(Number));
    if (reviewed.size < state.batchReview.items.length) {
      toast("请先按顺序完成全部文案的人工审核", "error");
      return;
    }
  }
  state.page = page;
  document.querySelectorAll(".page").forEach((el) => { el.hidden = el.dataset.page !== page; el.classList.toggle("active", el.dataset.page === page); });
  document.querySelectorAll(".nav-step[data-page]").forEach((el) => el.classList.toggle("active", el.dataset.page === page));
  $("pageTitle").textContent = PAGE_INFO[page][0];
  $("pageDesc").textContent = PAGE_INFO[page][1];
  history.replaceState(null, "", `#/${page}`);
  if (page === "storyboard") renderStoryboard();
  if (page === "export") updateExportSummary();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function setProjectChip() {
  const product = currentBatchReviewItem()?.title || state.storyboard?.title || $("productName").value.trim();
  const duration = $("duration").value;
  $("projectChip").textContent = state.storyboard ? `${product} · ${duration}秒 · ${state.storyboard.segments?.length || 0}个镜头` : "尚未创建视频";
}

async function loadHealth() {
  try {
    const health = await api("/api/health");
    state.serverHealth = health;
    $("healthDot").classList.add("ok");
    if (!health.features?.action_index) {
      $("healthText").textContent = "旧版后端（需重启）";
      updateServerUpgradeNotice();
    } else {
      $("healthText").textContent = health.port && Number(health.port) !== 8768
        ? `服务已连接 :${health.port}`
        : "服务已连接";
      document.getElementById("serverUpgradeNotice")?.remove();
    }
    return health;
  } catch {
    state.serverHealth = null;
    $("healthDot").classList.remove("ok");
    $("healthText").textContent = "服务未连接";
    return null;
  }
}

function updateServerUpgradeNotice() {
  if (document.getElementById("serverUpgradeNotice")) return;
  const notice = document.createElement("div");
  notice.className = "preflight-item warning";
  notice.id = "serverUpgradeNotice";
  notice.textContent = "当前页面连的是旧版后端（8768）。请关闭旧的 start.ps1 窗口，重新运行 start.ps1；若 8768 仍被占用，会自动改用 8770。然后打开控制台提示的新地址。";
  const card = document.querySelector('[data-page="materials"] .card');
  if (card) card.appendChild(notice);
}

function setStage(stage, status) {
  const ids = { scan: "stageScan", actionIndex: "stageActionIndex" };
  const el = $(ids[stage]);
  if (!el) return;
  el.classList.remove("running", "done");
  if (status) el.classList.add(status);
}

function showProgress(text, percent = 0) {
  $("progressBox").hidden = false;
  $("progressText").textContent = text;
  $("progressPercent").textContent = `${Math.max(0, Math.min(100, Math.round(percent)))}%`;
  $("progressBar").style.width = `${Math.max(0, Math.min(100, percent))}%`;
}

function hideProgress() { $("progressBox").hidden = true; }

function showActionIndexProgress(text, percent = 0, meta = "") {
  $("actionIndexProgress").hidden = false;
  $("actionIndexText").textContent = text;
  $("actionIndexPercent").textContent = `${Math.max(0, Math.min(100, Math.round(percent)))}%`;
  $("actionIndexBar").style.width = `${Math.max(0, Math.min(100, percent))}%`;
  $("actionIndexMeta").textContent = meta || "";
}

function hideActionIndexProgress() {
  $("actionIndexProgress").hidden = true;
}

async function loadActionIndexStatus() {
  try {
    const data = await api("/api/materials/action-index/status");
    $("actionIndexCount").textContent = String(data.indexed || 0);
    return data;
  } catch {
    return { indexed: 0 };
  }
}

async function pollActionIndexTask(taskId) {
  let status = await api(`/api/materials/action-index/status?task_id=${encodeURIComponent(taskId)}`);
  while (status.status === "running") {
    const total = Number(status.total || 0);
    const processed = Number(status.done || 0) + Number(status.failed || 0) + Number(status.skipped || 0);
    const percent = total ? (processed / total) * 100 : 5;
    showActionIndexProgress(
      status.message || "正在建立动作索引……",
      percent,
      status.current_video ? `当前：${status.current_video}` : "",
    );
    await new Promise((resolve) => setTimeout(resolve, 1200));
    status = await api(`/api/materials/action-index/status?task_id=${encodeURIComponent(taskId)}`);
  }
  return status;
}

async function startActionIndex() {
  await ensureActionContinuityApi();
  const root = $("materialRoot").value.trim();
  if (!root) throw new Error("请先选择素材文件夹");
  setStage("actionIndex", "running");
  showActionIndexProgress("正在启动动作索引任务……", 5);
  const result = await api("/api/materials/action-index/start", {
    method: "POST",
    body: JSON.stringify({ root, incremental: true }),
  });
  const finalStatus = await pollActionIndexTask(result.task_id);
  setStage("actionIndex", finalStatus.status === "done" ? "done" : "");
  showActionIndexProgress(
    finalStatus.message || "动作索引完成",
    100,
    `分析 ${finalStatus.done || 0} · 跳过 ${finalStatus.skipped || 0} · 失败 ${finalStatus.failed || 0}`,
  );
  await loadActionIndexStatus();
  if (Number(finalStatus.failed || 0) > 0) {
    toast(`动作索引完成，但有 ${finalStatus.failed} 条失败`, "error");
  } else {
    toast("动作索引已建立");
  }
}

async function showActionIndexFailures() {
  await ensureActionContinuityApi();
  const data = await api("/api/materials/action-index/failures?limit=30");
  const items = data.items || [];
  const box = $("actionIndexFailures");
  if (!items.length) {
    box.hidden = true;
    box.innerHTML = "";
    toast("暂无失败记录");
    return;
  }
  const html = items.map((item) => `<div class="preflight-item error"><b>${escapeHtml(item.path || "")}</b><br>${escapeHtml(item.reason || "")}</div>`).join("");
  box.hidden = false;
  box.innerHTML = `<h4>动作索引失败项</h4>${html}`;
}

function actionStatusLabel(status) {
  if (status === "green") return "动作完整";
  if (status === "yellow") return "需人工预览";
  if (status === "red") return "禁止直接导出";
  return "未分析";
}

function renderActionBadge(segment) {
  const status = segment.action_status || "yellow";
  const confidence = Number(segment.action_confidence || 0);
  const name = segment.action_name || "";
  const reason = segment.action_cut_reason || "";
  return `<div class="action-meta">
    <span class="action-badge ${escapeHtml(status)}">${escapeHtml(actionStatusLabel(status))}</span>
    ${name ? `<span>${escapeHtml(name)}</span>` : ""}
    ${confidence ? `<span>置信度 ${(confidence * 100).toFixed(0)}%</span>` : ""}
    ${reason ? `<span>${escapeHtml(reason)}</span>` : ""}
  </div>`;
}

function showStoryboardProgress(text) {
  $("storyboardProgress").hidden = false;
  $("storyboardProgressText").textContent = text;
}

function hideStoryboardProgress() {
  $("storyboardProgress").hidden = true;
}

async function loadMaterials() {
  const root = $("materialRoot").value.trim();
  const query = new URLSearchParams({ limit: "120" });
  if (root) query.set("root", root);
  try {
    const data = await api(`/api/materials?${query}`);
    state.materials = data.materials || [];
    const totalCount = Number(data.total_count ?? state.materials.length);
    const folderCount = Number(data.folder_count ?? new Set(state.materials.map((m) => m.folder).filter(Boolean)).size);
    const seconds = Number(data.total_duration ?? state.materials.reduce((sum, m) => sum + Number(m.duration || 0), 0));
    $("materialCount").textContent = totalCount;
    $("folderCount").textContent = folderCount;
    $("materialDuration").textContent = seconds >= 3600 ? `${(seconds / 3600).toFixed(1)}h` : `${Math.round(seconds / 60)}m`;
    renderMaterials();
    await loadActionIndexStatus();
  } catch (error) {
    toast(error.message, "error");
  }
}

function renderMaterials() {
  const grid = $("materialGrid");
  if (!state.materials.length) {
    grid.innerHTML = '<div class="empty">当前文件夹还没有素材记录</div>';
    return;
  }
  grid.innerHTML = state.materials.slice(0, 48).map((m, index) => {
    const desc = m.vision_desc || (m.tags || []).join("、") || m.folder || "未分类素材";
    const folder = m.folder || "未分类";
    return `<article class="material-item">
      <div class="material-poster tone-${index % 5}"><span>${String(index + 1).padStart(2, "0")}</span><i>▶</i></div>
      <div class="material-content"><span class="folder-chip">${escapeHtml(folder)}</span><b title="${escapeHtml(m.filename)}">${escapeHtml(m.filename)}</b>
      <p>${escapeHtml(desc)}</p>
      <div class="material-meta"><span>${Number(m.duration || 0).toFixed(1)} 秒</span><span>${m.width || 0} × ${m.height || 0}</span></div></div>
    </article>`;
  }).join("");
}

async function scanMaterials() {
  const root = $("materialRoot").value.trim();
  if (!root) throw new Error("请先选择素材文件夹");
  setStage("scan", "running");
  showProgress("正在扫描素材文件……", 10);
  try {
    const result = await api("/api/materials/scan", { method: "POST", body: JSON.stringify({ root }) });
    setStage("scan", "done");
    showProgress(`扫描完成：发现 ${result.found || 0} 个素材`, 100);
    await loadMaterials();
    return result;
  } catch (error) {
    setStage("scan", "");
    showProgress(`扫描失败：${error.message}`, 0);
    throw error;
  }
}

async function runButton(button, label, action) {
  setBusy(button, true, label);
  try { await action(); } catch (error) { toast(error.message, "error"); } finally { setBusy(button, false); }
}

async function generateDraft() {
  const result = await api("/api/script/generate", {
    method: "POST",
    body: JSON.stringify({
      product_name: $("productName").value.trim() || "产品",
      structure_template: $("structure").value,
      platform: $("platform").value,
      duration_seconds: Number($("duration").value),
      source_text: $("scriptText").value.trim(),
    }),
  });
  $("scriptText").value = result.script || "";
  toast("台词已生成");
}

async function persistDirectorSetting() {
  const current = state.settings || {};
  const enabled = Boolean($("enableDirectorAnalysis")?.checked);
  state.settings = await api("/api/settings/model", {
    method: "POST",
    body: JSON.stringify({
      text: { ...(current.text || {}), enable_director_analysis: enabled },
    }),
  });
  return enabled;
}

async function generateAndMatch() {
  const script = $("scriptText").value.trim();
  if (!script) throw new Error("请先输入或生成台词");
  const root = $("materialRoot").value.trim();
  if (!root) throw new Error("请先选择素材文件夹");
  clearBatchReview();
  const directorEnabled = await persistDirectorSetting();
  showCreateProgress(directorEnabled ? "正在做整段编导分析并拆分台词……" : "正在拆分台词并生成画面需求……");
  const sb = await api("/api/storyboards/generate", {
    method: "POST",
    body: JSON.stringify({
      title: $("productName").value.trim() || "产品",
      duration_seconds: Number($("duration").value),
      script_text: script,
      structure_template: $("structure").value,
      platform: $("platform").value,
      material_root: root,
      use_model: true,
    }),
  });
  state.storyboardId = sb.storyboard_id;
  showCreateProgress("正在粗筛素材并进行 AI 精排……");
  const matched = await api("/api/storyboards/match", {
    method: "POST",
    body: JSON.stringify({ storyboard_id: state.storyboardId, material_root: root }),
  });
  state.storyboard = matched.storyboard;
  await loadStoryboardFolders();
  $("createProgress").hidden = true;
  setProjectChip();
  renderStoryboard();
  navigate("storyboard");
  toast("分镜与画面匹配完成");
}

function getBatchMode() {
  const checked = document.querySelector('input[name="batchMode"]:checked');
  return checked?.value === "scripts" ? "scripts" : "variants";
}

const BATCH_SCRIPT_MIN = 1;
const BATCH_SCRIPT_MAX = 20;
const BATCH_REVIEW_STORAGE_KEY = "batchReviewQueue";

function isBatchReviewActive() {
  return state.batchReview.mode === "scripts" && state.batchReview.items.length > 0;
}

function currentBatchReviewItem() {
  if (!isBatchReviewActive()) return null;
  return state.batchReview.items[state.batchReview.index] || null;
}

function persistBatchReviewState() {
  if (!isBatchReviewActive()) {
    localStorage.removeItem(BATCH_REVIEW_STORAGE_KEY);
    return;
  }
  localStorage.setItem(BATCH_REVIEW_STORAGE_KEY, JSON.stringify(state.batchReview));
}

function restoreBatchReviewState() {
  try {
    const saved = JSON.parse(localStorage.getItem(BATCH_REVIEW_STORAGE_KEY) || "null");
    if (!saved || saved.mode !== "scripts" || !Array.isArray(saved.items) || !saved.items.length) return;
    const items = saved.items
      .map((item) => ({ ...item, storyboard_id: Number(item.storyboard_id) }))
      .filter((item) => Number.isInteger(item.storyboard_id) && item.storyboard_id > 0);
    if (!items.length) return;
    const reviewedIds = [...new Set((saved.reviewedIds || []).map(Number).filter(Boolean))];
    const firstPendingIndex = items.findIndex((item) => !reviewedIds.includes(Number(item.storyboard_id)));
    state.batchReview = {
      mode: "scripts",
      items,
      index: firstPendingIndex >= 0
        ? firstPendingIndex
        : Math.max(0, Math.min(items.length - 1, Number(saved.index) || 0)),
      reviewedIds,
    };
    state.batchResult = { mode: "scripts", count: items.length, results: items };
  } catch {
    localStorage.removeItem(BATCH_REVIEW_STORAGE_KEY);
  }
}

function beginBatchReview(items) {
  state.batchReview = {
    mode: "scripts",
    items: items.map((item) => ({ ...item, storyboard_id: Number(item.storyboard_id) })),
    index: 0,
    reviewedIds: [],
  };
  persistBatchReviewState();
}

function clearBatchReview() {
  state.batchReview = { mode: "", items: [], index: 0, reviewedIds: [] };
  state.batchResult = null;
  localStorage.removeItem(BATCH_REVIEW_STORAGE_KEY);
  renderBatchReviewBar();
}

async function recoverBatchReview(storyboardId, storyboardData) {
  if (isBatchReviewActive() || storyboardData?.batch_group?.mode !== "scripts") return;
  try {
    const batch = await api(`/api/storyboards/${storyboardId}/batch-review`);
    if (!batch.active || !batch.results?.length) return;
    beginBatchReview(batch.results);
    const index = state.batchReview.items.findIndex((item) => Number(item.storyboard_id) === Number(storyboardId));
    state.batchReview.index = index >= 0 ? index : 0;
    state.batchResult = { mode: "scripts", count: batch.results.length, results: batch.results };
    persistBatchReviewState();
  } catch { /* 老分镜没有批次信息时按单视频处理 */ }
}

function updateBatchPanels() {
  const mode = getBatchMode();
  $("batchVariantsPanel").hidden = mode !== "variants";
  $("batchScriptsPanel").hidden = mode !== "scripts";
  if (mode === "scripts") ensureBatchScriptBoxes(2);
}

function ensureBatchScriptBoxes(count = 2) {
  const list = $("batchScriptsList");
  if (!list || list.children.length) return;
  for (let i = 0; i < count; i += 1) addBatchScriptBox();
}

function renumberBatchScriptBoxes() {
  const list = $("batchScriptsList");
  if (!list) return;
  list.querySelectorAll(".batch-script-item").forEach((item, index) => {
    const label = item.querySelector(".batch-script-label");
    if (label) label.textContent = `文案 ${index + 1}`;
    item.dataset.index = String(index);
  });
}

function addBatchScriptBox() {
  const list = $("batchScriptsList");
  if (!list) return;
  if (list.children.length >= BATCH_SCRIPT_MAX) {
    toast(`最多 ${BATCH_SCRIPT_MAX} 条文案`, "error");
    return;
  }
  const index = list.children.length + 1;
  const item = document.createElement("article");
  item.className = "batch-script-item";
  item.innerHTML = `
    <div class="batch-script-item-head">
      <label class="batch-script-label">文案 ${index}</label>
      <button class="button ghost small remove-batch-script" type="button">删除</button>
    </div>
    <input class="batch-script-title" placeholder="标题（可选）" />
    <textarea class="batch-script-body" placeholder="输入这条视频口播文案……"></textarea>
  `;
  item.querySelector(".remove-batch-script").addEventListener("click", () => removeBatchScriptBox(item));
  list.appendChild(item);
  renumberBatchScriptBoxes();
}

function removeBatchScriptBox(item) {
  const list = $("batchScriptsList");
  if (!list || list.children.length <= BATCH_SCRIPT_MIN) {
    toast("至少保留一条文案", "error");
    return;
  }
  item.remove();
  renumberBatchScriptBoxes();
}

function collectBatchScripts() {
  const product = $("productName").value.trim() || "批量视频";
  const list = $("batchScriptsList");
  if (!list) return [];
  return [...list.querySelectorAll(".batch-script-item")]
    .map((item, index) => {
      const script_text = item.querySelector(".batch-script-body")?.value.trim() || "";
      const customTitle = item.querySelector(".batch-script-title")?.value.trim() || "";
      return {
        title: customTitle || `${product} ${index + 1}`,
        script_text,
      };
    })
    .filter((entry) => entry.script_text);
}

function renderBatchReviewBar() {
  const bar = $("batchReviewBar");
  const exportButton = $("storyboardExportBtn");
  if (!bar || !exportButton) return;
  if (!isBatchReviewActive()) {
    bar.hidden = true;
    exportButton.disabled = false;
    exportButton.textContent = "下一步：导出视频";
    exportButton.title = "";
    return;
  }
  const item = currentBatchReviewItem();
  const reviewed = new Set(state.batchReview.reviewedIds.map(Number));
  const total = state.batchReview.items.length;
  const completed = reviewed.size >= total;
  bar.hidden = false;
  $("batchReviewTitle").textContent = item?.title || item?.batch_label || `文案 ${state.batchReview.index + 1}`;
  $("batchReviewProgress").textContent = `第 ${state.batchReview.index + 1}/${total} 条 · 已审核 ${reviewed.size}/${total}`;
  $("batchReviewPrevBtn").disabled = state.batchReview.index <= 0;
  const nextButton = $("batchReviewNextBtn");
  if (completed) {
    nextButton.textContent = "全部审核完成";
    nextButton.disabled = true;
  } else if (state.batchReview.index >= total - 1) {
    nextButton.textContent = "保存并完成审核";
    nextButton.disabled = false;
  } else {
    nextButton.textContent = "保存并审核下一条";
    nextButton.disabled = false;
  }
  exportButton.disabled = false;
  exportButton.textContent = completed
    ? "下一步：批量导出"
    : state.batchReview.index >= total - 1
      ? "保存并完成审核"
      : "保存并审核下一条";
  exportButton.title = completed ? "" : "保存当前审核结果后继续下一条";
}

async function switchBatchReview(targetIndex, markCurrentReviewed = false) {
  if (!isBatchReviewActive()) return;
  const total = state.batchReview.items.length;
  const nextIndex = Math.max(0, Math.min(total - 1, Number(targetIndex) || 0));
  if (state.storyboardId && state.storyboard) await persistStoryboard(true);
  if (markCurrentReviewed) {
    state.batchReview.reviewedIds = [...new Set([
      ...state.batchReview.reviewedIds.map(Number),
      Number(state.storyboardId),
    ].filter(Boolean))];
  }
  state.batchReview.index = nextIndex;
  persistBatchReviewState();
  await openBatchStoryboard(state.batchReview.items[nextIndex].storyboard_id, { updateQueueIndex: false });
  if (state.batchResult) renderBatchResults(state.batchResult);
}

async function reviewNextBatchStoryboard() {
  if (!isBatchReviewActive()) return;
  const isLast = state.batchReview.index >= state.batchReview.items.length - 1;
  await switchBatchReview(isLast ? state.batchReview.index : state.batchReview.index + 1, true);
  if (isLast) {
    renderBatchReviewBar();
    toast("全部文案已逐条审核完成，正在进入批量导出");
    navigate("export");
  } else {
    toast(`当前文案已保存，正在审核第 ${state.batchReview.index + 1} 条`);
  }
}

async function handleStoryboardNext() {
  if (!isBatchReviewActive()) {
    navigate("export");
    return;
  }
  const reviewed = new Set(state.batchReview.reviewedIds.map(Number));
  if (reviewed.size >= state.batchReview.items.length) {
    navigate("export");
    return;
  }
  await reviewNextBatchStoryboard();
}

function renderBatchResults(result) {
  const list = $("batchResultsList");
  const items = result.results || [];
  const reviewed = new Set(state.batchReview.reviewedIds.map(Number));
  const nextPendingIndex = items.findIndex((item) => !reviewed.has(Number(item.storyboard_id)));
  const sequential = result.mode === "scripts";
  $("batchResultsMeta").textContent = `共 ${items.length} 个方案`;
  list.innerHTML = items.map((item, index) => {
    const isReviewed = reviewed.has(Number(item.storyboard_id));
    const canOpen = !sequential || isReviewed || index === Math.max(0, nextPendingIndex);
    const buttonText = !sequential ? "打开分镜" : isReviewed ? "重新查看" : canOpen ? "开始审核" : "等待前一条";
    return `
    <div class="batch-result-item">
      <div>
        <b>${escapeHtml(item.title || `分镜 ${item.storyboard_id}`)}</b>
        <small>${escapeHtml(item.batch_label || "")} · ${item.matched || 0}/${item.segments || 0} 镜头已匹配${isReviewed ? " · 已审核" : ""}</small>
      </div>
      <button class="button secondary small open-batch-result" data-id="${item.storyboard_id}" type="button" ${canOpen ? "" : "disabled"}>${buttonText}</button>
    </div>
  `; }).join("");
  list.querySelectorAll(".open-batch-result").forEach((button) => {
    button.addEventListener("click", () => runButton(button, "打开中…", async () => {
      const targetId = Number(button.dataset.id);
      if (isBatchReviewActive() && state.storyboardId && Number(state.storyboardId) !== targetId && state.storyboard) {
        await persistStoryboard(true);
      }
      await openBatchStoryboard(targetId);
    }));
  });
  $("batchResults").hidden = !items.length;
}

async function openBatchStoryboard(storyboardId, options = {}) {
  const data = await api(`/api/storyboards/${storyboardId}`);
  state.storyboardId = storyboardId;
  state.storyboard = data.data;
  await recoverBatchReview(storyboardId, state.storyboard);
  if (isBatchReviewActive() && options.updateQueueIndex !== false) {
    const queueIndex = state.batchReview.items.findIndex((item) => Number(item.storyboard_id) === Number(storyboardId));
    if (queueIndex >= 0) {
      state.batchReview.index = queueIndex;
      persistBatchReviewState();
    }
  }
  await loadStoryboardFolders();
  setProjectChip();
  renderStoryboard();
  if (options.navigateToStoryboard !== false) navigate("storyboard");
}

async function runBatchMatch() {
  const root = $("materialRoot").value.trim();
  if (!root) throw new Error("请先选择素材文件夹");
  await persistDirectorSetting();
  const mode = getBatchMode();
  const payload = {
    mode,
    title: $("productName").value.trim() || "产品",
    duration_seconds: Number($("duration").value),
    structure_template: $("structure").value,
    platform: $("platform").value,
    material_root: root,
    use_model: true,
  };
  if (mode === "variants") {
    const script = $("scriptText").value.trim();
    if (!script) throw new Error("请先在上方输入口播文案");
    payload.script_text = script;
    payload.variant_count = Math.max(2, Math.min(10, Number($("variantCount").value) || 3));
    showCreateProgress(`正在生成 ${payload.variant_count} 个随机匹配版本……`);
  } else {
    const scripts = collectBatchScripts();
    if (!scripts.length) throw new Error("请至少在一条文案框中输入内容");
    payload.scripts = scripts;
    showCreateProgress(`正在批量处理 ${scripts.length} 条文案……`);
  }
  const result = await api("/api/batch/match", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  $("createProgress").hidden = true;
  state.batchResult = result;
  if (mode === "scripts") beginBatchReview(result.results || []);
  else clearBatchReview();
  renderBatchResults(result);
  if (result.results?.length) {
    await openBatchStoryboard(result.results[0].storyboard_id);
  }
  toast(mode === "variants"
    ? `已生成 ${result.count} 个随机版本`
    : `已完成 ${result.count} 条文案的匹配`);
}

function showCreateProgress(text) {
  $("createProgress").hidden = false;
  $("createProgressText").textContent = text;
}

async function autoCreate() {
  const root = $("materialRoot").value.trim();
  if (!root) throw new Error("请先在素材准备中选择文件夹");
  clearBatchReview();
  let instruction = $("instruction").value.trim();
  if (!instruction) instruction = `制作一个${$("duration").value}秒的${$("productName").value.trim() || "产品"}${$("structure").value}视频`;
  showCreateProgress("正在理解需求并生成台词……");
  const result = await api("/api/chat/create", {
    method: "POST",
    body: JSON.stringify({ instruction, reference_video: $("referenceVideo").value.trim(), share_root: root }),
  });
  state.storyboardId = result.storyboard_id;
  state.storyboard = result.storyboard;
  await loadStoryboardFolders();
  if (result.script) $("scriptText").value = result.script;
  if (result.product_name) $("productName").value = result.product_name;
  $("createProgress").hidden = true;
  setProjectChip();
  renderStoryboard();
  navigate("storyboard");
  toast("视频方案已生成");
}

function candidateLabel(candidate) {
  const score = Number(candidate.score || 0).toFixed(1);
  return `${candidate.folder || "未分类"} · ${Number(candidate.duration || 0).toFixed(1)}秒 · ${candidate.filename} · ${score}分`;
}

async function loadStoryboardFolders() {
  if (!state.storyboardId) {
    state.materialFolders = [];
    return;
  }
  try {
    const data = await api(`/api/storyboards/${state.storyboardId}/folders`);
    state.materialFolders = data.folders || [];
  } catch {
    state.materialFolders = [];
  }
}

function renderStoryboard() {
  renderBatchReviewBar();
  const list = $("storyboardList");
  const segments = state.storyboard?.segments || [];
  if (!segments.length) {
    list.innerHTML = '<div class="empty large">还没有分镜，请先完成“创作匹配”</div>';
    $("storyboardMeta").textContent = "生成分镜后，每句会给出最合适的候选画面和理由。";
    return;
  }
  const director = state.storyboard.director_analysis;
  const directorNote = director?.summary
    ? ` · 编导：${director.summary}`
    : (director?.enabled ? ` · 整段编导分析 ${director.segment_count || segments.length} 句` : "");
  $("storyboardMeta").textContent = `${state.storyboard.title || "视频"} · ${state.storyboard.duration || 0}秒 · ${segments.length}个镜头${directorNote}`;
  list.innerHTML = segments.map((segment, index) => {
    const candidates = segment.candidates || [];
    const selected = candidates.find((c) => Number(c.id) === Number(segment.selected_material_id)) || candidates[0];
    const req = segment.requirements || {};
    const tags = [...(req.required_tags || []), ...(req.preferred_tags || [])].slice(0, 6);
    const moduleLabel = segment.module_id ? `${segment.module_id} · ${segment.module_name || ""}` : "";
    const directorFolders = (segment.preferred_folders || []).slice(0, 2).join("、");
    const directorHint = directorFolders ? `<span class="director-folder">${escapeHtml(directorFolders)}</span>` : "";
    const options = candidates.map((c) => `<option value="${c.id}" ${Number(c.id) === Number(segment.selected_material_id) ? "selected" : ""}>${escapeHtml(candidateLabel(c))}</option>`).join("");
    const visualIds = [...new Set([Number(selected?.id || 0), ...(segment.visual_material_ids || []).map(Number)].filter(Boolean))];
    const preview = visualIds.length ? `<div class="multi-preview-grid ${visualIds.length > 1 ? "multiple" : ""}">${visualIds.map((id, part) => `<div class="visual-part"><span>画面 ${part + 1}</span><video class="candidate-preview" src="/api/materials/${id}/video" controls muted playsinline preload="metadata"></video></div>`).join("")}</div>` : '<div class="preview-empty">暂无可预览素材</div>';
    const folderOptions = state.materialFolders.map((item) => `<option value="${escapeHtml(item.folder)}" ${item.folder === segment.selected_folder ? "selected" : ""}>${escapeHtml(item.folder)}（${Number(item.video_count || 0)}条）</option>`).join("");
    const clipStart = Number(segment.clip_start || 0);
    const clipEnd = segment.clip_end != null ? Number(segment.clip_end) : Number(selected?.duration || 0);
    const minimumDuration = Number(segment.required_material_duration || segment.duration || 0);
    const canMerge = index < segments.length - 1;
    const canSplit = String(segment.line || "").replace(/\s/g, "").length >= 4;
    return `<article class="shot-card" data-index="${index}">
      <div class="shot-time">镜头 ${index + 1}${moduleLabel ? `<b>${escapeHtml(moduleLabel)}</b>` : ""}<span>${Number(segment.start || 0).toFixed(1)}–${Number(segment.end || 0).toFixed(1)}秒</span>
        <div class="shot-structure-row">
          <button class="button ghost small merge-next" data-index="${index}" type="button" ${canMerge ? "" : "disabled"}>与下合并</button>
          <button class="button ghost small split-shot" data-index="${index}" type="button" ${canSplit ? "" : "disabled"}>拆分</button>
        </div>
        <small class="shot-structure-hint">拆分前把光标放在台词中间</small>
      </div>
      <div class="shot-copy"><textarea class="line-editor" data-index="${index}">${escapeHtml(segment.line || "")}</textarea><div class="requirements">${tags.map((tag) => `<span>${escapeHtml(tag)}</span>`).join("")}${directorHint}</div></div>
      <div class="candidate-box">${preview}
        <select class="candidate-select" data-index="${index}">${options || '<option>暂无候选</option>'}</select>
        <div class="shot-rematch-row"><button class="button ghost small rematch-one" data-index="${index}" type="button">单独重新匹配</button><select class="folder-select" data-index="${index}"><option value="">手动选择素材文件夹</option>${folderOptions}</select><button class="button secondary small apply-folder" data-index="${index}" type="button">使用此文件夹</button></div>
        <div class="multi-visual-row"><button class="button ghost small add-visual" data-index="${index}" type="button">增加画面</button><button class="button ghost small remove-visual" data-index="${index}" type="button">减少画面</button><small>当前 ${visualIds.length || 1} 个画面；按整数帧分配，不插转场帧、不定格</small></div>
        <div class="trim-row"><label>开始秒<input class="clip-start" type="number" min="0" step="0.1" value="${clipStart.toFixed(1)}" /></label><label>结束秒<input class="clip-end" type="number" min="0.1" step="0.1" max="${Number(selected?.duration || 0).toFixed(1)}" value="${clipEnd.toFixed(1)}" /></label><button class="button ghost small apply-trim" data-index="${index}" type="button">应用时间段</button><button class="button ghost small reanalyze-action" data-index="${index}" type="button">重新分析动作</button><small>素材共 ${Number(selected?.duration || 0).toFixed(1)} 秒，所选范围需至少 ${minimumDuration.toFixed(1)} 秒</small></div>
        ${renderActionBadge(segment)}
        <div class="candidate-reason"><span class="candidate-score">${selected ? `${escapeHtml(selected.folder || segment.folder_route || "已匹配")} · ${Number(selected.score || 0).toFixed(1)}分` : "未匹配"}</span>${selected?.reason ? ` · ${escapeHtml(selected.reason)}` : ""}${segment.user_trimmed ? ` · 已使用 ${clipStart.toFixed(1)}–${clipEnd.toFixed(1)} 秒` : ""}</div></div>
    </article>`;
  }).join("");

  list.querySelectorAll(".line-editor").forEach((el) => el.addEventListener("input", () => {
    state.storyboard.segments[Number(el.dataset.index)].line = el.value;
  }));
  list.querySelectorAll(".candidate-select").forEach((el) => el.addEventListener("change", () => changeCandidate(Number(el.dataset.index), Number(el.value))));
  list.querySelectorAll(".rematch-one").forEach((el) => el.addEventListener("click", () => runButton(el, "匹配中…", () => rematchSegment(Number(el.dataset.index)))));
  list.querySelectorAll(".apply-folder").forEach((el) => el.addEventListener("click", () => {
    const index = Number(el.dataset.index);
    const folder = list.querySelector(`.folder-select[data-index="${index}"]`)?.value || "";
    runButton(el, "筛选中…", () => rematchSegment(index, folder));
  }));
  list.querySelectorAll(".apply-trim").forEach((el) => el.addEventListener("click", () => runButton(el, "保存中…", () => applySegmentTrim(Number(el.dataset.index)))));
  list.querySelectorAll(".reanalyze-action").forEach((el) => el.addEventListener("click", () => runButton(el, "分析中…", () => reanalyzeSegmentAction(Number(el.dataset.index)))));
  list.querySelectorAll(".add-visual").forEach((el) => el.addEventListener("click", () => runButton(el, "添加中…", () => adjustVisualCount(Number(el.dataset.index), 1))));
  list.querySelectorAll(".remove-visual").forEach((el) => el.addEventListener("click", () => runButton(el, "移除中…", () => adjustVisualCount(Number(el.dataset.index), -1))));
  list.querySelectorAll(".merge-next").forEach((el) => el.addEventListener("click", async () => {
    setBusy(el, true, "合并中…");
    try {
      await mergeSegment(Number(el.dataset.index), el);
    } catch (error) {
      toast(error.message, "error");
    } finally {
      setBusy(el, false);
    }
  }));
  list.querySelectorAll(".split-shot").forEach((el) => el.addEventListener("click", () => runButton(el, "拆分中…", () => splitSegment(Number(el.dataset.index)))));
}

function syncStoryboardLines() {
  const segments = state.storyboard?.segments || [];
  const editors = document.querySelectorAll(".line-editor");
  // 镜头数量刚变化时，旧 DOM 还没刷新，此时同步会把合并结果覆盖掉。
  if (editors.length !== segments.length) return;
  editors.forEach((el) => {
    const index = Number(el.dataset.index);
    if (index >= 0 && index < segments.length) {
      segments[index].line = el.value;
    }
  });
}

function requireStoryboardId() {
  const storyboardId = Number(state.storyboardId);
  if (!Number.isInteger(storyboardId) || storyboardId <= 0) {
    throw new Error("分镜 ID 无效，请重新生成分镜");
  }
  return storyboardId;
}

const MATCHING_KEYS_TO_CLEAR = [
  "candidates", "selected_material_id", "selected_folder", "clip_start", "clip_end",
  "user_trimmed", "visual_material_ids", "match_warning", "folder_route", "folder_alternates",
  "folder_confidence", "folder_reason", "required_material_duration", "requirements",
];

function contentLength(text) {
  return String(text || "").replace(/[\s，,。！？!?；;:：、]/g, "").length;
}

function captionParts(segment) {
  const parts = segment?.caption_parts;
  if (Array.isArray(parts) && parts.length) {
    return parts.map((item) => ({ line: String(item?.line || "") }));
  }
  const line = String(segment?.line || "");
  return line ? [{ line }] : [];
}

function stripMatchingState(segment) {
  const copy = { ...segment };
  MATCHING_KEYS_TO_CLEAR.forEach((key) => delete copy[key]);
  return copy;
}

function renumberSegments(segments) {
  segments.forEach((segment, index) => {
    segment.id = index + 1;
  });
}

function pickSplitIndex(line, splitIndex) {
  const text = String(line || "");
  if (!text) throw new Error("台词为空，无法拆分");
  if (Number.isInteger(splitIndex) && splitIndex > 0 && splitIndex < text.length) {
    return splitIndex;
  }
  const midpoint = Math.floor(text.length / 2);
  for (let offset = 0; offset < text.length; offset += 1) {
    for (const position of [midpoint + offset, midpoint - offset]) {
      if (position > 0 && position < text.length && "，,；;、 ".includes(text[position - 1])) {
        return position;
      }
    }
  }
  return Math.max(1, midpoint);
}

function mergeSegmentsLocally(index) {
  const segments = state.storyboard?.segments || [];
  const first = segments[index];
  const second = segments[index + 1];
  if (!first || !second) throw new Error("镜头不存在");
  if (index >= segments.length - 1) throw new Error("已经是最后一个镜头");

  const start = Number(first.start || 0);
  const end = Number(second.end ?? first.end ?? start);
  const merged = stripMatchingState(first);
  merged.line = String(first.line || "") + String(second.line || "");
  merged.start = Math.round(start * 100) / 100;
  merged.end = Math.round(end * 100) / 100;
  merged.duration = Math.round((merged.end - merged.start) * 100) / 100;
  merged.caption_parts = [...captionParts(first), ...captionParts(second)];
  merged.original_segment_ids = [
    ...(first.original_segment_ids || [Number(first.id) || index + 1]),
    Number(second.id) || index + 2,
  ];
  merged.structure_edited = true;

  segments.splice(index, 2, merged);
  renumberSegments(segments);
  state.storyboard.segments = segments;
  state.storyboard.duration = Math.round(Number(segments[segments.length - 1]?.end || state.storyboard.duration || 0));
}

function splitSegmentLocally(index, splitIndex) {
  const segments = state.storyboard?.segments || [];
  const segment = segments[index];
  if (!segment) throw new Error("镜头不存在");

  const line = String(segment.line || "").trim();
  if (contentLength(line) < 4) throw new Error("台词太短，无法拆分");

  const start = Number(segment.start || 0);
  const end = Number(segment.end ?? start);
  const duration = Math.max(0, end - start);
  if (duration < 0.8) throw new Error("镜头时长太短，无法拆分");

  const cutAt = pickSplitIndex(line, splitIndex);
  const head = line.slice(0, cutAt).trim();
  const tail = line.slice(cutAt).trim();
  if (contentLength(head) < 2 || contentLength(tail) < 2) {
    throw new Error("拆分点过靠边，请把光标放在台词中间后再拆分");
  }

  const weightHead = Math.max(1, contentLength(head));
  const weightTail = Math.max(1, contentLength(tail));
  const splitTime = start + duration * weightHead / (weightHead + weightTail);

  const first = stripMatchingState(segment);
  first.line = head;
  first.start = Math.round(start * 100) / 100;
  first.end = Math.round(splitTime * 100) / 100;
  first.duration = Math.round((first.end - first.start) * 100) / 100;
  first.caption_parts = [{ line: head }];
  first.structure_edited = true;

  const second = stripMatchingState(segment);
  second.line = tail;
  second.start = Math.round(splitTime * 100) / 100;
  second.end = Math.round(end * 100) / 100;
  second.duration = Math.round((second.end - second.start) * 100) / 100;
  second.caption_parts = [{ line: tail }];
  second.structure_edited = true;
  delete second.original_segment_ids;

  segments.splice(index, 1, first, second);
  renumberSegments(segments);
  state.storyboard.segments = segments;
  state.storyboard.duration = Math.round(Number(segments[segments.length - 1]?.end || state.storyboard.duration || 0));
}

async function persistStoryboard(syncFromDom = true) {
  if (syncFromDom) syncStoryboardLines();
  const storyboardId = requireStoryboardId();
  await api(`/api/storyboards/${storyboardId}`, {
    method: "POST",
    body: JSON.stringify({ storyboard: state.storyboard }),
  });
}

async function persistStoryboardLines() {
  await persistStoryboard(true);
}

async function mergeSegment(index, button = null) {
  if (!state.storyboardId) throw new Error("请先生成分镜");
  syncStoryboardLines();
  mergeSegmentsLocally(index);
  renderStoryboard();
  setProjectChip();
  await persistStoryboard(false);
  if (button) setBusy(button, true, "匹配中…");
  showStoryboardProgress("正在根据合并台词重新匹配画面…");
  toast("台词已合并，正在重新匹配画面…", "", { persist: true });
  try {
    await rematchSegment(index, "", { silent: true });
    toast("已与下一镜合并，并自动匹配画面");
  } catch (error) {
    toast(`合并成功，但自动匹配失败：${error.message}`, "error");
  } finally {
    hideStoryboardProgress();
  }
}

async function splitSegment(index) {
  if (!state.storyboardId) throw new Error("请先生成分镜");
  syncStoryboardLines();
  const segment = state.storyboard.segments[index];
  if (!segment) throw new Error("镜头不存在");
  const editor = document.querySelector(`.line-editor[data-index="${index}"]`);
  const line = String(editor?.value || segment.line || "");
  let splitIndex = null;
  const cursor = Number(editor?.selectionStart);
  if (Number.isFinite(cursor) && cursor > 0 && cursor < line.length) {
    splitIndex = cursor;
  }
  splitSegmentLocally(index, splitIndex);
  renderStoryboard();
  setProjectChip();
  await persistStoryboard(false);
  showStoryboardProgress("正在为拆分后的两个镜头重新匹配画面…");
  toast("台词已拆分，正在自动重新匹配两个画面…", "", { persist: true });
  try {
    await rematchSegment(index, "", { silent: true });
    await rematchSegment(index + 1, "", { silent: true });
    toast(splitIndex ? "已按光标拆分，并自动匹配两个画面" : "已拆分，并自动匹配两个画面");
  } catch (error) {
    toast(`拆分成功，但自动匹配失败：${error.message}`, "error");
  } finally {
    hideStoryboardProgress();
  }
}

async function changeCandidate(index, acceptedId) {
  const segment = state.storyboard.segments[index];
  const previousId = Number(segment.selected_material_id) || null;
  segment.selected_material_id = acceptedId;
  const accepted = (segment.candidates || []).find((candidate) => Number(candidate.id) === acceptedId);
  segment.selected_folder = accepted?.folder || segment.selected_folder || "";
  segment.clip_start = 0;
  delete segment.clip_end;
  delete segment.user_trimmed;
  delete segment.visual_material_ids;
  renderStoryboard();
  if (!acceptedId || acceptedId === previousId) return;
  try {
    await api("/api/matching/feedback", {
      method: "POST",
      body: JSON.stringify({
        storyboard_id: state.storyboardId,
        segment_id: segment.id,
        script_line: segment.line || "",
        accepted_material_id: acceptedId,
        rejected_material_ids: previousId ? [previousId] : [],
        reason: "人工在候选中改选",
      }),
    });
    await api(`/api/storyboards/${state.storyboardId}`, { method: "POST", body: JSON.stringify({ storyboard: state.storyboard }) });
    toast("已记录你的选择");
  } catch { /* 反馈失败不影响当前选择 */ }
}

async function adjustVisualCount(index, delta) {
  if (!state.storyboardId) throw new Error("请先生成分镜");
  const segment = state.storyboard.segments[index];
  const primaryId = Number(segment.selected_material_id || 0);
  const ids = [...new Set([primaryId, ...(segment.visual_material_ids || []).map(Number)].filter(Boolean))];
  if (delta > 0) {
    const maxByDuration = Math.max(1, Math.floor(Number(segment.duration || 0) / 1.0));
    if (ids.length >= Math.min(3, maxByDuration)) throw new Error("当前台词太短，继续加画面会产生闪帧");
    const next = (segment.candidates || []).find((candidate) => !ids.includes(Number(candidate.id)));
    if (!next) throw new Error("没有更多不重复候选素材");
    ids.push(Number(next.id));
  } else {
    if (ids.length <= 1) throw new Error("当前已经只有一个画面");
    ids.pop();
  }
  segment.visual_material_ids = ids;
  await api(`/api/storyboards/${state.storyboardId}`, {
    method: "POST",
    body: JSON.stringify({ storyboard: state.storyboard }),
  });
  renderStoryboard();
  toast(`这句台词现在使用 ${ids.length} 个画面`);
}

async function rematchSegment(index, folder = "", options = {}) {
  if (!state.storyboardId) throw new Error("请先生成分镜");
  const segment = state.storyboard.segments[index];
  if (!segment) throw new Error("镜头不存在");
  const result = await api("/api/storyboards/rematch-segment", {
    method: "POST",
    body: JSON.stringify({
      storyboard_id: requireStoryboardId(),
      segment_id: segment.id,
      folder,
    }),
  });
  state.storyboard.segments[index] = result.segment;
  renderStoryboard();
  if (!options.silent) {
    toast(folder ? "已按指定文件夹筛选，并记录这次选择" : "这个镜头已单独重新匹配");
  }
  return result;
}

async function applySegmentTrim(index) {
  if (!state.storyboardId) throw new Error("请先生成分镜");
  const card = document.querySelector(`.shot-card[data-index="${index}"]`);
  const segment = state.storyboard.segments[index];
  const clipStart = Number(card?.querySelector(".clip-start")?.value);
  const clipEnd = Number(card?.querySelector(".clip-end")?.value);
  if (!Number.isFinite(clipStart) || !Number.isFinite(clipEnd)) throw new Error("请输入正确的开始和结束秒数");
  const result = await api("/api/storyboards/segment-trim", {
    method: "POST",
    body: JSON.stringify({
      storyboard_id: state.storyboardId,
      segment_id: segment.id,
      material_id: Number(segment.selected_material_id),
      clip_start: clipStart,
      clip_end: clipEnd,
    }),
  });
  segment.clip_start = result.clip_start;
  segment.clip_end = result.clip_end;
  segment.user_trimmed = true;
  if (result.action_check) {
    segment.action_status = result.action_check.status;
    segment.action_confidence = result.action_check.confidence;
    segment.action_name = result.action_check.action_name || "";
    segment.action_cut_reason = result.action_check.cut_reason || "";
    segment.action_issues = result.action_check.issues || [];
  }
  renderStoryboard();
  const status = result.action_check?.status;
  toast(status === "red"
    ? `时间段已保存，但动作完整性未通过：${result.action_check?.issues?.[0]?.message || ""}`
    : `已保存素材 ${Number(result.clip_start).toFixed(1)}–${Number(result.clip_end).toFixed(1)} 秒`);
}

async function reanalyzeSegmentAction(index) {
  await ensureActionContinuityApi();
  const segment = state.storyboard?.segments?.[index];
  if (!segment?.selected_material_id) throw new Error("当前镜头还没有选定素材");
  await api(`/api/materials/${segment.selected_material_id}/action-index/reanalyze`, { method: "POST" });
  const check = await api(`/api/storyboards/${state.storyboardId}/continuity-check`, { method: "POST" });
  const segReport = (check.segments || []).find((item) => Number(item.segment_id) === Number(segment.id));
  if (segReport) {
    segment.clip_start = segReport.suggested_clip_start;
    segment.clip_end = segReport.suggested_clip_end;
    segment.action_status = segReport.status;
    segment.action_confidence = segReport.confidence;
    segment.action_name = segReport.action_name || "";
    segment.action_cut_reason = segReport.cut_reason || "";
    segment.action_issues = segReport.issues || [];
    segment.user_trimmed = false;
  }
  renderStoryboard();
  toast("动作区间已重新分析");
}

async function saveStoryboard() {
  if (!state.storyboardId || !state.storyboard) throw new Error("还没有可保存的分镜");
  await api(`/api/storyboards/${state.storyboardId}`, { method: "POST", body: JSON.stringify({ storyboard: state.storyboard }) });
  toast("分镜已保存");
}

async function rematch() {
  if (!state.storyboardId) throw new Error("请先生成分镜");
  const result = await api("/api/storyboards/match", {
    method: "POST",
    body: JSON.stringify({ storyboard_id: state.storyboardId, material_root: $("materialRoot").value.trim() }),
  });
  state.storyboard = result.storyboard;
  renderStoryboard();
  toast("已重新匹配");
}

async function editStoryboard() {
  const instruction = $("editInstruction").value.trim();
  if (!instruction) throw new Error("请输入修改指令");
  if (!state.storyboardId) throw new Error("请先生成分镜");
  const result = await api("/api/storyboards/edit", {
    method: "POST",
    body: JSON.stringify({ storyboard_id: state.storyboardId, instruction }),
  });
  state.storyboard = result.storyboard;
  $("editInstruction").value = "";
  renderStoryboard();
  toast(result.note || "已按指令修改");
}

function updateExportSummary() {
  setProjectChip();
  if (!state.storyboard) $("renderResultTitle").textContent = "请先确认分镜";
  if (isBatchReviewActive()) {
    $("renderBtn").textContent = `一键导出全部 ${state.batchReview.items.length} 条视频`;
    $("exportSrtBtn").textContent = `导出全部 ${state.batchReview.items.length} 条 SRT`;
  } else {
    $("renderBtn").textContent = "开始导出视频";
    $("exportSrtBtn").textContent = "导出 SRT 字幕";
  }
}

function updateSourceAudioControls() {
  const enabled = $("keepSourceAudio").checked;
  $("sourceVolume").disabled = !enabled;
}

function currentRenderSettings() {
  const [width, height] = $("resolution").value.split("x").map(Number);
  const keepSourceAudio = $("keepSourceAudio").checked;
  const sourceVolume = keepSourceAudio
    ? Math.max(0, Math.min(100, Number($("sourceVolume").value) || 40))
    : 0;
  return {
    width,
    height,
    fps: Number($("fps").value),
    audio_settings: {
      voice_enabled: $("voiceEnabled").checked,
      voice_name: $("voiceName").value,
      voice_volume: Number($("voiceVolume").value),
      voice_speed: Number($("voiceSpeed").value),
      source_volume: sourceVolume,
      music_volume: Number($("musicVolume").value),
      bgm_path: $("bgmPath").value.trim(),
    },
    subtitle_settings: {
      enabled: $("subtitleEnabled").checked,
      font: "微软雅黑", position: "底部居中",
      size: Number($("subtitleSize").value),
      color: "#ffffff", outline_color: "#000000", outline_width: 5,
    },
  };
}

function renderBatchTaskStatus(items, outputDir) {
  const labels = { queued: "排队中", running: "处理中", done: "完成", failed: "失败", cancelled: "已取消" };
  const done = items.filter((item) => item.status === "done").length;
  const failed = items.filter((item) => item.status === "failed").length;
  $("renderResultTitle").textContent = failed ? `批量导出完成 ${done}/${items.length}，失败 ${failed}` : done === items.length ? "全部视频导出完成" : `正在批量导出 ${done}/${items.length}`;
  $("renderResult").innerHTML = `<div class="batch-export-status">${items.map((item, index) => `
    <div class="batch-export-item ${escapeHtml(item.status || "queued")}"><b>${String(index + 1).padStart(3, "0")} · ${escapeHtml(item.output_name || `成片${index + 1}.mp4`)}</b><span>${escapeHtml(labels[item.status] || item.status || "排队中")}</span>${item.error ? `<small>${escapeHtml(item.error)}</small>` : ""}</div>
  `).join("")}</div><p>输出文件夹：${escapeHtml(outputDir)}</p>`;
}

async function waitForBatchRender(queued, outputDir) {
  let statuses = queued.map((item) => ({ ...item, status: "queued" }));
  renderBatchTaskStatus(statuses, outputDir);
  while (statuses.some((item) => !["done", "failed", "cancelled"].includes(item.status))) {
    await new Promise((resolve) => setTimeout(resolve, 1200));
    statuses = await Promise.all(statuses.map(async (item) => {
      if (["done", "failed", "cancelled"].includes(item.status)) return item;
      const latest = await api(`/api/tasks/${item.task_id}`);
      return { ...item, ...latest };
    }));
    renderBatchTaskStatus(statuses, outputDir);
  }
  return statuses;
}

function buildSrtOutputName() {
  const raw = ($("outputName").value.trim() || "成片").replace(/\.mp4$/i, "");
  return `${raw}.srt`;
}

function srtTime(seconds) {
  const totalMs = Math.max(0, Math.round(Number(seconds) * 1000));
  const ms = totalMs % 1000;
  const totalS = Math.floor(totalMs / 1000);
  const s = totalS % 60;
  const totalM = Math.floor(totalS / 60);
  const m = totalM % 60;
  const h = Math.floor(totalM / 60);
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(ms).padStart(3, "0")}`;
}

function subtitleCues(storyboard) {
  const cues = [];
  for (const segment of storyboard?.segments || []) {
    const start = Number(segment.start || 0);
    const end = Number(segment.end ?? (start + Number(segment.duration || 1)));
    const captionParts = segment.caption_parts || [];
    if (captionParts.length > 1) {
      const texts = captionParts.map((item) => String(item.line || ""));
      const weights = texts.map((text) => Math.max(1, text.replace(/\W/g, "").length));
      const totalWeight = weights.reduce((sum, value) => sum + value, 0) || 1;
      let cursor = start;
      texts.forEach((caption, index) => {
        const captionEnd = index === texts.length - 1
          ? end
          : cursor + (end - start) * (weights[index] / totalWeight);
        cues.push([cursor, captionEnd, caption]);
        cursor = captionEnd;
      });
    } else {
      cues.push([start, end, String(segment.line || "")]);
    }
  }
  return cues;
}

function storyboardToSrt(storyboard) {
  const blocks = [];
  let sequence = 0;
  for (const [start, end, text] of subtitleCues(storyboard)) {
    const clean = String(text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
    if (!clean) continue;
    sequence += 1;
    blocks.push(`${sequence}\n${srtTime(start)} --> ${srtTime(end)}\n${clean}`);
  }
  return blocks.length ? `${blocks.join("\n\n")}\n` : "";
}

function sanitizeOutputPrefix(value) {
  return (value || "成片").replace(/\.mp4$/i, "").replace(/[\\/:*?"<>|]+/g, "_").trim() || "成片";
}

function renderSrtBatchResult(result, outputDir) {
  $("renderResultTitle").textContent = `已导出 ${result.count} 个 SRT 文件`;
  $("renderResult").innerHTML = `<div class="batch-export-status">${(result.results || []).map((item) => `
    <div class="batch-export-item done"><b>${escapeHtml(item.output_name || "")}</b><span>${item.cue_count || 0} 条字幕</span><small>${escapeHtml(item.output_path || "")}</small></div>
  `).join("")}</div><p>输出文件夹：${escapeHtml(result.output_dir || outputDir)}</p>`;
}

async function loadStoryboardData(storyboardId) {
  if (Number(state.storyboardId) === Number(storyboardId) && state.storyboard) {
    return state.storyboard;
  }
  const saved = await api(`/api/storyboards/${storyboardId}`);
  return saved.data || saved.storyboard || saved;
}

function normalizeSrtSaveResult(result, outputDir, files) {
  if (result?.results?.length) return result;
  if (result?.output_path) {
    return {
      count: 1,
      output_dir: outputDir,
      results: [{
        output_name: result.output_name || files[0]?.output_name,
        output_path: result.output_path,
        cue_count: result.cue_count || 0,
      }],
    };
  }
  const report = result?.report || {};
  if (report.output_path) {
    return {
      count: 1,
      output_dir: outputDir,
      results: [{
        output_name: report.output_name || files[0]?.output_name,
        output_path: report.output_path,
        cue_count: report.cue_count || 0,
      }],
    };
  }
  return null;
}

function isLegacyRenderBatchResponse(result) {
  return Boolean(result?.tasks?.length) && !result?.results?.length;
}

async function saveSrtFilesToOutputDir(outputDir, files, storyboardIds) {
  const filePayload = files.map((item) => ({
    output_name: item.output_name,
    content: item.content,
  }));
  const outputPrefix = sanitizeOutputPrefix(files[0]?.output_prefix);
  const attempts = files.length > 1
    ? [
      {
        path: "/api/render/batch",
        body: {
          storyboard_ids: storyboardIds,
          output_dir: outputDir,
          output_prefix: outputPrefix,
          srt_only: true,
          srt_files: filePayload,
        },
      },
      { path: "/api/render/srt-files", body: { output_dir: outputDir, files: filePayload } },
      { path: "/api/output/srt-files", body: { output_dir: outputDir, files: filePayload } },
    ]
    : [
      {
        path: "/api/render",
        body: {
          storyboard_id: storyboardIds[0],
          output_name: files[0].output_name,
          output_dir: outputDir,
          srt_only: true,
          srt_files: filePayload,
        },
      },
      { path: "/api/render/srt-files", body: { output_dir: outputDir, files: filePayload } },
      { path: "/api/output/srt-files", body: { output_dir: outputDir, files: filePayload } },
    ];
  let lastError = null;
  for (const attempt of attempts) {
    try {
      const result = await api(attempt.path, {
        method: "POST",
        body: JSON.stringify(attempt.body),
      });
      if (isLegacyRenderBatchResponse(result)) continue;
      const normalized = normalizeSrtSaveResult(result, outputDir, files);
      if (normalized) return normalized;
    } catch (error) {
      lastError = error;
      if (!/Not Found|404/.test(String(error.message || ""))) throw error;
    }
  }
  throw lastError || new Error("SRT 导出接口不可用，请关闭旧服务后重新运行 start.ps1");
}

async function buildSrtFileEntries(storyboardIds, outputPrefix) {
  const prefix = sanitizeOutputPrefix(outputPrefix);
  const files = [];
  for (let index = 0; index < storyboardIds.length; index += 1) {
    const storyboardId = Number(storyboardIds[index]);
    const storyboard = await loadStoryboardData(storyboardId);
    const content = storyboardToSrt(storyboard);
    if (!content.trim()) throw new Error(`分镜 ${storyboardId} 没有可导出的字幕内容`);
    files.push({
      storyboard_id: storyboardId,
      output_name: storyboardIds.length > 1
        ? `${String(index + 1).padStart(3, "0")}_${prefix}.srt`
        : `${prefix}.srt`,
      output_prefix: prefix,
      content,
    });
  }
  return files;
}

async function exportSrt() {
  if (!state.storyboardId) throw new Error("请先生成并确认分镜");
  const outputDir = $("outputDir").value.trim();
  if (!outputDir) throw new Error("请先选择输出文件夹");
  localStorage.setItem("outputDir", outputDir);
  const outputPrefix = $("outputName").value.trim() || "成片";
  if (isBatchReviewActive()) {
    const reviewed = new Set(state.batchReview.reviewedIds.map(Number));
    if (reviewed.size < state.batchReview.items.length) throw new Error("请先完成全部文案的人工审核");
  }
  const storyboardIds = isBatchReviewActive()
    ? state.batchReview.items.map((item) => Number(item.storyboard_id))
    : [Number(state.storyboardId)];
  const files = await buildSrtFileEntries(storyboardIds, outputPrefix);
  const result = await saveSrtFilesToOutputDir(outputDir, files, storyboardIds);
  if (result.results?.length) {
    if (storyboardIds.length > 1) {
      renderSrtBatchResult(result, outputDir);
      toast(`已导出 ${result.count} 个 SRT 到 ${outputDir}`);
      return;
    }
    const item = result.results[0];
    $("renderResultTitle").textContent = "SRT 导出完成";
    $("renderResult").innerHTML = `<div class="render-placeholder"><span>✓</span><p>${escapeHtml(item.output_name || buildSrtOutputName())}</p></div><p>${escapeHtml(item.output_path || outputDir)}</p><small>共 ${item.cue_count || 0} 条字幕，已保存到输出文件夹</small>`;
    toast("SRT 字幕已导出到输出文件夹");
    return;
  }
  throw new Error("SRT 导出失败，未生成任何文件");
}

function renderPreflightReport(report) {
  const box = $("preflightReport");
  if (!report) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  const errors = report.errors || [];
  const warnings = report.warnings || [];
  box.hidden = false;
  box.innerHTML = `
    <h4>成片检查结果 · ${report.can_export ? "可通过" : "存在阻断项"}</h4>
    ${report.can_export ? '<div class="preflight-item ok">未发现红色错误，可以导出</div>' : ""}
    ${errors.map((item) => `<div class="preflight-item error">${escapeHtml(item.message || item.code || "错误")}</div>`).join("")}
    ${warnings.map((item) => `<div class="preflight-item warning">${escapeHtml(item.message || item.code || "警告")}</div>`).join("")}
    <small>总帧数 ${report.total_frames || 0} · 错误 ${report.error_count || 0} · 警告 ${report.warning_count || 0}</small>
  `;
  state.preflightReport = report;
}

async function runExportPreflight() {
  await ensureActionContinuityApi();
  if (!state.storyboardId) throw new Error("请先生成并确认分镜");
  const fps = Number($("fps").value) || 30;
  const report = await api(`/api/storyboards/${state.storyboardId}/export-preflight`, {
    method: "POST",
    body: JSON.stringify({ fps }),
  });
  renderPreflightReport(report);
  if (!report.can_export) {
    throw new Error(`成片检查未通过：${report.error_count || 0} 个错误需处理`);
  }
  toast("成片检查通过，可以导出");
  return report;
}

async function renderVideo() {
  if (!state.storyboardId) throw new Error("请先生成并确认分镜");
  await saveStoryboard();
  const fps = Number($("fps").value) || 30;
  const preflight = await api(`/api/storyboards/${state.storyboardId}/export-preflight`, {
    method: "POST",
    body: JSON.stringify({ fps }),
  });
  renderPreflightReport(preflight);
  if (!preflight.can_export) {
    throw new Error(`存在 ${preflight.error_count || 0} 个红色错误，请先处理分镜后再导出`);
  }
  if ((preflight.warning_count || 0) > 0) {
    const confirmed = window.confirm(`发现 ${preflight.warning_count} 个黄色警告，确认继续导出？`);
    if (!confirmed) return;
  }
  const outputDir = $("outputDir").value.trim();
  if (!outputDir) throw new Error("请先选择输出文件夹");
  localStorage.setItem("outputDir", outputDir);
  const settings = currentRenderSettings();
  $("renderResultTitle").textContent = "正在导出……";
  $("renderResult").innerHTML = '<span>◌</span><p>正在合成画面、配音和字幕，请稍候</p>';
  if (isBatchReviewActive()) {
    const reviewed = new Set(state.batchReview.reviewedIds.map(Number));
    if (reviewed.size < state.batchReview.items.length) throw new Error("请先完成全部文案的人工审核");
    const result = await api("/api/render/batch", {
      method: "POST",
      body: JSON.stringify({
        storyboard_ids: state.batchReview.items.map((item) => Number(item.storyboard_id)),
        output_dir: outputDir,
        output_prefix: $("outputName").value.trim() || "成片",
        ...settings,
      }),
    });
    const statuses = await waitForBatchRender(result.tasks || [], result.output_dir || outputDir);
    const failed = statuses.filter((item) => item.status === "failed");
    if (failed.length) throw new Error(`${failed.length} 条视频导出失败，请查看结果列表`);
    toast(`全部 ${statuses.length} 条视频已按顺序导出`);
    return;
  }
  const result = await api("/api/render", {
    method: "POST",
    body: JSON.stringify({
      storyboard_id: state.storyboardId,
      output_name: $("outputName").value.trim() || "成片.mp4",
      output_dir: outputDir,
      ...settings,
    }),
  });
  const report = result.report || {};
  $("renderResultTitle").textContent = "导出完成";
  $("renderResult").innerHTML = report.output_url
    ? `<video src="${escapeHtml(report.output_url)}" controls></video><p>${escapeHtml(report.output_path || outputDir)}</p>`
    : `<div class="render-placeholder"><span>✓</span><p>视频已保存</p></div><p>${escapeHtml(report.output_path || outputDir)}</p>`;
  toast("视频导出完成");
}

async function loadSettings() {
  try {
    state.settings = await api("/api/settings/model");
    const s = state.settings;
    $("textBaseUrl").value = s.text?.base_url || ""; $("textModel").value = s.text?.model || ""; $("textApiKey").value = s.text?.api_key || ""; $("textApiKey").dataset.userEdited = "false";
    if ($("enableDirectorAnalysis")) $("enableDirectorAnalysis").checked = Boolean(s.text?.enable_director_analysis);
    $("textTestResult").hidden = true;
    $("asrEngine").value = s.asr?.engine || "whisper"; $("asrModel").value = s.asr?.model || "large-v3";
    $("ttsEngine").value = s.tts?.engine || "edge"; $("ttsModel").value = s.tts?.model || "";
  } catch (error) { toast(error.message, "error"); }
}

async function testTextConnection() {
  const button = $("textTestBtn");
  const resultEl = $("textTestResult");
  const originalText = button.textContent;
  button.disabled = true;
  button.textContent = "测试中…";
  resultEl.hidden = false;
  resultEl.className = "connection-test-result pending";
  resultEl.textContent = "正在发送最小测试请求…";
  try {
    const userEditedKey = $("textApiKey").dataset.userEdited === "true";
    const result = await api("/api/model/test", {
      method: "POST",
      body: JSON.stringify({
        channel: "text",
        base_url: $("textBaseUrl").value.trim(),
        model: $("textModel").value.trim(),
        api_key: userEditedKey ? $("textApiKey").value.trim() : "********",
      }),
    });
    resultEl.className = `connection-test-result ${result.ok ? "success" : "error"}`;
    const modelInfo = result.response_model ? ` · 响应模型：${result.response_model}` : "";
    const resolvedUrl = result.resolved_base_url && result.resolved_base_url !== $("textBaseUrl").value.trim() ? ` · 实际测试地址：${result.resolved_base_url}` : "";
    const usage = result.usage || {};
    const tokenInfo = Number.isFinite(usage.total_tokens) ? ` · 测试用量：${usage.total_tokens} tokens` : "";
    resultEl.textContent = `${result.ok ? "连接成功" : "连接失败"} · ${result.elapsed_ms || 0} ms${modelInfo}${resolvedUrl}${tokenInfo} · ${result.message || ""} · 余额与费用请到接口服务商后台查看`;
  } catch (error) {
    resultEl.className = "connection-test-result error";
    resultEl.textContent = `测试失败 · ${error.message}`;
  } finally {
    if ($("textApiKey").dataset.userEdited !== "true") $("textApiKey").value = "********";
    button.disabled = false;
    button.textContent = originalText;
  }
}

async function restoreLatestStoryboard() {
  try {
    const saved = await api("/api/storyboards/latest");
    state.storyboardId = Number(saved.id) || null;
    state.storyboard = saved.data || null;
    await recoverBatchReview(state.storyboardId, state.storyboard);
    await loadStoryboardFolders();
    if (saved.script_text && !$("scriptText").value.trim()) $("scriptText").value = saved.script_text;
    if (saved.title) $("productName").value = saved.title;
    if (saved.duration_seconds) $("duration").value = String(saved.duration_seconds);
    setProjectChip();
  } catch { /* 首次使用时没有历史分镜 */ }
}

async function saveSettings() {
  const current = state.settings || {};
  const payload = {
    text: {
      ...(current.text || {}),
      base_url: $("textBaseUrl").value.trim(),
      model: $("textModel").value.trim(),
      api_key: $("textApiKey").value.trim(),
    },
    asr: { ...(current.asr || {}), engine: $("asrEngine").value, model: $("asrModel").value.trim() },
    tts: { ...(current.tts || {}), engine: $("ttsEngine").value, model: $("ttsModel").value.trim() },
  };
  state.settings = await api("/api/settings/model", { method: "POST", body: JSON.stringify(payload) });
  closeModal("settingsModal");
  toast("模型设置已保存");
}

function openModal(id) { $(id).hidden = false; }
function closeModal(id) { $(id).hidden = true; }

async function openPicker(mode, target) {
  state.picker = { mode, target, current: "", parent: "" };
  $("pickerTitle").textContent = mode === "folder" ? "选择素材文件夹" : mode === "output" ? "选择输出文件夹" : mode === "audio" ? "选择背景音乐" : "选择参考视频";
  $("pickerChooseBtn").hidden = !["folder", "output"].includes(mode);
  openModal("pickerModal");
  await loadPicker("");
}

async function loadPicker(path) {
  try {
    const query = new URLSearchParams({ only_dirs: ["folder", "output"].includes(state.picker.mode) ? "true" : "false", kind: state.picker.mode === "audio" ? "audio" : "video" });
    if (path) query.set("path", path);
    const data = await api(`/api/fs/list?${query}`);
    state.picker.current = data.path || "";
    state.picker.parent = data.parent ?? "";
    $("pickerPath").textContent = data.path || "此电脑";
    $("pickerJump").value = data.path || "";
    const dirs = (data.dirs || []).map((entry) => `<button class="picker-entry" data-type="dir" data-path="${escapeHtml(entry.path)}">📁 ${escapeHtml(entry.name)}</button>`);
    const files = ["folder", "output"].includes(state.picker.mode) ? [] : (data.files || []).map((entry) => `<button class="picker-entry file" data-type="file" data-path="${escapeHtml(entry.path)}">▶ ${escapeHtml(entry.name)}</button>`);
    $("pickerList").innerHTML = [...dirs, ...files].join("") || '<div class="empty">此位置没有可选内容</div>';
    $("pickerList").querySelectorAll(".picker-entry").forEach((button) => button.addEventListener("click", async () => {
      if (button.dataset.type === "dir") await loadPicker(button.dataset.path);
      else choosePickerValue(button.dataset.path);
    }));
  } catch (error) { toast(error.message, "error"); }
}

function choosePickerValue(value) {
  if (!value) return;
  $(state.picker.target).value = value;
  if (state.picker.target === "materialRoot") {
    state.materialRoot = value;
    localStorage.setItem("materialRoot", value);
  }
  if (state.picker.target === "outputDir") localStorage.setItem("outputDir", value);
  closeModal("pickerModal");
}

function bindEvents() {
  document.querySelectorAll(".nav-step[data-page]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.page)));
  document.querySelectorAll("[data-go]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.go)));
  document.querySelectorAll("[data-close]").forEach((button) => button.addEventListener("click", () => closeModal(button.dataset.close)));

  $("settingsBtn").addEventListener("click", async () => { await loadSettings(); openModal("settingsModal"); });
  $("saveSettingsBtn").addEventListener("click", () => runButton($("saveSettingsBtn"), "保存中…", saveSettings));
  $("textTestBtn").addEventListener("click", testTextConnection);
  $("textApiKey").addEventListener("keydown", () => { $("textApiKey").dataset.userEdited = "true"; });
  $("textApiKey").addEventListener("paste", () => { $("textApiKey").dataset.userEdited = "true"; });
  $("browseMaterialBtn").addEventListener("click", () => openPicker("folder", "materialRoot"));
  $("browseBgmBtn").addEventListener("click", () => openPicker("audio", "bgmPath"));
  $("browseOutputDirBtn").addEventListener("click", () => openPicker("output", "outputDir"));
  $("pickerUpBtn").addEventListener("click", () => loadPicker(state.picker.parent));
  $("pickerJump").addEventListener("keydown", (event) => { if (event.key === "Enter") loadPicker(event.currentTarget.value.trim()); });
  $("pickerChooseBtn").addEventListener("click", () => choosePickerValue(state.picker.current));

  $("scanBtn").addEventListener("click", () => runButton($("scanBtn"), "扫描中…", async () => { await scanMaterials(); hideProgress(); toast("素材扫描完成"); }));
  $("analyzeBtn").addEventListener("click", () => runButton($("analyzeBtn"), "整理中…", async () => { await scanMaterials(); toast("素材已按文件夹整理完成"); }));
  $("actionIndexBtn").addEventListener("click", () => runButton($("actionIndexBtn"), "分析中…", startActionIndex));
  $("actionIndexFailuresBtn").addEventListener("click", () => runButton($("actionIndexFailuresBtn"), "加载中…", showActionIndexFailures));
  $("preflightBtn").addEventListener("click", () => runButton($("preflightBtn"), "检查中…", runExportPreflight));
  $("refreshMaterialsBtn").addEventListener("click", loadMaterials);
  $("draftBtn").addEventListener("click", () => runButton($("draftBtn"), "生成中…", generateDraft));
  $("enableDirectorAnalysis")?.addEventListener("change", () => {
    persistDirectorSetting().catch((error) => toast(error.message, "error"));
  });
  $("generateMatchBtn").addEventListener("click", () => runButton($("generateMatchBtn"), "匹配中…", generateAndMatch));
  $("batchMatchBtn").addEventListener("click", () => runButton($("batchMatchBtn"), "批量处理中…", runBatchMatch));
  $("addBatchScriptBtn").addEventListener("click", () => addBatchScriptBox());
  document.querySelectorAll('input[name="batchMode"]').forEach((input) => {
    input.addEventListener("change", updateBatchPanels);
  });
  $("saveStoryboardBtn").addEventListener("click", () => runButton($("saveStoryboardBtn"), "保存中…", saveStoryboard));
  $("batchReviewPrevBtn").addEventListener("click", async () => { await runButton($("batchReviewPrevBtn"), "切换中…", () => switchBatchReview(state.batchReview.index - 1, false)); renderBatchReviewBar(); });
  $("batchReviewNextBtn").addEventListener("click", async () => { await runButton($("batchReviewNextBtn"), "保存中…", reviewNextBatchStoryboard); renderBatchReviewBar(); });
  $("storyboardExportBtn").addEventListener("click", async () => { await runButton($("storyboardExportBtn"), "保存中…", handleStoryboardNext); renderBatchReviewBar(); });
  $("rematchBtn").addEventListener("click", () => runButton($("rematchBtn"), "匹配中…", rematch));
  $("editBtn").addEventListener("click", () => runButton($("editBtn"), "修改中…", editStoryboard));
  $("renderBtn").addEventListener("click", () => runButton($("renderBtn"), "导出中…", renderVideo));
  $("exportSrtBtn").addEventListener("click", () => runButton($("exportSrtBtn"), "导出中…", exportSrt));
  $("keepSourceAudio").addEventListener("change", () => {
    updateSourceAudioControls();
    localStorage.setItem("keepSourceAudio", $("keepSourceAudio").checked ? "1" : "0");
  });
  $("sourceVolume").addEventListener("input", () => {
    localStorage.setItem("sourceVolume", $("sourceVolume").value);
  });
  ["productName", "duration"].forEach((id) => $(id).addEventListener("input", setProjectChip));
}

async function init() {
  bindEvents();
  restoreBatchReviewState();
  updateBatchPanels();
  $("materialRoot").value = state.materialRoot;
  localStorage.setItem("materialRoot", state.materialRoot);
  localStorage.setItem("materialRootDefaultVersion", MATERIAL_ROOT_DEFAULT_VERSION);
  $("outputDir").value = localStorage.getItem("outputDir") || "D:\\AI_Video_Exports";
  $("keepSourceAudio").checked = localStorage.getItem("keepSourceAudio") === "1";
  if (localStorage.getItem("sourceVolume")) $("sourceVolume").value = localStorage.getItem("sourceVolume");
  updateSourceAudioControls();
  const initial = location.hash.replace(/^#\/?/, "");
  navigate(PAGE_INFO[initial] ? initial : "materials");
  await Promise.all([loadHealth(), loadMaterials(), loadSettings(), loadActionIndexStatus()]);
  if (isBatchReviewActive()) {
    try {
      await openBatchStoryboard(currentBatchReviewItem().storyboard_id, { navigateToStoryboard: false, updateQueueIndex: false });
      renderBatchResults(state.batchResult);
    } catch {
      clearBatchReview();
      await restoreLatestStoryboard();
    }
  } else {
    await restoreLatestStoryboard();
  }
  if (state.page === "storyboard") renderStoryboard();
  if (state.page === "export") updateExportSummary();
  setProjectChip();
}

init();
