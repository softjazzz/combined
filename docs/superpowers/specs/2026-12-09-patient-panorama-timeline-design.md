# MedQC「30 秒 AI 病历速读 + 质控断链面板」需求与接口契约（前后端协作版）

- **日期**：2026-12-09
- **目标分支基线**：`codex/business-agent-integration`（`d8338f950`）
- **协作分工**：后端接口、缓存、脱敏与权限及前端集成由 Antigravity 实现；UI 视觉设计稿由 Claude 完成。

---

## 1. 背景与核心目标

住院 7 至 20 天的复杂患者往往有数十至上百份分散文书（入院、首程、查房、会诊、手术、抢救、转科、检验检查、出院）。为避免与医院既有 HIS 患者 360 视图重复，本功能收窄定位为质控工作台 / 病历对比抽屉内的 **「30 秒 AI 病历速读 + 质控断链面板」**。

**核心目标**：在不破坏现有文书阅览和质控流程的前提下，仅聚焦传统 360 视图不具备的 3 项差异化价值：
1. **一句话全病程总览 + 诊断演变链**（`入院拟诊 -> 并发症/已排除 -> 出院确诊`，带推理依据与可点击原文溯源 `source_doc_ids`）；
2. **关键诊疗转折 + 质控断链双向联动**（只展示 3–8 个关键临床转折日，与 `qc_summary.defects` 权威确认缺陷同屏联动高亮，并单独区分缺失记录类断链）；
3. **即拿即用 3 类临床角色汇报卡**（`handover` 交接班 / `chief_round` 主任查房 / `mdt` MDT 会诊汇报稿，支持一键复制纯文本且零 PHI）。

### 非目标与反目标
- **不默认平铺展示全部原始文书列表**（原文阅读由现有 `CurrentMedicalRecordDrawer.vue` / `QCRecordCompareWorkbench` 负责，本面板仅在底部提供按需折叠的「展开全部日期索引（含未标注时间）」）；
- 不替代现有「诊疗完整性」页签（`ClinicalCompletenessPanel.vue` 原样保留）；
- 严格只读临床与质控业务数据，不修改病案首页、结算清单、正式质控结果或业务库表结构（保持 Alembic `067` 不变）；
- 绝不允许每次打开或切换角色视角重新调用大模型；
- 绝不允许大模型编造不存在的 `document_id`、日期或事实；
- 绝不允许绕过三键授权、医生/科室作用域或出站患者隐私脱敏门禁。

---

## 2. 方案选定与页面挂载入口

采用 **方案 A（嵌入病历查看主链路 + 两层渐进加载 + 内容哈希缓存）**。

### 关键挂载入口（已按当前工作台真实路由核实）
为了确保日常运营、质控复核与本地样本池都能直接看到，前端组件 `PatientPanoramaPanel.vue` 设计为**独立可复用面板**，接入两处宿主：
1. **主入口（最高频）**：`CurrentMedicalRecordDrawer.vue` / `QCRecordCompareWorkbench`
   - 覆盖「病历池（`/workstation-v5/worklist`）」「运行/终末病历（`QcRecordResultListView`）」「客户样本验证（`CustomerSampleValidationView` 含本地 20 份样本池）」点开病历后的查看场景。
2. **次入口**：`WorkstationV4DetailView.vue`
   - 覆盖首页生成/首页质控/结算质控阶段队列的详情视图，在顶部主页签新增 `panorama`（「诊疗全景」），排在「病历详情」右侧。

> 两种宿主通过统一回调事件 `@open-document(payload: { documentId: string; documentType?: string })` 承接“点击时间轴节点/速览要点跳转原文”，由各自宿主切回对应的文书阅读器并高亮目标文书。

---

## 3. 权限、安全与隐私边界（后端强制守卫）

