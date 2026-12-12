using Avalonia.Controls;
using MFAAvalonia.Extensions.MaaFW;
using Newtonsoft.Json;
using System;
using System.Buffers;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Threading;
using System.Threading.Tasks;

namespace MFAAvalonia.Helper;

// Multi-connection HTTP Range downloader with cross-retry / cross-restart resume
// and automatic GitHub release redirect (SAS) refresh. Falls back to single-stream
// download with per-read stall detection when the server does not support Range.
internal static class MaaBanGDownload
{
    private const int DefaultConcurrency = 8;
    private const int MaxConcurrency = 16;
    private const long ChunkSizeBytes = 2L * 1024 * 1024;
    private const long MinParallelSizeBytes = 4L * 1024 * 1024;
    private const int ReadBufferSize = 64 * 1024;
    private const int MaxChunkAttempts = 6;
    private const int MaxProbeAttempts = 3;
    private static readonly TimeSpan HeaderTimeout = TimeSpan.FromSeconds(30);
    private static readonly TimeSpan ReadStallTimeout = TimeSpan.FromSeconds(20);
    private static readonly TimeSpan SignedUrlRefreshInterval = TimeSpan.FromMinutes(15);

    private sealed class DownloadMetadata
    {
        public string Url { get; set; } = string.Empty;
        public long TotalBytes { get; set; }
        public long ChunkSize { get; set; }
        public string? ETag { get; set; }
        public string? LastModified { get; set; }
        public List<int> CompletedChunks { get; set; } = new();
    }

    private sealed class ProbeResult
    {
        public bool SupportsRange { get; init; }
        public long TotalBytes { get; init; }
        public string? ETag { get; init; }
        public string? LastModified { get; init; }
        public string? SuggestedFileName { get; init; }
        public Uri EffectiveUri { get; init; } = null!;
    }

    public static async Task<(bool, string)> DownloadFileAsync(
        string url,
        string filePath,
        ProgressBar? progressBar,
        TextBlock? downloadSizeTextBlock = null,
        TextBlock? downloadSpeedTextBlock = null)
    {
        var targetFilePath = filePath;
        try
        {
            using var httpClient = CreateDownloadHttpClient();
            var probe = await ProbeWithRetryAsync(httpClient, url);

            if (!string.IsNullOrEmpty(probe.SuggestedFileName))
            {
                var safeName = Path.GetFileName(probe.SuggestedFileName);
                var suggestedExt = Path.GetExtension(safeName);
                if (!string.IsNullOrEmpty(suggestedExt))
                {
                    var dir = Path.GetDirectoryName(filePath)!;
                    var newFileName = Path.GetFileNameWithoutExtension(filePath) + suggestedExt;
                    targetFilePath = Path.Combine(dir, newFileName);
                }
            }

            if (probe.SupportsRange && probe.TotalBytes >= MinParallelSizeBytes)
            {
                await DownloadParallelResumableAsync(
                    httpClient,
                    url,
                    probe,
                    targetFilePath,
                    progressBar,
                    downloadSizeTextBlock,
                    downloadSpeedTextBlock);
                return (true, targetFilePath);
            }

            await DownloadSingleStreamAsync(
                httpClient,
                url,
                targetFilePath,
                progressBar,
                downloadSizeTextBlock,
                downloadSpeedTextBlock);
            return (true, targetFilePath);
        }
        catch (HttpRequestException httpEx)
        {
            LoggerHelper.Error($"HTTP 请求失败：原因={httpEx.Message}", httpEx);
            return (false, targetFilePath);
        }
        catch (IOException ioEx)
        {
            LoggerHelper.Error($"文件操作失败：原因={ioEx.Message}", ioEx);
            return (false, targetFilePath);
        }
        catch (OperationCanceledException cancelEx)
        {
            LoggerHelper.Error($"下载超时或已取消：原因={cancelEx.Message}", cancelEx);
            return (false, targetFilePath);
        }
        catch (Exception ex)
        {
            LoggerHelper.Error($"下载文件时发生未知错误：原因={ex.Message}", ex);
            return (false, targetFilePath);
        }
    }

