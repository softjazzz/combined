"""逐句审核和签署。只使用服务端的版本、病例权限、签署资格和核验状态。"""

import os

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from ...schemas.mdt_material import GenerateRequest
from .. import doctor_case_scope
from ..case_material_snapshot import fingerprint
from . import context, review_blocks, review_evidence
from .access import history_only, reauthorize, review_enabled
from .handoff import attending, grants
from .length import blocks
from .repository import _scope, as_json, audit, request_key
from .validation import _verify, has_unverified_hard_issues, material_has_directive, resolve_references

# 任务进度仅发起人可见。单稿授权不扩展到同一病例其他版本，也不能越过来源及三键。
_VISIBLE = """
    source_id=:source_id AND source_binding=:binding
    AND institute_id=:institute_id AND patient_id=:patient_id AND visit_id=:visit_id
    AND (created_by=:actor_id
         OR (status IN ('draft','reviewed','archived')
             AND (:director OR material_id=ANY(CAST(:review_ids AS varchar[]))))
         OR (status IN ('reviewed','archived') AND material_id=ANY(CAST(:view_ids AS varchar[]))))
"""
_FIRST = """
    SELECT operator,created_at,payload_json FROM qc.mdt_material_event
    WHERE material_id=:id AND event_type='first_review' ORDER BY created_at LIMIT 1
"""
_ACCEPTED = {"verified", "confirmed_by_doctor", "edited_by_doctor"}


def validated_inputs(case, row):
    body = GenerateRequest.model_validate(row["inputs_json"])
    if (
        any(case[key] != getattr(body, key) for key in case)
        or row["dedup_key"]
        != request_key(
            row["created_by"],
            row["source_id"],
            row["source_binding"],
            row["inputs_json"],
        )
        or row["source_content_hash"] != body.source_content_hash
    ):
        raise HTTPException(409, "mdt_source_changed")
    return body


def _critic_hints(row, *, outdated: bool) -> list[dict]:
    """仅当 Critic 显式处于 assist 模式且草稿未偏离生成版本时透出非阻断风险提示；off/shadow 严格为空。"""
    if outdated or row.get("status") != "draft":
        return []
    info = row.get("model_info_json")
    if not isinstance(info, dict):
        return []
    report = info.get("critic_shadow")
    if not isinstance(report, dict) or report.get("mode") != "assist" or not report.get("visible_to_doctor"):
        return []
    if report.get("stale") or report.get("generated_revision") != row.get("revision"):
        return []
    hints = report.get("assist_hints")
    return [dict(item) for item in hints if isinstance(item, dict)] if isinstance(hints, list) else []


def sanitize_doctor_stats(stats: dict | None) -> dict:
    """所有医生响应路径统一过滤 shadow 模式统计；内部存储完整保留。"""
    if not isinstance(stats, dict):
        return {}
    shadow = stats.get("critic_shadow")
    if isinstance(shadow, dict) and shadow.get("mode") == "shadow":
        return {k: v for k, v in stats.items() if k != "critic_shadow"}
    return dict(stats)


def _stats(row, *, doctor_view: bool = False):
    content = row["content_json"]
    stats = review_blocks.recount(content, row["stats_json"], revision=row.get("revision"))
    stats["reference_count"] = len({key for _, item in blocks(content) for key in item["fact_ids"]})
    return sanitize_doctor_stats(stats) if doctor_view else stats


def _display_content(row):
    # 回到设置重新生成时沿用已采纳的 AI 原文，不能以医生修改后的问题冒充原建议。
    content = row["content_json"]
    original = row["inputs_json"]["discussion_points"]
    points = [
        dict(point, ai_original=initial["ai_original"]) if initial["origin"] == "ai" else point
        for point, initial in zip(content["discussion_points"], original, strict=True)
    ]
    return {**content, "discussion_points": points}


