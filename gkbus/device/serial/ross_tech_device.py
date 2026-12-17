'''Legacy Ross-Tech HEX-USB K-Line interfaces through the installed D2XX driver.

These interfaces expose a direct USB UART rather than a COM port. The serial
channel supplies the existing K-Line framing, echo handling and fast init.
Opening the channel selects K-Line pass-through before normal ECU communication.
'''

import ctypes
import logging
import os
from pathlib import Path
import time
from typing import Self

import serial

from ...channel import KLineTiming
from ..device_abc import Bus, DeviceABC
from ..obd_pin import ObdPin
from ..usb import windows_usb_devices
from .serial_kline_channel import READ_SLICE, SerialKLineChannel
from .ftdi_serial import D2xxSerial


PREFIX = 'rosstech:'
USB_IDS = frozenset({0x0403FA20, 0x0403FA24})

logger = logging.getLogger(__name__)


def _driver_library() -> str:
	'''Prefer Ross-Tech's installed API, with a compatible FTDI API as fallback.'''
	directories = [Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32',
		Path(os.environ.get('SystemDrive', 'C:') + '/') / 'Ross-Tech' / 'VCDS']
	for variable in ('ProgramFiles(x86)', 'ProgramFiles'):
		if directory := os.environ.get(variable):
			directories.append(Path(directory) / 'Ross-Tech' / 'VCDS')
	# The 2.10 package uses RT-USB.dll; the kernel driver's name is separate.
	# Older installations can expose the standard FTDI D2XX API instead.
	# Prefer the installed system API over copies from another VCDS package.
	for directory in directories:
		for name in ('RT-USB.dll', 'RTUS64.dll', 'ftd2xx.dll', 'ftdx22.dll'):
			path = directory / name
			if path.is_file():
				try:
					ctypes.WinDLL(str(path))
				except OSError as exc:
					# Frozen applications can wrap architecture/dependency errors
					# without retaining the original Windows error code.
					logger.debug('Could not load USB API %s: %s', path, exc)
					continue
				return str(path)
	raise serial.SerialException('No compatible Ross-Tech USB API is installed. Install a USB API that matches Python\'s architecture.')


