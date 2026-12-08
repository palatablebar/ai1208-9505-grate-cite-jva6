# 系统架构设计（`grate_boiler_cite`）

## 1. 业务背景与目标

垃圾焚烧发电厂的炉排运行助手在响应值班员提问时，模型输出以字节流形式持续到达，内容由三类语义交替组成：
1. 普通背景说明文本（介绍炉膛工况、料层分布、灰渣燃尽特征）；
2. 内嵌规程引用块 `[[cite:doc#rev|clause]]`（声明依据的运行规程编号、修订版号与条款摘要）；
3. 参数调节建议块 `<<adjust {...}>>`（给出具体炉排机组、执行机构参数、目标氧量、预测炉温与引用规程列表）。

系统需要在流式接收过程中实时解析、区分并裁决这三类内容：
- 背景说明文本确认不处于未闭合标记边界时即时增量吐出，降低运行员等待延迟；
- 涉及一次/二次风门、给料推杆或炉排频率的调节建议块完整缓冲，在完成语法校验、规程有效性与废止黑名单核查、炉温/氧量安全红线校验以及会话规程版本一致性比对后，才允许落盘为可执行调节建议单；
- 任何引用已废止规程、触发炉温/氧量越限、格式残缺或超过嵌套深度的片段均被局部隔离并记录审计原因，同时将扫描游标重同步至下一个合法边界，确保同一流中的后续合规建议不受影响。

## 2. 模块划分与有向无环依赖图

系统由八个物理隔离的业务子包与顶层编排入口构成，所有跨子包依赖仅通过公开的 `contracts.py`、`service.py` 或 `__init__.py` 门面衔接，严格保持无环拓扑（DAG）：

```text
boiler_audit_sqlite  (底层 SQLite WAL 持久化：规程版本、检查点、隔离表、核准单)
   ▲       ▲       ▲                 ▲
   │       │       │                 │
   │  sop_revocation_guard    revoked_ref_quarantine
   │       ▲                         ▲
   │       └──────────┐   ┌──────────┘
   │                  │   │
furnace_stream_hub   advice_commit_arbiter
   │                  ▲
   ▼                  │
cjk_utf8_assembler    │
   ▲                  │
   │                  │
bracket_cite_lexer    │
   ▲                  │
   │                  │
citation_answer_fsm ──┘

coordinator.py 负责按管线顺序装配八个子包并暴露 CLI 与 HTTP 能力
```

### 各子包职责说明

- **`boiler_audit_sqlite`**：维护 SQLite WAL 数据库连接、Schema 初始化、规程版本快照与乐观锁更新（基于 `expected_version` 比较交换）、机组会话检查点表、异常片段隔离表以及按 `(unit_id, idempotency_key)` 去重的核准调节建议台账。
- **`cjk_utf8_assembler`**：状态化 UTF-8 字节装配器。处理前导 BOM（`\xef\xbb\xbf`）跨首包剥离，缓存未完结的多字节序列（CJK 汉字、全角标点、Emoji 与组合附加符号），拦截过长编码、代理区码位及非法续字节并生成精确的字节偏移与字符偏移映射。
- **`bracket_cite_lexer`**：增量词法扫描器。基于有界暂存游标识别转义字符、`[[cite:`、`]]`、`<<adjust`、`>>` 与 JSON 字符串字面量边界，确保 JSON 字符串内部的 `>>` 或 `\"` 在任意 1 字节切分下都不会误触发帧结束。
- **`citation_answer_fsm`**：三态嵌套语法状态机（`NARRATIVE` / `CITATION` / `ADJUSTMENT`）。校验引用块三段式字段、解析调节块 JSON 载荷（含千分位数字规整与嵌套深度计数），并在遇到未闭合块、意外闭合符、超深嵌套或 EOF 截断时发出隔离事件并完成重同步。
- **`sop_revocation_guard`**：规程有效性与燃烧安全红线校核引擎。依据会话绑定的规程版本号检查每条引用是否有效或已废止；多条引用并存时遵循废止条款优先阻断原则；校核烟膛温度、烟气氧量、风门调幅、炉排频率与料层厚度边界。
- **`revoked_ref_quarantine`**：隔离登记与续流统计模块。接收解析器与裁决器上报的畸形、截断、超深嵌套、作废引用与版本陈旧片段，规范化摘要截断后持久化至 SQLite 隔离台账，并维护按会话与按原因码聚合的诊断统计。
- **`furnace_stream_hub`**：多机组流式接入与内存配额管理中心。隔离不同焚烧炉排机组（如 `G1`、`G2`、`G3`）的活跃会话，打开会话时锁定当前有效的规程策略版本，使用读指针偏移的 `bytearray` 压缩缓冲区避免二次拼接，并在超过单会话或全局内存配额时触发背压异常。
- **`advice_commit_arbiter`**：早吐与缓冲核准裁决器。对无动作风险的正文片段执行早吐；对调节建议帧在提交前执行完整规程校核、实时版本一致性核对（检测后台是否已发生规程废止或版本回滚）与幂等键落盘，陈旧会话的未提交帧一律阻断并隔离。

