"""逐句审核和签署。只使用服务端的版本、病例权限、签署资格和核验状态。"""

import json
import os

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from ...schemas.mdt_material import GenerateRequest
from .. import doctor_case_scope
from ..case_material_snapshot import fingerprint
from . import context, review_blocks, review_evidence
from .access import history_only, reauthorize, review_enabled
from .length import blocks
from .repository import _scope, as_json, audit, request_key

# 任务进度仅发起人可见。科主任经本科室授权后只能额外读取成稿。
_VISIBLE = """
    source_id=:source_id AND source_binding=:binding
    AND institute_id=:institute_id AND patient_id=:patient_id AND visit_id=:visit_id
    AND (created_by=:actor_id OR (:director AND status IN ('draft','reviewed','archived')))
"""
_FIRST = """
    SELECT operator,created_at,payload_json FROM qc.mdt_material_event
    WHERE material_id=:id AND event_type='first_review' ORDER BY created_at LIMIT 1
"""
_ACCEPTED = {"verified", "confirmed_by_doctor", "edited_by_doctor"}


def _attending(institute, actor):
    # 账号表无职称。医院未核定的账号不能从姓名、病案签名或请求里的角色推断职称。
    try:
        mapping = json.loads(os.getenv("MEDQC_MDT_ATTENDING_IDS", "{}"))
    except ValueError:
        return False
    ids = mapping.get(institute) if isinstance(mapping, dict) else None
    return isinstance(ids, list) and all(isinstance(i, str) for i in ids) and actor in ids


def _stats(row):
    content = row["content_json"]
    stats = review_blocks.recount(content, row["stats_json"])
    stats["reference_count"] = len({key for _, item in blocks(content) for key in item["fact_ids"]})
    return stats


def _display_content(row):
    # 回到设置重新生成时沿用已采纳的 AI 原文，不能以医生修改后的问题冒充原建议。
    content = row["content_json"]
    original = row["inputs_json"]["discussion_points"]
    points = [
        dict(point, ai_original=initial["ai_original"]) if initial["origin"] == "ai" else point
        for point, initial in zip(content["discussion_points"], original, strict=True)
    ]
    return {**content, "discussion_points": points}


def _blockers(content, stats, outdated):
    reasons = []
    if outdated:
        reasons.append("原取材范围内的资料已有修订，请重新准备并生成新版本。")
    if stats["pending_count"]:
        reasons.append(f"还有 {stats['pending_count']} 句待确认。")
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
        self.params = dict(_scope(identity=identity, **owner), director=self.director)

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

    def load_material(self, material_id):
        # 在行锁外读取临床资料。事务内再校验版本和持久账号，拒绝操作等待期间发生的变化。
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(f"""
                SELECT material_id,version,revision,status,created_by,source_id,source_binding,
                    institute_id,patient_id,visit_id,mode,cutoff_time,anchor_type,anchor_record_id,
                    consult_record_id,inputs_json,dedup_key,source_content_hash,reviewed_at,reviewed_by,
                    content_json,evidence_json,stats_json,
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
        if not row:
            raise HTTPException(404, "未找到材料")
        return dict(row)

    def _validated_inputs(self, row):
        body = GenerateRequest.model_validate(row["inputs_json"])
        if (
            any(self.case[key] != getattr(body, key) for key in self.case)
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

    def load_context(self, row, *, for_export=False):
        body = self._validated_inputs(row)
        return context.revalidate(
            body,
            user=self.user,
            roles=self.roles,
            source_id=row["source_id"],
            check_hash=False,
            for_export=for_export,
        )

    def lock_version(self, session, row, *, writing=False, history_read=False):
        lock = "FOR UPDATE" if writing else "FOR SHARE"
        current = (
            session.execute(
                text(f"""
            SELECT revision,status,dedup_key FROM qc.mdt_material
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
        reauthorize(self.actor, self.case, director=self.director, history_read=history_read)

    def _view(self, row, ctx, first):
        from .export_service import can_export, review_declaration

        stats = _stats(row)
        inputs = row["inputs_json"]
        draft = row["status"] == "draft"
        pending = draft and first is not None
        outdated = not self.history_only and not review_evidence.same_scope(row, ctx)
        reasons = _blockers(row["content_json"], stats, outdated) if draft else []
        if self.history_only:
            reasons = ["当前仅可查看历史材料，未重新核对原始资料。"]
        elif pending:
            if not self.director or first["operator"] == self.actor:
                reasons.append("请由另一位有权的科主任复签。")
        elif draft and not (self.director or _attending(row["institute_id"], self.actor)):
            reasons.append("未核定签署资格，请由本院获授权的主治及以上医师或科主任签署。")
        editable = draft and not pending and not outdated and not self.history_only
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
            "content_json": row["content_json"] if self.history_only else _display_content(row),
            "rule_details": [] if self.history_only else review_evidence.rule_details(row),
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
                "can_export": not self.history_only and can_export(row),
                "can_review": draft and not reasons,
                "can_archive": not self.history_only and self.director and row["status"] == "reviewed",
                "can_compare": not self.history_only
                and not outdated
                and review_evidence.can_replay_comparison(row, ctx),
                "can_regenerate": not self.history_only and row["status"] != "archived" and not pending,
            },
            "blockers": reasons,
            "block_actions": review_blocks.block_actions(
                row["content_json"], row["evidence_json"], inputs, ctx
            )
            if editable
            else {},
        }

    def execute(self, material_id, action, *, revision=None, fact_ids=None, **fields):
        row = self.load_material(material_id)
        if self.history_only:
            if action != "view":
                raise HTTPException(403, "仅可查看历史材料")
            self._validated_inputs(row)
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
            elif not self.director and not _attending(row["institute_id"], self.actor):
                raise HTTPException(403, "未核定签署资格")
            reasons = _blockers(content, _stats(row), outdated)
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
        else:
            content = review_blocks.apply_block(
                content,
                row["evidence_json"],
                row["inputs_json"],
                ctx,
                action=action,
                **fields,
            )
            info = {
                "block_id": fields["block_id"],
                "issue": fields.get("issue"),
                "before": fingerprint(row["content_json"]),
                "after": fingerprint(content),
            }
        row["content_json"] = content
        stats = _stats(row)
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
