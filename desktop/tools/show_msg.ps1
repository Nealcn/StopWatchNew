# 显示消息框（给无控制台的隐藏启动器用）
#
# 所有中文文案都放在这里 —— .bat 文件必须是纯 ASCII，否则 cmd 解析时
# 会把非 ASCII 字节当成命令的一部分执行。
#
# 用法: powershell -NoProfile -File show_msg.ps1 -Key started -Arg2 "1234"

param(
    [Parameter(Mandatory = $true)][string]$Key,
    [string]$Arg2 = ''
)

$ErrorActionPreference = 'SilentlyContinue'

$texts = @{
    'err_nopython' = @{
        Title = 'VoiceStick 启动失败'
        Body  = "没找到 Python。`n`n请安装 Python 3.9+ 后运行：`n    pip install -r requirements.txt`n`n或者编辑 启动桌面端.bat，把 Python 路径加进候选列表。"
        Kind  = 'Error'
    }
    'err_depinstall' = @{
        Title = 'VoiceStick 启动失败'
        Body  = "依赖安装失败。`n`n请手动运行：`n    pip install -r requirements.txt`n`n（requirements.txt 在 desktop 目录下）"
        Kind  = 'Error'
    }
    'err_startfailed' = @{
        Title = 'VoiceStick 启动失败'
        Body  = "进程启动后立刻退出了。`n`n请双击 run_debug.bat 看具体报错。"
        Kind  = 'Error'
    }
    'already_running' = @{
        Title = 'VoiceStick 已在运行'
        Body  = "VoiceStick 桌面端已经在运行（PID {0}）。`n`n右下角托盘图标就是它：右键可打开设置 / 配对 / 退出。"
        Kind  = 'Info'
    }
}

$entry = $texts[$Key]
if ($null -eq $entry) {
    $entry = @{
        Title = 'VoiceStick'
        Body  = $Key
        Kind  = 'Info'
    }
}

try {
    Add-Type -AssemblyName System.Windows.Forms
    $body = $entry.Body
    if ($Arg2 -ne '') { $body = $body -f $Arg2 }
    $icon = switch ($entry.Kind) {
        'Error' { [System.Windows.Forms.MessageBoxIcon]::Error }
        'Warn'  { [System.Windows.Forms.MessageBoxIcon]::Warning }
        default { [System.Windows.Forms.MessageBoxIcon]::Information }
    }
    [System.Windows.Forms.MessageBox]::Show($body, $entry.Title, 'OK', $icon) | Out-Null
} catch {
    # 连消息框都弹不出来就算了，至少别让启动器崩在最后一步
}
