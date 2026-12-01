## MaaBanG v0.7.17

优化演奏子进程触控时序精度与原生日志开销，并统一演出结算推进节拍（#62）。

### 演奏性能与定时器优化

- 演奏子进程（`chart_worker.py`）移除启动时的 `Toolkit.init_option()` 文件日志初始化，统一关闭原生 `StdoutLevel / SaveDraw / SaveOnError`；经实机交错 A/B 验证后默认关闭演奏子进程 `debug/maafw.log` 刷盘，消除高密触控期间每首约 1.42 MB 的日志锁写入开销（排障时仍可通过环境变量 `MAABANG_WORKER_NATIVE_LOG=file` 按需开启）。
- Windows 演奏阶段启用作用域级 `1 ms` 定时器精度（`timeBeginPeriod(1)` / `timeEndPeriod(1)` 配对释放，不修改进程优先级）与两段式混合等待（远期粗 `sleep`、最后 2 ms 短自旋精等待），并将停止文件 `stat` 节流至 25 ms，降低热路径抖动。
- `playback.json` 新增 `timer`、`timing_summary`（`late_ms / submit_ms / wait_ms / api_ms` 分位数与尖峰计数）及原生日志隔离校验字段，并附带 `tools/benchmark_worker_logging.py` 日志 A/B 对比工具。

### 统一演出结算推进

- 新增统一结算推进器 `SettlementNavigator` 并全量接入自动演出、谱面／CP 挑战演出、联网演出与舞台挑战 4 处结算流程。
- 在 Android ADB 设备上采用最右下角安全像素 `(1279, 719)` 与 Android `BACK` 键单步交替推进，提升对结算动画与活动新弹窗的适应性；结果未确认前不提前发送 `BACK`，到达终点后立即停止无越界输入。
- 若 `BACK` 控制器返回失败或连续两次画面无变化，自动回退安全信息弹窗与右下角确认按钮识别（有界补点）；继续硬拦截演出失败、交易／选择弹窗及意外触发的退出游戏确认框。

### 验证范围

- 单元测试与 CI：PR #62 在 GitHub Actions 上通过 `resource`（全量 `unittest`、资源检查、JSON Schema 校验）与 `windows` 完整打包及 UI／升级／任务迁移验证；新增 `test_worker_logging`、`test_playback_timer` 与 `test_settlement_navigator` 覆盖日志隔离、定时器配对释放、混合等待、BACK 失败／停滞回退及硬拦截保护。
- 实机验证（MuMuPlayer 15.0 `EmulatorExtras`，0 火零消耗）：
  - `SAVIOR OF SONG / EXPERT`（Lv.28）交错 6 轮日志 A/B（`file → off × 3`，共 24,186 次触控事件）：`off` 组 0 字节日志，`submit_ms` P50/P99 分别下降 37.5%／33.2%，Max 从 `9.649 ms` 降至 `1.074 ms`（-88.9%）；`late_ms` 中位数 `0.000 ms`、P99 `0.52–0.93 ms`；6 轮结算均零回退完成并返回主页。
  - 协力自由房间 `ロメオ / EXPERT`（Lv.25，`off` 模式）：620 PERFECT ALL PERFECT，`submit_ms Max = 0.572 ms`，`late_ms P50/P99 = 0.000/0.778 ms`，团队与个人结算零回退完成并返回主页。
- 未覆盖范围：本版实机未逐一覆盖自动演出、巡演、CP 挑战、舞台挑战及纯 `MaaTouch` 后端，相关逻辑与回退路径由单元测试及固定截图回放覆盖。

完整解压后运行根目录 MaaBanG.exe，也可使用整包更新。更新后重新启动 MaaBanG。