1. **角色与作用域矩阵（与 `emr_render.py` / `doctor_case_scope.py` 对齐）**：
   - 允许访问角色：`admin`、`super_admin`、`sync_admin`、`qc_manager`、`dept_qc`、`dept_director`、`doctor`（不放开无权读取病历原文的 `qc_staff`、`coder`、`reviewer`）。
   - 三坐标强制非空 `(institute_id, patient_id, visit_id)`；缺省时仅允许在授权院区范围内唯一解析，重号 fail-closed 返回 409。
   - `dept_qc / dept_director` 强制限制在本科室授权范围；`doctor` 强制限制在本人名下病例范围（在 `doctor_case_scope.py` 显式登记 `GET /skeleton` 与 `POST /summary` 的三键作用域校验）。
   - **LLM 触发与强制刷新权限**：
     - `POST /summary`（`force_refresh=false`）：所有上述有权限角色均可触发（命中缓存直接返回，未命中时走单飞并发锁生成并共享缓存）；
     - `force_refresh=true`（强刷重写缓存）：仅允许管理角色（`admin / super_admin / sync_admin / qc_manager`），非管理角色传入时返回 403，前端对非管理角色隐藏“重新提炼”按钮。
2. **已保存质控缺陷（`qc_summary`）挂接权限**：
   - 严格复用 `saved_result_access.py` 与 `require_donghua_proof` 校验：管理角色与本科室 `dept_qc / dept_director` 按既有合同读取最新客户安全结果；`doctor` 仅在其本人授权病例范围内返回只读 `non_compliant` 摘要；无权或未命中回执证明时 fail-closed 返回 `qc_summary = null`，绝不阻塞时间轴主视图。
3. **出站隐私红线**：
   - 送模前先从当前病例登记/首页/文书头采集已知患者标识，强制包裹在 `luxian_0609_case_identity_scope` 内执行 `redact_luxian_0609_patient_privacy` 与出站零残留门禁；
   - 若残缺病例触发隐私门禁阻断，返回 `summary_status = "privacy_blocked"`，前端保留完整确定性时间轴骨架，仅在 AI 速览条显示受控提示。

---

## 4. 后端两阶段 API 契约（供前端直接对接）

### 4.1 阶段一：`GET /api/v1/patient-panorama/{visit_id}/skeleton`
- **耗时目标**：< 300ms（0 次 LLM 调用，严格只读）
- **Query 参数**：`institute_id`、`patient_id`（建议前端始终从 `PatientRecord` 显式传齐三坐标）
- **返回结构（`data` 字段）**：
```json
{
  "schema_version": "patient-panorama-v1",
  "case_ref": {
    "institute_id": "string",
    "patient_id": "string",
    "visit_id": "string"
  },
  "header": {
    "department": "呼吸内科",
    "admission_date": "2026-06-01",
    "discharge_date": "2026-06-12",
    "hospitalization_days": 12,
    "hospitalization_status": "discharged",
    "document_count": 24,
    "key_event_count": 6,
    "confirmed_defect_count": 2
  },
  "content_hash": "sha256-hex",
  "summary_status": "cached | pending | unavailable | privacy_blocked",
  "generated_at": "2026-12-09T20:40:00+08:00",
  "can_force_refresh": true,
  "days": [
    {
      "day_key": "day-1",
      "day_index": 1,
      "date": "2026-06-01",
      "label": "第 1 天（2026-06-01）",
      "is_untimed": false,
      "events": [
        {
          "event_id": "evt-1",
          "document_id": "doc-uuid-1",
          "document_type": "admission_record",
          "category": "admission | course | exam_lab | consultation | surgery | rescue | transfer | discharge | other",
          "category_label": "入院",
          "title": "入院记录",
          "time": "2026-06-01 09:10",
          "snippet": "单行安全预览文本（<=80字）",
          "defect_count": 1,
          "defect_rule_ids": ["LX0609-01-01-02"]
        }
      ]
    }
  ],
  "deterministic_diagnoses": [
    {
      "stage": "admission | course | discharge",
      "label": "初步诊断",
      "diagnosis": "社区获得性肺炎",
      "date": "2026-06-01",
      "source_doc_ids": ["doc-uuid-1"]
    }
  ],
  "qc_summary": {
    "available": true,
    "confirmed_defect_count": 2,
    "defects": [
      {
        "rule_id": "LX0609-08-01-05",
        "rule_name": "出院记录：诊疗经过不全面或不详细",
        "finding": "未明确记录病情演变过程",
        "source_doc_ids": ["doc-uuid-24"]
      }
    ]
  },
  "ai_summary": null
}
```
> 当 `summary_status === "cached"` 时，`ai_summary` 直接内嵌在 `skeleton` 响应中，前端无需发第二次请求。

