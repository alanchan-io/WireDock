using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text;

namespace WireDock_Ui;

/// <summary>
/// Starts and owns the pymobiledevice3 screen-stream backend (development form:
/// the packaged Python engine will replace this launcher later).
/// </summary>
public sealed class MirrorBackend : IDisposable
{
    private readonly StringBuilder _tail = new();
    private readonly object _tailLock = new();
    private Process? _process;
    private Process? _decoder;
    private bool _disposed;
    private static readonly string Token = "wiredock-local";

    public string BaseUrl { get; private set; } = string.Empty;
    public int ServeWebPort { get; private set; }
    public int FramePort { get; private set; }
    public int AudioPort { get; private set; }
    public string FrameToken => Token;
    public string LogPath { get; }

    /// <summary>
    /// 把 serve-web 端口写到 %TEMP%/WireDock/serve-web.json，供 WireDock MCP server 发现。
    /// 只写本机临时目录，不监听任何端口。
    /// </summary>
    private static void WritePortHint(int port)
    {
        try
        {
            var dir = Path.Combine(Path.GetTempPath(), "WireDock");
            Directory.CreateDirectory(dir);
            File.WriteAllText(Path.Combine(dir, "serve-web.json"),
                $"{{\"serveWebPort\":{port},\"token\":\"{Token}\",\"updatedAt\":\"{DateTime.Now:O}\"}}");
        }
        catch { /* hint 是尽力而为，失败不影响主流程 */ }
    }

    private static void ClearPortHint()
    {
        try { File.Delete(Path.Combine(Path.GetTempPath(), "WireDock", "serve-web.json")); }
        catch { }
    }

    public MirrorBackend()
    {
        var dir = Path.Combine(Path.GetTempPath(), "WireDock");
        Directory.CreateDirectory(dir);
        LogPath = Path.Combine(dir, "mirror-engine.log");
    }

    public async Task<string> StartAsync(CancellationToken ct = default)
    {
        AppendLog("backend StartAsync begin");
        // Kill BOTH old serve-web and old native_decoder. Previously only
        // StopProcess() ran here, so every reload leaked a native_decoder
        // process that kept reconnecting to a dead serve-web port and burned
        // CPU -> frame rate dropped from ~60 to ~40 and input felt laggy.
        StopProcess();
        StopDecoder();
        lock (_tailLock) _tail.Clear();
        try { File.WriteAllText(LogPath, string.Empty); } catch { /* logging is best effort */ }
        AppendLog("backend log cleared");

        var repoRoot = FindRepoRoot()
            ?? throw new InvalidOperationException("找不到專案根目錄（需要 .venv 開發環境）。");
        var python = Path.Combine(repoRoot, ".venv", "Scripts", "python.exe");
        if (!File.Exists(python))
            throw new InvalidOperationException("找不到開發用 Python：" + python);

        Exception? lastError = null;
        for (var attempt = 0; attempt < 2; attempt++)
        {
            var port = GetFreeTcpPort();
            _process = StartProcess(
                python, repoRoot,
                ["-m", "pymobiledevice3", "developer", "core-device", "display", "serve-web",
                 "--bind", "127.0.0.1", "--http-port", port.ToString(),
                 // Native PyAV decode recovers cleanly without forced keyframes;
                 // --motion-idr otherwise stalls the ~6 Mbps encoder under sustained
                 // motion -> phone screen lag + frozen mirror + choppy audio.
                 "--no-motion-idr"]);
            BaseUrl = $"http://127.0.0.1:{port}/";

            using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(2) };
            var deadline = DateTime.UtcNow + TimeSpan.FromSeconds(30);
            var ready = false;
            while (DateTime.UtcNow < deadline && !ct.IsCancellationRequested)
            {
                var proc = _process;
                if (proc is null || proc.HasExited)
                {
                    lastError = new InvalidOperationException("鏡像服務啟動失敗：" + Tail(700));
                    break;
                }
                try
                {
                    using var resp = await http.GetAsync(BaseUrl, ct).ConfigureAwait(false);
                    if (resp.IsSuccessStatusCode)
                    {
                        ready = true;
                        break;
                    }
                }
                catch (OperationCanceledException) when (ct.IsCancellationRequested)
                {
                    throw;
                }
                catch
                {
                    // service not ready yet
                }
                await Task.Delay(250, ct).ConfigureAwait(false);
            }

            if (ready)
            {
                ServeWebPort = port;
                WritePortHint(port);
                StartNativeDecoder(python, repoRoot, port);
                return BaseUrl;
            }
            if (ct.IsCancellationRequested) ct.ThrowIfCancellationRequested();

            lastError ??= new TimeoutException("等待鏡像服務啟動超時：" + Tail(700));
            StopProcess();

            if (attempt == 0)
            {
                AppendLog("serve-web unavailable, mounting developer image and retrying");
                await RunOnceAsync(
                    python, repoRoot, ct,
                    ["-m", "pymobiledevice3", "mounter", "auto-mount"],
                    TimeSpan.FromSeconds(90)).ConfigureAwait(false);
            }
        }

