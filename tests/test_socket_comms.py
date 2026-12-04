#!/usr/bin/env python3

import os
import threading
from unittest.mock import Mock

import pytest

import infuse_iot.socket_comms as comms

assert "TOXTEMPDIR" in os.environ, "you must run these tests using tox"


def test_socket_comms():
    # Ensure notifications can be sent from the server to the client, and requests sent in reverse
    multicast_addr = comms.default_multicast_address()
    # Increment port by 1 so we can run the tests in parallel with a real instance
    test_addr = (multicast_addr[0], multicast_addr[1] + 1)

    # Create the server first
    server = comms.LocalServer(test_addr)

    # Send a message before any client is connected
    broadcast_msg = comms.ClientNotificationObservedDevices({})
    server.broadcast(broadcast_msg)

    # Create a client that receives from the server, shouldn't receive the broadcast message
    client = comms.LocalClient(test_addr)
    assert client.receive() is None

    # Send request to server
    request = comms.GatewayRequestCommsCheck()
    client.send(request)

    # Server receives request, responds
    recv_req = server.receive()
    assert isinstance(recv_req, comms.GatewayRequestCommsCheck)
    response = comms.ClientNotificationCommsCheck()
    server.broadcast(response)

    # Client receives the response
    recv_rsp = client.receive()
    assert isinstance(recv_rsp, comms.ClientNotificationCommsCheck)
    client.close()
    server.close()


def test_client_close_releases_zero_id_and_closes_both_sockets(monkeypatch):
    client = comms.LocalClient.__new__(comms.LocalClient)
    client._connection_id = 0
    client._request_id = 0
    client._input_sock = Mock()
    client._output_sock = Mock()
    send = Mock(side_effect=OSError)
    monkeypatch.setattr(client, "send", send)
    with pytest.raises(OSError):
        client.close()
    assert send.call_args.args[0].infuse_id == 0
    client._input_sock.close.assert_called_once()
    client._output_sock.close.assert_called_once()


@pytest.fixture
def client(monkeypatch):
    client = comms.LocalClient.__new__(comms.LocalClient)
    client._connection_id = None
    client._request_id = 0
    monkeypatch.setattr(client, "send", Mock())
    monkeypatch.setattr(client, "receive", Mock())
    return client


def test_connection_ignores_other_devices(client):
    client.receive.side_effect = [
        comms.ClientNotificationConnectionFailed(999, "Other device failure"),
        comms.ClientNotificationConnectionCreated(999, 12),
        comms.ClientNotificationConnectionCreated(123, 128),
    ]
    with client.connection(123, comms.GatewayRequestConnectionRequest.DataType.COMMAND) as mtu:
        assert mtu == 128
    requests = [call.args[0] for call in client.send.call_args_list]
    assert len(requests) == 2
    assert isinstance(requests[1], comms.GatewayRequestConnectionRelease)
    assert requests[1].infuse_id == 123
    assert requests[1].request_id == requests[0].request_id


def test_connection_ignores_other_requests_for_device(client, monkeypatch):
    monkeypatch.setattr(comms.random, "getrandbits", lambda _bits: 7)
    client.receive.side_effect = [
        comms.ClientNotificationConnectionFailed(123, "Other client failure", 8),
        comms.ClientNotificationConnectionCreated(123, 12, 8),
        comms.ClientNotificationConnectionCreated(123, 128, 7),
    ]
    assert client.connection_create(123, comms.GatewayRequestConnectionRequest.DataType.DATA, 1000) == 128
    assert client._connection_id == 123
    assert client.send.call_args.args[0].request_id == 7


def test_connection_request_ids_are_unique(client):
    client.receive.return_value = comms.ClientNotificationConnectionCreated(123, 128)
    request_ids = set()
    for _ in range(8):
        with client.connection(123, comms.GatewayRequestConnectionRequest.DataType.DATA):
            request_ids.add(client._request_id)
    assert len(request_ids) == 8


def test_rejected_connection_is_not_released(client):
    client.receive.return_value = comms.ClientNotificationConnectionFailed(123, "Device key query failed")
    with (
        pytest.raises(ConnectionRefusedError, match="Device key query failed"),
        client.connection(123, comms.GatewayRequestConnectionRequest.DataType.DATA),
    ):
        pytest.fail("Rejected connection must not enter the context")
    assert client._connection_id is None
    assert client.send.call_count == 1


