## MaaBanG v0.7.19

修复协力演出结算跳过演出后对话及识别延迟期间误发返回键触发退出游戏确认的高频故障（#69），修复 MFAAvalonia 释放 Agent 进程顺序导致的 `MaaResource` 泄露崩溃（#68），并完善代打演出前置配置说明与 CI 打包产物保留策略（#67、#69）。

### 结算返回键防误触修复（#69）

- **弹窗与演出后对话步进重置**：`SettlementNavigator` 在 `handle_modals()` 命中后重置步进为安全点击，避免关掉结算弹窗后下一帧直接发送 `ANDROID_KEYCODE_BACK`；`talk_handler()` 命中演出后对话（`LV_TalkMenu → LV_TalkSkip → LV_TalkSkipConfirm`）后重置步进并停用本轮剩余结算的 `BACK` 按键，彻底避免跳过对话返回主页的非纯黑淡入过渡帧误触「要关闭游戏吗？」。
- **对话后停滞安全兜底**：在对话后停用 `BACK` 期间，若连续安全像素点击画面无变化，自动回退底部安全按钮 OCR 识别（保留限次重试保护），避免异常页面卡死。
- **发 `BACK` 前过期帧实时复核**：当单轮识别耗时达到 `0.35s` 以上时，发送 `BACK` 前重新采一帧复核；若最新画面已变黑、弹出对话框、到达主页/目标页或发生大幅场景切换，则中止本次 `BACK` 并回主循环按新帧处理。

### 长期运行内存与资源泄露修复（#68）

- **修复 Agent 与 `MaaTasker` 释放顺序**：新增 `tools/patches/mfaa-agent-dispose-leak.patch`，在 `AgentHelper.KillSingleAgent` 中先释放 `MaaAgentClient` 再释放底层 `Process`，并在 `DisposeMaaTasker` 的 `finally` 中兜底幂等释放 `Controller` 与 `Resource`，消除重连时的 `释放 MaaTasker 失败：No process is associated with this object.` 警告与 `MaaResource` / ONNX Runtime (DirectML) Session 泄露，解决连续多日运行后触发 `0xc0000409` 崩溃的问题。

### 文档与工程维护（#67、#69）

- **代打演出前置配置提示**：在 `README.md` 的功能一览、快速开始及各代打演出章节显著强调首次使用前需按「代打推荐设定」运行「演出预先设置」。
- **CI 打包产物优化**：`.github/workflows/install.yml` 改为仅在 `v*` 标签发版或手动触发时上传 `windows-package` 产物并将保留时间设为 1 天，避免临时 Artifacts 长期累积。

### 验证范围

- **单元测试与 CI**：PR #67、#68、#69 均通过 GitHub Actions `check / resource` 与 `package / windows` 全量测试、打包、UI、升级与任务迁移验证；新增 `test_agent_dispose_patch.py` 并在 `test_settlement_navigator.py` 补充 5 组结算竞态与回退回归测试（16/16 通过）。

完整解压后运行根目录 MaaBanG.exe，也可使用整包更新。更新后重新启动 MaaBanG。