def _has_unreviewed_legacy_or_ai_blocks(row, ctx) -> bool:
    """R6：旧版草稿禁止沿用旧 verified 跳过审阅；必须按新口径重新分类，并核对全部 AI 归纳均已由医生审定。"""
    content = row["content_json"]
    legacy_blocks = [
        (section, block)
        for section, block in blocks(content)
        if not block.get("review_status") or not block.get("origin_provenance")
    ]
    # 1) 核查新口径草稿中每一条块的状态与 AI 归纳审定记录（含审定人、审定修订号一致性保护）。
    current_rev = row.get("revision")
    for _, block in blocks(content):
        rstatus = block.get("review_status")
        if rstatus in {"pending_review", "hard_conflict", "evidence_stale"}:
            return True
        if block.get("origin_provenance") == "ai_summary" or rstatus == "approved":
            if rstatus != "approved" or block.get("verification_status") not in {
                "confirmed_by_doctor",
                "edited_by_doctor",
            }:
                return True
            approved_by = block.get("approved_by")
            approved_rev = block.get("approved_revision")
            if not isinstance(approved_by, str) or not approved_by.strip():
                return True
            if type(approved_rev) is not int or approved_rev < 1:
                return True
            if isinstance(current_rev, int) and approved_rev > current_rev:
                return True
    if not legacy_blocks:
        return False
    # 2) 旧版未分级草稿：按当前证据重新分类；非医生已审定且重分类为 pending_review/hard_conflict/evidence_stale 时阻断签署。
    if ctx is None:
        return True
    evidence = row.get("evidence_json") or {}
    errors = {
        a.get("alert")
        for a in content.get("data_alerts") or []
        if isinstance(a, dict) and a.get("is_error") is True and a.get("alert")
    }
    disputed = [a for a in evidence.get("anomalies") or [] if a.get("alert_id") in errors]
    saved_structured = evidence.get("structured")
    refs = resolve_references(
        ctx.snapshot,
        ctx.sources,
        evidence.get("facts") or [],
        (row.get("inputs_json") or {}).get("discussion_points") or content.get("discussion_points") or [],
        saved_structured=saved_structured if isinstance(saved_structured, dict) else {},
        saved_tables=content,
    )
    for section, block in legacy_blocks:
        if block.get("verification_status") in {"confirmed_by_doctor", "edited_by_doctor"}:
            continue
        probe = dict(block)
        _verify(
            probe,
            refs,
            disputed,
            block.get("alert") if section == "data_alerts" else None,
            section=section,
        )
        if probe.get("review_status") != "data_consistent":
            return True
    return False


def _blockers(row, stats, outdated, ctx):
    content = row["content_json"]
    reasons = []
    if outdated:
        reasons.append(
            "患者已出院，原实时稿只可查阅。请按出院后的模式重新准备。"
            if ctx is not None and context.discharged_live(ctx)
            else "原取材范围内的资料已有修订，请重新准备并生成新版本。"
        )
    if material_has_directive(content):
        reasons.append("材料含指令性治疗表述，请改写正文或返回设置修改讨论点后重新生成。")
    if ctx is not None and not outdated and has_unverified_hard_issues(
        content,
        evidence=row["evidence_json"],
        snapshot=ctx.snapshot,
        sources=ctx.sources,
        discussion_points=(row.get("inputs_json") or {}).get("discussion_points"),
    ):
        reasons.append("检查结果、数值、用药状态或临床事实与所引证据存在明确冲突，请核对后改写或重新生成。")
    if stats["pending_count"]:
        reasons.append(f"还有 {stats['pending_count']} 句待确认。")
    elif not outdated and _has_unreviewed_legacy_or_ai_blocks(row, ctx):
        reasons.append("草稿包含旧版未分级内容或未经医生审定的 AI 归纳，请核对或重新生成新版本。")
    if stats["unread_alerts"]:
        reasons.append(f"还有 {stats['unread_alerts']} 项疑错异常未阅。")
    if not all(content.get(key) for key in ("title", "summary", "course", "diagnoses", "issues")) or any(
        not block.get("text", "").strip()
        or (not block.get("verification_issues") and block.get("verification_status") not in _ACCEPTED)
        for _, block in blocks(content)
    ):
        reasons.append("材料结构或核验状态不完整，无法签署。")
    return reasons


