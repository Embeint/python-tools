#!/usr/bin/env python3

import argparse
import datetime
import math
import time

import infuse_iot.definitions.rpc as defs
from infuse_iot.commands import InfuseRpcCommand
from infuse_iot.generated.rpc_errors import RPCError
from infuse_iot.time import InfuseTime
from infuse_iot.util.ctypes import bytes_to_uint8

# Zephyr LED_COLOR_ID_* values (zephyr/dt-bindings/led/led.h)
LED_COLOR_NAMES = {
    0: "white",
    1: "red",
    2: "green",
    3: "blue",
    4: "amber",
    5: "violet",
    6: "yellow",
    7: "IR",
}
# Colour order assumed by --rgb
RGB_MAPPING = [1, 2, 3]


class led_set(InfuseRpcCommand, defs.led_set):
    HELP = "Set the state of the LED on the device"
    DESCRIPTION = (
        "Set the colour of an LED, optionally blinking and for a limited duration. "
        "Blinking is phase aligned to the start time, so devices given the same start "
        "time and pattern blink in sync."
    )

    @staticmethod
    def parse_rgb(raw: str) -> list[int]:
        raw = raw.removeprefix("#").removeprefix("0x")
        if len(raw) != 6:
            raise argparse.ArgumentTypeError("expected RRGGBB hex colour")
        try:
            value = bytes.fromhex(raw)
        except ValueError as e:
            raise argparse.ArgumentTypeError("expected RRGGBB hex colour") from e
        return list(value)

    @staticmethod
    def parse_channels(raw: str) -> list[int]:
        try:
            values = [int(v, 0) for v in raw.split(",")]
        except ValueError as e:
            raise argparse.ArgumentTypeError("expected comma separated channel values") from e
        if not all(0 <= v <= 255 for v in values):
            raise argparse.ArgumentTypeError("channel values must be 0-255")
        return values

    @staticmethod
    def parse_blink(raw: str) -> tuple[int, int]:
        try:
            on_ms, off_ms = (int(v, 0) for v in raw.split("/"))
        except ValueError as e:
            raise argparse.ArgumentTypeError("expected ON_MS/OFF_MS") from e
        if not (0 < on_ms <= 0xFFFF) or not (0 < off_ms <= 0xFFFF):
            raise argparse.ArgumentTypeError("blink times must be 1-65535 ms")
        return on_ms, off_ms

    @classmethod
    def add_parser(cls, parser):
        c_parser = parser.add_mutually_exclusive_group(required=True)
        c_parser.add_argument("--rgb", type=cls.parse_rgb, metavar="RRGGBB", help="Colour of an RGB LED")
        c_parser.add_argument(
            "--channels",
            type=cls.parse_channels,
            metavar="A,B,...",
            help="Raw channel values (0-255) in the LED colour mapping order",
        )
        c_parser.add_argument("--off", action="store_true", help="Turn the LED off")

        parser.add_argument("--led", type=int, default=0, help="LED index on the controller")
        parser.add_argument("--brightness", type=int, default=100, help="Brightness scaling (0-100)")
        parser.add_argument("--blink", type=cls.parse_blink, metavar="ON_MS/OFF_MS", help="Blink the LED")
        parser.add_argument(
            "--duration", type=float, default=0.0, help="Seconds after the start to turn the LED off (default forever)"
        )

        t_parser = parser.add_mutually_exclusive_group()
        t_parser.add_argument("--start", type=float, metavar="UNIX", help="Start time as a unix timestamp")
        t_parser.add_argument("--start-in", type=float, metavar="SECONDS", help="Start time relative to now")
        t_parser.add_argument(
            "--start-aligned",
            type=float,
            metavar="SECONDS",
            help="Start at the next unix time that is a multiple of SECONDS, "
            "synchronising devices commanded independently",
        )

    def __init__(self, args):
        if not 0 <= args.brightness <= 100:
            raise argparse.ArgumentTypeError("brightness must be 0-100")
        if args.off:
            self.colors = []
        elif args.rgb is not None:
            self.colors = args.rgb
        else:
            self.colors = args.channels
        self.rgb = args.rgb is not None
        self.led = args.led
        self.brightness = args.brightness
        blink: tuple[int, int] = args.blink if args.blink else (0, 0)
        self.on_ms, self.off_ms = blink
        self.duration_ms = int(args.duration * 1000)
        if not 0 <= self.duration_ms <= 0xFFFFFFFF:
            raise argparse.ArgumentTypeError("duration out of range")

        now = time.time()
        if args.start is not None:
            self.start_unix = args.start
        elif args.start_in is not None:
            self.start_unix = now + args.start_in
        elif args.start_aligned is not None:
            self.start_unix = math.ceil(now / args.start_aligned) * args.start_aligned
        else:
            self.start_unix = None

    def request_struct(self):
        start_epoch = 0 if self.start_unix is None else InfuseTime.epoch_time_from_unix(self.start_unix)
        req = self.request(start_epoch, self.duration_ms, self.on_ms, self.off_ms, self.led, self.brightness)
        return bytes(req) + bytes_to_uint8(bytes(self.colors))

    @staticmethod
    def mapping_str(mapping: list[int]) -> str:
        return ", ".join(LED_COLOR_NAMES.get(c, f"unknown ({c})") for c in mapping)

    def handle_response(self, return_code, response):
        if return_code != 0:
            if return_code == RPCError.INVALID_ARGUMENT:
                reason = ": invalid LED index, channel count or parameters"
            elif return_code == RPCError.TIME_UNKNOWN:
                reason = ": device does not know the current time"
            else:
                reason = ""
            print(f"Failed to set LED ({self.return_code_str(return_code)}){reason}")
            if response is not None and len(getattr(response, "color_mapping", [])) > 0:
                print(f"LED {self.led} channels: {self.mapping_str(list(response.color_mapping))}")
            return

        mapping = list(response.color_mapping)
        if len(self.colors) == 0:
            state = "off"
        else:
            state = "on " + ",".join(str(c) for c in self.colors)
            if self.brightness != 100:
                state += f" at {self.brightness}%"
            if self.off_ms:
                state += f", blinking {self.on_ms}/{self.off_ms} ms"
            if self.duration_ms:
                state += f", for {self.duration_ms / 1000:g} s"
        if self.start_unix is not None:
            start = datetime.datetime.fromtimestamp(self.start_unix, datetime.timezone.utc)
            state += f", starting {start.isoformat(sep=' ', timespec='milliseconds')}"
        print(f"LED {self.led} {state}")
        if mapping:
            print(f"LED {self.led} channels: {self.mapping_str(mapping)}")
            if self.rgb and mapping != RGB_MAPPING:
                print("Warning: LED channels are not red, green, blue: use --channels")
