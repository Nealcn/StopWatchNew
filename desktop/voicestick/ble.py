"""BLE 客户端 — 扫描、连接、收发"""
import asyncio
import logging
from typing import Optional, Callable

import bleak
from bleak import BleakScanner, BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from .protocol import (
    SERVICE_UUID, AUDIO_TX_UUID, STATE_TX_UUID, CONTROL_RX_UUID,
    parse_audio_frame, parse_state_event, AudioFrame, StateEvent,
)

logger = logging.getLogger(__name__)


class BleClient:
    def __init__(self):
        self._client: Optional[BleakClient] = None
        self._device_id = ""
        self._device_name = ""
        self._last_address = ""
        self._audio_char = None
        self._state_char = None
        self._control_char = None
        self._connect_lock = asyncio.Lock()  # 防并发连接
        self._connect_cancel_event = asyncio.Event()  # 连接取消事件
        self._connected_notified = False  # 已对当前连接触发过 on_connected

        # 回调
        self.on_audio_frame: Optional[Callable[[AudioFrame], None]] = None
        self.on_state_event: Optional[Callable[[StateEvent], None]] = None
        self.on_connected: Optional[Callable[[], None]] = None
        self.on_disconnected: Optional[Callable[[], None]] = None
        self.on_error: Optional[Callable[[str], None]] = None

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def device_name(self) -> str:
        return self._device_name

    @staticmethod
    def _device_to_dict(d, adv=None) -> dict:
        """把 bleak 的 BLEDevice/AdvertisementData 转成统一 dict（附带 device 对象，
        后续 connect(device=...) 可直接复用，避免 WinRT 再扫一次）。"""
        name = getattr(d, 'name', None) or ''
        if not name and adv is not None:
            name = getattr(adv, 'local_name', None) or ''
        rssi = getattr(adv, 'rssi', None) if adv is not None else None
        if rssi is None:
            rssi = getattr(d, 'rssi', 0) or 0
        details = getattr(d, 'details', None) or {}
        manufacturer_data = {}
        if hasattr(d, 'manufacturer_data') and d.manufacturer_data:
            for mid, mdata in d.manufacturer_data.items():
                manufacturer_data[str(mid)] = mdata.hex()
        service_uuids = []
        if adv is not None:
            service_uuids = list(getattr(adv, 'service_uuids', None) or [])
        if not service_uuids and hasattr(d, 'service_uuids') and d.service_uuids:
            service_uuids = list(d.service_uuids)
        tx_power = getattr(adv, 'tx_power', None) if adv is not None else None
        if tx_power is None and isinstance(details, dict):
            tx_power = details.get('tx_power')
        platform_data = details.get('platform_data', {}) if isinstance(details, dict) else {}
        if not manufacturer_data and isinstance(platform_data, dict):
            manufacturer_data = platform_data.get('ManufacturerData', {}) or {}
        return {
            "address": d.address,
            "name": name,
            "rssi": rssi,
            "manufacturer_data": manufacturer_data,
            "service_uuids": service_uuids,
            "tx_power": tx_power,
            "device": d,
        }

    async def scan(self, timeout: float = 5.0) -> list[dict]:
        """扫描 BLE 设备，返回全部结果（配对对话框自行过滤）"""
        devices = []
        scanner = BleakScanner()

        async with scanner:
            await asyncio.sleep(timeout)

        discovered = scanner.discovered_devices
        if isinstance(discovered, dict):
            discovered = discovered.values()
        for d in discovered:
            info = self._device_to_dict(d)
            logger.debug("BLE扫描到: %s (%s) RSSI=%d adv=%s",
                         info["name"], info["address"], info["rssi"], info["manufacturer_data"])
            devices.append(info)
        logger.debug("BLE扫描完成: 发现 %d 个设备", len(devices))
        return devices

    async def scan_until(self, match_fn, timeout: Optional[float] = None) -> Optional[dict]:
        """事件驱动扫描：检测到 match_fn(info) 为真的设备立即返回（不等固定扫描窗口）。

        timeout=None 表示持续扫描直到匹配或被取消。
        """
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        def _on_detect(device, adv):
            if fut.done():
                return
            try:
                info = self._device_to_dict(device, adv)
                if match_fn(info):
                    fut.set_result(info)
            except Exception:
                pass

        scanner = BleakScanner(detection_callback=_on_detect)
        await scanner.start()
        try:
            if timeout is None:
                info = await fut
            else:
                try:
                    info = await asyncio.wait_for(fut, timeout)
                except asyncio.TimeoutError:
                    info = None
        finally:
            try:
                await scanner.stop()
            except Exception:
                pass
        return info

    async def connect(self, address: str, name: str = "", timeout: float = 15.0, device=None):
        """连接 BLE 设备。

        timeout: 连接/查找超时；device: 扫描得到的 BLEDevice（可选），
        传了就不再按地址重扫（WinRT 下 BleakClient(address) 会先 find_device_by_address）。
        """
        if self.is_connected:
            logger.info("BLE 已连接，跳过重复连接: %s", self._device_name)
            return
        if self._connect_lock.locked():
            logger.info("BLE 正在连接中，跳过: %s", name or address)
            return
        async with self._connect_lock:
            # 双检锁：拿到锁后可能已连上
            if self.is_connected:
                return
            self._connect_cancel_event.clear()
            self._last_address = address
            self._device_name = name
            device_id = name[3:] if name.startswith(("VS-", "VC-")) else address.replace(":", "")[-4:]
            self._device_id = device_id

            def _disconnect_callback(client):
                # 旧连接/未就绪连接（连接失败清理、显式 disconnect）的迟到回调
                # 不能把已经重连成功的新连接误判为断开
                if client is not self._client or not self._connected_notified:
                    logger.debug("忽略过期或未就绪连接的断开回调: %s", self._device_name)
                    return
                self._connected_notified = False
                logger.info("BLE 断开连接: %s", self._device_name)
                if self.on_disconnected:
                    self.on_disconnected()

            target = device if device is not None else address
            client = BleakClient(target, disconnected_callback=_disconnect_callback)
            self._client = client
            self._connected_notified = False
            self._audio_char = None
            self._state_char = None
            self._control_char = None

            async def _abort():
                """清理本次未完成/失败的连接：先摘引用再断开，避免触发掉线重连。"""
                if self._client is client:
                    self._audio_char = None
                    self._state_char = None
                    self._control_char = None
                    self._connected_notified = False
                    self._client = None
                try:
                    if client.is_connected:
                        await client.disconnect()
                except Exception:
                    logger.debug("清理失败连接时断开异常: %s", exc_info=True)

            try:
                await client.connect(timeout=timeout)
                logger.info("BLE 已连接: %s (%s)", self._device_name, address)

                # 发现服务和特征
                for service in client.services:
                    if service.uuid.lower() == SERVICE_UUID:
                        for char in service.characteristics:
                            cu = char.uuid.lower()
                            if cu == AUDIO_TX_UUID:
                                self._audio_char = char
                            elif cu == STATE_TX_UUID:
                                self._state_char = char
                            elif cu == CONTROL_RX_UUID:
                                self._control_char = char

                if not all([self._audio_char, self._state_char, self._control_char]):
                    missing = []
                    if not self._audio_char: missing.append("audio_tx")
                    if not self._state_char: missing.append("state_tx")
                    if not self._control_char: missing.append("control_rx")
                    err = f"缺少必要特征: {', '.join(missing)}"
                    logger.error(err)
                    if self.on_error:
                        self.on_error(err)
                    await _abort()
                    return

                # 订阅通知
                await client.start_notify(
                    self._audio_char.uuid,
                    self._on_audio_notify
                )
                await client.start_notify(
                    self._state_char.uuid,
                    self._on_state_notify
                )
            except asyncio.CancelledError:
                # 取消可能发生在建链、发现服务或订阅通知任一阶段；
                # 必须完整清理，否则会留下“已连接但未完成初始化”的僵尸连接。
                logger.warning("BLE 连接被取消: %s (%s)", self._device_name, address)
                await _abort()
                raise
            except Exception as e:
                logger.error("BLE 连接失败: %s", e)
                if self.on_error:
                    self.on_error(f"连接失败: {e}")
                await _abort()
                return

            logger.info("BLE 服务就绪: %s", self._device_name)
            self._connected_notified = True
            if self.on_connected:
                self.on_connected(self._device_name)

    async def _cleanup_client(self):
        """安全清理 _client 引用，不再持有即可被 GC 回收"""
        self._audio_char = None
        self._state_char = None
        self._control_char = None
        self._connected_notified = False
        self._client = None

    async def disconnect(self):
        # 先摘掉当前引用，再断开底层 client：
        # 主动断开的回调会被 stale 检查忽略，不应触发“掉线重连”流程
        client = self._client
        await self._cleanup_client()
        if client:
            try:
                if client.is_connected:
                    await client.disconnect()
            except Exception:
                pass

    async def send_control(self, data: bytes):
        """发送控制命令 (write without response)"""
        if not self._client or not self._client.is_connected or not self._control_char:
            logger.warning("无法发送控制命令：未连接")
            return
        try:
            await self._client.write_gatt_char(
                self._control_char.uuid, data, response=False
            )
        except Exception as e:
            logger.error("发送控制命令失败: %s", e)

    async def send_ui_state(self, state: str, text: str = ""):
        """发送 UI 状态到设备"""
        from .protocol import ui_state_payload
        payload = ui_state_payload(state, text)
        await self.send_control(payload)

    def _on_audio_notify(self, sender, data: bytearray):
        frame = parse_audio_frame(bytes(data))
        if not frame:
            logger.warning("音频帧解析失败: %d 字节, 头=%s", len(data), data[:8].hex())
            return
        logger.debug("音频帧: session=%d seq=%d flags=0x%x payload=%d字节",
                      frame.session_id, frame.seq, frame.flags, len(frame.payload))
        if self.on_audio_frame:
            self.on_audio_frame(frame)

    def _on_state_notify(self, sender, data: bytearray):
        logger.debug("收到状态通知: %d 字节: %s", len(data), bytes(data)[:120])
        event = parse_state_event(bytes(data))
        if event:
            logger.debug("解析为事件: %s button=%s", event.event, event.button)
            if self.on_state_event:
                self.on_state_event(event)
