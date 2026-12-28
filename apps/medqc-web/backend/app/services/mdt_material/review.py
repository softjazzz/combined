"""MDT 整篇审核、编辑与签署服务（MDT-SIMPLIFY-03）。

已取消红黄灯、逐句确认、逐节确认、Critic 提示及语义正则阻断。
保留完整的数据隔离、快照一致性、版本并发控制、整篇审核签署、签署后锁定、历史不可篡改与审计日志。
"""

from collections.abc import Mapping
import os

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from ...core.demo_policy import can_use_clinical_demo_ward, is_demo_business_full_access
from ...schemas.mdt_material import GenerateRequest
from .. import doctor_case_scope
from ..case_material_snapshot import fingerprint
from ..clinical_demo_ward.clock import get_demo_context, is_demo_source_id
from ..clinical_demo_ward.service import resolve_demo_worker_context
from . import context, review_blocks, review_evidence
from .access import DemoMdtCaseScope, history_only, reauthorize, review_enabled
from .handoff import attending, grants
from .length import blocks
from .repository import _scope, as_json, audit, request_key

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


_TRUSTED_DEMO_CONTEXT_KEYS = frozenset(
    {"mode", "source_id", "ward_id", "demo_clock", "pack_fingerprint"}
)


def _extract_and_verify_inputs(row) -> dict:
    raw_inputs = row.get("inputs_json")
    if not isinstance(raw_inputs, Mapping):
        raise HTTPException(409, "mdt_source_changed")
    clean_inputs = dict(raw_inputs)
    demo_meta = clean_inputs.pop("_demo_context", None)
    if demo_meta is not None:
        source_id = str(row.get("source_id") or "").strip()
        if not is_demo_source_id(source_id) or not isinstance(demo_meta, Mapping):
            raise HTTPException(409, "mdt_source_changed")
        if not set(demo_meta.keys()).issubset(_TRUSTED_DEMO_CONTEXT_KEYS):
            raise HTTPException(409, "mdt_source_changed")
        resolved_ctx, _ = resolve_demo_worker_context(
            source_id=source_id,
            binding=str(row.get("source_binding") or ""),
            demo_meta=demo_meta,
            actor_id=row.get("created_by"),
        )
        meta_source = str(demo_meta.get("source_id") or "").strip().lower()
        if meta_source and meta_source != resolved_ctx.source_id:
            raise HTTPException(409, "mdt_source_changed")
        active_demo = get_demo_context()
        if active_demo is not None and (
            active_demo.state_source_id != resolved_ctx.state_source_id
            or active_demo.binding != resolved_ctx.binding
        ):
            raise HTTPException(409, "mdt_source_changed")
    return clean_inputs


def validated_inputs(case, row):
    clean_inputs = _extract_and_verify_inputs(row)
    body = GenerateRequest.model_validate(clean_inputs)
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


def sanitize_doctor_stats(stats: dict | None) -> dict:
    """过滤历史遗留的影子审校统计字段。"""
    if not isinstance(stats, dict):
        return {}
    return {
        k: v
        for k, v in stats.items()
        if k not in {"critic_shadow", "pending_by_status", "review_status_counts", "ai_summary_reviewed"}
    }


def _stats(row, *, doctor_view: bool = False):
    content = row["content_json"]
    stats = review_blocks.recount(content, row["stats_json"], revision=row.get("revision"))
    stats["reference_count"] = len(
        {key for sec, item in blocks(content) if sec != "mdt_opinion" for key in (item.get("fact_ids") or [])}
    )
    return sanitize_doctor_stats(stats) if doctor_view else stats


def _display_content(row):
    # 回到设置重新生成时沿用已采纳的 AI 原文，不能以医生修改后的问题冒充原建议。
    content = row["content_json"]
    original = row["inputs_json"]["discussion_points"]
    points = [
        dict(point, ai_original=initial["ai_original"]) if initial["origin"] == "ai" else point
        for point, initial in zip(content.get("discussion_points") or [], original, strict=True)
    ]
    return {**content, "discussion_points": points}


def _blockers(row, outdated, ctx):
    """仅保留确定性工作流与结构完整性阻断；不再因逐句未确认、红黄灯或正则猜测阻断签署。"""
    content = row["content_json"]
    reasons = []
    if outdated:
        reasons.append(
            "患者已出院，原实时稿只可查阅。请按出院后的模式重新准备。"
            if ctx is not None and context.discharged_live(ctx)
            else "原取材范围内的资料已有修订，请重新准备并生成新版本。"
        )
    if not isinstance(content, dict) or not all(content.get(key) for key in ("title", "summary", "course", "issues")):
        reasons.append("材料核心结构不完整，无法签署。")
    elif any(
        not str(block.get("text") or "").strip()
        for sec, block in blocks(content)
        if sec != "mdt_opinion"
    ):
        reasons.append("材料存在空白段落，请补充或删除后再签署。")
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
        self.is_demo = isinstance(scope, DemoMdtCaseScope) and (
            is_demo_business_full_access(user)
            or (get_demo_context() is not None and can_use_clinical_demo_ward(user))
        )
        self.grants = {} if self.history_only or self.director or self.is_demo else grants(scope, self.actor)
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
        reasons = _blockers(row, outdated, ctx) if draft else []
        if self.history_only:
            reasons = ["当前仅可查看历史材料，未重新核对原始资料。"]
        elif pending:
            if not self.director or first["operator"] == self.actor:
                reasons.append("请由另一位有权的科主任复签。")
        elif draft and not (
            self.director
            or attending(row["institute_id"], self.actor)
            or (self.is_demo and row["created_by"] == self.actor)
        ):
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
            "block_actions": review_blocks.block_actions(row["content_json"]) if editable else {},
        }

    def execute(self, material_id, action, *, revision=None, fact_ids=None, **fields):
        if action == "confirm_section":
            raise HTTPException(410, "逐节审核已取消，请直接编辑正文并整篇签署")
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
            elif (
                not self.director
                and not attending(row["institute_id"], self.actor)
                and not (self.is_demo and row["created_by"] == self.actor)
            ):
                raise HTTPException(403, "未核定签署资格")
            reasons = _blockers(row, outdated, ctx)
            if reasons:
                raise HTTPException(409, reasons[0])
            if not first and not self.is_demo and os.getenv("MEDQC_MDT_REQUIRE_DIRECTOR_REVIEW") == "1":
                action = "first_review"
            else:
                next_status = "reviewed"
            info["content_hash"] = fingerprint(content)
            info["input_hash"] = row["dedup_key"]
            info["scene"] = row["inputs_json"]["scene"]
            if self.is_demo:
                info["signer_role"] = "功能演示审核"
            else:
                info["signer_role"] = "科主任" if self.director else "审核医师"
            info["admission_hash"] = fingerprint(ctx.snapshot.admission_time.isoformat())
        elif first:
            raise HTTPException(409, "待复签材料已锁定")
        elif action == "acknowledge":
            content = review_blocks.acknowledge(content, fields["alert_id"])
            info["alert_id"] = fields["alert_id"]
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
