#!/usr/bin/env python3
"""BLE 重连稳定性自检

覆盖：
- 断线自动重连遇到扫描异常（WinRT OSError: 找不到元素）后继续重试，不退出任务
- 单轮连接抛异常不会终止自动重连
- _scan_and_connect 内部多次尝试：扫描异常/连接失败后继续下一次
- 双击强制重连失败后会重新排上后台自动重连（replace_current）
- 过期/未就绪连接的断开回调不会把新连接误判为断开

用法：cd desktop && python verify_reconnect.py
"""
import asyncio
import os
import sys
import types
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---- stub bleak（避免依赖本机 WinRT 蓝牙栈）----
_bleak = types.ModuleType("bleak")
_bleak.__path__ = []
_bleak.BleakClient = object
_bleak.BleakScanner = object
sys.modules.setdefault("bleak", _bleak)
for _name in ("bleak.backends", "bleak.backends.device", "bleak.exc"):
    _mod = types.ModuleType(_name)
    _mod.__path__ = []
    sys.modules.setdefault(_name, _mod)
sys.modules["bleak.backends.device"].BLEDevice = object
sys.modules["bleak.exc"].BleakError = Exception

from voicestick import app as app_mod  # noqa: E402
from voicestick.app import VoiceStickApp  # noqa: E402
from voicestick.coordinator import Coordinator  # noqa: E402
from voicestick.protocol import StateEvent  # noqa: E402
from voicestick import ble as ble_mod  # noqa: E402
from voicestick.ble import BleClient  # noqa: E402
from voicestick.protocol import (  # noqa: E402
    SERVICE_UUID, AUDIO_TX_UUID, STATE_TX_UUID, CONTROL_RX_UUID,
)

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append((name, detail))
        print(f"  [FAIL] {name}  {detail}")


class _FastSleep:
    """把 app.py 里的 asyncio.sleep 换成不等待，测试秒级退避"""

    def __enter__(self):
        self._orig = asyncio.sleep

        async def _no_sleep(_delay, result=None):
            return result

        app_mod.asyncio.sleep = _no_sleep
        return self

    def __exit__(self, *exc):
        app_mod.asyncio.sleep = self._orig
        return False


def make_app(ble, paired=None, last_addr="", last_name=""):
    a = VoiceStickApp.__new__(VoiceStickApp)
    a._ble = ble
    a._switching_device = False
    a._config = SimpleNamespace(
        paired_device_ids=list(paired or []),
        last_connected_address=last_addr,
        last_connected_name=last_name,
    )
    return a


class FakeBleScanFlaky:
    """复现 crash.log：直连失败 → 第一次扫描抛 WinRT OSError → 下一轮扫描成功"""

    def __init__(self):
        self.is_connected = False
        self._last_address = "AA:BB:CC:DD:EE:FF"
        self._device_name = "VC-1234"
        self.connect_calls = []
        self.scan_calls = 0

    async def connect(self, address, name="", timeout=15.0):
        self.connect_calls.append((address, timeout))
        if address == "11:22:33:44:55:66":
            self.is_connected = True

    async def scan(self, timeout=5.0):
        self.scan_calls += 1
        if self.scan_calls == 1:
            raise OSError("[WinError -2147023728] 找不到元素。")
        return [{"address": "11:22:33:44:55:66", "name": "VC-1234"}]


class FakeBleConnectFlaky:
    """直连第一轮抛异常，第二轮成功；没有配对设备所以不走扫描"""

    def __init__(self):
        self.is_connected = False
        self._last_address = "AA:BB:CC:DD:EE:FF"
        self._device_name = "VC-9999"
        self.connect_calls = 0
        self.scan_calls = 0

    async def connect(self, address, name="", timeout=15.0):
        self.connect_calls += 1
        if self.connect_calls == 1:
            raise RuntimeError("WinRT transient failure")
        self.is_connected = True

    async def scan(self, timeout=5.0):
        self.scan_calls += 1
        return []


class FakeBleScanRetries:
    """单次 _scan_and_connect(retries=3) 内前两次扫描异常，第三次成功"""

    def __init__(self):
        self.is_connected = False
        self._last_address = ""
        self._device_name = "VC-4321"
        self.connect_calls = 0
        self.scan_calls = 0

    async def connect(self, address, name="", timeout=15.0):
        self.connect_calls += 1
        self.is_connected = True

    async def scan(self, timeout=5.0):
        self.scan_calls += 1
        if self.scan_calls < 3:
            raise OSError("[WinError -2147023728] 找不到元素。")
        return [{"address": "66:55:44:33:22:11", "name": "VC-4321"}]


