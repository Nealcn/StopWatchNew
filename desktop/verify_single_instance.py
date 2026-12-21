#!/usr/bin/env python3
"""单实例保护自检 — 验证同一台电脑只能启动一个客户端

覆盖：
  · 同一进程重复获取锁被拒
  · 跨进程：持锁进程运行时第二个进程获取失败
  · 持锁进程退出/被强杀后锁自动释放（不会有幽灵锁）
  · main.py 已接入单实例保护：持锁时启动 main.py 会快速退出且不进入主应用
"""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from voicestick.single_instance import SingleInstanceGuard, DEFAULT_INSTANCE_NAME

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


HOLDER_CODE = r"""
import sys, time
sys.path.insert(0, sys.argv[2])
from voicestick.single_instance import SingleInstanceGuard
g = SingleInstanceGuard(sys.argv[1])
ok = g.acquire()
print("READY" if ok else "FAIL", flush=True)
if ok:
    time.sleep(float(sys.argv[3]))
"""


def spawn_holder(name, seconds=10):
    here = os.path.dirname(os.path.abspath(__file__))
    p = subprocess.Popen(
        [sys.executable, "-c", HOLDER_CODE, name, here, str(seconds)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    line = p.stdout.readline().strip()
    return p, line


def case_in_process():
    print("\n[用例] 同进程重复获取")
    name = f"Local\\VoiceCubeTest-{os.getpid()}-{time.time_ns()}"
    g1 = SingleInstanceGuard(name)
    g2 = SingleInstanceGuard(name)
    check("首次获取成功", g1.acquire() is True)
    check("重复 acquire 幂等成功", g1.acquire() is True)
    check("第二个 guard 获取失败", g2.acquire() is False)
    g1.release()
    g2.release()
    g3 = SingleInstanceGuard(name)
    check("释放后可再次获取", g3.acquire() is True)
    g3.release()

    # 默认名称也能工作（若本机正运行客户端则跳过，避免干扰真实实例）
    gd = SingleInstanceGuard(DEFAULT_INSTANCE_NAME)
    ok = gd.acquire()
    if ok:
        gd2 = SingleInstanceGuard(DEFAULT_INSTANCE_NAME)
        check("默认锁名第二个实例被拒", gd2.acquire() is False)
        gd2.release()
        gd.release()
    else:
        print("  [info] 检测到默认锁名已被占用（本机客户端在运行），跳过默认名释放断言")


def case_cross_process():
    print("\n[用例] 跨进程互斥与崩溃自动释放")
    name = f"Local\\VoiceCubeTest-{os.getpid()}-{time.time_ns()}"
    p, line = spawn_holder(name, 10)
    try:
        check("子进程成功持有锁", line == "READY", f"输出={line!r}")
        g = SingleInstanceGuard(name)
        check("持锁期间本进程获取失败", g.acquire() is False)
        g.release()
        # 强杀持锁进程（不调用 release），模拟崩溃
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=5)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=5)
    time.sleep(0.3)
    g2 = SingleInstanceGuard(name)
    check("持锁进程被杀后锁自动释放", g2.acquire() is True)
    g2.release()


def case_main_integration():
    print("\n[用例] main.py 接入单实例保护")
    # 持默认锁，再启动 main.py：应在提示框自动关闭后退出 0，不进入 VoiceStickApp
    p, line = spawn_holder(DEFAULT_INSTANCE_NAME, 15)
    try:
        if line == "READY":
            check("持锁用于模拟已有实例", True)
        else:
            # 默认锁已被本机真实运行的客户端占用：直接用真实实例验证第二个 main.py
            print("  [info] 默认锁名已被本机运行中的客户端占用，直接用该实例验证")
        env = dict(os.environ)
        # 注意：不要用 QT_QPA_PLATFORM=offscreen —— 该插件在本机 PyQt5 下弹 QMessageBox 会段错误，
        # 用原生平台跑真实路径（提示框 2.5 秒后自动关闭）
        env.pop("QT_QPA_PLATFORM", None)
        env["VOICESTICK_LOG_LEVEL"] = "INFO"
        t0 = time.time()
        r = subprocess.run(
            [sys.executable, "main.py"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            timeout=12,
        )
        elapsed = time.time() - t0
        check("第二个 main.py 正常退出（退出码 0）", r.returncode == 0,
              f"rc={r.returncode} 输出={r.stdout[-300:]!r}")
        check("第二个 main.py 快速退出（未进入主应用）", elapsed < 8.0,
              f"耗时 {elapsed:.1f}s")
        check("日志提示已在运行",
              "已在运行" in (r.stdout or "") or "重复" in (r.stdout or ""),
              f"输出={r.stdout[-300:]!r}")
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)


def main():
    try:
        case_in_process()
        case_cross_process()
        case_main_integration()
    finally:
        pass
    print(f"\n{'=' * 46}")
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("\n失败明细：")
        for name, detail in FAILED:
            print(f"  - {name}  {detail}")
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
