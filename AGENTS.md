# AGENTS Rules For Codex

## Scope
- Default scope is this monorepo.
- Frontend app focus: `apps/medqc-web`.

## Development Rules
- Use UTF-8 without BOM for all text files.
- Keep line endings as LF.
- Do not introduce new `.vue.ts` mirror files.
- Do not bypass type errors by broad `any` changes in shared types.
- Prefer fixing type boundaries (`api dto`, `store state`, `component props/emits`) over local casts.

## 医学语义判断与确定性程序校验原则（项目级强制）

- **唯一权威规范**：`apps/medqc-web/AGENTS.md` 中的《医学语义判断与确定性程序校验原则（强制执行）》，适用于质控规则、AI临床文书、查房助手、MDT、出院记录、病历摘要及一切医疗自然语言理解功能，Codex、AGY 及所有开发代理共同遵守。
- **核心边界**：理解医生表述与病历医学事实（含否定/计划/暂缓/已执行、事件关联、时间业务含义、跨文书语义一致性）优先由 LLM 负责；身份、结构化字段、时间差/时限计算、Schema、原文引用真实性与证据可追溯性、隐私脱敏与异常闭环由确定性程序负责。
- **强制红线**：禁止用正则/关键词/词典代替医学语义判断、禁止正则预筛导致跳过 LLM、禁止模型已判后由程序再用关键词重判语义、禁止将模型失败或证据不足转成合规/已完成等未证实结论；同一类语义误判经两轮整改仍出现时，必须重新评估职责划分、事实模型及调用链，不得继续默认采用追加正则、关键词或特殊分支的方式修复；交付前必须完成 7 项医学语义职责验收说明（详见权威规范）。

## 跨模块质控取材与有效性验收

适用于影响质控结论的同步、取材、判据及验收工具改动。先查[项目接续记录](apps/medqc-web/docs/plans/PROJECT_ROLLING_TODO.md)，核对当前分支已有的统一取材设计和判据合同。设计预期不能替代客户标准或实测证据。

1. **主协调 Agent 先定义业务结果，再分工。** 说明受影响判据、失败样例、基线、预期变化和能推翻归因的反例。先检查终末与运行质控已有实现及差异。跨模块任务明确证据由谁产生、经哪个入口消费、由谁验收。给其他工作树或现场 Agent 的任务书也要带上这些要求和操作边界。
2. **先定位在哪一层丢失。** 沿真实入口核对触发条件、时间窗、必需与替代证据、原件、加载、实际读取、判据、来源校验及最终结果。涉及落账或展示时核对回读。区分来源未接入、未查全、查全零行、材料隔离、字段丢失、条件未执行和模型失败。首个原因码只作线索。补字段前给出源值可得、含义可信且判据实际使用的依据，缺证时先做定向验证。
3. **按结论确定证据要求。** 分开验证已有材料能证明什么、认定缺失需要查全哪些范围。无行不能直接推定事件未发生。禁止用同步成功、观察时间或全局完整标记替代独立证据，禁止为减少数据不足而放宽判据。诊断旁路不得改写原判定。
4. **先验证一条完整路径。** 尽早用获准的代表性病例及正反对照，经实际业务入口验证后再推广。离线脚本须核对与真实入口的材料挂接、时间截面、模型配置和规则范围。多个规则出现同类失败，或修复后阻断仅转移到下一层时，暂停同类补丁，先查共享路径及下游依赖。
5. **按证据报告进展。** 固定病例、输入版本、截面和模型条件做配对比较。新来源收益用具备新证据的同一截面跑新旧版，不追补旧基线。分列执行总数、适用且到期、不适用、未到期、适用性未知，核对合格和缺陷的新增与丢失。数据不足转技术异常不计改善。主协调 Agent 独立核对差异，分别说明工程检查、业务有效性和现场验证的结果与未证项。仅有 CI、合成测试或模块回执时，不宣称现场问题已解决。

以上按实际影响范围执行，可在现有任务说明和回执中简记，不新增全量测试或现场操作要求。

## Frontend UI/UX Rules
- `workstation-v4` 页面必须优先遵循 `apps/medqc-web/docs/0418/UI/WorkstationV4-医疗浅色-DESIGN.md`。
- 医疗工作台 UI 默认采用浅色医疗中后台风格：浅背景、白色卡片、弱边框、轻阴影、清晰信息层级；不要使用深色大背景、营销化头图或高饱和装饰。
- 页面结构优先按“总览/筛选/明细/结果”分层，复杂功能必须拆成可扫描的区块，不要把创建、编辑、执行、结果全部平铺在同一大表单里。
- 组件交互遵循 Vue Pro / Ant Design Vue 的中后台模式：清晰工具栏、主次按钮分明、筛选项聚合、弹窗/抽屉承载复杂创建或编辑流程。
- 质控结果、病历文书、批量任务等高密度页面应优先保证可读性：问题卡片/分组摘要优先于窄表格；避免窄列导致中文逐字换行。
- 新增或重构前端页面时，优先复用现有 `workstation-v4` CSS token、布局容器和组件风格，不另起一套视觉语言。
- 不为纯展示效果修改后端接口契约；如必须改接口，先明确兼容字段和回退策略。

