# 检测 VoiceStick 桌面端是否已在运行（只检测，不杀进程）
#
# 精确匹配传入的 main.py 绝对路径 —— 不会误判其它项目里同名的 main.py。
#
# 用法: powershell -NoProfile -File check_instance.ps1 -MainPath "D:\...\main.py"
#   有实例 -> stdout 打印 PID（每行一个）
#   无实例 -> stdout 为空
param(
    [Parameter(Mandatory = $true)][string]$MainPath
)

$ErrorActionPreference = 'SilentlyContinue'

$target = [System.IO.Path]::GetFullPath($MainPath).ToLower()

$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'"
foreach ($p in $procs) {
    $cmd = $p.CommandLine
    if ([string]::IsNullOrWhiteSpace($cmd)) { continue }
    if ($cmd.ToLower().Contains($target)) {
        Write-Output $p.ProcessId
    }
}