        throw lastError ?? new InvalidOperationException("鏡像服務啟動失敗");
    }

    private void StartNativeDecoder(string python, string repoRoot, int serveWebPort)
    {
        var decoderScript = Path.Combine(repoRoot, "src", "WireDock.Engine", "native_decoder.py");
        if (!File.Exists(decoderScript))
        {
            AppendLog("native decoder script missing: " + decoderScript);
            return;
        }
        FramePort = GetFreeTcpPort();
        AudioPort = GetFreeTcpPort();
        _decoder = StartProcess(python, repoRoot,
            ["-u", decoderScript,
             "--serve-web-port", serveWebPort.ToString(),
             "--frame-port", FramePort.ToString(),
             "--audio-port", AudioPort.ToString(),
             "--token", Token]);
        AppendLog($"native decoder started frame=127.0.0.1:{FramePort} audio=127.0.0.1:{AudioPort} (serve-web {serveWebPort})");
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        StopProcess();
        StopDecoder();
    }

    private void StopDecoder() => KillTree(ref _decoder);

    private void StopProcess() { ClearPortHint(); KillTree(ref _process); }

    /// <summary>
    /// Kill the process AND its descendants. .venv\Scripts\python.exe is a
    /// launcher that spawns a real Python312\python.exe child; on Windows
    /// Kill(entireProcessTree) can miss that grandchild, leaving orphaned
    /// serve-web sessions competing for the device's single screen stream.
    /// Explicitly walk children by parent PID before killing the root.
    /// </summary>
    private static void KillTree(ref Process? slot)
    {
        var process = Interlocked.Exchange(ref slot, null);
        if (process is null) return;
        try
        {
            int pid;
            try { pid = process.Id; } catch { pid = -1; }
            if (pid > 0)
            {
                // /T kills the whole tree, including the real Python312 child
                // spawned by the .venv launcher.
                using var tk = Process.Start(new ProcessStartInfo("taskkill", $"/PID {pid} /T /F")
                {
                    CreateNoWindow = true,
                    UseShellExecute = false,
                });
                tk?.WaitForExit(2000);
            }
            if (!process.HasExited)
            {
                process.Kill(entireProcessTree: true);
                process.WaitForExit(1500);
            }
        }
        catch { }
        finally { process.Dispose(); }
    }

    private async Task RunOnceAsync(
        string python, string repoRoot, CancellationToken ct, string[] args, TimeSpan timeout)
    {
        using var proc = StartProcess(python, repoRoot, args);
        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeoutCts.CancelAfter(timeout);
        try
        {
            await proc.WaitForExitAsync(timeoutCts.Token).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            AppendLog("auto-mount timeout");
            try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
        }
        catch (OperationCanceledException)
        {
            try { if (!proc.HasExited) proc.Kill(entireProcessTree: true); } catch { }
            throw;
        }
    }

    private Process StartProcess(string exe, string workingDirectory, string[] args)
    {
        var psi = new ProcessStartInfo(exe)
        {
            WorkingDirectory = workingDirectory,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        foreach (var arg in args) psi.ArgumentList.Add(arg);

        var process = new Process { StartInfo = psi, EnableRaisingEvents = true };
        process.OutputDataReceived += (_, e) => { if (e.Data is not null) AppendLog(e.Data); };
        process.ErrorDataReceived += (_, e) => { if (e.Data is not null) AppendLog(e.Data); };
        process.Start();
        process.BeginOutputReadLine();
        process.BeginErrorReadLine();
        return process;
    }

    private void AppendLog(string line)
    {
        lock (_tailLock)
        {
            _tail.AppendLine(line);
            if (_tail.Length > 16000) _tail.Remove(0, _tail.Length - 12000);
        }
        try { File.AppendAllText(LogPath, line + Environment.NewLine); } catch { }
    }

    private string Tail(int maxChars)
    {
        lock (_tailLock)
        {
            var text = _tail.ToString().Trim();
            return text.Length <= maxChars ? text : text[^maxChars..];
        }
    }

    private static string? FindRepoRoot()
    {
        var env = Environment.GetEnvironmentVariable("WIREDOCK_ROOT");
        if (!string.IsNullOrWhiteSpace(env) && File.Exists(Path.Combine(env, ".venv", "Scripts", "python.exe")))
            return env;

        foreach (var start in new[] { AppContext.BaseDirectory, Environment.CurrentDirectory })
        {
            var dir = new DirectoryInfo(start);
            while (dir is not null)
            {
                if (File.Exists(Path.Combine(dir.FullName, ".venv", "Scripts", "python.exe")))
                    return dir.FullName;
                dir = dir.Parent;
            }
        }
        return null;
    }

    private static int GetFreeTcpPort()
    {
        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        try { return ((IPEndPoint)listener.LocalEndpoint).Port; }
        finally { listener.Stop(); }
    }
}