### 4.2 阶段二：`POST /api/v1/patient-panorama/{visit_id}/summary`
- **触发时机**：当 `skeleton.summary_status === "pending"` 时**不自动发起**，前端先秒出确定性骨架、结构化诊断与质控断链，仅在用户手动点击「生成 AI 速读」时发起（`force_refresh: false`，带 `AbortController`，切换病例时立即取消）；或管理角色点击「重新提炼」传入 `force_refresh: true`。已命中缓存（`summary_status === "cached"`）时由阶段一直接返回，无需点击也无需调用模型。
- **请求体**：`{ "institute_id": "...", "patient_id": "...", "force_refresh": false }`
- **返回结构（`data` 字段）**：
```json
{
  "schema_version": "patient-panorama-v1",
  "content_hash": "sha256-hex",
  "summary_status": "ready | cached | failed | unavailable | privacy_blocked",
  "generated_at": "2026-12-09T20:40:00+08:00",
  "cache_hit": false,
  "notice": "AI 辅助提炼，仅供参考，请以原始病历为准",
  "error_message": null,
  "ai_summary": {
    "one_line_summary": "一句话 30 秒病情总览（<=120字）",
    "diagnosis_evolution": [
      {
        "stage_label": "入院拟诊",
        "diagnosis": "肺部感染待查",
        "status": "suspected | confirmed | ruled_out | complication",
        "reasoning": "简短临床依据说明",
        "date": "2026-06-01",
        "source_doc_ids": ["doc-uuid-1"]
      }
    ],
    "day_highlights": [
      {
        "day_key": "day-1",
        "headline": "入院完善检查并启动经验性抗感染",
        "key_changes": ["胸部CT提示右下肺渗出", "予头孢哌酮舒巴坦静滴"],
        "source_doc_ids": ["doc-uuid-1", "doc-uuid-2"]
      }
    ],
    "role_views": {
      "handover": {
        "title": "交接班 1 分钟速览",
        "current_status": "当前病情与生命体征概要",
        "watch_points": [{ "text": "关注点描述", "source_doc_ids": ["doc-uuid-10"] }],
        "pending_actions": [{ "text": "待跟进检查/治疗", "source_doc_ids": ["doc-uuid-12"] }]
      },
      "mdt": {
        "title": "MDT 会诊汇报稿",
        "case_brief": "病例核心摘要",
        "key_dilemmas": [{ "text": "当前诊疗难点", "source_doc_ids": ["doc-uuid-8"] }],
        "discussion_points": [{ "text": "拟请多学科讨论问题", "source_doc_ids": ["doc-uuid-9"] }]
      },
      "chief_round": {
        "title": "主任查房摘要",
        "course_trajectory": "整体病情走向与转折点",
        "treatment_response": "主要治疗反应评价",
        "risk_alerts": [{ "text": "高风险警示或质控关注点", "source_doc_ids": ["doc-uuid-15"] }]
      }
    }
  }
}
```

### 4.3 缓存策略（零 DB 迁移）
- 进程内 LRU（256 份）+ 本地文件持久化缓存（`backend/data/panorama-cache/<sha256>.json`，上限 500 份，文件名无 PHI，目录加入 `.gitignore`）；
- 同一 `cache_key` 使用异步 single-flight 锁防并发重复调模型。

---

## 5. 前端交互与视觉定稿规范（「30 秒 AI 病历速读 + 质控断链面板」）

