from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from collections.abc import Callable
from struct import pack, unpack

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakDBusError
from bleak_retry_connector import BLEAK_BACKOFF_TIME
from bleak_retry_connector import BLEAK_RETRY_EXCEPTIONS
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakError,
    BleakNotFoundError,
    establish_connection,
)
from Crypto.Cipher import AES

from .const import (
    CHARACTERISTIC_NOTIFY,
    CHARACTERISTIC_NOTIFY_FD50,
    CHARACTERISTIC_WRITE,
    CHARACTERISTIC_WRITE_FD50,
    GATT_MTU,
    MANUFACTURER_DATA_ID,
    RESPONSE_WAIT_TIMEOUT,
    SERVICE_UUID,
    TuyaBLECode,
    TuyaBLEDataPointType,
)
from .exceptions import (
    TuyaBLEDataCRCError,
    TuyaBLEDataFormatError,
    TuyaBLEDataLengthError,
    TuyaBLEDeviceError,
    TuyaBLEEnumValueError,
)
from .manager import AbstaractTuyaBLEDeviceManager, TuyaBLEDeviceCredentials

_LOGGER = logging.getLogger(__name__)


BLEAK_EXCEPTIONS = (*BLEAK_RETRY_EXCEPTIONS, OSError)


class TuyaBLEDataPoint:
    def __init__(
        self,
        owner: TuyaBLEDataPoints,
        id: int,
        timestamp: float,
        flags: int,
        type: TuyaBLEDataPointType,
        value: bytes | bool | int | str,
    ) -> None:
        self._owner = owner
        self._id = id
        self._value = value
        self._changed_by_device = False
        self._update_from_device(timestamp, flags, type, value)

    def _update_from_device(
        self,
        timestamp: float,
        flags: int,
        type: TuyaBLEDataPointType,
        value: bytes | bool | int | str,
    ) -> None:
        self._timestamp = timestamp
        self._flags = flags
        self._type = type
        self._changed_by_device = self._value != value
        self._value = value

    def _get_value(self) -> bytes:
        match self._type:
            case TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP:
                return self._value
            case TuyaBLEDataPointType.DT_BOOL:
                return pack(">B", 1 if self._value else 0)
            case TuyaBLEDataPointType.DT_VALUE:
                return pack(">i", self._value)
            case TuyaBLEDataPointType.DT_ENUM:
                if self._value > 0xFFFF:
                    return pack(">I", self._value)
                elif self._value > 0xFF:
                    return pack(">H", self._value)
                else:
                    return pack(">B", self._value)
            case TuyaBLEDataPointType.DT_STRING:
                return self._value.encode()

    @property
    def id(self) -> int:
        return self._id

    @property
    def timestamp(self) -> float:
        return self._timestamp

    @property
    def flags(self) -> int:
        return self._flags

    @property
    def type(self) -> TuyaBLEDataPointType:
        return self._type

    @property
    def value(self) -> bytes | bool | int | str:
        return self._value

    @property
    def changed_by_device(self) -> bool:
        return self._changed_by_device

    async def set_value(self, value: bytes | bool | int | str) -> None:
        match self._type:
            case TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP:
                self._value = bytes(value)
            case TuyaBLEDataPointType.DT_BOOL:
                self._value = bool(value)
            case TuyaBLEDataPointType.DT_VALUE:
                self._value = int(value)
            case TuyaBLEDataPointType.DT_ENUM:
                value = int(value)
                if value >= 0:
                    self._value = value
                else:
                    raise TuyaBLEEnumValueError()

            case TuyaBLEDataPointType.DT_STRING:
                self._value = str(value)

        self._changed_by_device = False
        await self._owner._update_from_user(self._id)


class TuyaBLEDataPoints:
    def __init__(self, owner: TuyaBLEDevice) -> None:
        self._owner = owner
        self._datapoints: dict[int, TuyaBLEDataPoint] = {}
        self._update_started: int = 0
        self._updated_datapoints: list[int] = []

    def __len__(self) -> int:
        return len(self._datapoints)

    def __getitem__(self, key: int) -> TuyaBLEDataPoint | None:
        return self._datapoints.get(key)

    def has_id(self, id: int, type: TuyaBLEDataPointType | None = None) -> bool:
        return (id in self._datapoints) and (
            (type is None) or (self._datapoints[id].type == type)
        )

    def get_or_create(
        self,
        id: int,
        type: TuyaBLEDataPointType,
        value: bytes | bool | int | str | None = None,
    ) -> TuyaBLEDataPoint:
        datapoint = self._datapoints.get(id)
        if datapoint:
            return datapoint
        datapoint = TuyaBLEDataPoint(self, id, time.time(), 0, type, value)
        self._datapoints[id] = datapoint
        return datapoint

    def begin_update(self) -> None:
        self._update_started += 1

    async def end_update(self) -> None:
        if self._update_started > 0:
            self._update_started -= 1
            if self._update_started == 0 and len(self._updated_datapoints) > 0:
                await self._owner._send_datapoints(self._updated_datapoints)
                self._updated_datapoints = []

    def _update_from_device(
        self,
        dp_id: int,
        timestamp: float,
        flags: int,
        type: TuyaBLEDataPointType,
        value: bytes | bool | int | str,
    ) -> None:
        dp = self._datapoints.get(dp_id)
        if dp:
            dp._update_from_device(timestamp, flags, type, value)
        else:
            self._datapoints[dp_id] = TuyaBLEDataPoint(
                self, dp_id, timestamp, flags, type, value
            )

    async def _update_from_user(self, dp_id: int) -> None:
        if self._update_started > 0:
            if dp_id in self._updated_datapoints:
                self._updated_datapoints.remove(dp_id)
            self._updated_datapoints.append(dp_id)
        else:
            await self._owner._send_datapoints([dp_id])


global_connect_lock = asyncio.Lock()

# Battery locks that sleep most of the time and only advertise briefly when
# woken. Connecting to them on a blind retry loop almost never lines up with
# the short window in which they accept a connection, so for these products
# each connect attempt waits for a fresh advertisement first.
ADVERTISEMENT_GATED_PRODUCTS = ("j3n6jw2y", "qymgyczo", "2ufqcqqi")
# Gated locks that do not hang up an idle link themselves. They accept a
# single BLE connection, so holding it locks out the phone app: release
# it shortly after each status read or command.
RELEASE_IDLE_LINK_PRODUCTS = ("qymgyczo",)
RELEASE_IDLE_LINK_SECONDS = 15
# An advertisement younger than this is treated as "device awake right now".
ADVERTISEMENT_FRESH_SECONDS = 5.0
# How long one connect attempt waits for the device to advertise.
ADVERTISEMENT_WAIT_SECONDS = 120.0
# The lock drops an idle BLE link after ~3 min. A link that has been silent
# longer than this is treated as possibly dead (e.g. a proxy lost it without
# telling Home Assistant) and is replaced before sending a command.
ON_DEMAND_STALE_SECONDS = 120.0
# How long to wait for the lock to answer a datapoint write before assuming
# the link is dead and retrying once on a fresh connection.
ON_DEMAND_REPLY_SECONDS = 6.0


