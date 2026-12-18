# Luxian 0609 27-Case Long-Term Regression Acceptance Baseline

本目录固化本机“客户样本验证”1026 病历集全部 **27 份真实病历**（`C01`–`C27`，含 26 份终末病历 + 1 份运行病历 `C24`，重点覆盖 ICU `359787`=`C06`）× **52 条正式启用规则**（共 `1,404` 项）的长期回归验收基线。

> **隐私与安全红线**：仓库内仅保存匿名基线清单（`baseline_manifest.json`）、可复用执行脚本（`run_baseline_regression.py`）与验收说明（本文件）。任何真实患者原始病历、正文、模型原始输入输出、数据库凭据及 API Key **严禁**提交 GitHub 或写入复审 ZIP，仅留存在本机受保护目录。

## 一、固定基线配置

- **病历集**：`cdf32a15-cdc6-5ed7-b022-465b39bf3c3b`（`C01`–`C27` 固定顺序，26 `final` + `C24 running`）
- **正式规则集**：`luxian_0609` 52 条正式启用规则（暂停规则不计入）
- **固定对照版本**：
  - 生产旧版基线：`9d2d7803e1a00256f60d0b6170aa14c080eb177b`
  - 修复前候选基线：`07b03f8ceaec16d1416037fcd72e21340c2d0072`
- **固定模型与参数**：`alibaba / qwen4-35b-a3b`（`temperature=0.2, top_p=0.9, max_tokens=16384, enable_thinking=True, thinking_budget=256, timeout=120s`）
- **不可变原则**：`baseline_manifest.json` 为只读对照基线，**不得**随候选版本自动覆写；仅在经独立复审批准后以新版本号演进。

## 二、输入一致性与表外消费核验

每次复跑必须同时核对两层指纹：
1. **表内结构与内容指纹**：27 份病历逐表行数（`table_row_counts`）、字段结构（`table_columns`）及规范化内容 SHA-256（`table_hashes`）；
2. **表外实际消费材料指纹**：`optional_views`（含 `discharge_prescriptions`）、`programmatic_sources`（27 源）、`queries`（106 项原生查询结果）、`documents`、`read_contract` 与 `bundle_consumed`（`medical_text_hash`、`evaluation_horizon`）。

## 三、分层验收标准（区分确定性判断与模型波动）

| 类别 | 验收标准 | 失败判定 |
|---|---|---|
| **确定性规则与安全护栏** | 100% 与基线预期一致（如 `C16`/`C18` `08-02-02` 3/3 `compliant`；`C14/C15/C17/C21/C25` 死亡 4 规则 3/3 `not_applicable`；`C01/C05/C07/C08/C10/C12` 死亡 4 规则 3/3 `data_gap`；`C22` 3/3 `not_applicable`；复制病历 `12-01-01/02` 与危急值 `06-04-01/02` 零回退） | 出现任意 1 项确定性偏离即视为**回退阻断** |
| **原有确定问题保留（103 项）** | 除已登记的模型波动例外项（需 3 轮同输入复测确认）外，不得出现未经解释的确定问题消失 | 确定性漏判即视为**P0 阻断** |
| **ICU `359787`（`C06`）** | 52 条规则状态与原因码零回退（`19 compliant / 3 non_compliant / 23 not_applicable / 7 data_gap / 0 technical_failure`） | 出现确定性状态/原因回退即阻断 |
| **新增技术失败** | 除已登记的既有例外 `C04 LX0609-09-01-02` 外，不得新增任何确定性 `technical_failure` 或合同违例 | 任意新增 3/3 必现技术失败即 **P0 阻断** |
| **模型随机波动项（`temperature=0.2`）** | 对首轮状态变化的模型类规则组合追加 R2、R3 同输入真模型复测；若同版本 3 轮内呈现振荡且未改动该规则代码，记为模型波动 | 若 3/3 轮持续偏离且与本次代码改动相关，升格为程序回退 |
| **隔离持久化与双角色 API 读回** | 全部可交付项 100% 写入隔离 SQLite、重启引擎后管理员与医生双角色读回一致，且医生端零 `data_gap` / 技术诊断 / PHI 泄露 | 任意落库失败、读回不一致或字段泄露即阻断 |

## 四、复用命令示例

```bash
# 1) 仅校验 27 例表内+表外（optional_views/queries）材料指纹一致性
python -B -X utf8 apps/medqc-web/backend/tests/regression_baselines/luxian_0609_27case_baseline/run_baseline_regression.py \
  --repo <COMBINED_REPO_ROOT> --tag candidate --out <TMP_OUT_DIR> --capture-only

# 2) 执行完整 27×52=1,404 真实模型对照 + 隔离 SQLite 落库与双角色读回
python -B -X utf8 apps/medqc-web/backend/tests/regression_baselines/luxian_0609_27case_baseline/run_baseline_regression.py \
  --repo <COMBINED_REPO_ROOT> --tag candidate --out <TMP_OUT_DIR> --cases all --concurrency 4 --round 1

# 3) 对变化项与重点组合执行 R2 / R3 同输入复测
python -B -X utf8 apps/medqc-web/backend/tests/regression_baselines/luxian_0609_27case_baseline/run_baseline_regression.py \
  --repo <COMBINED_REPO_ROOT> --tag candidate --out <TMP_OUT_DIR> --case-rules-json <FOCUS_JSON> --concurrency 4 --round 2
```
