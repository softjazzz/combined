# 患者全病程「30 秒诊疗全景时间轴」需求与接口契约（前后端协作版）

- **日期**：2026-12-09
- **目标分支基线**：`codex/business-agent-integration`（`d8338f950`）
- **协作分工**：后端接口、缓存、脱敏与权限由 Antigravity 实现；UI 视觉设计与前端组件由 Claude 完成。

---

## 1. 背景与核心目标

住院 7 至 20 天的复杂患者往往有二三十份分散文书（入院、首程、查房、会诊、手术、抢救、转科、检验检查、出院）。医生在交接班、主任查房、多学科会诊（MDT）以及质控员联审时，逐篇翻阅极耗时间。

**核心目标**：在不破坏现有文书阅览和质控流程的前提下，提供一张**首屏秒出（< 500ms）、可点击回溯原文、支持角色视角秒切、顺带挂接已保存质控缺陷**的「诊疗全景时间轴」。

### 非目标与反目标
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
- **触发时机**：仅当 `skeleton.summary_status === "pending"` 时前端自动发起（带 `AbortController`，切换病例时立即取消）；或管理角色点击「重新提炼」传入 `force_refresh: true`。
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

## 5. 给 Claude 的 UI 设计与前端交互需求要点

1. **视觉体系**：严格遵循项目现行 **V7.1 Liquid Glass** 规范（复用 `--mq-*` Token、`mq-card`、`mq-segmented`、`mq-btn`，不修改共享保护文件，私有样式单独放 `patient-panorama.css`）。
2. **信息层次（30 秒可读性优先）**：
   - **顶部速览区**：紧凑 4 项核心数字（住院天数、文书数、关键节点数、关联确定问题数）+ 一句话 AI 总览（显式标明“AI 辅助提炼，仅供参考”）+ 缓存状态标识；仅当 `can_force_refresh === true` 时显示「重新提炼」按钮。
   - **角色视角切换区**：使用分段控件在「交接班 1 分钟」「MDT 会诊稿」「主任查房」三视角间零延迟切换，每条要点带可点击的原文锚点按钮。
   - **主体双栏（窄屏自动上下堆叠）**：
     - **主栏（约 65%）**：顶部轻量事件类型筛选条（全部 / 手术 / 会诊 / 抢救 / 检验检查 / 含缺陷），下方按住院天数纵向展开时间轴；每日头部显示日期与 AI 今日一句话进展（加载中显示轻量骨架条），节点卡片展示类别标签、时间、标题、摘要预览、缺陷徽章与「看原文」按钮；`未标注时间` 单独折叠或置底展示。
     - **侧栏（约 35%）**：上方「诊断演变轨迹」（AI 到达前先展示 `deterministic_diagnoses`，到达后平滑升级为带推理依据与状态区分的演变链），下方「关联质控问题」（`qc_summary === null` 时不展示或提示无关联数据，绝不把无数据伪装成“0 缺陷”）。
3. **渐进与异常状态**：
   - `skeleton` 加载态：仅首屏 200–300ms 轻量骨架屏；
   - `summary_status === "pending"`：时间轴与原文跳转立即可用，仅 AI 速览与每日进展槽位显示非阻断加载提示；
   - `summary_status === "failed" | "unavailable" | "privacy_blocked"`：顶部给出一行受控提示（失败时提供「重试提炼」），骨架和质控联动保持 100% 完整可用；
   - 切换病例时自动取消上一个病例的在途请求，防止旧结果回写串台。