class RossTechKLineChannel(SerialKLineChannel):
	'''Prepare legacy pass-through, then reuse the serial channel's K-Line I/O.'''

	# Keep automatic handoffs below the observed receive-error threshold.
	max_discovery_baudrate = 187_500
	max_loader_baudrate = 187_500

	def _reset_adapter(self) -> None:
		# Defer the control-line reset until the command UART rate is selected.
		pass

	def _fast_init(self, payload: bytes, timing_offset_ms: int = 0) -> bytes:
		port = self._port()
		original_timeout = port.timeout
		try:
			# Keep the normal idle period after the adapter's UART echo probes.
			time.sleep(0.3)
			response = super()._fast_init(payload, timing_offset_ms)
		finally:
			port.timeout = original_timeout
		# Echo alone is not an ECU reply. Allow the existing timing retries to run.
		return b'' if response.lstrip(b'\x00') in (b'', bytes(payload)) else response

	def _open_serial(self, reset_adapter: bool = True) -> D2xxSerial:
		port = D2xxSerial(baudrate=self.baudrate, timeout=READ_SLICE,
			write_timeout=1 if reset_adapter else 5)
		port.driver_library = _driver_library()
		port.dtr = False
		port.rts = False
		port.port = self.port.removeprefix(PREFIX)
		port.open()
		return port

	def _control_byte(self, value: int | None = None) -> int:
		'''Shift a byte using DTR as clock, RTS as output and active-low CTS as input.'''
		port = self._port()
		result = 0
		for bit in range(7, -1, -1):
			if value is not None:
				port.rts = not bool(value & (1 << bit))
			port.dtr = True
			port.dtr = False
			if value is None:
				result = (result << 1) | int(not port.cts)
		return result

	def _wake_controller(self) -> None:
		'''Wake the legacy controller through its control-line identity exchange.

		Some interfaces require the launcher's control-line exchange after power-up.
		This identity query reads eight opaque bytes; it does not program firmware.
		Both request and reply use an additive checksum over an A5/5A packet.
		'''
		port = self._port()
		try:
			for value in bytes.fromhex('A5 5A 01 01 DC DD'):
				self._control_byte(value)
			time.sleep(0.2)
			if not port.cts:
				raise serial.SerialException('Ross-Tech controller did not acknowledge the identity query')
			port.dtr = True
			time.sleep(0.1)
			port.dtr = False
			time.sleep(0.02)
			packet = bytes(self._control_byte() for _ in range(13))
			if packet[:4] != bytes.fromhex('A5 5A 81 08') or sum(packet[:-1]) & 0xFF != packet[-1]:
				raise serial.SerialException('Invalid Ross-Tech controller identity response')
		finally:
			port.dtr = False
			port.rts = False

	def _adapter_command(self, command: int, data: bytes = b'') -> bytes:
		'''Exchange a management frame; an empty result means no UART response.'''
		port = self._port()
		request = bytes((0x53, len(data) + 4, command)) + data
		checksum = 0
		for value in request:
			checksum ^= value
		request += bytes((checksum,))
		# The legacy management protocol uses individual UART writes in VCDS.
		for value in request:
			if port.write(bytes((value,))) != 1:
				raise serial.SerialTimeoutException('Incomplete Ross-Tech command')
		# A transparent adapter echoes the request before entering command mode.
		for _ in range(2):
			header = port.read(2)
			if not header:
				return b''
			if len(header) != 2 or header[0] not in (0x53, 0x4D) or not 4 <= header[1] <= 48:
				raise serial.SerialException('Ross-Tech command response missing or malformed')
			frame = header + port.read(header[1] - 2)
			checksum = 0
			for value in frame:
				checksum ^= value
			if len(frame) != header[1] or checksum:
				raise serial.SerialException('Invalid Ross-Tech command checksum or length')
			if frame == request:
				continue
			if frame[0] == 0x4D:
				return frame[2:-1]
		raise serial.SerialException('Ross-Tech command was not acknowledged')

	def _set_kline_mode(self) -> None:
		self._prepare_adapter()

	def _set_bootstrap_mode(self) -> None:
		# Pass-through must remain silent until the boot ROM receives its 00.
		# Normal setup may pulse DTR and sends an A5 echo probe.
		pass

	def prepare_bootstrap(self) -> bytes:
		'''Prepare cold pass-through and report bytes already sent on K-Line.

		The legacy controller sends a 10 ms startup low pulse. This establishes
		900 baud at a nine-bit bootstrap receiver. Its reset into pass-through
		sends another such pulse, supplying one 00 byte before host transmission.
		'''
		port = self._port()
		original_timeout = port.timeout
		try:
			prefix = self._prepare_bootstrap()
			self.baudrate = port.baudrate
			return prefix
		finally:
			port.timeout = original_timeout

	def _start_passthrough(self, reset_controller: bool = False) -> bool:
		'''Select pass-through, returning False only when the command UART is silent.

		Driver errors and malformed frames propagate. Bootstrap preparation leaves
		DTR untouched; normal diagnostics can pulse it at the command baudrate.
		'''
		port = self._port()
		port.baudrate = 115200
		port.timeout = 0.3
		if reset_controller:
			super()._reset_adapter()
		port.reset_input_buffer()
		version = self._adapter_command(0x02)
		if not version:
			return False
		if len(version) != 4 or version[0] != 0x02:
			raise serial.SerialException('Ross-Tech command UART did not answer')
		boot = self._adapter_command(0x0D)
		if len(boot) != 2 or boot[0] != 0x0D:
			raise serial.SerialException('Could not read Ross-Tech boot setting')
		if boot[1] & 0x02:
			flags = bytes((boot[1] & ~0x02,))
			if (self._adapter_command(0x0E, flags) != b'\xFE'
				or self._adapter_command(0x0D) != b'\x0D' + flags):
				raise serial.SerialException('Could not select Ross-Tech pass-through')
		if self._adapter_command(0x08) != b'\xFE':
			raise serial.SerialException('Ross-Tech controller reset was not acknowledged')
		time.sleep(0.8)  # The acknowledgement precedes pass-through startup.
		return True

	def _prepare_bootstrap(self) -> bytes:
		'''Account for the controller's power-on and pass-through startup pulses.'''
		time.sleep(0.6)
		if not self._start_passthrough():
			raise serial.SerialException('Ross-Tech bootstrap command UART did not answer')
		port = self._port()
		port.baudrate = 900
		port.reset_input_buffer()
		return b'\x00'

	def _prepare_adapter(self) -> None:
		'''Leave a transparent controller alone; configure intelligent mode once.'''
		port = self._port()
		original_timeout = port.timeout
		try:
			if not self._passthrough_ready():
				if not self._start_passthrough(reset_controller=True):
					self._wake_controller()
					if not self._passthrough_ready() and not self._start_passthrough(reset_controller=True):
						raise serial.SerialException('Ross-Tech command UART did not answer after controller wake-up')
				if not self._passthrough_ready():
					raise serial.SerialException('Ross-Tech pass-through did not become ready')
		finally:
			port.baudrate = self.baudrate
			port.timeout = original_timeout

	def _passthrough_ready(self) -> bool:
		'''Check the local UART echo without waking or resetting the ECU.'''
		port = self._port()
		port.baudrate = 19200
		time.sleep(0.02)
		port.reset_input_buffer()
		return port.write(b'\xA5') == 1 and port.read(1) == b'\xA5'


class RossTechDevice(DeviceABC):
	'''Legacy HEX-USB pass-through on OBD pin 7, selected by USB serial number.'''

	buses = frozenset({Bus.KLINE})

	def __init__(self, serial_number: str) -> None:
		super().__init__()
		self.port = PREFIX + serial_number

	def description(self) -> str:
		return '{} - Ross-Tech HEX-USB'.format(self.port)

	def kline(self, baudrate: int = 10400, pin: ObdPin = ObdPin.K_LINE,
		timing: KLineTiming | None = None) -> RossTechKLineChannel:
		pin = self._obd_pin(pin)
		channel = self._hand_out(Bus.KLINE,
			lambda: RossTechKLineChannel(self.port, baudrate, pin, timing),
			pins=frozenset({pin}))
		if pin != ObdPin.K_LINE:
			logger.warning('{} can\'t switch pins, make sure its K-Line is wired to {}'.format(
				self.description(), pin
			))
		return channel

	@classmethod
	def discover(cls) -> list[Self]:
		if os.name != 'nt':
			return []
		try:
			return [cls(number) for vid, pid, number in windows_usb_devices()
				if (vid << 16 | pid) in USB_IDS and number and '&' not in number]
		except OSError:
			return []

	@classmethod
	def from_port(cls, port: str) -> Self | None:
		if port.startswith(PREFIX) and port[len(PREFIX):]:
			return cls(port[len(PREFIX):])
		return None