class FakeBleNever:
    def __init__(self):
        self.is_connected = False
        self._last_address = "AA:BB:CC:DD:EE:FF"
        self._device_name = "VC-1234"
        self.scan_calls = 0
        self.connect_calls = 0

    async def connect(self, address, name="", timeout=15.0):
        self.connect_calls += 1

    async def scan(self, timeout=5.0):
        self.scan_calls += 1
        raise OSError("[WinError -2147023728] 找不到元素。")


def case_auto_reconnect_survives_scan_error():
    print("\n[用例] 自动重连遇到扫描 OSError 后继续重试并最终连上")
    ble = FakeBleScanFlaky()
    app = make_app(ble, paired=["1234"],
                   last_addr="AA:BB:CC:DD:EE:FF", last_name="VC-1234")
    with _FastSleep():
        asyncio.run(VoiceStickApp._auto_reconnect(app))
    check("扫描异常后自动重连任务没有退出并最终连上", ble.is_connected,
          f"connected={ble.is_connected} scans={ble.scan_calls}")
    check("第一次扫描异常后进入下一轮并成功匹配配对设备",
          ble.scan_calls == 2, f"scan_calls={ble.scan_calls}")
    check("直连超时 8s，扫描到后 8s 超时完成连接",
          ble.connect_calls == [("AA:BB:CC:DD:EE:FF", 8.0), ("11:22:33:44:55:66", 8.0)],
          f"connect_calls={ble.connect_calls}")


class FakeBleEventDriven:
    """事件驱动：scan_until 发现即返回设备对象，connect 直接复用 BLEDevice 不再重扫"""

    def __init__(self):
        self.is_connected = False
        self._last_address = "AA:BB:CC:DD:EE:FF"
        self._device_name = "VS-1234"
        self.connect_calls = []
        self.scan_until_calls = 0
        self.device_obj = object()

    async def connect(self, address, name="", timeout=15.0, device=None):
        self.connect_calls.append((address, timeout, device))
        if address == "11:22:33:44:55:66":
            self.is_connected = True

    async def scan_until(self, match_fn, timeout=None):
        self.scan_until_calls += 1
        info = {"address": "11:22:33:44:55:66", "name": "VS-1234", "device": self.device_obj}
        # 校验匹配函数能识别新命名 VS-XXXX
        if match_fn(info):
            return info
        return None


def case_event_driven_reconnect_fast():
    print("\n[用例] 事件驱动扫描：直连 8s 超时 → scan_until 发现即连并复用 device")
    ble = FakeBleEventDriven()
    app = make_app(ble, paired=["1234"],
                   last_addr="AA:BB:CC:DD:EE:FF", last_name="VS-1234")
    with _FastSleep():
        asyncio.run(VoiceStickApp._auto_reconnect(app))
    check("auto_reconnect 使用 scan_until 并连上",
          ble.is_connected and ble.scan_until_calls == 1,
          f"connected={ble.is_connected} scan_until={ble.scan_until_calls}")
    check("直连超时 8s，扫描回调复用 BLEDevice 连接",
          ble.connect_calls == [("AA:BB:CC:DD:EE:FF", 8.0, None),
                                ("11:22:33:44:55:66", 8.0, ble.device_obj)],
          f"connect_calls={ble.connect_calls}")
    check("设备 ID 解析兼容 VS-XXXX 新命名",
          VoiceStickApp._device_id_of("VS-1234", "11:22:33:44:55:66") == "1234"
          and VoiceStickApp._device_id_of("VSA4AA", "28:84:85:43:A4:AA") == "A4AA",
          "VS- 前缀与地址后 4 位回退")


def case_auto_reconnect_survives_connect_error():
    print("\n[用例] 直连抛异常不终止自动重连")
    ble = FakeBleConnectFlaky()
    app = make_app(ble, paired=[], last_addr="AA:BB:CC:DD:EE:FF",
                   last_name="VC-9999")
    with _FastSleep():
        asyncio.run(VoiceStickApp._auto_reconnect(app))
    check("首轮 connect 异常被吸收，下一轮连接成功",
          ble.is_connected and ble.connect_calls == 2 and ble.scan_calls == 0,
          f"connected={ble.is_connected} calls={ble.connect_calls} scans={ble.scan_calls}")


