"""文本注入（剪贴板 + SendInput）

两个曾经踩过的坑（都已修）：

1. 64 位下句柄被截断
   ctypes 默认把返回值按 32 位 int 截断，HGLOBAL/HANDLE 在 64 位是 64 位指针。
   截断后 GlobalLock 失败 → SetClipboardData 静默失败 → 剪贴板根本没写进去，
   Ctrl+V 粘出来的是「上一次复制的东西」。所有句柄型 API 都显式声明了类型。

2. 粘贴后定时恢复剪贴板 → 粘到旧内容
   目标应用读剪贴板的时机不可预测，固定等 180ms 恢复是猜：读得晚就粘到旧内容。
   实测 GetClipboardSequenceNumber 只在「写入」时变化，「读取」不变 —— 读不到消费信号；
   延迟渲染（SetClipboardData(NULL)）在本机被系统拒绝，无法用。
   因此改为：粘贴后不恢复，等下次粘贴或应用退出时再恢复；
   期间若剪贴板被别人改写（序列号变了）就放弃恢复，不覆盖用户的新内容。
"""
import ctypes
import ctypes.wintypes as wt
import logging
import os
import time

logger = logging.getLogger(__name__)

# ---- Win32 API 常量 ----
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
VK_CONTROL = 0x11
VK_V = 0x56
VK_RETURN = 0x0D
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

# ---- 提权相关 ----
TOKEN_QUERY = 0x0008
TokenElevation = 20
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ACCESS_DENIED = 5

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
advapi32 = ctypes.windll.advapi32

# ---- 句柄型 API 必须显式声明类型，否则 64 位下指针被截断 ----
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wt.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wt.BOOL
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = wt.HANDLE
user32.SetClipboardData.argtypes = [ctypes.c_uint, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = ctypes.c_ulong
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
user32.SendInput.restype = ctypes.c_uint

kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = wt.LPVOID
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalUnlock.restype = wt.BOOL
kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL

advapi32.OpenProcessToken.argtypes = [wt.HANDLE, ctypes.c_uint32,
                                     ctypes.POINTER(wt.HANDLE)]
advapi32.OpenProcessToken.restype = wt.BOOL
advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                         ctypes.c_uint32,
                                         ctypes.POINTER(ctypes.c_uint32)]
advapi32.GetTokenInformation.restype = wt.BOOL


# ==================== 剪贴板基础 ====================

def _open_clipboard(hwnd: int = 0) -> bool:
    """打开剪贴板，失败重试 200 次（每次 1ms）"""
    for _ in range(200):
        if user32.OpenClipboard(wt.HWND(hwnd)):
            return True
        time.sleep(0.001)
    return False


def _set_clipboard_text(text: str) -> bool:
    """写入剪贴板。

    之前这里会因为句柄截断而静默失败（返回 True 但剪贴板是空的），
    现在检查 SetClipboardData 的返回值。
    """
    if not _open_clipboard():
        logger.warning("打开剪贴板失败")
        return False
    try:
        user32.EmptyClipboard()
        wide = (text + "\0").encode("utf-16-le")
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(wide))
        if not h_mem:
            logger.warning("GlobalAlloc 失败")
            return False
        p = kernel32.GlobalLock(h_mem)
        if not p:
            logger.warning("GlobalLock 失败")
            return False
        try:
            ctypes.memmove(p, wide, len(wide))
        finally:
            kernel32.GlobalUnlock(h_mem)
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            logger.warning("SetClipboardData 失败")
            return False
        return True
    finally:
        user32.CloseClipboard()


def copy_to_clipboard(text: str) -> bool:
    """仅复制到剪贴板，不粘贴"""
    return _set_clipboard_text(text)


