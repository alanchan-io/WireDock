# Build a WireDock release zip: download, unzip, run Setup once, then Start.
#
# Layout inside the zip (the UI searches upward from its own folder for
# .venv\Scripts\python.exe and expects src\WireDock.Engine\native_decoder.py
# under the same root, so this layout must be preserved):
#   WireDock.Ui.exe (+ published UI files)
#   Start-WireDock.bat / Setup-WireDock.bat
#   requirements.txt / README.md / LICENSE
#   src\WireDock.Engine\*.py
#   src\WireDock.Mcp\*.py
#
# NOTE: this script has not yet been verified end-to-end on a Windows
# machine. In particular the self-contained publish flags below need a
# real run + launch test before a release is published.
param(
    [string]$Version = "0.1.0"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Dist = Join-Path $Root "dist"
$Stage = Join-Path $Dist "WireDock-$Version"
$Zip = Join-Path $Dist "WireDock-$Version-win-x64.zip"

if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
New-Item -ItemType Directory -Path $Stage | Out-Null

# Publish the WinUI UI (x64). Self-contained so end users do not need the
# .NET / Windows App SDK runtimes installed separately.
dotnet publish (Join-Path $Root "src\WireDock.Ui\WireDock.Ui.csproj") `
    -c Release -p:Platform=x64 -r win-x64 `
    -p:SelfContained=true -p:WindowsAppSDKSelfContained=true `
    -o $Stage
if ($LASTEXITCODE -ne 0) { throw "dotnet publish failed" }

# Python engine + MCP server (run from the user's .venv, see Setup script).
foreach ($dir in @("src\WireDock.Engine", "src\WireDock.Mcp")) {
    $dest = Join-Path $Stage $dir
    New-Item -ItemType Directory -Path $dest -Force | Out-Null
    Copy-Item (Join-Path $Root "$dir\*.py") $dest
}

Copy-Item (Join-Path $Root "requirements.txt") $Stage
Copy-Item (Join-Path $Root "README.md") $Stage
Copy-Item (Join-Path $Root "LICENSE") $Stage
Copy-Item (Join-Path $Root "packaging\Start-WireDock.bat") $Stage
Copy-Item (Join-Path $Root "packaging\Setup-WireDock.bat") $Stage

if (Test-Path $Zip) { Remove-Item $Zip -Force }
Compress-Archive -Path (Join-Path $Stage "*") -DestinationPath $Zip
Write-Host "Created $Zip"
Write-Host "Reminder: unzip it somewhere clean, run Setup-WireDock.bat, then Start-WireDock.bat and verify with a real iPhone before publishing."