def test_connection_timeout_cancels_pending_request(client, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(comms.time, "monotonic", lambda: clock[0])

    def receive(timeout):
        clock[0] += timeout
        return None

    client.receive.side_effect = receive
    with pytest.raises(TimeoutError):
        client.connection_create(123, comms.GatewayRequestConnectionRequest.DataType.DATA, 50)
    # Gateways may finish security setup after the Bluetooth connection timeout.
    assert clock[0] == pytest.approx(0.05 + client.CONNECTION_RESPONSE_MARGIN_S)
    assert client._connection_id is None
    assert isinstance(client.send.call_args.args[0], comms.GatewayRequestConnectionRelease)


def test_receive_deadline_leaves_shared_socket_timeout_unchanged(monkeypatch):
    client = comms.LocalClient.__new__(comms.LocalClient)
    client._input_sock = Mock()
    client._rx_lock = threading.Lock()
    client._input_sock.gettimeout.return_value = 1.0
    select = Mock(return_value=([], [], []))
    monkeypatch.setattr(comms.select, "select", select)
    assert client.receive(timeout=0.05) is None
    assert 0 < select.call_args.args[3] <= 0.05
    client._input_sock.settimeout.assert_not_called()
    client._input_sock.recvfrom.assert_not_called()


def test_receive_deadline_is_capped_by_socket_timeout(monkeypatch):
    client = comms.LocalClient.__new__(comms.LocalClient)
    client._input_sock = Mock()
    client._rx_lock = threading.Lock()
    client._input_sock.gettimeout.return_value = 0.2
    select = Mock(return_value=([], [], []))
    monkeypatch.setattr(comms.select, "select", select)
    assert client.receive(timeout=5.0) is None
    assert select.call_args.args[3] == 0.2


def test_receive_deadline_waits_for_concurrent_reader(monkeypatch):
    # A reader holding the socket could consume the datagram that select reported.
    client = comms.LocalClient.__new__(comms.LocalClient)
    client._input_sock = Mock()
    client._rx_lock = threading.Lock()
    select = Mock(return_value=([client._input_sock], [], []))
    monkeypatch.setattr(comms.select, "select", select)
    with client._rx_lock:
        assert client.receive(timeout=0.05) is None
    select.assert_not_called()
    client._input_sock.recvfrom.assert_not_called()


def test_connection_dropped_matches_only_current_connection(client):
    assert not client.connection_dropped(comms.ClientNotificationConnectionDropped(123))
    client._connection_id = 123
    assert client.connection_dropped(comms.ClientNotificationConnectionDropped(123))
    assert not client.connection_dropped(comms.ClientNotificationConnectionDropped(999))
    assert not client.connection_dropped(comms.ClientNotificationConnectionCreated(123, 128))
    assert not client.connection_dropped(None)


def test_connection_failed_notification_json_round_trip():
    notification = comms.ClientNotificationConnectionFailed(0x0123456789ABCDEF, "Failed to query device shared keys", 7)

    decoded = comms.ClientNotification.from_json(notification.to_json())

    assert isinstance(decoded, comms.ClientNotificationConnectionFailed)
    assert decoded.infuse_id == notification.infuse_id
    assert decoded.reason == notification.reason
    assert decoded.request_id == 7


@pytest.mark.parametrize(
    "message",
    [
        comms.GatewayRequestConnectionRequest(123, comms.GatewayRequestConnectionRequest.DataType.DATA, 1000, 7),
        comms.GatewayRequestConnectionRelease(123, 7),
    ],
)
def test_connection_request_ids_json_round_trip(message):
    decoded = comms.GatewayRequest.from_json(message.to_json())
    assert isinstance(decoded, type(message))
    assert decoded.request_id == 7


def test_connection_messages_without_request_ids_are_accepted():
    # Gateways and clients that predate request IDs omit them.
    created = comms.ClientNotification.from_json(
        {"type": comms.ClientNotification.Type.CONNECTION_CREATED, "infuse_id": 123, "max_payload": 128}
    )
    assert isinstance(created, comms.ClientNotificationConnectionCreated)
    assert created.answers(123, 7)
    release = comms.GatewayRequest.from_json({"type": comms.GatewayRequest.Type.CONNECTION_RELEASE, "infuse_id": 123})
    assert isinstance(release, comms.GatewayRequestConnectionRelease)
    assert release.request_id is None


def _mux_test_address(offset: int) -> tuple[str, int]:
    # Separate ports from the other tests, and from a real instance
    multicast_addr = comms.default_multicast_address()
    return (multicast_addr[0], multicast_addr[1] + offset)


def test_mux_delivers_every_notification_to_every_channel():
    test_addr = _mux_test_address(3)
    server = comms.LocalServer(test_addr)
    mux = comms.LocalClientMux(test_addr)
    try:
        channels = [mux.channel(rx_timeout=1.0) for _ in range(3)]
        channels[0].send(comms.GatewayRequestCommsCheck())
        assert isinstance(server.receive(), comms.GatewayRequestCommsCheck)
        server.broadcast(comms.ClientNotificationCommsCheck())
        server.broadcast(comms.ClientNotificationObservedDevices({}))
        for channel in channels:
            assert isinstance(channel.receive(), comms.ClientNotificationCommsCheck)
            assert isinstance(channel.receive(), comms.ClientNotificationObservedDevices)
            assert channel.receive(timeout=0.05) is None

        # Closed channels no longer receive notifications
        channels[1].close()
        server.broadcast(comms.ClientNotificationCommsCheck())
        assert isinstance(channels[0].receive(), comms.ClientNotificationCommsCheck)
        assert not channels[1]._queue
    finally:
        mux.close()
        server.close()


def test_mux_channel_queue_discards_oldest():
    channel = comms.LocalClientChannel(Mock(), 0.05, 2)
    for infuse_id in (1, 2, 3):
        channel._deliver(comms.ClientNotificationConnectionDropped(infuse_id))
    received = [channel.receive(), channel.receive(), channel.receive()]
    assert [n.infuse_id if isinstance(n, comms.ClientNotificationConnectionDropped) else None for n in received] == [
        2,
        3,
        None,
    ]


def test_mux_channel_receive_timeouts(monkeypatch):
    channel = comms.LocalClientChannel(Mock(), 5.0, 10)
    wait_for = Mock(return_value=False)
    monkeypatch.setattr(channel._queue_cond, "wait_for", wait_for)
    assert channel.receive(timeout=0.05) is None
    assert wait_for.call_args.args[1] == 0.05
    # Capped by the configured timeout, which waits indefinitely when None
    assert channel.receive(timeout=30.0) is None
    assert wait_for.call_args.args[1] == 5.0
    channel.set_rx_timeout(None)
    assert channel.receive() is None
    assert wait_for.call_args.args[1] is None
    assert channel.receive(timeout=-1.0) is None
    assert wait_for.call_args.args[1] == 0


def test_mux_channel_connection_discards_stale_notifications(monkeypatch):
    monkeypatch.setattr(comms.random, "getrandbits", lambda _bits: 7)
    mux = Mock()
    channel = comms.LocalClientChannel(mux, 0.05, 10)
    stale = [comms.ClientNotificationConnectionDropped(123) for _ in range(5)]
    for notification in stale:
        channel._deliver(notification)

    def send(request):
        # The gateway answers the request after it is sent
        if isinstance(request, comms.GatewayRequestConnectionRequest):
            assert not channel._queue
            channel._deliver(comms.ClientNotificationConnectionCreated(123, 128, request.request_id))

    mux.send.side_effect = send
    with channel.connection(123, comms.GatewayRequestConnectionRequest.DataType.COMMAND, 100) as max_payload:
        assert max_payload == 128
    assert isinstance(mux.send.call_args.args[0], comms.GatewayRequestConnectionRelease)


def test_mux_concurrent_connections():
    # Channels used from many threads at once each receive the responses to their own requests
    test_addr = _mux_test_address(5)
    server = comms.LocalServer(test_addr)
    mux = comms.LocalClientMux(test_addr)
    stop = threading.Event()

    def gateway():
        while not stop.is_set():
            request = server.receive()
            if isinstance(request, comms.GatewayRequestConnectionRequest):
                server.broadcast(comms.ClientNotificationConnectionCreated(request.infuse_id, 128, request.request_id))

    def worker(infuse_id: int, results: list[int]):
        channel = mux.channel(rx_timeout=1.0)
        try:
            for _ in range(20):
                with channel.connection(infuse_id, comms.GatewayRequestConnectionRequest.DataType.COMMAND, 2000) as mtu:
                    results.append(mtu)
        finally:
            channel.close()

    gateway_thread = threading.Thread(target=gateway, daemon=True)
    gateway_thread.start()
    results: list[list[int]] = [[] for _ in range(8)]
    workers = [threading.Thread(target=worker, args=(100 + i, results[i])) for i in range(8)]
    try:
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(30.0)
        assert [len(r) for r in results] == [20] * 8
    finally:
        stop.set()
        gateway_thread.join(2.0)
        mux.close()
        server.close()
