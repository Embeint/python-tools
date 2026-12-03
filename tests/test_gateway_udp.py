import ctypes
import random
import time
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519

import infuse_iot.definitions.rpc as defs
from infuse_iot import rpc
from infuse_iot.common import InfuseID, InfuseType
from infuse_iot.credentials import DEFAULT_NETWORK_KEY
from infuse_iot.database import DeviceDatabase
from infuse_iot.epacket import interface
from infuse_iot.epacket.packet import Auth, CtypeUdpFrame, Flags, PacketOutput
from infuse_iot.socket_comms import (
    ClientNotificationConnectionCreated,
    ClientNotificationConnectionFailed,
    ClientNotificationEpacketReceived,
    GatewayRequestConnectionRequest,
    GatewayRequestEpacketSend,
)
from infuse_iot.time import InfuseTime
from infuse_iot.tools.gateway_udp import UdpGateway
from infuse_iot.util.crypto import chachapoly_decrypt, chachapoly_encrypt, hkdf_derive

DEVICE_ID = 0x0000000001000000
DEVICE_ADDR = ("127.0.0.1", 6200)


class SimulatedDevice:
    """Device side of the ePacket UDP interface"""

    def __init__(self, cloud_public_key: x25519.X25519PublicKey, infuse_id: int = DEVICE_ID):
        self.infuse_id = infuse_id
        self.private_key = x25519.X25519PrivateKey.generate()
        self.public_key = self.private_key.public_key().public_bytes_raw()
        self.cloud_public_key = cloud_public_key.public_bytes_raw()
        self.shared_secret = self.private_key.exchange(cloud_public_key)
        self.device_key_id = DeviceDatabase.get_device_key_id(self.cloud_public_key, self.public_key)
        self.sequence = 0

    @staticmethod
    def _time_idx(gps_time: int) -> bytes:
        return (gps_time // (60 * 60 * 24)).to_bytes(4, "little")

    def _key(self, auth: Auth, gps_time: int) -> bytes:
        base = self.shared_secret if auth == Auth.DEVICE else DEFAULT_NETWORK_KEY
        return hkdf_derive(base, self._time_idx(gps_time), b"udp")

    def frame(
        self, ptype: InfuseType, payload: bytes, auth: Auth = Auth.DEVICE, flags: int = 0, network_id: int = 0x000000
    ) -> bytes:
        gps_time = InfuseTime.gps_seconds_from_unix(int(time.time()))
        self.sequence += 1
        if auth == Auth.DEVICE:
            flags |= Flags.ENCR_DEVICE
        header = CtypeUdpFrame(_type=ptype, flags=flags, gps_time=gps_time, sequence=self.sequence, entropy=0)
        header.device_id = self.infuse_id
        header.key_metadata = self.device_key_id if auth == Auth.DEVICE else network_id
        header_bytes = bytes(header)
        key = self._key(auth, gps_time)
        return header_bytes + chachapoly_encrypt(key, header_bytes[:10], header_bytes[10:], payload)

    def decrypt(self, frame: bytes) -> tuple[CtypeUdpFrame, bytes]:
        header = CtypeUdpFrame.from_buffer_copy(frame)
        auth = Auth.DEVICE if header.flags & Flags.ENCR_DEVICE else Auth.NETWORK
        key = self._key(auth, header.gps_time)
        return header, chachapoly_decrypt(key, frame[:10], frame[10:22], frame[22:])

    def security_state_response(self, request: bytes) -> bytes:
        """Respond to a `security_state` RPC command"""
        req = rpc.RequestHeader.from_buffer_copy(request)
        assert req.command_id == defs.security_state.COMMAND_ID
        rsp_header = rpc.ResponseHeader(req.request_id, req.command_id, 0)
        rsp = defs.security_state.response()
        ctypes.memmove(rsp.cloud_public_key, self.cloud_public_key, 32)
        ctypes.memmove(rsp.device_public_key, self.public_key, 32)
        rsp.network_id = 0
        rsp.challenge_response_type = 0
        return self.frame(InfuseType.RPC_RSP, bytes(rsp_header) + bytes(rsp), Auth.NETWORK)


@pytest.fixture
def cloud_key(tmp_path):
    private_key = x25519.X25519PrivateKey.generate()
    path = tmp_path / "cloud.pem"
    path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return private_key, path


@pytest.fixture
def gateway(cloud_key):
    _, path = cloud_key
    return UdpGateway(Mock(), DeviceDatabase(path), Mock(), 0x000000)


@pytest.fixture
def device(cloud_key):
    return SimulatedDevice(cloud_key[0].public_key())


def sent(gateway) -> list[bytes]:
    frames = [call.args[0] for call in gateway._sock.sendto.call_args_list]
    gateway._sock.sendto.reset_mock()
    return frames


def broadcasts(gateway) -> list:
    notifications = [call.args[0] for call in gateway._server.broadcast.call_args_list]
    gateway._server.broadcast.reset_mock()
    return notifications


def connect(gateway, device):
    """Run the device key query triggered by the first device packet"""
    gateway.handle_datagram(device.frame(InfuseType.KEY_IDS, device.device_key_id.to_bytes(3, "little")), DEVICE_ADDR)
    (query,) = sent(gateway)
    header, payload = device.decrypt(query)
    assert header.type == InfuseType.RPC_CMD
    assert not header.flags & Flags.ENCR_DEVICE
    gateway.handle_datagram(device.security_state_response(payload), DEVICE_ADDR)
    broadcasts(gateway)


def test_device_key_derived_locally(gateway, device):
    connect(gateway, device)
    assert gateway._ddb.has_shared_key(DEVICE_ID)
    assert gateway._ddb.devices[DEVICE_ID].device_key_id == device.device_key_id

    # Device encrypted packets now decrypt and are forwarded to clients
    gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"hello"), DEVICE_ADDR)
    (notification,) = broadcasts(gateway)
    assert isinstance(notification, ClientNotificationEpacketReceived)
    assert notification.epacket.payload == b"hello"
    hop = notification.epacket.route[0]
    assert hop.infuse_id == DEVICE_ID
    assert hop.interface == interface.ID.UDP
    assert hop.auth == Auth.DEVICE
    assert str(hop.interface_address) == "127.0.0.1:6200"


