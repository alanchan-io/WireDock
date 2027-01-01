using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media.Imaging;
using System.Net.Http;
using System.Runtime.InteropServices.WindowsRuntime;
using System.Text;

namespace WireDock_Ui;

public sealed partial class MainPage : Page
{
    private readonly MirrorBackend _backend = new();
    private ClipboardSync? _clipboardSync;
    private bool _started;
    private bool _soundOn = true;
    private NativeFrameClient? _frameClient;
    private WriteableBitmap? _bitmap;
    private int _frameW, _frameH;
    private int _pointerId = -1;
    private double _lastNx = 0.5, _lastNy = 0.5;
    private readonly HttpClient _touchHttp = new();
    private readonly SemaphoreSlim _touchGate = new(1, 1);
    private bool _scrollActive;
    private double _scrollX = 0.5, _scrollY = 0.5, _scrollPendingDy;
    private DateTime _scrollLastWheelAt = DateTime.MinValue;
    private bool _scrollInvert;
    private DispatcherTimer? _scrollTimer;

    // HID keyboard usages (page 0x07), matching pymobiledevice3 hid_service.py.
    // /key accepts the full set of currently-held HID usages; [] releases all.
    private const int KeyLeftShift = 0xE1;
    private const int KeyLeftGui = 0xE3;   // Command on iOS
    private const int KeyV = 0x19;
    private const int KeyEnter = 0x28, KeyEsc = 0x29, KeyBackspace = 0x2A, KeyTab = 0x2B;
    private const int KeyDelete = 0x4C; // HID Keyboard Delete Forward
    private const int KeyArrowLeft = 0x50, KeyArrowRight = 0x4F, KeyArrowUp = 0x52, KeyArrowDown = 0x51;
    private static readonly Dictionary<char, int> AsciiToHid = BuildAsciiToHid();

    private static Dictionary<char, int> BuildAsciiToHid()
    {
        var map = new Dictionary<char, int>();
        const string lower = "abcdefghijklmnopqrstuvwxyz";
        for (int i = 0; i < lower.Length; i++)
        {
            map[lower[i]] = 0x04 + i;         // a..z = 0x04..0x1D
            map[char.ToUpperInvariant(lower[i])] = 0x04 + i; // shift handled separately
        }
        const string digits = "1234567890";
        for (int i = 0; i < digits.Length; i++) map[digits[i]] = 0x1E + i; // 1..0 = 0x1E..0x27
        map[' '] = 0x2C; map['\t'] = 0x2B; map['\n'] = 0x28;
        map['-'] = 0x2D; map['='] = 0x2E; map['['] = 0x2F; map[']'] = 0x30;
        map['\\'] = 0x31; map[';'] = 0x33; map['\''] = 0x34; map['`'] = 0x35;
        map[','] = 0x36; map['.'] = 0x37; map['/'] = 0x38;
        return map;
    }
    // Characters that require Left-Shift on a US layout.
    private static readonly HashSet<char> ShiftedAscii = new("!@#$%^&*()_+{}|:\"<>?~ABCDEFGHIJKLMNOPQRSTUVWXYZ");

    private static readonly string FlowLogPath =
        Path.Combine(Path.GetTempPath(), "WireDock", "ui-flow.log");

