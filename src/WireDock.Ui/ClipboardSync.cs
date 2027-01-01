using System.Net.Http;
using System.Text;
using System.Text.Json;
using Windows.ApplicationModel.DataTransfer;

namespace WireDock_Ui;

/// <summary>
/// Bidirectional text clipboard sync between Windows and the iPhone, built on
/// the ready-made pymobiledevice3 serve-web endpoints:
///   - POST /clipboard  {"text": "..."}  -> write device pasteboard
///   - GET  /clipboard/events?since=N    -> long-poll device copies
/// A short content hash prevents echo loops (writing a value we just received).
/// </summary>
public sealed class ClipboardSync : IDisposable
{
    private readonly Func<int> _port;
    private readonly Microsoft.UI.Dispatching.DispatcherQueue _dispatcher;
    private readonly HttpClient _http = new();
    private CancellationTokenSource? _cts;
    private Task? _toPhoneTask;
    private Task? _fromPhoneTask;
    private string? _lastWinText;
    private string? _lastPhoneText;
    private bool _disposed;

    public ClipboardSync(Func<int> port, Microsoft.UI.Dispatching.DispatcherQueue dispatcher)
    {
        _port = port;
        _dispatcher = dispatcher;
    }

    public void Start()
    {
        _cts = new CancellationTokenSource();
        _toPhoneTask = Task.Run(() => WindowsToPhoneAsync(_cts.Token));
        _fromPhoneTask = Task.Run(() => PhoneToWindowsAsync(_cts.Token));
    }

    private static string? ShortHash(string? s) => s is null ? null : Convert.ToHexString(
        System.Security.Cryptography.SHA256.HashData(Encoding.UTF8.GetBytes(s)))[..16];

    private async Task<string?> ReadWindowsClipboardAsync()
    {
        // Clipboard.GetContent must run on the UI thread.
        var tcs = new TaskCompletionSource<string?>();
        _dispatcher.TryEnqueue(async () =>
        {
            try
            {
                var content = Clipboard.GetContent();
                if (content.Contains(StandardDataFormats.Text))
                    tcs.TrySetResult(await content.GetTextAsync());
                else
                    tcs.TrySetResult(null);
            }
            catch { tcs.TrySetResult(null); }
        });
        return await tcs.Task;
    }

    private async Task SetWindowsClipboardAsync(string text)
    {
        var tcs = new TaskCompletionSource<bool>();
        _dispatcher.TryEnqueue(() =>
        {
            try
            {
                var dp = new DataPackage();
                dp.SetText(text);
                Clipboard.SetContent(dp);
                tcs.TrySetResult(true);
            }
            catch { tcs.TrySetResult(false); }
        });
        await tcs.Task;
    }

    private async Task WindowsToPhoneAsync(CancellationToken ct)
    {
        // Baseline: don't push whatever happens to be on the PC at startup.
        _lastWinText = await ReadWindowsClipboardAsync();
        while (!ct.IsCancellationRequested)
        {
            try
            {
                await Task.Delay(400, ct);
                var port = _port();
                if (port == 0) continue;
                var text = await ReadWindowsClipboardAsync();
                if (text is null) continue;
                var h = ShortHash(text);
                if (h == _lastWinText) continue;
                _lastWinText = h;

                // Echo guard: skip if the phone already holds this exact text.
                try
                {
                    using var g = await _http.GetAsync($"http://127.0.0.1:{port}/clipboard", ct);
                    if (g.IsSuccessStatusCode)
                    {
                        using var doc = JsonDocument.Parse(await g.Content.ReadAsStringAsync(ct));
                        var phoneText = doc.RootElement.TryGetProperty("text", out var t) && t.ValueKind == JsonValueKind.String
                            ? t.GetString() : null;
                        if (phoneText == text)
                        {
                            _lastPhoneText = h;
                            continue;
                        }
                    }
                }
                catch { }

                var json = JsonSerializer.Serialize(new { text });
                using var resp = await _http.PostAsync($"http://127.0.0.1:{port}/clipboard",
                    new StringContent(json, Encoding.UTF8, "application/json"), ct);
                if (resp.IsSuccessStatusCode)
                    _lastPhoneText = h;
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested) { break; }
            catch { }
        }
    }

    private async Task PhoneToWindowsAsync(CancellationToken ct)
    {
        int? since = null;
        while (!ct.IsCancellationRequested)
        {
            try
            {
                var port = _port();
                if (port == 0) { await Task.Delay(400, ct); continue; }
                var url = since is null
                    ? $"http://127.0.0.1:{port}/clipboard/events"
                    : $"http://127.0.0.1:{port}/clipboard/events?since={since}";
                using var resp = await _http.GetAsync(url, ct);
                if (!resp.IsSuccessStatusCode) { await Task.Delay(600, ct); continue; }
                using var doc = JsonDocument.Parse(await resp.Content.ReadAsStringAsync(ct));
                var root = doc.RootElement;
                if (root.TryGetProperty("seq", out var seqEl)) since = seqEl.GetInt32();
                string? text = root.TryGetProperty("text", out var t) && t.ValueKind == JsonValueKind.String
                    ? t.GetString() : null;
                if (text is null) continue;
                var h = ShortHash(text);
                if (h == _lastPhoneText) continue;
                _lastPhoneText = h;
                await SetWindowsClipboardAsync(text);
                _lastWinText = h;
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested) { break; }
            catch { await Task.Delay(600, ct); }
        }
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _cts?.Cancel();
        try { _cts?.Dispose(); } catch { }
        _http.Dispose();
    }
}
