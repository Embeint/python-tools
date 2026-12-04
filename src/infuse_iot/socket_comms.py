#!/usr/bin/env python3

import enum
import json
import random
import select
import socket
import struct
import sys
import threading
import time
from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast

from typing_extensions import Self

from infuse_iot.common import InfuseType
from infuse_iot.epacket.packet import HopReceived, PacketOutput, PacketReceived
from infuse_iot.generated.tdf_definitions import readings
from infuse_iot.tdf import TDF


def default_multicast_address(port: int = 8751) -> tuple[str, int]:
    return ("224.1.1.1", port)


class ClientNotification:
    class Type(enum.IntEnum):
        EPACKET_RECV = 0
        CONNECTION_FAILED = 1
        CONNECTION_CREATED = 2
        CONNECTION_DROPPED = 3
        KNOWN_DEVICES = 4
        COMMS_CHECK = 5

    def to_json(self) -> dict:
        """Convert class to json dictionary"""
        raise NotImplementedError

    @classmethod
    def from_json(cls, values: dict) -> Self:
        """Reconstruct class from json dictionary"""

        if values["type"] == cls.Type.EPACKET_RECV:
            return cast(Self, ClientNotificationEpacketReceived.from_json(values))
        elif values["type"] == cls.Type.CONNECTION_FAILED:
            return cast(Self, ClientNotificationConnectionFailed.from_json(values))
        elif values["type"] == cls.Type.CONNECTION_CREATED:
            return cast(Self, ClientNotificationConnectionCreated.from_json(values))
        elif values["type"] == cls.Type.CONNECTION_DROPPED:
            return cast(Self, ClientNotificationConnectionDropped.from_json(values))
        elif values["type"] == cls.Type.KNOWN_DEVICES:
            return cast(Self, ClientNotificationObservedDevices.from_json(values))
        elif values["type"] == cls.Type.COMMS_CHECK:
            return cast(Self, ClientNotificationCommsCheck.from_json(values))
        raise NotImplementedError(f"Unknown notification: {values}")


class ClientNotificationEpacketReceived(ClientNotification):
    TYPE = ClientNotification.Type.EPACKET_RECV

    def __init__(self, epacket: PacketReceived):
        self.epacket = epacket

    def to_json(self) -> dict:
        """Convert class to json dictionary"""
        return {"type": int(self.TYPE), "epacket": self.epacket.to_json()}

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(PacketReceived.from_json(values["epacket"]))


class ClientNotificationObservedDevices(ClientNotification):
    """Devices known to the gateway, keyed by Infuse ID.

    Each device dictionary contains the following optional keys:
        network_id: Network key identifier
        device_key_id: Device key identifier
        gateway: True for the gateway device
        last_heard: Unix timestamp of the last packet received from the device
        application_id: Application ID from the last announce packet
        application_version: Application version (`major.minor.revision+build`) from the last announce packet
    """

    TYPE = ClientNotification.Type.KNOWN_DEVICES

    def __init__(self, devices: dict[int, dict]):
        self.devices = devices

    def to_json(self) -> dict:
        """Convert class to json dictionary"""
        return {"type": int(self.TYPE), "devices": json.dumps(self.devices)}

    @classmethod
    def from_json(cls, values: dict) -> Self:
        raw = json.loads(values["devices"])
        decoded = {int(k): v for k, v in raw.items()}
        return cls(decoded)


class ClientNotificationCommsCheck(ClientNotification):
    TYPE = ClientNotification.Type.COMMS_CHECK

    def __init__(self):
        pass

    def to_json(self) -> dict:
        """Convert class to json dictionary"""
        return {"type": int(self.TYPE)}

    @classmethod
    def from_json(cls, _values: dict) -> Self:
        return cls()


class ClientNotificationConnection(ClientNotification):
    TYPE = 0

    def __init__(self, infuse_id: int):
        self.infuse_id = infuse_id

    def to_json(self) -> dict:
        return {"type": int(self.TYPE), "infuse_id": self.infuse_id}

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(values["infuse_id"])


class ClientNotificationConnectionResult(ClientNotificationConnection):
    """Result of a connection request.

    `request_id` identifies the request the result applies to. Results without one apply to every pending request
    for the device.
    """

    def __init__(self, infuse_id: int, request_id: int | None):
        super().__init__(infuse_id)
        self.request_id = request_id

    def answers(self, infuse_id: int, request_id: int) -> bool:
        """Whether this result applies to a connection request"""
        return self.infuse_id == infuse_id and self.request_id in (None, request_id)


