# 诊断探针（diagnostic probes）

本目录存放一次性/对照用的本地性能探针，不属于 `grate_boiler_cite` 包的运行时代码，
正式基准与故障回放请使用包内入口：

```bash
# 多机组并发基准（线程不塌方 + 进程级扩展 + 尾时延/内存上限）
PYTHONPATH=src python3 -m grate_boiler_cite.cli cbench --units 8 --frames 120

# 断流/切版未闭合帧隔离的确定性故障回放
PYTHONPATH=src python3 -m grate_boiler_cite.cli replay
```

`perf_probe.py` 用于改造前后的同条件对照（16 字节分片、多机组线程并发），可独立运行：

```bash
python3 -I probe/perf_probe.py
```
