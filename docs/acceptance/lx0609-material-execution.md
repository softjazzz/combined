# LX0609 按本次材料质控

本次修改从 c764eeb71 对照，经 #187、#188 接入在院和终末入口。正式范围由规则目录确定，52 条参与计算，31 条暂停占位。两条仅供专项验收的手术规则不加入日常任务。死亡相关四条沿用原有医学口径。

## 处理路径

原有链路中，取材、计算和显示都可能解释临床结果。新路径把规则判断和交付校验分开。箭头表示责任转交，图中方框不代表新增服务。

```mermaid
flowchart LR
  subgraph old[原路径]
    direction TB
    d[东华 → 同步 → CDM] --> t[来源合同 → 取材 → 投影 → 冻结]
    t --> e[证据读取 → 规则判断]
    e --> g[证据绑定 → 来源门控 → 归约]
    g --> o[Canonical 校验 → 客户投影 → 展示]
  end
  subgraph current[新任务]
    direction TB
    m[读取并冻结可用材料及实际读取状态] --> f[按需提取事件和关联证据]
    f --> j[程序计算或模型语义抽取后按事件裁决]
    j --> s[校验归属及合同 → 保存同一结论]
    s --> dr[医生查看确定问题和整改建议]
    s --> ad[管理员查看全部结果和异常]
  end
```

|原步骤|处理方式|现在的责任|
|---|---|---|
|1 东华接口、2 数据同步、3 CDM|保留系统边界|应用不负责签发同步凭据。只消费已取得的材料|
|4 来源合同校验|保留安全部分|校验只读连接和病例归属，不能把查询失败解释成零行|
|5 自动取材、6 材料投影、7 冻结快照|共用一次材料输入|按存在的列读取。处置时间、报告状态、项目编号、采样时间属于可选列。缺某列不让整张表失效|
|8 证据读取|按规则需要组织事实|保留原始记录与事件身份。允许一般病程的规则可合读查房，明确限定的文书不能互代|
|9 规则执行|临床判断归属点|不对全病历做一次无边界的模型抽取。按任务提取可核对的字段，一篇文书允许多条处置|
|10 证据绑定、11 来源覆盖门控|按本次引用校验|一次解析引用。适用性与其他结论分别检查。新任务不以整表已同步证明作为读取前提，不能用未见材料指控医生|
|12 结果归约、13 Canonical 校验|保留结构与身份校验|保留唯一结果及证据。合同损坏不得生成临床结论。已确认的问题与未核实的其他事件分别保存|
|14 客户安全投影、15 前端|分角色读取|服务端限制医生可见内容，前端按返回语义展示。正式返回项、暂停占位、技术失败分别计数|

## 关键边界

- 在院与终末分别由 SichuanQCService 和 running_final_bundle_service 进入材料执行上下文。每个请求离开时恢复原上下文。不能通过重算来修饰历史任务。
- 来源记录仍兼容 cdm-auto-v1。保留旧数据字段和历史适用性回执的读取，未新增签发端、就绪名单、完整性配置或数据库迁移。取材发生在执行前，不能依赖规则上下文才能选到必要的列。
- 八条首批规则有独立的事件判定和已见触发材料处理。其他规则通过共用的引用检查和各家族实现迁移。明确证实的互斥事实可用于不适用。单纯没有看到一份文书不等于医生漏写。
- CT/MRI 一份正式报告只能证明该份报告存在。医嘱、检查实例、报告项目分别保留，不能凭名称、时间或编号碰巧相等硬配。报告未撤回、可归属，且执行范围足以确定、各项均匹配，才允许整例合规。
- 危急值同篇多次处置按各自的引文、时间和归属处理。已证实 6 小时以内含边界的处置即可判及时。晚处置未明确首次时交管理员核对。明确首次且确已超时才形成问题。程序不把补记日期直接当成处置日期。
- 模型响应无法解析、输出截断和有效的语义未知分别处理。调用模型之前保护身份信息，草稿生成使用相同的隐私处理。保存信封与角色过滤属于交付边界。
- 既有接口和冻结数据仍有兼容逻辑。部分规则保留旧原因码和旧数据读法。不得据此将所有受阻条件标作已经解决。

## 本轮删除和保留的判断

|位置|变化|保留的限制|
|---|---|---|
|case_material_capture、source_evidence_reader、automatic_material_scope|同一次取材按来源记录读数和失败。保留 v39 注册表和历史指纹读法，新增可选列时只读取存在的列|冻结、截断、病例归属必须可追溯。未获得的检查实例或实际书写时间不能用同步时间填补|
|material_review、RuleDecision、decision_binding|沿用原执行器与判定对象。按任务隔离执行上下文，解析事实引用后复用文书索引，适用性校验与其他结论校验互斥|材料缺失不能单独支持缺陷。历史调用者使用原有语义，尚未删掉全部旧分支|
|各规则家族|危急值 v3 对一篇文书提取多个动作，分别绑定原文、执行状态、时刻和事件。肿瘤出院计划用语义抽取。阶段小结复用同一轮判定。首程和入院记录区分实际书写与晚提交|模型引文校验只验证出处，无法保证语义总是正确。通用病程可合读查房，特定级别或指定文书仍有独立限制|
|Canonical、customer_renderer、remediation_copy_service|结构错误可拒绝交付，已有事件和具体缺口分别呈现。整改说明引用已确认的结论，草稿请求沿用隐私包装|旧状态和旧文案映射仍兼容。旧规则仍有基于原因码的保护，不能将其整体移除|
|custom_qc_workspace_service、角色投影、前端|读回已保存内容，在服务端隔离明细。启用结果、暂停占位、技术失败独立计数。界面不从提示文字反推是否完成|医生只读确定问题及证据建议。管理员核查未决事件、技术异常与病例执行情况。缺历史分母时不猜测|

相对实验路径，移除 9 个不再调用的辅助函数。涉及危急值两处旧处置读取、检查上下文、入院材料与锚点、来源观测与失败判断、病理结果完整性和旧冻结范围。删除的是重复实现，原先由这些函数承担且仍有必要的校验由现行路径负责。

- `_critical_value_disposition_from_row`、`_course_critical_value_dispositions`、`_typed_context`
- `_admission_material_ready`、`_approved_admission_anchor_available`、`_has_source_observation`
- `_snapshot_source_failed`、`_has_complete_pathology_result`、`_freeze_scope`

## 隔离验证

在 apps/medqc-web/backend，使用项目已有依赖、合成身份和临时 SQLite，勿指向业务库。

```powershell
$env:DATABASE_URL = 'sqlite:///:memory:'
$env:JWT_SECRET = 'synthetic-only'
$env:MEDQC_CLINICAL_SOURCE_MODE = 'legacy_compat'
python -m pytest --confcutdir=tests/unit -q tests/unit/test_material_execution_entry.py tests/unit/test_material_release_52_end_to_end.py tests/unit/test_material_release_decision_contract.py tests/unit/test_qc_poc_material_to_verdict.py tests/unit/test_critical_value_material_events.py tests/unit/test_qc_material_exam_verdict.py tests/unit/test_qc_result_role_projection.py
python -B scripts/run_luxian_0609_quality_gate.py --profile pr-no-model --gate-group all
```

三组合成 CDM 输入通过在院或终末实际规则服务、保存和角色读回。空材料、时间边界与超时对照能证明执行链。每条规则的正例、反例、模型与医学验收需分开记录。模拟有列的样本不能证明医院接口已经提供该列，模拟关联键也不能证明医院的实际关联质量。
