// 无 DOM、无驱动的请求与显示规则，便于在离线环境验证。
export const STATES = {
  queued: ["排队中", "neutral"],
  running: ["执行中", "blue"],
  succeeded: ["已完成", "green"],
  completed_with_source_limitations: ["已完成 · 源受限", "amber"],
  recovery_required: ["待人工恢复", "amber"],
  failed: ["执行失败", "red"],
  cancelled: ["已取消", "neutral"],
  source_limited: ["源受限", "amber"],
};
export const MODES = {
  dry: "预检读取",
  replay: "抽取数据",
  publish_only: "发布已有数据",
  incremental: "增量任务",
};
export function statusInfo(value) {
  return STATES[value] || ["未知状态", "neutral"];
}
export function canRun(session) {
  return Boolean(session?.permissions?.includes("run"));
}
export function canPlan(session) {
  return Boolean(
    session?.permissions?.includes("schedule") &&
      session.features?.schedule_drafts,
  );
}
export function buildScheduleDraft(form, session, profiles) {
  if (!canPlan(session))
    throw new Error("当前身份或服务版本不支持保存计划草稿。");
  if (!["daily", "weekly"].includes(form.frequency))
    throw new Error("请选择每日或每周计划。");
  if (!/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(form.local_time))
    throw new Error("请选择有效的执行时间。");
  if (
    !Number.isInteger(form.window_days) ||
    form.window_days < 1 ||
    form.window_days > (form.frequency === "daily" ? 7 : 60)
  )
    throw new Error("每日回看支持 1–7 天，每周回看支持 1–60 天。");
  if (
    form.frequency === "weekly" &&
    (!Number.isInteger(form.weekday) || form.weekday < 0 || form.weekday > 6)
  )
    throw new Error("请选择每周执行星期。");
  const request = buildRequest(
    {
      profile: form.profile,
      interfaces: form.interfaces,
      mode: "replay",
      publish: true,
      start_date: session.last_complete_date,
      end_date: session.last_complete_date,
    },
    session,
    profiles,
  );
  const result = {
    request: {
      profile: request.profile,
      interfaces: request.interfaces,
      mode: "replay",
      publish: true,
    },
    frequency: form.frequency,
    local_time: form.local_time,
    window_days: form.window_days,
    timezone: "Asia/Shanghai",
  };
  if (form.frequency === "weekly") result.weekday = form.weekday;
  return result;
}
export function actionsFor(job, session) {
  if (!canRun(session) || job?.source !== "manual") return [];
  if (["failed", "cancelled"].includes(job.status)) return ["retry"];
  if (["queued", "running"].includes(job.status) && !job.cancel_requested)
    return ["cancel"];
  return [];
}
export function summarize(jobs) {
  return {
    total: jobs.length,
    active: jobs.filter((j) => ["queued", "running"].includes(j.status)).length,
    done: jobs.filter((j) =>
      ["succeeded", "completed_with_source_limitations"].includes(j.status),
    ).length,
    attention: jobs.filter((j) =>
      ["failed", "recovery_required"].includes(j.status),
    ).length,
  };
}
export function filterJobs(jobs, search, filter) {
  const query = search.trim().toLowerCase();
  return jobs.filter((job) => {
    const matches =
      filter === "all" ||
      job.status === filter ||
      (filter === "active" && ["queued", "running"].includes(job.status)) ||
      (filter === "attention" &&
        ["failed", "recovery_required"].includes(job.status));
    return (
      matches &&
      `${job.job_id} ${(job.request?.interfaces || []).join(" ")}`
        .toLowerCase()
        .includes(query)
    );
  });
}
function validDay(value) {
  return (
    /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    value >= "1900-01-01" &&
    Number.isFinite(Date.parse(value)) &&
    new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value
  );
}
export function buildRequest(form, session, profiles) {
  if (!canRun(session)) throw new Error("当前令牌仅可查看任务。");
  const profile = profiles.find(
    (p) => p.profile === form.profile && p.enabled && p.ready,
  );
  if (!profile) throw new Error("来源配置尚未启用或未就绪。");
  if (!["dry", "replay", "publish_only"].includes(form.mode))
    throw new Error("请选择手工执行方式。");
  const interfaces = [...new Set(form.interfaces)].sort();
  if (
    !interfaces.length ||
    interfaces.some(
      (name) =>
        !profile.interfaces.some(
          (i) => i.interface === name && i.allowed_modes.includes(form.mode),
        ),
    )
  ) {
    throw new Error("至少选择一个当前配置允许的来源。");
  }
  const result = {
    profile: form.profile,
    interfaces,
    mode: form.mode,
    publish:
      form.mode === "publish_only" || (form.mode === "replay" && form.publish),
  };
  if (session.features?.date_recovery_profiles?.includes(form.profile) && !form.cohort_id?.trim())
    result.plan_version = 2;
  if (form.mode !== "publish_only") {
    if (!validDay(form.start_date) || !validDay(form.end_date))
      throw new Error("请填写有效的接口查询日期。");
    const days =
      (Date.parse(form.end_date) - Date.parse(form.start_date)) / 86400000 + 1;
    if (
      days < 1 ||
      days > session.max_manual_days ||
      form.end_date > session.last_complete_date
    ) {
      throw new Error(
        `单次最多 ${session.max_manual_days} 天，不含上海日期的当天；最晚 ${session.last_complete_date}。`,
      );
    }
    result.start_date = form.start_date;
    result.end_date = form.end_date;
  }
  const id = (form.cohort_id || "").trim(),
    hash = (form.cohort_sha256 || "").trim();
  if (id || hash) {
    if (
      !session.features?.cohort_references ||
      result.profile !== "accepted_manual" ||
      !/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(
        id,
      ) ||
      !/^[a-f0-9]{64}$/.test(hash)
    ) {
      throw new Error(
        "名单引用需当前配置支持，并填写完整的小写 UUID 和 SHA256。",
      );
    }
    result.cohort_id = id;
    result.cohort_sha256 = hash;
  }
  return result;
}
export function validatePendingSubmission(mutation, session, profiles) {
  if (!session) throw new Error("请重新连接后核对待确认请求。");
  if (mutation.actor_id !== session.actor_id)
    throw new Error("待确认请求属于原操作身份，请使用原身份连接后核对。");
  return buildRequest(mutation.body, session, profiles);
}
export function unitErrorText(unit) {
  // Worker 的受控错误位于 result；旧版 error 只作为缺失字段的回退。
  const values = { ...(unit.error || {}), ...(unit.result || {}) };
  return [
    "code",
    "location",
    "error_kind",
    "error_location",
    "sqlstate",
    "native",
    "category",
    "retry_policy",
    "failure_scope",
  ]
    .filter((key) => {
      const value = values[key];
      if (key === "native")
        return Number.isSafeInteger(value) && Math.abs(value) <= 999999;
      return (
        typeof value === "string" &&
        (key === "sqlstate"
          ? /^[0-9A-Z]{5}$/
          : /^[a-z][a-z0-9_.:-]{0,127}$/
        ).test(value)
      );
    })
    .map((key) => `${key}=${values[key]}`)
    .join(" · ");
}
export function requestWindow(request) {
  return request?.mode === "publish_only"
    ? "已有 raw · 无日期筛选"
    : `${request?.start_date || "—"} → ${request?.end_date || "—"}`;
}
export function taskProgress(job) {
  const c = job.counts || {};
  const r = job.request || {},
    days =
      r.mode === "publish_only"
        ? 0
        : Math.max(
            0,
            (Date.parse(r.end_date) - Date.parse(r.start_date)) / 86400000 + 1,
          );
  const total =
    job.units?.length ??
    c.units_total ??
    (r.interfaces?.length || 0) *
      (r.plan_version === 2 && days > 0
        ? days * (r.publish ? 2 : 1)
        : (Number.isFinite(days) ? days : 0) + (r.publish ? 1 : 0));
  const done = job.units
    ? job.units.filter((u) =>
        ["succeeded", "source_limited"].includes(u.status),
      ).length
    : (c.units_completed ??
      (["succeeded", "completed_with_source_limitations"].includes(job.status)
        ? total
        : job.status === "queued"
          ? 0
          : null));
  return done === null ? `${total} 个单元` : `${done} / ${total} 单元`;
}
export function formatTime(value) {
  const date = new Date(value);
  if (!value || !Number.isFinite(date.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}
