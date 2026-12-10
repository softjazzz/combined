# Patient Panorama Timeline Backend Implementation Plan

> **For agentic workers:** Implementing backend-only half while Claude designs/builds UI in parallel. ZERO frontend files (`apps/medqc-web/src/**`) will be modified.

**Goal:** Implement the two-stage read-only backend API (`GET /api/v1/patient-panorama/{visit_id}/skeleton` and `POST /api/v1/patient-panorama/{visit_id}/summary`), two-level content-hash cache with single-flight dedup, strict tri-key/role/department/doctor authorization, authorized saved-QC linkage, and fail-closed outbound LLM privacy protection.

**Architecture:** Deterministic day-grouped timeline skeleton (< 300ms, 0 LLM calls) built from existing EMR bundle/document readers and `ClinicalTimelineService`, overlaid with fail-soft authorized saved QC defects (`non_compliant`), plus a single bounded `enable_thinking=False` LLM call wrapped in `luxian_0609_case_identity_scope` cached in LRU memory + local SHA-256 keyed JSON files (zero Alembic migration).

**Tech Stack:** FastAPI, Python 3.10, `SichuanQCLLMClient`, `luxian_0609_case_identity_scope`, `ClinicalTimelineService`, `CustomQCWorkspaceService`, `pytest`.

**Spec:** `docs/superpowers/specs/2026-12-09-patient-panorama-timeline-design.md`

## Global Constraints
- Zero frontend file edits (`apps/medqc-web/src/**`).
- Zero Alembic DB migrations (keep customer revision `067`).
- Strict tri-key `(institute_id, patient_id, visit_id)` authorization matching `emr_render.py` and `doctor_case_scope.py`.
- Allowed roles: `admin`, `super_admin`, `sync_admin`, `qc_manager`, `dept_qc`, `dept_director`, `doctor`. Standalone `qc_staff`, `coder`, `reviewer` rejected with 403.
- `force_refresh=true` restricted to `admin`, `super_admin`, `sync_admin`, `qc_manager`.
- Outbound LLM calls strictly wrapped in `luxian_0609_case_identity_scope` with zero-residue guard; privacy gate failures degrade gracefully to `summary_status="privacy_blocked"`.
- Zero PHI in cache filenames, logs, or test outputs.

## Review Focus
1. Missing/malformed `record_time` on some documents -> isolated into `day_key="untimed"` (`is_untimed=True`) without crashing or dropping documents.
2. Concurrent `POST /summary` clicks on an uncached case -> single-flight lock guarantees exactly 1 LLM call.
3. Hallucinated `source_doc_ids` or `day_key` in LLM JSON -> strictly filtered against actual skeleton document/day IDs.
4. `doctor` / `dept_qc` requesting another doctor's/dept's case or passing `force_refresh=true` -> 403 fail-closed before touching cache or LLM.
5. Incomplete sample record missing patient identity metadata -> `PrivacyIdentityContextError` caught cleanly and returned as `summary_status="privacy_blocked"` while skeleton stays 100% usable.

---

### Task 1: Two-Level Cache & Single-Flight Lock (`patient_panorama_cache.py`)
- Create: `apps/medqc-web/backend/app/services/patient_panorama_cache.py`
- Modify: `.gitignore` (add `apps/medqc-web/backend/data/panorama-cache/`)
- Test: `apps/medqc-web/backend/tests/unit/test_patient_panorama_service.py`

### Task 2: Deterministic Skeleton Builder & Bounded LLM Summary Service (`patient_panorama_service.py`)
- Create: `apps/medqc-web/backend/app/services/patient_panorama_service.py`
- Test: `apps/medqc-web/backend/tests/unit/test_patient_panorama_service.py`

### Task 3: Router, Middleware Allowlist & App Registration (`patient_panorama.py`, `doctor_case_scope.py`, `main.py`)
- Create: `apps/medqc-web/backend/app/routers/patient_panorama.py`
- Modify: `apps/medqc-web/backend/app/services/doctor_case_scope.py`
- Modify: `apps/medqc-web/backend/app/main.py`
- Test: `apps/medqc-web/backend/tests/unit/test_patient_panorama_api.py`

### Task 4: Unit Suite Verification & Local Live Verification on Sample Pool Cases
- Run full pytest across new panorama suites + `doctor_case_scope` regression suites.
- Restart local backend (`http://127.0.0.1:8001`) and live-verify `/skeleton` (< 500ms), first `/summary` call, and cached `/skeleton` (< 100ms) on local sample cases (zero PHI printed).
