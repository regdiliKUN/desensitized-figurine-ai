# 把项目文件夹改名为 "Figure AI"，修复写死的旧路径，并更新桌面快捷方式。
# 用法：右键 → 使用 PowerShell 运行；或  powershell -ExecutionPolicy Bypass -File tools\rename_to_figure_ai.ps1
# 运行前请关闭 Figure AI 窗口、ComfyUI 和所有打开了该文件夹的资源管理器/终端。
$ErrorActionPreference = 'Stop'
$old = Split-Path -Parent $PSScriptRoot           # 例如 E:\AI
$parent = Split-Path -Parent $old
$new = Join-Path $parent 'Figure AI'
Set-Location $parent

if ((Split-Path -Leaf $old) -eq 'Figure AI') { Write-Host '已经是 Figure AI，无需改名。'; exit 0 }
if (Test-Path $new) { throw "目标已存在：$new" }

$busy = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.ProcessId -ne $PID -and $_.CommandLine -like "*$old\*" -and $_.CommandLine -notlike "*rename_to_figure_ai.ps1*" }
if ($busy) {
  Write-Host '以下进程仍在使用项目文件夹，请先关闭（或在任务管理器结束）后重试：' -ForegroundColor Yellow
  $busy | ForEach-Object { Write-Host ("  PID {0}  {1}" -f $_.ProcessId, $_.Name) }
  exit 1
}

Rename-Item -LiteralPath $old -NewName 'Figure AI'
Write-Host "已改名：$old -> $new" -ForegroundColor Green

# 修复 garment 环境与设计文件里的旧路径
& (Join-Path $new 'ComfyUI\venv\Scripts\python.exe') (Join-Path $new 'tools\fix_paths_after_move.py') $old

# 旧版启动器归档
$oldExe = Join-Path $new '手办AI.exe'
if (Test-Path $oldExe) { Move-Item $oldExe (Join-Path $new 'tools\archive\手办AI_旧版.exe') -Force }

# 桌面快捷方式：新建 Figure AI，移除指向旧位置的快捷方式
$shell = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
Get-ChildItem $desktop -Filter *.lnk | ForEach-Object {
  if ($shell.CreateShortcut($_.FullName).TargetPath -like "$old\*") { Remove-Item $_.FullName; Write-Host "已移除旧快捷方式：$($_.Name)" }
}
$lnk = $shell.CreateShortcut((Join-Path $desktop 'Figure AI.lnk'))
$lnk.TargetPath = Join-Path $new 'Figure AI.exe'
$lnk.WorkingDirectory = $new
$lnk.IconLocation = (Join-Path $new 'FigureAI.ico')
$lnk.Description = 'Figure AI 手办 AI 工作台'
$lnk.Save()
Write-Host '已创建桌面快捷方式：Figure AI' -ForegroundColor Green