def test_ack_request(gateway, device):
    connect(gateway, device)
    gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"x", flags=Flags.ACK_REQUEST), DEVICE_ADDR)
    (ack,) = sent(gateway)
    header, payload = device.decrypt(ack)
    assert header.type == InfuseType.ACK
    assert header.device_id == DEVICE_ID
    assert int.from_bytes(payload, "little") == device.sequence


def send_request(gateway, infuse_id: int, payload: bytes, auth: Auth = Auth.DEVICE):
    gateway.handle_request(GatewayRequestEpacketSend(PacketOutput(infuse_id, auth, InfuseType.RPC_CMD, payload)))


def test_client_packets_routed_to_device(gateway, device):
    connect(gateway, device)
    send_request(gateway, DEVICE_ID, b"cmd")
    (frame,) = sent(gateway)
    header, payload = device.decrypt(frame)
    assert header.flags & Flags.ENCR_DEVICE
    assert header.type == InfuseType.RPC_CMD
    assert payload == b"cmd"


def test_gateway_packets_rejected(gateway, device):
    connect(gateway, device)
    send_request(gateway, InfuseID.GATEWAY, b"cmd")
    assert sent(gateway) == []


def test_sequence_numbers_per_device(gateway, device, cloud_key):
    other = SimulatedDevice(cloud_key[0].public_key(), DEVICE_ID + 1)
    connect(gateway, device)
    connect(gateway, other)

    def sequences(sim: SimulatedDevice, count: int) -> list[int]:
        for _ in range(count):
            send_request(gateway, sim.infuse_id, b"cmd")
        return [sim.decrypt(frame)[0].sequence for frame in sent(gateway)]

    # Key queries were the first packet to each device, interleaved sends don't affect other devices
    assert sequences(device, 3) == [2, 3, 4]
    assert sequences(other, 2) == [2, 3]
    assert sequences(device, 1) == [5]

    # ACKs to the device share the same sequence
    gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"x", flags=Flags.ACK_REQUEST), DEVICE_ADDR)
    (ack,) = sent(gateway)
    assert device.decrypt(ack)[0].sequence == 6


def test_sequence_number_wraps(gateway, device):
    connect(gateway, device)
    gateway._sequences[DEVICE_ID] = 0xFFFF
    send_request(gateway, DEVICE_ID, b"cmd")
    (frame,) = sent(gateway)
    assert device.decrypt(frame)[0].sequence == 0


def test_connection_request(gateway, device):
    connect(gateway, device)
    request_id = random.getrandbits(48)
    req = GatewayRequestConnectionRequest(DEVICE_ID, GatewayRequestConnectionRequest.DataType.COMMAND, 1000, request_id)
    gateway.handle_request(req)
    (notification,) = broadcasts(gateway)
    assert isinstance(notification, ClientNotificationConnectionCreated)
    assert notification.answers(DEVICE_ID, request_id)
    assert notification.max_payload == UdpGateway.MAX_PAYLOAD


def test_connection_request_gateway_rejected(gateway, device):
    connect(gateway, device)
    req = GatewayRequestConnectionRequest(InfuseID.GATEWAY, GatewayRequestConnectionRequest.DataType.COMMAND, 1000, 1)
    gateway.handle_request(req)
    (notification,) = broadcasts(gateway)
    assert isinstance(notification, ClientNotificationConnectionFailed)
    assert notification.answers(InfuseID.GATEWAY, 1)
    assert sent(gateway) == []


def test_connection_request_unknown_device(gateway):
    req = GatewayRequestConnectionRequest(DEVICE_ID, GatewayRequestConnectionRequest.DataType.COMMAND, 1000, 1)
    gateway.handle_request(req)
    (notification,) = broadcasts(gateway)
    assert isinstance(notification, ClientNotificationConnectionFailed)


