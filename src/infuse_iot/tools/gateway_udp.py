#!/usr/bin/env python3

"""Local UDP server acting as a gateway for devices using the ePacket UDP interface"""

__author__ = "Jordan Yates"
__copyright__ = "Copyright 2026, Embeint Holdings Pty Ltd"

import argparse
import ctypes
import random
import socket
import threading
import time
from collections.abc import Callable

import cryptography.exceptions
import httpx

import infuse_iot.definitions.rpc as defs
import infuse_iot.definitions.tdf as tdf_defs
from infuse_iot import tdf
from infuse_iot.commands import InfuseCommand
from infuse_iot.common import InfuseID, InfuseType
from infuse_iot.database import (
    DeviceDatabase,
    DeviceKeyChangedError,
    DeviceKeyQueryFailed,
    NoKeyError,
    UnknownNetworkError,
)
from infuse_iot.epacket import interface
from infuse_iot.epacket.packet import (
    Auth,
    CtypeUdpFrame,
    Flags,
    HopReceived,
    PacketReceived,
)
from infuse_iot.socket_comms import (
    ClientNotification,
    ClientNotificationCommsCheck,
    ClientNotificationConnectionCreated,
    ClientNotificationConnectionFailed,
    ClientNotificationEpacketReceived,
    ClientNotificationObservedDevices,
    GatewayRequest,
    GatewayRequestCommsCheck,
    GatewayRequestConnectionRelease,
    GatewayRequestConnectionRequest,
    GatewayRequestEpacketSend,
    GatewayRequestObservedDevices,
    LocalServer,
)
from infuse_iot.util.argparse import ValidFile, add_server_port_parser
from infuse_iot.util.console import Console
from infuse_iot.util.local_rpc_server import LocalRpcServer
from infuse_iot.util.threading import SignaledThread

# UDP devices connect to the server directly, there is no local gateway device
NO_GATEWAY_REASON = "UDP server has no local gateway device, address devices by ID"

KeyQueryCallback = Callable[[bool, str | None], None]