    private static HttpClient CreateDownloadHttpClient()
    {
        var client = VersionChecker.CreateHttpClientWithProxy();
        // Per-request header timeout and per-read stall timeout are enforced via
        // CancellationTokenSource so long transfers never hit a fixed total cap.
        client.Timeout = Timeout.InfiniteTimeSpan;
        client.DefaultRequestHeaders.UserAgent.Clear();
        client.DefaultRequestHeaders.UserAgent.ParseAdd("request");
        client.DefaultRequestHeaders.Accept.Clear();
        client.DefaultRequestHeaders.Accept.ParseAdd("*/*");
        return client;
    }

    private static int ResolveConcurrency(int chunkCount)
    {
        var configured = DefaultConcurrency;
        var raw = Environment.GetEnvironmentVariable("MAABANG_DOWNLOAD_CONCURRENCY");
        if (!string.IsNullOrWhiteSpace(raw) && int.TryParse(raw.Trim(), out var parsed))
            configured = parsed;
        return Math.Clamp(configured, 1, Math.Min(MaxConcurrency, Math.Max(1, chunkCount)));
    }

    private static bool IsGitHubReleaseAssetApiUrl(string url)
    {
        return Uri.TryCreate(url, UriKind.Absolute, out var uri)
            && uri.Host.Equals("api.github.com", StringComparison.OrdinalIgnoreCase)
            && uri.AbsolutePath.Contains("/releases/assets/", StringComparison.OrdinalIgnoreCase);
    }

    private static HttpRequestMessage BuildRequest(Uri requestUri, string originalUrl, long? rangeFrom = null, long? rangeTo = null)
    {
        var request = new HttpRequestMessage(HttpMethod.Get, requestUri)
        {
            Version = HttpVersion.Version11,
            VersionPolicy = HttpVersionPolicy.RequestVersionOrLower,
        };
        if (rangeFrom.HasValue)
            request.Headers.Range = new RangeHeaderValue(rangeFrom.Value, rangeTo);

        // Only attach GitHub API headers / token when targeting api.github.com itself,
        // never when requesting a redirected storage host.
        if (IsGitHubReleaseAssetApiUrl(originalUrl)
            && requestUri.Host.Equals("api.github.com", StringComparison.OrdinalIgnoreCase))
        {
            request.Headers.Accept.Clear();
            request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/octet-stream"));
            request.Headers.TryAddWithoutValidation("X-GitHub-Api-Version", "2022-11-28");

            var gitHubToken = Instances.VersionUpdateSettingsUserControlModel.GitHubToken;
            if (!string.IsNullOrWhiteSpace(gitHubToken))
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", gitHubToken);
        }

        return request;
    }

    private static async Task<ProbeResult> ProbeWithRetryAsync(
        HttpClient httpClient,
        string url,
        CancellationToken cancellationToken = default)
    {
        Exception? lastError = null;
        for (int attempt = 1; attempt <= MaxProbeAttempts; attempt++)
        {
            cancellationToken.ThrowIfCancellationRequested();
            try
            {
                using var cts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                cts.CancelAfter(HeaderTimeout);
                using var request = BuildRequest(new Uri(url), url, 0, 0);
                using var response = await httpClient.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cts.Token);

                if (response.StatusCode == HttpStatusCode.PartialContent
                    && response.Content.Headers.ContentRange?.Length is long rangedTotal
                    && rangedTotal > 0)
                {
                    return new ProbeResult
                    {
                        SupportsRange = true,
                        TotalBytes = rangedTotal,
                        ETag = response.Headers.ETag?.Tag,
                        LastModified = response.Content.Headers.LastModified?.ToString("R"),
                        SuggestedFileName = ExtractSuggestedFileName(response),
                        EffectiveUri = response.RequestMessage?.RequestUri ?? new Uri(url),
                    };
                }

                if (response.StatusCode == HttpStatusCode.RequestedRangeNotSatisfiable)
                {
                    // Could be an empty file or non-rangeable endpoint; fall back to single stream.
                    return new ProbeResult
                    {
                        SupportsRange = false,
                        TotalBytes = 0,
                        EffectiveUri = response.RequestMessage?.RequestUri ?? new Uri(url),
                    };
                }

                response.EnsureSuccessStatusCode();
                return new ProbeResult
                {
                    SupportsRange = false,
                    TotalBytes = response.Content.Headers.ContentLength ?? 0,
                    ETag = response.Headers.ETag?.Tag,
                    LastModified = response.Content.Headers.LastModified?.ToString("R"),
                    SuggestedFileName = ExtractSuggestedFileName(response),
                    EffectiveUri = response.RequestMessage?.RequestUri ?? new Uri(url),
                };
            }
            catch (Exception ex) when (attempt < MaxProbeAttempts && !cancellationToken.IsCancellationRequested && IsTransientError(ex))
            {
                lastError = ex;
                LoggerHelper.Warning($"探测下载源失败（第 {attempt}/{MaxProbeAttempts} 次）：{ex.Message}");
                await Task.Delay(TimeSpan.FromSeconds(attempt), cancellationToken);
            }
        }

