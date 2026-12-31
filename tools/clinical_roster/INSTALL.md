# 独立在院同步安装与运行

仅试评。使用固定提交的完整仓库和独立 Python 3.10+ 虚拟环境，安装 apps/medqc-data-integration 项目依赖及 psycopg2。仓库内部工具为 ward_service.py。现场隔离联验须使用 isolated.py 和离线包 README，禁止直接调用内部工具绕过账号及授权预检。inpatient.py 的命令行、acceptance.py 和 joint_acceptance.py 仅供合成隔离验证，严禁对接现场。

隔离联验的 clinical.user 必须明确填写已核准的 Clinical 只读登录名，与受保护的 libpq 服务 [ward_clinical] 中 user 完全一致。原 ward295_clinical_ro 可继续使用。禁止使用占位值、角色切换、目标或出院同步账号。保持原限表策略，超权、角色成员、缺少必要列权限均停用并交管理员核实。目标仍用 ward295_owner。隔离模板默认关闭 Cache、执行及调度。

1. 准备专用 PG16 空库 medqc_inpatient_cdm，独立属主。Clinical 和 Cache Raw 分别使用限表只读账号。为三个连接配置独立 libpq service、受保护的 passfile，远端连接要求证书验证。配置文件和跨源映射仅限执行用户读取。示例 IP、OID、端口和用户必须依据各库实际连接独立核准。禁止复用出院同步的写账号。
2. 复制 config.example.json 到受保护路径，核实 Clinical public 各表原生三键、时间语义、is_deleted 位及状态枚举。默认不采登记。仅经核实登记具备 admission_time 和有效状态后才可增加 inpat_registration 并设置 registration_time_verified 为 true。verified_pairs 为已核验的一一对应数组，每项 host 与 native 均按机构、患者、住院顺序给出三个字符串。无映射不读 Cache 报告。Cache 入口为只读 cache_raw.source_record，不直连东华。检查合成样本与实际源列、单位、版本和延迟差异。
3. 在仓库根执行以下命令。check 仅核验连接身份和列，不证明业务字段取值或来源完整。取得独立授权后才可将 enabled 设为 true 并安装。install 可重复建缺失对象，升级前停止独立进程、备份专库与配置，检查结构差异，不能自动转换旧版隔离实验库。
```sh
export PYTHONPATH="$PWD/apps/medqc-data-integration/src"
export PGSERVICEFILE=/etc/inpatient/pg_service.conf
tool=tools/clinical_roster/ward_service.py
cfg=/etc/inpatient/config.json
python "$tool" check "$cfg"
# 以下仅限已授权的独立环境
python "$tool" install "$cfg"
python "$tool" once "$cfg"
python "$tool" status "$cfg"
# 另行开启 schedule 后方可常驻
python "$tool" watch "$cfg"
```
4. 用独立进程管理器前台运行 watch，禁止挂入出院任务。SIGTERM 停止，未提交事务回滚。每轮有互斥锁。失败记录异常类型及 SQLSTATE，下一轮按源端当前可见集重试。监控标准错误、status 的最后观察时间、held 数、最近封存截止时间。连续两轮无成功或午夜后无当日封存须告警停评。回退时停独立任务，保留专库和冻结批次，未经验证不降级写入。
5. 医院时区 UTC+8。午夜前十五分钟内需至少两次成功轮询，下一轮确认已提交的前一帧，过零点后首次成功轮询按午夜截止封存。无合格帧保留缺口。读取仅按 READ_CONTRACT.md。活动住院按键与摘要对账，出院默认复查14天，延迟更久或轮询间出现又消失的版本不保证捕获。保留历史，不将底层 cdm 表直接作为业务入口。禁止外发日志以外的患者资料。

## R3 专库升级

仅限经授权的在院专库。停止在院 watch，备份并验证恢复能力。在既有配置中明确指定 diagnosis_tables 数组（可选 admission_record_diagnosis、admission_record_tcm_diagnosis，未配置不采）。先运行 check。结构化入院要求源端具有机构与完整文书号的正式主键；诊断表须有完整住院三键、document_id、diagnosis_id、diagnosis_type、is_deleted 和可用名称字段。不匹配即停止，不创建或改造源表。

运行 install 时单事务把本专库 cdm.admission_record 主键从住院三键扩展到三键加 document_id，建立 ward.diagnosis_item。既有空文书编号、依赖约束冲突或非预期主键需停查。不得对出院库执行。先用 once 检查 held、diagnosis_held 与冻结试评。历史快照不重写，旧版未封存帧不转正。结构化章节按文书保存在 ward.current_item 及历史中，诊断在独立账本，冻结视图按归属装配。底层 cdm 表不直接提供准入。禁止旧版直接写入升级库，特别是同住院已产生多文书后。回退前停独立任务并保留升级后增量，先在新隔离库验证备份，不得把新数据直接回滚丢弃。
