#!/usr/bin/env python3
"""性能优化自检 — 验证悬浮球 UI 热路径的几处优化

覆盖：
  · partial 文本合并刷新（高频中间结果只刷新一次）
  · 定稿立即显示、丢弃未刷出的 partial
  · 布局未变化时不再重复 setFixedSize/setGeometry
  · 位置未变时 _show 不触发 position_changed（避免每次 partial 写盘）
  · 拖动结束后 position_changed 只发一次
  · 「成稿」/「翻译」按钮在后台线程执行，不阻塞 UI
  · 新文本到达时作废还在路上的旧 LLM 结果
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt, QPoint

app = QApplication(sys.argv)

from voicestick.ui.floatball import FloatingBallWindow
from voicestick.llm_translation_client import LLMTranslationResult

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


def pump(ms):
    """跑一段时间的事件循环"""
    end = time.time() + ms / 1000.0
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)


def new_ball():
    b = FloatingBallWindow()
    b.show()
    b._show("初始文本")
    app.processEvents()
    return b


class FakeMouse:
    def __init__(self, pos, button=Qt.LeftButton):
        self._pos = pos
        self._btn = button

    def globalPos(self):
        return self._pos

    def button(self):
        return self._btn


def case_partial_coalesce():
    print("\n[用例] partial 文本合并刷新")
    b = new_ball()
    calls = []
    orig_show = b._show
    b._show = lambda t: (calls.append(t), orig_show(t))[1]

    for i in range(50):
        b._on_text(f"partial{i}", False, b._text_gen)
    check("50 次快速 partial 未立即触发刷新", len(calls) == 0,
          f"实际刷新 {len(calls)} 次")
    pump(80)
    check("定时器到点后只刷新一次", len(calls) == 1, f"实际 {len(calls)} 次")
    check("刷新的是最新一条", calls and calls[0] == "partial49",
          f"实际={calls[-1] if calls else None!r}")
    check("显示最新 partial", b._edit.toPlainText() == "partial49",
          f"实际={b._edit.toPlainText()!r}")

    print("\n[用例] 定稿立即显示")
    calls.clear()
    b._on_text("中间结果", False, b._text_gen)
    b._on_text("最终结果", True, b._text_gen)
    check("定稿同步立即显示", b._edit.toPlainText() == "最终结果",
          f"实际={b._edit.toPlainText()!r}")
    pump(80)
    check("被丢弃的 partial 不会覆盖定稿",
          b._edit.toPlainText() == "最终结果",
          f"实际={b._edit.toPlainText()!r}")


def case_layout_cache():
    print("\n[用例] 布局缓存")
    b = new_ball()
    count = {"n": 0}
    orig = b.setFixedSize

    def counting(w, h):
        count["n"] += 1
        return orig(w, h)

    b.setFixedSize = counting
    for i in range(10):
        b._relayout()
    check("相同布局不重复 setFixedSize", count["n"] == 0, f"实际调用 {count['n']} 次")

    b._layout_key = None  # 强制重新布局一次
    b._relayout()
    b._relayout()
    check("缓存失效后只重排一次", count["n"] == 1, f"实际调用 {count['n']} 次")


def case_position_signal():
    print("\n[用例] 位置信号与写盘")
    b = new_ball()
    emitted = []
    b.position_changed.connect(lambda: emitted.append(1))

    for i in range(50):
        b._show(f"文本{i}")
    check("位置未变时 _show 不发 position_changed", len(emitted) == 0,
          f"实际 {len(emitted)} 次")

    # 模拟拖动：按下 → 移动 → 松开
    start = b.pos()
    b.mousePressEvent(FakeMouse(QPoint(200, 200)))
    b.mouseMoveEvent(FakeMouse(QPoint(230, 210)))
    b.mouseMoveEvent(FakeMouse(QPoint(260, 220)))
    b.mouseReleaseEvent(FakeMouse(QPoint(260, 220)))
    check("拖动结束发一次 position_changed", len(emitted) == 1,
          f"实际 {len(emitted)} 次")
    check("拖动后位置确实变了", b.pos() != start, f"{start} -> {b.pos()}")
    b.move(start)


def case_llm_nonblocking():
    print("\n[用例] 成稿/翻译不阻塞 UI")
    b = new_ball()
    started = {"t": 0}

    def slow_cb(text):
        time.sleep(0.3)
        return LLMTranslationResult(text="成稿结果")

    b._polish_cb = slow_cb
    t0 = time.perf_counter()
    b._on_btn("成稿")
    click_ms = (time.perf_counter() - t0) * 1000
    check("点击成稿立即返回（不阻塞主线程）", click_ms < 50,
          f"耗时 {click_ms:.1f} ms")
    check("等待期显示整理中", b._edit.toPlainText() == "整理中…",
          f"实际={b._edit.toPlainText()!r}")

    # 等待期间 UI 能处理事件
    t1 = time.perf_counter()
    app.processEvents()
    check("等待期间事件循环可用", (time.perf_counter() - t1) * 1000 < 50)

    pump(600)
    check("后台完成后更新为成稿结果", b._edit.toPlainText() == "成稿结果",
          f"实际={b._edit.toPlainText()!r}")
    check("忙碌标志已复位", not b._llm_busy)
    check("剪贴板同步成稿结果", QApplication.clipboard().text() == "成稿结果",
          f"实际={QApplication.clipboard().text()!r}")


def case_llm_stale():
    print("\n[用例] 新文本作废旧 LLM 结果")
    b = new_ball()

    def slow_cb(text):
        time.sleep(0.25)
        return LLMTranslationResult(text="旧成稿结果")

    b._polish_cb = slow_cb
    b._on_btn("成稿")
    pump(50)
    b._show("新的识别结果")
    pump(600)
    check("旧 LLM 结果不覆盖新文本", b._edit.toPlainText() == "新的识别结果",
          f"实际={b._edit.toPlainText()!r}")
    check("作废后不残留忙碌", not b._llm_busy)


def main():
    saved_clip = QApplication.clipboard().text()
    try:
        case_partial_coalesce()
        case_layout_cache()
        case_position_signal()
        case_llm_nonblocking()
        case_llm_stale()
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


if __name__ == "__main__":
    main()
