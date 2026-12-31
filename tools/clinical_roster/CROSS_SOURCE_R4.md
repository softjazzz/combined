# 在院跨源读取合同 R4

仅供隔离试评。沿用 ward.clinical_roster_v1、guard_revision=3、原生三键及 #296 R4 读取方式。verified_inpatient=false、official_eligible=false、completeness=partial。不得给业务读者开放底表。R3 运行包不含这次保护。

## 候选与独立证据
verified_pairs 只表达本轮要核实的候选。host 和 native 均依次为机构、患者、住院号三个非空字符串，不做数值转换。两端不能重复。配置自身歧义报 ambiguous_mapping，整轮在写入之前失败。无候选或未配置 evidence 时，已核准映射为空，Clinical 单独运行。配置了证据连接却无法读取时，整轮报错回滚，禁止沿用旧批次当作新结果。

新增可选连接配置示意（端点、库名和 OID 需单独核定，凭据不在 JSON）：

```json
{"evidence":{"service":"ward_evidence","user":"ward_evidence_ro","database":"REPLACE","ip":"127.0.0.1","port":5432,"oid":0}}
```

由独立维护的只读服务在同一 REPEATABLE READ 截面提供下列关系。限定专用只读角色、连接身份与受保护的服务配置。只开放所需关系。来源若分库，应在受控隔离侧提供经来源方核对的同截面只读投影，不能把可任意编辑的候选文件当证据。没有要求修改出院数据库或建立线上服务。本轮只用合成库提供这些关系，现场尚未证实存在 proof.*。

|关系|必需字段和语义|
|---|---|
|proof.institution|business_institute、clinical_institute、valid_from、valid_until。仅允许一对有效机构，时间范围为左闭右开。有效期应覆盖当前证据版本，不能沿用过期投影。|
|sync_material.daily_dual_binding|正式六列原样只读，host 为 institute_id、patient_id、visit_id，native 为加 native_ 前缀的三列。保留双向冲突行，不得只取匹配的子集或事先择一。|
|cache.clinical_patient_visit_cache_data|现有 Clinical 住院索引完整三键。|
|proof.host_stay|Cache 侧独立、有效的住院归属证据，每个完整 host 三键一行。必须来自已核实的登记或同等可靠的住院索引，禁止用报告或候选表反推。|
|proof.report_owner|interface_name（含 web.）、event_id、source_key_hash、institute_id、patient_id、visit_id、payload_sha256。每个接口内事件和来源键双向唯一。三键为独立证实的原始 host 归属，摘要使用原 Raw payload 的 canonical_json UTF-8 SHA256，未反序列化时间前计算。|

每轮重查。沿用 clinical_visit_index.binding_csv 的同域条件，机构须符合对照，患者号、住院号分别一致，且两侧均有证据。任一端存在账本时仅允许唯一完全一致的六键；无账本时仍需两侧独立证据。不支持未经核实的异码转换。只复用读取语义，不调用出院写入路径。实际住院准入仍由 Clinical 证据决定。

## 事件和撤销
event_id 必须能跨住院键变化保持不变，来源可以是独立不可变行标识或由可追溯变更链核实的事件标识。不得用含住院键的哈希、报告号、正文相似度、患者号或组合猜测替代。证据提供方须核实原始归属、拒绝改挂及追踪撤销；缺依据不提供该事件。不得把合成夹具从已知样本构造对照的做法用于现场。程序不能仅凭自身识别虚假证据源。

证据匹配后，ward.report_identity 永久锁住接口事件与完整来源键、native 的双向关系；ward.origins 原保护保留。无事件证据 report_unverified，持久归属冲突 report_owner_conflict，撤销 mapping_revoked。仍保留原材料版本及时钟保护。单项冲突不否决 Clinical 住院，拒绝项通过 current_item、history 及 cycles 记录。禁止将报告当成医嘱执行证明。

升级测试时先停隔离读写、保留备份，再以 R4 install 在独立在院库初始化。旧含 Cache 或 formal_host 的封存和待确认帧无法追认，批次整批进入 ward.blocked_batch，原 frozen 行、摘要不删除。新帧的 ward.frame_evidence 记录实际依赖的身份和事件指纹；有效映射或独立事件证据撤销后，在下次成功轮次事务内永久阻断受影响批次。正常修订或仅当轮重复不自动撤销历史归属。不得用旧程序重建无过滤视图。发现已污染批次须先停止消费，核实 blocked_batch 的 batch、reason、blocked_at 和原批次摘要，确认通过视图无法读取再恢复隔离试评。

#296 只能按截止午夜查询视图；无行必须停评。已下载、缓存或已落账结果不能靠视图收回，须由业务侧按批次另行停用。只读服务失败或两轮之间出现撤销时不能宣称已即时撤回。未完成现场证据核实、隔离联验及独立审批前保留空映射、关闭调度。

## 离线复验
在具备 #296 后端依赖、psycopg2、psycopg 3 和 PG16 的本机执行：
```sh
python -I -B tools/clinical_roster/acceptance_r4.py . /path/to/pg16/bin
```
使用固定 R3 旧入口构造污染批次、当前工作树 R4 生产入口、#296 2379a37fece2fe1a8725e91c50cdd8a41bdaef10 的实际读取和 load_trial_case。仅新建本机临时集群；不传真实连接，不调用模型。
