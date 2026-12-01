# 质控资料目录配置模块设计文档（一期 · 方案 A）

**日期**：2026-11-29  
**分支**：`codex/qc-reference-catalog-config`（基于 `codex/business-agent-integration` `5e73420ca`）  
**状态**：待确认

---

## 1. 背景与目标

当前 LX0609 质控体系中，医院高频调整的四份临床资料目录均以静态 CSV 或代码常量固化，医院无法在页面上按本院口径维护：

1. **手术/操作分级目录**（含四级手术、介入治疗与床旁操作排除）：静态文件 `apps/medqc-web/backend/app/data/surgery_procedure_catalog_2025.csv`（6,513 项）+ `surgery_procedure_catalog.py` 内置排除清单，前端仅有只读查看页 `SurgeryProcedureCatalogView.vue`。
2. **特殊使用级抗菌药物目录**（`LX0609-05-01-06`）：硬编码 7 种药品在 `antimicrobial_action_extraction.py`。
3. **重点抗菌药物目录**（`LX0609-05-01-04`）：硬编码 7 大类 25 种药品在 `key_antimicrobial_catalog.py`。
4. **有创操作目录**（`LX0609-10-03-01`）：静态文件 `luxian_0609_invasive_procedure_catalog_2026.csv`（92 项）。

本需求将现有「手术操作分级目录」升级为统一的 **「质控资料目录配置」** 模块，使医院能够在内置默认基线之上，按院区维护这 4 份目录（单条增删改/停用/还原、CSV 批量导入、一键恢复默认），并真正接入 LX0609 引擎执行且随任务冻结版本。

### 目标（Goals）
- 统一前后端入口，支持 4 份核心目录的分 Tab 查询、编辑、停用/恢复、CSV 批量导入、下载模板与恢复默认基线。
- 严格按院区（`institute_id`）持久化增量覆盖（Overlay），不污染其他院区与内置基线。
- LX0609 新发起质控任务时将 4 份目录的有效覆盖与版本哈希冻结进任务元数据，执行期通过 `ContextVar` 生效；历史质控结果在读取/校验时同样按原任务冻结目录校验，不被后续目录修改破坏。
- 写操作严格基于持久账号角色与院区鉴权（本院 `admin`/`qc_manager` 与全局 `admin`/`super_admin` 可写；`qc_staff` 及科室只读角色仅可只读查看）。

### 非目标（Non-Goals）
- 一期不包含其余 7 份低频/跨院 LIS 映射字典（危急值标记、血/尿常规 LIS 码、输血前项目别名、局麻豁免、淋巴结病种术式、化疗药目录、通用抗菌药词干），留待二期按同一 Overlay 框架扩展。
- 不支持自定义任意正则表达式（仅支持纯文本名称、字面别名与字面排除词，避免 ReDoS 与语法故障）。
- 不回溯重跑或改写历史已保存质控结果。

### 反目标（Anti-Goals）
- 严禁修改目录后导致既有历史质控结果在查看/渲染时校验失败（例如 `LX0609-10-03-01` 有创操作名称校验或 `LX0609-05-01-04` 重点药数量上限校验失败）。
- 严禁某院区修改目录影响另一院区，或导致无配置院区/现有离线测试行为改变。
- 严禁删除旧路由 `/workstation-v5/customer-sample-validation/surgery-catalog` 或破坏既有 `GET /api/v1/qc/sichuan/surgery-procedure-catalog` 契约。

---

## 2. 方案对比与选型

| 维度 | 方案 1：内置基线 + 院区增量覆盖（Overlay）+ 任务级 `ContextVar` 冻结（**已选定**） | 方案 2：按院区整表拷贝入库（Full Copy） |
| --- | --- | --- |
| 持久化内容 | 仅存本院 `upserts`（新增/覆盖）与 `disabled`（停用基线键）及 `revision`/`sha256` | 每院复制完整 6,513+ 条记录 |
| 官方基线升级 | 升级国家版手术目录时，本院仅改过的几十条四级手术/排除项自动保留 | 难以与官方新版目录自动合并 |
| 任务冻结开销 | 仅冻结增量补丁与哈希，体积通常 < 10KB/任务 | 整份快照 > 500KB/任务 |
| 向后兼容 | 未配置院区与旧任务无缝沿用内置基线，零迁移成本 | 需要为每个院区初始化全量数据 |