def case_scan_and_connect_retries_inside():
    print("\n[用例] _scan_and_connect 在单次调用内对扫描异常继续重试")
    ble = FakeBleScanRetries()
    app = make_app(ble, paired=["4321"])
    with _FastSleep():
        asyncio.run(VoiceStickApp._scan_and_connect(app, retries=3))
    check("前两次扫描异常后第三次扫描并连接成功",
          ble.is_connected and ble.scan_calls == 3 and ble.connect_calls == 1,
          f"connected={ble.is_connected} scans={ble.scan_calls} conn={ble.connect_calls}")


def case_force_reconnect_reschedules():
    print("\n[用例] 双击强制重连失败后重新排上后台自动重连")
    statuses = []
    ble = FakeBleNever()
    app = make_app(ble, paired=["1234"],
                   last_addr="AA:BB:CC:DD:EE:FF", last_name="VC-1234")
    app._coordinator = SimpleNamespace(on_status=statuses.append)
    scheduled = []
    app._schedule_reconnect = lambda replace_current=False: scheduled.append(
        replace_current)
    with _FastSleep():
        asyncio.run(VoiceStickApp._force_reconnect_async(app))
    check("强制重连扫描失败后给出“重连失败”状态",
          statuses == ["重连失败"], f"statuses={statuses}")
    check("强制重连失败后以 replace_current=True 重新排后台重连",
          scheduled == [True], f"scheduled={scheduled}")

    # 意外异常路径
    statuses.clear()
    scheduled.clear()
    ble2 = FakeBleNever()

    async def boom_scan(retries=2):
        raise RuntimeError("unexpected")

    app2 = make_app(ble2, paired=["1234"],
                    last_addr="AA:BB:CC:DD:EE:FF", last_name="VC-1234")
    app2._coordinator = SimpleNamespace(on_status=statuses.append)
    app2._scan_and_connect = boom_scan
    app2._schedule_reconnect = lambda replace_current=False: scheduled.append(
        replace_current)
    with _FastSleep():
        asyncio.run(VoiceStickApp._force_reconnect_async(app2))
    check("扫描/连接意外异常被捕获并转回后台自动重连",
          statuses == ["重连失败"] and scheduled == [True],
          f"statuses={statuses} scheduled={scheduled}")


def case_schedule_reconnect_gating():
    print("\n[用例] _schedule_reconnect 防并发与 replace_current 语义")
    app = make_app(FakeBleNever(), paired=["1234"])
    app._loop = object()

    class DummyFuture:
        def done(self):
            return False

    dummy = DummyFuture()
    app._reconnect_task = dummy
    created = []
    sentinel = object()
    orig_rct = app_mod.asyncio.run_coroutine_threadsafe

    def fake_rct(coro, loop):
        created.append(coro)
        coro.close()  # 不实际运行，避免 coroutine never awaited 警告
        return sentinel

    app_mod.asyncio.run_coroutine_threadsafe = fake_rct
    try:
        VoiceStickApp._schedule_reconnect(app)
        check("已有未完成重连任务时不重复启动",
              created == [] and app._reconnect_task is dummy,
              f"created={len(created)}")
        VoiceStickApp._schedule_reconnect(app, replace_current=True)
        check("replace_current=True 时允许替换未完成任务",
              len(created) == 1 and app._reconnect_task is sentinel,
              f"created={len(created)}")
    finally:
        app_mod.asyncio.run_coroutine_threadsafe = orig_rct


# ---- BleClient 过期回调测试 ----

class _FakeChar:
    def __init__(self, uuid):
        self.uuid = uuid


class _FakeService:
    def __init__(self, complete=True):
        self.uuid = SERVICE_UUID
        uuids = [AUDIO_TX_UUID, STATE_TX_UUID, CONTROL_RX_UUID]
        if not complete:
            uuids = uuids[:1]
        self.characteristics = [_FakeChar(u) for u in uuids]


class _FakeBleakClient:
    instances = []
    complete_services = True
    connect_gate = None
    notify_gate = None

    def __init__(self, address, disconnected_callback=None):
        self.address = address
        self._cb = disconnected_callback
        self.is_connected = False
        self.disconnected = False
        self.notified = []
        self.services = [_FakeService(self.complete_services)]
        _FakeBleakClient.instances.append(self)

    async def connect(self, timeout=15.0):
        if _FakeBleakClient.connect_gate is not None:
            await _FakeBleakClient.connect_gate.wait()
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False
        self.disconnected = True
        if self._cb:
            self._cb(self)

    async def start_notify(self, uuid, cb):
        if _FakeBleakClient.notify_gate is not None:
            await _FakeBleakClient.notify_gate.wait()
        self.notified.append(uuid)