class ClientNotificationConnectionFailed(ClientNotificationConnectionResult):
    """Connection to device failed"""

    TYPE = ClientNotificationConnection.Type.CONNECTION_FAILED

    def __init__(self, infuse_id: int, reason: str, request_id: int | None = None):
        super().__init__(infuse_id, request_id)
        self.reason = reason

    def to_json(self) -> dict:
        return {
            "type": int(self.TYPE),
            "infuse_id": self.infuse_id,
            "reason": self.reason,
            "request_id": self.request_id,
        }

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(values["infuse_id"], values["reason"], values.get("request_id"))


class ClientNotificationConnectionCreated(ClientNotificationConnectionResult):
    """Connection to device has been created"""

    TYPE = ClientNotificationConnection.Type.CONNECTION_CREATED

    def __init__(self, infuse_id: int, max_payload: int, request_id: int | None = None):
        super().__init__(infuse_id, request_id)
        self.max_payload = max_payload

    def to_json(self) -> dict:
        return {
            "type": int(self.TYPE),
            "infuse_id": self.infuse_id,
            "max_payload": self.max_payload,
            "request_id": self.request_id,
        }

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(values["infuse_id"], values["max_payload"], values.get("request_id"))


class ClientNotificationConnectionDropped(ClientNotificationConnection):
    """Connection to device has been lost"""

    TYPE = ClientNotificationConnection.Type.CONNECTION_DROPPED


class GatewayRequest:
    class Type(enum.IntEnum):
        EPACKET_SEND = 0
        CONNECTION_REQUEST = 1
        CONNECTION_RELEASE = 2
        KNOWN_DEVICES = 3
        COMMS_CHECK = 4

    def to_json(self) -> dict:
        """Convert class to json dictionary"""
        raise NotImplementedError

    @classmethod
    def from_json(cls, values: dict) -> Self:
        """Reconstruct class from json dictionary"""
        if values["type"] == cls.Type.EPACKET_SEND:
            return cast(Self, GatewayRequestEpacketSend.from_json(values))
        elif values["type"] == cls.Type.CONNECTION_REQUEST:
            return cast(Self, GatewayRequestConnectionRequest.from_json(values))
        elif values["type"] == cls.Type.CONNECTION_RELEASE:
            return cast(Self, GatewayRequestConnectionRelease.from_json(values))
        elif values["type"] == cls.Type.KNOWN_DEVICES:
            return cast(Self, GatewayRequestObservedDevices.from_json(values))
        elif values["type"] == cls.Type.COMMS_CHECK:
            return cast(Self, GatewayRequestCommsCheck.from_json(values))
        raise NotImplementedError(f"Unknown request: {values}")


class GatewayRequestEpacketSend(GatewayRequest):
    """Request packet to be forwarded to device"""

    TYPE = GatewayRequest.Type.EPACKET_SEND

    def __init__(self, epacket: PacketOutput):
        self.epacket = epacket

    def to_json(self) -> dict:
        return {"type": int(self.TYPE), "epacket": self.epacket.to_json()}

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(PacketOutput.from_json(values["epacket"]))


class GatewayRequestObservedDevices(GatewayRequest):
    """Request list of known devices"""

    TYPE = GatewayRequest.Type.KNOWN_DEVICES

    def __init__(self):
        pass

    def to_json(self) -> dict:
        return {"type": int(self.TYPE)}

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls()


class GatewayRequestCommsCheck(GatewayRequest):
    """Request packet to be forwarded to device"""

    TYPE = GatewayRequest.Type.COMMS_CHECK

    def __init__(self):
        pass

    def to_json(self) -> dict:
        return {"type": int(self.TYPE)}

    @classmethod
    def from_json(cls, _values: dict) -> Self:
        return cls()


class GatewayRequestConnection(GatewayRequest):
    TYPE = 0

    def __init__(self, infuse_id: int):
        self.infuse_id = infuse_id

    def to_json(self) -> dict:
        return {"type": int(self.TYPE), "infuse_id": self.infuse_id}

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(values["infuse_id"])


