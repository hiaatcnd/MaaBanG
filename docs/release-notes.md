## MaaBanG v0.7.21

整包更新支持多线程分块与跨重启断点续传，同时修复「开始唤醒」拉起 MuMu 模拟器与 ADB 进程继承安装目录作为工作目录导致更新搬移被拒绝的问题，并增强目录占用诊断信息（#73）。

### 整包更新下载加速与断点续传（#73）

- **多线程 HTTP Range 分块下载与跨重启续传**：新增 `tools/MaaBanGDownload.cs` 与 `tools/patches/mfaa-resumable-download.patch`。当服务端支持 `Range` 且包体 ≥ 4 MiB 时自动启用 8 线程（可通过 `MAABANG_DOWNLOAD_CONCURRENCY` 调整，1～16）× 2 MiB 分块并行下载，持久化 `.part` 与 `.part.meta.json` 实现跨重试、跨进程重启断点续传；若服务端不支持 Range 则自动回退到带单读超时保护的单流下载。
- **卡死超时与 GitHub 302 SAS 签名自动刷新**：为每次网络读取增加 20 秒单读卡死超时，遇到半开连接/假死快速重试单个 2 MiB 分块；共享重定向链接并在收到 `401/403/404/410/416` 或缓存超过 15 分钟时自动重新跟随原链接刷新 GitHub 限时签名，并校验 `Content-Range` 与远程校验标识，不因签名过期丢弃已下进度。
- **修复失败重试与已校验缓存复用**：修复 `VersionChecker.DownloadWithRetry` 因底层捕获异常返回 `(false, path)` 而实际从未触发重试的问题；若临时目录中已存在远程 SHA256 校验通过的缓存安装包，则直接复用跳过重复下载。

### 唤醒工作目录隔离与目录占用诊断（#73）

- **脱离安装目录的工作目录隔离**：`tools/MaaBanGWakeup.cs` 启动 `wakeup_host.py` / `exit_host.py` 时将 `WorkingDirectory` 从 `AppPaths.DataRoot`（安装目录内 `app\`）改为 `AppPaths.UserDataRoot`（`%USERPROFILE%\.maabang`）；`agent/wakeup_host.py` 的 `command()` 对绝对路径可执行文件默认以其所在目录作为 `cwd`，彻底避免新拉起的 `mumu-cli.exe`、`MuMuNxMain.exe` 与 `adb.exe` 继承安装目录句柄阻塞更新。
- **更新器只读占用进程诊断**：`tools/MaaBanGUpdater.cs` 维持绝不强杀非 ADB 进程的安全约束，在目录搬移重试耗尽仍受阻时通过只读 `AdbDirectoryLock.DescribeBlockers()` 扫描同用户占用目标目录的进程，写入 `update-events.jsonl`（`directory-move-blockers` 事件）并在错误提示中明确列出占用进程名与 PID，便于排查旧版本遗留占用。

### 验证范围

- **单元测试与 CI**：PR #73 已通过 GitHub Actions `check / resource`（`maa-tools check`、全量单元测试、JSON Schema 校验）与 `package / windows` 完整 .NET 10 UI 编译、整包构建、UI 冒烟、升级及任务迁移验证；本地全量运行 `unittest` 共 1,389 项（1,388 通过，0 失败，1 跳过——缺少私人等待/演出截图），含 `test_package_update.py` 20/20、`test_wakeup.py` 40/40、`test_resumable_download_patch.py` 5/5。
- **未覆盖范围**：本次发布未做实机跨版本在线整包自更新与游戏联机实测；若从旧版本更新时仍因旧版唤醒拉起的 `MuMuNxMain.exe` 占用目录导致搬移受阻，先关闭旧模拟器进程后重试即可，升级至 `v0.7.21` 后新拉起的模拟器不再继承安装目录。

完整解压后运行根目录 MaaBanG.exe，也可使用整包更新。更新后重新启动 MaaBanG。