**选定原因**：方案 1 兼顾未来国家基线升级、任务级可复现冻结体积与零回归兼容性，且与仓库已有的 `clinical.selected` / `case_material` / `transfusion_extraction_scope` `ContextVar` 上下文机制完全一致。

---

## 3. 数据模型与持久化设计

### 3.1 统一注册与 4 份目录契约

新建单一权威服务 `apps/medqc-web/backend/app/services/qc_reference_catalog_service.py`，定义 4 个目录键 `CATALOG_KEYS`：

| `catalog_key` | 中文名 | 主键（归一化） | 条目字段 | 对应影响规则 |
| --- | --- | --- | --- | --- |
| `surgery_procedure` | 手术分级目录 | `code`（NFKC 去空白大写） | `code`, `name`, `category`（`手术`\|`治疗性操作`\|`诊断性操作`\|`介入治疗`）, `effective_level`（`""`\|`一级`\|`二级`\|`三级`\|`四级`）, `note` | `LX0609-04-01-03`（四级手术 MDT）及全部 18 条手术类规则 |
| `special_antimicrobial` | 特殊使用级抗菌药物 | `name`（NFKC 去首尾空白） | `name`, `aliases: list[str]`, `exclude_terms: list[str]`, `note` | `LX0609-05-01-06`（特殊级抗菌药专家会诊/查房） |
| `key_antimicrobial` | 重点抗菌药物 | `name`（NFKC 去首尾空白） | `name`, `category`, `aliases: list[str]`, `exclude_terms: list[str]`, `note` | `LX0609-05-01-04`（两个以上重点抗菌药联用前送检） |
| `invasive_procedure` | 有创操作目录 | `code`（NFKC 去空白大写） | `code`, `name`, `note` | `LX0609-10-03-01`（有创操作记录） |

**规则说明**：
- **名称/别名安全编译**：内置基线条目在未被覆盖时完全保留原有精确正则与口径（如 `key_antimicrobial_catalog.py` 25 条内置复方规则与 `surgery_procedure_catalog.py` 6,513 条基线）；一旦医院新增或覆盖某条目，均通过 `re.escape` 编译字面 `name` + `aliases` 并用字面 `exclude_terms` 排除（如“去甲万古霉素”），禁止用户输入任意正则。
- **手术目录覆盖、停用与重名规则（工程约定）**：
  - 院区对某 `code` 显式设置了覆盖条目时，覆盖条目优先于 `_SKIN_SUTURE_OPERATION_SUBCATEGORIES`（`86.59`/`86.28`）与补充操作清单；将 `category` 设为 `手术` 且 `effective_level` 设为 `四级`，即触发 `LX0609-04-01-03`。
  - 停用（`disabled`）某基线手术/操作编码时，`classify_surgery_procedure()` 返回显式非手术哨兵（`category="停用不触发"`, `effective_level=""`, `source="hospital_disabled"`, `is_surgery=False`），且该检查位于 `_SKIN_SUTURE_OPERATION_SUBCATEGORIES` 与一切兜底逻辑之前，确保 `catalog_surgery_state(row) is False` 且 `is_non_surgical_procedure_order(row) is True`——停用基线手术真正不再触发全部 18 条手术规则，停用基线操作也不会因回退到首页/医嘱类型而被误升格为手术。
  - 为保持 `code <-> name` 严格一一对应，新增或覆盖条目若与其他**启用中**的编码出现归一化 `name` 重名，写接口与 CSV 导入直接返回 `422` 并指明冲突编码。