class GatewayRequestConnectionRequest(GatewayRequestConnection):
    """Request connection context to device"""

    TYPE = GatewayRequestConnection.Type.CONNECTION_REQUEST

    class DataType(enum.IntFlag):
        COMMAND = 1
        DATA = 2
        LOGGING = 4

    def __init__(self, infuse_id: int, data_types: DataType, timeout_ms: int, request_id: int | None = None):
        super().__init__(infuse_id)
        self.data_types = data_types
        self.timeout_ms = timeout_ms
        # Identifies the requesting client to the gateway. Requests without one are interchangeable.
        self.request_id = request_id

    def to_json(self) -> dict:
        return {
            "type": int(self.TYPE),
            "infuse_id": self.infuse_id,
            "data_types": self.data_types,
            "timeout": self.timeout_ms,
            "request_id": self.request_id,
        }

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(values["infuse_id"], values["data_types"], values["timeout"], values.get("request_id"))


class GatewayRequestConnectionRelease(GatewayRequestConnection):
    """Release connection context to device"""

    TYPE = GatewayRequestConnection.Type.CONNECTION_RELEASE

    def __init__(self, infuse_id: int, request_id: int | None = None):
        super().__init__(infuse_id)
        # The `request_id` of the connection request being released
        self.request_id = request_id

    def to_json(self) -> dict:
        return {"type": int(self.TYPE), "infuse_id": self.infuse_id, "request_id": self.request_id}

    @classmethod
    def from_json(cls, values: dict) -> Self:
        return cls(values["infuse_id"], values.get("request_id"))


class LocalServer:
    def __init__(self, multicast_address):
        # Multicast output socket
        self._output_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._output_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        self._output_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton("127.0.0.1"))
        self._output_addr = multicast_address
        if sys.platform == "win32":
            # On Windows, trying to send to a multicast socket that has no receivers in the group will result in an
            # error. To avoid this, we add the output socket to the group, even though we don't expect to receive
            # anything on it.
            mreq = struct.pack("4s4s", socket.inet_aton(multicast_address[0]), socket.inet_aton("127.0.0.1"))
            self._output_sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        # Single input socket
        unicast_address = ("localhost", multicast_address[1] + 1)
        self._input_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._input_sock.bind(unicast_address)
        self._input_sock.settimeout(0.2)

    def broadcast(self, notification: ClientNotification):
        self._output_sock.sendto(json.dumps(notification.to_json()).encode("utf-8"), self._output_addr)

    def receive(self) -> GatewayRequest | None:
        try:
            data, _ = self._input_sock.recvfrom(8192)
        except TimeoutError:
            return None
        return GatewayRequest.from_json(json.loads(data.decode("utf-8")))

    def close(self):
        self._input_sock.close()
        self._output_sock.close()


