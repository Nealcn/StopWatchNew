"""VoiceStick 主应用 — 系统托盘 + 窗口管理"""
import asyncio
import logging
import sys
import threading
from typing import Optional

from PyQt5.QtWidgets import (
    QApplication, QSystemTrayIcon, QMenu, QMessageBox, QAction,
)
from PyQt5.QtCore import QTimer, Qt, QObject, pyqtSignal
from PyQt5.QtGui import QIcon, QFont, QPixmap, QPainter, QColor, QPen

from .config import AppConfig
from .ble import BleClient
from .asr_client import AsrClient
from .coordinator import Coordinator
from .ui.floatball import FloatingBallWindow
from .ui.settings import SettingsDialog
from .ui.pairing import PairingDialog

logger = logging.getLogger(__name__)


class _ClipboardBridge(QObject):
    """跨线程剪贴板桥：从后台线程安全地设置主线程剪贴板"""
    copy_requested = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.copy_requested.connect(QApplication.clipboard().setText)


class _MainBridge(QObject):
    """跨线程桥：asyncio 后台线程 → Qt 主线程。

    所有从后台线程触发的 Qt 控件操作（状态栏文字、托盘提示、定时器）
    必须经此信号排队到主线程执行，否则 Qt 会直接 abort 进程。
    """
    status_signal = pyqtSignal(str)
    connected_signal = pyqtSignal(str)
    disconnected_signal = pyqtSignal()


