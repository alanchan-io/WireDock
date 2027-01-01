using System.Net.Sockets;
using System.Text;

namespace WireDock_Ui;

/// <summary>
/// Receives BGRA32 frames from the native PyAV decoder over a token-protected
/// loopback TCP connection, and delivers them to the UI thread for display.
///
/// 帧缓冲复用 + 只保留最新一帧：
/// 以前每帧 new byte[len]（约 2.3 MB，直接进 LOH），60 fps 即每秒 138 MB 大对象垃圾，
/// GC 会把进程内存推到 ~1 GB 再停顿回收，期间 UI 线程卡住、点击没反应。
/// 现在读缓冲与交付缓冲各一份、循环使用；UI 未处理上一帧时直接丢中间帧（不排队）。
/// </summary>
public sealed class NativeFrameClient : IDisposable
{
    private readonly string _token;
    private readonly Action _onFrameAvailable;
    private readonly Action<string> _onStatus;
    private TcpClient? _client;
    private CancellationTokenSource? _cts;
    private Task? _loop;
    private bool _disposed;

    private readonly object _frameLock = new();
    private byte[]? _readBuf;
    private byte[]? _deliverBuf;
    private int _deliverW, _deliverH;
    private int _pending;
    private long _dropped;

    private static readonly byte[] Magic = "WD01"u8.ToArray();
    // >4s I I I I q : magic, w, h, length, seq, pts_us
    private const int HeaderSize = 4 + 4 * 4 + 8;

    public NativeFrameClient(string token, Action onFrameAvailable, Action<string> onStatus)
    {
        _token = token;
        _onFrameAvailable = onFrameAvailable;
        _onStatus = onStatus;
    }

    public long DroppedFrames => Interlocked.Read(ref _dropped);

    public void Start(string host, int port)
    {
        _cts = new CancellationTokenSource();
        _loop = Task.Run(() => LoopAsync(host, port, _cts.Token));
    }

    /// <summary>在 UI 线程调用：把最新一帧交给 consumer（直接使用内部复用缓冲，勿保存引用）。</summary>
    public bool DrainLatest(Action<byte[], int, int> consumer)
    {
        lock (_frameLock)
        {
            try
            {
                if (_deliverBuf is null || _deliverW <= 0) return false;
                consumer(_deliverBuf, _deliverW, _deliverH);
                return true;
            }
            finally
            {
                _pending = 0;
            }
        }
    }

    /// <summary>UI 调度失败（窗口关闭中）时复位标记，避免之后永远丢帧。</summary>
    public void AbortPending()
    {
        lock (_frameLock) { _pending = 0; }
    }

    private async Task LoopAsync(string host, int port, CancellationToken ct)
    {
        while (!ct.IsCancellationRequested)
        {
            try
            {
                using var tcp = new TcpClient();
                await tcp.ConnectAsync(host, port, ct);
                tcp.NoDelay = true;
                _client = tcp;
                using var stream = tcp.GetStream();
                var tokenBytes = Encoding.ASCII.GetBytes(_token.PadRight(32, '\0'));
                await stream.WriteAsync(tokenBytes, ct);
                _onStatus("已連線");
                await ReadFramesAsync(stream, ct);
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested)
            {
                break;
            }
            catch (Exception ex)
            {
                _onStatus("解碼器中斷：" + ex.Message);
            }
            finally
            {
                _client = null;
            }
            try { await Task.Delay(600, ct); } catch (OperationCanceledException) { break; }
        }
    }

    private async Task ReadFramesAsync(NetworkStream stream, CancellationToken ct)
    {
        var header = new byte[HeaderSize];
        while (!ct.IsCancellationRequested)
        {
            await ReadExactAsync(stream, header, ct);
            if (header[0] != Magic[0] || header[1] != Magic[1] ||
                header[2] != Magic[2] || header[3] != Magic[3])
                throw new InvalidDataException("frame magic mismatch");

            int w = ReadBE32(header, 4);
            int h = ReadBE32(header, 8);
            int len = ReadBE32(header, 12);
            if (w <= 0 || h <= 0 || len <= 0 || len > 16_000_000)
                throw new InvalidDataException($"bad frame geometry {w}x{h} len={len}");

            if (_readBuf is null || _readBuf.Length != len)
            {
                // 只在尺寸变化时分配；之后一直复用
                lock (_frameLock)
                {
                    _readBuf = new byte[len];
                    _deliverBuf = new byte[len];
                    _deliverW = 0;
                    _deliverH = 0;
                }
            }
            var readBuf = _readBuf!;
            await ReadExactAsync(stream, readBuf, ct);

            bool notify;
            lock (_frameLock)
            {
                (_readBuf, _deliverBuf) = (_deliverBuf, _readBuf);
                _deliverW = w; _deliverH = h;
                if (_pending == 1)
                {
                    // UI 还没处理上一帧：这帧只更新交付缓冲，不再排一次回调
                    _dropped++;
                    notify = false;
                }
                else
                {
                    _pending = 1;
                    notify = true;
                }
            }
            if (notify) _onFrameAvailable();
        }
    }

    private static async Task ReadExactAsync(NetworkStream stream, byte[] buffer, CancellationToken ct)
    {
        int offset = 0;
        while (offset < buffer.Length)
        {
            int n = await stream.ReadAsync(buffer.AsMemory(offset), ct);
            if (n <= 0) throw new EndOfStreamException();
            offset += n;
        }
    }

    private static int ReadBE32(byte[] b, int o) =>
        (b[o] << 24) | (b[o + 1] << 16) | (b[o + 2] << 8) | b[o + 3];

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _cts?.Cancel();
        try { _client?.Close(); } catch { }
        try { _cts?.Dispose(); } catch { }
    }
}
