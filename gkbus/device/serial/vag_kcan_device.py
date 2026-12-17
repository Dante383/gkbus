from typing import Self

from ...channel import CanFilter, KLineTiming
from ..device_abc import Bus
from ..obd_pin import ObdPin
from .serial_kline_channel import SerialKLineChannel
from .serial_kline_device import SerialKLineDevice
from .vag_kcan_channel import VagKCanChannel


class VagKCanDevice(SerialKLineDevice):
	'''
	VAG K+CAN Commander adapter, sharing a serial port between K-Line and CAN.
	Discovery accepts an explicit VAG K+CAN product name. Generic FTDI bridge
	names cannot distinguish this adapter from a K-Line-only cable
	'''

	buses = frozenset({Bus.KLINE, Bus.CANBUS})

	def kline (self, baudrate: int = 10400, pin: ObdPin = ObdPin.K_LINE,
		timing: KLineTiming | None = None) -> SerialKLineChannel:
		channel = super().kline(baudrate, pin, timing)
		# Limit K-Line discovery to the tested preset, independently of the CAN UART.
		channel.max_discovery_baudrate = 125_000
		return channel

	def canbus (self, bitrate: int = 500_000,
		filters: list[CanFilter] | None = None) -> VagKCanChannel:
		return self._hand_out(Bus.CANBUS,
			lambda: VagKCanChannel(self.port, bitrate=bitrate, filters=filters))

	def description (self) -> str:
		return '{} - VAG K+CAN'.format(self.port)

	@classmethod
	def discover (cls) -> list[Self]:
		return []

	@classmethod
	def from_port (cls, port: str) -> Self | None:
		prefix, separator, channel = port.partition(':')
		if prefix.lower() == 'vagcom' and separator and channel:
			return cls(channel)
		return None
