"""单实例保护 — 防止同一个桌面端客户端被启动多次。

Windows 下用命名互斥量（Local 命名空间，同会话内有效）：
  - 进程崩溃/被强杀时由内核自动释放，不会留下“幽灵锁”
  - 第二个实例创建同名互斥量时拿到 ERROR_ALREADY_EXISTS，直接退出
  - 若创建被拒绝（例如已有管理员权限实例创建了互斥量），按“已在运行”处理
非 Windows（开发/测试环境）退回 QLockFile 文件锁。
"""
import logging

logger = logging.getLogger(__name__)

DEFAULT_INSTANCE_NAME = "VoiceCubeDesktop.SingleInstance"

_IS_WINDOWS = False
try:
    import ctypes
    import ctypes.wintypes
    _IS_WINDOWS = hasattr(ctypes, "WinDLL")
except Exception:  # pragma: no cover - 非 Windows 环境
    ctypes = None

_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5


class SingleInstanceGuard:
    """单实例锁。acquire() 返回 True 表示当前进程是唯一实例。"""

    def __init__(self, name: str = DEFAULT_INSTANCE_NAME):
        self._name = name
        self._handle = None
        self._lockfile = None
        self._kernel32 = None
        if _IS_WINDOWS:
            try:
                self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                self._kernel32.CreateMutexW.argtypes = [
                    ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR,
                ]
                self._kernel32.CreateMutexW.restype = ctypes.wintypes.HANDLE
                self._kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
                self._kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
            except Exception:
                logger.exception("初始化 Windows 互斥量 API 失败，回退文件锁")
                self._kernel32 = None

    def acquire(self) -> bool:
        """尝试获取单实例锁；已持有则直接返回 True。"""
        if self._handle is not None or self._lockfile is not None:
            return True
        if self._kernel32 is not None:
            full_name = self._name
            if not full_name.startswith("Local\\") and not full_name.startswith("Global\\"):
                full_name = "Local\\" + full_name
            handle = self._kernel32.CreateMutexW(None, False, full_name)
            err = ctypes.get_last_error()
            if not handle:
                if err == _ERROR_ACCESS_DENIED:
                    # 通常是更高权限的已有实例创建了互斥量
                    logger.info("单实例锁拒绝访问（err=%s），视为已有实例在运行", err)
                    return False
                # 其它意外错误：放行，避免把用户锁在应用门外
                logger.warning("CreateMutexW 失败（err=%s），跳过单实例保护", err)
                return True
            if err == _ERROR_ALREADY_EXISTS:
                self._kernel32.CloseHandle(handle)
                return False
            self._handle = handle
            return True

        # 非 Windows：回退 QLockFile
        try:
            from PyQt5.QtCore import QLockFile, QDir
            path = QDir.tempPath() + "/" + self._name.replace("\\", "_") + ".lock"
            lf = QLockFile(path)
            lf.setStaleLockTime(0)
            if not lf.tryLock(0):
                return False
            self._lockfile = lf
            return True
        except Exception:
            logger.exception("QLockFile 单实例锁失败，跳过保护")
            return True

    def release(self):
        if self._handle is not None and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        if self._lockfile is not None:
            try:
                self._lockfile.unlock()
            except Exception:
                pass
            self._lockfile = None

    def __del__(self):
        try:
            self.release()
        except Exception:
            pass


def notify_already_running(timeout_ms: int = 2500):
    """第二个实例启动时提示用户；非阻塞自动关闭，避免无人值守时卡住进程。"""
    try:
        from PyQt5.QtCore import Qt, QTimer
        from PyQt5.QtWidgets import QApplication, QMessageBox
        if QApplication.instance() is None:
            return
        box = QMessageBox()
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Voice Cube")
        box.setText("Voice Cube 已经在运行，请勿重复启动。")
        box.setStandardButtons(QMessageBox.Ok)
        box.setWindowFlags(box.windowFlags() | Qt.WindowStaysOnTopHint)
        if timeout_ms and timeout_ms > 0:
            QTimer.singleShot(timeout_ms, box.accept)
        box.exec_()
    except Exception:
        logger.exception("显示“已运行”提示失败")