class TuyaBLEDevice:
    def __init__(
        self,
        device_manager: AbstaractTuyaBLEDeviceManager,
        ble_device: BLEDevice,
        advertisement_data: AdvertisementData | None = None,
    ) -> None:
        """Init the TuyaBLE."""
        self._device_manager = device_manager
        self._device_info: TuyaBLEDeviceCredentials | None = None
        self._ble_device = ble_device
        self._advertisement_data = advertisement_data
        self._operation_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._client: BleakClientWithServiceCache | None = None
        self._expected_disconnect = False
        self._connected_callbacks: list[Callable[[], None]] = []
        self._callbacks: list[Callable[[list[TuyaBLEDataPoint]], None]] = []
        self._disconnected_callbacks: list[Callable[[], None]] = []
        self._current_seq_num = 1
        self._seq_num_lock = asyncio.Lock()

        self._characteristic_notify = CHARACTERISTIC_NOTIFY
        self._characteristic_write = CHARACTERISTIC_WRITE
        self._uses_fd50_channel = False

        self._is_bound = False
        self._flags = 0
        self._protocol_version = 2

        self._device_version: str = ""
        self._protocol_version_str: str = ""
        self._hardware_version: str = ""

        self._device_info: TuyaBLEDeviceCredentials | None = None

        self._auth_key: bytes | None = None
        self._local_key: bytes | None = None
        self._login_key: bytes | None = None
        self._session_key: bytes | None = None
        # MD5 input for the login/session keys: local_key[:6] normally,
        # local_key + sec_key for Tuya "new-security" devices.
        self._key_material: bytes | None = None
        self._login_flag: int = 4
        self._session_flag: int = 5

        self._is_paired = False

        self._input_buffer: bytearray | None = None
        self._input_expected_packet_num = 0
        self._input_expected_length = 0
        self._input_expected_responses: dict[int,
                                             asyncio.Future[int] | None] = {}
        # self._input_future: asyncio.Future[int] | None = None

        self._datapoints = TuyaBLEDataPoints(self)

        # Monotonic time of the last advertisement seen, and an event set on
        # every new one (used to time connects to sleepy devices).
        self._last_advertisement_time = 0.0
        self._advertisement_event = asyncio.Event()
        # Monotonic time of the last packet / datapoint report received.
        self._last_rx_time = 0.0
        self._last_dp_time = 0.0
        # Optional: returns the monotonic time Home Assistant last heard this
        # device. HA skips advertisement callbacks when only the RSSI changed,
        # so the callback alone can miss a repeated (identical) advertisement.
        self._last_seen_provider: Callable[[], float | None] | None = None

    def set_last_seen_provider(
        self, provider: Callable[[], float | None] | None
    ) -> None:
        """Set a callable returning when the device was last heard."""
        self._last_seen_provider = provider

    def _seconds_since_advertisement(self) -> float:
        last = self._last_advertisement_time
        if self._last_seen_provider is not None:
            try:
                seen = self._last_seen_provider()
            except Exception:  # pragma: no cover - defensive
                seen = None
            if seen is not None and seen > last:
                last = seen
        return time.monotonic() - last

    def set_ble_device_and_advertisement_data(
        self, ble_device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        """Set the ble device."""
        self._ble_device = ble_device
        self._advertisement_data = advertisement_data
        self._last_advertisement_time = time.monotonic()
        self._advertisement_event.set()

    @property
    def releases_idle_link(self) -> bool:
        """Return True if the link should be dropped soon after use."""
        return self.product_id in RELEASE_IDLE_LINK_PRODUCTS

    def release_idle_link_soon(self) -> None:
        """Linger briefly for late reports, then free the connection."""
        if self.releases_idle_link:
            asyncio.create_task(
                self.linger_connected(RELEASE_IDLE_LINK_SECONDS)
            )

    @property
    def is_advertisement_gated(self) -> bool:
        """Return true if connects must wait for a fresh advertisement."""
        return self.product_id in ADVERTISEMENT_GATED_PRODUCTS

    async def wait_for_advertisement(self, timeout: float) -> bool:
        """Wait until the device has just advertised (i.e. is awake).

        Returns immediately if an advertisement arrived within the last
        ADVERTISEMENT_FRESH_SECONDS, otherwise waits up to `timeout` seconds
        for the next one. Returns False on timeout.
        """
        deadline = time.monotonic() + timeout
        while True:
            if self._seconds_since_advertisement() <= ADVERTISEMENT_FRESH_SECONDS:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._advertisement_event.clear()
            try:
                # Wake on a callback, or re-check HA's history twice a second.
                await asyncio.wait_for(
                    self._advertisement_event.wait(), min(0.5, remaining)
                )
            except asyncio.TimeoutError:
                pass

    async def initialize(self) -> None:
        _LOGGER.debug("%s: Initializing", self.address)
        if await self._update_device_info():
            self._decode_advertisement_data()
            
    def _build_pairing_request(self) -> bytes:
        result = bytearray()

        result += self._device_info.uuid.encode()
        result += self._local_key
        result += self._device_info.device_id.encode()
        for _ in range(44 - len(result)):
            result += b"\x00"

        return result

    async def pair(self) -> None:
        """
        _LOGGER.debug("%s: Sending pairing request: %s",
            self.address, data.hex()
        )
        """
        await self._send_packet(
            TuyaBLECode.FUN_SENDER_PAIR, self._build_pairing_request()
        )

    async def update(self) -> None:
        _LOGGER.debug("%s: Updating", self.address)
        await self._send_packet(TuyaBLECode.FUN_SENDER_DEVICE_STATUS, bytes())

    async def _update_device_info(self) -> bool:
        if self._device_info is None:
            if self._device_manager:
                self._device_info = await self._device_manager.get_device_credentials(
                    self._ble_device.address, False
                )
            if self._device_info:
                self._local_key = self._device_info.local_key[:6].encode()
                sec_key = self._device_info.sec_key
                if sec_key:
                    # Tuya "new-security" devices (security flags 0x0E/0x0F):
                    # keys derive from the full local_key plus the per-device
                    # sec_key, which only the Tuya mobile API returns.
                    self._key_material = (
                        self._device_info.local_key + sec_key
                    ).encode()
                    self._login_flag = 14
                    self._session_flag = 15
                else:
                    self._key_material = self._local_key
                    self._login_flag = 4
                    self._session_flag = 5
                self._login_key = hashlib.md5(self._key_material).digest()

        return self._device_info is not None

    def _decode_advertisement_data(self) -> None:
        raw_product_id: bytes | None = None
        # raw_product_key: bytes | None = None
        raw_uuid: bytes | None = None
        if self._advertisement_data:
            if self._advertisement_data.service_data:
                service_data = self._advertisement_data.service_data.get(
                    SERVICE_UUID)
                if service_data and len(service_data) > 1:
                    match service_data[0]:
                        case 0:
                            raw_product_id = service_data[1:]
                        # case 1:
                        #    raw_product_key = service_data[1:]

            if self._advertisement_data.manufacturer_data:
                manufacturer_data = self._advertisement_data.manufacturer_data.get(
                    MANUFACTURER_DATA_ID
                )
                if manufacturer_data and len(manufacturer_data) > 6:
                    self._is_bound = (manufacturer_data[0] & 0x80) != 0
                    self._protocol_version = manufacturer_data[1]
                    raw_uuid = manufacturer_data[6:]
                    if raw_product_id:
                        key = hashlib.md5(raw_product_id).digest()
                        cipher = AES.new(key, AES.MODE_CBC, key)
                        raw_uuid = cipher.decrypt(raw_uuid)
                        self._uuid = raw_uuid.decode("utf-8")

    @property
    def address(self) -> str:
        """Return the address."""
        return self._ble_device.address

    @property
    def name(self) -> str:
        """Get the name of the device."""
        if self._device_info:
            return self._device_info.device_name
        else:
            return self._ble_device.name or self._ble_device.address

    @property
    def rssi(self) -> int | None:
        """Get the rssi of the device."""
        if self._advertisement_data:
            return self._advertisement_data.rssi
        return None

    @property
    def uuid(self) -> str:
        if self._device_info is not None:
            return self._device_info.uuid
        else:
            return ""

    @property
    def local_key(self) -> str:
        if self._device_info is not None:
            return self._device_info.local_key
        else:
            return ""

    @property
    def category(self) -> str:
        if self._device_info is not None:
            return self._device_info.category
        else:
            return ""

    @property
    def device_id(self) -> str:
        if self._device_info is not None:
            return self._device_info.device_id
        else:
            return ""

    @property
    def product_id(self) -> str:
        if self._device_info is not None:
            return self._device_info.product_id
        else:
            return ""

    @property
    def product_model(self) -> str:
        if self._device_info is not None:
            return self._device_info.product_model
        else:
            return ""

    @property
    def product_name(self) -> str:
        if self._device_info is not None:
            return self._device_info.product_name
        else:
            return ""

    @property
    def ble_unlock_check(self) -> str:
        if self._device_info is not None and self._device_info.ble_unlock_check:
            return self._device_info.ble_unlock_check
        else:
            return ""

    @property
    def device_version(self) -> str:
        return self._device_version

    @property
    def hardware_version(self) -> str:
        return self._hardware_version

    @property
    def protocol_version(self) -> str:
        return self._protocol_version_str

    @property
    def datapoints(self) -> TuyaBLEDataPoints:
        """Get datapoints exposed by device."""
        return self._datapoints

    def get_or_create_datapoint(
        self,
        id: int,
        type: TuyaBLEDataPointType,
        value: bytes | bool | int | str | None = None,
    ) -> TuyaBLEDataPoint:
        """Get datapoints exposed by device."""

    def _fire_connected_callbacks(self) -> None:
        """Fire the callbacks."""
        for callback in self._connected_callbacks:
            callback()

    def register_connected_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a callback to be called when device disconnected."""

        def unregister_callback() -> None:
            self._connected_callbacks.remove(callback)

        self._connected_callbacks.append(callback)
        return unregister_callback

    def _fire_callbacks(self, datapoints: list[TuyaBLEDataPoint]) -> None:
        """Fire the callbacks."""
        if datapoints:
            self._last_dp_time = time.monotonic()
        for callback in self._callbacks:
            callback(datapoints)

    def register_callback(
        self,
        callback: Callable[[list[TuyaBLEDataPoint]], None],
    ) -> Callable[[], None]:
        """Register a callback to be called when the state changes."""

        def unregister_callback() -> None:
            self._callbacks.remove(callback)

        self._callbacks.append(callback)
        return unregister_callback

    def _fire_disconnected_callbacks(self) -> None:
        """Fire the callbacks."""
        for callback in self._disconnected_callbacks:
            callback()

    def register_disconnected_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a callback to be called when device disconnected."""

        def unregister_callback() -> None:
            self._disconnected_callbacks.remove(callback)

        self._disconnected_callbacks.append(callback)
        return unregister_callback

    async def start(self):
        """Start the TuyaBLE."""
        _LOGGER.debug("%s: Starting...", self.address)
        # await self._send_packet()

    async def stop(self) -> None:
        """Stop the TuyaBLE."""
        _LOGGER.debug("%s: Stop", self.address)
        await self._execute_disconnect()

    def _disconnected(self, client: BleakClientWithServiceCache) -> None:
        """Disconnected callback."""
        was_paired = self._is_paired
        self._is_paired = False
        self._fire_disconnected_callbacks()
        if self._expected_disconnect:
            _LOGGER.debug(
                "%s: Disconnected from device; RSSI: %s",
                self.address,
                self.rssi,
            )
            return
        self._client = None
        _LOGGER.debug(
            "%s: Device unexpectedly disconnected; RSSI: %s",
            self.address,
            self.rssi,
        )
        if was_paired and self.is_advertisement_gated:
            # On-demand device: the lock hangs up idle links by design.
            # Reconnecting would loop forever, drain its battery, hold a
            # proxy slot and lock out the phone app. Connect on next use.
            _LOGGER.debug(
                "%s: Disconnected (on-demand device, not reconnecting)",
                self.address,
            )
            return
        if was_paired:
            _LOGGER.debug(
                "%s: Scheduling reconnect; RSSI: %s",
                self.address,
                self.rssi,
            )
            asyncio.create_task(self._reconnect())

    async def soft_disconnect(self) -> None:
        """Drop the current link without disabling future connects
        (unlike stop(), which sets _expected_disconnect for good)."""
        client = self._client
        self._client = None
        self._is_paired = False
        self._clean_input()
        async with self._seq_num_lock:
            self._current_seq_num = 1
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 10)
            except Exception:  # noqa: BLE001 - link may already be dead
                _LOGGER.debug("%s: soft disconnect error", self.address,
                              exc_info=True)

    async def _wait_for_dp_after(self, since: float, timeout: float) -> bool:
        """Wait until the device reports any datapoint after `since`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._last_dp_time > since:
                return True
            await asyncio.sleep(0.1)
        return self._last_dp_time > since

    def _disconnect(self) -> None:
        """Disconnect from device."""
        asyncio.create_task(self._execute_timed_disconnect())

    async def _execute_timed_disconnect(self) -> None:
        """Execute timed disconnection."""
        _LOGGER.debug(
            "%s: Disconnecting",
            self.address,
        )
        await self._execute_disconnect()

    async def _execute_disconnect(self) -> None:
        """Execute disconnection."""
        async with self._connect_lock:
            client = self._client
            self._expected_disconnect = True
            self._client = None
            if client and client.is_connected:
                await client.stop_notify(self._characteristic_notify)
                await client.disconnect()
        async with self._seq_num_lock:
            self._current_seq_num = 1

    def _select_characteristics(self, client: BleakClientWithServiceCache) -> None:
        """Select the GATT channel actually exposed by the device."""
        if client.services.get_characteristic(CHARACTERISTIC_NOTIFY):
            self._characteristic_notify = CHARACTERISTIC_NOTIFY
            self._characteristic_write = CHARACTERISTIC_WRITE
        elif client.services.get_characteristic(CHARACTERISTIC_NOTIFY_FD50):
            _LOGGER.debug(
                "%s: legacy characteristics not present,"
                " using FD50 GATT channel",
                self.address,
            )
            self._characteristic_notify = CHARACTERISTIC_NOTIFY_FD50
            self._characteristic_write = CHARACTERISTIC_WRITE_FD50
            self._uses_fd50_channel = True

    async def _ensure_connected(self) -> None:
        """Ensure connection to device is established."""
        global global_connect_lock
        if self._expected_disconnect:
            return
        if (
            self.is_advertisement_gated
            and self._client is not None
            and not self._connect_lock.locked()
            and time.monotonic() - self._last_rx_time > ON_DEMAND_STALE_SECONDS
        ):
            _LOGGER.debug(
                "%s: Link silent for %.0fs; replacing it before use",
                self.address,
                time.monotonic() - self._last_rx_time,
            )
            await self.soft_disconnect()
        if self._connect_lock.locked():
            _LOGGER.debug(
                "%s: Connection already in progress,"
                " waiting for it to complete; RSSI: %s",
                self.address,
                self.rssi,
            )
        if self._client and self._client.is_connected and self._is_paired:
            return
        async with self._connect_lock:
            # Check again while holding the lock
            await asyncio.sleep(0.01)
            if self._client and self._client.is_connected and self._is_paired:
                return
            # Each gated attempt can wait ADVERTISEMENT_WAIT_SECONDS, so a
            # handful of attempts already covers several minutes.
            attempts_count = 4 if self.is_advertisement_gated else 100
            while attempts_count > 0:
                attempts_count -= 1
                if attempts_count == 0:
                    _LOGGER.error(
                        "%s: Connecting, all attempts failed; RSSI: %s",
                        self.address,
                        self.rssi,
                    )
                    raise BleakNotFoundError()
                if self.is_advertisement_gated:
                    # Do not hold global_connect_lock while waiting, so other
                    # devices can still connect in the meantime.
                    _LOGGER.debug(
                        "%s: Waiting up to %ss for the device to advertise",
                        self.address,
                        ADVERTISEMENT_WAIT_SECONDS,
                    )
                    if not await self.wait_for_advertisement(
                        ADVERTISEMENT_WAIT_SECONDS
                    ):
                        _LOGGER.debug(
                            "%s: No advertisement within %ss; device asleep"
                            " or out of range",
                            self.address,
                            ADVERTISEMENT_WAIT_SECONDS,
                        )
                        continue
                try:
                    async with global_connect_lock:
                        _LOGGER.debug(
                            "%s: Connecting; RSSI: %s", self.address, self.rssi
                        )
                        client = await establish_connection(
                            BleakClientWithServiceCache,
                            self._ble_device,
                            self.address,
                            self._disconnected,
                            use_services_cache=True,
                            ble_device_callback=lambda: self._ble_device,
                        )
                except BleakNotFoundError:
                    _LOGGER.error(
                        "%s: device not found, not in range, or poor RSSI: %s",
                        self.address,
                        self.rssi,
                        exc_info=True,
                    )
                    continue
                except BLEAK_EXCEPTIONS:
                    _LOGGER.debug(
                        "%s: communication failed", self.address, exc_info=True
                    )
                    continue
                except Exception:
                    _LOGGER.debug("%s: unexpected error",
                                  self.address, exc_info=True)
                    continue

                if client and client.is_connected:
                    _LOGGER.debug("%s: Connected; RSSI: %s",
                                  self.address, self.rssi)
                    self._client = client
                    self._select_characteristics(client)
                    try:
                        await self._client.start_notify(
                            self._characteristic_notify,
                            self._notification_handler,
                            bluez={"use_start_notify": True},
                        )
                    except Exception:  # [BLEAK_EXCEPTIONS, BleakNotFoundError]:
                        self._client = None
                        _LOGGER.error("%s: starting notifications failed",
                                      self.address, exc_info=True)
                        continue
                else:
                    continue

                if self._client and self._client.is_connected:
                    _LOGGER.debug(
                        "%s: Sending device info request", self.address)
                    try:
                        # Any device negotiating the FD50 GATT channel needs the
                        # same TuyaOS device-info handshake as hc7n0urm/ikphogdj.
                        device_info_payload = (
                            b"\x00\xf3"
                            if (
                                self.product_id in ("hc7n0urm", "ikphogdj")
                                or self._uses_fd50_channel
                            )
                            else bytes(0)
                        )
                        if not await self._send_packet_while_connected(
                            TuyaBLECode.FUN_SENDER_DEVICE_INFO,
                            device_info_payload,
                            0,
                            True,
                        ):
                            self._client = None
                            _LOGGER.error(
                                "%s: Sending device info request failed",
                                self.address,
                            )
                            continue
                    except Exception:  # [BLEAK_EXCEPTIONS, BleakNotFoundError]:
                        self._client = None
                        _LOGGER.error("%s: Sending device info request failed",
                                      self.address, exc_info=True)
                        continue
                else:
                    continue

                if self._client and self._client.is_connected:
                    _LOGGER.debug("%s: Sending pairing request", self.address)
                    try:
                        if not await self._send_packet_while_connected(
                            TuyaBLECode.FUN_SENDER_PAIR,
                            self._build_pairing_request(),
                            0,
                            True,
                        ):
                            self._client = None
                            _LOGGER.error(
                                "%s: Sending pairing request failed",
                                self.address,
                            )
                            continue
                    except Exception:  # [BLEAK_EXCEPTIONS, BleakNotFoundError]:
                        self._client = None
                        _LOGGER.error("%s: Sending pairing request failed",
                                      self.address, exc_info=True)
                        continue
                else:
                    continue

                break

        if self._client:
            if self._client.is_connected:
                if self._is_paired:
                    _LOGGER.debug("%s: Successfully connected", self.address)
                    self._fire_connected_callbacks()
                else:
                    _LOGGER.error("%s: Connected but not paired", self.address)
            else:
                _LOGGER.error("%s: Not connected", self.address)
        else:
            _LOGGER.error("%s: No client device", self.address)

    async def _reconnect(self) -> None:
        """Attempt a reconnect"""
        _LOGGER.debug("%s: Reconnect, ensuring connection", self.address)
        async with self._seq_num_lock:
            self._current_seq_num = 1
        try:
            if self._expected_disconnect:
                return
            await self._ensure_connected()
            if self._expected_disconnect:
                return
            _LOGGER.debug("%s: Reconnect, connection ensured", self.address)
        except BLEAK_EXCEPTIONS:  # BleakNotFoundError:
            _LOGGER.debug(
                "%s: Reconnect, failed to ensure connection - backing off",
                self.address,
                exc_info=True,
            )
            await asyncio.sleep(BLEAK_BACKOFF_TIME)
            _LOGGER.debug("%s: Reconnecting again", self.address)
            asyncio.create_task(self._reconnect())

    @staticmethod
    def _calc_crc16(data: bytes) -> int:
        crc = 0xFFFF
        for byte in data:
            crc ^= byte & 255
            for _ in range(8):
                tmp = crc & 1
                crc >>= 1
                if tmp != 0:
                    crc ^= 0xA001
        return crc

    @staticmethod
    def _pack_int(value: int) -> bytearray:
        curr_byte: int
        result = bytearray()
        while True:
            curr_byte = value & 0x7F
            value >>= 7
            if value != 0:
                curr_byte |= 0x80
            result += pack(">B", curr_byte)
            if value == 0:
                break
        return result

    @staticmethod
    def _unpack_int(data: bytes, start_pos: int) -> tuple(int, int):
        result: int = 0
        offset: int = 0
        while offset < 5:
            pos: int = start_pos + offset
            if pos >= len(data):
                raise TuyaBLEDataFormatError()
            curr_byte: int = data[pos]
            result |= (curr_byte & 0x7F) << (offset * 7)
            offset += 1
            if (curr_byte & 0x80) == 0:
                break
        if offset > 4:
            raise TuyaBLEDataFormatError()
        else:
            return (result, start_pos + offset)

    def _build_packets(
        self,
        seq_num: int,
        code: TuyaBLECode,
        data: bytes,
        response_to: int = 0,
    ) -> list[bytes]:
        key: bytes
        iv = secrets.token_bytes(16)
        security_flag: bytes
        if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO:
            key = self._login_key
            security_flag = pack(">B", self._login_flag)
        else:
            key = self._session_key
            security_flag = pack(">B", self._session_flag)

        raw = bytearray()
        raw += pack(">IIHH", seq_num, response_to, code.value, len(data))
        raw += data
        crc = self._calc_crc16(raw)
        raw += pack(">H", crc)
        while len(raw) % 16 != 0:
            raw += b"\x00"

        cipher = AES.new(key, AES.MODE_CBC, iv)
        encrypted = security_flag + iv + cipher.encrypt(raw)

        command = []
        packet_num = 0
        pos = 0
        length = len(encrypted)
        while pos < length:
            packet = bytearray()
            packet += self._pack_int(packet_num)

            if packet_num == 0:
                packet += self._pack_int(length)
                packet_protocol_version = self._protocol_version
                if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO and (
                    self.product_id in ("hc7n0urm", "ikphogdj") or self._uses_fd50_channel
                ):
                    packet_protocol_version = 2
                packet += pack(">B", packet_protocol_version << 4)

            chunk_mtu = GATT_MTU
            if code == TuyaBLECode.FUN_SENDER_DEVICE_INFO and self.product_id != "ikphogdj" and (
                self.product_id in ("hc7n0urm") or self._uses_fd50_channel
            ):
                # TuyaOS FD50 locks use MTU exchange and expect DEVICE_INFO in one write.
                # Real HCI capture of the official app shows ikphogdj uses standard 20-byte MTU chunking (two writes) 
                chunk_mtu = 244
            data_part = encrypted[
                pos:pos + chunk_mtu - len(packet)  # fmt: skip
            ]
            packet += data_part
            command.append(packet)

            pos += len(data_part)
            packet_num += 1

        return command

    async def linger_connected(self, seconds: int, ping_interval: int = 10) -> None:
        """Stay connected for a bounded window, purely passive - no requests
        of our own. Sending our own traffic here risks colliding with the
        device's own asynchronous pushes (e.g. a multi-fragment battery
        report), corrupting the shared packet-reassembly state. This just
        gives such pushes a window to arrive; it does not actively prevent
        the peripheral's own idle-disconnect timer from firing.

        General-purpose utility, not product-specific. Currently only
        called from ikphogdj (HL Knob-2) and j3n6jw2y code paths.
        """
        elapsed = 0
        while elapsed < seconds:
            wait = min(ping_interval, seconds - elapsed)
            await asyncio.sleep(wait)
            elapsed += wait
            if self._expected_disconnect or self._client is None or not self._client.is_connected:
                return
        if self.is_advertisement_gated and not self._connect_lock.locked():
            # Free the proxy slot and the lock's single connection (so the
            # phone app works) instead of waiting for the lock to hang up.
            _LOGGER.debug("%s: Done lingering; disconnecting", self.address)
            await self.soft_disconnect()

    async def _get_seq_num(self) -> int:
        async with self._seq_num_lock:
            result = self._current_seq_num
            self._current_seq_num += 1
        return result

    async def _send_packet(
        self,
        code: TuyaBLECode,
        data: bytes,
        wait_for_response: bool = True,
        # retry: int | None = None,
    ) -> None:
        """Send packet to device and optional read response."""
        if self._expected_disconnect:
            return
        await self._ensure_connected()
        if self._expected_disconnect:
            return
        await self._send_packet_while_connected(code, data, 0, wait_for_response)

    async def _send_response(
        self,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
    ) -> None:
        """Send response to received packet."""
        if self._client and self._client.is_connected:
            await self._send_packet_while_connected(code, data, response_to, False)

    async def _send_packet_while_connected(
        self,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
        wait_for_response: bool,
        # retry: int | None = None
    ) -> bool:
        """Send packet to device and optional read response."""
        # General concurrency fix (not product-specific): the lock used to
        # only cover the write below, released before awaiting the
        # response - so two overlapping commands (e.g. a fast double lock
        # press) could interleave their response tracking and corrupt the
        # shared reassembly state. Now covers the full send-and-wait cycle.
        async with self._operation_lock:
            return await self._send_packet_while_connected_locked(
                code, data, response_to, wait_for_response
            )

    async def _send_packet_while_connected_locked(
        self,
        code: TuyaBLECode,
        data: bytes,
        response_to: int,
        wait_for_response: bool,
    ) -> bool:
        result = True
        future: asyncio.Future | None = None
        seq_num = await self._get_seq_num()
        if wait_for_response:
            future = asyncio.Future()
            self._input_expected_responses[seq_num] = future

        if response_to > 0:
            _LOGGER.debug(
                "%s: Sending packet: #%s %s in response to #%s",
                self.address,
                seq_num,
                code.name,
                response_to,
            )
        else:
            _LOGGER.debug(
                "%s: Sending packet: #%s %s",
                self.address,
                seq_num,
                code.name,
            )
        try:
            packets: list[bytes] = self._build_packets(
                seq_num, code, data, response_to)
            await self._int_send_packet_while_connected(packets)
            if future:
                try:
                    await asyncio.wait_for(future, RESPONSE_WAIT_TIMEOUT)
                except asyncio.TimeoutError:
                    _LOGGER.error(
                        "%s: timeout receiving response, RSSI: %s",
                        self.address,
                        self.rssi,
                    )
                    result = False
            return result
        finally:
            if future is not None:
                self._input_expected_responses.pop(seq_num, None)
                if not future.done():
                    future.cancel()

    async def _int_send_packet_while_connected(
        self,
        packets: list[bytes],
    ) -> None:
        # The operation_lock acquire/wait-and-log block used to be here but is
        # disabled: product_id ikphogdj doesn't work if this code is enabled
        # (causes a race condition on rare-event concurrent calls).
        try:
            await self._send_packets_locked(packets)
        except BleakNotFoundError:
            _LOGGER.error(
                "%s: device not found, no longer in range, or poor RSSI: %s",
                self.address,
                self.rssi,
                exc_info=True,
            )
            raise
        except BLEAK_EXCEPTIONS:
            _LOGGER.error(
                "%s: communication failed",
                self.address,
                exc_info=True,
            )
            raise

    async def _resend_packets(self, packets: list[bytes]) -> None:
        if self._expected_disconnect:
            return
        await self._ensure_connected()
        if self._expected_disconnect:
            return
        await self._int_send_packet_while_connected(packets)

    async def _send_packets_locked(self, packets: list[bytes]) -> None:
        """Send command to device and read response."""
        try:
            await self._int_send_packets_locked(packets)
        except BleakDBusError as ex:
            # Disconnect so we can reset state and try again
            await asyncio.sleep(BLEAK_BACKOFF_TIME)
            _LOGGER.debug(
                "%s: RSSI: %s; Backing off %ss; Disconnecting due to error: %s",
                self.address,
                self.rssi,
                BLEAK_BACKOFF_TIME,
                ex,
            )
            if self._is_paired:
                asyncio.create_task(self._resend_packets(packets))
            else:
                asyncio.create_task(self._reconnect())
            raise BleakError from ex
        except BleakError as ex:
            # Disconnect so we can reset state and try again
            _LOGGER.debug(
                "%s: RSSI: %s; Disconnecting due to error: %s",
                self.address,
                self.rssi,
                ex,
            )
            if self._is_paired:
                asyncio.create_task(self._resend_packets(packets))
            else:
                asyncio.create_task(self._reconnect())
            raise

    async def _int_send_packets_locked(self, packets: list[bytes]) -> None:
        """Execute command and read response."""
        for packet in packets:
            if self._client:
                try:
                    await self._client.write_gatt_char(
                        self._characteristic_write,
                        packet,
                        False,
                    )
                except Exception:
                    _LOGGER.error(
                        "%s: Error during sending packet",
                        self.address,
                        exc_info=True,
                    )
                    if self._client and self._client.is_connected:
                        self._disconnected(self._client)
                    raise BleakError()
            else:
                _LOGGER.error(
                    "%s: Client disconnected during sending packet",
                    self.address,
                    exc_info=True,
                )
                raise BleakError()

    def _get_key(self, security_flag: int) -> bytes:
        if security_flag == 1:
            return self._auth_key
        if security_flag in (4, 14):
            return self._login_key
        elif security_flag in (5, 15):
            return self._session_key
        else:
            pass

    def _parse_timestamp(self, data: bytes, start_pos: int) -> tuple(float, int):
        timestamp: float
        pos = start_pos
        if pos >= len(data):
            raise TuyaBLEDataLengthError()
        time_type = data[pos]
        pos += 1
        end_pos = pos
        match time_type:
            case 0:
                end_pos += 13
                if end_pos > len(data):
                    raise TuyaBLEDataLengthError()
                timestamp = int(data[pos:end_pos].decode()) / 1000
                pass
            case 1:
                end_pos += 4
                if end_pos > len(data):
                    raise TuyaBLEDataLengthError()
                timestamp = int.from_bytes(data[pos:end_pos], "big") * 1.0
                pass
            case _:
                raise TuyaBLEDataFormatError()

        _LOGGER.debug(
            "%s: Received timestamp: %s",
            self.address,
            time.ctime(timestamp),
        )
        return (timestamp, end_pos)

    def _parse_datapoints_v3(
        self, timestamp: float, flags: int, data: bytes, start_pos: int
    ) -> int:
        datapoints: list[TuyaBLEDataPoint] = []

        pos = start_pos
        while len(data) - pos >= 4:
            id: int = data[pos]
            pos += 1
            _type: int = data[pos]
            if _type > TuyaBLEDataPointType.DT_BITMAP.value:
                raise TuyaBLEDataFormatError()
            type: TuyaBLEDataPointType = TuyaBLEDataPointType(_type)
            pos += 1
            data_len: int = data[pos]
            pos += 1
            next_pos = pos + data_len
            if next_pos > len(data):
                raise TuyaBLEDataLengthError()
            raw_value = data[pos:next_pos]
            match type:
                case (TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP):
                    value = raw_value
                case TuyaBLEDataPointType.DT_BOOL:
                    value = int.from_bytes(raw_value, "big") != 0
                case (TuyaBLEDataPointType.DT_VALUE | TuyaBLEDataPointType.DT_ENUM):
                    value = int.from_bytes(raw_value, "big", signed=True)
                case TuyaBLEDataPointType.DT_STRING:
                    value = raw_value.decode()

            _LOGGER.debug(
                "%s: Received datapoint update, id: %s, type: %s: value: %s",
                self.address,
                id,
                type.name,
                value,
            )
            self._datapoints._update_from_device(
                id, timestamp, flags, type, value)
            datapoints.append(self._datapoints[id])
            pos = next_pos

        self._fire_callbacks(datapoints)

    @staticmethod
    def _decode_fd50_v4_report(
        data: bytes,
    ) -> list[tuple[int, TuyaBLEDataPointType, bytes | bool | int | str]] | None:
        """Strictly decode a device->host V4 report from a TuyaOS FD50 lock.

        Layout, verified on live hc7n0urm frames (status snapshots,
        connect-time reports, command echoes and lock-state pushes):

            00000000 | seq:1 | flags:2 | { dp_id:1 dp_type:1 len:2 value:len }*

        `seq` increments per frame; `flags` is 0000 for single reports and
        0100 for the response to FUN_SENDER_DEVICE_STATUS. `dp_type` is the
        standard Tuya datapoint type.

        Returns None unless the whole frame is consumed exactly, so frames in
        any other layout fall through to the heuristic parser unchanged.
        """
        if len(data) < 11 or data[:4] != b"\x00\x00\x00\x00":
            return None

        result: list[tuple[int, TuyaBLEDataPointType, bytes | bool | int | str]] = []
        pos = 7
        while pos < len(data):
            if pos + 4 > len(data):
                return None
            dp_id = data[pos]
            try:
                dp_type = TuyaBLEDataPointType(data[pos + 1])
            except ValueError:
                return None
            data_len = int.from_bytes(data[pos + 2:pos + 4], "big")
            next_pos = pos + 4 + data_len
            if next_pos > len(data):
                return None
            raw_value = data[pos + 4:next_pos]

            match dp_type:
                case TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP:
                    value = raw_value
                case TuyaBLEDataPointType.DT_BOOL:
                    value = int.from_bytes(raw_value, "big") != 0
                case TuyaBLEDataPointType.DT_VALUE | TuyaBLEDataPointType.DT_ENUM:
                    value = int.from_bytes(raw_value, "big", signed=True)
                case TuyaBLEDataPointType.DT_STRING:
                    value = raw_value.decode(errors="replace")

            # DP 9/31/48 are exposed as enum entities. Echoes after V4 writes
            # may carry them with a raw type byte (e.g. `1f 00 0001 03`), which
            # the previous parser already surfaced as DT_ENUM; keep doing so.
            if (
                dp_id in (9, 31, 48)
                and dp_type == TuyaBLEDataPointType.DT_RAW
                and 1 <= data_len <= 4
            ):
                dp_type = TuyaBLEDataPointType.DT_ENUM
                value = int.from_bytes(raw_value, "big")

            result.append((dp_id, dp_type, value))
            pos = next_pos

        return result

    def _parse_fd50_v4_report(self, data: bytes) -> bool:
        """Apply a strictly decoded FD50 V4 report. Returns False if not decodable."""
        decoded = self._decode_fd50_v4_report(data)
        if decoded is None:
            return False

        timestamp = time.time()
        flags = int.from_bytes(data[5:7], "big")
        datapoints: list[TuyaBLEDataPoint] = []
        for dp_id, dp_type, value in decoded:
            if dp_id == 71:
                # DP71 carries the remote-unlock check code and key (the same
                # bytes as the cloud `ble_unlock_check` status) - never log them.
                shown = "<%d bytes redacted>" % len(value)
            else:
                shown = value
            _LOGGER.debug(
                "%s: Received FD50 V4 report, seq: 0x%02x, flags: 0x%04x, "
                "id: %s, type: %s, value: %s",
                self.address,
                data[4],
                flags,
                dp_id,
                dp_type.name,
                shown,
            )
            self._datapoints._update_from_device(
                dp_id, timestamp, flags, dp_type, value
            )
            datapoints.append(self._datapoints[dp_id])

            if dp_id == 47 and dp_type == TuyaBLEDataPointType.DT_BOOL:
                # DP47 lock_motor_state: false = locked, true = unlocked
                # (Tuya BLE lock DP reference; confirmed on hc7n0urm). Mirror
                # it to the synthetic DP118 the lock entity reads its state from.
                self._datapoints._update_from_device(
                    118,
                    timestamp,
                    flags,
                    TuyaBLEDataPointType.DT_ENUM,
                    1 if value else 0,
                )
                datapoints.append(self._datapoints[118])
                dp_manual = self._raykube_lock_state_changed(not value)
                if dp_manual is not None:
                    datapoints.append(dp_manual)

        self._fire_callbacks(datapoints)
        return True

    def _parse_datapoints_v4(self, data: bytes) -> None:
        """Parse Tuya BLE V4 datapoint/event payloads.

        Most devices are still parsed with the legacy V3-like layout below.
        Raykube/TuyaOS FD50 locks first go through the strict report decoder
        (`_parse_fd50_v4_report`), which handles full status snapshots and
        DP47 lock-state pushes. Frames it cannot consume exactly fall back to
        the heuristic `_parse_raykube_datapoints_v4`.
        """
        if self.product_id in ("hc7n0urm", "y2yaegze", "nglqaett", "qymgyczo", "2ufqcqqi"):
            if not self._parse_fd50_v4_report(data):
                self._parse_raykube_datapoints_v4(data)
            return

        if self.product_id in ("ikphogdj", "j3n6jw2y"):
            # j3n6jw2y: same jtmspro DP schema; assumed to use the same
            # command-style V4 report framing as ikphogdj (unconfirmed).
            self._parse_ikphogdj_datapoints_v4(data)
            return

        datapoints: list[TuyaBLEDataPoint] = []
        pos = 4 if len(data) >= 4 else 0
        while len(data) - pos >= 7:
            id = data[pos]
            pos += 1
            flags = int.from_bytes(data[pos:pos + 3], "big")
            pos += 3
            type_value = data[pos]
            pos += 1
            try:
                type = TuyaBLEDataPointType(type_value)
            except ValueError:
                _LOGGER.debug("%s: Unknown V4 datapoint type %s", self.address, type_value)
                break
            data_len = int.from_bytes(data[pos:pos + 2], "big")
            pos += 2
            next_pos = pos + data_len
            if next_pos > len(data):
                raise TuyaBLEDataLengthError()
            raw_value = data[pos:next_pos]
            match type:
                case (TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP):
                    value = raw_value
                case TuyaBLEDataPointType.DT_BOOL:
                    value = int.from_bytes(raw_value, "big") != 0
                case (TuyaBLEDataPointType.DT_VALUE | TuyaBLEDataPointType.DT_ENUM):
                    value = int.from_bytes(raw_value, "big", signed=True)
                case TuyaBLEDataPointType.DT_STRING:
                    value = raw_value.decode()
            _LOGGER.debug(
                "%s: Received V4 datapoint update, id: %s, type: %s: value: %s",
                self.address,
                id,
                type.name,
                value,
            )
            if self.product_id not in ("hc7n0urm", "y2yaegze", "2ufqcqqi"):
                self._datapoints._update_from_device(id, time.time(), flags, type, value)
                datapoints.append(self._datapoints[id])

            if (
                self.product_id in ("hc7n0urm", "y2yaegze", "2ufqcqqi")
                and type == TuyaBLEDataPointType.DT_RAW
                and raw_value == b"\x00\x01\x01"
                and not self._input_expected_responses
            ):
                # Observed after a manual/open event when the lock reconnects.
                # V4 event ids are sequence-like, so mirror this event into the
                # fixed state datapoint used by the lock entity.
                self._datapoints._update_from_device(
                    118,
                    time.time(),
                    flags,
                    TuyaBLEDataPointType.DT_ENUM,
                    1,
                )
                datapoints.append(self._datapoints[118])
                if self.product_id == "hc7n0urm":
                    dp_manual = self._raykube_lock_state_changed(False)
                    if dp_manual is not None:
                        datapoints.append(dp_manual)
            pos = next_pos

        self._fire_callbacks(datapoints)

    # Raykube hc7n0urm: source of the last lock action, as synthetic DP119.
    # 0 = manual, 1 = smartkey, 2 = app (Home Assistant).
    # Only signals that arrive every time, at the moment of the action:
    #   app      : Home Assistant sends a lock/unlock command;
    #   smartkey : the lock reports DP71 (accepted fob press) while Home
    #              Assistant sent no command in the last window;
    #   manual   : the lock state changes with no command and no smartkey
    #              in the last window (inferred).
    # The time-stamped DP16/DP20 record frames are not used: they often
    # arrive late (20 s+) or not at all.
    RAYKUBE_ACTION_WINDOW_S = 20.0

    def _raykube_set_action_source(self, source: int) -> TuyaBLEDataPoint:
        self._datapoints._update_from_device(
            119, time.time(), 0, TuyaBLEDataPointType.DT_ENUM, source
        )
        return self._datapoints[119]

    def _raykube_note_command(self) -> None:
        """Home Assistant is sending a lock or unlock command."""
        if self.product_id != "hc7n0urm":
            return
        self._raykube_command_ts = time.time()
        self._fire_callbacks([self._raykube_set_action_source(2)])

    def _raykube_smartkey(self, data: bytes) -> TuyaBLEDataPoint | None:
        """DP71 frame (<4> <seq> 00 00 47 ...) with no recent HA command."""
        if self.product_id != "hc7n0urm" or len(data) < 8:
            return None
        if data[5:8] != b"\x00\x00\x47":
            return None
        now = time.time()
        if now - getattr(self, "_raykube_command_ts", 0.0) < self.RAYKUBE_ACTION_WINDOW_S:
            return None  # echo of our own unlock
        self._raykube_smartkey_ts = now
        return self._raykube_set_action_source(1)

    def _raykube_lock_state_changed(self, locked: bool) -> TuyaBLEDataPoint | None:
        """State change with no recent command or smartkey: manual."""
        if self.product_id != "hc7n0urm":
            return None
        previous = getattr(self, "_raykube_last_locked", None)
        self._raykube_last_locked = locked
        if previous is None or previous == locked:
            return None
        recent = max(
            getattr(self, "_raykube_command_ts", 0.0),
            getattr(self, "_raykube_smartkey_ts", 0.0),
        )
        if time.time() - recent < self.RAYKUBE_ACTION_WINDOW_S:
            return None
        return self._raykube_set_action_source(0)

    def _parse_raykube_datapoints_v4(self, data: bytes) -> None:
        """Parse Raykube/TuyaOS FD50 command-style V4 datapoint payloads.

        Captured command/event bodies use:
        00000000 01 <dp_id> <len:3> <value:len>

        The lock may also emit other V4 event bodies on the same message code.
        Those frames should not make the integration disconnect, so this parser
        scans for the safe command-style datapoints we understand and ignores
        malformed/unknown frames instead of raising.
        """
        datapoints: list[TuyaBLEDataPoint] = []
        # Raykube hc7n0urm: accepted smart key press (synthetic DP119).
        dp_source = self._raykube_smartkey(data)
        if dp_source is not None:
            datapoints.append(dp_source)
        # CTL20H initial bulk status snapshot.
        # DP8 is battery percentage encoded as a 4-byte Tuya VALUE.
        # DP47 is the physical lock state: 0=locked, 1=unlocked.
        if self.product_id == "y2yaegze" and len(data) > 20:
            battery_marker = b"\x08\x02\x00\x04"
            battery_pos = data.find(battery_marker)

            if (
                battery_pos >= 0
                and battery_pos + len(battery_marker) + 4 <= len(data)
            ):
                battery_raw = data[
                    battery_pos + len(battery_marker):
                    battery_pos + len(battery_marker) + 4
                ]
                battery_value = int.from_bytes(
                    battery_raw,
                    "big",
                    signed=False,
                )

                if 0 <= battery_value <= 100:
                    self._datapoints._update_from_device(
                        8,
                        time.time(),
                        0,
                        TuyaBLEDataPointType.DT_VALUE,
                        battery_value,
                    )
                    datapoints.append(self._datapoints[8])

            state_marker = b"\x2f\x01\x00\x01"
            state_pos = data.find(state_marker)

            if state_pos >= 0 and state_pos + len(state_marker) < len(data):
                state_raw = data[state_pos + len(state_marker)]

                if state_raw in (0, 1):
                    self._datapoints._update_from_device(
                        47,
                        time.time(),
                        0,
                        TuyaBLEDataPointType.DT_BOOL,
                        bool(state_raw),
                    )

                    # Mirror physical DP47 to the synthetic state datapoint
                    # already used by the Raykube passive-state event path.
                    self._datapoints._update_from_device(
                        118,
                        time.time(),
                        0,
                        TuyaBLEDataPointType.DT_ENUM,
                        state_raw,
                    )
                    datapoints.append(self._datapoints[118])
                    dp_manual = self._raykube_lock_state_changed(not bool(state_raw))
                    if dp_manual is not None:
                        datapoints.append(dp_manual)
        pos = 0
        parsed_ranges: list[tuple[int, int]] = []

        while len(data) - pos >= 5:
            # Generic V4 typed status/event frame seen from manual actions:
            #   <id> <flags:3> <dp_type> <len:2> <value:len>
            # Note: under the report layout decoded by _decode_fd50_v4_report
            # this is `<seq> <flags:2> <dp_id=0x2f>`, i.e. a single DP47 report.
            # Such frames are normally consumed by that decoder; this branch
            # is kept as a fallback.
            # For Raykube hc7n0urm, flags=0x00002f with DT_BOOL is the only
            # passive physical lock-state event observed so far:
            #   true  -> open/unlocked
            #   false -> closed/locked
            # This event is only useful when it is actually received over an
            # active BLE notify session; sleepy battery locks may not report
            # manual changes while disconnected.
            if len(data) - pos >= 8:
                flags = int.from_bytes(data[pos + 1:pos + 4], "big")
                dp_type = data[pos + 4]
                typed_len = int.from_bytes(data[pos + 5:pos + 7], "big")
                typed_value_pos = pos + 7
                typed_next_pos = typed_value_pos + typed_len
                if (
                    flags == 0x00002F
                    and dp_type == TuyaBLEDataPointType.DT_BOOL.value
                    and typed_len == 1
                    and typed_next_pos <= len(data)
                ):
                    raw_value = data[typed_value_pos:typed_next_pos]
                    value = raw_value != b"\x00"
                    _LOGGER.debug(
                        "%s: Received Raykube passive lock-state event, flags: 0x%06x, value: %s",
                        self.address,
                        flags,
                        value,
                    )
                    self._datapoints._update_from_device(
                        118,
                        time.time(),
                        flags,
                        TuyaBLEDataPointType.DT_ENUM,
                        1 if value else 0,
                    )
                    datapoints.append(self._datapoints[118])
                    # Raykube hc7n0urm: inferred manual action (synthetic DP119).
                    dp_manual = self._raykube_lock_state_changed(not value)
                    if dp_manual is not None:
                        datapoints.append(dp_manual)
                    parsed_ranges.append((pos, typed_next_pos))
                    pos = typed_next_pos
                    continue

            op = data[pos]
            dp_id = data[pos + 1]
            data_len = int.from_bytes(data[pos + 2:pos + 5], "big")
            value_pos = pos + 5
            next_pos = value_pos + data_len

            # Command-style status used in some captures:
            #   01 <dp_id> <len:3> <value:len>
            if op == 1 and dp_id in (9, 31, 48) and 1 <= data_len <= len(data) - value_pos:
                raw_value = data[value_pos:next_pos]
                value = int.from_bytes(raw_value, "big", signed=False)
                _LOGGER.debug(
                    "%s: Received Raykube V4 datapoint update, id: %s, type: DT_ENUM: value: %s",
                    self.address,
                    dp_id,
                    value,
                )
                self._datapoints._update_from_device(
                    dp_id,
                    time.time(),
                    0,
                    TuyaBLEDataPointType.DT_ENUM,
                    value,
                )
                datapoints.append(self._datapoints[dp_id])
                parsed_ranges.append((pos, next_pos))
                pos = next_pos
                continue

            # Event-style echo/status seen from Raykube after V4 writes:
            #   <event> 00 00 <dp_id> <len:3> <value:len>
            # Example: aa 0000 1f 000001 03 => DP31 value 3.
            if len(data) - pos >= 8 and data[pos + 1:pos + 3] == b"\x00\x00":
                dp_id = data[pos + 3]
                data_len = int.from_bytes(data[pos + 4:pos + 7], "big")
                value_pos = pos + 7
                next_pos = value_pos + data_len
                if dp_id in (9, 31, 48) and 1 <= data_len <= len(data) - value_pos:
                    raw_value = data[value_pos:next_pos]
                    value = int.from_bytes(raw_value, "big", signed=False)
                    _LOGGER.debug(
                        "%s: Received Raykube V4 event datapoint update, id: %s, type: DT_ENUM: value: %s",
                        self.address,
                        dp_id,
                        value,
                    )
                    self._datapoints._update_from_device(
                        dp_id,
                        time.time(),
                        0,
                        TuyaBLEDataPointType.DT_ENUM,
                        value,
                    )
                    datapoints.append(self._datapoints[dp_id])
                    parsed_ranges.append((pos, next_pos))
                    pos = next_pos
                    continue

                # Some Raykube status events include the Tuya DP type byte:
                #   <event> 00 00 <dp_id> <dp_type> <len:2> <value:len>
                # Example: a1 0000 09 04 0001 00 => DP9 enum value 0.
                if len(data) - pos >= 8:
                    dp_type = data[pos + 4]
                    data_len = int.from_bytes(data[pos + 5:pos + 7], "big")
                    value_pos = pos + 7
                    next_pos = value_pos + data_len
                    if dp_id in (9, 31, 48) and dp_type in (0, 4) and 1 <= data_len <= len(data) - value_pos:
                        raw_value = data[value_pos:next_pos]
                        value = int.from_bytes(raw_value, "big", signed=False)
                        _LOGGER.debug(
                            "%s: Received Raykube V4 typed event datapoint update, id: %s, type: %s: value: %s",
                            self.address,
                            dp_id,
                            dp_type,
                            value,
                        )
                        self._datapoints._update_from_device(
                            dp_id,
                            time.time(),
                            0,
                            TuyaBLEDataPointType.DT_ENUM,
                            value,
                        )
                        datapoints.append(self._datapoints[dp_id])
                        parsed_ranges.append((pos, next_pos))
                        pos = next_pos
                        continue

            pos += 1

        if not datapoints:
            _LOGGER.debug(
                "%s: Ignoring unsupported Raykube V4 payload: %s",
                self.address,
                data.hex(),
            )
        else:
            _LOGGER.debug(
                "%s: Parsed Raykube V4 datapoints from ranges %s in payload: %s",
                self.address,
                parsed_ranges,
                data.hex(),
            )

        self._fire_callbacks(datapoints)

    def _parse_ikphogdj_datapoints_v4(self, data: bytes) -> None:
        """Parse ikphogdj (HL Knob-2) async DP-change-report V4 payloads.

        Confirmed via HCI capture across dp 8, 12, 19, 21, 31, 33, 46, 47
        (residual_electricity, unlock_fingerprint, unlock_ble, alarm_lock,
        beep_volume, automatic_lock, manual_lock, lock_motor_state):
            00 00 00 00 <counter:1> 80 <kind:1> <dp_id:1> <type:1> <len:2> <value:len>
        `kind` varies (00 seen for action-triggered deltas, 02 seen for an
        unprompted boot/periodic status report carrying battery %) but the
        dp_id/type/len/value layout is identical either way, so it's not
        discriminated on further here.
        `type` matches TuyaBLEDataPointType's integer values directly
        (1=bool, 2=value, 3=string, 4=enum, 0/5=raw/bitmap).
        Unrecognized/malformed frames are ignored rather than raised, since
        the lock may emit other V4 event bodies we don't understand yet.
        """
        datapoints: list[TuyaBLEDataPoint] = []

        if len(data) < 11 or data[0:4] != b"\x00\x00\x00\x00" or data[5] != 0x80:
            _LOGGER.debug(
                "%s: Ignoring unrecognized ikphogdj V4 payload: %s",
                self.address,
                data.hex(),
            )
            self._fire_callbacks(datapoints)
            return

        dp_id = data[7]
        type_value = data[8]
        data_len = int.from_bytes(data[9:11], "big")
        raw_value = data[11:11 + data_len]

        if len(raw_value) != data_len:
            _LOGGER.debug(
                "%s: Truncated ikphogdj V4 payload for dp %s: %s",
                self.address,
                dp_id,
                data.hex(),
            )
            self._fire_callbacks(datapoints)
            return

        try:
            dp_type = TuyaBLEDataPointType(type_value)
        except ValueError:
            _LOGGER.debug(
                "%s: Unknown ikphogdj V4 datapoint type %s for dp %s",
                self.address,
                type_value,
                dp_id,
            )
            self._fire_callbacks(datapoints)
            return

        match dp_type:
            case TuyaBLEDataPointType.DT_RAW | TuyaBLEDataPointType.DT_BITMAP:
                value = raw_value
            case TuyaBLEDataPointType.DT_BOOL:
                value = int.from_bytes(raw_value, "big") != 0
            case TuyaBLEDataPointType.DT_VALUE | TuyaBLEDataPointType.DT_ENUM:
                value = int.from_bytes(raw_value, "big", signed=True)
            case TuyaBLEDataPointType.DT_STRING:
                value = raw_value.decode(errors="replace")

        _LOGGER.debug(
            "%s: Received ikphogdj V4 datapoint update, id: %s, type: %s, value: %s",
            self.address,
            dp_id,
            dp_type.name,
            value,
        )
        self._datapoints._update_from_device(dp_id, time.time(), 0, dp_type, value)
        datapoints.append(self._datapoints[dp_id])

        self._fire_callbacks(datapoints)

    def _handle_command_or_response(
        self, seq_num: int, response_to: int, code: TuyaBLECode, data: bytes
    ) -> None:
        result: int = 0

        match code:
            case TuyaBLECode.FUN_SENDER_DEVICE_INFO:
                if len(data) < 46:
                    raise TuyaBLEDataLengthError()

                self._device_version = ("%s.%s") % (data[0], data[1])
                self._protocol_version_str = ("%s.%s") % (data[2], data[3])
                self._hardware_version = ("%s.%s") % (data[12], data[13])

                self._protocol_version = data[2]
                self._flags = data[4]
                self._is_bound = data[5] != 0

                srand = data[6:12]
                self._session_key = hashlib.md5(
                    self._key_material + srand).digest()
                self._auth_key = data[14:46]

            case TuyaBLECode.FUN_SENDER_PAIR:
                if len(data) != 1:
                    raise TuyaBLEDataLengthError()
                result = data[0]
                if result == 2:
                    _LOGGER.debug(
                        "%s: Device is already paired",
                        self.address,
                    )
                    result = 0
                self._is_paired = result == 0

            case TuyaBLECode.FUN_SENDER_DEVICE_STATUS:
                if len(data) != 1:
                    raise TuyaBLEDataLengthError()
                result = data[0]

            case TuyaBLECode.FUN_RECEIVE_TIME1_REQ:
                if len(data) != 0:
                    raise TuyaBLEDataLengthError()

                timestamp = int(time.time_ns() / 1000000)
                timezone = -int(time.timezone / 36)
                data = str(timestamp).encode() + pack(">h", timezone)
                asyncio.create_task(self._send_response(code, data, seq_num))

            case TuyaBLECode.FUN_RECEIVE_TIME2_REQ:
                if len(data) != 0:
                    raise TuyaBLEDataLengthError()

                time_str: time.struct_time = time.localtime()
                timezone = -int(time.timezone / 36)
                data = pack(
                    ">BBBBBBBh",
                    time_str.tm_year % 100,
                    time_str.tm_mon,
                    time_str.tm_mday,
                    time_str.tm_hour,
                    time_str.tm_min,
                    time_str.tm_sec,
                    time_str.tm_wday,
                    timezone,
                )
                asyncio.create_task(self._send_response(code, data, seq_num))

            case TuyaBLECode.FUN_RECEIVE_DP:
                self._parse_datapoints_v3(time.time(), 0, data, 0)
                asyncio.create_task(
                    self._send_response(code, bytes(0), seq_num))

            case TuyaBLECode.FUN_RECEIVE_SIGN_DP:
                dp_seq_num = int.from_bytes(data[:2], "big")
                flags = data[2]
                self._parse_datapoints_v3(time.time(), flags, data, 2)
                data = pack(">HBB", dp_seq_num, flags, 0)
                asyncio.create_task(self._send_response(code, data, seq_num))

            case TuyaBLECode.FUN_RECEIVE_TIME_DP:
                timestamp: float
                pos: int
                timestamp, pos = self._parse_timestamp(data, 0)
                self._parse_datapoints_v3(timestamp, 0, data, pos)
                asyncio.create_task(
                    self._send_response(code, bytes(0), seq_num))

            case TuyaBLECode.FUN_RECEIVE_SIGN_TIME_DP:
                timestamp: float
                pos: int
                dp_seq_num = int.from_bytes(data[:2], "big")
                flags = data[2]
                timestamp, pos = self._parse_timestamp(data, 3)
                self._parse_datapoints_v3(time.time(), flags, data, pos)
                data = pack(">HBB", dp_seq_num, flags, 0)
                asyncio.create_task(self._send_response(code, data, seq_num))

            case TuyaBLECode.FUN_RECEIVE_DP_V4 | TuyaBLECode.FUN_RECEIVE_TIME_DP_V4:
                self._parse_datapoints_v4(data)
                asyncio.create_task(self._send_response(code, bytes(0), seq_num))

        if response_to != 0:
            future = self._input_expected_responses.pop(response_to, None)
            if future:
                _LOGGER.debug(
                    "%s: Received expected response to #%s, result: %s",
                    self.address,
                    response_to,
                    result,
                )
                if result == 0:
                    future.set_result(result)
                else:
                    future.set_exception(TuyaBLEDeviceError(result))

    def _clean_input(self) -> None:
        self._input_buffer = None
        self._input_expected_packet_num = 0
        self._input_expected_length = 0

    def _parse_input(self) -> None:
        security_flag = self._input_buffer[0]
        key = self._get_key(security_flag)
        iv = self._input_buffer[1:17]
        encrypted = self._input_buffer[17:]

        self._clean_input()

        cipher = AES.new(key, AES.MODE_CBC, iv)
        raw = cipher.decrypt(encrypted)

        seq_num: int
        response_to: int
        _code: int
        length: int
        seq_num, response_to, _code, length = unpack(">IIHH", raw[:12])

        data_end_pos = length + 12
        raw_length = len(raw)
        if raw_length < data_end_pos:
            raise TuyaBLEDataLengthError()
        if raw_length > data_end_pos:
            calc_crc = self._calc_crc16(raw[:data_end_pos])
            (data_crc,) = unpack(
                ">H",
                raw[data_end_pos:data_end_pos + 2]  # fmt: skip
            )
            if calc_crc != data_crc:
                raise TuyaBLEDataCRCError()
        data = raw[12:data_end_pos]

        code: TuyaBLECode
        try:
            code = TuyaBLECode(_code)
        except ValueError:
            _LOGGER.debug(
                "%s: Received unknown message: #%s %x, response to #%s, data %s",
                self.address,
                seq_num,
                _code,
                response_to,
                data.hex(),
            )
            return

        if response_to != 0:
            _LOGGER.debug(
                "%s: Received: #%s %s, response to #%s",
                self.address,
                seq_num,
                code.name,
                response_to,
            )
        else:
            _LOGGER.debug(
                "%s: Received: #%s %s",
                self.address,
                seq_num,
                code.name,
            )

        self._handle_command_or_response(seq_num, response_to, code, data)

    def _notification_handler(self, _sender: int, data: bytearray) -> None:
        """Handle notification responses."""
        self._last_rx_time = time.monotonic()
        if bytes(data) == getattr(self, "_last_notify_packet", None):
            return
        self._last_notify_packet = bytes(data)

        pos: int = 0
        packet_num: int

        packet_num, pos = self._unpack_int(data, pos)

        if packet_num < self._input_expected_packet_num:
            _LOGGER.error(
                "%s: Unexpcted packet (number %s) in notifications, " "expected %s",
                self.address,
                packet_num,
                self._input_expected_packet_num,
            )
            self._clean_input()

        if packet_num == self._input_expected_packet_num:
            if packet_num == 0:
                self._input_buffer = bytearray()
                self._input_expected_length, pos = self._unpack_int(data, pos)
                pos += 1
            self._input_buffer += data[pos:]
            self._input_expected_packet_num += 1
        else:
            _LOGGER.error(
                "%s: Missing packet (number %s) in notifications, received %s",
                self.address,
                self._input_expected_packet_num,
                packet_num,
            )
            self._clean_input()
            return

        if len(self._input_buffer) > self._input_expected_length:
            _LOGGER.error(
                "%s: Unexpcted length of data in notifications, "
                "received %s expected %s",
                self.address,
                len(self._input_buffer),
                self._input_expected_length,
            )
            self._clean_input()
            return
        elif len(self._input_buffer) == self._input_expected_length:
            self._parse_input()

    async def async_send_raw_command(self, dp_id: int, value: bytes) -> None:
        """Send a V3 raw command without replacing the last reported DP value.

        Schedule commands and reports have different layouts. Keeping the
        report intact prevents a create command being mistaken for state.
        """
        if not 0 <= dp_id <= 255 or not isinstance(value, bytes) or len(value) > 255:
            raise ValueError("Invalid raw datapoint command")
        await self._ensure_connected()
        if self._protocol_version != 3:
            raise TuyaBLEDeviceError(0)
        data = pack(">BBB", dp_id, TuyaBLEDataPointType.DT_RAW.value, len(value)) + value
        await self._send_packet(TuyaBLECode.FUN_SENDER_DPS, data, False)

    async def _send_datapoints_v3(self, datapoint_ids: list[int]) -> None:
        """Send new values of datapoints to the device."""
        data = bytearray()
        for dp_id in datapoint_ids:
            dp = self._datapoints[dp_id]
            value = dp._get_value()
            _LOGGER.debug(
                "%s: Sending datapoint update, id: %s, type: %s: value: %s",
                self.address,
                dp.id,
                dp.type.name,
                dp.value,
            )
            data += pack(">BBB", dp.id, int(dp.type.value), len(value))
            data += value

        if self.product_id in ("hc7n0urm", "y2yaegze", "nglqaett", "qymgyczo", "2ufqcqqi"):
            if 6 in datapoint_ids:
                # Raykube A1 Ultra / TuyaOS FD50 remote unlock command captured
                # from the official app. It is built from the per-device
                # `ble_unlock_check` raw status value reported by Tuya Cloud.
                # DP6 is only the integration-side trigger: on the wire this is
                # a DP71 raw write (see _build_raykube_unlock_v4_data).
                raykube_unlock_v4_data = self._build_raykube_unlock_v4_data()
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4, raykube_unlock_v4_data, True
                )
            elif self.product_id == "nglqaett" and 33 in datapoint_ids:
                # HTMCKM5 B5 automatic_lock (DP33).
                b5_autolock_v4_data = self._build_ikphogdj_v4_bool_data(33)
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4, b5_autolock_v4_data, True
                )
            elif self.product_id == "nglqaett" and 36 in datapoint_ids:
                # HTMCKM5 B5 auto_lock_time (DP36), DT_VALUE.
                b5_auto_lock_time_v4_data = self._build_b5_v4_value_data(36)
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4,
                    b5_auto_lock_time_v4_data,
                    True,
                )
            elif 46 in datapoint_ids:
                # Candidate Raykube physical lock command (`manual_lock` / DP 46).
                raykube_lock_v4_data = bytes.fromhex("00000000012e00000101")
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4, raykube_lock_v4_data, True
                )
            elif set(datapoint_ids).issubset({31, 48}):
                for dp_id in datapoint_ids:
                    raykube_v4_data = self._build_raykube_v4_enum_data(dp_id)
                    await self._send_packet(
                        TuyaBLECode.FUN_SENDER_DPS_V4, raykube_v4_data, True
                    )
            else:
                _LOGGER.debug(
                    "%s: Skipping unsupported Raykube legacy datapoint write: %s",
                    self.address,
                    datapoint_ids,
                )
            return

        if self.product_id in ("ikphogdj", "c6hfl8bt"):
            if 6 in datapoint_ids:
                ikphogdj_unlock_v4_data = self._build_raykube_unlock_v4_data()
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4, ikphogdj_unlock_v4_data, True
                )
            elif 46 in datapoint_ids:
                ikphogdj_lock_v4_data = bytes.fromhex("00000000012e00000101")
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4, ikphogdj_lock_v4_data, True
                )
            elif 33 in datapoint_ids:
                # automatic_lock, confirmed real V4 format via HCI capture.
                ikphogdj_autolock_v4_data = self._build_ikphogdj_v4_bool_data(33)
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4, ikphogdj_autolock_v4_data, True
                )
            elif set(datapoint_ids).issubset({31}):
                for dp_id in datapoint_ids:
                    ikphogdj_v4_data = self._build_ikphogdj_v4_enum_data(dp_id)
                    await self._send_packet(
                        TuyaBLECode.FUN_SENDER_DPS_V4, ikphogdj_v4_data, True
                    )
            else:
                _LOGGER.debug(
                    "%s: Skipping unsupported ikphogdj/c6hfl8bt datapoint write: %s",
                    self.address,
                    datapoint_ids,
                )
            return

        if self.product_id == "j3n6jw2y" and self._protocol_version != 3:
            if 78 in datapoint_ids:
                # special_control (dp 78), used as passage mode on this lock.
                # Bool V4 write, same framing as ikphogdj automatic_lock
                # (dp 33). Unconfirmed by HCI capture for this product.
                j3n6jw2y_v4_data = self._build_ikphogdj_v4_bool_data(78)
                await self._send_packet(
                    TuyaBLECode.FUN_SENDER_DPS_V4, j3n6jw2y_v4_data, True
                )
            else:
                _LOGGER.debug(
                    "%s: Skipping unsupported j3n6jw2y V4 datapoint write: %s",
                    self.address,
                    datapoint_ids,
                )
            return

        #await self._send_packet(TuyaBLECode.FUN_SENDER_DPS, data)
        await self._send_packet(TuyaBLECode.FUN_SENDER_DPS, data, False)

    def _build_raykube_unlock_v4_data(self) -> bytes:
        """Build the Raykube/TuyaOS FD50 V4 remote-unlock payload.

        `ble_unlock_check` is a base64 encoded raw Tuya status field. For the
        verified locks it decodes to:
        00 01 ff ff <8 ASCII digits> 01 <4 bytes> 00 00

        The V4 command payload sent by the official app is:
        00000000 01 47 000013 ffff 0001 <8 ASCII digits> 01 <4 bytes> 00 01

        In Tuya datapoint terms this is a write of DP71 (0x47, raw, 19 bytes).
        After the unlock the lock reports DP71 back with a value that is
        byte-identical to the cloud `ble_unlock_check` status, i.e. that cloud
        status is the mirror of DP71.
        """
        if not self.ble_unlock_check:
            raise TuyaBLEDeviceError(
                "This TuyaOS FD50 lock (Raykube/hc7n0urm, ikphogdj, "
                "c6hfl8bt, nglqaett, qymgyczo) requires the device-specific ble_unlock_check "
                "value in tuya_local_ble/devices.json"
            )

        try:
            check = base64.b64decode(self.ble_unlock_check)
        except Exception as exc:
            raise TuyaBLEDeviceError(
                "ble_unlock_check must be a valid base64 Tuya status value"
            ) from exc

        if len(check) < 19:
            raise TuyaBLEDataLengthError()

        prefix = check[2:4]
        check_code = check[4:12]
        check_key = check[13:17]
        # The member ID comes from ble_unlock_check; it is not always 0x0001.
        member_id = check[0:2]
        return b"\x00\x00\x00\x00\x01\x47\x00\x00\x13" + prefix + member_id + check_code + b"\x01" + check_key + b"\x00\x01"

    def _build_raykube_v4_enum_data(self, dp_id: int) -> bytes:
        """Build a Raykube/TuyaOS FD50 one-byte V4 enum write."""
        dp = self._datapoints[dp_id]
        value = dp._get_value()
        if len(value) != 1:
            raise TuyaBLEDataLengthError()
        return b"\x00\x00\x00\x00\x01" + bytes([dp_id]) + len(value).to_bytes(3, "big") + value

    def _build_ikphogdj_v4_scalar_data(self, dp_id: int, dp_type: int) -> bytes:
        """Build an ikphogdj (HL Knob-2) V4 write for a simple scalar
        datapoint. Confirmed against real captured traffic 
        (lock dp 46, automatic_lock dp 33, beep_volume dp 31):
            00 00 00 00 <counter=01> <dp_id> <type> <len:2> <value:len>
        counter stays 01 since each command runs on its own fresh connection
        (keep_connect=False for this product).
        dp_type: 0x01 = bool, 0x04 = enum (standard Tuya DP type codes).
        """
        dp = self._datapoints[dp_id]
        value = dp._get_value()
        if len(value) != 1:
            raise TuyaBLEDataLengthError()
        return (
            b"\x00\x00\x00\x00\x01"
            + bytes([dp_id, dp_type])
            + len(value).to_bytes(2, "big")
            + value
        )

    def _build_ikphogdj_v4_enum_data(self, dp_id: int) -> bytes:
        """Build an ikphogdj V4 enum write (e.g. beep_volume)."""
        return self._build_ikphogdj_v4_scalar_data(dp_id, dp_type=0x04)

    def _build_ikphogdj_v4_bool_data(self, dp_id: int) -> bytes:
        """Build an ikphogdj V4 bool write (e.g. automatic_lock)."""
        return self._build_ikphogdj_v4_scalar_data(dp_id, dp_type=0x01)

    def _build_b5_v4_value_data(self, dp_id: int) -> bytes:
        """Build an HTMCKM5 B5 V4 integer/value write."""
        dp = self._datapoints[dp_id]
        value = dp._get_value()
        if len(value) != 4:
            raise TuyaBLEDataLengthError()
        return (
            b"\x00\x00\x00\x00\x01"
            + bytes([dp_id, 0x02])
            + len(value).to_bytes(2, "big")
            + value
        )

    async def _send_datapoints(self, datapoint_ids: list[int]) -> None:
        """Send new values of datapoints to the device."""
        if self.product_id == "hc7n0urm" and (6 in datapoint_ids or 46 in datapoint_ids):
            self._raykube_note_command()
        if self.product_id in ("hc7n0urm", "y2yaegze", "nglqaett", "qymgyczo", "2ufqcqqi") and 6 in datapoint_ids:
            # This battery lock may be disconnected after Home Assistant startup,
            # so protocol_version can still be unknown here. The FD50 V4 path
            # establishes BLE connection and performs DEVICE_INFO/PAIR on demand.
            await self._send_datapoints_v3(datapoint_ids)
            self.release_idle_link_soon()
            return
        # B5 settings
        if self.product_id == "nglqaett" and set(datapoint_ids).issubset({31, 33, 36}):
            await self._send_datapoints_v3(datapoint_ids)
            return
        if self.product_id in ("hc7n0urm", "y2yaegze", "qymgyczo", "2ufqcqqi") and 46 in datapoint_ids:
            # Candidate physical lock command; allow on-demand connect.
            await self._send_datapoints_v3(datapoint_ids)
            self.release_idle_link_soon()
            return
        if self.product_id in ("hc7n0urm", "y2yaegze", "2ufqcqqi") and set(datapoint_ids).issubset({31, 48}):
            # Beep volume and lock direction use the same command-style V4
            # write framing as DP46 and must be allowed before protocol_version
            # is known on sleepy battery locks.
            await self._send_datapoints_v3(datapoint_ids)
            return

        if self.product_id in ("ikphogdj", "c6hfl8bt") and (
            6 in datapoint_ids
            or 46 in datapoint_ids
            or 33 in datapoint_ids
            or set(datapoint_ids).issubset({31})
        ):
            await self._send_datapoints_v3(datapoint_ids)
            return

        if self.is_advertisement_gated:
            # On-demand lock: connect if needed, send, and require the lock
            # to answer. If it stays silent the link was dead (seen when a
            # proxy dropped it without notice), so retry once on a fresh one.
            for attempt in (1, 2):
                # Connect first so handshake traffic is not mistaken for
                # the lock's answer to the write.
                await self._ensure_connected()
                sent_at = time.monotonic()
                await self._send_datapoints_v3(datapoint_ids)
                if await self._wait_for_dp_after(sent_at, ON_DEMAND_REPLY_SECONDS):
                    return
                _LOGGER.warning(
                    "%s: No reply to datapoint write %s (attempt %s); "
                    "reconnecting",
                    self.address,
                    datapoint_ids,
                    attempt,
                )
                await self.soft_disconnect()
            raise TuyaBLEDeviceError(0)

        if self._protocol_version == 3:
            await self._send_datapoints_v3(datapoint_ids)
        else:
            raise TuyaBLEDeviceError(0)
