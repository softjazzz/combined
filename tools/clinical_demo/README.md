# 临床演示病区 · 离线工具

只用 Python 3.10+ 标准库构建，关闭状态无任务、无连接。将 cases.py、ward.py 放在一起，在独占的本机演示目录运行。命令不接受数据库 URL 或目标库名。仅为离线演示，禁止放在生产目录或供正式同步、质控与统计读取。

```sh
python ward.py init --offline-demo
python ward.py check --offline-demo
python ward.py init --offline-demo --mode historical --at 2026-04-03T12:00:00
python ward.py reset --offline-demo --mode historical --at 2026-04-04T12:00:00
python ward.py uninstall --offline-demo --mode historical
python test_ward.py -v
```

- standard 在 demo_standard 生成全周期模拟源。**仅允许经时点切片读取**。不可直接查询全周期表展示给医生。用 ward.read 读取经校验的表字典，再按 joint.py 调用 AGY 的 build_readonly_sliced_sqlite_engine。AGY 自带的标准病区提供器仍独立，未替换。
- historical 在 demo_historical 生成指定时刻在院者的静态快照。默认用同一批合成病例模拟历史副本，直接兼容 AGY 的 DEMO_HISTORICAL_PACK_PATH。业务端仅在隔离测试进程中指向该目录。查看下一日先退出旧读者，reset 到目标时点再重新加载。时钟为北京时间，无时区后缀，入院含、出院不含。
- 两包均为 clinical_demo_pack_v1，包含 manifest.json、demo_cdm.sqlite 与 demo.sha256。每个病例占独立模拟床位，病区、姓名和床位按演示编号指定，不声称是真实历史床位。全周期源有出院时间，历史快照不输出未来出院锚点。
- init 仅复用校验一致的同包。reset 先生成新包，再离线摘除旧包并切入，两个目录改名之间不可并发读取。uninstall 仅把本工具校验通过的目录改名为带 offline 后缀的离线副本，不删除数据。若中断，停止读取，核对离线副本后恢复原目录名并 check。不要并行运行两个构建进程。校验文件用于发现损坏，不代替来源授权。

## 历史副本输入边界

python ward.py sample --offline-demo 输出纯合成 JSON 示例，保存为 UTF-8 文件后可用 --mode historical --source 文件路径 --at 时间。只接受先经授权、脱敏、完成来源及版本审核、转换为 demo_redacted_v1 的副本。不能直接读取医院数据库或将原始病历交给本工具。文本中是否含身份、事后补述、终末结论需上游审核，工具不自动脱敏或推定版本可信。

每个 case 需唯一 number、完整且相同的三份模拟三键 identity、admit_identity、discharge_identity 及核实的入出院证据。住院证据来自同一住院的可信入出院记录，不能单凭首页、医嘱、姓名或日期建立身份。admission_known_at 晚于时点则不可见。材料按同病例、表、文号分组，仅接收有独立不可变版本证据的 active 快照。available_at 为该版本最早可知时间，必须已考虑审核、发布、修订及迟到。工具与事件、提交等字段取最晚值，同刻冲突拒绝，缺证或状态不明排除整个文号。未知字段、跨病例引用、断裂医嘱或报告关系停止构建。没有完整版本时不推测原文或过去医嘱状态。

## 场景与联验

2026-04-01 至 04-07，默认观察 04-03 上午。01 肺部感染及培养、02 胆囊手术与麻醉、03 结肠癌病理复核和 MDT、04 低钾危急值及复测、05 肾内科会诊申请与反馈、06 慢阻肺、07 消化道出血、08 尿培养、09 心衰、10 贫血、11 胰腺炎、12 糖尿病拟出院、13 肝损伤、14 血小板减少、15 和 16 分别在第二、三日入院。04、06、07 重点交接。第 4 日 10 点两例出院。

业务联验需 AGY clinical_demo_ward 版本及其现有后端依赖，PYTHONPATH 指向该 backend，在独立无生产配置的进程运行 python joint.py。使用实际业务时钟上下文与数据源选择、只读 SQLite、名单、动态和查房简报，不含前端登录、模型或真实历史患者。