- **特殊使用级抗菌药物跨规则边界与别名匹配（工程约定）**：
  - 停用某基线特殊级抗菌药（例如本院将“头孢吡肟”或“氨曲南”降为限制使用级）仅将其移出 `LX0609-05-01-06` 的特殊级触发集合，**保留**在 `ANTIMICROBIALS` 通用抗菌药集合中，不影响 `LX0609-05-01-02`/`03`/`05`；新增自定义特殊级抗菌药（如“替加环素”）则同时纳入 `05-01-06` 与通用抗菌药集合。
  - 配置的 `aliases` 与 `exclude_terms` 同时作用于 `05-01-06` 的**医嘱触发**与**病程/会诊支持文书匹配**（`timely_named_docs` 匹配规范名或任一别名且尊重排除词），确保医嘱写商品名、会诊写通用名或别名都能正确关联。

### 3.2 持久化格式与并发控制

复用现有配置注册表（PostgreSQL 下 `qc.sync_config_registry`，SQLite 单库/单测下自动兼容 `sync_config_registry` 或 `qc.sync_config_registry`）：
- `namespace = "qc_reference_catalogs"`
- `config_key = f"{institute_id}:{catalog_key}"`
- `payload_json` 结构：

```json
{
  "schema_version": 1,
  "catalog_key": "special_antimicrobial",
  "institute_id": "H-A",
  "revision": 2,
  "updated_at": "2026-11-29T12:00:00Z",
  "updated_by": "admin-1",
  "updated_by_name": "院区管理员",
  "change_reason": "新增2026版特殊级抗菌药物",
  "upserts": {
    "替加环素": {
      "name": "替加环素",
      "aliases": ["注射用替加环素"],
      "exclude_terms": [],
      "note": "2026药事会新增"
    }
  },
  "disabled": []
}
```

- **版本与指纹**：由 `(catalog_key, baseline_version, sorted(upserts), sorted(disabled))` 计算确定性 SHA-256（`version_hash`，界面展示 `v{revision} · {sha256[:12]}`）。
- **乐观锁**：所有写操作支持 `expected_revision`；若与库内当前 `revision` 不一致返回 `409 Conflict`。
- **体量上限与 CSV 导入语义（工程约定）**：
  - `surgery_procedure` 院区覆盖最多 2,000 条，其余 3 份目录各最多 500 条；CSV 导入支持 UTF-8 / UTF-8-BOM / GBK，单次最多 2,000 行 / 2MB，先全量校验、有非法行时返回逐行错误清单且不部分写入（原子性）。
  - CSV 模板包含可选 `status` 列（`active` / `disabled`，省略时默认 `active`），支持批量新增/覆盖与批量停用基线条目。
  - `mode="merge"`：增量合并到现有 `upserts` 与 `disabled`（对已停用基线导入 `status=active` 自动重新启用，未提及的既有覆盖与停用保持不变）。
  - `mode="replace_overrides"`：整体替换该院区该目录的全部增量层（同时替换 `upserts` 与 `disabled`），前端弹窗在提交前给出明确提示。
- **恢复默认**：`reset` 将 `upserts` 清空、`disabled` 清空并递增 `revision`，保留最后修改人与操作理由。

---

## 4. LX0609 引擎接入与任务冻结设计

### 4.1 运行时 `ContextVar` 注入

在 `qc_reference_catalog_service.py` 提供：
- `QcReferenceCatalogBundle`（不可变数据结构，携带 4 份目录已编译好的运行时索引 + 版本元数据）
- `activate_qc_reference_catalogs(bundle | None)` 上下文管理器（基于 `contextvars.ContextVar`，支持嵌套与自动恢复）
- `capture_institute_catalog_snapshot(institute_id, session_factory=None) -> dict`（将本院 4 份目录的 `baseline_version`、`revision`、`sha256`、`upserts`、`disabled` 打包为任务冻结 JSON）
- `compile_catalog_bundle_from_snapshot(snapshot_dict) -> QcReferenceCatalogBundle`

