import {
  statusInfo,
  MODES,
  canRun,
  actionsFor,
  summarize,
  filterJobs,
  buildRequest,
  requestWindow,
  taskProgress,
  formatTime,
  validatePendingSubmission,
  unitErrorText,
} from "./model.mjs";
import { createSchedulePanel } from "./schedules.mjs";

const $ = (id) => document.getElementById(id);
const state = {
  token: "",
  session: null,
  profiles: [],
  jobs: [],
  selected: new Set(),
  detail: null,
  refreshing: false,
  openingTask: false,
  sessionRequested: 0,
  sessionApplied: 0,
  mutation: null,
  sending: false,
  generation: 0,
};
const text = (id, value) => {
  $(id).textContent = value;
};
function node(tag, content, className) {
  const item = document.createElement(tag);
  if (content !== undefined) item.textContent = content;
  if (className) item.className = className;
  return item;
}
function button(label, action, className = "text-button") {
  const item = node("button", label, className);
  item.type = "button";
  item.addEventListener("click", action);
  return item;
}
function badge(status) {
  const [label, color] = statusInfo(status);
  return node("span", label, `tag ${color}`);
}
function message(value, kind = "info") {
  text("page-message", value);
  $("page-message").className = `notice ${kind}`;
  $("page-message").hidden = !value;
}
class ApiError extends Error {
  constructor(status, code) {
    super(code);
    this.status = status;
    this.code = code;
  }
}
function failureText(error) {
  if (error.status === 401) return "令牌无效或已失效，请重新连接。";
  if (error.status === 403) return "当前令牌没有此操作权限。";
  if (error.status === 409) return "任务状态或配置已变化，请刷新后核对。";
  if ([400, 422].includes(error.status))
    return "请求未通过服务端校验，请检查日期、来源与名单引用。";
  return "请求未完成，请检查连接后重试。";
}
async function api(path, options = {}) {
  const generation = state.generation;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 20000);
  try {
    const response = await fetch(path, {
      method: options.method || "GET",
      credentials: "omit",
      cache: "no-store",
      redirect: "error",
      headers: {
        Authorization: `Bearer ${state.token}`,
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.key ? { "Idempotency-Key": options.key } : {}),
      },
      body: options.body ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    });
    if (!response.ok) throw new ApiError(response.status, "request_failed");
    return await response.json();
  } catch (error) {
    const failure =
      error instanceof ApiError ? error : new ApiError(0, "network_error");
    failure.generation = generation;
    throw failure;
  } finally {
    clearTimeout(timer);
  }
}
function clearSession() {
  state.generation += 1;
  // 断开只清凭据与展示，已提交但结果不明的请求仍留在当前页面内存。
  if (!(state.mutation?.action === "submit" && state.mutation.uncertain))
    state.mutation = null;
  state.token = "";
  state.session = null;
  state.refreshing = false;
  state.openingTask = false;
  state.jobs = [];
  state.profiles = [];
  schedulePanel.clear();
  state.detail = null;
  state.selected.clear();
  text("token-input", "");
  $("token-input").value = "";
  text("actor-name", "未连接");
  text("permission-label", "等待鉴权");
  $("disconnect").hidden = true;
  $("create-task").disabled = true;
  $("refresh").disabled = true;
  $("demo-notice").hidden = true;
  for (const id of ["task-dialog", "confirm-dialog", "detail-dialog"])
    $(id).close();
  setStatus("api-status", "API 未连接", null);
  setStatus("queue-status", "控制库未核验", null);
  text("schedule-status", "现有计划 —");
  $("source-catalog").replaceChildren(
    node("p", "连接后读取实际目录。", "subtle"),
  );
  $("detail-content").replaceChildren();
  $("confirm-content").replaceChildren();
  $("source-options").replaceChildren();
  $("task-profile").replaceChildren();
  renderJobs();
}
function setStatus(id, label, ok) {
  const dot = node(
    "i",
    undefined,
    `dot${ok === null ? "" : ok ? " ok" : " bad"}`,
  );
  $(id).replaceChildren(dot, document.createTextNode(label));
}
function refreshError(error) {
  message(failureText(error), "error");
  setStatus("queue-status", "控制状态读取失败", false);
  if (error.status === 401 && error.generation === state.generation) {
    clearSession();
    $("connect-dialog").showModal();
  }
}
async function readSession() {
  const sequence = ++state.sessionRequested;
  return { info: await api("/v1/session"), sequence };
}
function updateSession({ info, sequence }) {
  // 慢速列表刷新不得覆盖随后获取的日期边界与权限。
  if (sequence < state.sessionApplied) return;
  state.sessionApplied = sequence;
  state.session = info;
  text("actor-name", info.actor_id);
  text("permission-label", canRun(info) ? "可操作" : "只读");
  $("create-task").disabled = !canRun(info);
  $("demo-notice").hidden = !info.demo;
  for (const id of ["start-date", "end-date"])
    $(id).max = info.last_complete_date;
}
async function refresh() {
  if (!state.session || state.refreshing) return;
  state.refreshing = true;
  const generation = state.generation;
  $("refresh").disabled = true;
  try {
    const [jobs, ready, schedules, info] = await Promise.all([
      api("/v1/jobs?limit=100"),
      api("/health/ready"),
      api("/v1/schedules"),
      readSession(),
    ]);
    if (!state.session || generation !== state.generation) return;
    updateSession(info);
    state.jobs = jobs.jobs;
    schedulePanel.render(schedules.schedules);
    renderJobs();
    setStatus("api-status", "API 可达", true);
    setStatus(
      "queue-status",
      ready.ready ? "控制库可读" : "控制库未就绪",
      ready.ready,
    );
    text(
      "schedule-status",
      `现有计划 ${schedules.schedules.length} · 启用 ${schedules.schedules.filter((s) => s.enabled).length}`,
    );
    text("last-refresh", `最近更新 ${formatTime(new Date().toISOString())}`);
    if (state.detail && $("detail-dialog").open) await loadDetail(state.detail);
  } catch (error) {
    if (state.session && generation === state.generation) refreshError(error);
  } finally {
    if (generation === state.generation) {
      state.refreshing = false;
      $("refresh").disabled = !state.session;
    }
  }
}
function renderJobs() {
  const summary = summarize(state.jobs);
  for (const key of ["total", "active", "done", "attention"])
    text(`metric-${key}`, state.session ? summary[key] : "—");
  const jobs = filterJobs(
    state.jobs,
    $("job-search").value,
    $("job-filter").value,
  );
  text("job-count", jobs.length);
  $("job-rows").replaceChildren();
  $("job-empty").hidden = jobs.length > 0;
  if (!jobs.length) {
    $("job-empty").querySelector("h3").textContent = !state.session
      ? "连接服务后查看任务"
      : state.jobs.length
        ? "没有符合条件的任务"
        : "还没有同步任务";
    $("job-empty").querySelector("p").textContent = !state.session
      ? "使用操作令牌连接，不需要数据库口令。"
      : state.jobs.length
        ? "调整状态筛选或搜索条件。"
        : "新建预检任务，或等待已提交任务显示。";
  }
  for (const job of jobs) {
    const request = job.request || {},
      row = node("tr"),
      names = request.interfaces || [];
    const source = node("td");
    source.append(
      node(
        "div",
        names.length > 1
          ? `${names[0]} 等 ${names.length} 个来源`
          : names[0] || "—",
        "job-source",
      ),
      node("div", job.job_id, "mono"),
    );
    const range = node("td");
    range.append(
      node(
        "div",
        request.mode === "publish_only"
          ? "全部已有 raw"
          : request.start_date || "—",
        "date-label",
      ),
    );
    if (request.mode !== "publish_only")
      range.append(node("span", `至 ${request.end_date || "—"}`, "minor"));
    if (request.cohort_id)
      range.append(node("span", "已指定名单引用", "minor"));
    const mode = node(
      "td",
      MODES[request.mode] || request.mode || "—",
      "mode-label",
    );
    mode.append(
      node(
        "span",
        request.mode === "replay"
          ? request.publish
            ? "抽取 + CDM 发布"
            : "仅写原始层"
          : request.mode === "dry"
            ? "不写临床数据"
            : "不调用 Caché",
        "minor",
      ),
    );
    const status = node("td");
    status.append(badge(job.status));
    if (job.cancel_requested)
      status.append(node("span", "已申请取消", "minor"));
    const count = node("td");
    count.append(node("div", taskProgress(job), "progress"));
    const c = job.counts || {};
    count.append(
      node(
        "span",
        `读取 ${c.fetched ?? "—"} · 发布 ${c.written ?? "—"}`,
        "minor",
      ),
    );
    const action = node("td");
    action.append(button("查看", () => openDetail(job.job_id)));
    row.append(
      source,
      range,
      mode,
      status,
      count,
      node("td", formatTime(job.created_at), "date-label"),
      action,
    );
    $("job-rows").append(row);
  }
}
function renderCatalog() {
  $("source-catalog").replaceChildren();
  if (!state.profiles.length)
    $("source-catalog").append(node("p", "当前没有可用的来源配置。", "subtle"));
  for (const profile of state.profiles) {
    const section = node("section", undefined, "catalog-profile"),
      heading = node("div", undefined, "catalog-heading");
    heading.append(
      node("h3", profile.profile),
      node(
        "span",
        profile.enabled && profile.ready ? "配置就绪" : "未启用 / 未就绪",
        `tag ${profile.enabled && profile.ready ? "blue" : "neutral"}`,
      ),
      node(
        "span",
        `投影版本 ${profile.projection_revision || "baseline"}`,
        "subtle",
      ),
    );
    const wrap = node("div", undefined, "table-wrap"),
      table = node("table", undefined, "source-table"),
      head = node("tr");
    for (const label of ["来源接口", "允许方式", "日期参数语义", "来源状态"])
      head.append(node("th", label));
    const thead = node("thead");
    thead.append(head);
    const body = node("tbody");
    for (const item of profile.interfaces) {
      const row = node("tr");
      row.append(
        node("td", item.interface),
        node(
          "td",
          item.allowed_modes.map((m) => MODES[m] || m).join(" / ") || "—",
        ),
        node(
          "td",
          item.date_semantics === "discharge_date"
            ? "出院日期 · 已观察"
            : "未确认",
        ),
        node(
          "td",
          item.source_state === "partial_source"
            ? "部分窗口源受限"
            : "按目录允许",
        ),
      );
      body.append(row);
    }
    table.append(thead, body);
    wrap.append(table);
    section.append(heading, wrap);
    const disabled = Object.keys(profile.disabled_interfaces || {});
    if (disabled.length)
      section.append(node("p", `禁用来源：${disabled.join("、")}`, "subtle"));
    $("source-catalog").append(section);
  }
}
function showView(name) {
  for (const view of document.querySelectorAll(".view"))
    view.hidden = view.id !== `view-${name}`;
  for (const item of document.querySelectorAll("[data-view]"))
    item.classList.toggle("active", item.dataset.view === name);
  text(
    "breadcrumb",
    {
      tasks: "同步任务",
      sources: "来源目录",
      schedules: "自动同步设置",
      guide: "操作说明",
    }[name],
  );
}
function selectedProfile() {
  return state.profiles.find((p) => p.profile === $("task-profile").value);
}
function updateMode() {
  const mode = $("task-mode").value,
    publish = mode === "publish_only";
  $("date-fields").hidden = publish;
  for (const id of ["start-date", "end-date"]) {
    $(id).disabled = publish;
    $(id).required = !publish;
  }
  $("publish-field").hidden = mode !== "replay";
  const help = {
    dry: "仅读取源并记录任务审计，不写 raw / CDM。",
    replay: "抽取所选日期数据，按业务键写入 raw，不推进增量断点。",
    publish_only:
      "不调用 Caché。从所选来源的全部已有 raw 发布；指定名单时按名单限制。日期不参与筛选。",
  };
  text("mode-help", help[mode]);
  if (state.session?.features?.date_recovery_profiles?.includes($("task-profile").value))
    text("mode-help", mode === "publish_only"
      ? "不调用 Caché，仅发布已有 raw 中尚未确认发布的版本。"
      : mode === "replay"
        ? "按接口日期分别抽取与发布，保留成功单元；失败后可继续未完成部分，不推进断点。"
        : help[mode]);
  const cohort =
    state.session?.features?.cohort_references &&
    $("task-profile").value === "accepted_manual";
  $("cohort-options").hidden = !cohort;
  if (!cohort) {
    $("cohort-id").value = "";
    $("cohort-hash").value = "";
  }
  const allowed = (selectedProfile()?.interfaces || [])
    .filter((i) => i.allowed_modes.includes(mode))
    .map((i) => i.interface);
  state.selected = new Set(
    [...state.selected].filter((n) => allowed.includes(n)),
  );
  renderSourceOptions();
}
function renderSourceOptions() {
  const query = $("source-search").value.trim().toLowerCase(),
    mode = $("task-mode").value;
  const items = (selectedProfile()?.interfaces || []).filter(
    (i) =>
      i.allowed_modes.includes(mode) &&
      i.interface.toLowerCase().includes(query),
  );
  $("source-options").replaceChildren();
  for (const item of items) {
    const label = node("label", undefined, "source-option"),
      check = document.createElement("input");
    check.type = "checkbox";
    check.value = item.interface;
    check.checked = state.selected.has(item.interface);
    check.addEventListener("change", () => {
      if (check.checked) state.selected.add(item.interface);
      else state.selected.delete(item.interface);
      updateSelectionCount();
    });
    const title = node("span", item.interface);
    if (item.source_state === "partial_source")
      title.append(node("span", "部分源窗口失败限制仍保留", "minor"));
    label.append(check, title);
    $("source-options").append(label);
  }
  if (!items.length)
    $("source-options").append(node("p", "没有符合条件的来源。", "subtle"));
  updateSelectionCount();
}
function updateSelectionCount() {
  text("selected-count", state.selected.size);
}
async function openTask() {
  if (state.mutation) {
    renderConfirmation();
    return;
  }
  if (!canRun(state.session) || state.openingTask) return;
  const generation = state.generation;
  state.openingTask = true;
  try {
    const info = await readSession();
    if (!state.session || generation !== state.generation) return;
    updateSession(info);
    if (!canRun(state.session)) return;
    if (state.mutation) {
      renderConfirmation();
      return;
    }
    fillTaskForm();
  } catch (error) {
    if (state.session && generation === state.generation) refreshError(error);
  } finally {
    if (generation === state.generation) state.openingTask = false;
  }
}
function fillTaskForm() {
  $("task-form").reset();
  state.selected.clear();
  $("source-search").value = "";
  $("task-profile").replaceChildren();
  for (const profile of state.profiles.filter((p) => p.enabled && p.ready)) {
    const option = node("option", profile.profile);
    option.value = profile.profile;
    $("task-profile").append(option);
  }
  if (!$("task-profile").options.length) {
    message("当前没有启用且就绪的来源配置。", "warning");
    return;
  }
  if (
    state.profiles.some(
      (p) => p.profile === "accepted_manual" && p.enabled && p.ready,
    )
  )
    $("task-profile").value = "accepted_manual";
  for (const id of ["start-date", "end-date"]) {
    $(id).max = state.session.last_complete_date;
    $(id).value = state.session.last_complete_date;
  }
  text("task-error", "");
  updateMode();
  $("task-dialog").showModal();
}
function addDefinition(list, label, value) {
  list.append(node("dt", label), node("dd", value));
}
function reviewMutation(mutation) {
  if (state.mutation?.uncertain && state.mutation.action === "submit") {
    renderConfirmation();
    return;
  }
  mutation.actor_id = state.session?.actor_id;
  state.mutation = mutation;
  renderConfirmation();
}
function renderConfirmation() {
  const mutation = state.mutation;
  if (!mutation || !state.session) return;
  text("confirm-error", mutation.errorMessage || "");
  $("confirm-content").replaceChildren();
  text(
    "confirm-title",
    mutation.action === "submit"
      ? "核对后提交"
      : mutation.action === "retry"
        ? "确认重试任务"
        : "确认申请取消",
  );
  const list = node("dl", undefined, "confirm-list"),
    request = mutation.body;
  if (request) {
    addDefinition(list, "来源配置", request.profile);
    addDefinition(
      list,
      "执行方式",
      `${MODES[request.mode]}${request.mode === "replay" && request.publish ? " + CDM 发布" : ""}`,
    );
    addDefinition(list, "查询范围", requestWindow(request));
    const names = node("dd", request.interfaces.join("\n"), "confirm-sources");
    list.append(node("dt", `来源 ${request.interfaces.length} 个`), names);
    if (request.cohort_id) {
      addDefinition(list, "名单编号", request.cohort_id);
      addDefinition(list, "名单校验值", request.cohort_sha256);
    }
  } else addDefinition(list, "任务编号", mutation.id);
  $("confirm-content").append(
    list,
    node(
      "p",
      mutation.action === "cancel"
        ? "仅申请安全停止，不回滚或删除已提交数据。"
        : mutation.action === "retry"
          ? "继续同一任务的未完成单元，不创建替代任务。"
          : "仅提交手工任务，不创建定时计划。任务由现有 Worker 异步执行。",
      "notice info",
    ),
  );
  $("confirm-back").disabled = state.sending;
  $("confirm-close").disabled = state.sending;
  text("confirm-back", mutation.uncertain ? "返回列表核对" : "返回");
  text(
    "confirm-send",
    mutation.action === "submit" && mutation.uncertain
      ? "使用原幂等键核对"
      : mutation.action === "submit"
        ? "确认提交"
        : mutation.action === "retry"
          ? "确认重试"
          : "申请取消",
  );
  $("confirm-send").disabled = state.sending;
  if (mutation.action === "submit") {
    try {
      validatePendingSubmission(mutation, state.session, state.profiles);
      if (mutation.uncertain && !mutation.errorMessage)
        text(
          "confirm-error",
          "原请求结果仍待确认；完整范围如上，再次提交只使用原请求和原幂等键。请勿刷新页面。",
        );
    } catch (error) {
      $("confirm-send").disabled = true;
      text(
        "confirm-error",
        `${error.message} 原请求与幂等键已保留，不会另建任务。`,
      );
    }
  } else if (!canRun(state.session)) {
    $("confirm-send").disabled = true;
    text("confirm-error", "当前令牌仅可查看任务。");
  }
  if (!$("confirm-dialog").open) $("confirm-dialog").showModal();
}
async function sendMutation() {
  if (state.sending || !state.mutation) return;
  const mutation = state.mutation;
  if (mutation.action === "submit") {
    try {
      validatePendingSubmission(mutation, state.session, state.profiles);
    } catch {
      renderConfirmation();
      return;
    }
  } else if (!canRun(state.session)) return;
  const generation = state.generation;
  state.sending = true;
  $("confirm-send").disabled = true;
  $("confirm-back").disabled = true;
  $("confirm-close").disabled = true;
  mutation.errorMessage = "";
  text("confirm-error", "");
  const wasUncertain = Boolean(mutation.uncertain);
  // 在 POST 尚未返回时会话也可能失效；此时同样不能遗失该请求。
  if (mutation.action === "submit") mutation.uncertain = true;
  try {
    const job = await api(
      mutation.action === "submit"
        ? "/v1/jobs"
        : `/v1/jobs/${encodeURIComponent(mutation.id)}/${mutation.action}`,
      { method: "POST", body: mutation.body, key: mutation.key },
    );
    state.mutation = null;
    if (!state.session || generation !== state.generation) return;
    $("confirm-dialog").close();
    $("task-dialog").close();
    message(
      mutation.action === "cancel"
        ? "取消请求已记录，请以任务最终状态为准。"
        : "任务已受理。请在执行明细中查看真实结果。",
      "success",
    );
    await refresh();
    await openDetail(job.job_id);
  } catch (error) {
    // POST 结果未知时保留完整请求与原幂等键，不自动换键或重复提交。
    mutation.uncertain = wasUncertain || !error.status || error.status >= 500;
    if (
      error.status === 401 &&
      error.generation === state.generation &&
      state.session
    ) {
      refreshError(error);
      return;
    }
    if (!state.session || generation !== state.generation) return;
    mutation.errorMessage = mutation.uncertain
      ? mutation.action === "submit"
        ? "提交结果待确认。请先查看任务列表；再次点击将使用相同请求和幂等键核对，不新建替代任务。刷新页面会丢失此键，请勿刷新。"
        : "操作结果待确认，请关闭后先刷新原任务核对状态，不要连续重试。"
      : failureText(error);
    text("confirm-error", mutation.errorMessage);
    if (mutation.uncertain && mutation.action === "submit")
      text("confirm-send", "使用原幂等键核对");
    $("confirm-back").disabled = false;
    $("confirm-close").disabled = false;
    if (mutation.uncertain && mutation.action === "submit") {
      text("confirm-back", "返回列表核对");
      message(
        "上次提交结果待确认。可查看列表；点击“新建任务”将返回同一请求，使用原幂等键核对。请勿刷新页面。",
        "warning",
      );
    }
    if (mutation.uncertain && mutation.action !== "submit")
      $("confirm-send").disabled = true;
  } finally {
    state.sending = false;
    if (state.mutation?.action === "submit" && $("confirm-dialog").open)
      renderConfirmation();
    else if (!state.mutation?.uncertain) $("confirm-send").disabled = false;
  }
}
function closeConfirm() {
  if (state.sending) return;
  const keep = state.mutation?.uncertain && state.mutation.action === "submit";
  if (!keep) state.mutation = null;
  $("confirm-dialog").close();
  if (keep) $("task-dialog").close();
}
async function openDetail(id) {
  state.detail = id;
  $("detail-content").replaceChildren(node("p", "正在读取执行明细…", "subtle"));
  if (!$("detail-dialog").open) $("detail-dialog").showModal();
  await loadDetail(id);
}
async function loadDetail(id) {
  const generation = state.generation;
  $("detail-refresh").disabled = true;
  try {
    const job = await api(`/v1/jobs/${encodeURIComponent(id)}`);
    if (state.detail === id && state.session && generation === state.generation)
      renderDetail(job);
  } catch (error) {
    if (
      state.session &&
      generation === state.generation &&
      error.status === 401
    ) {
      refreshError(error);
    } else if (
      state.session &&
      generation === state.generation &&
      state.detail === id
    ) {
      $("detail-content").prepend(
        node("p", `${failureText(error)} 当前详情未更新。`, "notice error"),
      );
    }
  } finally {
    $("detail-refresh").disabled = false;
  }
}
function renderDetail(job) {
  const root = $("detail-content"),
    request = job.request || {},
    overview = node("div", undefined, "detail-overview");
  root.replaceChildren();
  const title = node("div");
  title.append(badge(job.status), node("div", job.job_id, "mono"));
  const actions = node("div", undefined, "detail-actions");
  for (const action of actionsFor(job, state.session))
    actions.append(
      button(
        action === "retry" ? "重试未完成单元" : "申请取消",
        () => reviewMutation({ action, id: job.job_id }),
        "secondary",
      ),
    );
  overview.append(title, actions);
  root.append(overview);
  root.append(
    node(
      "p",
      `${request.profile || "—"} · ${MODES[request.mode] || request.mode} · ${requestWindow(request)}`,
      "subtle",
    ),
  );
  root.append(node("p", (request.interfaces || []).join("、"), "subtle"));
  if (request.cohort_id)
    root.append(node("p", `名单引用 ${request.cohort_id}`, "mono"));
  if (job.status === "recovery_required")
    root.append(
      node(
        "p",
        "需管理员核对执行进程、锁及批次提交状态；此处不提供强制重试。",
        "notice warning",
      ),
    );
  if (job.cancel_requested)
    root.append(
      node("p", "取消请求已记录，等待工作程序安全停止。", "notice warning"),
    );
  const grid = node("div", undefined, "detail-grid"),
    counts = job.counts || {};
  for (const [label, value] of [
    ["执行单元", taskProgress(job)],
    ["读取行数", counts.fetched ?? "—"],
    ["发布写入", counts.written ?? "—"],
    ["新增", counts.inserted ?? "—"],
    ["更新", counts.updated ?? "—"],
    ["不变", counts.unchanged ?? "—"],
  ]) {
    const item = node("div");
    item.append(node("span", label), node("strong", value));
    grid.append(item);
  }
  root.append(grid);
  if (Object.keys(job.error || {}).length)
    root.append(
      node("pre", JSON.stringify(job.error, null, 2), "detail-error"),
    );
  const table = node("table", undefined, "detail-units"),
    thead = node("thead"),
    head = node("tr"),
    body = node("tbody");
  for (const label of ["来源 / 日期", "阶段", "状态", "结果 / 受控错误"])
    head.append(node("th", label));
  thead.append(head);
  for (const unit of job.units || []) {
    const row = node("tr"),
      name = node("td");
    name.append(
      node("div", unit.interface_name),
      node("span", unit.source_date || "已有 raw", "minor"),
    );
    const status = node("td");
    status.append(badge(unit.status));
    const result = node("td"),
      r = unit.result || {},
      c = r.counts || {};
    result.append(
      node(
        "div",
        unit.phase === "publish"
          ? `选中 ${r.selected ?? c.selected ?? "—"} · 写入 ${r.written ?? c.written ?? "—"}`
          : `读取 ${c.fetched ?? "—"} · 新增 ${c.inserted ?? "—"} · 更新 ${c.updated ?? "—"} · 不变 ${c.unchanged ?? "—"}`,
        "progress",
      ),
    );
    if (r.rows_scanned !== undefined)
      result.append(
        node(
          "span",
          `扫描 ${r.rows_scanned} · 范围外 ${r.rows_excluded ?? 0}`,
          "minor",
        ),
      );
    const errorText = unitErrorText(unit);
    if (errorText) result.append(node("div", errorText, "error-text"));
    if (unit.execution_attempts !== undefined)
      result.append(node("div", `本单元执行 ${unit.execution_attempts} 次${unit.retry_at ? ` · 最早自动重试 ${formatTime(unit.retry_at)}` : ""}`, "minor"));
    if (r.confirmed_after_recovery)
      result.append(node("div", `从提交回执恢复确认 ${r.confirmed_after_recovery} 行`, "minor"));
    if (r.source_limited)
      result.append(node("span", "源受限：不能据此判断临床缺失", "minor"));
    row.append(
      name,
      node("td", unit.phase === "publish" ? "CDM 发布" : "源读取"),
      status,
      result,
    );
    body.append(row);
  }
  table.append(thead, body);
  const wrap = node("div", undefined, "table-wrap");
  wrap.append(table);
  root.append(wrap);
  if (!(job.units || []).length)
    root.append(node("p", "暂无执行单元。", "subtle"));
}

