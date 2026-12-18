#!/usr/bin/env python3
"""就地编辑自检 — 验证悬浮球上的生成文字可以直接点击修改

覆盖：
  · 平时只读、不抢焦点
  · 点击文字 → 进入编辑态（可编辑 / 可获焦点）
  · 输入文字后失去焦点 → 提交，剪贴板同步，toast 提示
  · Esc → 取消，恢复原文
  · 点窗口其它地方 / 点按钮 → 自动提交
  · 编辑期间新结果到达 → 退出编辑并显示新文本
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt, QEvent
from PyQt5.QtGui import QKeyEvent, QFocusEvent
from PyQt5.QtTest import QTest

app = QApplication(sys.argv)

from voicestick.ui.floatball import FloatingBallWindow

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


def new_ball():
    b = FloatingBallWindow()
    b.show()
    b._show("你好世界")
    app.processEvents()
    return b


def main():
    saved_clip = QApplication.clipboard().text()
    try:
        run_cases()
    finally:
        if saved_clip:
            QApplication.clipboard().setText(saved_clip)
            print("\n已恢复原有剪贴板内容")

    print(f"\n{'=' * 46}")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("\n失败明细：")
        for name, detail in FAILED:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print("全部通过 ✓")


def run_cases():
    print("\n[用例] 初始状态：只读、不抢焦点")
    b = new_ball()
    check("初始-只读", b._edit.isReadOnly())
    check("初始-不抢焦点", b._edit.focusPolicy() == Qt.NoFocus)
    check("初始-非编辑态", not b._editing)

    print("\n[用例] 点击文字 → 进入编辑态")
    QTest.mouseClick(b._edit.viewport(), Qt.LeftButton)
    app.processEvents()
    check("点击后-进入编辑态", b._editing)
    check("点击后-可编辑", not b._edit.isReadOnly())
    check("点击后-可获得焦点", b._edit.focusPolicy() == Qt.StrongFocus)

    print("\n[用例] 编辑并提交（焦点失去）")
    b._edit.moveCursor(b._edit.textCursor().End)
    QTest.keyClicks(b._edit, "ABC")
    app.processEvents()
    check("输入后-文字已变", b._edit.toPlainText() == "你好世界ABC",
          f"实际={b._edit.toPlainText()!r}")

    # 发送 FocusOut 模拟点到别处
    QApplication.sendEvent(b._edit, QFocusEvent(QEvent.FocusOut))
    app.processEvents()
    check("提交后-退出编辑态", not b._editing)
    check("提交后-恢复只读", b._edit.isReadOnly())
    check("提交后-text 已更新", b._text == "你好世界ABC", f"实际={b._text!r}")
    check("提交后-剪贴板同步",
          QApplication.clipboard().text() == "你好世界ABC",
          f"实际={QApplication.clipboard().text()!r}")
    check("提交后-toast 已显示", b._toast.isVisible() and "已修改" in b._toast.text(),
          f"toast={b._toast.text()!r}")

    print("\n[用例] Esc 取消，恢复原文")
    b._show("原文内容")
    b._begin_edit()
    b._edit.setPlainText("改乱了")
    QApplication.sendEvent(b._edit, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
    app.processEvents()
    check("Esc-退出编辑态", not b._editing)
    check("Esc-恢复原文", b._edit.toPlainText() == "原文内容",
          f"实际={b._edit.toPlainText()!r}")
    check("Esc-text 未被改", b._text == "原文内容", f"实际={b._text!r}")

    print("\n[用例] 点窗口其它地方 → 自动提交")
    b._show("原文内容")
    b._begin_edit()
    b._edit.setPlainText("点了外面")
    QTest.mouseClick(b._main, Qt.LeftButton)
    app.processEvents()
    check("点外面-退出编辑态", not b._editing)
    check("点外面-修改已提交", b._text == "点了外面", f"实际={b._text!r}")
    check("点外面-剪贴板同步", QApplication.clipboard().text() == "点了外面")

    print("\n[用例] 点按钮 → 自动提交并使用改后的文字")
    b._show("原文内容")
    b._begin_edit()
    b._edit.setPlainText("按钮前改的")
    b._on_btn("复制")
    app.processEvents()
    check("点按钮-退出编辑态", not b._editing)
    check("点按钮-复制的是改后的文字", QApplication.clipboard().text() == "按钮前改的",
          f"实际={QApplication.clipboard().text()!r}")

    print("\n[用例] 编辑期间新结果到达 → 退出编辑显示新文本")
    b._show("旧结果")
    b._begin_edit()
    b._edit.setPlainText("正在改的")
    b._show("新的识别结果")
    app.processEvents()
    check("新结果-退出编辑态", not b._editing)
    check("新结果-显示新文本", b._edit.toPlainText() == "新的识别结果",
          f"实际={b._edit.toPlainText()!r}")
    check("新结果-恢复只读", b._edit.isReadOnly())

    print("\n[用例] 清空时退出编辑")
    b._show("要清空的内容")
    b._begin_edit()
    b._on_clear()
    app.processEvents()
    check("清空-退出编辑态", not b._editing)
    check("清空-无内容", not b._has_text)

    print("\n[用例] 空内容提交 → 恢复原文（不支持删成空）")
    b._show("不能删空")
    b._begin_edit()
    b._edit.setPlainText("   ")
    b._end_edit(commit=True)
    app.processEvents()
    check("删空-恢复原文", b._edit.toPlainText() == "不能删空",
          f"实际={b._edit.toPlainText()!r}")

    case_click_detection()


def case_click_detection():
    """WM_MOUSEACTIVATE 判定：点文字框才激活窗口，点其它地方不激活"""
    import ctypes
    import ctypes.wintypes

    print("\n[用例] 点击区域判定 / 窗口激活分支")
    b = new_ball()
    center = b._edit.mapToGlobal(b._edit.rect().center())
    corner = b._edit.mapToGlobal(b._edit.rect().topLeft())

    check("点文字框内 → _point_on_text=True", b._point_on_text(center))
    check("点文字框外 → _point_on_text=False",
          not b._point_on_text(center + b._edit.rect().topLeft().__class__(500, 500)))

    # 构造 WM_MOUSEACTIVATE 消息走 nativeEvent
    msg = ctypes.wintypes.MSG()
    msg.message = 0x0021

    class MsgPtr:
        def __int__(self):
            return ctypes.addressof(msg)

    real_click = b._click_on_text
    b._click_on_text = lambda: True
    handles, result = b.nativeEvent("windows_generic_MSG", MsgPtr())
    check("点文字框内 → 返回 MA_ACTIVATE(1)", handles and result == 1,
          f"返回=({handles},{result})")
    b._click_on_text = lambda: False
    handles2, result2 = b.nativeEvent("windows_generic_MSG", MsgPtr())
    check("点文字框外 → 返回 MA_NOACTIVATE(3)", handles2 and result2 == 3,
          f"返回=({handles2},{result2})")
    b._click_on_text = real_click

    # 没有文字时（文字框隐藏）点哪都不激活
    b2 = FloatingBallWindow()
    check("无文本时（文字框隐藏）→ False", not b2._point_on_text(center))


if __name__ == "__main__":
    main()
