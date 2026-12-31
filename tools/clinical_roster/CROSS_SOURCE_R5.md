# 在院跨源取材 R5 补充合同

沿用 CROSS_SOURCE_R4.md 的身份和证据要求。调度仍默认关闭。

- verified_pairs 为空或 cache_enabled 显式为布尔 false 时，预检、采集均不连接 Cache 或跨源证据库。成功观察会撤销上轮映射并阻断含失效归属材料的批次。原始审计保留。临时故障不能用关闭取材代替。
- 未配置 cache_enabled 时沿用候选决定取材。有候选且开启时，身份、权限、证据读取错误仍中止，禁止自动降级。
- Cache 缺少有效文本业务键或来源摘要时跳过该材料。ward.cycles.stats.cache_rejected 按接口和首个异常字段汇总，永不记录值。held 含历史材料缺失等事件，不能当成去重拒绝文书数。
- 历史 Cache 拒绝项保留审计，不能在回访范围外单独驱动住院重判。仅允许通过 ward.clinical_roster_v1 读取有效封存。verified_inpatient=false，completeness=partial，official_eligible=false。
- 下次打包需同步适配旧包外层 isolated.py 的无条件 Cache 预检，在读取 Cache 配置前按 links(cfg) 判定，启用时保留原校验。本次未更新现场包。

## 隔离复验

在仓库根目录设置 PYTHONPATH 包含 apps/medqc-data-integration/src 及 #296 后端依赖。使用 Python 3.10、PG16 二进制目录和经摘要校验的 DOCKER-R2 原 ZIP，禁止关闭 Python 断言。

```
python -B tools/clinical_roster/acceptance_r4.py . <PG16-bin> <DOCKER-R2.zip> C
python -B tools/clinical_roster/acceptance_r4.py . <PG16-bin> <DOCKER-R2.zip> X
```

每次独立初始化临时合成集群，直接调用包内业务读取代码，不启动容器或模型。