const schedulePanel = createSchedulePanel({
  api,
  session: () => state.session,
  profiles: () => state.profiles,
  generation: () => state.generation,
  report: message,
  unauthorized: refreshError,
  refresh,
});

$("connect-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("connect-submit").disabled = true;
  text("connect-error", "");
  state.token = $("token-input").value.trim();
  $("token-input").value = "";
  try {
    const [session, catalog] = await Promise.all([
      readSession(),
      api("/v1/interfaces"),
    ]);
    updateSession(session);
    state.profiles = catalog.profiles;
    $("disconnect").hidden = false;
    $("refresh").disabled = false;
    renderCatalog();
    $("connect-dialog").close();
    message("");
    await refresh();
    if (state.session) schedulePanel.onLogin();
    if (state.session && state.mutation) renderConfirmation();
  } catch (error) {
    clearSession();
    text("connect-error", failureText(error));
  } finally {
    $("connect-submit").disabled = false;
  }
});
$("disconnect").addEventListener("click", () => {
  clearSession();
  message("");
  $("connect-dialog").showModal();
});
$("refresh").addEventListener("click", () => {
  message("");
  refresh();
});
$("detail-refresh").addEventListener("click", () => {
  if (state.detail) loadDetail(state.detail);
});
$("create-task").addEventListener("click", openTask);
$("job-search").addEventListener("input", renderJobs);
$("job-filter").addEventListener("change", renderJobs);
$("source-search").addEventListener("input", renderSourceOptions);
$("task-profile").addEventListener("change", () => {
  state.selected.clear();
  updateMode();
});
$("task-mode").addEventListener("change", updateMode);
$("select-all").addEventListener("click", () => {
  const items = [
    ...$("source-options").querySelectorAll("input[type=checkbox]"),
  ];
  const selected = items.length > 0 && items.every((i) => i.checked);
  for (const item of items) {
    if (selected) state.selected.delete(item.value);
    else state.selected.add(item.value);
  }
  renderSourceOptions();
});
$("task-form").addEventListener("submit", (event) => {
  event.preventDefault();
  text("task-error", "");
  try {
    const body = buildRequest(
      {
        profile: $("task-profile").value,
        mode: $("task-mode").value,
        interfaces: [...state.selected],
        publish: $("task-publish").checked,
        start_date: $("start-date").value,
        end_date: $("end-date").value,
        cohort_id: $("cohort-id").value,
        cohort_sha256: $("cohort-hash").value,
      },
      state.session,
      state.profiles,
    );
    reviewMutation({
      action: "submit",
      body,
      key: `manage-${crypto.randomUUID()}`,
    });
  } catch (error) {
    text("task-error", error.message);
  }
});
$("confirm-send").addEventListener("click", sendMutation);
$("confirm-back").addEventListener("click", closeConfirm);
$("confirm-close").addEventListener("click", closeConfirm);
$("confirm-dialog").addEventListener("cancel", (event) => {
  event.preventDefault();
  closeConfirm();
});
$("connect-dialog").addEventListener("cancel", (event) =>
  event.preventDefault(),
);
$("detail-dialog").addEventListener("close", () => {
  state.detail = null;
});
for (const item of document.querySelectorAll("[data-view]"))
  item.addEventListener("click", () => showView(item.dataset.view));
for (const item of document.querySelectorAll("[data-close]"))
  item.addEventListener("click", () => $(item.dataset.close).close());
window.addEventListener("beforeunload", (event) => {
  if (
    state.mutation?.uncertain ||
    state.sending ||
    schedulePanel.hasPendingWork()
  ) {
    event.preventDefault();
    event.returnValue = "";
  }
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(() => {
  if (!document.hidden && !state.sending) refresh();
}, 10000);
renderJobs();
$("connect-dialog").showModal();