4 个引擎目录模块的只读改造（默认上下文为 `None` 时 100% 走原内置基线，零性能损耗）：
1. **`surgery_procedure_catalog.py`**：`load_surgery_procedure_catalog()`、`_catalog_indexes()`、`classify_surgery_procedure()` 优先读取活跃 `ContextVar` 中的有效目录索引；若某编码命中院区显式覆盖，优先返回覆盖结果。
2. **`antimicrobial_action_extraction.py` & `antimicrobial_family.py`**：新增 `active_special_antimicrobial_matchers()` 与 `active_antimicrobial_names()`，替换 `antimicrobial_family.py` 中写死的 `_SPECIAL_ANTIMICROBIALS`，同时将医院新增特殊级药品纳入 `ANTIMICROBIALS` 识别集，保证 `LX0609-05-01-06` 既能从医嘱触发，也能在病程文本抽取中正确识别。
3. **`key_antimicrobial_catalog.py`**：`key_antimicrobials_in_order(row)` 与 `safe_specimen_display_facts(raw)` 改为读取活跃目录（条目数上限取 `len(active_key_antimicrobials())` 而非写死 25）。
4. **`extended_document/invasive_procedure_record.py`**：`load_invasive_procedure_catalog()` 与 `invasive_procedure_names()` 优先读取活跃目录。

### 4.2 任务创建冻结与执行/读取激活

- **创建任务冻结**（`qc_sichuan.py` 批量任务创建与 `qc_sample_pools.py` 样本池任务创建）：
  - 根据本次任务 `record_refs` 涉及的去重 `institute_id` 列表（若无则取发起人院区），调用 `capture_catalog_snapshots_for_institutes(institutes)`，写入 `filters_json["lx0609_reference_catalogs"]`（仅含各院区增量覆盖与哈希）。
- **任务执行激活**（`sichuan_workspace_batch_worker.py`）：
  - 对每条病历执行 LX0609 评估前，按该病历的 `institute_id` 从 `filters["lx0609_reference_catalogs"]` 编译并 `with activate_qc_reference_catalogs(bundle):` 包裹执行。旧任务无该字段时自动走内置基线。
- **历史结果读取激活**（`custom_qc_workspace_service.py`）：
  - 读取已保存 Canonical 结果信封（`get_latest_luxian_0609_record_result` / `get_previous_valid_luxian_0609_record_result` 等）时，若原任务 `filters_json` 带有 `lx0609_reference_catalogs`，同样激活该任务冻结的目录上下文，确保 `continuity_result_mapping._valid_invasive_procedure_facts` 和 `key_antimicrobial_catalog.safe_specimen_display_facts` 对自定义条目与历史停用条目始终校验通过。
- **同步单病历/规则测试入口实时激活（工程约定）**：
  - `POST /api/v1/qc/sichuan/evaluate-rule-for-visit`、`POST /api/v1/qc/sichuan/evaluate-bundle` 与 `POST /api/v1/qc/sichuan/evaluate`（`bundle_input`）按目标病历 `institute_id` 加载并激活该院区当前生效目录（离线单测无配置库时优雅回退内置基线），方便管理员修改目录后立即用单病历验证效果，无需先跑批量任务。

---

## 5. 后端 API 与权限设计

新增路由文件 `apps/medqc-web/backend/app/routers/qc_reference_catalogs.py`，前缀 `/api/v1/qc/reference-catalogs`：

| 方法与路径 | 说明 | 允许角色 |
| --- | --- | --- |
| `GET /api/v1/qc/reference-catalogs` | 返回 4 份目录概览、统计计数、版本哈希、是否可编辑、可选院区列表 | 读权限角色 |
| `GET /api/v1/qc/reference-catalogs/{catalog_key}/items` | 分页查询（支持 `institute_id`、`keyword`、`category`、`effective_level`、`source_filter`、`page`、`page_size`） | 读权限角色 |
| `GET /api/v1/qc/reference-catalogs/{catalog_key}/template` | 下载对应目录 UTF-8 BOM CSV 导入模板 | 读权限角色 |
| `PUT /api/v1/qc/reference-catalogs/{catalog_key}/items` | 新增自定义条目或覆盖内置条目（校验 `expected_revision`） | 写权限角色 |
| `POST /api/v1/qc/reference-catalogs/{catalog_key}/items/status` | 停用内置条目 / 还原内置条目 / 删除自定义条目（校验 `expected_revision`） | 写权限角色 |
| `POST /api/v1/qc/reference-catalogs/{catalog_key}/import` | CSV 批量导入（`merge` 增量合并 / `replace_overrides` 替换本院自定义覆盖） | 写权限角色 |
| `POST /api/v1/qc/reference-catalogs/{catalog_key}/reset` | 一键恢复该院区当前目录为内置默认基线 | 写权限角色 |

