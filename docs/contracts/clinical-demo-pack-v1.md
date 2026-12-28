# 临床演示病区数据源合同（`clinical_demo_pack_v1`）

本合同用于业务端（`MEDQC-CLINICAL-DEMO-WARD-01`）与数据同步开发端协同对接「历史病历演示模式（`demo_historical`）」与「标准演示模式（`demo_standard`）」，确保零生产污染、零未来数据泄露、零真实 PII 泄露与可独立联调。

## 1. 分支依赖关系

- 开发分支：`agy/medqc-clinical-demo-ward-01`
- 依赖基线：基于 PR #284 最新提交 `51529f1ac7dc0588e0faea921ef5617232fca032`（`agy/medqc-ai-ward-assistant-v1-1`，目标主干 `codex/business-agent-integration`）。
- PR #284 合入 `codex/business-agent-integration` 后，本分支可直接变基至最新主干。

## 2. 演示模式与数据源标识

| 演示模式 (`demo_mode`) | 临床来源标识 (`source_id`) | 状态隔离命名空间 (`state_source_id`) | 数据源形态 |
|---|---|---|---|
| 正式运行模式 (`official`) | `independent_cdm` / `legacy_pg` | `independent_cdm` / `legacy_pg` | 正式生产 CDM / 兼容库（演示默认关闭） |
| 标准演示模式 (`standard`) | `demo_standard` | `demo:standard:<ward_id>` | 内置高质量合成病例（只读时点切片 SQLite） |
| 历史病历演示模式 (`historical`) | `demo_historical` | `demo:historical:<ward_id>` | 独立脱敏历史病历演示库（PG 只读库或便携 SQLite 数据包） |

> **严格失败闭合**：当 `demo_historical` 未配置、清单校验失败、数据库不可达或存在未脱敏标记时，必须返回 HTTP `503`（`demo_historical_source_unavailable`），**严禁回退读取 `independent_cdm`、`legacy_pg` 或 `demo_standard`**。

## 3. 病例三键与命名规范

- **机构标识 (`institute_id`)**：
  - 标准演示模式：固定前缀 `DEMO_STD_`（如 `DEMO_STD_HOSP`）。
  - 历史病历演示模式：固定前缀 `DEMO_HIST_`（如 `DEMO_HIST_HOSP`），禁止复用正式医院 `institute_id`。
- **患者标识 (`patient_id`) / 就诊标识 (`visit_id`)**：
  - 必须为脱敏映射后的稳定伪标识（如 `DEMO_HP001` / `DEMO_HV001`），严禁出现真实住院号、病案号、身份证号、真实姓名或手机号。
- **单病区病例上限**：建议每演示病区 `3 ~ 30` 例代表性住院全周期病例，便于亚秒级只读时点切片。

## 4. 清单文件合同（`manifest.json`）

便携历史数据包（目录配置 `DEMO_HISTORICAL_PACK_PATH`，内含 `manifest.json` 与 `demo_cdm.sqlite`）或独立历史演示 PG 库（配置 `DEMO_HISTORICAL_CDM_DATABASE_URL` + `DEMO_HISTORICAL_CDM_PGPASSFILE` + `DEMO_HISTORICAL_CDM_SCHEMA` + `DEMO_HISTORICAL_MANIFEST_PATH`）均遵循同一 JSON 合同：

```json
{
  "contract_version": "clinical_demo_pack_v1",
  "pack_id": "hist-pack-202604-v1",
  "pack_name": "脱敏历史全周期演示包",
  "source_mode": "historical",
  "deidentified": true,
  "generated_at": "2026-04-10T08:00:00+08:00",
  "wards": [
    {
      "ward_id": "hist_ward_hepatobiliary",
      "ward_name": "肝胆外科 · 历史脱敏演示病区",
      "department": "肝胆胰外科",
      "description": "脱敏历史病例，支持从入院到出院全周期回放体验",
      "default_demo_clock": "2026-04-04T09:30:00",
      "min_demo_clock": "2026-04-01T08:00:00",
      "max_demo_clock": "2026-04-08T18:00:00",
      "timeline_milestones": [
        {
          "demo_clock": "2026-04-04T09:30:00",
          "day_label": "住院第4天 · 查房与会诊",
          "summary": "多例在院患者含新检验、危急值与多科会诊"
        }
      ],
      "cases": [
        {
          "institute_id": "DEMO_HIST_HOSP",
          "patient_id": "DEMO_HP001",
          "visit_id": "DEMO_HV001",
          "bed_no": "08床",
          "department": "肝胆胰外科",
          "scenario_tag": "post_op_recovery",
          "anchor_admission_time": "2026-04-01T10:00:00",
          "anchor_discharge_time": "2026-04-07T10:30:00"
        }
      ]
    }
  ]
}
```

## 5. 时间锚点与可见性规则（严禁未来资料泄露）

统一演示业务时钟 `demo_now`（东八区 `+08:00`，不修改操作系统时间）下，所有临床读取在底层时点切片阶段强制执行：

1. **未入院屏蔽**：`inpat_registration.admission_datetime > demo_now` 的病例在所有表完全不可见。
2. **未来出院遮蔽**：若 `admission_datetime <= demo_now < discharge_datetime`，该病例表现为**当前在院**，`discharge_datetime / discharge_time / leaving_hospital_way / discharge_status / discharge_type / discharge_dept_name / death_datetime` 一律置空，`patient_status` 置为 `"在院"`；同时 `discharge_record`、`discharge_record_diagnosis`、`mr`、`mr_diagnosis`、`mr_surgery`、`death_record`、`death_discussion` 全部排除。
3. **事件与文书单调可见**：对检验/检查/病理报告、病程、上级查房、会诊、护理、危急值、抢救、手术/麻醉、医嘱等表，取临床时间与提交/审核/发布/签署/可见时间的最大值 `visible_time`；凡 `visible_time > demo_now` 或缺少可靠时间的事件行一律物理排除，不进入页面、缓存或模型。
4. **未来医嘱停用/执行状态回滚**：对 `prescribed_datetime <= demo_now` 的医嘱，若 `stop_datetime / executed_at / carried_datetime / canceled_datetime > demo_now`，屏蔽对应未来时间字段并将未来终态回滚为 `"已开立"`。
5. **生产质控零渗透**：`demo_standard` / `demo_historical` 来源禁止访问一切质控任务、评分、统计与医院报表接口（统一返回 `403 demo_source_forbidden_for_qc_or_reports`）。