def _get_clipboard_text() -> str:
    """读取当前剪贴板"""
    if not _open_clipboard():
        return ""
    try:
        h_data = user32.GetClipboardData(CF_UNICODETEXT)
        if not h_data:
            return ""
        p = kernel32.GlobalLock(h_data)
        if not p:
            return ""
        try:
            size = kernel32.GlobalSize(h_data)
            buf = ctypes.create_unicode_buffer(size // 2)
            ctypes.memmove(buf, p, size)
            return buf.value or ""
        finally:
            kernel32.GlobalUnlock(h_data)
    finally:
        user32.CloseClipboard()


def _clipboard_sequence() -> int:
    """剪贴板序列号 —— 只在内容被「写入」时变化，「读取」不变"""
    return int(user32.GetClipboardSequenceNumber())


# ==================== 剪贴板恢复（延迟恢复，不靠猜） ====================

# 待恢复的旧剪贴板内容：{"text": 旧内容, "seq": 写入我们内容后的序列号}
_pending_restore = {"text": None, "seq": None}


def _arm_restore(old_text: str):
    """暂存旧剪贴板内容，等下次粘贴或应用退出时再恢复。

    不在粘贴后立刻恢复：目标应用什么时候读剪贴板不可预测，
    固定延时恢复会粘到旧内容。
    """
    if old_text:
        _pending_restore["text"] = old_text
        _pending_restore["seq"] = _clipboard_sequence()


def restore_clipboard() -> bool:
    """恢复暂存的旧剪贴板内容。

    若暂存之后剪贴板被别的程序改写过（序列号变了），说明用户/目标应用
    已经用上了新内容 —— 此时恢复旧内容只会覆盖掉ta，放弃恢复。
    """
    old = _pending_restore.get("text")
    if not old:
        return False
    seq = _pending_restore.get("seq")
    _pending_restore["text"] = None
    _pending_restore["seq"] = None
    if seq is not None and _clipboard_sequence() != seq:
        logger.info("剪贴板已被其他程序改写，放弃恢复旧内容")
        return False
    return _set_clipboard_text(old)


def cancel_pending_restore():
    """放弃待恢复的旧内容（如用户自己复制了新东西）"""
    _pending_restore["text"] = None
    _pending_restore["seq"] = None


# ==================== 目标窗口检查 ====================

def _is_elevated(process_handle) -> bool:
    """进程是否以管理员（提权）身份运行。

    提权进程的完整性级别高于普通进程，此时我们注入的按键会被 UIPI 静默丢弃。
    读取失败时返回 False（判断不了就当作不提权，最终以 SendInput 的返回值为准）。
    """
    token = wt.HANDLE()
    if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY,
                                      ctypes.byref(token)):
        return False
    try:
        buf = ctypes.create_string_buffer(8)
        needed = ctypes.c_uint32(0)
        if not advapi32.GetTokenInformation(token, TokenElevation, buf,
                                            ctypes.sizeof(buf),
                                            ctypes.byref(needed)):
            return False
        # TOKEN_ELEVATION 的第一个成员是 DWORD TokenIsElevated
        return bool(ctypes.c_uint32.from_buffer_copy(buf, 0).value)
    finally:
        kernel32.CloseHandle(token)


def _own_elevated() -> bool:
    return _is_elevated(kernel32.GetCurrentProcess())


def _target_window_check() -> tuple:
    """检查当前前台窗口能不能接收我们注入的按键。

    返回 (是否可粘贴, 失败原因)。
    """
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False, "没有前台窗口（可能被锁屏或桌面获得焦点）"

    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == os.getpid():
        return False, "焦点在 VoiceStick 自己身上，不是目标窗口"

    # UIPI：目标窗口是提权进程而我们不是时，SendInput 会被系统静默丢弃。
    # 这里先给出明确提示，真正失败与否仍以 SendInput 的返回值为准。
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False,
                                  pid.value)
    if h_proc:
        try:
            if _is_elevated(h_proc) and not _own_elevated():
                return False, ("目标窗口以管理员身份运行，"
                               "请以相同权限重启 VoiceStick")
        finally:
            kernel32.CloseHandle(h_proc)
    return True, ""


# ==================== 按键注入 ====================

