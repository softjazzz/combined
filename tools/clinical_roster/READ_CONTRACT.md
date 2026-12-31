# clinical_roster_v1 · 在院独立数据库读取合同

AGY 只读连接 medqc_inpatient_cdm，仅授予 ward 模式 USAGE 和 ward.clinical_roster_v1 的 SELECT。以带 +08:00 的午夜为唯一参数，查询已封存的一行。

```sql
SELECT batch_id, cutoff, observed_at, sha256, snapshot
FROM ward.clinical_roster_v1 WHERE cutoff = %s;
```

无行表示无合格观察，不能当成零患者，不得读实时表补造。核对 canonical_json(snapshot) 的 UTF-8 SHA256 和批次号。cutoff 为医院午夜，observed_at 为实际观察时间，间隙不能视为完整覆盖。只消费 rows，禁止消费 observation_only。完整原生三键 institute_id、patient_id、visit_id 匹配 native；formal_host 仅表示独立核实的跨源映射。

admission_basis.type 的 A 为有效入院文书，B 为可信登记时刻，AB 同时具备。sources 和 time_source 分开核验，A 的时间不是登记。须核验 eligible、content_eligible、time_eligible、admission_precision。content_only_materials 仅正文，不推算时间。NEW 只追踪，HIGH 仅可试评。clinical 与 cache 来源分开，材料有 kind、key、native、version、seen、at、modified_at、state 和 data。版本按冻结正文投影计算。各来源均为 partial，缺记录不能证明临床缺陷。trial_only=true、verified_inpatient=false、official_eligible=false，统计只能写隔离非正式批次。

## R2 观察时间与归属

guard_revision=2 标明新入口生成的冻结批次。升级保留旧批次原摘要，旧批次不因升级获得 R2 保护；旧的未封存帧不得转正。首次使用 R2 前应留足午夜前两轮成功观察。

采集观察时间与临床时钟分离。先按原精度比较观察时点和午夜截止。业务 v1 的 seen 是整秒可见上界，带微秒时向上取整并另存 seen_exact 原值。观察时间以 seen_exact 优先，缺少时用 seen。临床 at、modified_at 不进行整秒近似，原有缺时或精度不足的排除语义保持。不得用 seen 替代临床事件时间。

Clinical 会诊按机构与完整文书号锁定首次住院三键，其他文书表只在源目录确认相同主键时沿用此策略。不同表、不同机构互不归并。归属漂移不覆盖原文、不向新住院投递。旧库若已有多归属，两侧均待核，已冻结批次保留供追溯，禁止根据新保护反推历史正确性。只读业务视图是唯一交接口，底层 CDM 留存最后一次已发布内容。