        throw lastError ?? new HttpRequestException("探测下载源失败");
    }

    private static string? ExtractSuggestedFileName(HttpResponseMessage response)
    {
        var header = response.Content.Headers.ContentDisposition;
        if (header == null)
            return null;
        var candidate = header.FileNameStar ?? header.FileName;
        if (!string.IsNullOrWhiteSpace(candidate))
            return candidate.Trim().Trim('"');
        return ParseFileNameFromHeader(header.ToString());
    }

    private static string? ParseFileNameFromHeader(string contentDisposition)
    {
        const string prefix = "filename=";
        var index = contentDisposition.IndexOf(prefix, StringComparison.OrdinalIgnoreCase);
        if (index < 0)
            return null;
        var filename = contentDisposition.Substring(index + prefix.Length);
        var semicolon = filename.IndexOf(';');
        if (semicolon >= 0)
            filename = filename.Substring(0, semicolon);
        filename = filename.Trim();
        if (filename.Length >= 2 && filename.StartsWith("\"") && filename.EndsWith("\""))
            filename = filename[1..^1];
        return string.IsNullOrWhiteSpace(filename) ? null : filename;
    }

    private static async Task DownloadParallelResumableAsync(
        HttpClient httpClient,
        string originalUrl,
        ProbeResult probe,
        string targetFilePath,
        ProgressBar? progressBar,
        TextBlock? downloadSizeTextBlock,
        TextBlock? downloadSpeedTextBlock)
    {
        var totalBytes = probe.TotalBytes;
        var chunkCount = (int)((totalBytes + ChunkSizeBytes - 1) / ChunkSizeBytes);
        var concurrency = ResolveConcurrency(chunkCount);
        var partPath = targetFilePath + ".part";
        var metaPath = targetFilePath + ".part.meta.json";

        Directory.CreateDirectory(Path.GetDirectoryName(targetFilePath)!);
        var completedSet = LoadOrInitializeResumeState(partPath, metaPath, originalUrl, probe, chunkCount);

        long alreadyCompletedBytes = 0;
        var pendingQueue = new ConcurrentQueue<int>();
        for (int i = 0; i < chunkCount; i++)
        {
            if (completedSet.Contains(i))
                alreadyCompletedBytes += ChunkLength(i, totalBytes);
            else
                pendingQueue.Enqueue(i);
        }

        LoggerHelper.Info(
            $"多线程断点下载：文件={Path.GetFileName(targetFilePath)}，大小={totalBytes}B，分块={chunkCount}，并发={concurrency}，已续传={completedSet.Count}/{chunkCount}（{alreadyCompletedBytes}B）");

        var startTime = DateTime.UtcNow;
        long totalBytesRead = alreadyCompletedBytes;
        long lastSampleBytes = alreadyCompletedBytes;
        long bytesPerSecond = 0;
        var lastSpeedUpdate = Stopwatch.StartNew();
        var uiThrottle = Stopwatch.StartNew();
        var progressLock = new object();
        var metaLock = new object();

        var resolvedUri = probe.EffectiveUri;
        long resolvedAtMs = Environment.TickCount64;
        var refreshIntervalMs = (long)SignedUrlRefreshInterval.TotalMilliseconds;
        using var refreshLock = new SemaphoreSlim(1, 1);

        void ReportProgress(bool force = false)
        {
            long currentBytes = Volatile.Read(ref totalBytesRead);
            long speedSnapshot;
            lock (progressLock)
            {
                if (!force && uiThrottle.ElapsedMilliseconds < 100)
                    return;
                uiThrottle.Restart();
                var elapsedSec = lastSpeedUpdate.Elapsed.TotalSeconds;
                if (elapsedSec >= 0.8)
                {
                    var delta = Math.Max(0, currentBytes - lastSampleBytes);
                    bytesPerSecond = (long)(delta / elapsedSec);
                    lastSampleBytes = currentBytes;
                    lastSpeedUpdate.Restart();
                }
                speedSnapshot = bytesPerSecond;
            }
            var pct = Math.Min((double)currentBytes / totalBytes * 100.0, 100.0);
            UpdateUiProgress(progressBar, downloadSizeTextBlock, downloadSpeedTextBlock, pct, currentBytes, totalBytes, speedSnapshot);
        }

        async Task<Uri> GetChunkUriAsync(Uri? failedUri, bool forceRefresh, CancellationToken ct)
        {
            if (!forceRefresh && (Environment.TickCount64 - Volatile.Read(ref resolvedAtMs)) < refreshIntervalMs)
                return Volatile.Read(ref resolvedUri);

            await refreshLock.WaitAsync(ct);
            try
            {
                var current = Volatile.Read(ref resolvedUri);
                var expired = (Environment.TickCount64 - Volatile.Read(ref resolvedAtMs)) >= refreshIntervalMs;
                if (!expired && (!forceRefresh || (failedUri != null && !Equals(failedUri, current))))
                    return current;

                LoggerHelper.Info($"正在刷新下载重定向链接：{originalUrl}");
                var refreshed = await ProbeWithRetryAsync(httpClient, originalUrl, ct);
                if (refreshed.TotalBytes > 0 && refreshed.TotalBytes != totalBytes)
                    throw new IOException($"远程文件大小已变更（预期 {totalBytes}，实际 {refreshed.TotalBytes}）");
                if (!ValidatorsMatch(probe.ETag, probe.LastModified, refreshed.ETag, refreshed.LastModified))
                    throw new IOException("远程文件内容已变更（ETag/Last-Modified 不一致）");

                Volatile.Write(ref resolvedUri, refreshed.EffectiveUri);
                Volatile.Write(ref resolvedAtMs, Environment.TickCount64);
                return refreshed.EffectiveUri;
            }
            finally
            {
                refreshLock.Release();
            }
        }

        void MarkChunkCompleted(int chunkIndex)
        {
            lock (metaLock)
            {
                if (!completedSet.Add(chunkIndex))
                    return;
                try
                {
                    SaveMetadataAtomic(metaPath, new DownloadMetadata
                    {
                        Url = originalUrl,
                        TotalBytes = totalBytes,
                        ChunkSize = ChunkSizeBytes,
                        ETag = probe.ETag,
                        LastModified = probe.LastModified,
                        CompletedChunks = completedSet.OrderBy(x => x).ToList(),
                    });
                }
                catch (Exception ex)
                {
                    // Checkpoint persistence is best-effort; do not abort an active download
                    // if antivirus briefly locks the metadata file.
                    LoggerHelper.Warning($"保存断点续传进度失败（不影响当前下载）：{ex.Message}");
                }
            }
        }

        ReportProgress(force: true);

        using (var failCts = new CancellationTokenSource())
        using (var fileHandle = File.OpenHandle(
            partPath,
            FileMode.OpenOrCreate,
            FileAccess.ReadWrite,
            FileShare.Read,
            FileOptions.Asynchronous | FileOptions.RandomAccess))
        {
            if (RandomAccess.GetLength(fileHandle) != totalBytes)
                RandomAccess.SetLength(fileHandle, totalBytes);

            var workers = new Task[concurrency];
            for (int w = 0; w < concurrency; w++)
            {
                workers[w] = Task.Run(async () =>
                {
                    var buffer = ArrayPool<byte>.Shared.Rent(ReadBufferSize);
                    try
                    {
                        while (!failCts.IsCancellationRequested && pendingQueue.TryDequeue(out int chunkIndex))
                        {
                            var chunkStart = chunkIndex * ChunkSizeBytes;
                            var expectedLen = ChunkLength(chunkIndex, totalBytes);
                            var chunkEnd = chunkStart + expectedLen - 1;
                            await DownloadSingleChunkAsync(
                                httpClient,
                                originalUrl,
                                fileHandle,
                                buffer,
                                chunkIndex,
                                chunkStart,
                                chunkEnd,
                                expectedLen,
                                totalBytes,
                                GetChunkUriAsync,
                                delta =>
                                {
                                    Interlocked.Add(ref totalBytesRead, delta);
                                    ReportProgress();
                                },
                                failCts.Token);
                            MarkChunkCompleted(chunkIndex);
                        }
                    }
                    catch
                    {
                        failCts.Cancel();
                        throw;
                    }
                    finally
                    {
                        ArrayPool<byte>.Shared.Return(buffer);
                    }
                });
            }

            await Task.WhenAll(workers);
        }

        var actualLength = new FileInfo(partPath).Length;
        if (actualLength != totalBytes)
            throw new IOException($"下载文件大小不完整（预期 {totalBytes}，实际 {actualLength}）");

        File.Move(partPath, targetFilePath, overwrite: true);
        TryDeleteFile(metaPath);

        var totalSeconds = Math.Max(0.001, (DateTime.UtcNow - startTime).TotalSeconds);
        var avgSpeed = (long)((totalBytes - alreadyCompletedBytes) / totalSeconds);
        UpdateUiProgress(progressBar, downloadSizeTextBlock, downloadSpeedTextBlock, 100.0, totalBytes, totalBytes, avgSpeed);
        OutputFinalDownloadProgress(totalBytes, totalBytes, (int)Math.Min(int.MaxValue, avgSpeed), totalSeconds);
    }

    private static async Task DownloadSingleChunkAsync(
        HttpClient httpClient,
        string originalUrl,
        Microsoft.Win32.SafeHandles.SafeFileHandle fileHandle,
        byte[] buffer,
        int chunkIndex,
        long chunkStart,
        long chunkEnd,
        long expectedLen,
        long totalBytes,
        Func<Uri?, bool, CancellationToken, Task<Uri>> getChunkUriAsync,
        Action<long> onBytesDelta,
        CancellationToken cancelToken)
    {
        Exception? lastError = null;
        bool forceRefreshNext = false;
        Uri? lastUri = null;

        for (int attempt = 1; attempt <= MaxChunkAttempts; attempt++)
        {
            cancelToken.ThrowIfCancellationRequested();
            long chunkWritten = 0;
            try
            {
                var targetUri = await getChunkUriAsync(lastUri, forceRefreshNext, cancelToken);
                lastUri = targetUri;
                forceRefreshNext = false;

                using var headerCts = CancellationTokenSource.CreateLinkedTokenSource(cancelToken);
                headerCts.CancelAfter(HeaderTimeout);

                using var request = BuildRequest(targetUri, originalUrl, chunkStart, chunkEnd);
                using var response = await httpClient.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, headerCts.Token);

                if (response.StatusCode is HttpStatusCode.Unauthorized
                    or HttpStatusCode.Forbidden
                    or HttpStatusCode.NotFound
                    or HttpStatusCode.Gone
                    or HttpStatusCode.RequestedRangeNotSatisfiable)
                {
                    forceRefreshNext = true;
                    throw new HttpRequestException($"分块 {chunkIndex} 返回状态码 {(int)response.StatusCode}，需要刷新下载链接", null, response.StatusCode);
                }

                response.EnsureSuccessStatusCode();
                var contentRange = response.Content.Headers.ContentRange;
                if (response.StatusCode != HttpStatusCode.PartialContent
                    || contentRange == null
                    || contentRange.From != chunkStart
                    || contentRange.To != chunkEnd
                    || (contentRange.Length.HasValue && contentRange.Length.Value != totalBytes))
                {
                    throw new IOException($"分块 {chunkIndex} 未返回有效的 206 Content-Range（状态={(int)response.StatusCode}，范围={contentRange}）");
                }

                await using var stream = await response.Content.ReadAsStreamAsync(headerCts.Token);
                while (chunkWritten < expectedLen)
                {
                    using var readCts = CancellationTokenSource.CreateLinkedTokenSource(cancelToken);
                    readCts.CancelAfter(ReadStallTimeout);

                    var toRead = (int)Math.Min(buffer.Length, expectedLen - chunkWritten);
                    var bytesRead = await stream.ReadAsync(buffer.AsMemory(0, toRead), readCts.Token);
                    if (bytesRead == 0)
                        break;

                    await RandomAccess.WriteAsync(fileHandle, buffer.AsMemory(0, bytesRead), chunkStart + chunkWritten, cancelToken);
                    chunkWritten += bytesRead;
                    onBytesDelta(bytesRead);
                }

                if (chunkWritten != expectedLen)
                    throw new IOException($"分块 {chunkIndex} 传输提前结束（已读 {chunkWritten}/{expectedLen}B）");

                return;
            }
            catch (Exception ex) when (attempt < MaxChunkAttempts && !cancelToken.IsCancellationRequested)
            {
                if (chunkWritten > 0)
                    onBytesDelta(-chunkWritten);
                lastError = ex;
                if (attempt >= 2)
                    forceRefreshNext = true;
                var delaySec = Math.Min(10, 1 << Math.Min(3, attempt - 1));
                LoggerHelper.Warning($"分块 {chunkIndex} 下载重试（第 {attempt}/{MaxChunkAttempts} 次）：{ex.Message}");
                await Task.Delay(TimeSpan.FromSeconds(delaySec), cancelToken);
            }
            catch
            {
                if (chunkWritten > 0)
                    onBytesDelta(-chunkWritten);
                throw;
            }
        }

        throw lastError ?? new IOException($"分块 {chunkIndex} 下载失败");
    }

    private static async Task DownloadSingleStreamAsync(
        HttpClient httpClient,
        string url,
        string targetFilePath,
        ProgressBar? progressBar,
        TextBlock? downloadSizeTextBlock,
        TextBlock? downloadSpeedTextBlock)
    {
        var partPath = targetFilePath + ".part";
        Directory.CreateDirectory(Path.GetDirectoryName(targetFilePath)!);

        using var headerCts = new CancellationTokenSource(HeaderTimeout);
        using var request = BuildRequest(new Uri(url), url);
        using var response = await httpClient.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, headerCts.Token);
        response.EnsureSuccessStatusCode();

        var startTime = DateTime.UtcNow;
        long totalBytesRead = 0;
        long bytesPerSecond = 0;
        long? totalBytes = response.Content.Headers.ContentLength;

        await using (var contentStream = await response.Content.ReadAsStreamAsync(headerCts.Token))
        await using (var fileStream = new FileStream(partPath, FileMode.Create, FileAccess.Write, FileShare.None, ReadBufferSize, useAsync: true))
        {
            var buffer = ArrayPool<byte>.Shared.Rent(ReadBufferSize);
            try
            {
                var uiThrottle = Stopwatch.StartNew();
                var lastSpeedUpdate = Stopwatch.StartNew();
                long lastSampleBytes = 0;

                while (true)
                {
                    using var readCts = new CancellationTokenSource(ReadStallTimeout);
                    var bytesRead = await contentStream.ReadAsync(buffer.AsMemory(0, buffer.Length), readCts.Token);
                    if (bytesRead == 0)
                        break;

                    await fileStream.WriteAsync(buffer.AsMemory(0, bytesRead));
                    totalBytesRead += bytesRead;

                    var elapsedSec = lastSpeedUpdate.Elapsed.TotalSeconds;
                    if (elapsedSec >= 1.0)
                    {
                        bytesPerSecond = (long)((totalBytesRead - lastSampleBytes) / elapsedSec);
                        lastSampleBytes = totalBytesRead;
                        lastSpeedUpdate.Restart();
                    }

                    if (uiThrottle.ElapsedMilliseconds >= 100)
                    {
                        var pct = totalBytes.HasValue && totalBytes.Value > 0
                            ? Math.Min((double)totalBytesRead / totalBytes.Value * 100.0, 100.0)
                            : Math.Min((DateTime.UtcNow - startTime).TotalSeconds / 30.0 * 100.0, 99.0);
                        UpdateUiProgress(progressBar, downloadSizeTextBlock, downloadSpeedTextBlock, pct, totalBytesRead, totalBytes ?? totalBytesRead, bytesPerSecond);
                        uiThrottle.Restart();
                    }
                }
            }
            finally
            {
                ArrayPool<byte>.Shared.Return(buffer);
            }
        }

        if (totalBytes.HasValue && totalBytesRead != totalBytes.Value)
            throw new IOException($"单流下载提前结束（已读 {totalBytesRead}/{totalBytes.Value}B）");

        File.Move(partPath, targetFilePath, overwrite: true);
        TryDeleteFile(targetFilePath + ".part.meta.json");
        var totalSeconds = Math.Max(0.001, (DateTime.UtcNow - startTime).TotalSeconds);
        UpdateUiProgress(progressBar, downloadSizeTextBlock, downloadSpeedTextBlock, 100.0, totalBytesRead, totalBytes ?? totalBytesRead, bytesPerSecond);
        OutputFinalDownloadProgress(totalBytesRead, totalBytes ?? totalBytesRead, (int)Math.Min(int.MaxValue, bytesPerSecond), totalSeconds);
    }

    private static HashSet<int> LoadOrInitializeResumeState(
        string partPath,
        string metaPath,
        string originalUrl,
        ProbeResult probe,
        int chunkCount)
    {
        try
        {
            if (File.Exists(partPath) && File.Exists(metaPath))
            {
                var meta = JsonConvert.DeserializeObject<DownloadMetadata>(File.ReadAllText(metaPath));
                var partInfo = new FileInfo(partPath);
                if (meta != null
                    && string.Equals(meta.Url, originalUrl, StringComparison.Ordinal)
                    && meta.TotalBytes == probe.TotalBytes
                    && meta.ChunkSize == ChunkSizeBytes
                    && partInfo.Length == probe.TotalBytes
                    && ValidatorsMatch(meta.ETag, meta.LastModified, probe.ETag, probe.LastModified))
                {
                    return new HashSet<int>((meta.CompletedChunks ?? new List<int>()).Where(i => i >= 0 && i < chunkCount));
                }
            }
        }
        catch (Exception ex)
        {
            LoggerHelper.Warning($"读取断点续传元数据失败，将重新下载：{ex.Message}");
        }

        TryDeleteFile(metaPath);
        TryDeleteFile(partPath);
        SaveMetadataAtomic(metaPath, new DownloadMetadata
        {
            Url = originalUrl,
            TotalBytes = probe.TotalBytes,
            ChunkSize = ChunkSizeBytes,
            ETag = probe.ETag,
            LastModified = probe.LastModified,
            CompletedChunks = new List<int>(),
        });
        return new HashSet<int>();
    }

    private static bool ValidatorsMatch(string? etagA, string? lmA, string? etagB, string? lmB)
    {
        if (!string.IsNullOrWhiteSpace(etagA) && !string.IsNullOrWhiteSpace(etagB))
            return string.Equals(etagA, etagB, StringComparison.Ordinal);
        if (!string.IsNullOrWhiteSpace(lmA) && !string.IsNullOrWhiteSpace(lmB))
            return string.Equals(lmA, lmB, StringComparison.Ordinal);
        return true;
    }

    private static long ChunkLength(int chunkIndex, long totalBytes)
    {
        var start = chunkIndex * ChunkSizeBytes;
        return Math.Min(ChunkSizeBytes, totalBytes - start);
    }

    private static void SaveMetadataAtomic(string metaPath, DownloadMetadata meta)
    {
        var tmp = metaPath + ".tmp";
        var serialized = JsonConvert.SerializeObject(meta);
        for (int attempt = 1; ; attempt++)
        {
            try
            {
                File.WriteAllText(tmp, serialized);
                File.Move(tmp, metaPath, overwrite: true);
                return;
            }
            catch (Exception ex) when (attempt < 4 && (ex is IOException or UnauthorizedAccessException))
            {
                Thread.Sleep(20 * attempt);
            }
        }
    }

    private static void TryDeleteFile(string path)
    {
        try
        {
            if (File.Exists(path))
                File.Delete(path);
        }
        catch { }
    }

    private static bool IsTransientError(Exception ex)
    {
        return ex is HttpRequestException or IOException or OperationCanceledException;
    }

    private static void UpdateUiProgress(
        ProgressBar? bar,
        TextBlock? sizeBlock,
        TextBlock? speedBlock,
        double percentage,
        long downloadedBytes,
        long totalBytes,
        long bytesPerSecond)
    {
        var sizeText = sizeBlock != null ? $"{MaaProcessor.FormatFileSize(downloadedBytes)}/{MaaProcessor.FormatFileSize(totalBytes)}" : null;
        var speedText = speedBlock != null ? MaaProcessor.FormatDownloadSpeed(bytesPerSecond) : null;
        DispatcherHelper.PostOnMainThread(() =>
        {
            if (bar != null)
                bar.Value = percentage;
            if (sizeBlock != null && sizeText != null)
                sizeBlock.Text = sizeText;
            if (speedBlock != null && speedText != null)
                speedBlock.Text = speedText;
        });
    }

    private static void OutputFinalDownloadProgress(long downloadedBytes, long totalBytes, int bytesPerSecond, double totalSeconds)
    {
        DispatcherHelper.PostOnMainThread(() =>
            Instances.InstanceTabBarViewModel.ActiveTab?.TaskQueueViewModel.OutputDownloadProgress(
                downloadedBytes,
                totalBytes,
                bytesPerSecond,
                totalSeconds));
    }
}