### 权限边界（始终从持久账号表 `SysUser` 核验，与 `core/roles.py` 保持一致）
- **全局管理员**（`sync_admin` 或未绑定院区的 `admin`/`super_admin`）：可查看与编辑任意合法 `institute_id` 的目录（与现有 `require_global_qc_rule_admin`、`saved_result_institute_scope` 平台运维口径一致；未传 `institute_id` 时读接口展示默认基线预览，写接口要求明确指定 `institute_id`）。
- **绑定院区的管理角色**（带非空 `institute_id` 的 `admin`/`super_admin`/`qc_manager`）：可查看与编辑**本院区**目录，传他院 `institute_id` 一律返回 `403`。
- **只读角色**（`qc_staff`、`dept_qc`、`dept_director`）：仅可只读查看本院区目录，所有写接口（`PUT`、`POST /status`、`POST /import`、`POST /reset`）一律返回 `403`。
- **其他角色**（纯 `doctor`、`coder` 或停用/缺机构账号）：读写一律返回 `403`。
- **向后兼容**：保留 `GET /api/v1/qc/sichuan/surgery-procedure-catalog`，内部按调用方院区读取当前生效的 `surgery_procedure` 目录并返回原有字段结构。

---

## 6. 前端交互与路由设计

- **路由**：
  - 新增规范路径 `/workstation-v5/qc-reference-catalogs`（标题：`质控资料目录配置`），同时保留 `/workstation-v5/customer-sample-validation/surgery-catalog` 指向同一组件（兼容旧链接与既有单测）。
  - 侧边栏导航（`workstationNav.ts`）与样本验证页入口文案由「手术分级目录」升级为「质控资料目录配置」。
- **页面组件**：
  - 将 `SurgeryProcedureCatalogView.vue` 升级（或抽离服务层 `qcReferenceCatalogService.ts` + 子弹窗组件）为 4-Tab 工作台：
    - 顶栏：标题、院区切换器（仅全局管理员可见）、当前 Tab 版本标签（`v{revision} · {hash}`）、下载模板、CSV 导入、恢复默认（仅 `can_edit` 可见）。
    - Tab 栏：`手术分级目录` / `特殊使用级抗菌药物` / `重点抗菌药物` / `有创操作目录`（带各 Tab 自定义覆盖计数角标）。
    - 口径与影响提示条：展示当前目录关联的质控点编号与说明，以及“修改仅影响新发起的质控任务”。
    - 汇总卡片 + 筛选栏：支持按来源筛选（全部 / 内置基线 / 本院覆盖 / 本院新增 / 已停用）、关键词搜索、手术 Tab 保留分类/级别筛选。
    - 表格与弹窗：支持新增条目、编辑覆盖、停用/恢复基线、删除自定义条目；CSV 导入弹窗展示校验错误明细；所有写按钮在只读账号下自动隐藏。

---

## 7. 留给实施阶段决定的工程细节

- 具体前端子组件拆分粒度（编辑弹窗、CSV 导入弹窗拆为独立 SFC 以保持主视图精简）。
- 全局管理员可选院区列表来源（复用现有院区列表查询，无院区数据时支持手动选择默认基线预览且写操作要求明确指定 `institute_id`）。
- 单元测试组织方式（后端专项测试 `test_qc_reference_catalogs.py` 覆盖持久化、权限、并发冲突、CSV 导入、4 条 LX0609 引擎规则覆盖生效与历史冻结结果回读；前端 Vitest 覆盖 4-Tab 渲染、编辑/导入/恢复默认与只读权限隐藏）。