class UdpGateway:
    """Route packets between devices on the UDP interface and local clients"""

    # Largest ePacket UDP packet the device interface supports
    MAX_PACKET = 548
    MAX_PAYLOAD = MAX_PACKET - ctypes.sizeof(CtypeUdpFrame) - 16
    KEY_QUERY_TIMEOUT_S = 2.0

    def __init__(
        self,
        sock: socket.socket,
        ddb: DeviceDatabase,
        server: LocalServer | None,
        network_id: int,
    ):
        self._sock = sock
        self._ddb = ddb
        self._server = server
        self._network_id = network_id
        self._rpc = LocalRpcServer(ddb)
        self._tdf_decoder = tdf.TDF()
        self._lock = threading.Lock()
        # Last address each device was heard from
        self._addresses: dict[int, tuple[str, int]] = {}
        # Pending device key queries
        self._key_queries: dict[int, tuple[threading.Timer, list[KeyQueryCallback]]] = {}
        self._unknown_networks: set[int] = set()
        # Last sequence number sent to each device
        self._sequences: dict[int, int] = {}

    def broadcast(self, notification: ClientNotification):
        if self._server is None:
            return
        try:
            self._server.broadcast(notification)
        except OSError as e:
            Console.log_error(f"Failed to broadcast notification: {e}")

    def _next_sequence(self, infuse_id: int) -> int:
        with self._lock:
            sequence = (self._sequences.get(infuse_id, 0) + 1) & 0xFFFF
            self._sequences[infuse_id] = sequence
        return sequence

    def _send(
        self, infuse_id: int, ptype: InfuseType, auth: Auth, payload: bytes, addr: tuple[str, int] | None = None
    ) -> bool:
        if addr is None:
            addr = self._addresses.get(infuse_id)
        if addr is None:
            Console.log_error(f"{infuse_id:016x}: Device has not been observed over UDP")
            return False
        try:
            encrypted = CtypeUdpFrame.encrypt(
                self._ddb, infuse_id, ptype, auth, payload, self._next_sequence(infuse_id)
            )
        except NoKeyError as e:
            Console.log_error(f"{infuse_id:016x}: No key to encrypt packet ({e})")
            return False
        Console.log_tx(ptype, len(encrypted))
        self._sock.sendto(encrypted, addr)
        return True

    # Device key handling

    def query_device_key(
        self, infuse_id: int, cb: KeyQueryCallback | None = None, addr: tuple[str, int] | None = None
    ) -> None:
        """Query the device public key through the `security_state` RPC to derive the device key

        `addr` overrides the last authenticated address of the device, for querying in response
        to packets that could not be decrypted.
        """
        with self._lock:
            pending = self._key_queries.get(infuse_id)
            if pending is not None:
                if cb is not None:
                    pending[1].append(cb)
                return
            timer = threading.Timer(
                self.KEY_QUERY_TIMEOUT_S, self._key_query_complete, (infuse_id, False, "Device key query timed out")
            )
            timer.daemon = True
            self._key_queries[infuse_id] = (timer, [cb] if cb is not None else [])

        # The device key ID is in the header of device encrypted packets, the network ID is not
        if not self._ddb.has_network_id(infuse_id):
            self._ddb.observe_device(infuse_id, network_id=self._network_id)

        challenge = random.randbytes(16)
        cmd = self._rpc.generate_udp(
            infuse_id, defs.security_state.COMMAND_ID, challenge, Auth.NETWORK, self._security_state_done, challenge
        )
        timer.start()
        if not self._send(infuse_id, cmd.ptype, Auth.NETWORK, cmd.payload, addr):
            self._key_query_complete(infuse_id, False, "Failed to send device key query")

    def wait_device_key(self, infuse_id: int) -> tuple[bool, str | None]:
        """Query the device key, blocking until the query completes"""
        done = threading.Event()
        result: tuple[bool, str | None] = (False, "Device key query timed out")

        def complete(success: bool, reason: str | None):
            nonlocal result
            result = (success, reason)
            done.set()

        self.query_device_key(infuse_id, complete)
        done.wait(self.KEY_QUERY_TIMEOUT_S + 1.0)
        return result

    def _key_query_complete(self, infuse_id: int, success: bool, reason: str | None) -> None:
        with self._lock:
            pending = self._key_queries.pop(infuse_id, None)
        if pending is None:
            return
        timer, callbacks = pending
        timer.cancel()
        if not success:
            Console.log_error(f"{infuse_id:016x}: {reason}")
        for cb in callbacks:
            cb(success, reason)

    def _security_state_done(self, pkt: PacketReceived, rc: int, response: bytes, challenge: bytes):
        infuse_id = pkt.route[0].infuse_id
        if rc != 0:
            self._key_query_complete(infuse_id, False, f"Device key query failed (RPC error {rc})")
            return

        try:
            decoded = defs.security_state.response.vla_from_buffer_copy(response)
        except ValueError:
            self._key_query_complete(infuse_id, False, f"Malformed device key query response ({len(response)} bytes)")
            return
        cloud_public_key = bytes(decoded.cloud_public_key)
        device_public_key = bytes(decoded.device_public_key)

        # The response is authenticated, so any change in device keys can now be trusted
        dev = self._ddb.devices.get(infuse_id)
        if dev is not None and dev.device_public_key not in (None, device_public_key):
            Console.log_info(f"{infuse_id:016x}: Device key changed")
            self._ddb.reset_device_key(infuse_id)

        try:
            self._ddb.observe_security_state(
                infuse_id,
                cloud_public_key,
                device_public_key,
                decoded.network_id,
                challenge,
                decoded.challenge_response_type,
                bytes(decoded.challenge_response),
            )
        except DeviceKeyQueryFailed as e:
            self._key_query_complete(infuse_id, False, f"Cloud error while querying device shared keys: {e.error}")
            return
        except httpx.RequestError as e:
            self._key_query_complete(infuse_id, False, f"No response from cloud while querying device shared keys {e}")
            return

        source = "local key" if self._ddb.is_local_root(cloud_public_key) else "cloud"
        key_id = self._ddb.devices[infuse_id].device_key_id
        Console.log_info(f"{infuse_id:016x}: Device key {key_id:06x} derived from {source}")
        self._key_query_complete(infuse_id, True, None)

    # Device packet handling

    def handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) <= ctypes.sizeof(CtypeUdpFrame) + 16:
            Console.log_error(f"{addr[0]}:{addr[1]}: Dropping {len(data)} byte packet (too short)")
            return
        header = CtypeUdpFrame.from_buffer_copy(data)
        infuse_id = header.device_id

        # Nothing in the packet is trusted until it decrypts, so failures must not update the
        # device address or keys. Key queries are sent to the packet source, but only the
        # (network authenticated) response updates the device state.
        try:
            hdr, decrypted = CtypeUdpFrame.decrypt(self._ddb, data)
        except DeviceKeyChangedError:
            Console.log_info(f"{infuse_id:016x}: Packet with new device key {header.key_metadata:06x}, querying...")
            self.query_device_key(infuse_id, addr=addr)
            return
        except UnknownNetworkError as e:
            network_id = e.args[0]
            if network_id not in self._unknown_networks:
                self._unknown_networks.add(network_id)
                Console.log_error(f"{infuse_id:016x}: Unknown network 0x{network_id:06x}")
            return
        except NoKeyError:
            Console.log_info(f"{infuse_id:016x}: Dropping {len(data)} byte packet to query device key...")
            self.query_device_key(infuse_id, addr=addr)
            return
        except cryptography.exceptions.InvalidTag:
            Console.log_error(f"{infuse_id:016x}: Failed to decrypt {len(data)} byte packet")
            return

        with self._lock:
            self._addresses[infuse_id] = addr

        auth = Auth.DEVICE if hdr.flags & Flags.ENCR_DEVICE else Auth.NETWORK
        hop = HopReceived(
            infuse_id,
            interface.ID.UDP,
            interface.Address(interface.Address.UdpAddr(addr[0], addr[1])),
            auth,
            hdr.key_metadata,
            hdr.gps_time,
            hdr.sequence,
            0,
        )
        pkt = PacketReceived([hop], hdr.type, bytes(decrypted))
        Console.log_rx(pkt.ptype, len(data))

        # Acknowledge the packet if requested, any response resets the device ACK state
        if hdr.flags & Flags.ACK_REQUEST:
            self._send(infuse_id, InfuseType.ACK, auth, hdr.sequence.to_bytes(2, "little"))

        self._ddb.observe_heard(infuse_id, time.time())
        if pkt.ptype == InfuseType.TDF:
            self._observe_tdfs(pkt)
        # Handle any local RPC responses
        self._rpc.handle(pkt)
        # Forward to clients
        self.broadcast(ClientNotificationEpacketReceived(pkt))

    def _observe_tdfs(self, pkt: PacketReceived) -> None:
        source = pkt.route[0].infuse_id
        try:
            for reading in self._tdf_decoder.decode(pkt.payload):
                if isinstance(reading.data[0], (tdf_defs.readings.announce, tdf_defs.readings.announce_v2)):
                    self._ddb.observe_announce(source, reading.data[0])
        except (ValueError, KeyError) as e:
            Console.log_error(f"Failed to decode TDFs from {source:016x} ({e})")

    # Client request handling

    def handle_request(self, req: GatewayRequest) -> None:
        if isinstance(req, GatewayRequestEpacketSend):
            self._handle_epacket_send(req)
        elif isinstance(req, GatewayRequestConnectionRequest):
            self._handle_conn_request(req)
        elif isinstance(req, GatewayRequestConnectionRelease):
            # UDP is connectionless, nothing to release
            pass
        elif isinstance(req, GatewayRequestObservedDevices):
            # There is no local gateway device
            self.broadcast(ClientNotificationObservedDevices(self._ddb.known_devices(None)))
        elif isinstance(req, GatewayRequestCommsCheck):
            self.broadcast(ClientNotificationCommsCheck())
        else:
            Console.log_error(f"Unhandled request {type(req)}")

    def _handle_epacket_send(self, req: GatewayRequestEpacketSend) -> None:
        pkt = req.epacket
        infuse_id = pkt.infuse_id
        if infuse_id == InfuseID.GATEWAY:
            Console.log_error(f"Dropping {pkt.ptype.name} packet: {NO_GATEWAY_REASON}")
            return
        if pkt.auth == Auth.DEVICE and not self._ddb.has_shared_key(infuse_id):
            success, _ = self.wait_device_key(infuse_id)
            if not success:
                return
        self._send(infuse_id, pkt.ptype, pkt.auth, pkt.payload)

    def _handle_conn_request(self, req: GatewayRequestConnectionRequest) -> None:
        infuse_id = req.infuse_id
        if infuse_id == InfuseID.GATEWAY:
            self.broadcast(ClientNotificationConnectionFailed(infuse_id, NO_GATEWAY_REASON, req.request_id))
            return
        if infuse_id not in self._addresses:
            self.broadcast(
                ClientNotificationConnectionFailed(
                    req.infuse_id, "Device has not been observed over UDP", req.request_id
                )
            )
            return
        if not self._ddb.has_shared_key(infuse_id):
            success, reason = self.wait_device_key(infuse_id)
            if not success:
                assert reason is not None
                self.broadcast(ClientNotificationConnectionFailed(req.infuse_id, reason, req.request_id))
                return
        # Connectionless, the device is reachable as long as it keeps sending
        self.broadcast(ClientNotificationConnectionCreated(req.infuse_id, self.MAX_PAYLOAD, req.request_id))