def _send_key(vk: int, down: bool):
    """发送按键事件 — 使用 ctypes 结构体（修复 memmove 类型错误）"""
    flags = 0 if down else KEYEVENTF_KEYUP

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.wintypes.WORD),
            ("wScan", ctypes.wintypes.WORD),
            ("dwFlags", ctypes.wintypes.DWORD),
            ("time", ctypes.wintypes.DWORD),
            ("dwExtraInfo", ctypes.wintypes.ULONG),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.wintypes.DWORD),
            ("ki", KEYBDINPUT),
        ]

    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki.wVk = vk
    inp.ki.wScan = 0
    inp.ki.dwFlags = flags
    inp.ki.time = 0
    inp.ki.dwExtraInfo = 0

    return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _send_ctrl_v() -> int:
    """Ctrl+V —— 返回成功注入的按键事件数，0 表示被系统拒绝"""
    sent = 0
    sent += _send_key(VK_CONTROL, True)
    time.sleep(0.02)
    sent += _send_key(VK_V, True)
    time.sleep(0.02)
    sent += _send_key(VK_V, False)
    time.sleep(0.02)
    sent += _send_key(VK_CONTROL, False)
    return sent


def _send_enter() -> int:
    sent = _send_key(VK_RETURN, True)
    time.sleep(0.02)
    sent += _send_key(VK_RETURN, False)
    return sent


# ==================== 对外接口 ====================

def paste_text(text: str, press_enter: bool = False) -> tuple:
    """粘贴文本到当前焦点窗口。

    返回 (是否成功, 失败原因)。之前这里无条件返回 True ——
    管理员权限窗口贴不进去、窗口已关闭、焦点跑到桌面上，
    手表端全都显示「已粘贴」，而用户其实什么都没粘上。

    剪贴板不在此处恢复：目标应用何时读剪贴板不可预测，
    定时恢复会粘到旧内容。旧内容暂存起来，等下次粘贴或应用退出时恢复。
    """
    ok, reason = _target_window_check()
    if not ok:
        return False, reason

    # 先把上一轮暂存的旧内容恢复回来，再记下这一轮的旧内容
    restore_clipboard()
    old_clip = _get_clipboard_text()

    if not _set_clipboard_text(text):
        return False, "写入剪贴板失败"

    time.sleep(0.03)
    sent = _send_ctrl_v()
    if sent == 0:
        return False, "系统拒绝了按键注入（目标窗口权限更高或已关闭）"

    time.sleep(0.05)
    if press_enter:
        time.sleep(0.05)
        _send_enter()

    # 不立刻恢复 —— 旧内容留到下次粘贴/退出时再恢复
    _arm_restore(old_clip)
    return True, ""


def type_text_direct(text: str, press_enter: bool = False) -> tuple:
    """直接输入文本到当前光标位置（使用 SendInput Unicode，不操作剪贴板）

    返回 (是否成功, 失败原因)。
    """
    ok, reason = _target_window_check()
    if not ok:
        return False, reason

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.wintypes.WORD),
            ("wScan", ctypes.wintypes.WORD),
            ("dwFlags", ctypes.wintypes.DWORD),
            ("time", ctypes.wintypes.DWORD),
            ("dwExtraInfo", ctypes.wintypes.ULONG),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.wintypes.DWORD),
            ("ki", KEYBDINPUT),
        ]

    def _send_unicode_unit(code: int) -> int:
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = 0
        inp.ki.wScan = code & 0xFFFF
        inp.ki.dwFlags = KEYEVENTF_UNICODE
        inp.ki.time = 0
        inp.ki.dwExtraInfo = 0
        sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        inp.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
        sent += user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return sent

    sent = 0
    for ch in text:
        cp = ord(ch)
        if cp < 0x10000:
            sent += _send_unicode_unit(cp)
        else:
            # Surrogate pair for non-BMP characters
            cp -= 0x10000
            sent += _send_unicode_unit(0xD800 + (cp >> 10))
            sent += _send_unicode_unit(0xDC00 + (cp & 0x3FF))
        time.sleep(0.001)  # small delay between characters

    if sent == 0:
        return False, "系统拒绝了按键注入（目标窗口权限更高或已关闭）"

    if press_enter:
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = VK_RETURN
        inp.ki.wScan = 0
        inp.ki.dwFlags = 0
        inp.ki.time = 0
        inp.ki.dwExtraInfo = 0
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        time.sleep(0.02)
        inp.ki.dwFlags = KEYEVENTF_KEYUP
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    return True, ""
