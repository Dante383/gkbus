import logging
from typing import Self

from ...channel import CanFilter, KLineTiming
from ..device_abc import Bus
from ..obd_pin import ObdPin
from ..serial.serial_kline_device import SerialKLineDevice
from .elm327_kline_channel import Elm327KLineChannel
from .elm327_can_channel import Elm327CanChannel

logger = logging.getLogger(__name__)


class Elm327Device(SerialKLineDevice):
	'''ELM327 interpreter, selected by product name or elm327:<serial-port>.

	The USB-serial bridge identity does not identify the interpreter or its
	vehicle-side wiring. Discovery does not open ports or infer CAN support.
	'''

	buses = frozenset({Bus.KLINE, Bus.CANBUS})
	version = None

	def kline (self, baudrate: int = 10400, pin: ObdPin = ObdPin.K_LINE,
		timing: KLineTiming | None = None) -> Elm327KLineChannel:
		pin = self._obd_pin(pin)
		channel = self._hand_out(Bus.KLINE, lambda: Elm327KLineChannel(self.port, baudrate, timing),
			pins=frozenset({pin}))
		if pin != ObdPin.K_LINE:
			logger.warning('{} cannot switch pins; wire its K-Line to {}'.format(self.description(), pin))
		return channel

	def canbus (self, bitrate: int = 500000, filters: list[CanFilter] | None = None) -> Elm327CanChannel:
		return self._hand_out(Bus.CANBUS, lambda: Elm327CanChannel(self.port, bitrate, filters))

	def _update_version (self) -> None:
		for channel in self._channels.values():
			if channel.connection.version:
				self.version = channel.connection.version

	def close (self) -> None:
		# Keep identification after DeviceABC releases the channels.
		self._update_version()
		super().close()

	def description (self) -> str:
		self._update_version()
		return '{} - {}ELM327{}'.format(self.port,
			'Bluetooth ' if self.is_bluetooth else '', ' ' + self.version if self.version else '')

	@classmethod
	def discover (cls) -> list[Self]:
		return []

	@classmethod
	def from_port (cls, port: str) -> Self | None:
		prefix, separator, channel = port.partition(':')
		return cls(channel) if prefix.lower() == 'elm327' and separator and channel else None
