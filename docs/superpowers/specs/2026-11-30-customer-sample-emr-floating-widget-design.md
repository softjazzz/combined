# 客户样本演示 · 模拟医生端 EMR 质控悬浮球设计文档

- **日期**：2026-11-30
- **状态**：待审批（已通过独立工程可行性评审）
- **交互效果图参考**：[emr_floating_ball_mockup.html](file:///C:/Users/Coldplay/.gemini/antigravity/brain/f2c2e40b-192f-4d05-8d92-8acf78446e5a/emr_floating_ball_mockup.html)
- **适用范围**：`apps/medqc-web` 前端，仅限「客户样本验证」（`/workstation-v5/customer-sample-validation`）

---

## 1. 背景与目标（Intent & Why）

在客户样本验证页（[CustomerSampleValidationView.vue](file:///C:/Users/Coldplay/.gemini/antigravity/scratch/medqc-discharge-prescription-viewer/apps/medqc-web/src/views/workstation-v4/CustomerSampleValidationView.vue)）向医院客户演示病案质控能力时，现有的「查看结果」抽屉采用管理端双栏对照视角，缺少“**病案质控作为轻量插件嵌入临床医生日常 HIS/EMR 系统**”的临场体验。

本功能在客户样本验证中新增独立的**「模拟医生端 EMR 视角」**全屏抽屉：直接基于客户样本池里的真实病历文书、出院带药处方与单病历已保存质控结果，演示一个**可拖拽贴边吸附的质控悬浮球 + 紧凑悬浮窗**——医生阅读病历时不遮挡正文，点开悬浮球即可查看质控概览与问题列表、一键高亮定位对应文书原文或出院带药处方、原地发起申诉或标记已整改，并可通过顶栏低调的「演示控台（模拟质控端）」在单屏内演练“质控端驳回/通过申诉/下发催办 → 悬浮球红点呼吸灯与气泡提醒”的完整双向闭环。

---

## 2. 目标、非目标与反目标

### 2.1 目标（Goals）
1. **客户样本专属模拟 EMR 入口**：在客户样本池列表行操作及客户样本页打开的「查看结果」抽屉顶栏提供入口；复用现有病历文书阅读、证据高亮与出院带药处方对照能力，不向正式运行/终末病历页泄漏演示入口。
2. **可拖拽贴边悬浮球 + 紧凑悬浮窗**：
   - 圆球态支持自由拖拽、松手自动左右贴边吸附、未处理/未读角标红点、新通知脉冲环及旁侧非打扰提醒气泡。
   - 点击展开约 `400px` 宽的紧凑悬浮窗，自动朝向画面内侧弹出，包含 **概览 4 指标** 与 **「质控问题 / 申诉与整改 / 消息提醒」** 3 个 Tab。
3. **质控问题与原文/处方精准联动**：点击卡片「定位原文」或「查带药处方」可驱动左侧模拟 EMR 自动切文书并高亮对应片段或药品行，完整沿用 PR #104 的出院记录/出院带药处方安全定位规则。
4. **演示态独立闭环**：支持内联发起申诉、标记已整改、撤回操作，按 `job_id + authorizedRecordRef` 隔离持久化在浏览器 `localStorage`；通过顶栏「演示控台（模拟质控端）」及「申诉与整改」Tab 快捷按钮单屏演练审批通过、驳回与催办通知。
5. **与全站悬浮助手互斥**：打开模拟 EMR 时自动注册局部助手，使布局层常驻的「问数」悬浮入口让位，杜绝右下角双悬浮球叠压。

### 2.2 非目标（Non-Goals）
- **零后端改表/改接口**：不新增数据库表、不做迁移、不读写正式 `notifications` / `defect_rectifications` / `modern_appeals` 接口与表。
- **不编辑真实病历**：模拟 EMR 病历正文区保持只读演示态，不修改医院源库或样本副本正文。
- **不在前端重算质控结论**：演示层的“申诉通过 / 已整改”仅覆盖演示交互状态，不修改后端保存的 Canonical 质控判定。
- **暂不内置 AI 问数对话**：本阶段聚焦质控概览、定位、申诉、整改与提醒闭环。

### 2.3 反目标（Anti-Goals）
- **零 PHI 落盘**：`localStorage` 键名与值均严禁包含患者姓名、住院号（`visitId`）、病历正文片段或诊断内容；无合法 `authorizedRecordRef` 时降级为纯内存态不落盘。
- **绝不绕过 `confirmedResultsOnly` 可见性策略**：不暴露 `technical_error` / `evaluation_unknown` / `data_gap` 等内部状态，也不在客户界面展示内部规则编码（如 `LX0609-...`）或伪造后端不存在的扣分字段。
- **绝不污染非演示页面**：`QCRecordResultComparisonDrawer.vue` 被运行病历、终末病历、病历池共用，演示入口必须通过显式 opt-in prop 控制，默认关闭。
- **绝不串病历、误触或越界**：切换病历/任务立即隔离状态并清理定时器；拖拽位移 `> 5px` 不触发点击开关；视口缩放时悬浮球与悬浮窗自动 clamp 在安全区内。

---

## 3. 方案对比与选定（Approaches）

| 方案 | 核心思路 | 权衡与取舍 | 结论 |
|---|---|---|---|
| **方案一（已选定）** | 独立全屏模拟 EMR 抽屉（`EmrDoctorDemoDrawer.vue`）+ 前端 `localStorage` 演示闭环 + 顶栏低调「演示控台（模拟质控端）」 | 零后端表变更与权限耦合，现场单人单屏即可走通完整闭环；演示记录仅保存在当前浏览器、不跨设备同步 | **采纳** |
| 方案二 | 后端新建独立演示表（仿 `qc_result_feedback_demo`）+ 全套 CRUD 审批接口 | 支持跨浏览器共享记录，但引入 DB 迁移、权限隔离与清数维护，改动面和回归风险成倍上升 | 放弃 |
| 方案三 | 在 `QCRecordResultComparisonDrawer` 内增加双视图切换 | 少一层抽屉壳，但原抽屉已 670+ 行且承载批量队列导航、导出、内部诊断等管理端元素，且被 3 个页面共用，耦合过重 | 放弃 |

---

## 4. 系统架构与集成设计

### 4.1 入口与作用域约束

两个入口均限定在「客户样本验证」场景，复用现有 `QCRecordResultFocus` 类型：

1. **客户样本池行操作入口**：
   - 位置：[useCustomerSampleValidationController.ts](file:///C:/Users/Coldplay/.gemini/antigravity/scratch/medqc-discharge-prescription-viewer/apps/medqc-web/src/views/workstation-v4/customer-sample-validation/useCustomerSampleValidationController.ts#L1235-L1277) 的 `buildRecordActions(record)`。
   - 条件：与「查看结果」一致，当 `record.matched_visit_id` 存在时显示「EMR 演示」按钮。
   - 行为：打开 `EmrDoctorDemoDrawer`，抽屉内部复用 `getLatestLuxian0609RecordResult` 加载该病历最新已保存结果（支持 `previousResultRequest` 回退查询）。
2. **「查看结果」抽屉快捷切入入口（Opt-in 仅客户样本页开启）**：
   - 位置：[QCRecordResultComparisonDrawer.vue](file:///C:/Users/Coldplay/.gemini/antigravity/scratch/medqc-discharge-prescription-viewer/apps/medqc-web/src/views/workstation-v4/customer-sample-validation/QCRecordResultComparisonDrawer.vue#L28-L44) 顶部 `.customer-record-result-title__actions`。
   - **作用域开关（设计决策）**：新增可选 prop `showEmrDemoEntry?: boolean`（默认 `false`），**仅在 `CustomerSampleValidationView.vue` 中传 `:show-emr-demo-entry="true"`**，`QcRecordResultListView.vue`（运行/终末病历）与 `WorkstationV4View.vue`（病历池）保持 `false`，零影响。
   - 条件：`showEmrDemoEntry && latestResult && focus?.visitId && !historyView`。
   - 行为：`emit('open-emr-demo', { focus, preloadedResult: latestResult, authorizedRecordRef })`，由 `CustomerSampleValidationView.vue` 打开 `EmrDoctorDemoDrawer` 并透传已加载的 `preloadedResult` 避免重复请求；关闭 EMR 抽屉后仍停留在原「查看结果」抽屉。

> **层级规范**：`EmrDoctorDemoDrawer` 的 `zIndex` 设为 `1100`（高于 `QCRecordResultComparisonDrawer`）；内部组件固定在抽屉层之上：紧凑悬浮窗 `1150`、提醒气泡 `1160`、悬浮球 `1170`、顶栏演示控台菜单 `1180`。

### 4.2 复用 `QCRecordCompareWorkbench` 的最小暴露与安全契约

扩展 [QCRecordCompareWorkbench.vue](file:///C:/Users/Coldplay/.gemini/antigravity/scratch/medqc-discharge-prescription-viewer/apps/medqc-web/src/views/workstation-v4/semantic-rules/components/QCRecordCompareWorkbench.vue) 而非复制文书阅读器：

1. **新增可选 prop**：
   - `showLocationFeedback?: boolean`（默认 `false`）：在 `documentOnly: true` 模式下，仅当 `showLocationFeedback` 为 `true` 时仍显示证据定位反馈条与历史快照回退提示条（确保现有纯“查看病历”抽屉行为零变化，同时模拟 EMR 模式能清晰提示定位成功/文书未留存）。
2. **新增 `defineExpose` 方法**：
   - `locateRuleItem(item: SingleRecordQcResultItem): Promise<void>`：等待当前文书目录初始化完成后，复用现有 `selectSingleRecordResult(item)` 逻辑自动切文书并高亮首个可定位证据（对出院带药规则走安全出院记录定位路径）；定位未命中时同步清除过期出院记录缺失提示。
   - `locateEvidence(evidence: SingleRecordQcEvidence): Promise<void>`：等待文书目录就绪后调用 `locateSingleRecordEvidence(evidence)`，并清除无关的旧出院缺失提示。
   - `openDischargePrescription(item: SingleRecordQcResultItem): Promise<void>`：复用现有 `openDischargePrescriptionFromSingleRecord(item)`，切到「出院带药处方」并按规格/药名安全高亮。
   - `openDischargeRecord(item: SingleRecordQcResultItem): Promise<void>`：复用现有 `openDischargeRecordFromSingleRecord(item)`，精确命中历史或当前出院记录。
3. **在 `EmrDoctorDemoDrawer` 中的安全传参**：
   - `:document-only="true"`
   - `:show-location-feedback="true"`
   - `:fill-available-height="true"`
   - `:feedback-available="false"`（禁止在 EMR 演示模式触发 `useQcResultFeedback` 后台请求）
   - 有有效已保存结果（`savedJobId` 存在）时：`:source-view="'saved'"`、`:lazy-result-documents="true"`、`:job-id="savedJobId"`、`:record-ref="authorizedRecordRef"`。
   - 无质控结果或资料准备失败回退查看当前病历时：`:source-view="'current'"`、`:lazy-result-documents="false"`（不传 `jobId`），保证文书正常加载不报错。

### 4.3 新增文件结构

收敛在 `apps/medqc-web/src/views/workstation-v4/customer-sample-validation/emr-demo/`：

```text
apps/medqc-web/src/views/workstation-v4/customer-sample-validation/
  emr-demo/
    emrDemoTypes.ts              # 演示状态、时间线、通知、持久化结构类型
    useEmrDemoStore.ts           # 状态机 + 无 PHI localStorage 隔离读写 + 质控端模拟方法
    useFloatingBallDrag.ts       # Pointer 拖拽、5px 阈值区分、左右贴边吸附与视口 clamp
    EmrQcFloatingWidget.vue      # 可拖拽悬浮球 + 脉冲红点 + 旁侧气泡 + 紧凑悬浮窗（3 Tab + 内联表单）
    EmrDoctorDemoDrawer.vue      # 模拟 HIS/EMR 全屏抽屉外壳 + 顶栏演示控台 + 挂载 Workbench 与悬浮球
    emr-demo.css                 # 模拟 EMR 深蓝顶栏 + MedQC v7.1 液态玻璃悬浮球/浮窗样式
    __tests__/
      useEmrDemoStore.spec.ts
      useFloatingBallDrag.spec.ts
      EmrDoctorDemoDrawer.spec.ts
```

---

## 5. 数据映射、卡片交互与状态机设计

### 5.1 悬浮窗「质控问题」卡片与真实后端字段映射（设计决策）

对齐已确认的效果图紧凑手感，同时严格使用 `SingleRecordQcResultItem` 真实存在的字段，不伪造不存在的字段、不暴露内部规则编码：

- **纳入范围**：仅提取 `status === 'non_compliant'` 的确定不合规项（天然遵守 `confirmedResultsOnly` 策略，并贴合医生端聚焦待处理缺陷的视角）。
- **列表布局**：采用**紧凑扁平卡片列表 + 4 枚状态筛选胶囊**（`全部 / 待处理 / 申诉中 / 已闭环`），不叠加可折叠文书分组头（避免在 `400px` 宽悬浮窗中过密）。
- **单张卡片展示内容**：
  - 顶部徽标行：来源文书标签（`item.source_document || '综合病历'`）+ 演示状态标签（`待处理 / 申诉中 / 申诉驳回 / 已整改 / 申诉通过`）；**不展示内部 `LX0609-...` 规则码，不伪造扣分数值**。
  - 标题：`displayQcRuleName(item.rule_name, item.rule_id)`。
  - 结论摘要：`item.conclusion || item.detail || '请核对对应病历文书内容'`。
  - **可选轻量展开「查看建议与依据」**：当存在 `item.suggestion` 或超过 1 条可定位证据（通过 `displayEvidenceForSingleRecord(item)` 计算，如会诊/复制粘贴规则）时，提供紧凑折叠展开行，展示处理建议与多条可点击证据芯片（点击走 `locateEvidence`）。
  - 底部操作行：
    - 仅当 `displayEvidenceForSingleRecord(item).length > 0` 或属于出院带药规则时显示「定位原文」按钮（零证据条目隐藏定位按钮，避免点出无效操作）。
    - 出院带药相关规则（复用现有 `dischargePrescriptionDisplay` / `08-01-02` 判定）同时提供「定位出院原文」与「查带药处方」双按钮。
    - 右侧操作：`open / appeal_rejected` 态显示「标记已整改」「发起申诉 / 再次申诉」；其余状态显示「撤回操作」。

### 5.2 缺陷演示状态机

以 `rule_id` 为唯一键，演示层维护 5 种状态：

```text
           [发起申诉]                        [模拟质控端：通过]
  open ────────────────► appealing ───────────────────────────────► appeal_approved (已闭环)
   ▲  │                     │   │
   │  │ [标记已整改]         │   │ [模拟质控端：驳回]
   │  ▼                     │   ▼
   │ rectified (已闭环)      │ appeal_rejected (计入待处理) ──► 可[再次申诉]或[标记已整改]
   │  │                     │
   └──┴─────── [撤回操作] ◄──┘
```

- **概览 4 指标**：
  - `待处理` = `open + appeal_rejected`
  - `申诉中` = `appealing`
  - `已闭环` = `rectified + appeal_approved`
  - `未读提醒` = `notifications.filter(n => !n.read).length`
- **悬浮球红点角标** = `待处理数 + 未读提醒数`（为 0 时隐藏红点；存在未读通知时开启红点脉冲环）。
- **内联表单校验**：
  - 发起申诉：理由必填，去空白后 4–500 字；提供 3 个临床常用快捷理由胶囊一键填入。
  - 标记已整改：整改说明 0–500 字（默认预填“已在病历中核对并补充修订相关记录”，允许修改或直接确认）。

### 5.3 演示持久化与严格零 PHI 约束

- **存储键**：仅当 `jobId` 与 `authorizedRecordRef`（形如 `rec_[0-9a-f]{24}`）同时非空时，使用 `medqc:emr-demo:v1:${jobId}:${authorizedRecordRef}` 读写 `localStorage`；**绝不回退使用 `visitId` 作键名**。缺失任一标识时自动降级为当前会话内存态（不写 `localStorage`）。
- **持久化值结构（严格字段白名单，零自由文本落盘）**：仅落盘 `version: 1`、`updatedAt`、`issues[ruleId]`（仅含 `status` 与受控时间线 `{ id, actor, action, createdAt }`）以及 `notifications`（仅含 `{ id, kind, ruleId?, createdAt, read }`）；手填申诉理由、整改说明与审批自由文本仅留在当前会话内存，绝不写入 `localStorage`，回读时使用受控固定动作文案与规则标题重建展示。
- **容错与清理**：所有 `localStorage` 操作包裹 `try/catch`，损坏数据自动丢弃重置；同前缀条目超过 30 条时按 `updatedAt` 淘汰最旧记录。

### 5.4 「演示控台（模拟质控端）」行为规则

挂在模拟 EMR 顶栏右侧下拉菜单（并在「申诉与整改」Tab 的 `appealing` 卡片底部提供快捷「模拟通过 / 模拟驳回」按钮）：

1. **模拟质控端：驳回申诉**：优先选取首条 `appealing` 问题；若当前无 `appealing` 问题，则选取首条 `open` 问题并标注为演示模拟驳回（确保现场单次点击即能触发效果）。状态改为 `appeal_rejected`，写入默认驳回理由，生成未读 `appeal_rejected` 通知，并弹出悬浮球旁侧红色提醒气泡 + 脉冲环。
2. **模拟质控端：审批通过申诉**：选取首条 `appealing` 问题（若无则轻提示“请先对某条问题发起申诉”），状态改为 `appeal_approved`，生成未读 `appeal_approved` 通知与绿色气泡。
3. **模拟质控端：下发限期催办**：选取首条待处理问题（若全部已闭环则发本病历通用复核催办），生成未读 `urge` 通知与琥珀色气泡 + 脉冲环。
4. **收起悬浮窗并触发圆球提醒**：立即将悬浮窗收起为圆球态并弹出一条催办气泡，用于展示医生正常写病历时的非打扰提醒形态。
5. **重置本病历演示状态**：清空当前键存储并恢复初始态（所有问题回到 `open`，保留初始质控完成通知）。

---

## 6. 交互边界与异常降级

### 6.1 悬浮球拖拽与贴边吸附
- **默认位置**：右边缘 `right: 18px`，`top = clamp(Math.round(viewportHeight * 0.56))`，首次打开抽屉默认展开紧凑悬浮窗。
- **拖拽与点击区分**：基于 Pointer Events（`setPointerCapture`），欧氏位移 `> 5px` 判定为拖拽（禁用过渡实时跟手），松手按球心与视口中线比较平滑吸附至左或右边缘，不触发面板切换；位移 `<= 5px` 判定为点击切换展开/收起。
- **悬浮窗与气泡跟随**：贴右边时向球体左侧弹出（间隔 `14px`），贴左边时向球体右侧弹出；监听 `window.resize` 实时 clamp 坐标，保障 `1280×720` 等投影分辨率不越界不裁切。

### 6.2 全局悬浮助手互斥
- `EmrDoctorDemoDrawer.vue` 中注册 `useLocalAssistantRegistration(computed(() => props.open))`，打开即隐藏全局 `GlobalAssistantHost`（「问数」入口），关闭自动恢复。

### 6.3 异常、历史与空态处理（设计决策）
- **结果加载中**：显示 `HospitalLoading` 占位，顶栏退出按钮始终可用。
- **未质控（`state === 'not_found'`）**：左侧 EMR 文书按 `sourceView: 'current'` + `lazyResultDocuments: false` 正常展示；悬浮球角标为 0，悬浮窗显示空态引导“当前病历尚未生成质控结果，请返回客户样本页执行质控”。
- **最近一次资料准备失败（`state === 'technical_error'`）**：**保持左侧 EMR 文书区可读**（以 `sourceView: 'current'` 渲染当前病历，不用 `<a-result>` 覆盖全屏），并在悬浮窗内展示失败说明；当 `previousResultRequest` 可用时，悬浮窗内提供「查看上一次有效质控结果」按钮。
- **切换到 `previous_valid` 历史结果**：悬浮窗顶部显示轻提示条“当前展示上一次有效质控结果”，仍支持本地演示申诉/整改/演示控台流转（按该历史结果的 `job_id + authorizedRecordRef` 独立隔离存储），并可一键返回最新状态。
- **0 条确定不合规问题**：悬浮球显示绿色完成态、无红点，悬浮窗展示“当前病历未检出待处理质控问题”。
- **切病历/关闭再打开**：立即取消旧请求竞态（递增 request sequence）、重置未提交内联表单、清理气泡定时器，按新病历重新初始化。

---

## 7. 交付与验证策略

1. **单元测试（Vitest）**：
   - `useEmrDemoStore.spec.ts`：状态机流转、隔离键（含无 `authorizedRecordRef` 降级内存态）、零 PHI 持久化断言、`localStorage` 异常降级与 30 条 LRU 淘汰。
   - `useFloatingBallDrag.spec.ts`：`5px` 点击/拖拽判定、左右贴边吸附、贴边后浮窗坐标与窄视口 clamp。
   - `EmrDoctorDemoDrawer.spec.ts`：有缺陷 / 零缺陷 / 未质控 / `technical_error` 回退 `previous_valid` 四种态、定位原文与查带药处方转发、演示控台驳回闭环、以及 `useLocalAssistantRegistration` 互斥。
   - `QCRecordResultComparisonDrawer` 回归确认：`showEmrDemoEntry` 默认 `false` 时不渲染演示入口，确保运行/终末/病历池页面与既有回归测试零破坏。
2. **类型与聚焦测试**：运行 `vue-tsc --noEmit` 与上述 Vitest 聚焦测试全部通过。
3. **浏览器端到端验收**：在客户样本验证页走通两条入口（列表行「EMR 演示」+「查看结果」抽屉切入），验证拖拽吸附、文书与出院带药处方定位、内联申诉、演示控台驳回触发红点气泡、点击通知回跳定位及重置演示状态。

---

## 8. 留给实现者自行决定的细节（Left to the Builder）

- `lucide-vue-next` 具体图标选用、阴影数值与动画缓动毫秒数（保持与 MedQC v7.1 液态玻璃主题一致即可）。
- 快捷申诉理由胶囊的最终措辞微调。
- Vitest 测试中对 `QCRecordCompareWorkbench` 与 API 的 mock 组织方式。
