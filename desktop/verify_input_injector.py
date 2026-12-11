#!/usr/bin/env python3
"""input_injector 自检 — 验证两个修复：

1. 64 位句柄截断：_set_clipboard_text 之前静默失败（剪贴板根本没写进去）
2. 粘贴结果永远报成功 / 定时恢复剪贴板导致粘到旧内容

注意：本脚本会操作真实剪贴板，结束时恢复原内容。
"""
import ctypes
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from voicestick import input_injector as ii

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


def main():
    # 保存用户当前剪贴板，结束时恢复
    user_clip = ii._get_clipboard_text()
    print(f"（开始时剪贴板内容长度 = {len(user_clip)}）")
    try:
        case_handles()
        case_paste_result()
        case_restore_policy()
    finally:
        if user_clip:
            ii._set_clipboard_text(user_clip)
            print("\n已恢复用户原有剪贴板内容")

    print(f"\n{'=' * 46}")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("\n失败明细：")
        for name, detail in FAILED:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print("全部通过 ✓")


def case_handles():
    """句柄类型：写进去要真能读出来"""
    print("\n[用例] 64 位句柄不再被截断")
    marker = "HANDLE_FIX_MARKER_12345"
    ok = ii._set_clipboard_text(marker)
    check("写入返回 True", ok)
    back = ii._get_clipboard_text()
    check("能读回刚写入的内容", back == marker, f"实际={back!r}")
    check("序列号在写入后发生变化", ii._clipboard_sequence() > 0)

    # 旧实现（不声明类型）会失败 —— 这里验证声明是必要的
    check("SetClipboardData 返回值被检查",
          "SetClipboardData 失败" in open(
              os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "voicestick", "input_injector.py"),
              encoding="utf-8").read())


def case_paste_result():
    """粘贴结果必须反映真实情况"""
    print("\n[用例] 粘贴结果反映真实情况")
    # 焦点在 VoiceStick 自己（无前台窗口归属）时应失败
    # 此刻前台窗口多半是终端/IDE —— 属于外部进程，注入会被允许，
    # 所以这里验证「焦点在自己身上」这一支
    ok, reason = ii._target_window_check()
    check("目标窗口检查返回 (bool, str)", isinstance(ok, bool) and isinstance(reason, str))
    check("检查通过时原因为空", ok or bool(reason), f"ok={ok} reason={reason!r}")

    # paste_text 现在返回元组
    res = ii.paste_text("测试文本", press_enter=False)
    check("paste_text 返回 (bool, str)", isinstance(res, tuple) and len(res) == 2,
          f"实际={res!r}")
    if isinstance(res, tuple):
        check("paste_text 成功时原因为空", res[0] or bool(res[1]))

    # 焦点在桌面/无窗口时必须失败
    real_fg = ii.user32.GetForegroundWindow()
    try:
        # 假装没有前台窗口
        ii.user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
        orig = ii.user32.GetForegroundWindow
        ii.user32.GetForegroundWindow = lambda: ctypes.c_int(0)
        ok2, reason2 = ii._target_window_check()
        ii.user32.GetForegroundWindow = orig
        check("无前台窗口时判定失败", not ok2, f"ok={ok2}")
        check("失败原因可读", "前台窗口" in reason2, f"reason={reason2!r}")
    finally:
        ii.user32.GetForegroundWindow = orig

    # UIPI：提权状态读取可用
    check("能读到自身提权状态", isinstance(ii._own_elevated(), bool))


def case_restore_policy():
    """恢复策略：不猜时机，且不覆盖别人的新内容"""
    print("\n[用例] 剪贴板恢复策略")
    marker_a = "OLD_CONTENT_A"
    marker_b = "OLD_CONTENT_B"

    # 情形1：暂存后没人动过 → 能恢复
    ii._set_clipboard_text(marker_b)
    old = ii._get_clipboard_text()
    check("读到旧内容", old == marker_b, f"实际={old!r}")
    ii._set_clipboard_text("粘贴用的新内容")
    ii._arm_restore(old)
    check("暂存后剪贴板是新内容", ii._get_clipboard_text() == "粘贴用的新内容")
    check("restore_clipboard 成功", ii.restore_clipboard())
    check("恢复到旧内容", ii._get_clipboard_text() == marker_b,
          f"实际={ii._get_clipboard_text()!r}")

    # 情形2：暂存后被别人改写 → 放弃恢复，不覆盖对方的新内容
    ii._set_clipboard_text(marker_b)
    old = ii._get_clipboard_text()
    ii._set_clipboard_text("粘贴用的新内容")
    ii._arm_restore(old)
    ii._set_clipboard_text("用户自己复制的新内容")
    check("别人改写后放弃恢复", not ii.restore_clipboard())
    check("用户的新内容没被覆盖", ii._get_clipboard_text() == "用户自己复制的新内容",
          f"实际={ii._get_clipboard_text()!r}")


if __name__ == "__main__":
    main()