## 3. 状态传播与版本一致性链路

1. `boiler_audit_sqlite` 持有全局单调递增的 `policy_version` 与对应版本的规程有效/废止集合；所有规程更新与版本回滚均通过 `BEGIN IMMEDIATE` 事务与乐观锁 `expected_version` 串行提交。
2. `furnace_stream_hub` 创建机组会话时读取当前 `policy_version` 并固化到会话上下文及 SQLite 检查点记录。
3. 流式分块依次经过 `cjk_utf8_assembler` -> `bracket_cite_lexer` -> `citation_answer_fsm` 产出结构化帧事件，同步推进会话已消费字节水位。
4. `advice_commit_arbiter` 收到背景说明帧直接标记早吐；收到调节帧时调用 `sop_revocation_guard` 核验引用与工况红线，再向 `boiler_audit_sqlite` 发起原子提交。若此时全局 `policy_version` 已变化，则立刻拒绝该陈旧会话提交，清空其待提交缓存并将未提交调节帧写入 `revoked_ref_quarantine`。

## 4. 性能与存储设计

- 流式读缓冲采用 `bytearray` 与逻辑消费游标 `read_pos`，仅当已消费前缀达到压实阈值或全部消费完毕时才执行切片压实，保持线性 $O(N)$ 时间复杂度与受控峰值内存。
- **多机组无护航并发**：协调器、接入枢纽与裁决器均改为“注册表锁 + 会话级 `RLock`”两级结构。注册表锁仅保护会话字典与全局配额计数，16 字节分片的解析、裁决与落盘在各机组会话锁内并行，不同机组不再争用全局锁。SQLite 策略快照与当前版本号在进程内按版本缓存（快照行只写一次，缓存严格一致），会话检查点按 `checkpoint_min_interval_bytes` 节流，消除每分片磁盘往返。
- **进程级线性扩展**：单进程线程受 GIL 约束仅能保证“不塌方”，真实按机组分片部署时每机组运行独立协调器与 SQLite WAL 库（`cbench --mode process`），聚合吞吐随机组数提升而单会话 P95 尾时延与缓冲峰值保持不变。
- SQLite 启用 `WAL` 日志模式与 `busy_timeout`，全部数据目录优先读取环境变量 `DATA_DIR` 或命令行 `--data-dir`，默认回落至系统临时目录，保证只读源码目录挂载环境下稳定运行。

## 5. 断流与切版的未闭合帧追溯

- 正常 `finalize` 走完整 UTF-8/词法/FSM 终结路径，EOF 未闭合帧产出 `TRUNCATED_EOF_FRAME` 隔离事件。
- 规程废止或版本回滚导致的切版不再静默清空会话缓冲：`invalidate_stale_sessions` 仅翻转生命周期并保留 `BoundedByteRing` 残留字节，协调器随后 `abandon_session` 将残留字节排空经过完整装配器、词法与 FSM 终结，未闭合帧以 `TRUNCATED_EOF_FRAME` / `UNCLOSED_FRAME` 落盘，已暂存未提交调节帧以 `STALE_POLICY_VERSION` 落盘，并追加一条 `SESSION_ABANDONED` 追溯标记后才关闭会话。
- 显式断流（HTTP `abandon` 或 CLI/API 调用）复用同一路径；`abandon_session` 幂等，重复调用不产生重复台账行，保证隔离台账在任意切分点下可复核、可重放（见 `fault_replay`）。
