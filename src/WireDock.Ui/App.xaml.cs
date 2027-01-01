using Microsoft.UI.Xaml;

namespace WireDock_Ui;

public partial class App : Application
{
    private Window? _window;

    private static readonly string CrashLogPath =
        Path.Combine(Path.GetTempPath(), "WireDock", "ui-crash.log");

    public App()
    {
        // Let the hosted mirror page start phone audio from a WinUI button click.
        Environment.SetEnvironmentVariable(
            "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
            "--autoplay-policy=no-user-gesture-required");
        InitializeComponent();
        UnhandledException += (_, e) =>
        {
            LogCrash("UnhandledException", e.Exception);
        };
    }

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        try
        {
            _window = new MainWindow();
            _window.Activate();
        }
        catch (Exception ex)
        {
            LogCrash("OnLaunched", ex);
            throw;
        }
    }

    private static void LogCrash(string where, Exception ex)
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(CrashLogPath)!);
            File.AppendAllText(
                CrashLogPath,
                $"[{DateTime.Now:yyyy-MM-dd HH:mm:ss}] {where}{Environment.NewLine}{ex}{Environment.NewLine}{Environment.NewLine}");
        }
        catch
        {
            // crash reporting must never throw
        }
    }
}