def test_device_key_change(gateway, device, cloud_key):
    connect(gateway, device)

    # Device regenerates its root key (e.g. native_sim without persistent flash)
    rebooted = SimulatedDevice(cloud_key[0].public_key())
    gateway.handle_datagram(rebooted.frame(InfuseType.ECHO_RSP, b"x"), DEVICE_ADDR)
    (query,) = sent(gateway)
    header, payload = rebooted.decrypt(query)
    assert header.type == InfuseType.RPC_CMD
    gateway.handle_datagram(rebooted.security_state_response(payload), DEVICE_ADDR)
    assert gateway._ddb.devices[DEVICE_ID].device_key_id == rebooted.device_key_id

    broadcasts(gateway)
    gateway.handle_datagram(rebooted.frame(InfuseType.ECHO_RSP, b"y"), DEVICE_ADDR)
    (notification,) = broadcasts(gateway)
    assert notification.epacket.payload == b"y"


def test_duplicate_key_queries(gateway, device):
    for _ in range(3):
        gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"x"), DEVICE_ADDR)
    # Only one query while the first is pending
    assert len(sent(gateway)) == 1


def test_undecryptable_packet_ignored(gateway, device, cloud_key):
    connect(gateway, device)
    shared_key = gateway._ddb.devices[DEVICE_ID].shared_key

    # Corrupted packet from another address
    frame = bytearray(device.frame(InfuseType.ECHO_RSP, b"x"))
    frame[-1] ^= 0xFF
    gateway.handle_datagram(bytes(frame), ("127.0.0.1", 6300))
    # Spoofed packet claiming a new device key from another address
    spoofed = SimulatedDevice(cloud_key[0].public_key())
    gateway.handle_datagram(spoofed.frame(InfuseType.ECHO_RSP, b"x"), ("127.0.0.1", 6300))
    # The key query for the spoofed key goes to the packet source
    assert len(sent(gateway)) == 1
    assert broadcasts(gateway) == []

    # Device state is unchanged
    assert gateway._ddb.devices[DEVICE_ID].shared_key == shared_key
    assert gateway._ddb.devices[DEVICE_ID].device_key_id == device.device_key_id
    send_request(gateway, DEVICE_ID, b"cmd")
    (call,) = gateway._sock.sendto.call_args_list
    assert call.args[1] == DEVICE_ADDR
    assert device.decrypt(call.args[0])[1] == b"cmd"


def test_malformed_key_query_response(gateway, device):
    gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"x"), DEVICE_ADDR)
    (query,) = sent(gateway)
    req = rpc.RequestHeader.from_buffer_copy(device.decrypt(query)[1])
    rsp_header = rpc.ResponseHeader(req.request_id, req.command_id, 0)
    gateway.handle_datagram(device.frame(InfuseType.RPC_RSP, bytes(rsp_header) + b"\x00", Auth.NETWORK), DEVICE_ADDR)
    assert not gateway._ddb.has_shared_key(DEVICE_ID)
    # Query completed, so the next packet queries again
    gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"x"), DEVICE_ADDR)
    assert len(sent(gateway)) == 1


def test_truncated_rpc_response(gateway, device):
    connect(gateway, device)
    gateway.handle_datagram(device.frame(InfuseType.RPC_RSP, b"\x00\x01"), DEVICE_ADDR)
    (notification,) = broadcasts(gateway)
    assert notification.epacket.payload == b"\x00\x01"


def test_undecryptable_packet_keeps_network(gateway, device):
    connect(gateway, device)
    assert gateway._ddb.devices[DEVICE_ID].network_id == 0x000000

    # Packet claiming a network that isn't known locally
    gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"x", Auth.NETWORK, network_id=0x123456), DEVICE_ADDR)
    assert gateway._ddb.devices[DEVICE_ID].network_id == 0x000000
    # Corrupted packet on the known network
    corrupted = bytearray(device.frame(InfuseType.ECHO_RSP, b"x", Auth.NETWORK))
    corrupted[-1] ^= 0xFF
    gateway.handle_datagram(bytes(corrupted), DEVICE_ADDR)
    assert broadcasts(gateway) == []
    assert gateway._ddb.devices[DEVICE_ID].network_id == 0x000000

    # Network encrypted packets are still sent with the known network
    send_request(gateway, DEVICE_ID, b"cmd", Auth.NETWORK)
    (frame,) = sent(gateway)
    header, payload = device.decrypt(frame)
    assert header.key_metadata == 0x000000
    assert payload == b"cmd"


def test_network_id_learnt_from_decrypted_packet(gateway, device):
    gateway.handle_datagram(device.frame(InfuseType.ECHO_RSP, b"x", Auth.NETWORK), DEVICE_ADDR)
    (notification,) = broadcasts(gateway)
    assert notification.epacket.payload == b"x"
    assert gateway._ddb.devices[DEVICE_ID].network_id == 0x000000
