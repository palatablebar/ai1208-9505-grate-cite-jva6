> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Grate Boiler Cite (`grate_boiler_cite`)

焚烧炉排燃烧调节问答引用流式解析与作废规程阻断引擎。面向生活垃圾焚烧发电厂炉排运行问答流，增量解析交替出现的正文说明、内嵌规程引用块 `[[cite:doc#rev|clause]]` 与炉排参数调节建议块 `<<adjust {...}>>`，在流式输出阶段区分只读说明与受控调节动作，拦截作废规程引用及超出炉温/烟气氧量安全红线的建议，最终生成具备幂等追溯记录的可执行调节建议单。

## 核心能力

- **跨分块 UTF-8 增量装配**：支持按单字节、随机分块或整包方式输入含中文燃烧术语、全角标点、组合字符与前导 BOM 的字节流，在任意切分点保持字节偏移与字符偏移严格一致，并对非法续字节执行单点替换而不中断后续流。
- **增量词法与三态嵌套状态机**：解析 `narrative`（正文）、`[[cite:doc#rev|clause]]`（规程引用）与 `<<adjust {...}>>`（调节动作 JSON 载荷）三态交替流；支持 JSON 字符串内转义尖括号与嵌套深度上限约束，确保单字节切分、随机分块与整包输入产出逐事件一致结果。
- **规程修订版本与红线校核**：基于 SQLite WAL 持久化维护运行规程有效版本、废止清单与炉排安全红线（如炉膛温度 `850.0℃–1150.0℃`、烟气氧量 `4.5%–11.0%`、风门单次调幅与推料频率范围），多引用冲突时废止条款优先阻断。
- **早吐与缓冲核准裁决**：背景说明段在安全边界即时增量下发；涉及一次/二次风门、炉排给料频率与料层调节的动作帧完整缓冲并校验规程版本一致性，规程版本升级或回滚时自动阻断陈旧会话的未提交调节帧。
- **异常片段隔离与续流**：将引用作废规程、超深嵌套、未闭合尾包与残缺 JSON 载荷隔离至独立隔离台账并同步游标至下一合法标记边界，不破坏同流后续合规片段。

## 模块结构

- `src/grate_boiler_cite/boiler_audit_sqlite/`：SQLite WAL 规程版本表、会话检查点、隔离台账与幂等核准单持久化
- `src/grate_boiler_cite/cjk_utf8_assembler/`：前导 BOM 剥离、跨分块 UTF-8 续接与精确字节/字符偏移计算
- `src/grate_boiler_cite/bracket_cite_lexer/`：双括号引用与尖括号调节块的增量词法扫描器
- `src/grate_boiler_cite/citation_answer_fsm/`：正文/引用/调节块三态嵌套状态机与截断重同步
- `src/grate_boiler_cite/sop_revocation_guard/`：规程修订有效性、废止黑名单优先级与烟温氧量红线校核
- `src/grate_boiler_cite/revoked_ref_quarantine/`：异常片段分级隔离、游标恢复与持久化登记
- `src/grate_boiler_cite/furnace_stream_hub/`：炉排机组会话隔离、有界流式缓冲区与内存配额背压
- `src/grate_boiler_cite/advice_commit_arbiter/`：说明早吐与调节动作缓冲核准、版本一致性与幂等落盘裁决
- `src/grate_boiler_cite/coordinator.py`：端到端流式管线编排、随机切分对拍与基准评测入口
- `src/grate_boiler_cite/cli.py` / `http_api.py`：标准库命令行工具与 `ThreadingHTTPServer` HTTP 接口

## 快速运行

仅依赖 Python 3.11 标准库，无需安装第三方包。

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行端到端炉排燃烧调节演示
PYTHONPATH=src python3 -m grate_boiler_cite.cli demo

# 运行吞吐、P95 延迟与峰值内存基准测试
PYTHONPATH=src python3 -m grate_boiler_cite.cli bench --items 600

# 运行多机组并发基准（线程不塌方 + 进程级吞吐扩展 + 尾时延/内存上限校验）
PYTHONPATH=src python3 -m grate_boiler_cite.cli cbench --units 8 --frames 120 --shard-bytes 16

# 运行断流/切版未闭合帧隔离的确定性故障回放
PYTHONPATH=src python3 -m grate_boiler_cite.cli replay --seed 2026

# 运行随机任意切分等价性与畸形流隔离验证
PYTHONPATH=src python3 -m grate_boiler_cite.cli fuzz --seed 42 --iterations 40

# 启动 HTTP 服务（默认端口 8000）
PYTHONPATH=src python3 -m grate_boiler_cite.cli serve --host 0.0.0.0 --port 8000
```

## Docker Compose 部署

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18334/healthz
curl -s http://127.0.0.1:18334/routes
docker compose down --remove-orphans
```

详细架构与接口契约见 [docs/DESIGN.md](docs/DESIGN.md) 与 [docs/SPEC.md](docs/SPEC.md)。
