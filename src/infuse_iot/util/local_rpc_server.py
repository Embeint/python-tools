#!/usr/bin/env python3

"""Simple local RPC server implementation"""

import ctypes
import random
import typing
from collections.abc import Callable

import infuse_iot.definitions.rpc as defs
import infuse_iot.epacket.interface as interface
from infuse_iot import rpc
from infuse_iot.common import InfuseType
from infuse_iot.database import DeviceDatabase
from infuse_iot.epacket.packet import (
    Auth,
    HopOutput,
    PacketOutputRouted,
    PacketReceived,
)
from infuse_iot.util.console import Console

RpcCallback = Callable[[PacketReceived, int, bytes, typing.Any], None]


class LocalRpcServer:
    """Basic class supporting locally generated commands"""

    def __init__(self, database: DeviceDatabase, native_bt: bool = False):
        self._cnt = random.randint(0, 2**31)
        self._ddb = database
        self._native_bt = native_bt
        self._queued: dict[int, tuple[RpcCallback | None, typing.Any]] = {}

    def generate_serial(
        self, command: int, args: bytes, auth: Auth, cb: RpcCallback | None, cb_ctx: typing.Any
    ) -> PacketOutputRouted:
        """Generate RPC packet from arguments"""
        cmd_bytes = bytes(rpc.RequestHeader(self._cnt, command)) + args
        cmd_pkt = PacketOutputRouted(
            [HopOutput.serial(auth)],
            InfuseType.RPC_CMD,
            cmd_bytes,
        )
        assert self._ddb.gateway is not None
        cmd_pkt.route[0].infuse_id = self._ddb.gateway
        self._queued[self._cnt] = (cb, cb_ctx)
        self._cnt += 1
        return cmd_pkt

    def generate_remote_bt_direct(
        self, remote: int, command: int, args: bytes, auth: Auth, cb: RpcCallback | None, cb_ctx: typing.Any
    ) -> PacketOutputRouted:
        """Generate RPC packet for Bluetooth remote from arguments, without intermediate hops"""
        cmd_bytes = bytes(rpc.RequestHeader(self._cnt, command)) + args
        cmd_pkt = PacketOutputRouted(
            [HopOutput(remote, interface.ID.BT_CENTRAL, auth)],
            InfuseType.RPC_CMD,
            cmd_bytes,
        )
        self._queued[self._cnt] = (cb, cb_ctx)
        self._cnt += 1
        return cmd_pkt

    def generate_udp(
        self, remote: int, command: int, args: bytes, auth: Auth, cb: RpcCallback | None, cb_ctx: typing.Any
    ) -> PacketOutputRouted:
        """Generate RPC packet for a device connected over UDP"""
        cmd_bytes = bytes(rpc.RequestHeader(self._cnt, command)) + args
        cmd_pkt = PacketOutputRouted(
            [HopOutput(remote, interface.ID.UDP, auth)],
            InfuseType.RPC_CMD,
            cmd_bytes,
        )
        self._queued[self._cnt] = (cb, cb_ctx)
        self._cnt += 1
        return cmd_pkt

    def generate_remote_bt(
        self, remote: int, command: int, args: bytes, auth: Auth, cb: RpcCallback | None, cb_ctx: typing.Any
    ) -> PacketOutputRouted:
        """Generate RPC packet for Bluetooth remote from arguments"""
        cmd_bytes = bytes(rpc.RequestHeader(self._cnt, command)) + args

        assert self._ddb.gateway is not None
        serial = HopOutput(self._ddb.gateway, interface.ID.SERIAL, Auth.DEVICE)
        bt = HopOutput(remote, interface.ID.BT_CENTRAL, auth)
        self._queued[self._cnt] = (cb, cb_ctx)
        self._cnt += 1
        return PacketOutputRouted(
            [serial, bt],
            InfuseType.RPC_CMD,
            cmd_bytes,
        )

    def generate_addressed(
        self, address: int, command: int, args: bytes, auth: Auth, cb: RpcCallback | None, cb_ctx: typing.Any
    ) -> PacketOutputRouted:
        """Generate RPC packet for explicit address"""
        if self._native_bt:
            return self.generate_remote_bt_direct(address, command, args, auth, cb, cb_ctx)
        if address == self._ddb.gateway:
            return self.generate_serial(command, args, auth, cb, cb_ctx)
        return self.generate_remote_bt(address, command, args, auth, cb, cb_ctx)

    def handle(self, pkt: PacketReceived):
        """Handle received packets"""
        # Only care about RPC responses
        if pkt.ptype != InfuseType.RPC_RSP:
            return

        # Inspect the response header
        if len(pkt.payload) < ctypes.sizeof(rpc.ResponseHeader):
            Console.log_error(f"Dropping truncated RPC response ({len(pkt.payload)} bytes)")
            return
        header = rpc.ResponseHeader.from_buffer_copy(pkt.payload)
        rsp_payload = pkt.payload[ctypes.sizeof(header) :]

        # Was this a BT connect response with key information?
        if header.command_id == defs.bt_connect_infuse.COMMAND_ID and len(rsp_payload) >= ctypes.sizeof(
            defs.bt_connect_infuse.response
        ):
            resp = defs.bt_connect_infuse.response.from_buffer_copy(rsp_payload)
            if_addr = interface.Address.BluetoothLeAddr.from_rpc_struct(resp.peer)
            infuse_id = self._ddb.infuse_id_from_bluetooth(if_addr)
            if infuse_id is None:
                Console.log_error(f"Infuse ID of {if_addr} not known")

        # Determine if the response is to a command we initiated
        if header.request_id not in self._queued:
            return

        # Run the callback
        (cb, cb_ctx) = self._queued.pop(header.request_id)
        if cb is not None:
            cb(pkt, header.return_code, rsp_payload, cb_ctx)