class LocalClient:
    # Gateways finish security setup after the Bluetooth connection timeout expires.
    CONNECTION_RESPONSE_MARGIN_S = 5.0

    def __init__(self, multicast_address, rx_timeout=0.2):
        # Multicast input socket
        self._input_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._input_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if sys.platform == "win32":
            self._input_sock.bind(("127.0.0.1", multicast_address[1]))
        else:
            self._input_sock.bind(multicast_address)
        mreq = struct.pack("4s4s", socket.inet_aton(multicast_address[0]), socket.inet_aton("127.0.0.1"))
        self._input_sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        self._input_sock.settimeout(rx_timeout)
        # Unicast output socket
        self._output_addr = ("localhost", multicast_address[1] + 1)
        self._output_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self._rx_lock = threading.Lock()
        # Connection context
        self._connection_id = None
        self._request_id = 0

    def set_rx_timeout(self, timeout):
        self._input_sock.settimeout(timeout)

    def send(self, request: GatewayRequest):
        self._output_sock.sendto(json.dumps(request.to_json()).encode("utf-8"), self._output_addr)

    def receive(self, timeout: float | None = None) -> ClientNotification | None:
        """Receive a notification, optionally limiting the configured socket timeout."""
        if timeout is None:
            with self._rx_lock:
                return self._recv()
        timeout = max(timeout, 0)
        expiry = time.monotonic() + timeout
        # Another thread could read the datagram between select and recvfrom, so readers are serialised.
        if not self._rx_lock.acquire(timeout=timeout):
            return None
        try:
            # Wait with select rather than changing the timeout shared by threads using this socket.
            # Clamp to the requested timeout, as coarse clocks can round the remaining time above it.
            remaining = min(timeout, max(expiry - time.monotonic(), 0))
            configured = self._input_sock.gettimeout()
            limit = remaining if configured is None else min(remaining, configured)
            readable, _, _ = select.select([self._input_sock], [], [], limit)
            if not readable:
                return None
            return self._recv()
        finally:
            self._rx_lock.release()

    def _recv(self) -> ClientNotification | None:
        try:
            data, _ = self._input_sock.recvfrom(8192)
        except TimeoutError:
            return None
        return ClientNotification.from_json(json.loads(data.decode("utf-8")))

    def comms_check(self, timeout: float = 0.5) -> bool:
        expiry = time.monotonic() + timeout
        self.send(GatewayRequestCommsCheck())
        while (remaining := expiry - time.monotonic()) > 0:
            rsp = self.receive(timeout=remaining)
            if rsp is None:
                continue
            if not isinstance(rsp, ClientNotificationCommsCheck):
                continue
            return True
        return False

    def connection_create(
        self, infuse_id: int, data_types: GatewayRequestConnectionRequest.DataType, timeout_ms: int
    ) -> int:
        if self._connection_id is not None:
            raise RuntimeError("Client already has a connection context")
        self._connection_id = infuse_id
        # Other clients may be requesting the same device, so the gateway reports results per request.
        self._request_id = random.getrandbits(48)

        # Send the request for the connection
        req = GatewayRequestConnectionRequest(infuse_id, data_types, timeout_ms, self._request_id)
        try:
            self.send(req)
            expiry = time.monotonic() + timeout_ms / 1000 + self.CONNECTION_RESPONSE_MARGIN_S
            # Notifications are broadcast to every client, including results of other clients' requests.
            while (remaining := expiry - time.monotonic()) > 0:
                rsp = self.receive(timeout=remaining)
                if not isinstance(rsp, (ClientNotificationConnectionCreated, ClientNotificationConnectionFailed)):
                    continue
                if not rsp.answers(infuse_id, self._request_id):
                    continue
                if isinstance(rsp, ClientNotificationConnectionCreated):
                    return rsp.max_payload
                self._connection_id = None
                raise ConnectionRefusedError(rsp.reason)
            raise TimeoutError(f"Timed out connecting to {infuse_id:016x}")
        except BaseException:
            # Cancel requests that may still be pending on the gateway. A rejected request has no context to release.
            try:
                self.connection_release()
            except OSError:
                pass
            raise

    def connection_dropped(self, notification: ClientNotification | None) -> bool:
        """Whether a notification reports the loss of this client's connection."""
        return (
            isinstance(notification, ClientNotificationConnectionDropped)
            and self._connection_id is not None
            and notification.infuse_id == self._connection_id
        )

    def connection_release(self):
        if self._connection_id is None:
            return
        req = GatewayRequestConnectionRelease(self._connection_id, self._request_id)
        self.send(req)
        self._connection_id = None

    @contextmanager
    def connection(self, infuse_id: int, data_types: GatewayRequestConnectionRequest.DataType, timeout_ms: int = 10000):
        max_payload = self.connection_create(infuse_id, data_types, timeout_ms)
        try:
            yield max_payload
        finally:
            self.connection_release()

    def close(self):
        try:
            # Cleanup any lingering connection context
            if self._connection_id is not None:
                self.connection_release()
        finally:
            self._input_sock.close()
            self._output_sock.close()

    def receive_tdf(self) -> ClientNotificationEpacketReceived | None:
        msg = self.receive()
        if msg is None:
            return None
        if not isinstance(msg, ClientNotificationEpacketReceived):
            return None
        if msg.epacket.ptype != InfuseType.TDF:
            return None
        return msg

    def observe_announce(self) -> Generator[tuple[HopReceived, readings.announce | readings.announce_v2], None, None]:
        decoder = TDF()
        while True:
            msg = self.receive()
            if msg is None:
                continue
            if not isinstance(msg, ClientNotificationEpacketReceived):
                continue
            if msg.epacket.ptype != InfuseType.TDF:
                continue
            source = msg.epacket.route[0]

            for tdf in decoder.decode(msg.epacket.payload):
                if isinstance(tdf.data[0], readings.announce):
                    yield (source, tdf.data[0])
                if isinstance(tdf.data[0], readings.announce_v2):
                    yield (source, tdf.data[0])


