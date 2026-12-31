# clinical_roster_v2 · 数据侧试验合同

仅供隔离联验，非 HIS 登记。所有时间为带 +08:00 的秒级 ISO 8601。每个快照以 as_of 为上界。rows 每项如下，业务不得把推定人数当真实在院数，不用于权限、医嘱或自动临床操作。

- institute_id、patient_id、visit_id 为业务三键，native 为 Clinical 三键数组。无唯一双向绑定的材料不进入业务行，归入 quarantine。不能用姓名、床号或就诊号单键匹配。
- status 取 HIGH 高可信在院、POSSIBLE 疑似在院、NEW 新入院待完善、LEAVING 疑似离院、OUT 已出院、CONFLICT 身份或状态冲突。verified_inpatient 恒为 false。reasons 为机器依据。冲突、疑似离院及已出院不提供活跃材料。POSSIBLE/NEW 仅供核验。
- admission_at 仅取唯一可信入院事件，admission_precision 为 second、day 或 unknown。日期不补午夜。department 及 department_confidence 为带来源的最近临床科室线索或 null/unknown，不推断当前主管及床位。checked_at 为算法核验时点。
- coverage 按 clinical、cache_lab、cache_exam 分列。last_seen 是最近可见事件时刻，through 是已审计范围截止，无证据为 null。completeness 为 unknown、partial 或 complete，仅在病例、来源、查询和发布范围一致且无冲突时才可能完整。本版本不签发 complete。
- materials 按业务三键归属，含来源、事件类型、稳定键、版本、事件时刻、实际可见时刻、内容。仅供演示数据联验，不写正式 CDM。

## R2 变化

tier 分为 primary 高可信、discovery 新发现、review 待核、hold 暂停。last_activity_at 记录有效活动时刻，不是接收时间。无入院文书但有首张住院医嘱时可为 NEW，admission_at 保持 null。入院证据与近72小时开嘱同时存在时可为 HIGH。未提供 order_scope 的 order 按已限定为住院医嘱的输入合同处理，禁止把门诊医嘱混入。order_class=nondrug 表示非药品。出院带药不作为在院证据。first、surgery 表示有临床时刻与正文的首程、手术。

无文书的“首次”只指当前可见住院段中没有24小时前的登记或诊疗信号，不能证明真实首次入院。迟到结果和旧医嘱重投不重置活动时间。静默超72小时降级，7天内保留近期活跃依据，超过90天且30天没有可信活动转长期跟踪。离院计划在无后续有效活动时保持待核，不因计划过期重新入院。记忆基于进程内可见事件重建，重启需重新加载合成事件流，不跨进程持久化。
