import { canPlan, buildScheduleDraft, formatTime } from "./model.mjs";

// 草稿控制与任务提交分开，不提供任何 enable、执行或定时器操作。
export function createSchedulePanel({
  api,
  session,
  profiles,
  generation,
  report,
  unauthorized,
  refresh,
}) {
  const $ = (id) => document.getElementById(id);
  const state = {
    rows: [],
    selected: new Set(),
    editing: null,
    pending: null,
    sending: false,
    lastConflict: null,
  };
  const node = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  };
  const weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
  const timeLabel = (c) =>
    `${c.frequency === "weekly" ? weekdays[c.weekday] + " " : "每天 "}${c.local_time}`;
  function render(rows = state.rows) {
    state.rows = rows;
    $("schedule-rows").replaceChildren();
    $("schedule-count").textContent = rows.length;
    $("schedule-empty").hidden = rows.length > 0;
    $("create-schedule").disabled = !canPlan(session());
    $("refresh-schedules").disabled = !session();
    renderConflictHistory();
    $("schedule-permission").textContent = !session()
      ? "连接后查看权限与计划。"
      : canPlan(session())
        ? "可保存禁用计划；当前页面没有启用操作。"
        : "仅可查看。保存草稿需要计划管理权限及支持此功能的服务版本。";
    for (const row of rows) {
      const c = row.config,
        tr = node("tr"),
        title = node("td"),
        status = node("td");
      title.append(
        node(
          "div",
          c.frequency === "daily" ? "每日同步" : "每周回看",
          "job-source",
        ),
        node("div", row.schedule_id, "mono"),
      );
      status.append(
        node(
          "span",
          row.enabled ? "已启用 · 只读显示" : "已禁用",
          `tag ${row.enabled ? "amber" : "neutral"}`,
        ),
        node(
          "span",
          row.enabled
            ? `下次 ${formatTime(row.next_fire_at)}`
            : "无下次执行时间",
          "minor",
        ),
      );
      const names = node("td");
      names.append(
        node("div", `${c.request.interfaces.length} 个接口`),
        node("span", c.request.interfaces.join("、"), "minor"),
      );
      const actions = node("td");
      if (!row.enabled && canPlan(session())) {
        const b = node("button", "编辑", "text-button");
        b.type = "button";
        b.addEventListener("click", () => open(row));
        actions.append(b);
      }
      tr.append(
        title,
        node("td", timeLabel(c), "date-label"),
        node("td", `最近 ${c.window_days} 个完整日`),
        names,
        status,
        actions,
      );
      $("schedule-rows").append(tr);
    }
  }
  function frequencyChanged(reset = false) {
    const weekly = $("schedule-frequency").value === "weekly";
    $("schedule-weekday-field").hidden = !weekly;
    $("schedule-days").max = weekly ? "60" : "7";
    if (reset) $("schedule-days").value = weekly ? "60" : "1";
    $("schedule-window-help").textContent = weekly
      ? "每周回看支持 1–60 天，默认 60 天；保存不代表已获自动执行批准。"
      : "每日同步支持 1–7 天，默认取昨天，不包含当天。";
  }
  function sourceOptions() {
    const profile = profiles().find(
        (p) => p.profile === $("schedule-profile").value,
      ),
      query = $("schedule-search").value.trim().toLowerCase();
    const available = (profile?.interfaces || []).filter((i) =>
      i.allowed_modes.includes("replay"),
    );
    state.selected = new Set(
      [...state.selected].filter((n) =>
        available.some((i) => i.interface === n),
      ),
    );
    $("schedule-source-options").replaceChildren();
    for (const item of available.filter((i) =>
      i.interface.toLowerCase().includes(query),
    )) {
      const label = node("label", undefined, "source-option"),
        check = node("input");
      check.type = "checkbox";
      check.value = item.interface;
      check.checked = state.selected.has(item.interface);
      check.addEventListener("change", () => {
        if (check.checked) state.selected.add(item.interface);
        else state.selected.delete(item.interface);
        $("schedule-selected-count").textContent = state.selected.size;
      });
      const title = node("span", item.interface);
      if (!item.scheduled_approved)
        title.append(
          node("span", "尚未批准自动执行 · 可保存禁用草稿", "minor"),
        );
      label.append(check, title);
      $("schedule-source-options").append(label);
    }
    $("schedule-selected-count").textContent = state.selected.size;
  }
  function open(row = null) {
    if (state.pending) {
      confirm();
      return;
    }
    if (!canPlan(session()) || row?.enabled) return;
    state.editing = row;
    $("schedule-form").reset();
    $("schedule-form-error").textContent = "";
    $("schedule-search").value = "";
    $("schedule-profile").replaceChildren();
    for (const p of profiles().filter((p) => p.enabled && p.ready)) {
      const o = node("option", p.profile);
      o.value = p.profile;
      $("schedule-profile").append(o);
    }
    if (!$("schedule-profile").options.length) {
      report("当前没有可配置的来源。", "warning");
      return;
    }
    if (row) $("schedule-profile").value = row.config.request.profile;
    else if (
      profiles().some(
        (p) => p.profile === "accepted_manual" && p.enabled && p.ready,
      )
    )
      $("schedule-profile").value = "accepted_manual";
    $("schedule-title").textContent = row ? "编辑禁用计划" : "新建计划";
    if (row) {
      const c = row.config;
      $("schedule-frequency").value = c.frequency;
      $("schedule-time").value = c.local_time;
      $("schedule-days").value = c.window_days;
      $("schedule-weekday").value = c.weekday ?? 0;
    }
    state.selected = new Set(row?.config.request.interfaces || []);
    frequencyChanged();
    sourceOptions();
    $("schedule-dialog").showModal();
  }
  function validatePending() {
    if (state.pending.actor !== session()?.actor_id)
      throw new Error("请使用原操作身份核对待确认配置。");
    const c = state.pending.body.config;
    buildScheduleDraft(
      { ...c, profile: c.request.profile, interfaces: c.request.interfaces },
      session(),
      profiles(),
    );
  }
  function confirm() {
    if (!state.pending || !session()) return;
    const c = state.pending.body.config,
      dl = node("dl", undefined, "confirm-list");
    for (const [label, value] of [
      ["计划类型", c.frequency === "daily" ? "每日同步" : "每周回看"],
      ["上海时间", timeLabel(c)],
      ["回看天数", `${c.window_days} 个完整日（排除当天）`],
      ["来源配置", c.request.profile],
      ["接口选择", c.request.interfaces.join("、")],
      ["保存状态", "已禁用 · 不生成任务"],
    ])
      dl.append(node("dt", label), node("dd", value));
    $("schedule-confirm-content").replaceChildren(dl);
    $("schedule-save-error").textContent = state.pending.error || "";
    $("save-schedule").disabled = state.sending;
    $("save-schedule").hidden = Boolean(state.pending.conflict);
    $("schedule-conflict").hidden = !state.pending.conflict;
    $("reload-latest-schedule").hidden = !state.pending.conflict;
    $("reload-latest-schedule").disabled = state.sending;
    $("accept-latest-schedule").hidden = !state.pending.conflict;
    $("accept-latest-schedule").disabled =
      state.sending ||
      !state.pending.latest ||
      state.pending.actor !== session()?.actor_id;
    $("edit-latest-schedule").hidden = !state.pending.conflict;
    $("edit-latest-schedule").disabled =
      state.sending ||
      !state.pending.latest ||
      state.pending.latest.enabled ||
      !canPlan(session()) ||
      state.pending.actor !== session()?.actor_id;
    if (state.pending.conflict) {
      dl.prepend(
        node("dt", "请求版本"),
        node("dd", state.pending.body.version ?? "首次保存"),
      );
      $("save-schedule").disabled = true;
      $("schedule-latest").replaceChildren();
      if (state.pending.latest)
        $("schedule-latest").append(planSummary(state.pending.latest));
      else
        $("schedule-latest").append(
          node("p", "最新计划尚未读取成功，原请求仍保留。", "subtle"),
        );
    }
    $("schedule-back").disabled = state.sending;
    $("close-schedule-confirm").disabled = state.sending;
    try {
      validatePending();
    } catch (e) {
      $("schedule-save-error").textContent = e.message;
      $("save-schedule").disabled = true;
    }
    if (!$("schedule-confirm").open) $("schedule-confirm").showModal();
  }
  async function save() {
    if (state.sending || !state.pending || state.pending.conflict) return;
    try {
      validatePending();
    } catch {
      confirm();
      return;
    }
    const p = state.pending,
      epoch = generation(),
      prior = p.uncertain;
    state.sending = true;
    p.uncertain = true;
    p.error = "";
    confirm();
    try {
      const result = await api(
        `/v1/schedule-drafts/${encodeURIComponent(p.id)}`,
        { method: "PUT", body: p.body },
      );
      if (result.enabled !== false || result.next_fire_at !== null)
        throw new Error("unexpected_state");
      state.pending = null;
      if (!session() || epoch !== generation()) return;
      $("schedule-confirm").close();
      $("schedule-dialog").close();
      report("计划已保存，状态为禁用；未创建同步任务。", "success");
      await refresh();
    } catch (error) {
      p.uncertain = prior || !error.status || error.status >= 500;
      if (error.status === 401) {
        unauthorized(error);
        return;
      }
      if (error.status === 409) {
        p.conflict = true;
        p.error = "计划发生冲突，正在只读获取最新版本；请核对后选择后续操作。";
        await readLatest(p, epoch);
        return;
      }
      p.error = p.uncertain
        ? "保存结果待确认。再次保存将沿用原编号与配置，不创建另一条计划；请勿刷新页面。"
        : "保存未通过，请检查权限、时间、天数与接口配置。";
    } finally {
      state.sending = false;
      if (session() && state.pending && $("schedule-confirm").open) confirm();
    }
  }
  function back() {
    if (state.sending) return;
    const keep = state.pending?.uncertain || state.pending?.conflict;
    if (!keep) state.pending = null;
    $("schedule-confirm").close();
    if (keep) {
      $("schedule-dialog").close();
      report(
        state.pending.conflict
          ? "计划存在版本冲突。点击新建或编辑可回到最新版本核对。"
          : "计划保存结果待确认。点击新建或编辑会回到原配置核对。",
        "warning",
      );
    }
  }
  function planSummary(row) {
    const c = row.config,
      dl = node("dl", undefined, "confirm-list");
    for (const [label, value] of [
      ["计划编号", row.schedule_id],
      ["版本", row.version],
      ["上海时间", timeLabel(c)],
      ["回看天数", c.window_days],
      ["接口选择", c.request.interfaces.join("、")],
      ["状态", row.enabled ? "已启用（仅可保留服务器版本）" : "已禁用"],
    ])
      dl.append(node("dt", label), node("dd", value));
    return dl;
  }
  async function readLatest(p, epoch) {
    try {
      const row = await api(`/v1/schedules/${encodeURIComponent(p.id)}`);
      if (!session() || epoch !== generation() || state.pending !== p) return;
      p.latest = row;
      p.error =
        "版本冲突已核对：原请求未被自动覆盖。请保留服务器版本，或载入最新禁用版本编辑。";
    } catch (error) {
      if (error.status === 401) {
        unauthorized(error);
        return;
      }
      if (epoch === generation() && state.pending === p)
        p.error = "读取最新计划失败，请重试只读核对；原请求仍保留。";
    }
  }
  function renderConflictHistory() {
    const item = state.lastConflict,
      visible = item && session()?.actor_id === item.actor;
    $("schedule-conflict-review").hidden = !visible;
    $("schedule-conflict-review-content").replaceChildren();
    if (visible) {
      $("schedule-conflict-review-content").append(
        node("h3", "原请求"),
        planSummary({
          schedule_id: item.id,
          version: item.body.version ?? "首次保存",
          enabled: false,
          config: item.body.config,
        }),
        node("h3", "核对时的服务器版本"),
        planSummary(item.latest),
      );
    }
  }
  function resolveConflict(edit) {
    const p = state.pending;
    if (
      state.sending ||
      !p?.conflict ||
      !p.latest ||
      p.actor !== session()?.actor_id
    )
      return;
    if (edit && (!canPlan(session()) || p.latest.enabled)) return;
    state.lastConflict = structuredClone(p);
    state.pending = null;
    $("schedule-confirm").close();
    $("schedule-dialog").close();
    renderConflictHistory();
    if (edit) open(p.latest);
    else {
      report(
        "已保留服务器当前版本，原请求核对信息仍可查看；没有覆盖或新建计划。",
        "info",
      );
      refresh();
    }
  }
  $("reload-latest-schedule").addEventListener("click", async () => {
    const p = state.pending;
    if (state.sending || !p?.conflict) return;
    state.sending = true;
    confirm();
    try {
      await readLatest(p, generation());
    } finally {
      state.sending = false;
      if (session() && state.pending === p) confirm();
    }
  });
  $("accept-latest-schedule").addEventListener("click", () =>
    resolveConflict(false),
  );
  $("edit-latest-schedule").addEventListener("click", () =>
    resolveConflict(true),
  );
  $("create-schedule").addEventListener("click", () => open());
  $("refresh-schedules").addEventListener("click", refresh);
  $("schedule-frequency").addEventListener("change", () =>
    frequencyChanged(true),
  );
  $("schedule-profile").addEventListener("change", () => {
    state.selected.clear();
    sourceOptions();
  });
  $("schedule-search").addEventListener("input", sourceOptions);
  $("schedule-select-all").addEventListener("click", () => {
    const items = [...$("schedule-source-options").querySelectorAll("input")],
      all = items.length && items.every((i) => i.checked);
    for (const i of items) {
      if (all) state.selected.delete(i.value);
      else state.selected.add(i.value);
    }
    sourceOptions();
  });
  for (const id of ["close-schedule", "cancel-schedule"])
    $(id).addEventListener("click", () => $("schedule-dialog").close());
  for (const id of ["close-schedule-confirm", "schedule-back"])
    $(id).addEventListener("click", back);
  $("schedule-confirm").addEventListener("cancel", (e) => {
    e.preventDefault();
    back();
  });
  $("save-schedule").addEventListener("click", save);
  $("schedule-form").addEventListener("submit", (e) => {
    e.preventDefault();
    try {
      const config = buildScheduleDraft(
        {
          profile: $("schedule-profile").value,
          interfaces: [...state.selected],
          frequency: $("schedule-frequency").value,
          local_time: $("schedule-time").value,
          window_days: Number($("schedule-days").value),
          weekday: Number($("schedule-weekday").value),
        },
        session(),
        profiles(),
      );
      state.pending = {
        id: state.editing?.schedule_id || crypto.randomUUID(),
        actor: session().actor_id,
        body: { version: state.editing?.version ?? null, config },
      };
      confirm();
    } catch (error) {
      $("schedule-form-error").textContent = error.message;
    }
  });
  return {
    render,
    onLogin() {
      render();
      if (state.pending) confirm();
    },
    clear() {
      if (!state.pending?.uncertain && !state.pending?.conflict)
        state.pending = null;
      state.rows = [];
      state.selected.clear();
      $("schedule-dialog").close();
      $("schedule-confirm").close();
      $("schedule-confirm-content").replaceChildren();
      render();
    },
    hasPendingWork() {
      return Boolean(
        state.pending?.uncertain || state.pending?.conflict || state.sending,
      );
    },
  };
}