## 唯一权威模块对照表

| 事项 | 唯一权威入口 | 禁止行为 |
| --- | --- | --- |
| 设计规范与色值 Token | `apps/medqc-web/docs/0418/UI/WorkstationV4-医疗浅色-DESIGN.md` 和 `--mq-*` CSS 变量 | 在 `workstation-v4/` 及新建页面中硬编码 `#rgb`、`#rrggbb` 等色值，或使用旧 `--workstation-*` 变量 |
| 病例三键生成与解析 | `apps/medqc-web/src/views/workstation-v4/utils/caseRecordKey.ts` | 手写 `JSON.stringify([institute, patient, visit])` 拼接病例三键 |
| 质控任务时间格式化 | `apps/medqc-web/src/views/workstation-v4/utils/qcTaskTime.ts` | 新建 `formatDateTime` 或 `formatTime` 处理任务时间 |
| 质控结果状态文案 | `apps/medqc-web/src/views/workstation-v4/utils/qcResultStatusLabels.ts` | 维护第二套质控结果状态中文映射 |
| 请求超时与工作台分页 | `apps/medqc-web/src/config/requestTimeouts.ts` 和 `apps/medqc-web/src/views/workstation-v4/utils/workstationListPagination.ts` | 在调用处写死超时毫秒数或分页魔数 |
| 后端临床来源绑定 | `apps/medqc-web/backend/app/database/clinical_connection.py::build_source_binding` | 在调用方自行拼装临床来源绑定 |
| 医学语义判断与程序校验原则 | `apps/medqc-web/AGENTS.md`（《医学语义判断与确定性程序校验原则（强制执行）》） | 用正则/关键词代替医学语义判断、正则预筛跳过 LLM、程序二次重判模型语义或两轮后仍堆叠关键词补丁 |
| 临时脚本与过程报告 | 本地未跟踪目录 `.tmp/`。历史文档已固化在 Git tag `archive/docs-pre-cleanup-202611` | 提交到仓库根目录、`apps/medqc-web/` 或 `apps/medqc-web/backend/` 根部 |

## Prohibited Actions
- Do not commit generated build output (`dist/`, coverage artifacts, temp logs).
- Do not disable CI gates in workflow files to force green.
- Do not add `@ts-ignore`; use `@ts-expect-error` with a short reason when unavoidable.

## Required Checks Before Commit
按改动的实际影响选择最小必要验证，**禁止把小改动默认扩成全量测试、全量构建或重复CI**。不以测试数量作为完成标准。

- 仅改文档、注释或Agent指令：检查diff、编码和格式即可，不跑单测、类型检查、数据库集成或构建。
- 局部功能或缺陷：运行直接受影响的测试文件或用例；类型、lint和静态检查仅选相关范围，不默认跑完整`npm run test:unit`或全量后端质量门。
- 修改公共调用链、数据库迁移、权限、来源隔离或医学结果合同：补足受影响边界的必要集成回归；需要PG时使用隔离合成库，不把所有旧验收矩阵重新执行。
- 定向检查通过后停止扩大验证；只有新修改影响已验证行为、检查失败或存在具体未解决风险时才补跑相关集合。不得因“更保险”重复跑已通过的集合。
- 用户明确要求、适用的发布要求或现有必需CI门禁要求全量时才执行全量。可复用相同运行代码的已有CI结果，说明测试提交和后续差异；不关闭或放宽门禁。
- 合并同一修复的必要修改后再提交/推送，避免细碎提交反复触发全量CI；不为文档和报告反复推送来重新取得相同测试结果。
- 确定交付源码后再构建一次。只有影响交付内容或版本一致性的变化才重建；不因补充测试报告而反复打包。
- 简要记录运行的检查、结果及必要未验证项，不为扩大通过数增加重复或镜像实现的测试。

## TypeScript Migration Strategy
- Keep `tsconfig.json` as compatibility config for mixed JS/TS.
- Use `tsconfig.strict.json` for strict migration work (`npm run type-check:strict`).
- Migrate module-by-module:
  1. Define/adjust shared types first.
  2. Fix API layer typing.
  3. Fix store typing.
  4. Fix component props/emits and view integration.
- For new modules, require strict typing from day one.

## Encoding Guardrails
- Enforce `.editorconfig` + `.gitattributes`.
- Keep `npm run check:encoding` in local and CI quality gates.
- If mojibake appears, fix source file encoding first, then content.

## 基本偏好
- 使用中文进行沟通和代码注释
- commit message 使用中文
- 使用 UTF-8

## 终端命令安全策略
- 自动执行：文件读取、目录浏览、git status/log/diff、python/node 脚本执行、npm/pip install、dev server 启动、测试运行
- 需要确认：文件删除(del/rm/rmdir)、git push/force、全局包安装(npm -g)、数据库写操作

## 开发习惯
- 每完成一个功能修改或 bug 修复后，主动使用 /commit workflow 提交代码
