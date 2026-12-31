# 运行病历质控独立在院数据源（medqc_inpatient_cdm）配置与上线前置条件

本文档说明运行病历质控正式接入独立在院 PostgreSQL 数据库（`medqc_inpatient_cdm`）及 `ward.clinical_roster_v1` 午夜冻结读取合同的配置方式、最小权限要求、隔离护栏及上线前置条件。

## 一、架构边界与硬性护栏

1. **双源严格物理隔离**：
   - 运行病历质控（`scope="running"`）统一经 `InpatientRosterAdapter` 只读读取独立在院库 `medqc_inpatient_cdm` 的 `ward.clinical_roster_v1` 冻结视图。
   - 终末病历质控（`scope="final"`）继续读取原有出院 CDM，不受本适配器影响。
   - 禁止任何静默回退出院库、禁止读取底层实时同步表（`ward.current_item`、`ward.cycles`、`cdm.*` 等）、禁止运行质控与终末质控混源取材。
2. **唯一查询契约与午夜截面**：
   - 适配器仅按医院本地时间（`Asia/Shanghai`，`+08:00`）午夜 `00:00:00+08:00` 执行单条参数化只读查询：
     ```sql
     SELECT batch_id, cutoff, observed_at, sha256, snapshot
     FROM ward.clinical_roster_v1
     WHERE cutoff = :cutoff
     ```
   - 定时任务执行时间（如每日 `02:00`–`03:30`）与午夜评价截面（当日 `00:00:00+08:00`）严格分离；午夜后 `+1 微秒` 的新增/修订记录与跨患者迁移记录均不得进入当日评价。
   - 查询返回 `0` 行或连接/权限/校验失败时，抛出 `InpatientRosterUnavailableError`，前端概览明确展示红色「独立在院数据源不可用」告警并将指标渲染为 `—`，绝不显示虚假全院零患者或零异常；定时入口返回 HTTP `503`（`pending_recovery`）。
3. **完整性与身份防线**：
   - 校验 `canonical_json(snapshot)` UTF-8 SHA-256 与视图 `sha256` 一致，校验 `contract == "clinical_roster_v1"`、`batch_id`、`cutoff` 与 `observed_at <= cutoff`。
   - 仅消费 `snapshot["rows"]`，严禁消费 `observation_only`；对每例再次执行 `native` 三坐标与 `data` 临床材料三坐标一致性及微秒级时间截断纵深校验。
4. **准入与试评隔离**：
   - 保持强制入院准入条件：有效且非空入院记录（`A`）或可靠入院登记时间（`B`/`AB`）至少满足一项；仅有有效正文而无可靠时间时仅允许适用内容试评，不得推造时限。
   - 凡 `verified_inpatient=false`、`completeness=partial`、`trial_only=true` 或 `official_eligible=false` 的病例，强制隔离至试评通道（`is_trial=true`），严禁混入全院正式绩效统计与科室/医生排名。
   - 手动复查继续严格隔离于历史冻结批次（`070/071`），不覆盖当日正式冻结结果。

## 二、环境变量配置

Web 应用（`app/main.py`）与后台执行器（`app/qc_worker/main.py`）启动时自动调用 `InpatientRosterAdapterConfig.from_env()` 注册只读适配器；若未启用则保持原有运行态不变。

| 环境变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `INPATIENT_CDM_ENABLED` | 否 | 配置 URL 或 PGSERVICE 时自动为 `true` | 显式开关独立在院只读适配器（`true`/`false`） |
| `INPATIENT_CDM_DATABASE_URL` | 二选一 | 空 | PostgreSQL SQLAlchemy 只读连接串（与 `PGSERVICE` 互斥）；禁止指向 `medqc` / `medqc_sync_cdm` / `postgres` |
| `INPATIENT_CDM_PGPASSFILE` | 推荐 | 空 | 独立 `pgpass` 文件绝对路径（Linux 强制 `0600` 权限）；配置后禁止在 URL 中内联明文密码 |
| `INPATIENT_CDM_PGSERVICE` | 二选一 | 空 | PostgreSQL `pg_service.conf` 服务名（与 `DATABASE_URL` 互斥） |
| `INPATIENT_CDM_PGSERVICEFILE` | 否 | 空 | `pg_service.conf` 绝对路径 |
| `INPATIENT_CDM_EXPECTED_DATABASE` | 推荐 | `medqc_inpatient_cdm` | 连接校验期望库名（禁止业务库与出院库） |
| `INPATIENT_CDM_EXPECTED_HOST` | 推荐 | 空 | 连接校验期望主机名 |
| `INPATIENT_CDM_EXPECTED_PORT` | 推荐 | 空 | 连接校验期望端口（正整数） |
| `INPATIENT_CDM_EXPECTED_USER` | 推荐 | 空 | 连接校验期望最小权限只读账号名（如 `medqc_running_reader`） |
| `INPATIENT_CDM_EXPECTED_OID` | 可选 | 空 | 目标库 `pg_database.oid` 强绑定校验值 |
| `INPATIENT_CDM_SOURCE_ID` | 否 | `clinical_inpatient_v1` | 运行质控统一来源标识（跨每日批次、历史回看、统计分析、手动复查与 Excel 导出一致） |
| `INPATIENT_CDM_CONNECT_TIMEOUT_SECONDS` | 否 | `5` | 连接超时（秒，范围 `1–30`） |
| `INPATIENT_CDM_STATEMENT_TIMEOUT_MS` | 否 | `30000` | 单语句超时（毫秒，范围 `1000–120000`） |
| `INPATIENT_CDM_LOCK_TIMEOUT_MS` | 否 | `2000` | 锁等待超时（毫秒，范围 `500–15000`） |
| `INPATIENT_CDM_POOL_SIZE` | 否 | `2` | 只读连接池常驻大小（范围 `1–8`） |
| `INPATIENT_CDM_MAX_OVERFLOW` | 否 | `2` | 只读连接池最大溢出（范围 `0–8`） |

