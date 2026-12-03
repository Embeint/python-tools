#!/usr/bin/env python3

import base64
import binascii
import pathlib
import shelve
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519

from infuse_iot.api_client import Client
from infuse_iot.api_client.api.key import get_device_shared_secret
from infuse_iot.api_client.models.get_device_shared_secret_body import GetDeviceSharedSecretBody
from infuse_iot.api_client.models.security_state import SecurityState
from infuse_iot.credentials import get_api_auth_header, load_network
from infuse_iot.epacket.interface import Address as InterfaceAddress
from infuse_iot.profile import get_active_profile_base_url
from infuse_iot.util.api import format_api_error
from infuse_iot.util.crypto import hkdf_derive

if TYPE_CHECKING:
    from infuse_iot.generated.tdf_definitions import readings


class NoKeyError(KeyError):
    """Generic key not found error"""


class UnknownNetworkError(NoKeyError):
    """Requested network is not known"""


class DeviceUnknownDeviceKey(NoKeyError):
    """Device key is not known for requested device"""

    def __init__(self, infuse_id: int, interface: bytes, key_id: int | None):
        self.infuse_id = infuse_id
        self.interface = interface
        self.key_id = key_id

    def __str__(self):
        interface_str = self.interface.decode("utf-8")
        return f"{self.infuse_id:016x}: {interface_str} {self.key_id}"


class DeviceUnknownNetworkKey(NoKeyError):
    """Network key is not known for requested device"""

    def __init__(self, infuse_id: int, interface: bytes):
        self.infuse_id = infuse_id
        self.interface = interface

    def __str__(self):
        interface_str = self.interface.decode("utf-8")
        return f"{self.infuse_id:016x}: {interface_str}"


class DeviceKeyChangedError(KeyError):
    """Device key for the requested device has changed"""


class DeviceKeyQueryFailed(Exception):
    """Querying a device key from the cloud failed"""

    def __init__(
        self,
        infuse_id: int,
        error: str,
        parameters: Mapping[str, object] | None = None,
    ):
        self.infuse_id = infuse_id
        # Formatted by `format_api_error`, includes the status code
        self.error = error
        self.parameters = parameters

    def __str__(self):
        return f"{self.infuse_id:016x}: {self.error}"