class ReviewService:
    def __init__(self, repo, *, user, roles, identity, scope, **owner):
        self.engine = repo.engine
        self.user = user
        self.roles = roles
        self.case = identity
        self.actor = owner["actor_id"]
        self.history_only = history_only(scope)
        self.director = "dept_director" in roles and isinstance(scope, doctor_case_scope.DepartmentCaseScope)
        self.grants = {} if self.history_only or self.director else grants(scope, self.actor)
        self.params = dict(
            _scope(identity=identity, **owner),
            director=self.director,
            review_ids=[key for key, value in self.grants.items() if value == "review"],
            view_ids=[key for key, value in self.grants.items() if value == "view"],
        )

    def _grant(self, row):
        if self.director or row["created_by"] == self.actor:
            return None
        return self.grants[row["material_id"]]

    def recent(self, *, before_version=None, limit=10):
        with self.engine.connect() as conn:
            result = conn.execute(
                text(f"""
                SELECT material_id,job_id,version,status,created_at,mode,cutoff_time,
                    true AS review_enabled,
                    (status='draft' AND EXISTS (
                        SELECT 1 FROM qc.mdt_material_event e
                        WHERE e.material_id=m.material_id AND e.event_type='first_review'
                    )) AS pending_director
                FROM qc.mdt_material m WHERE {_VISIBLE}
                    AND (NOT :history OR status IN ('draft','reviewed','archived'))
                    AND version < :before
                ORDER BY version DESC LIMIT :count
            """),
                dict(self.params, history=self.history_only, before=before_version or 2**31, count=limit),
            ).mappings()
            return [dict(row) for row in result]

    def load_material(self, material_id, *, for_export=False):
        # 在行锁外读取临床资料。事务内再校验版本和持久账号，拒绝操作等待期间发生的变化。
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(f"""
                SELECT material_id,version,revision,status,created_by,source_id,source_binding,
                    institute_id,patient_id,visit_id,mode,cutoff_time,anchor_type,anchor_record_id,
                    consult_record_id,inputs_json,dedup_key,source_content_hash,reviewed_at,reviewed_by,
                    content_json,evidence_json,stats_json,model_info_json,
                    (SELECT e.payload_json FROM qc.mdt_material_event e
                     WHERE e.material_id=m.material_id AND e.event_type='review' AND e.operator=m.reviewed_by
                     ORDER BY e.created_at DESC LIMIT 1) AS signature
                FROM qc.mdt_material m WHERE {_VISIBLE} AND material_id=:id
                AND status IN ('draft','reviewed','archived')
            """),
                    dict(self.params, id=material_id),
                )
                .mappings()
                .first()
            )
        if not row or (for_export and self._grant(row)):
            raise HTTPException(404, "未找到材料")
        return dict(row)

    def load_context(self, row, *, for_export=False):
        body = validated_inputs(self.case, row)
        return context.revalidate(
            body,
            user=self.user,
            roles=self.roles,
            source_id=row["source_id"],
            check_hash=False,
            for_export=for_export,
            historical=True,
        )

    def lock_version(self, session, row, *, writing=False, history_read=False):
        lock = "FOR UPDATE" if writing else "FOR SHARE"
        current = (
            session.execute(
                text(f"""
            SELECT revision,status,dedup_key,created_by FROM qc.mdt_material
            WHERE {_VISIBLE} AND material_id=:id {lock}
        """),
                dict(self.params, id=row["material_id"]),
            )
            .mappings()
            .first()
        )
        if not current or any(current[key] != row[key] for key in current):
            raise HTTPException(409, "mdt_revision_conflict")
        if not review_enabled():
            raise HTTPException(404, "未开放审核")
        scope = reauthorize(self.actor, self.case, director=self.director, history_read=history_read)
        grant = self._grant(row)
        if grant and grants(scope, self.actor).get(row["material_id"]) != grant:
            raise HTTPException(403, "材料交接授权已变更")

    def _view(self, row, ctx, first):
        from .export_service import can_export, review_declaration

        stats = _stats(row, doctor_view=True)
        inputs = row["inputs_json"]
        draft = row["status"] == "draft"
        pending = draft and first is not None
        grant = self._grant(row)
        full_access = not self.history_only and not grant
        outdated = not self.history_only and not review_evidence.same_scope(row, ctx)
        reasons = _blockers(row, stats, outdated, ctx) if draft else []
        if self.history_only:
            reasons = ["当前仅可查看历史材料，未重新核对原始资料。"]
        elif pending:
            if not self.director or first["operator"] == self.actor:
                reasons.append("请由另一位有权的科主任复签。")
        elif draft and not (self.director or attending(row["institute_id"], self.actor)):
            reasons.append("未核定签署资格，请由本院获授权的主治及以上医师或科主任签署。")
        editable = full_access and draft and not pending and not outdated
        return {
            **{
                k: row[k]
                for k in (
                    "material_id",
                    "version",
                    "revision",
                    "status",
                    "mode",
                    "cutoff_time",
                    "reviewed_at",
                )
            },
            **{k: inputs.get(k) for k in ("scene", "length", "anchor")},
            "content_json": _display_content(row) if full_access else row["content_json"],
            "rule_details": [] if self.history_only or grant == "view" else review_evidence.rule_details(row),
            "history_only": self.history_only,
            "stats_json": stats,
            "review_enabled": True,
            "review_declaration": review_declaration(row),
            "pending_director": pending,
            "require_director_review": pending or os.getenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW") == "1",
            "first_signed_at": first["created_at"] if first else None,
            "source_outdated": outdated,
            "permissions": {
                "can_edit": editable,
                "can_export": full_access and can_export(row),
                "can_evidence": not self.history_only and not outdated and grant != "view",
                "can_review": draft and not reasons,
                "can_archive": not self.history_only and self.director and row["status"] == "reviewed",
                "can_compare": full_access
                and not outdated
                and review_evidence.can_replay_comparison(row, ctx),
                "can_regenerate": full_access
                and row["status"] != "archived"
                and not pending
                and not context.discharged_live(ctx),
            },
            "blockers": reasons,
            "block_actions": review_blocks.block_actions(
                row["content_json"], row["evidence_json"], inputs, ctx
            )
            if editable
            else {},
            "section_actions": review_blocks.section_actions(
                row["content_json"], row["evidence_json"], inputs, ctx
            )
            if editable
            else {},
            "critic_hints": _critic_hints(row, outdated=outdated) if full_access else [],
        }

    def execute(self, material_id, action, *, revision=None, fact_ids=None, **fields):
        row = self.load_material(material_id)
        grant = self._grant(row)
        if grant and action != "view" and not (grant == "review" and action in ("evidence", "review")):
            raise HTTPException(403, "材料交接授权不允许该操作")
        if self.history_only:
            if action != "view":
                raise HTTPException(403, "仅可查看历史材料")
            validated_inputs(self.case, row)
            ctx = None
        else:
            ctx = self.load_context(row)
        writing = revision is not None
        if writing and revision != row["revision"]:
            raise HTTPException(409, "mdt_revision_conflict")
        outdated = not self.history_only and not review_evidence.same_scope(row, ctx)
        if action in ("evidence", "replay_comparison") and outdated:
            raise HTTPException(409, "mdt_source_outdated")
        result = None
        if action == "evidence":
            result = {"items": review_evidence.resolve_evidence(row, ctx, fact_ids)}
        elif action == "replay_comparison":
            result = review_evidence.replay_comparison(row, ctx)
            if not result:
                raise HTTPException(404, "未找到可对照的实际会诊意见")
        with Session(self.engine) as session, session.begin():
            self.lock_version(session, row, writing=writing, history_read=self.history_only)
            first = session.execute(text(_FIRST), {"id": material_id}).mappings().first()
            if (
                first
                and row["status"] == "draft"
                and (
                    first["payload_json"].get("content_hash") != fingerprint(row["content_json"])
                    or first["payload_json"].get("revision") != row["revision"]
                    or first["payload_json"].get("input_hash", row["dedup_key"]) != row["dedup_key"]
                    or first["payload_json"].get("scene", row["inputs_json"]["scene"])
                    != row["inputs_json"]["scene"]
                )
            ):
                raise HTTPException(409, "首签版本与当前材料不一致")
            info = {}
            if writing:
                action, info = self._change(session, row, ctx, first, action, fields, outdated)
            elif action == "evidence":
                info["fact_ids"] = [item["fact_id"] for item in result["items"] if item["available"]]
            audit(
                session,
                material_id,
                self.actor,
                action,
                revision=row["revision"],
                **info,
            )
            if action == "first_review":
                first = session.execute(text(_FIRST), {"id": material_id}).mappings().one()
            elif action == "review":
                row["signature"] = {**info, "revision": row["revision"]}
                row["reviewed_by"] = self.actor
            if result is not None:
                return result
            return self._view(row, ctx, first)

    def _change(self, session, row, ctx, first, action, fields, outdated):
        next_status = row["status"]
        content = row["content_json"]
        info = {}
        if action == "archive":
            if not self.director:
                raise HTTPException(403, "仅科主任可以归档")
            if next_status != "reviewed":
                raise HTTPException(409, "仅已审核材料可以归档")
            next_status = "archived"
        elif next_status != "draft":
            raise HTTPException(409, "已锁定的材料不可修改或签署")
        elif outdated:
            raise HTTPException(409, "mdt_source_outdated")
        elif action == "review":
            if first:
                if not self.director or self.actor == first["operator"]:
                    raise HTTPException(403, "请由另一位科主任复签")
            elif not self.director and not attending(row["institute_id"], self.actor):
                raise HTTPException(403, "未核定签署资格")
            reasons = _blockers(row, _stats(row), outdated, ctx)
            if reasons:
                raise HTTPException(409, reasons[0])
            if not first and os.getenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW") == "1":
                action = "first_review"
            else:
                next_status = "reviewed"
            info["content_hash"] = fingerprint(content)
            info["input_hash"] = row["dedup_key"]
            info["scene"] = row["inputs_json"]["scene"]
            info["signer_role"] = "科主任" if self.director else "审核医师"
            info["admission_hash"] = fingerprint(ctx.snapshot.admission_time.isoformat())
        elif first:
            raise HTTPException(409, "待复签材料已锁定")
        elif action == "acknowledge":
            content = review_blocks.acknowledge(content, fields["alert_id"])
            info["alert_id"] = fields["alert_id"]
        elif action == "confirm_section":
            before_hash = fingerprint(content)
            content, confirmed_ids = review_blocks.confirm_section(
                content,
                row["evidence_json"],
                row["inputs_json"],
                ctx,
                section_id=fields["section"],
                expected_block_ids=fields.get("block_ids"),
                actor_id=self.actor,
                revision=row["revision"] + 1,
            )
            info = {
                "section": fields["section"],
                "block_ids": confirmed_ids,
                "before": before_hash,
                "after": fingerprint(content),
            }
        else:
            content = review_blocks.apply_block(
                content,
                row["evidence_json"],
                row["inputs_json"],
                ctx,
                action=action,
                actor_id=self.actor,
                revision=row["revision"] + 1,
                **fields,
            )
            info = {
                "block_id": fields["block_id"],
                "issue": fields.get("issue"),
                "before": fingerprint(row["content_json"]),
                "after": fingerprint(content),
            }
        row["content_json"] = content
        stats = _stats(row, doctor_view=True)
        updated = (
            session.execute(
                text("""
            UPDATE qc.mdt_material SET revision=revision+1,status=:status,
                content_json=coalesce(cast(:content as jsonb),content_json),stats_json=cast(:stats as jsonb),
                reviewed_by=CASE WHEN :sign THEN :actor ELSE reviewed_by END,
                reviewed_at=CASE WHEN :sign THEN clock_timestamp() ELSE reviewed_at END
            WHERE material_id=:id AND revision=:revision
            RETURNING revision, status, reviewed_at
        """),
                dict(
                    status=next_status,
                    content=as_json(content) if action not in {"first_review", "review", "archive"} else None,
                    stats=as_json(stats),
                    sign=action == "review",
                    actor=self.actor,
                    id=row["material_id"],
                    revision=row["revision"],
                ),
            )
            .mappings()
            .one()
        )
        row.update(updated)
        row["stats_json"] = stats
        return action, info
