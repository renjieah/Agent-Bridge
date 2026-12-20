"use strict";

const byId = (id) => document.getElementById(id);
const statusLabels = {
  running: "运行中", queued: "排队中", completed: "已完成", failed: "失败",
  cancelled: "已取消", unconfirmed: "状态待确认", unknown: "状态缺失",
};
const workerLabels = {
  dsh: "DeepSeek", codex: "Codex", claude: "Claude", kimi: "Kimi", grok: "Grok",
  opencode: "OpenCode", antigravity: "Antigravity", cursor: "Cursor", zcode: "ZCode",
};
const receiptLabels = {
  host_accepted: "宿主已接收", delivered: "已送达", completed: "监视已结束",
  terminal: "有终态记录", failed: "回注失败", watching: "监视中",
  sending: "正在发送", delivery_unconfirmed: "送达待确认",
};
const number = new Intl.NumberFormat("zh-CN");
const clock = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const timeOnly = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const textKey = "agent-bridge-dashboard-preset";
let page = 1;
let requestVersion = 0;
let latest = null;
let defaultPreset = "";
let storedPreset = "";
let token = "";
let approval = null;
let reviewBusy = false;
let detailTask = "";

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function announce(text, error = false) {
  const node = byId("notice");
  node.textContent = text;
  node.hidden = !text;
  node.classList.toggle("error", error);
}

