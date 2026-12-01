param(
    [string]$PythonBin = "python"
)
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
$OutDir = Join-Path $RootDir "dist"
$WorkDir = Join-Path $ScriptDir "build_win_work"
$DistWin = Join-Path $ScriptDir "dist_win"

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $WorkDir, $DistWin

& $PythonBin -m PyInstaller `
    --noconfirm `
    --clean `
    --noconsole `
    --onefile `
    --name "HyMTNode" `
    --distpath $DistWin `
    --workpath $WorkDir `
    --specpath $WorkDir `
    --paths $ScriptDir `
    --hidden-import "pystray._win32" `
    --hidden-import "PIL._tkinter_finder" `
    --hidden-import "websockets" `
    --hidden-import "httpx" `
    --hidden-import "psutil" `
    (Join-Path $ScriptDir "tray_app.py")

$Stage = Join-Path $WorkDir "release_stage"
New-Item -ItemType Directory -Force -Path $Stage | Out-Null
Copy-Item (Join-Path $DistWin "HyMTNode.exe") (Join-Path $Stage "HyMTNode.exe")
Copy-Item (Join-Path $ScriptDir "config.example.json") (Join-Path $Stage "config.example.json")

@"
Hy-MT2 Translate Node (Windows x64 NVIDIA CUDA / Vulkan)
========================================================
1. 将 HyMTNode.exe 解压至任意目录（例如 C:\Tools\HyMTNode\）。
2. 从 Hub Web 控制台点击「+ 接入新节点」下载 config.json，放到与 HyMTNode.exe 同一目录。
3. 双击运行 HyMTNode.exe（无黑框后台常驻），右下角系统托盘将出现翻译节点图标；可右键勾选「登录时开机自启动」。
4. 首次执行翻译或点击「立即预热加载模型」时，将自动检测 NVIDIA 显卡并下载 CUDA 12.4 版 llama-server 与 Hy-MT2-1.8B-Q4_K_M.gguf。
"@ | Set-Content -Encoding UTF8 (Join-Path $Stage "QUICKSTART.txt")

$ZipPath = Join-Path $OutDir "HyMTNode-windows-x64.zip"
Remove-Item -Force -ErrorAction SilentlyContinue $ZipPath
Compress-Archive -Path (Join-Path $Stage "*") -DestinationPath $ZipPath -Force

Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $WorkDir, $DistWin
Write-Output "Built Windows Release archive: $ZipPath"
Get-Item $ZipPath | Select-Object Name, Length
