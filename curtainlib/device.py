"""Async BLE driver for IOTBT / MagicHome2 LED curtains.

Usage (one curtain):

    from curtainlib.device import CurtainDevice
    from curtainlib.upload import Animation
    dev = CurtainDevice()
    devs = await CurtainDevice.scan()
    await dev.connect(devs[0].address)
    await dev.upload_animation(Animation([frame20x20]), speed=75, brightness=100)

Two curtains side by side (40x20):

    from curtainlib.device import CurtainGroup
    grp = CurtainGroup(left=dev_a, right=dev_b)
    await grp.upload_timeline(master_40x20_frames, speed=75, brightness=100)

The client object is injectable (`client=`), so the same driver runs against
curtainlib.sim.SimClient for hardware-less testing.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from . import protocol, upload

DEFAULT_PACE = 0.007  # seconds between BLE writes (the app writes ~every 7ms)


@dataclass
class DiscoveredDevice:
    address: str
    name: str = ""
    rssi: int = 0


class CurtainDevice:
    def __init__(self, address: str | None = None, name: str = "",
                 mtu: int = protocol.DEFAULT_MTU, pace: float = DEFAULT_PACE,
                 do_handshake: bool = True, write_response: bool = False,
                 client=None):
        self.address = address
        self.name = name
        self.mtu = mtu
        self.pace = pace
        self.do_handshake = do_handshake
        self.write_response = write_response
        self._client = client
        self.framer = protocol.Framer(mtu=mtu)
        self.connected = False
        self.notifications: list[protocol.Notification] = []
        self._up_ack: tuple | None = None
        self._expected_ack: tuple | None = None
        self._upload_lock = asyncio.Lock()
        self.last_error: str | None = None

    # ------------------------------------------------------------------ scan
    @staticmethod
    async def scan(timeout: float = 6.0, prefix: str = protocol.NAME_PREFIX,
                   include_all: bool = False) -> list[DiscoveredDevice]:
        from bleak import BleakScanner
        # CoreBluetooth can stop responding entirely (unauthorized/off in this
        # process context) and bleak's own timeout then never fires — cap it.
        try:
            raw = await asyncio.wait_for(BleakScanner.discover(timeout=timeout),
                                         timeout=timeout + 3.0)
        except asyncio.TimeoutError:
            raise RuntimeError(
                "Bluetooth scan got no response from the OS stack (is Bluetooth "
                "on? does this process have Bluetooth permission?)")
        out = []
        for d in raw:
            nm = d.name or ""
            if include_all or nm.upper().startswith(prefix):
                out.append(DiscoveredDevice(d.address, nm, getattr(d, "rssi", 0) or 0))
        out.sort(key=lambda x: x.rssi, reverse=True)
        return out

    # --------------------------------------------------------------- connect
    async def connect(self, address: str | None = None) -> None:
        if address:
            self.address = address
        try:
            if self._client is None:
                from bleak import BleakClient
                self._client = BleakClient(self.address)
                await self._client.connect()
            elif not getattr(self._client, "is_connected", True):
                await self._client.connect()
            self.framer = protocol.Framer(mtu=self.mtu)
            await self._client.start_notify(protocol.NOTIFY_UUID, self._on_notify)
            await asyncio.sleep(0.3)
            if self.do_handshake:
                await self.send(protocol.cmd_time())
                await asyncio.sleep(0.25)
                await self.send(protocol.QUERY_PAYLOAD)
            self.connected = True
        except BaseException:
            await self.disconnect()
            raise

    def _on_notify(self, _sender, data: bytes) -> None:
        n = protocol.parse_notification(data)
        self.notifications.append(n)
        del self.notifications[:-32]
        b = n.payload
        expected = self._expected_ack
        if expected is None or len(b) != 3 or b[0] != 0xE2 or b[1] != 7:
            return
        if n.raw[0] != 0xE2 and n.marker not in (0x15, 0x16):
            return
        ack = (b[1], b[2])
        if ack == expected and self._up_ack is None:
            self._up_ack = ack

    async def disconnect(self) -> None:
        self.connected = False
        self._expected_ack = None
        self._up_ack = None
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass

    # ----------------------------------------------------------------- write
    async def send(self, payload: bytes, pace: bool = True,
                   response: bool | None = None) -> None:
        """One command -> framed writes; response overrides the connection default."""
        self.last_error = None
        try:
            for w in self.framer.fragments(payload):
                await self._client.write_gatt_char(protocol.WRITE_UUID, w,
                                                   response=self.write_response if response is None else response)
                if pace and self.pace > 0:
                    await asyncio.sleep(self.pace)
        except Exception as e:  # surface, don't kill callers mid-upload
            self.last_error = str(e)
            self.connected = False
            raise

    async def send_payloads(self, payloads, progress=None, pace: bool = True) -> None:
        for i, p in enumerate(payloads):
            await self.send(p, pace=pace)
            if progress:
                progress(i + 1, len(payloads), p)

    # -------------------------------------------------------------- commands
    async def power(self, on: bool) -> None:
        await self.send(protocol.cmd_power(on))

    async def solid_color(self, pixel16: int) -> None:
        await self.send(protocol.cmd_solid(pixel16))

    async def effect(self, effect_id: int, speed: int = 80, brightness: int = 80) -> None:
        await self.send(protocol.cmd_effect(effect_id, speed, brightness))

    async def play(self, speed: int = 75, brightness: int = 100) -> None:
        await self.send(protocol.cmd_play(speed, brightness))

    async def upload_animation(self, anim: upload.Animation, speed: int = 75,
                              brightness: int = 100, progress=None,
                              pace: bool = True, with_play: bool = True) -> None:
        payloads = upload.build_payloads(anim, speed, brightness, with_play=with_play)
        async with self._upload_lock:
            try:
                for i, p in enumerate(payloads):
                    needs_echo = p[0] == 0xE2 and p[1] == 7
                    is_frame = p[0] == 0xE2 and p[1] == 8
                    if p[:2] == b"\xe2\x09" and pace and self.pace > 0:
                        await asyncio.sleep(upload.UPLOAD_SETTLE_SECONDS)
                    if needs_echo:
                        self._expected_ack = (p[1], p[2])
                        self._up_ack = None
                    await self.send(p, pace=pace, response=True if is_frame else None)
                    if needs_echo:
                        if not await self._wait_upload_ack(p, 2.0):
                            raise RuntimeError(f"upload step e2{p[1]:02x} value {p[2]} timed out")
                        self._expected_ack = None
                    if is_frame and pace and self.pace > 0:
                        await asyncio.sleep(0.1)  # captured vendor inter-frame cadence
                    if progress:
                        progress(i + 1, len(payloads), p)
            finally:
                self._expected_ack = None
                self._up_ack = None

    async def _wait_upload_ack(self, payload: bytes, timeout: float) -> bool:
        expected = (payload[1], payload[2])
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            ack = self._up_ack
            self._up_ack = None
            if ack == expected:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.02)

    # ----------------------------------------------------------- live draw
    async def enter_draw_mode(self) -> None:
        await self.send(protocol.cmd_enter_draw_mode())

    async def draw_layers(self, layers, pace: bool = False) -> None:
        """layers: iterable of (hue_deg, sat_pct, val_pct, bitmap_bytes)."""
        for hue, sat, val, bmp in layers:
            await self.send(protocol.cmd_draw_layer(hue, sat, val, bmp), pace=pace)

    async def live_frame(self, grid, palette_groups, pace: bool = False) -> None:
        """Paint one 20x20 frame as palette color layers (live draw mode).

        palette_groups: list of (hue_deg, sat_pct, val_pct, [pixel indices]).
        """
        w = len(grid[0])
        h = len(grid)
        for hue, sat, val, idxs in palette_groups:
            bmp = protocol.bitmap_for_mask(w, h, idxs)
            await self.send(protocol.cmd_draw_layer(hue, sat, val, bmp), pace=pace)

    async def keepalive(self) -> None:
        await self.send(protocol.QUERY_PAYLOAD)


class CurtainGroup:
    """Two curtains driven as one 40x20 display.

    Uploads each device its half, then fires the play command at both back to
    back so animations stay in sync across the seam.
    """

    def __init__(self, left: CurtainDevice | None = None,
                 right: CurtainDevice | None = None):
        self.left = left
        self.right = right

    @property
    def devices(self):
        return [d for d in (self.left, self.right) if d is not None]

    async def upload_timeline(self, master_frames, speed: int = 75,
                              brightness: int = 100, progress=None,
                              pace: bool = True) -> None:
        """master_frames: list of 40x20 pixel grids (TSV16)."""
        left_anim, right_anim = upload.split_40x20(master_frames)
        jobs = []
        if self.left is not None:
            jobs.append(("left", self.left, left_anim))
        if self.right is not None:
            jobs.append(("right", self.right, right_anim))
        for side, dev, anim in jobs:
            await dev.upload_animation(anim, speed, brightness,
                                       progress=(lambda i, n, p, side=side:
                                                 progress(side, i, n, p) if progress else None),
                                       pace=pace, with_play=False)
        if pace and any(dev.pace > 0 for _, dev, _ in jobs):
            await asyncio.sleep(upload.UPLOAD_SETTLE_SECONDS)
        # Submit both starts together; never wait for one device's state first.
        await self.play(speed, brightness)

    async def play(self, speed: int = 75, brightness: int = 100) -> None:
        devs = self.devices
        if not devs:
            return
        await asyncio.gather(*(d.play(speed, brightness) for d in devs))

    async def power(self, on: bool) -> None:
        await asyncio.gather(*(d.power(on) for d in self.devices))

    async def disconnect(self) -> None:
        for d in self.devices:
            await d.disconnect()