    public MainPage()
    {
        InitializeComponent();
        Loaded += MainPage_Loaded;
        ImeBox.KeyDown += ImeBox_KeyDown;
        Unloaded += MainPage_Unloaded;
        _scrollTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(16) };
        _scrollTimer.Tick += ScrollTimer_Tick;
        _scrollTimer.Start();
    }

    private static void LogFlow(string message)
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(FlowLogPath)!);
            File.AppendAllText(FlowLogPath, $"[{DateTime.Now:HH:mm:ss.fff}] {message}{Environment.NewLine}");
        }
        catch { }
    }

    private async void MainPage_Loaded(object sender, RoutedEventArgs e)
    {
        if (_started) return;
        _started = true;
        await StartMirrorAsync();
    }

    private void MainPage_Unloaded(object sender, RoutedEventArgs e) => Shutdown();

    public void Shutdown()
    {
        _scrollTimer?.Stop();
        _clipboardSync?.Dispose();
        _clipboardSync = null;
        _frameClient?.Dispose();
        _backend.Dispose();
    }

    private async Task StartMirrorAsync()
    {
        try
        {
            LogFlow("StartMirrorAsync begin");
            SetBusy(true, "正在連接 iPhone…", "掛載開發映像並啟動原生解碼，第一次可能需要幾秒。");
            StatusText.Text = "連線中…";

            await Task.Delay(350);
            LogFlow("delay survived");
            var url = await _backend.StartAsync();
            LogFlow("backend started: " + url + " framePort=" + _backend.FramePort);

            // Native PyAV/FFmpeg decode stage
            _frameClient = new NativeFrameClient(_backend.FrameToken, OnFrameAvailable,
                status => DispatcherQueue.TryEnqueue(() =>
                {
                    if (LoadingPanel.Visibility == Visibility.Collapsed)
                        StatusText.Text = status;
                }));
            _frameClient.Start("127.0.0.1", _backend.FramePort);

            _clipboardSync?.Dispose();
            _clipboardSync = new ClipboardSync(() => _backend.ServeWebPort, DispatcherQueue);
            _clipboardSync.Start();
            LogFlow("clipboard sync started");
        }
        catch (Exception ex)
        {
            LogFlow("StartMirrorAsync exception: " + ex);
            SetBusy(true, "無法連接 iPhone", ex.Message);
            StatusText.Text = "連線失敗";
            ReloadButton.IsEnabled = true;
        }
    }

    // 解码线程每来一帧只通知一次；UI 线程落后时中间帧会被丢弃（只显示最新），
    // 不再把每帧 2.3 MB 的闭包排进 DispatcherQueue。
    private void OnFrameAvailable()
    {
        if (!DispatcherQueue.TryEnqueue(() =>
        {
            var fc = _frameClient;
            if (fc is null) return;
            if (!fc.DrainLatest(ApplyFrame)) fc.AbortPending();
        }))
        {
            _frameClient?.AbortPending();
        }
    }

    private void ApplyFrame(byte[] bgra, int w, int h)
    {
        if (_bitmap is null || _frameW != w || _frameH != h)
        {
            _frameW = w; _frameH = h;
            _bitmap = new WriteableBitmap(w, h);
            NativeImage.Source = _bitmap;
        }
        try
        {
            var buffer = _bitmap.PixelBuffer;
            bgra.AsBuffer().CopyTo(buffer);
            _bitmap.Invalidate();
        }
        catch (Exception ex) { LogFlow("frame copy err: " + ex.Message); }

        if (LoadingPanel.Visibility == Visibility.Visible)
        {
            LoadingPanel.Visibility = Visibility.Collapsed;
            StatusText.Text = "已連線";
            ReloadButton.IsEnabled = true;
            LogFlow("native frame first shown");
        }
    }

    // ---- Coordinate mapping: stage -> normalized display -> HID 65535 ----
    private (double nx, double ny)? ToNormalized(double px, double py)
    {
        if (_frameW <= 0 || _frameH <= 0) return null;
        var sw = NativeStage.ActualWidth;
        var sh = NativeStage.ActualHeight;
        if (sw <= 0 || sh <= 0) return null;
        double scale = Math.Min(sw / _frameW, sh / _frameH);
        double dw = _frameW * scale, dh = _frameH * scale;
        double left = (sw - dw) / 2, top = (sh - dh) / 2;
        double nx = (px - left) / dw;
        double ny = (py - top) / dh;
        if (nx < 0 || nx > 1 || ny < 0 || ny > 1) return null;
        return (nx, ny);
    }

    private Task PostTouch(string type, double nx, double ny)
    {
        var x = (int)Math.Round(Math.Clamp(nx, 0, 1) * 65535);
        var y = (int)Math.Round(Math.Clamp(ny, 0, 1) * 65535);
        var json = $"{{\"type\":\"{type}\",\"x\":{x},\"y\":{y}}}";
        return SendTouchAsync(json);
    }

    private async Task SendTouchAsync(string json)
    {
        await _touchGate.WaitAsync();
        try
        {
            LogFlow("touch " + json);
            await _touchHttp.PostAsync($"http://127.0.0.1:{_backend.ServeWebPort}/touch",
                new StringContent(json, Encoding.UTF8, "application/json"));
        }
        catch { }
        finally { _touchGate.Release(); }
    }

    private void Stage_PointerPressed(object sender, PointerRoutedEventArgs e)
    {
        // Focus the IME proxy only when the user clicks the mirror stage (so
        // keyboard input goes to the phone). Toolbar buttons keep their own
        // focus and are never interrupted by a re-focus loop.
        _ = ImeBox.Focus(FocusState.Programmatic);
        LogFlow($"stage click focus ime=True focusState={ImeBox.FocusState}");
        if (_scrollActive)
        {
            PostTouch("release", _scrollX, _scrollY);
            _scrollActive = false;
            _scrollPendingDy = 0;
        }
        var pt = e.GetCurrentPoint(NativeStage);
        var n = ToNormalized(pt.Position.X, pt.Position.Y);
        if (n is null) return;
        _pointerId = (int)e.Pointer.PointerId;
        _lastNx = n.Value.nx; _lastNy = n.Value.ny;
        PostTouch("contact", _lastNx, _lastNy);
    }

    private DateTime _lastMovePost = DateTime.MinValue;

    private void Stage_PointerMoved(object sender, PointerRoutedEventArgs e)
    {
        if ((int)e.Pointer.PointerId != _pointerId) return;
        var pt = e.GetCurrentPoint(NativeStage);
        var n = ToNormalized(pt.Position.X, pt.Position.Y);
        if (n is null) return;
        _lastNx = n.Value.nx; _lastNy = n.Value.ny;
        // Throttle contact flood to ~60 Hz: WinUI can fire PointerMoved far
        // faster than the phone's HID touchscreen consumer, and piling up
        // dozens of HTTP POSTs per swipe makes BOTH sides feel laggy.
        var now = DateTime.Now;
        if ((now - _lastMovePost).TotalMilliseconds < 16) return;
        _lastMovePost = now;
        PostTouch("contact", _lastNx, _lastNy);
    }

    private void Stage_PointerReleased(object sender, PointerRoutedEventArgs e)
    {
        if ((int)e.Pointer.PointerId != _pointerId) return;
        _pointerId = -1;
        PostTouch("release", _lastNx, _lastNy);
    }

    // Continuous single-finger scroll.
    // The previous version teleported the finger back to y=0.5 every time it
    // hit an edge (release + jump + contact). Under a real touchpad the OS
    // floods dozens of wheel deltas per swipe, so the finger "slid to the edge
    // and snapped back" ~8x/second — iOS saw repeated lift/relocate/touch,
    // which stalls the phone's encoder and makes BOTH phone and PC feel very
    // laggy. Now the finger moves smoothly and simply clamps at the edge with
    // NO lift and NO teleport; it lifts only once the wheel has gone idle.
    //   - ignore sub-threshold noise (|delta| < 4)
    //   - one contact down at gesture start, continuous contact updates
    //   - clamp _scrollY to [0.12, 0.88], no re-centering
    //   - lift after ~140 ms of wheel idle
    private void Stage_PointerWheelChanged(object sender, PointerRoutedEventArgs e)
    {
        int delta = e.GetCurrentPoint(NativeStage).Properties.MouseWheelDelta;
        if (Math.Abs(delta) < 4) return;
        var now = DateTime.Now;
        LogFlow($"wheel delta={delta} invert={_scrollInvert} pending={_scrollPendingDy:F3}");

        if (!_scrollActive)
        {
            _scrollActive = true;
            _scrollX = 0.5;
            _scrollY = 0.5;
            _scrollPendingDy = 0;
            PostTouch("contact", _scrollX, _scrollY);
        }
        // Moderate gain: a full ~1000-delta touchpad flick moves ~0.45 screen
        // height, fast enough for momentum without slamming into the edge and
        // flooding the HID queue.
        double unit = delta / 120.0 * 0.022 * (_scrollInvert ? -1 : 1);
        _scrollPendingDy = Math.Clamp(_scrollPendingDy + unit, -0.30, 0.30);
        _scrollLastWheelAt = now;
    }

    private void ScrollTimer_Tick(object? sender, object e)
    {
        if (!_scrollActive) return;
        var now = DateTime.Now;

        if (Math.Abs(_scrollPendingDy) > 0.001)
        {
            double step = Math.Clamp(_scrollPendingDy, -0.045, 0.045);
            _scrollPendingDy -= step;
            double next = Math.Clamp(_scrollY + step, 0.12, 0.88);
            if (Math.Abs(next - _scrollY) > 0.0005)
            {
                _scrollY = next;
                PostTouch("contact", _scrollX, _scrollY);
            }
            _scrollLastWheelAt = now;
        }
        else if ((now - _scrollLastWheelAt).TotalMilliseconds > 140)
        {
            PostTouch("release", _scrollX, _scrollY);
            _scrollActive = false;
        }
    }

    private void ScrollInvertButton_Click(object sender, RoutedEventArgs e)
    {
        LogFlow("ScrollInvertButton_Click enter");
        _scrollInvert = !_scrollInvert;
        ScrollInvertButton.Content = _scrollInvert ? "捲動方向：反向" : "捲動方向：正常";
        LogFlow("scroll invert -> " + _scrollInvert);
    }

    // ---- Keyboard input (Windows IME committed text -> iPhone) ----
    // Three-layer order agreed with the user:
    //   1. Windows native direct (HID /key) for printable ASCII.
    //   2. (iPhone IME assist — reserved, not implemented.)
    //   3. Clipboard paste (POST /clipboard + Cmd+V) for CJK / non-ASCII.
    // CharacterReceived fires ONLY for text already committed by the Windows
    // IME, so uncommitted pinyin / romaji pre-edit strings are never sent.
    private readonly System.Text.StringBuilder _cjkBuffer = new();
    private DispatcherTimer? _cjkTimer;

    private async Task PostKeyAsync(params int[] usages)
    {
        var items = string.Join(",", usages);
        var json = $"{{\"usages\":[{items}]}}";
        LogFlow("key " + json);
        try
        {
            await _touchHttp.PostAsync($"http://127.0.0.1:{_backend.ServeWebPort}/key",
                new StringContent(json, Encoding.UTF8, "application/json"));
        }
        catch { }
    }

    private async Task SendAsciiCharAsync(char ch)
    {
        if (!AsciiToHid.TryGetValue(ch, out int usage)) return;
        if (ShiftedAscii.Contains(ch))
            await PostKeyAsync(KeyLeftShift, usage);
        else
            await PostKeyAsync(usage);
        await PostKeyAsync(); // release all
    }

    private void ImeBox_KeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == Windows.System.VirtualKey.Escape) { _ = SendControlKeyAsync(KeyEsc); e.Handled = true; }
        else if (e.Key == Windows.System.VirtualKey.Back) { _ = SendControlKeyAsync(KeyBackspace); e.Handled = true; }
        else if (e.Key == Windows.System.VirtualKey.Delete) { _ = SendDeleteKeyAsync(); e.Handled = true; }
        else if (e.Key == Windows.System.VirtualKey.Left) { _ = SendControlKeyAsync(KeyArrowLeft); e.Handled = true; }
        else if (e.Key == Windows.System.VirtualKey.Right) { _ = SendControlKeyAsync(KeyArrowRight); e.Handled = true; }
        else if (e.Key == Windows.System.VirtualKey.Up) { _ = SendControlKeyAsync(KeyArrowUp); e.Handled = true; }
        else if (e.Key == Windows.System.VirtualKey.Down) { _ = SendControlKeyAsync(KeyArrowDown); e.Handled = true; }
        else if (e.Key == Windows.System.VirtualKey.Tab) { _ = SendControlKeyAsync(KeyTab); e.Handled = true; }
    }

    private void ImeBox_GotFocus(object sender, RoutedEventArgs e) { }
    private void ImeBox_LostFocus(object sender, RoutedEventArgs e)
    {
        // Do NOT re-acquire focus here. The previous version re-focused ImeBox
        // on the next dispatcher turn, which meant every click on a toolbar
        // button (Sound / Reload / Home ...) lost focus to the button and the
        // program immediately stole it back, sometimes before the button
        // completed PointerPressed->PointerReleased, so the click never fired.
        // The mirror only needs keyboard focus after the user clicks the stage,
        // which Stage_PointerPressed already sets.
    }

    private void ImeBox_CharacterReceived(UIElement sender, CharacterReceivedRoutedEventArgs e)
    {
        char ch = e.Character;
        LogFlow($"char U+{(int)ch:X4}");
        // Keep the proxy small without clearing synchronously inside the IME
        // event (that can break an in-flight composition). Clearing on the next
        // dispatcher turn is safe and prevents unbounded text accumulation.
        if (ImeBox.Text.Length > 64)
            DispatcherQueue.TryEnqueue(() => ImeBox.Text = string.Empty);
        switch (ch)
        {
            // Control characters must never be appended to the CJK paste
            // buffer: U+0008 used to be "pasted" as a literal character after
            // the HID Backspace, which made every delete appear to type one
            // extra character on the phone.
            case '\r':
            case '\n':
                e.Handled = true;
                FlushCjkNow();
                _ = SendControlKeyAsync(KeyEnter);
                return;
            case '\t':
                e.Handled = true;
                FlushCjkNow();
                _ = SendControlKeyAsync(KeyTab);
                return;
            case '\b':
                // Backspace is handled by KeyDown (SendControlKeyAsync). Ignore
                // the synthetic CharacterReceived so it is not sent twice.
                e.Handled = true;
                return;
            case '\u007f':
                e.Handled = true;
                _ = SendDeleteKeyAsync();
                return;
            default:
                if (ch < 0x20)
                {
                    // Any other C0 control: drop it, do not paste it.
                    LogFlow($"char control dropped U+{(int)ch:X4}");
                    e.Handled = true;
                    return;
                }
                break;
        }

        if (ch < 128 && AsciiToHid.ContainsKey(ch))
        {
            FlushCjkNow();
            _ = SendAsciiCharAsync(ch);
        }
        else
        {
            // Non-ASCII (Chinese / Japanese / emoji): commit via clipboard paste.
            _cjkBuffer.Append(ch);
            if (_cjkTimer is null)
            {
                _cjkTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(60) };
                _cjkTimer.Tick += (_, _) => FlushCjkNow();
            }
            _cjkTimer.Stop();
            _cjkTimer.Start();
        }
        e.Handled = true;
    }

    private async void FlushCjkNow()
    {
        _cjkTimer?.Stop();
        if (_cjkBuffer.Length == 0) return;
        string text = _cjkBuffer.ToString();
        _cjkBuffer.Clear();
        LogFlow("cjk paste: " + text);
        try
        {
            var json = System.Text.Json.JsonSerializer.Serialize(new { text });
            await _touchHttp.PostAsync($"http://127.0.0.1:{_backend.ServeWebPort}/clipboard",
                new StringContent(json, Encoding.UTF8, "application/json"));
            // iOS paste gesture: Command (Left GUI) + V, then release all.
            await PostKeyAsync(KeyLeftGui, KeyV);
            await PostKeyAsync();
        }
        catch (Exception ex) { LogFlow("cjk paste failed: " + ex.Message); }
    }

    private async Task SendControlKeyAsync(int usage)
    {
        await PostKeyAsync(usage);
        await PostKeyAsync();
    }

    private Task SendDeleteKeyAsync() => SendControlKeyAsync(KeyDelete);

    private void Stage_KeyDown(object sender, KeyRoutedEventArgs e)
    {
        LogFlow($"keydown {e.Key} sender={(sender as FrameworkElement)?.Name}");
        int? usage = e.Key switch
        {
            Windows.System.VirtualKey.Back => KeyBackspace,
            Windows.System.VirtualKey.Escape => KeyEsc,
            Windows.System.VirtualKey.Left => KeyArrowLeft,
            Windows.System.VirtualKey.Right => KeyArrowRight,
            Windows.System.VirtualKey.Up => KeyArrowUp,
            Windows.System.VirtualKey.Down => KeyArrowDown,
            _ => null,
        };
        // Dead code: ImeBox_KeyDown is the single keyboard handler. Kept for
        // reference only; do not wire it to any control.
        _ = usage;
    }

    private async void SideButton_Click(object sender, RoutedEventArgs e)
    {
        LogFlow("SideButton_Click enter");
        var name = (sender as Button)?.Tag as string;
        if (string.IsNullOrEmpty(name)) return;
        try
        {
            var json = $"{{\"name\":\"{name}\",\"state\":\"press\"}}";
            LogFlow("button " + json);
            await _touchHttp.PostAsync($"http://127.0.0.1:{_backend.ServeWebPort}/button",
                new StringContent(json, Encoding.UTF8, "application/json"));
        }
        catch (Exception ex) { LogFlow("button failed: " + ex.Message); }
    }

    // iOS Home gesture: swipe up from the very bottom edge. Wheel scroll uses
    // a mid-screen virtual finger and can never trigger it, so provide a button
    // that sends a genuine bottom-edge -> upper-screen drag.
    private async void HomeButton_Click(object sender, RoutedEventArgs e)
    {
        LogFlow("HomeButton_Click enter");
        if (_scrollActive)
        {
            await PostTouch("release", _scrollX, _scrollY);
            _scrollActive = false;
            _scrollPendingDy = 0;
        }
        // Hardware Home button (consumer page 0x0C, usage 0x40) via the
        // engine's /button endpoint. More reliable than a synthetic edge
        // swipe, which depends on speed and start position being recognised.
        try
        {
            const string json = "{\"name\":\"home\",\"state\":\"press\"}";
            LogFlow("home press " + json);
            var resp = await _touchHttp.PostAsync($"http://127.0.0.1:{_backend.ServeWebPort}/button",
                new StringContent(json, Encoding.UTF8, "application/json"));
            LogFlow($"home button status={(int)resp.StatusCode}");
        }
        catch (Exception ex) { LogFlow("home button failed: " + ex.Message); }
        // Fallback: bottom-edge swipe as well, harmless if already on Home.
        const double x = 0.5;
        // Edge swipe needs to start as close to the bottom bezel as possible and
        // move fast enough for iOS to classify it as a Home swipe rather than a
        // slow drag; HID Y is 0..65535 with 0 at the bottom on this device.
        await PostTouch("contact", x, 0.998);
        for (int i = 1; i <= 8; i++)
        {
            await Task.Delay(10);
            double y = 0.998 - (0.998 - 0.35) * (i / 8.0);
            await PostTouch("contact", x, y);
        }
        await PostTouch("release", x, 0.35);
        LogFlow("home gesture sent");
    }

    // ---- Backend / WebView2 fallback helpers ----
    private async void ReloadButton_Click(object sender, RoutedEventArgs e)
    {
        StatusText.Text = "重新載入中…";
        _frameClient?.Dispose();
        _frameClient = null;
        await StartMirrorAsync();
    }

    private async void SoundButton_Click(object sender, RoutedEventArgs e)
    {
        if (_backend.AudioPort == 0) return;
        try
        {
            using var tcp = new System.Net.Sockets.TcpClient();
            await tcp.ConnectAsync("127.0.0.1", _backend.AudioPort);
            var cmd = Encoding.ASCII.GetBytes(_soundOn ? "OFF" : "ON");
            await tcp.GetStream().WriteAsync(cmd);
            var buf = new byte[8];
            int n = await tcp.GetStream().ReadAsync(buf);
            var state = Encoding.ASCII.GetString(buf, 0, n).Trim();
            _soundOn = state == "ON";
            SoundButton.Content = _soundOn ? "電腦播放手機聲音：開" : "電腦播放手機聲音：關";
            LogFlow("sound toggle -> " + state);
        }
        catch (Exception ex) { LogFlow("sound toggle failed: " + ex.Message); }
    }

    private void CleanModeButton_Click(object sender, RoutedEventArgs e)
    {
        ControlBar.Visibility = Visibility.Collapsed;
        ShowControlsButton.Visibility = Visibility.Visible;
    }

    private void ShowControlsButton_Click(object sender, RoutedEventArgs e)
    {
        ControlBar.Visibility = Visibility.Visible;
        ShowControlsButton.Visibility = Visibility.Collapsed;
    }

    private void SetBusy(bool busy, string title, string detail)
    {
        LoadingTitle.Text = title;
        LoadingDetail.Text = detail;
        LoadingPanel.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;
        StatusText.Text = busy ? title : "已連線";
        ReloadButton.IsEnabled = !busy;
    }
}