连接层固定下发 PostgreSQL 会话参数：
`-c default_transaction_read_only=on -c timezone=Asia/Shanghai -c search_path=pg_catalog`。

## 三、PostgreSQL 最小权限账号授权示例

运行病历质控业务端只读账号仅允许访问 `ward.clinical_roster_v1`，禁止授予任何写权限及其他模式/表读取权限：

```sql
-- 在独立在院库 medqc_inpatient_cdm 中由管理员执行
REVOKE ALL ON DATABASE medqc_inpatient_cdm FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA ward FROM PUBLIC;

GRANT CONNECT ON DATABASE medqc_inpatient_cdm TO medqc_running_reader;
GRANT USAGE ON SCHEMA ward TO medqc_running_reader;
GRANT SELECT ON ward.clinical_roster_v1 TO medqc_running_reader;
```

## 四、上线前置条件与待现场核实项

在将每日凌晨正式调度开关（`running_qc_daily_schedule.enabled`）从默认关闭调整为正式开启前，必须逐项完成以下前置核实：

1. **独立在院同步链路就绪**：数据同步侧 PR #295 R2 已合入并完成独立库 `medqc_inpatient_cdm` 部署、定时冻结任务与午夜封存巡检，确保每日凌晨质控窗口前已产出当日 `00:00:00+08:00` 的 `ward.clinical_roster_v1` 行。
2. **临床归属与试评转正条件（DSH 现场补证）**：
   - 在院同步当前为 `trial_only=true` / `official_eligible=false` / `completeness=partial`（缺少可靠出院清单、科室/主管医生全量字段及部分 Cache 表），所有用例自动隔离在「试评」统计口径中；仅当现场补齐权威在院状态、完整来源覆盖且通过院方校验后，方可开放正式绩效统计。
   - 核实 DSH 文书状态字段（`document_status` 与 `record_status` 一致性）、`senior_course_record.round_time` / `consultation_record.consultation_time` 为空时的内容试评口径（严禁用 `record_time` 推定临床事件时间），以及 8 例无出院时间已离院病历的现场归属。
   - 核实检验/检查明细表在 Cache 数据源中的实际表名与字段映射覆盖度。
4. **R3 结构化入院文书与缺时正文消费边界（`guard_revision=3`）**：
   - `admission_record` 按原生三键与完整 `document_id` 逐文书消费，优先使用 `data.sections`（14 项临床章节原值）与 `data.record_content`（区分 `original` / `structured`），不重复组装正文、不跨文书拼接或填补缺失章节；`Save` / `NULL` 仅保留原始状态且 `review_verified=false`，支持部分章节缺失继续进入试评。
   - `data.diagnoses` 按 `(document_id, source_table, diagnosis_id)` 独立归属对应文书（区分 `admission_record_diagnosis` 与 `admission_record_tcm_diagnosis`），校验 `last_modified_time` 与 `observed_at` 不晚于午夜截止，不拼入正文，也不充当入院依据。
   - `content_only_materials` 中 `at=null` 的 `senior_course_record` / `consultation_record` 在业务侧清除全部非事件时间字段，仅进入内容试评（如 `LX0609-03-01-05`），严禁进入时限规则（如 `LX0609-02-01-01/02/03`、`LX0609-03-01-01/04`）或用记录/提交/修改/观察时间替代实际事件时间；同一来源同时存在有时刻与无时刻文书时按单份文书分别判定时间资格。
   - 剩余接口差异：`LX0609-01-01-02` 主诉长度已消费 `data.sections.chief_complaint`，但第一诊断语义一致性因通用 `diagnosis` 表尚未纳入同步而保守保持 `S04`；`LX0609-01-01-01`（24h 入院记录时限）在仅有 A 类文书、缺少独立 `inpat_registration` 登记表时保守保持 `S04`，严禁混用登记时间与文书时间。
5. **每日定时调度默认保持关闭**：本升级包交付默认不启用生产自动定时调度，不修改现有出院 CDM 连接与终末质控排程，待院方窗口期联合验收后按需开启。
