using Microsoft.UI.Xaml;

// To learn more about WinUI, the WinUI project structure,
// and more about our project templates, see: http://aka.ms/winui-project-info.

namespace WireDock_Ui;

/// <summary>
/// The application window. This hosts a Frame that displays pages. Add your
/// UI and logic to MainPage.xaml / MainPage.xaml.cs instead of here so you
/// can use Page features such as navigation events and the Loaded lifecycle.
/// </summary>
public sealed partial class MainWindow : Window
{
    public MainWindow()
    {
        InitializeComponent();

        ExtendsContentIntoTitleBar = true;
        SetTitleBar(AppTitleBar);

        AppWindow.SetIcon("Assets/AppIcon.ico");

        // Size the window to the phone's portrait aspect ratio (1284x2778) so
        // there are no wide letterbox bars around the mirror.
        var display = Microsoft.UI.Windowing.DisplayArea.Primary;
        if (display is not null)
        {
            double workH = display.WorkArea.Height;
            double workW = display.WorkArea.Width;
            double barH = 44; // control bar
            double targetH = Math.Min(workH - 80, 1080);
            double targetW = Math.Min(workW - 40, (targetH - barH) * (1284.0 / 2778.0) + 16);
            AppWindow.Resize(new Windows.Graphics.SizeInt32((int)targetW, (int)targetH));
        }

        // Navigate the root frame to the main page on startup.
        RootFrame.Navigate(typeof(MainPage));
        Closed += (_, _) => (RootFrame.Content as MainPage)?.Shutdown();
    }
}