class LocalClientChannel(LocalClient):
    """`LocalClient` interface to a socket shared through a `LocalClientMux`

    Each channel receives every notification from the gateway, in its own queue, and has its own
    connection context. Channels are independent, so each can be used from a different thread.
    """

    def __init__(self, mux: "LocalClientMux", rx_timeout: float | None, max_queued: int):
        # The sockets belong to the multiplexer
        self._mux = mux
        self._rx_timeout = rx_timeout
        # The oldest notifications are discarded when the queue is full, so a channel that hasn't
        # been read for a while still receives the responses to new requests.
        self._queue: deque[ClientNotification] = deque(maxlen=max_queued)
        self._queue_cond = threading.Condition()
        self._connection_id = None
        self._request_id = 0

    def _deliver(self, notification: ClientNotification) -> None:
        with self._queue_cond:
            self._queue.append(notification)
            self._queue_cond.notify()

    def set_rx_timeout(self, timeout):
        self._rx_timeout = timeout

    def send(self, request: GatewayRequest):
        self._mux.send(request)

    def receive(self, timeout: float | None = None) -> ClientNotification | None:
        """Receive a notification, optionally limiting the configured receive timeout."""
        # As for a socket timeout, None waits indefinitely
        limits = [t for t in (timeout, self._rx_timeout) if t is not None]
        limit = max(min(limits), 0) if limits else None
        with self._queue_cond:
            if not self._queue_cond.wait_for(lambda: self._queue, limit):
                return None
            return self._queue.popleft()

    def discard_pending(self) -> None:
        """Discard notifications that have been received but not read"""
        with self._queue_cond:
            self._queue.clear()

    def connection_create(
        self, infuse_id: int, data_types: GatewayRequestConnectionRequest.DataType, timeout_ms: int
    ) -> int:
        # Notifications queued before the request can't be responses to it
        self.discard_pending()
        return super().connection_create(infuse_id, data_types, timeout_ms)

    def close(self):
        try:
            # Cleanup any lingering connection context
            if self._connection_id is not None:
                self.connection_release()
        finally:
            self._mux.remove_channel(self)


class LocalClientMux:
    """Share a single gateway client socket between multiple users

    Every `LocalClient` receives every notification from the gateway on its own socket. Applications
    that run concurrent requests (e.g. RPCs to many devices from a thread pool) would need a socket
    per thread, each parsing every notification and dropping notifications while it isn't being read.

    The multiplexer receives each notification once, on a background thread, and delivers it to
    every channel created with `channel()`. Channels have the same interface as `LocalClient`.
    """

    # Larger buffer for bursts of notifications while the reader thread is busy
    RX_BUFFER = 1024 * 1024
    RX_POLL_S = 0.2

    def __init__(self, multicast_address):
        self._client = LocalClient(multicast_address, self.RX_POLL_S)
        try:
            self._client._input_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.RX_BUFFER)
        except OSError:
            pass
        self._channels: list[LocalClientChannel] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="local-client-mux", daemon=True)
        self._thread.start()

    def channel(self, rx_timeout: float | None = 0.2, max_queued: int = 1000) -> LocalClientChannel:
        """Create a channel, which receives the notifications from this point onwards"""
        channel = LocalClientChannel(self, rx_timeout, max_queued)
        with self._lock:
            self._channels.append(channel)
        return channel

    def remove_channel(self, channel: LocalClientChannel) -> None:
        with self._lock:
            if channel in self._channels:
                self._channels.remove(channel)

    def send(self, request: GatewayRequest):
        self._client.send(request)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                notification = self._client.receive()
            except (ValueError, KeyError):
                # Malformed or unknown notification
                continue
            except OSError:
                if self._stop.is_set():
                    break
                # Transient socket error (e.g. ICMP errors reported on Windows)
                time.sleep(self.RX_POLL_S)
                continue
            if notification is None:
                continue
            with self._lock:
                channels = list(self._channels)
            for channel in channels:
                channel._deliver(notification)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2 * self.RX_POLL_S + 1.0)
        self._client.close()