def case_ble_stale_disconnect_callback():
    print("\n[用例] BLE 断开回调只认当前已就绪连接")
    orig = ble_mod.BleakClient
    ble_mod.BleakClient = _FakeBleakClient
    _FakeBleakClient.instances = []
    _FakeBleakClient.complete_services = True
    try:
        ble = BleClient()
        connected_events = []
        disconnected_events = []
        ble.on_connected = connected_events.append
        ble.on_disconnected = lambda: disconnected_events.append(1)

        async def scenario():
            await ble.connect("AA:BB:CC:DD:EE:FF", "VC-1234")
            old = ble._client
            check("首次连接成功并通知 on_connected",
                  ble.is_connected and len(connected_events) == 1)
            # 模拟真实掉线
            old.is_connected = False
            old._cb(old)
            check("当前已就绪连接掉线会触发一次 on_disconnected",
                  len(disconnected_events) == 1)
            # 重连建立新连接
            await ble.connect("AA:BB:CC:DD:EE:FF", "VC-1234")
            new = ble._client
            check("重连成功建立新连接",
                  new is not old and ble.is_connected and len(connected_events) == 2)
            # 旧连接迟到的断开回调不能影响新连接
            old._cb(old)
            check("旧连接迟到回调被忽略，新连接保持连接且不触发断开事件",
                  len(disconnected_events) == 1 and ble.is_connected)
            # 当前新连接自身掉线仍正常通知
            new.is_connected = False
            new._cb(new)
            check("新连接掉线仍正常触发 on_disconnected",
                  len(disconnected_events) == 2)

            # 主动 disconnect() 不应触发掉线重连事件
            await ble.connect("AA:BB:CC:DD:EE:FF", "VC-1234")
            before = len(disconnected_events)
            await ble.disconnect()
            check("主动断开不触发 on_disconnected，且状态为未连接",
                  len(disconnected_events) == before and not ble.is_connected,
                  f"disc={len(disconnected_events)} before={before} conn={ble.is_connected}")

            # 连接后服务不完整 → 内部显式断开清理，也不应触发掉线事件
            _FakeBleakClient.complete_services = False
            ble2 = BleClient()
            events2 = []
            ble2.on_connected = lambda n: events2.append(("conn", n))
            ble2.on_disconnected = lambda: events2.append(("disc", None))
            await ble2.connect("AA:BB:CC:DD:EE:FF", "VC-5678")
            check("服务发现不完整时不通知 on_connected、不触发 on_disconnected，连接已清理",
                  not ble2.is_connected and events2 == []
                  and ble2._connected_notified is False
                  and ble2._client is None,
                  f"events={events2} conn={ble2.is_connected} client={ble2._client}")
            _FakeBleakClient.complete_services = True

        asyncio.run(scenario())
    finally:
        ble_mod.BleakClient = orig
        _FakeBleakClient.complete_services = True


def case_ble_cancel_cleans_partial_connection():
    print("\n[用例] 连接/订阅阶段被取消时不留下僵尸连接")
    orig = ble_mod.BleakClient
    ble_mod.BleakClient = _FakeBleakClient
    _FakeBleakClient.instances = []
    _FakeBleakClient.complete_services = True
    try:
        async def scenario():
            # 1) 建链等待中被取消：清理引用、释放锁并重新抛出取消
            _FakeBleakClient.connect_gate = asyncio.Event()
            _FakeBleakClient.notify_gate = None
            ble = BleClient()
            events = []
            ble.on_connected = lambda n: events.append(("conn", n))
            ble.on_disconnected = lambda: events.append(("disc", None))
            task = asyncio.create_task(ble.connect("AA:BB:CC:DD:EE:FF", "VS-1234", timeout=8.0))
            await asyncio.sleep(0.02)
            check("建链中的 client 已挂到实例上", ble._client is not None and not task.done())
            task.cancel()
            cancelled = False
            try:
                await task
            except asyncio.CancelledError:
                cancelled = True
            check("建链阶段取消会向上抛出 CancelledError", cancelled)
            check("建链阶段取消后引用与锁已清理、不触发连接事件",
                  ble._client is None and not ble._connect_lock.locked() and events == [],
                  f"client={ble._client} locked={ble._connect_lock.locked()} events={events}")

            # 2) 订阅通知阶段被取消：必须断开底层 client，不能留下 is_connected=True 的僵尸
            _FakeBleakClient.connect_gate = None
            _FakeBleakClient.notify_gate = asyncio.Event()
            task2 = asyncio.create_task(ble.connect("AA:BB:CC:DD:EE:FF", "VS-1234", timeout=8.0))
            await asyncio.sleep(0.03)
            c = _FakeBleakClient.instances[-1]
            check("进入订阅阶段时底层 client 已连接",
                  c.is_connected and ble._client is c and not task2.done())
            task2.cancel()
            cancelled2 = False
            try:
                await task2
            except asyncio.CancelledError:
                cancelled2 = True
            check("订阅阶段取消会向上抛出 CancelledError", cancelled2)
            check("订阅阶段取消后底层连接已断开、引用清空且不触发事件",
                  c.disconnected and not c.is_connected and ble._client is None
                  and not ble._connect_lock.locked() and events == [],
                  f"disc={c.disconnected} conn={c.is_connected} client={ble._client} events={events}")

            # 3) 取消后可以正常重新连接
            _FakeBleakClient.notify_gate = None
            await ble.connect("AA:BB:CC:DD:EE:FF", "VS-1234", timeout=8.0)
            check("取消清理后可重新建立连接",
                  ble.is_connected and len(events) == 1 and events[0][0] == "conn",
                  f"connected={ble.is_connected} events={events}")
            await ble.disconnect()

        asyncio.run(scenario())
    finally:
        ble_mod.BleakClient = orig
        _FakeBleakClient.complete_services = True
        _FakeBleakClient.connect_gate = None
        _FakeBleakClient.notify_gate = None


