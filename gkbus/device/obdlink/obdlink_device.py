import logging
from typing import Self

from ...channel import CanFilter, KLineTiming
from ..device_abc import Bus
from ..obd_pin import ObdPin
from ..serial.serial_kline_device import SerialKLineDevice
from .obdlink_can_channel import ObdLinkCanChannel
from .obdlink_kline_channel import ObdLinkKLineChannel


logger = logging.getLogger(__name__)


class ObdLinkDevice(SerialKLineDevice):
	'''OBDLink SX, selected by its USB product name or an explicit port prefix.'''

	buses = frozenset({Bus.KLINE, Bus.CANBUS})

	def kline (self, baudrate: int = 10400, pin: ObdPin = ObdPin.K_LINE,
		timing: KLineTiming | None = None) -> ObdLinkKLineChannel:
		pin = self._obd_pin(pin)
		channel = self._hand_out(Bus.KLINE, lambda: ObdLinkKLineChannel(self.port, baudrate, timing),
			pins=frozenset({pin}))
		if pin != ObdPin.K_LINE:
			logger.warning('{} can\'t switch pins, make sure its K-Line is wired to {}'.format(
				self.description(), pin
			))
		return channel

	def canbus (self, bitrate: int = 500000, filters: list[CanFilter] | None = None) -> ObdLinkCanChannel:
		return self._hand_out(Bus.CANBUS, lambda: ObdLinkCanChannel(self.port, bitrate, filters))

	def description (self) -> str:
		return '{} - OBDLink SX'.format(self.port)

	@classmethod
	def discover (cls) -> list[Self]:
		return []

	@classmethod
	def from_port (cls, port: str) -> Self | None:
		prefix, separator, channel = port.partition(':')
		return cls(channel) if prefix.lower() == 'obdlink' and separator and channel else None
