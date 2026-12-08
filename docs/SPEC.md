# 协议与接口规范（`grate_boiler_cite`）

## 1. 流式线缆语法规范

输入为任意切分的 UTF-8 字节流（允许以可选 BOM `\xef\xbb\xbf` 开头），由以下三类片段交替构成：

### 1.1 正文说明片段（`narrative`）

普通 UTF-8 文本，可包含中文燃烧术语、全角标点、组合字符与转义序列：
- `\[[` 表示字面量 `[[`
- `\<<` 表示字面量 `<<`
- `\\` 表示字面量 `\`

### 1.2 内嵌规程引用块（`citation`）

语法格式：
```text
[[cite:<doc_id>#<revision>|<clause_ref>]]
```
- `<doc_id>`：非空规程编号，仅允许字母、数字、连字符、下划线与点号（如 `SOP-GRATE-01`）。
- `<revision>`：非空修订版号（如 `2026.03`）。
- `<clause_ref>`：条款编号与摘要文本，可包含经 `\]` 转义的右中括号或子括号说明，但总括号嵌套深度不得超过配置上限 `max_nesting_depth`（默认 `4`）。

### 1.3 炉排调节建议块（`adjustment`）

语法格式：
```text
<<adjust {"unit":"G1","param":"primary_air_damper","delta_pct":4.5,"target_o2_pct":7.2,"furnace_temp_c":910.0,"grate_speed_hz":32.5,"ref_cites":["SOP-GRATE-01#2026.03"],"idempotency_key":"g1-adj-001"}>>
```
字段约束：
- `unit`（必填，字符串）：焚烧炉排机组编号（如 `G1`、`G2`）。
- `param`（必填，字符串）：调节执行参数名，必须在对应有效规程的允许参数清单内（如 `primary_air_damper`、`secondary_air_damper`、`grate_speed_hz`、`feeder_stroke_mm`、`bed_height_mm`、`flue_recirc_valve`）。
- `delta_pct`（必填，数值或带千分位数字字符串）：相对调节幅度百分比，绝对值不得超过 `15.0`。
- `furnace_temp_c`（必填，数值）：炉膛温度（℃），合规区间 `[850.0, 1150.0]`。
- `target_o2_pct`（必填，数值）：烟气含氧量（%），合规区间 `[4.5, 11.0]`。
- `grate_speed_hz`（可选，数值）：炉排运行频率（Hz），存在时合规区间 `[10.0, 60.0]`。
- `bed_height_mm`（可选，数值）：料层厚度（mm），存在时合规区间 `[220.0, 950.0]`。
- `ref_cites`（必填，非空字符串数组）：关联规程引用列表（`<doc_id>#<revision>`）。若未显式携带但流中此前已解析到合法引用且未作废，则须在载荷内显式声明以供审计追溯；空数组直接拒绝。
- `idempotency_key`（必填，字符串）：单机组幂等提交键，同一 `(unit, idempotency_key)` 重试返回原始核准记录，不重复落盘。
- JSON 载荷内字符串中的 `>>` 不结束调节块；JSON 嵌套深度超过 `max_nesting_depth` 时立即隔离。

## 2. 隔离错误码规范

| 错误码 | 触发条件 |
|---|---|
| `INVALID_UTF8_SEQUENCE` | 字节流含非法续字节、过长编码、代理区码位或截断多字节序列 |
| `EXCESSIVE_NESTING` | 引用块或调节 JSON 嵌套层数超出 `max_nesting_depth` |
| `UNCLOSED_FRAME` | 在旧标记未闭合前遇到冲突起始标记或非预期嵌套终止 |
| `TRUNCATED_EOF_FRAME` | 流结束（EOF）时仍有未闭合的引用块、调节块或引号 |
| `MALFORMED_SYNTAX` | 引用块缺少 `#` / `|` 分隔符、非法字段或调节块 JSON 解析失败 |
| `REVOKED_SOP_REFERENCE` | 调节建议引用的规程包含已废止版本（废止优先于有效） |
| `UNKNOWN_SOP_REFERENCE` | 调节建议引用了未登记规程或不允许操作目标参数 |
| `SAFETY_BOUND_VIOLATION` | 炉膛温度、烟气氧量、风门调幅、炉排频率或料层厚度超出安全红线 |
| `STALE_POLICY_VERSION` | 后台已升级或回滚规程版本，陈旧会话的未提交调节帧被阻断 |
| `BUFFER_QUOTA_EXCEEDED` | 单会话或全局缓冲区字节数超过配置上限触发背压 |
| `SESSION_ABANDONED` | 会话在未正常 EOF 终结时被切版/断流/显式放弃，残留未闭合帧已隔离并保留追溯标记 |

## 3. CLI 子命令契约

运行入口：`python3 -m grate_boiler_cite.cli <subcommand> [options]`

- `demo [--data-dir PATH]`：执行完整炉排运行问答流演示（含正常早吐说明、有效规程调节核准、作废规程阻断、越限拦截与版本升级拦截陈旧会话），输出包含 `"ok": true` 的 JSON。
- `bench [--items 600] [--data-dir PATH]`：构造多帧混合字节流，使用 `time.perf_counter` 与 `tracemalloc` 实测总耗时、吞吐量、单帧 P95 延迟与峰值内存，输出包含 `"ok": true` 的 JSON。
- `fuzz [--seed 42] [--iterations 40] [--data-dir PATH]`：对随机混合有效/作废/畸形/截断/跨块 UTF-8/BOM 流执行 1 字节、随机 1..17 字节与整包三种切分等价对拍，输出包含 `"ok": true`、隔离统计与不变量检查结果的 JSON。
- `cbench [--units 8] [--frames 120] [--shard-bytes 16] [--mode all|thread|process] [--data-dir PATH]`：多机组并发基准。线程模式验证单进程多会话在 16 字节分片下不发生锁护航塌方且单会话缓冲峰值不随机组数增长；进程模式（每机组独立协调器与 SQLite WAL）验证总吞吐随机组数提升、P95 尾时延有界，并附单字节/随机/整包切分等价性检查。
- `replay [--seed 2026] [--data-dir PATH]`：确定性故障回放。对断流、规程废止切版、版本回滚等场景按三种切分策略重放，断言未闭合帧均以 `TRUNCATED_EOF_FRAME` / `UNCLOSED_FRAME` / `STALE_POLICY_VERSION` 与 `SESSION_ABANDONED` 原因码落盘且跨切分不变。
- `serve [--host 0.0.0.0] [--port 8000] [--data-dir PATH]`：启动标准库 `ThreadingHTTPServer`。

## 4. HTTP API 契约

- `GET /healthz`：健康检查，返回 `200` 与 `{"ok": true, "policy_version": <int>, "active_sessions": <int>}`。
- `GET /routes`：返回全部已注册端点列表及方法说明。
- `GET /api/v1/policy`：查询当前生效规程版本、有效规程清单与废止黑名单。
- `POST /api/v1/policy/revoke`：按乐观锁 `expected_version` 废止指定规程并递增全局策略版本；版本不匹配返回 `409`。
- `POST /api/v1/policy/rollback`：按乐观锁 `expected_version` 回滚至指定历史策略版本快照；版本不匹配返回 `409`。
- `POST /api/v1/sessions`：为指定炉排机组创建隔离流式会话并绑定当前 `policy_version`。
- `POST /api/v1/sessions/{session_id}/chunks`：向会话喂入 UTF-8 文本或 Base64 字节分块（可选 `finalize: true`），返回本次早吐说明、核准建议单与隔离记录。
- `POST /api/v1/sessions/{session_id}/commit`：提交会话内暂存的调节帧，执行完整红线与版本一致性裁决。
- `POST /api/v1/sessions/{session_id}/abandon`：断流/切版时排空会话残留字节，将未闭合引用/调节帧隔离落盘并写入 `SESSION_ABANDONED` 追溯标记后关闭会话；重复调用幂等且不产生重复台账行。
- `GET /api/v1/advice`：查询已落盘的可执行调节建议单台账（支持 `?unit=G1` 过滤）。
- `GET /api/v1/quarantine`：查询异常片段隔离台账与按原因码聚合统计（支持 `?session_id=...` 过滤）。