1. **视觉体系**：严格遵循项目现行 **V7.1 Liquid Glass** 规范（复用 `--mq-*` Token，不修改共享保护文件，私有样式单独放 `patient-panorama.css`）。
2. **自上而下 4 层信息架构（去 360 化，30 秒可读性优先）**：
   - **层 1 · 顶部纯蓝玻璃 Hero 速览卡**：
     - 顶部元信息条：`AI 病历速读` 标识 + 科室 / 入出院日期 / 住院状态；右侧展示缓存状态与时间（`已缓存 · MM-DD HH:mm`，取自 `generated_at`）、仅在 `can_force_refresh === true` 时显示「重新提炼」按钮（`force_refresh: true`）。
     - 中部：左侧大号一句话 AI 总览（`one_line_summary`）；`pending` 且未点击时展示「病历骨架、结构化诊断与质控断链已就绪」提示条 + 醒目的白色主按钮「生成 AI 速读」（0 次模型调用）；点击生成中显示 3 行轻量骨架占位 +「AI 提炼中 · 约 10–25 秒」提示；右侧紧凑 3 项指标玻璃窗（住院天数、文书数、质控断链数；当 `qc_summary === null` 时质控断链显式显示 `—` 而非 `0`）。
     - 底部固定合规提示：`AI 辅助提炼，仅供参考，请以原始病历为准`。
   - **层 2 · 诊断演变轨道卡**：
     - `ai_summary` 就绪前展示 `deterministic_diagnoses` 确定性结构化诊断节点；就绪后平滑切换为 `diagnosis_evolution`（含 `suspected / complication / ruled_out / confirmed` 语义节点与徽章、简短推理依据、日期与可点击文书溯源胶囊）。
     - `<= 4` 个节点走水平轨道，`5–6` 个节点自动切为 3 列网格避免窄列挤压。
   - **层 3 · 双栏主体（约 58% / 42%，窄屏上下堆叠）**：
     - **左栏「关键诊疗转折」**：AI 就绪时只展示 `day_highlights` 对应的 3–8 个关键转折日（标注「N 天中筛出 M 个转折日」），每日头部带 `DAY X`、日期、AI 标题、关键变化要点、文书溯源胶囊以及当日质控断链计数徽章；AI 未就绪/降级时按关键事件日（入院/手术/会诊/抢救/转科/出院）展示骨架；全量日期与 `untimed` 收入底部可折叠的「展开全部日期索引（含未标注时间）」。
     - **右栏「质控断链（已保存结果 · 只读）」**：
       - `qc_summary === null`：展示空盾牌提示「当前暂无已授权质控结果：无权查看或尚未执行质控，不代表本病例没有问题」；
       - `qc_summary.available && confirmed_defect_count === 0`：展示「已完成质控 · 未发现已确认断链（仍请以人工复核为准）」；
       - 存在缺陷时：顶部双色进度条区分「锚定到文书」与「缺失记录类」数量；锚定类卡片带 `rule_id`、`D{day} · 文书名` 与「定位原文」按钮，缺失记录类（`source_doc_ids` 为空）使用浅琥珀卡片 +「缺失记录类」标签且不展示定位按钮。
       - **双向联动**：点击左侧某日的质控断链徽章，右侧自动高亮该日关联断链；点击右侧某条断链，左侧自动高亮对应转折日（若该日不在转折日中，自动展开底部「全部日期索引」定位）。
   - **层 4 · 底部角色汇报卡**：
     - 分段切换「交接班 1 分钟速览（`handover`）」「主任查房摘要（`chief_round`）」「MDT 会诊汇报稿（`mdt`）」三视角零延迟切换，右侧提供「一键复制纯文本」（仅复制当前角色脱敏汇报文本，不带任何患者标识，复制后给出 2 秒反馈）。
     - 严格对齐后端契约：首栏纯文本字段（`current_status` / `course_trajectory` / `case_brief`）及 `chief_round.treatment_response` 以纯文本展示，不伪造溯源按钮；列表项（`watch_points` / `pending_actions` / `key_dilemmas` / `discussion_points` / `risk_alerts`）带 `source_doc_ids` 溯源胶囊。
3. **渐进、降级与多宿主挂载**：
   - 宿主入口：主入口接入 `CurrentMedicalRecordDrawer.vue` 与 `QCRecordCompareWorkbench.vue`（覆盖病历池、运行/终末病历、质控结果对照抽屉及本地 20 份样本验证池），次入口接入 `WorkstationV4DetailView.vue` 顶部主页签「AI 速读」（排在「病历详情」右侧）。
   - `summary_status` 降级态（`failed` / `privacy_blocked` / `unavailable`）：Hero 内显示对应受控提示条（`failed` 态对所有可读角色提供「重试提炼」传 `force_refresh: false`），角色汇报卡置灰提示「角色汇报卡需 AI 提炼，当前不可用」，骨架与质控断链 100% 可用。
   - 切换病例时通过 `AbortController` 取消在途请求，防止旧结果回写串台。