class VoiceStickApp:
    def __init__(self, qapp: QApplication):
        self._qapp = qapp
        self._config = AppConfig.load()
        self._switching_device = False  # 切换设备中，不触发自动重连

        # BLE + ASR + 协调器
        self._ble = BleClient()
        self._asr = AsrClient(self._config.asr_server_url, self._config.asr_api_key)
        self._coordinator = Coordinator(self._ble, self._asr)
        # 跨线程桥（必须在主线程创建 QObject）：
        # 1) 剪贴板桥 — 后台线程安全设置剪贴板
        # 2) 主桥 — 状态/连接回调排队到主线程再操作 Qt 控件
        self._clipboard_bridge = _ClipboardBridge()
        self._coordinator.clipboard_callback = self._clipboard_bridge.copy_requested.emit
        self._main_bridge = _MainBridge()
        self._main_bridge.status_signal.connect(self._on_status)
        self._main_bridge.connected_signal.connect(self._on_ble_connected_ui)
        self._main_bridge.disconnected_signal.connect(self._on_ble_disconnected_ui)
        self._coordinator.on_status = self._main_bridge.status_signal.emit
        # 保存 coordinator 的 BLE 回调（协程线程内执行，不碰 Qt 控件）
        self._coord_on_connected = self._ble.on_connected
        self._coord_on_disconnected = self._ble.on_disconnected

        # UI
        self._tray: Optional[QSystemTrayIcon] = None
        self._tray_menu: Optional[QMenu] = None
        self._floatball = FloatingBallWindow()
        self._floatball.set_theme(self._config.floatball_theme)
        self._floatball.position_changed.connect(self._save_floatball_pos)
        self._floatball.reconnect_requested.connect(self._force_reconnect)
        # LLM callbacks for 整理/翻译 buttons
        self._floatball.set_llm_callbacks(
            polish_cb=self._polish_text,
            translate_cb=self._translate_text,
        )
        self._floatball.set_clear_callback(self._cancel_active_session)
        # 「成稿」按钮显隐由独立开关控制（与自动成稿互不影响）
        self._floatball.set_polish_enabled(self._config.show_polish_button)
        self._floatball.set_translate_enabled(self._config.enable_translation)

        # 状态
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None

        # 配置协调器
        self._coordinator.paste_on_final = self._config.paste_on_final
        self._coordinator.configure_translation(
            enabled=self._config.enable_translation,
            api_key=self._config.llm_api_key,
            base_url=self._config.llm_base_url,
            model=self._config.llm_model,
            target_language=self._config.translation_target,
            style=self._config.translation_style,
            extra_requirements=self._config.translation_extra,
        )
        # 自动成稿（识别完成后自动生成成稿，失败静默回退原文）
        self._coordinator.set_auto_polish(
            enabled=self._config.enable_auto_polish,
            prompt=self._config.auto_polish_prompt,
            timeout=self._config.auto_polish_timeout,
        )
        # 注意：on_status 已在上面接入 _main_bridge.status_signal（勿再直接赋值 _on_status）
        self._coordinator.on_partial_text = self._on_partial_text
        self._coordinator.on_final_text = self._on_final_text
        self._coordinator.on_session_cancelled = self._on_session_cancelled

        # BLE 回调（asyncio 线程侧：协调器逻辑 + 经主桥转发 UI 更新）
        self._ble.on_connected = self._on_ble_connected
        self._ble.on_disconnected = self._on_ble_disconnected

    # ---- 生命周期 ----

    def start(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        self._setup_tray()
        self._floatball.load_pos(
            self._config.floatball_x, self._config.floatball_y,
            self._config.floatball_dock_edge, self._config.floatball_dock_y,
            self._config.floatball_dock_screen, self._config.floatball_dock_x,
        )
        self._floatball.show()
        self._coordinator.on_status("启动中…")

        # asyncio 事件循环运行在后台线程
        self._loop_thread = threading.Thread(target=self._run_loop, daemon=True)
        self._loop_thread.start()

        # 异步初始化
        asyncio.run_coroutine_threadsafe(self._init_async(), self._loop)

    def _run_loop(self):
        """后台线程：驱动 asyncio 事件循环"""
        asyncio.set_event_loop(self._loop)

        def _loop_exc_handler(loop, context):
            exc = context.get("exception")
            msg = context.get("message", "")
            logger.error("asyncio 异常: %s %s", msg, exc)
            try:
                import traceback
                with open("crash.log", "a", encoding="utf-8") as f:
                    f.write(f"[asyncio] {msg}\n")
                    if exc:
                        f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
                    else:
                        f.write(str(context) + "\n")
            except Exception:
                pass

        self._loop.set_exception_handler(_loop_exc_handler)
        self._loop.run_forever()

    async def _init_async(self):
        """异步初始化（后台执行，不阻塞）"""
        await self._coordinator.start()
        if self._config.paired_device_ids:
            # 先直连上次的地址，不行再扫
            # 记录到 _reconnect_task，避免启动重连与断线触发的重连并发跑两份
            self._reconnect_task = asyncio.run_coroutine_threadsafe(
                self._auto_reconnect(), self._loop)

    def shutdown(self):
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._loop_thread:
                self._loop_thread.join(timeout=3)
            self._loop.close()
        # 退出时恢复暂存的旧剪贴板内容
        try:
            from .input_injector import restore_clipboard
            restore_clipboard()
        except Exception:
            logger.debug("恢复剪贴板失败", exc_info=True)

    # ---- 系统托盘 ----

    def _setup_tray(self):
        self._tray_menu = QMenu()

        status_action = self._tray_menu.addAction("状态: 启动中")
        status_action.setEnabled(False)
        self._status_action = status_action

        self._tray_menu.addSeparator()

        devices_menu = self._tray_menu.addMenu("设备")
        scan_action = devices_menu.addAction("扫描配对…")
        scan_action.triggered.connect(self._show_pairing)
        devices_menu.addSeparator()
        switch_menu = devices_menu.addMenu("切换设备")
        for dev_id in self._config.paired_device_ids:
            act = switch_menu.addAction(dev_id)
            act.triggered.connect(lambda checked=False, did=dev_id: self._switch_device(did))
        self._devices_menu = devices_menu
        self._switch_menu = switch_menu

        self._tray_menu.addSeparator()

        settings_action = self._tray_menu.addAction("设置")
        settings_action.triggered.connect(self._show_settings)

        about_action = self._tray_menu.addAction("关于")
        about_action.triggered.connect(self._show_about)

        self._tray_menu.addSeparator()

        quit_action = self._tray_menu.addAction("退出")
        quit_action.triggered.connect(self._quit)

        # 创建麦克风图标 (16x16)
        icon = self._make_icon()
        self._tray = QSystemTrayIcon(icon, self._qapp.activeWindow())
        self._tray.setContextMenu(self._tray_menu)
        self._tray.setToolTip("Voice Cube")
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    @staticmethod
    def _make_icon() -> QIcon:
        """绘制麦克风托盘图标（深色背景 + 白色符号，确保可见）"""
        pm = QPixmap(22, 22)
        pm.fill(QColor(0x20, 0x80, 0xC0))  # 蓝色背景
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255), 2))
        # 简化麦克风
        p.drawEllipse(8, 3, 6, 6)       # 话筒头
        p.drawRect(7, 10, 8, 6)          # 话筒身
        p.drawLine(11, 16, 11, 19)      # 底座
        p.drawLine(7, 19, 15, 19)       # 底座横线
        p.end()
        return QIcon(pm)

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.DoubleClick:
            self._show_settings()

    # ---- 操作 ----

    def _switch_device(self, device_id: str):
        """切换到指定已配对设备：取消自动重连 → 扫描 → 连接"""
        # 取消正在运行的自动重连，防止并发冲突
        old_task = getattr(self, "_reconnect_task", None)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        self._reconnect_task = None
        self._switching_device = True

        async def _do_switch():
            try:
                devices = await self._ble.scan(5.0)
                target = None
                for d in devices:
                    name = d.get("name", "") or ""
                    addr = d.get("address", "")
                    dev_id = self._device_id_of(name, addr)
                    if dev_id == device_id:
                        target = d
                        break
                if target is None:
                    logger.error("未找到设备 %s（请确认已开机并在语音输入模式）", device_id)
                    self._coordinator.on_status("设备未找到")
                    return
                self._config.last_connected_address = target["address"]
                self._config.last_connected_name = target.get("name", "")
                self._config.save()
                if self._ble.is_connected:
                    await self._ble.disconnect()
                self._coordinator.on_status("连接中…")
                await self._ble.connect(target["address"], self._config.last_connected_name)
                if not self._ble.is_connected:
                    self._coordinator.on_status("连接失败")
                else:
                    logger.info("已切换到设备 %s", self._config.last_connected_name)
            except asyncio.CancelledError:
                logger.debug("设备切换被取消")
                raise
            finally:
                self._switching_device = False

        asyncio.run_coroutine_threadsafe(_do_switch(), self._loop)

    def _show_pairing(self):
        dialog = PairingDialog(self._qapp.activeWindow())
        if dialog.exec() and dialog.selected_address:
            addr = dialog.selected_address
            name = dialog.selected_name
            device_id = self._device_id_of(name, addr)
            if device_id not in self._config.paired_device_ids:
                self._config.paired_device_ids.append(device_id)
                self._config.save()

            self._coordinator.on_status("连接中…")

            async def connect():
                await self._ble.connect(addr, name)
                if not self._ble.is_connected:
                    self._coordinator.on_status("连接失败")

            asyncio.run_coroutine_threadsafe(connect(), self._loop)

    def _show_settings(self):
        dialog = SettingsDialog(self._config, self._qapp.activeWindow())
        if dialog.exec() and dialog.changed:
            self._coordinator.paste_on_final = self._config.paste_on_final
            self._coordinator.configure_translation(
                enabled=self._config.enable_translation,
                api_key=self._config.llm_api_key,
                base_url=self._config.llm_base_url,
                model=self._config.llm_model,
                target_language=self._config.translation_target,
                style=self._config.translation_style,
                extra_requirements=self._config.translation_extra,
            )
            # 成稿设置热生效（无需重启，下一次识别即生效）
            self._coordinator.set_auto_polish(
                enabled=self._config.enable_auto_polish,
                prompt=self._config.auto_polish_prompt,
                timeout=self._config.auto_polish_timeout,
            )
            # 按钮显隐：由独立的「显示成稿按钮」开关控制
            self._floatball.set_polish_enabled(self._config.show_polish_button)
            self._floatball.set_translate_enabled(self._config.enable_translation)
            # 色系热生效
            self._floatball.set_theme(self._config.floatball_theme)

    def _show_about(self):
        QMessageBox.about(
            self._qapp.activeWindow(),
            "关于 VoiceStick",
            "VoiceStick Windows 桌面端 (Python 重写版)\n\n"
            "将 AtomS3R 语音速记助手识别的文字自动粘贴到当前窗口。\n\n"
            "协议: MIT"
        )

    def _quit(self):
        self._tray.hide()
        self.shutdown()
        self._qapp.quit()

    # ---- 回调 ----

    def _on_status(self, status: str):
        self._last_status_text = status
        self._status_action.setText(f"状态: {status}")
        self._tray.setToolTip(f"Voice Cube — {status}")
        self._floatball.set_status(status)
        # "已复制" 状态 1 秒后自动恢复 "就绪"（替代 coordinator 中阻塞的 asyncio.sleep）
        # 带「（已润色）」后缀的变体同样适用 —— 用 startswith 而非等值比较。
        # 只在状态仍是本次“已复制”时才复位，避免把 1 秒内新开始的录音/识别状态错误覆盖掉。
        if status.startswith("已复制"):
            QTimer.singleShot(
                1000, lambda: self._on_status("就绪")
                if getattr(self, "_last_status_text", "") == status else None)

    def _on_partial_text(self, text: str):
        self._floatball.set_partial_text(text)

    def _on_final_text(self, text: str):
        self._floatball.set_final_text(text)

    def _on_session_cancelled(self):
        """会话被取消（右键清除）：清空悬浮球文字"""
        self._floatball.clear_text()

    def _cancel_active_session(self):
        """悬浮球「清除」按钮：同步取消在途识别/成稿并通知手表回待机"""
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._coordinator.cancel_active)
        except Exception:
            pass

    def _on_ble_connected(self, device_name: str):
        """BLE 连接回调 — asyncio 线程。仅做非 Qt 逻辑，UI 经主桥转发"""
        # 先执行 coordinator 的逻辑（重置 _recording、启动保活等）
        if self._coord_on_connected:
            self._coord_on_connected()
        # 持久化上次连接的设备，重启后可直接重连
        self._config.last_connected_address = self._ble._last_address
        self._config.last_connected_name = self._ble._device_name
        self._config.save()
        # UI 更新排队到主线程
        self._main_bridge.connected_signal.emit(device_name)

    def _on_ble_connected_ui(self, device_name: str):
        """主线程：连接后的 UI 更新"""
        self._status_action.setText(f"已连接: {device_name}")
        self._tray.setToolTip(f"Voice Cube — {device_name}")
        self._floatball.set_connected(True)

    def _on_ble_disconnected(self):
        """BLE 断开回调 — asyncio 线程。仅做非 Qt 逻辑，UI 经主桥转发"""
        if self._coord_on_disconnected:
            self._coord_on_disconnected()
        # UI 更新排队到主线程
        self._main_bridge.disconnected_signal.emit()
        # 切换设备时由 _do_switch 负责连接，不触发自动重连
        if self._switching_device:
            return
        self._schedule_reconnect()

    def _on_ble_disconnected_ui(self):
        """主线程：断开后的 UI 更新"""
        self._status_action.setText("状态: 已断开（重连中…）")
        self._floatball.set_connected(False)

    def _polish_text(self, text: str):
        """同步包装：手动「成稿」按钮（通过后台事件循环）

        走 Coordinator.polish_text —— 与自动成稿同一套提示词/参数/分句，
        这样自动成稿失败后手动补救才拿得到等价结果。
        """
        import asyncio
        from .llm_translation_client import LLMTranslationResult
        if not self._coordinator._translator.is_configured:
            return LLMTranslationResult("", error="LLM 未配置（设置中填写 API Key）")
        fut = asyncio.run_coroutine_threadsafe(
            self._coordinator.polish_text(text), self._loop)
        try:
            return fut.result(timeout=15)
        except Exception as e:
            logger.error("成稿调用异常: %s", e)
            return LLMTranslationResult("", error=f"成稿失败: {e}")

    def _translate_text(self, text: str):
        """同步包装：调用 LLM 翻译（通过后台事件循环）"""
        import asyncio
        from .llm_translation_client import LLMTranslationResult
        if not self._coordinator._translator.is_configured:
            return LLMTranslationResult("", error="LLM 未配置（设置中填写 API Key）")
        fut = asyncio.run_coroutine_threadsafe(
            self._coordinator._translator.translate(text), self._loop)
        try:
            return fut.result(timeout=15)
        except Exception as e:
            logger.error("翻译调用异常: %s", e)
            return LLMTranslationResult("", error=f"翻译失败: {e}")

    def _save_floatball_pos(self):
        x, y, edge, dock_y, dock_screen, dock_x = self._floatball.save_state()
        self._config.floatball_x = x
        self._config.floatball_y = y
        self._config.floatball_dock_edge = edge
        self._config.floatball_dock_y = dock_y
        self._config.floatball_dock_screen = dock_screen
        self._config.floatball_dock_x = dock_x
        self._config.save()


    @staticmethod
    def _device_id_of(name: str, address: str) -> str:
        """设备 ID：VS-/VC- 前缀取 name[3:]，否则取地址后 4 位（与配对/配置保持一致）"""
        name = name or ""
        if name.startswith(("VS-", "VC-")):
            return name[3:]
        return (address or "").replace(":", "")[-4:]

    async def _find_paired_device(self, timeout=None):
        """等待任一已配对设备广播出现（事件驱动：出现即返回，不等整段扫描窗口）"""
        paired = set(self._config.paired_device_ids)
        if not paired:
            return None

        def _match(d):
            return self._device_id_of(d.get("name", ""), d.get("address", "")) in paired

        if hasattr(self._ble, "scan_until"):
            return await self._ble.scan_until(_match, timeout=timeout)
        # 兼容不提供 scan_until 的旧实现/测试桩
        devices = await self._ble.scan(timeout if timeout is not None else 3.0)
        for d in devices:
            if _match(d):
                return d
        return None

    async def _auto_reconnect(self):
        """断连后持续自动重连：2s 快速直连 → 事件驱动持续扫描（发现即连）。

        设备未广播时不再每次盲等 8s + 固定 3s 扫描 + 最长 10s 退避；
        手表一进入语音输入页并开始广播，通常 1~3 秒内即可连上。
        注意：此协程可能在外部被取消（_force_reconnect/_switch_device），
        必须用 try/except CancelledError 保证退出干净。
        """
        delay = 0.5
        first_direct = True
        try:
            while not self._ble.is_connected:
                if self._switching_device:
                    return
                addr = self._ble._last_address or self._config.last_connected_address
                name = self._ble._device_name or self._config.last_connected_name
                if not addr and not self._config.paired_device_ids:
                    return  # 没有可连的设备
                try:
                    # 快速直连：WinRT 下建链 + 服务发现通常要 1.5~3s，超时太短会
                    # 在链路已建立后误判失败，设备要等监督超时才重新广播。
                    if first_direct and addr:
                        await self._ble.connect(addr, name, timeout=8.0)
                        if self._ble.is_connected:
                            return
                    first_direct = False
                    if not self._switching_device and self._config.paired_device_ids:
                        found = await self._find_paired_device(timeout=60.0)
                        if found is not None and not self._switching_device:
                            dev = found.get("device")
                            if dev is not None:
                                await self._ble.connect(
                                    found["address"], found.get("name", ""),
                                    timeout=8.0, device=dev)
                            else:
                                await self._ble.connect(
                                    found["address"], found.get("name", ""), timeout=8.0)
                            if self._ble.is_connected:
                                return
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("自动重连本轮异常（将继续重试）: %s", e)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            logger.debug("自动重连被取消")
            raise

    def _schedule_reconnect(self, replace_current=False):
        """启动/复用自动重连任务（防止断连风暴产生多个并发循环）

        replace_current=True 用于在“当前任务自己结束前”安排下一轮
        （例如强制重连失败后），否则会被未完成的 _reconnect_task 挡住。
        """
        current = getattr(self, "_reconnect_task", None)
        if (not replace_current) and current is not None and not current.done():
            return
        self._reconnect_task = asyncio.run_coroutine_threadsafe(
            self._auto_reconnect(), self._loop)

    def _force_reconnect(self):
        """双击小球强制重连：取消当前重连任务，立即开始一轮新的扫描+连接"""
        old_task = getattr(self, "_reconnect_task", None)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        self._reconnect_task = None
        self._coordinator.on_status("重连中…")
        self._reconnect_task = asyncio.run_coroutine_threadsafe(
            self._force_reconnect_async(), self._loop)

    async def _force_reconnect_async(self):
        """立即强制扫描+连接，不等待退避"""
        try:
            if self._ble.is_connected:
                return
            addr = self._ble._last_address or self._config.last_connected_address
            name = self._ble._device_name or self._config.last_connected_name
            try:
                if addr:
                    await self._ble.connect(addr, name, timeout=8.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("强制重连直连异常: %s", e)
            if not self._ble.is_connected and self._config.paired_device_ids:
                await self._scan_and_connect(retries=2)
            if self._ble.is_connected:
                self._coordinator.on_status("已连接")
            else:
                self._coordinator.on_status("重连失败")
                self._schedule_reconnect(replace_current=True)
        except asyncio.CancelledError:
            logger.debug("强制重连被取消")
            raise
        except Exception as e:
            logger.warning("强制重连异常（转回后台自动重连）: %s", e)
            self._coordinator.on_status("重连失败")
            self._schedule_reconnect(replace_current=True)

    async def _scan_and_connect(self, retries=3):
        """扫描并连接已配对设备（事件驱动扫描；保留 retries 参数兼容旧调用）"""
        if self._ble.is_connected:
            return
        for _attempt in range(max(1, retries)):
            if self._ble.is_connected:
                return
            try:
                found = await self._find_paired_device(timeout=5.0)
            except asyncio.CancelledError:
                logger.debug("扫描连接被取消")
                raise
            except Exception as e:
                logger.warning("BLE 扫描失败（将继续重试）: %s", e)
                found = None
            if found is not None:
                dev = found.get("device")
                try:
                    if dev is not None:
                        await self._ble.connect(found["address"], found.get("name", ""),
                                                timeout=8.0, device=dev)
                    else:
                        await self._ble.connect(found["address"], found.get("name", ""))
                except asyncio.CancelledError:
                    logger.debug("扫描连接被取消")
                    raise
                except Exception as e:
                    logger.warning("BLE 连接异常: %s", e)
                if self._ble.is_connected:
                    return
            await asyncio.sleep(0.5)