class DeviceDatabase:
    """Database of current device state"""

    _network_keys: dict[int, bytes] = {}
    _derived_keys: dict[tuple[int, bytes, int], bytes] = {}

    class DeviceState:
        """Device State"""

        def __init__(
            self,
            infuse_id: int,
            network_id: int | None = None,
            device_key_id: int | None = None,
        ):
            self.infuse_id = infuse_id
            self.network_id = network_id
            self.device_key_id = device_key_id
            self.bt_addr: InterfaceAddress.BluetoothLeAddr | None = None
            self.device_public_key: bytes | None = None
            self.shared_key: bytes | None = None
            self.secondary_device_key_id: int | None = None
            self.local_shared_key: bytes | None = None
            # Unix timestamp of the last packet received from the device
            self.last_heard: float | None = None
            # Application information from the last announce packet
            self.application_id: int | None = None
            self.application_version: str | None = None
            self._tx_gatt_seq = 0

        def gatt_sequence_num(self):
            """Persistent auto-incrementing sequence number for GATT"""
            self._tx_gatt_seq += 1
            return self._tx_gatt_seq

    def __init__(
        self,
        local_root: pathlib.Path | None,
        cache_path: pathlib.Path | None = None,
    ) -> None:
        self.gateway: int | None = None
        self.devices: dict[int, DeviceDatabase.DeviceState] = {}
        self.bt_addr: dict[InterfaceAddress.BluetoothLeAddr, int] = {}
        self._local_root: x25519.X25519PrivateKey | None = None
        self._local_root_public: bytes | None = None
        self._cache_path = cache_path
        self._cache_lock = threading.Lock()
        if local_root:
            with local_root.open() as f:
                private_key = serialization.load_pem_private_key(f.read().encode("utf-8"), password=None)
                assert isinstance(private_key, x25519.X25519PrivateKey)
                self._local_root = private_key
                self._local_root_public = self._local_root.public_key().public_bytes_raw()

    @property
    def has_local_root(self) -> bool:
        return self._local_root is not None

    def is_local_root(self, public_key: bytes) -> bool:
        return public_key == self._local_root_public

    def observe_device(
        self,
        infuse_id: int,
        network_id: int | None = None,
        device_key_id: int | None = None,
        device_public_key: bytes | None = None,
        bt_addr: InterfaceAddress.BluetoothLeAddr | None = None,
    ) -> None:
        """Update device state based on observed packet"""
        if self.gateway is None:
            self.gateway = infuse_id
        if infuse_id not in self.devices:
            self.devices[infuse_id] = self.DeviceState(infuse_id)
        dev = self.devices[infuse_id]
        if network_id is not None:
            dev.network_id = network_id
        if (device_public_key is not None) and (device_public_key != dev.device_public_key):
            dev.device_public_key = device_public_key
            dev.shared_key = None
        if device_key_id is not None:
            if device_key_id == dev.secondary_device_key_id:
                pass
            elif dev.device_key_id is not None and dev.device_key_id != device_key_id:
                raise DeviceKeyChangedError(f"Device key for {infuse_id:016x} has changed")
            else:
                dev.device_key_id = device_key_id
        if bt_addr is not None:
            self.bt_addr[bt_addr] = infuse_id
            dev.bt_addr = bt_addr

    def reset_device_key(self, infuse_id: int) -> None:
        """Forget the device key state of a device (e.g. after the device regenerated its keys)"""
        dev = self.devices.get(infuse_id)
        if dev is None:
            return
        dev.device_key_id = None
        dev.device_public_key = None
        dev.shared_key = None
        dev.secondary_device_key_id = None
        dev.local_shared_key = None

    def observe_heard(self, infuse_id: int, timestamp: float) -> None:
        """Update the time a packet was last received from a device"""
        if infuse_id not in self.devices:
            self.devices[infuse_id] = self.DeviceState(infuse_id)
        self.devices[infuse_id].last_heard = timestamp

    def observe_announce(self, infuse_id: int, announce: "readings.announce | readings.announce_v2") -> None:
        """Update the application a device has announced it is running"""
        if infuse_id not in self.devices:
            self.devices[infuse_id] = self.DeviceState(infuse_id)
        dev = self.devices[infuse_id]
        v = announce.version
        dev.application_id = announce.application
        dev.application_version = f"{v.major}.{v.minor}.{v.revision}+{v.build_num:08x}"

    def known_devices(self, gateway: int | None) -> dict[int, dict]:
        """Summary of known devices for `ClientNotificationObservedDevices`"""
        known: dict[int, dict] = {}
        for infuse_id, state in self.devices.items():
            info: dict[str, int | float | str | bool] = {}
            if state.network_id is not None:
                info["network_id"] = state.network_id
            if state.device_key_id is not None:
                info["device_key_id"] = state.device_key_id
            if state.last_heard is not None:
                info["last_heard"] = state.last_heard
            if state.application_id is not None:
                info["application_id"] = state.application_id
            if state.application_version is not None:
                info["application_version"] = state.application_version
            if infuse_id == gateway:
                info["gateway"] = True
            known[infuse_id] = info
        return known

    def observe_secondary_remote_public_key(self, infuse_id: int, secondary_pub_key: bytes):
        if not self.is_local_root(secondary_pub_key):
            return
        if infuse_id not in self.devices:
            return
        dev = self.devices[infuse_id]
        assert self._local_root is not None
        assert self._local_root_public is not None
        assert dev.device_public_key is not None
        device_public_key = x25519.X25519PublicKey.from_public_bytes(dev.device_public_key)
        dev.secondary_device_key_id = self.get_device_key_id(self._local_root_public, dev.device_public_key)
        dev.local_shared_key = self._local_root.exchange(device_public_key)

    @contextmanager
    def _with_cache(self):
        with self._cache_lock as _lock, shelve.open(str(self._cache_path)) as cache:
            yield cache

    def _update_cache(self, infuse_id: int, device_pub_key: bytes, shared_key: bytes):
        if self._cache_path is None:
            return
        infuse_id_str = f"{infuse_id:016x}"
        with self._with_cache() as cache:
            cache[infuse_id_str] = {"public_key": device_pub_key, "shared_key": shared_key}

    def _from_cache(self, infuse_id: int, device_pub_key: bytes) -> bytes | None:
        if self._cache_path is None:
            return None
        infuse_id_str = f"{infuse_id:016x}"
        with self._with_cache() as cache:
            state = cache.get(infuse_id_str, None)
            if state is None or state["public_key"] != device_pub_key:
                return None
            return state["shared_key"]

    def observe_security_state(
        self,
        infuse_id: int,
        cloud_pub_key: bytes,
        device_pub_key: bytes,
        network_id: int,
        challenge: bytes,
        challenge_resp_type: int,
        challenge_resp: bytes,
    ) -> None:
        """Update device state based on security_state response"""
        if infuse_id not in self.devices:
            self.devices[infuse_id] = self.DeviceState(infuse_id)
        device_key_id = self.get_device_key_id(cloud_pub_key, device_pub_key)
        self.devices[infuse_id].device_key_id = device_key_id
        self.devices[infuse_id].network_id = network_id
        self.devices[infuse_id].device_public_key = device_pub_key

        # Device keys derived from the local root can be computed without the cloud
        if self._local_root is not None and self.is_local_root(cloud_pub_key):
            device_public_key = x25519.X25519PublicKey.from_public_bytes(device_pub_key)
            self.devices[infuse_id].shared_key = self._local_root.exchange(device_public_key)
            return

        # Try the cache first
        cache_key = self._from_cache(infuse_id, device_pub_key)
        if cache_key is not None:
            self.devices[infuse_id].shared_key = cache_key
            return

        client = Client(base_url=get_active_profile_base_url()).with_headers(get_api_auth_header())
        with client as client:
            security_state = SecurityState(
                base64.b64encode(cloud_pub_key).decode("utf-8"),
                base64.b64encode(device_pub_key).decode("utf-8"),
                network_id,
                base64.b64encode(challenge).decode("utf-8"),
                challenge_resp_type,
                base64.b64encode(challenge_resp).decode("utf-8"),
            )
            body = GetDeviceSharedSecretBody(f"{infuse_id:016x}", security_state)
            response = get_device_shared_secret.sync_detailed(client=client, body=body)
            if response.parsed is None:
                raise DeviceKeyQueryFailed(infuse_id, format_api_error(response), body.to_dict())
            else:
                key = base64.b64decode(response.parsed.key)
                self.devices[infuse_id].shared_key = key
                self._update_cache(infuse_id, device_pub_key, key)

    @staticmethod
    def get_device_key_id(cloud_pub_key: bytes, device_pub_key: bytes) -> int:
        """Get device key ID for a given cloud and device public key"""
        return binascii.crc32(cloud_pub_key + device_pub_key) & 0x00FFFFFF

    def _network_key(self, network_id: int, interface: bytes, gps_time: int) -> bytes:
        if network_id not in self._network_keys:
            try:
                info = load_network(network_id)
            except FileNotFoundError:
                raise UnknownNetworkError(network_id) from None
            self._network_keys[network_id] = info["key"]
        base = self._network_keys[network_id]
        time_idx = gps_time // (60 * 60 * 24)

        key_id = (network_id, interface, time_idx)
        if key_id not in self._derived_keys:
            self._derived_keys[key_id] = hkdf_derive(base, time_idx.to_bytes(4, "little"), interface)

        return self._derived_keys[key_id]

    def has_public_key(self, infuse_id: int) -> bool:
        """Does the database have the public key for this device?"""
        if infuse_id not in self.devices:
            return False
        return self.devices[infuse_id].device_public_key is not None

    def has_shared_key(self, infuse_id: int) -> bool:
        """Does the database have the shared key for this device?"""
        if infuse_id not in self.devices:
            return False
        return self.devices[infuse_id].shared_key is not None

    def has_network_id(self, infuse_id: int) -> bool:
        """Does the database know the network ID for this device?"""
        if infuse_id not in self.devices:
            return False
        return self.devices[infuse_id].network_id is not None

    def infuse_id_from_bluetooth(self, bt_addr: InterfaceAddress.BluetoothLeAddr) -> int | None:
        """Get Bluetooth infuse_id associated with device"""
        return self.bt_addr.get(bt_addr, None)

    def _get_network_key(self, infuse_id: int, name: bytes, gps_time: int, network_id: int | None = None) -> bytes:
        if network_id is not None:
            return self._network_key(network_id, name, gps_time)
        if infuse_id not in self.devices:
            raise DeviceUnknownNetworkKey(infuse_id, name)
        network_id = self.devices[infuse_id].network_id
        if network_id is None:
            raise DeviceUnknownNetworkKey(infuse_id, name)
        return self._network_key(network_id, name, gps_time)

    def _get_device_key(
        self, infuse_id: int, name: bytes, gps_time: int, key_id: int | None = None
    ) -> tuple[int, bytes]:
        if infuse_id not in self.devices:
            raise DeviceUnknownDeviceKey(infuse_id, name, key_id)
        d = self.devices[infuse_id]
        if key_id is None:
            if d.secondary_device_key_id:
                key_id = d.secondary_device_key_id
                base = d.local_shared_key
            else:
                key_id = d.device_key_id
                base = d.shared_key
        elif key_id == d.device_key_id:
            base = d.shared_key
        elif key_id == d.secondary_device_key_id:
            base = d.local_shared_key
        else:
            raise DeviceUnknownDeviceKey(infuse_id, name, key_id)
        if base is None:
            raise DeviceUnknownDeviceKey(infuse_id, name, key_id)
        assert key_id is not None
        time_idx = gps_time // (60 * 60 * 24)
        return key_id, hkdf_derive(base, time_idx.to_bytes(4, "little"), name)

    def serial_network_key(self, infuse_id: int, gps_time: int, network_id: int | None = None) -> bytes:
        """Network key for serial interface"""
        return self._get_network_key(infuse_id, b"serial", gps_time, network_id)

    def serial_device_key(self, infuse_id: int, gps_time: int, key_id: int | None = None) -> tuple[int, bytes]:
        """Device key for serial interface"""
        return self._get_device_key(infuse_id, b"serial", gps_time, key_id)

    def bt_adv_network_key(self, infuse_id: int, gps_time: int, network_id: int | None = None) -> bytes:
        """Network key for Bluetooth advertising interface"""
        return self._get_network_key(infuse_id, b"bt_adv", gps_time, network_id)

    def bt_adv_device_key(self, infuse_id: int, gps_time: int, key_id: int | None = None) -> tuple[int, bytes]:
        """Device key for Bluetooth advertising interface"""
        return self._get_device_key(infuse_id, b"bt_adv", gps_time, key_id)

    def bt_gatt_network_key(self, infuse_id: int, gps_time: int, network_id: int | None = None) -> bytes:
        """Network key for Bluetooth advertising interface"""
        return self._get_network_key(infuse_id, b"bt_gatt", gps_time, network_id)

    def bt_gatt_device_key(self, infuse_id: int, gps_time: int, key_id: int | None = None) -> tuple[int, bytes]:
        """Device key for Bluetooth advertising interface"""
        return self._get_device_key(infuse_id, b"bt_gatt", gps_time, key_id)

    def udp_network_key(self, infuse_id: int, gps_time: int, network_id: int | None = None) -> bytes:
        """Network key for UDP interface"""
        return self._get_network_key(infuse_id, b"udp", gps_time, network_id)

    def udp_device_key(self, infuse_id: int, gps_time: int, key_id: int | None = None) -> tuple[int, bytes]:
        """Device key for UDP interface"""
        return self._get_device_key(infuse_id, b"udp", gps_time, key_id)