class _StubAsrForSession:
    def __init__(self):
        self.on_partial = None
        self.on_final = None
        self.on_segment = None
        self.on_error = None
        self.started = 0
        self.stops = 0

    async def start_session(self):
        self.started += 1
        return True

    async def send_audio(self, data, is_last=False):
        pass

    async def stop_session(self):
        pass

    async def stop(self):
        self.stops += 1


class _StubBleForSession:
    def __init__(self):
        self.device_name = "VS-TEST"
        self.is_connected = True

    async def send_ui_state(self, state: str, text: str = ""):
        pass

    async def send_control(self, data: bytes):
        pass


def case_coordinator_new_session_recovers_stale_recording():
    print("\n[用例] 丢失 button_up 后下一轮新 session_id 能恢复桌面端状态")
    async def scenario():
        asr = _StubAsrForSession()
        coord = Coordinator(_StubBleForSession(), asr)
        statuses = []
        coord.on_status = statuses.append

        coord._handle_button_down(StateEvent(event="button_down", button="primary", session_id=77))
        await asyncio.sleep(0.02)
        check("首轮 button_down 进入录音态",
              coord._recording and coord._session_id == 77 and asr.started == 1)

        gen = coord._session_gen
        coord._handle_button_down(StateEvent(event="button_down", button="primary", session_id=77))
        check("同一 session_id 的重复 button_down 仍被忽略",
              coord._session_gen == gen and coord._session_id == 77)

        # 模拟上一轮 button_up/结束帧丢失，桌面仍 _recording=True，此时设备开始新会话 78
        coord._handle_button_down(StateEvent(event="button_down", button="primary", session_id=78))
        await asyncio.sleep(0.02)
        check("新 session_id 强制结束旧会话并开始新录音",
              coord._recording and coord._session_id == 78
              and coord._session_gen > gen and asr.stops >= 1,
              f"recording={coord._recording} sid={coord._session_id} gen={coord._session_gen} stops={asr.stops}")

        # 迟到的旧会话 button_up 不应结束新会话
        coord._handle_button_up(StateEvent(event="button_up", button="primary",
                                           duration_ms=1000, session_id=77))
        check("旧 session_id 的 button_up 被忽略，新会话仍处于录音态",
              coord._recording and coord._session_id == 78)

        coord._handle_button_up(StateEvent(event="button_up", button="primary",
                                           duration_ms=1000, session_id=78))
        check("当前 session_id 的 button_up 正常结束录音", not coord._recording)
        coord._handle_cancel_session()
        await asyncio.sleep(0.02)

    asyncio.run(scenario())


def main():
    case_auto_reconnect_survives_scan_error()
    case_event_driven_reconnect_fast()
    case_auto_reconnect_survives_connect_error()
    case_scan_and_connect_retries_inside()
    case_force_reconnect_reschedules()
    case_schedule_reconnect_gating()
    case_ble_stale_disconnect_callback()
    case_ble_cancel_cleans_partial_connection()
    case_coordinator_new_session_recovers_stale_recording()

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