class SubCommand(InfuseCommand):
    THREAD_EXIT_TIMEOUT_S = 2.0

    @classmethod
    def add_parser(cls, parser):
        parser.add_argument(
            "--key",
            type=ValidFile,
            required=True,
            help="Cloud private key (X25519 PEM) matching the cloud public key the devices were built with",
        )
        parser.add_argument("--host", type=str, default="127.0.0.1", help="Address to listen on (default 127.0.0.1)")
        parser.add_argument("--port", type=int, default=3001, help="UDP port to listen on (default 3001)")
        parser.add_argument(
            "--network-id",
            type=lambda x: int(x, 0),
            default=0x000000,
            help="Network ID of connecting devices, used to query device keys (default 0x000000)",
        )
        parser.add_argument(
            "--display-only",
            "-d",
            action="store_true",
            help="No local client server, only display received packets",
        )
        add_server_port_parser(parser)

    def __init__(self, args: argparse.Namespace):
        self._ddb = DeviceDatabase(args.key)
        self._server = None if args.display_only else LocalServer(args.server_sock)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((args.host, args.port))
        self._sock.settimeout(0.2)
        self._gateway = UdpGateway(self._sock, self._ddb, self._server, args.network_id)
        self._threads: list[SignaledThread] = []
        self._address = f"{args.host}:{args.port}"
        Console.init()

    def _rx_iter(self) -> None:
        try:
            data, addr = self._sock.recvfrom(4096)
        except TimeoutError:
            return
        except ConnectionResetError:
            # Windows reports ICMP port unreachable on the next receive
            return
        self._gateway.handle_datagram(data, addr)

    def _client_iter(self) -> None:
        if self._server is None:
            time.sleep(0.2)
            return
        while req := self._server.receive():
            self._gateway.handle_request(req)

    def run(self):
        Console.log_info(f"Listening for UDP packets on {self._address}")
        rx_thread = SignaledThread(self._rx_iter)
        client_thread = SignaledThread(self._client_iter)
        self._threads = [rx_thread, client_thread]
        rx_thread.start()
        client_thread.start()

        # Run until 'Ctrl+C' or a thread dies
        try:
            while rx_thread.is_alive() and client_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            for thread in self._threads:
                thread.stop()
            for thread in self._threads:
                thread.join(self.THREAD_EXIT_TIMEOUT_S)

    def close(self):
        if alive := [thread.name for thread in self._threads if thread.is_alive()]:
            Console.log_error(f"Threads still running, leaving sockets open: {', '.join(alive)}")
            return
        self._sock.close()
        if self._server is not None:
            self._server.close()