async function request(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Bridge-Action": token },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}

function subject(row) {
  return row.title || row.id;
}

function worker(row) {
  return workerLabels[row.agent] || row.agent || "未知";
}

function project(row) {
  const name = row.project.split(/[\\/]/).filter(Boolean).pop();
  return name || "项目缺失";
}

function when(timestamp, format = clock) {
  return timestamp ? format.format(new Date(timestamp * 1000)) : "—";
}

function elapsed(start, end) {
  if (!start) return "—";
  const seconds = Math.max(0, Math.floor((end || Date.now() / 1000) - start));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return hours ? hours + " 小时 " + minutes + " 分"
    : minutes ? minutes + " 分钟" : seconds + " 秒";
}

function badge(status) {
  return element("span", "flag " + status, statusLabels[status] || "状态缺失");
}

function detailButton(row, label = subject(row)) {
  const button = element("button", "task-link", label);
  button.type = "button";
  button.addEventListener("click", () => openTask(row.id));
  return button;
}

function renderActive(rows) {
  const list = byId("active-list");
  list.replaceChildren();
  byId("live-badge").textContent = number.format(rows.length);
  if (!rows.length) {
    list.append(element("p", "empty", "当前没有运行、排队或状态待确认的任务。"));
    return;
  }
  for (const row of rows) {
    const item = element("button", "active-item");
    item.type = "button";
    item.addEventListener("click", () => openTask(row.id));
    const top = element("span", "active-row");
    top.append(element("span", "active-title", subject(row)), badge(row.status));
    item.append(top, element("span", "active-meta", [
      project(row), worker(row), row.model, elapsed(row.started_at, row.finished_at),
    ].filter(Boolean).join(" · ")));
    const activity = row.activity[0];
    item.append(element("span", "active-detail", activity
      ? activity.text + " · " + when(activity.at, timeOnly)
      : row.status === "unconfirmed" ? "找不到对应的活动 Bridge 实例。" : "暂无已保存的活动记录。"));
    list.append(item);
  }
}

function renderHistory(rows) {
  const body = byId("history-list");
  body.replaceChildren();
  if (!rows.length) {
    const row = element("tr");
    const cell = element("td", "empty", "没有符合筛选条件的派发记录。");
    cell.colSpan = 4;
    row.append(cell);
    body.append(row);
    return;
  }
  for (const task of rows) {
    const row = element("tr");
    const name = element("td");
    name.append(detailButton(task), element("span", "task-meta", project(task) + " · " + task.id));
    const mobile = element("span", "mobile-task-line");
    mobile.append(badge(task.status), element("span", "", worker(task) + " · " + when(task.created_at)));
    name.append(mobile);
    if (task.summary) name.append(element("span", "task-summary", task.summary));
    const agent = element("td", "", worker(task));
    if (task.model) agent.append(element("span", "worker-model", task.model));
    const state = element("td");
    state.append(badge(task.status));
    row.append(name, agent, state, element("td", "", when(task.created_at)));
    body.append(row);
  }
}

function renderReview(row) {
  const node = byId("latest-review");
  node.replaceChildren();
  if (!row) {
    node.append(element("p", "subtle", "还没有检查报告。"));
    return;
  }
  node.append(detailButton(row, "打开最近一次检查"));
  const meta = element("div", "active-row");
  meta.append(badge(row.status), element("span", "subtle", when(row.created_at)));
  node.append(meta);
  if (row.summary) node.append(element("p", "review-summary", row.summary));
}

function updateOptions(node, items, label, heading) {
  const selected = node.value;
  const options = [new Option(heading, ""), ...items.map((item) => new Option(label(item), item))];
  if (selected && !items.includes(selected)) options.push(new Option(label(selected), selected));
  node.replaceChildren(...options);
  node.value = selected;
}

function taskFilters() {
  return new URLSearchParams({
    page, q: byId("search").value.trim(), status: byId("status-filter").value,
    agent: byId("agent-filter").value, project: byId("project-filter").value,
  });
}

async function refresh(waitForHistory = false) {
  const version = ++requestVersion;
  const filters = taskFilters();
  if (waitForHistory === true) filters.set("history", "wait");
  try {
    const data = await request("/api/tasks?" + filters);
    if (version !== requestVersion) return;
    latest = data;
    page = data.page;
    const { running = 0, queued = 0, completed = 0, failed = 0, cancelled = 0 } = data.counts;
    byId("active-count").textContent = number.format(running + queued);
    byId("active-breakdown").textContent = "运行 " + running + " · 排队 " + queued;
    byId("total-count").textContent = number.format(data.total);
    byId("completed-count").textContent = number.format(completed);
    byId("failed-count").textContent = number.format(failed + cancelled);
    byId("failed-breakdown").textContent = "失败 " + failed + " · 取消 " + cancelled;
    byId("updated").textContent = data.history === "loading" ? "活动任务已就绪 · 正在加载历史"
      : data.history === "error" ? "历史暂时无法读取"
      : "本机记录 · " + when(data.updated_at, timeOnly);
    byId("connection-dot").className = "dot ok";
    byId("page-info").textContent = number.format(data.filtered) + " 条 · 第 " + data.page + " / " + data.page_count + " 页";
    byId("prev-page").disabled = data.page <= 1;
    byId("next-page").disabled = data.page >= data.page_count;
    updateOptions(byId("agent-filter"), data.agents, (agent) => workerLabels[agent] || agent, "全部 Worker");
    updateOptions(byId("project-filter"), data.projects, (path) =>
      path === "__unknown__" ? "项目缺失" : path, "全部项目");
    renderActive(data.active);
    renderHistory(data.rows);
    renderReview(data.review);
    if (data.history === "loading" && waitForHistory !== true) refresh(true);
  } catch (error) {
    if (version !== requestVersion) return;
    byId("updated").textContent = "读取失败";
    byId("connection-dot").className = "dot error";
    announce(error.message, true);
  }
}

function addDetail(container, title, content) {
  if (!content) return;
  const section = element("section", "detail-section");
  section.append(element("h3", "", title), element("pre", "content-block", content));
  container.append(section);
}

async function openTask(id) {
  detailTask = id;
  const dialog = byId("task-dialog");
  const target = byId("detail-content");
  byId("detail-id").textContent = id;
  byId("detail-title").textContent = "任务详情";
  target.replaceChildren(element("p", "subtle", "正在读取任务…"));
  if (!dialog.open) dialog.showModal();
  try {
    const row = await request("/api/task/" + encodeURIComponent(id));
    if (id !== detailTask) return;
    byId("detail-title").textContent = subject(row);
    target.replaceChildren();
    const meta = element("dl", "detail-pairs");
    const receipt = row.receipt;
    for (const [key, value] of [
      ["状态", statusLabels[row.status]], ["Worker / 模型", [worker(row), row.model].filter(Boolean).join(" · ")],
      ["工作目录", row.project], ["会话", row.session],
      ["派发时间", when(row.created_at)], ["用时", elapsed(row.started_at, row.finished_at)],
      ["结束时间", when(row.finished_at)], ["回注", receipt
        ? [receipt.host, receiptLabels[receipt.state] || receipt.state, when(receipt.at)].filter(Boolean).join(" · ")
        : "无本机回执"],
    ]) {
      if (!value) continue;
      const pair = element("div");
      pair.append(element("dt", "", key), element("dd", "", value));
      meta.append(pair);
    }
    target.append(meta);
    addDetail(target, "失败原因", row.error);
    addDetail(target, "最近活动", row.activity.map((activity) => when(activity.at, timeOnly) + "  " + activity.text).join("\n"));
    addDetail(target, row.review ? "DeepSeek 检查报告" : "Worker 结果", row.result || row.summary);
    addDetail(target, "改动文件", row.files.join("\n") || (row.files_state === "unavailable" ? "本轮未能采集改动文件。" : ""));
    if (!row.review) addDetail(target, "派发任务", row.request);
    if (!row.result && !row.request && !row.error && !row.activity.length) {
      target.append(element("p", "subtle", "这笔历史记录只保留了派发或状态信息。"));
    }
  } catch (error) {
    if (id === detailTask) target.replaceChildren(element("p", "subtle", error.message));
  }
}

async function loadPreset() {
  if (token) return;
  const result = await request("/api/preset");
  defaultPreset = result.prompt;
  token = result.action_token;
  try {
    storedPreset = localStorage.getItem(textKey) || "";
  } catch {
    storedPreset = "";
  }
}

function savePreset() {
  const value = byId("preset").value.trim();
  if (!value) {
    byId("preset").setCustomValidity("请填写提示词。");
    byId("preset").reportValidity();
    return;
  }
  storedPreset = value;
  try {
    localStorage.setItem(textKey, value);
  } catch {
    // The preset remains usable until this page is closed.
  }
  byId("preset-dialog").close();
  announce("预制提示词已保存。");
}

async function review(confirm = false) {
  if (reviewBusy) return;
  reviewBusy = true;
  byId("run-review").disabled = true;
  byId("confirm-review").disabled = true;
  announce(confirm ? "正在确认派发…" : "正在准备 Bridge 快照…");
  try {
    await loadPreset();
    const result = confirm
      ? await request("/api/review/confirm", { approval_id: approval })
      : await request("/api/review", { prompt: storedPreset || defaultPreset });
    if (result.state === "confirmation") {
      approval = result.approval_id;
      byId("approval-text").textContent = result.prompt;
      byId("approval-dialog").showModal();
      announce("");
    } else {
      if (byId("approval-dialog").open) byId("approval-dialog").close();
      announce((result.state === "existing" ? "已有检查在进行 " : "DeepSeek 检查已派发 ") + result.task_id);
      await refresh();
    }
  } catch (error) {
    if (byId("approval-dialog").open) byId("approval-dialog").close();
    announce(error.message, true);
  } finally {
    reviewBusy = false;
    byId("run-review").disabled = false;
    byId("confirm-review").disabled = false;
  }
}

byId("refresh").addEventListener("click", () => refresh());
byId("run-review").addEventListener("click", () => review());
byId("confirm-review").addEventListener("click", () => review(true));
byId("edit-preset").addEventListener("click", async () => {
  try {
    await loadPreset();
    byId("preset").value = storedPreset || defaultPreset;
    byId("preset").setCustomValidity("");
    byId("preset-dialog").showModal();
  } catch (error) {
    announce(error.message, true);
  }
});
byId("save-preset").addEventListener("click", savePreset);
byId("restore-preset").addEventListener("click", () => { byId("preset").value = defaultPreset; });
byId("preset").addEventListener("input", () => byId("preset").setCustomValidity(""));
for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => byId(button.dataset.close).close());
}
byId("approval-dialog").addEventListener("close", () => { approval = null; });
byId("task-dialog").addEventListener("close", () => { detailTask = ""; });
for (const id of ["status-filter", "agent-filter", "project-filter"]) {
  byId(id).addEventListener("change", () => { page = 1; refresh(); });
}
let searchTimer = null;
byId("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { page = 1; refresh(); }, 230);
});
byId("prev-page").addEventListener("click", () => {
  if (page > 1) { page -= 1; refresh(); }
});
byId("next-page").addEventListener("click", () => {
  if (latest && page < latest.page_count) { page += 1; refresh(); }
});
setInterval(() => {
  if (!document.hidden && !document.querySelector("dialog[open]")) refresh();
}, 8000);
refresh();
