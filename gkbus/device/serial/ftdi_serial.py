'''Serial operations through the installed Windows FTDI D2XX driver.

Used by direct USB interfaces without a COM port. Configuration is per
connection; driver binaries are not redistributed.
'''

import ctypes
import os
import time
from ctypes import c_void_p, c_uint32, c_uint8, POINTER, byref

import serial

from ..usb import windows_usb_interface_paths

D2XX_INTERFACE_GUID = '219d0508-57a8-4ff5-97a1-bd86587c6c7e'

def _driver(library: str = 'ftd2xx.dll') -> ctypes.CDLL:
	'''Load the installed Windows FTDI API; driver files are not redistributed.'''
	if os.name != 'nt':
		raise OSError('Direct FTDI USB currently requires the Windows D2XX driver')
	api = ctypes.WinDLL(library)
	signatures = {
		'FT_Open': [c_uint32, POINTER(c_void_p)],
		'FT_GetDeviceInfo': [c_void_p, POINTER(c_uint32), POINTER(c_uint32), c_void_p, c_void_p, c_void_p],
		'FT_Close': [c_void_p],
		'FT_Read': [c_void_p, c_void_p, c_uint32, POINTER(c_uint32)],
		'FT_Write': [c_void_p, c_void_p, c_uint32, POINTER(c_uint32)],
		'FT_SetBaudRate': [c_void_p, c_uint32],
		'FT_SetDataCharacteristics': [c_void_p, c_uint8, c_uint8, c_uint8],
		'FT_SetTimeouts': [c_void_p, c_uint32, c_uint32],
		'FT_SetLatencyTimer': [c_void_p, c_uint8],
		'FT_GetLatencyTimer': [c_void_p, POINTER(c_uint8)],
		'FT_Purge': [c_void_p, c_uint32],
		'FT_GetStatus': [c_void_p, POINTER(c_uint32), POINTER(c_uint32), POINTER(c_uint32)],
		'FT_GetModemStatus': [c_void_p, POINTER(c_uint32)],
	}
	for name in ('FT_SetDtr', 'FT_ClrDtr', 'FT_SetRts', 'FT_ClrRts',
		'FT_SetBreakOn', 'FT_SetBreakOff'):
		signatures[name] = [c_void_p]
	for name, arguments in signatures.items():
		function = getattr(api, name)
		function.argtypes = arguments
		function.restype = c_uint32
	return api


def _check(status: int, operation: str) -> None:
	if status:
		raise serial.SerialException('{} failed (D2XX status {})'.format(operation, status))


class D2xxSerial(serial.SerialBase):
	'''The serial operations used by SerialKLineChannel, backed by D2XX.'''
	driver_library = 'ftd2xx.dll'

	def open(self) -> None:
		if self.is_open:
			raise serial.SerialException('The FTDI interface is already open')
		try:
			self._api = _driver(self.driver_library)
		except OSError as exc:
			raise serial.SerialException('Could not load the FTDI D2XX driver: {}'.format(exc)) from exc
		self._handle = c_void_p()
		# FT_OpenEx searches by opening each device, including unrelated adapters.
		# Match the serial in interface paths, then open only that index.
		indices = self._device_indices()
		if len(indices) != 1:
			raise serial.SerialException('Expected one FTDI interface for {}, found {}'.format(self.port, len(indices)))
		_check(self._api.FT_Open(indices[0], byref(self._handle)), 'Opening FTDI {}'.format(self.port))
		self.is_open = True
		self._configuration = None
		self._timeouts = None
		self._latency = None
		try:
			# A hotplug between enumeration and open may change the index. Verify
			# identity before configuring the selected interface.
			kind, identity = c_uint32(), c_uint32()
			serial_number, description = ctypes.create_string_buffer(16), ctypes.create_string_buffer(64)
			self._call('FT_GetDeviceInfo', byref(kind), byref(identity), serial_number, description, None)
			actual_serial = serial_number.value.decode('ascii', errors='replace')
			if actual_serial.casefold() != self.port.casefold():
				raise serial.SerialException('FTDI identity does not match: expected {}, received {!r}'.format(
					self.port, actual_serial))
			# Establish the requested idle control states before configuring the UART.
			self._update_dtr_state()
			self._update_rts_state()
			self._reconfigure_port()
			latency = c_uint8()
			self._call('FT_GetLatencyTimer', byref(latency))
			self._latency = latency.value
			if self._latency != 1:
				self._call('FT_SetLatencyTimer', 1)
		except Exception:
			self.close()
			raise

	def _device_indices(self) -> list[int]:
		return [index for index, path in enumerate(windows_usb_interface_paths(D2XX_INTERFACE_GUID))
			if len(path.split('#')) > 2 and path.split('#')[2].casefold() == self.port.casefold()]

	def _call(self, name: str, *arguments) -> None:
		if not self.is_open:
			raise serial.PortNotOpenError()
		_check(getattr(self._api, name)(self._handle, *arguments), name)

	def _reconfigure_port(self) -> None:
		if self._configuration is None:
			self._call('FT_SetDataCharacteristics', 8, 0, 0)
		if self._configuration != self.baudrate:
			self._call('FT_SetBaudRate', self.baudrate)
			self._configuration = self.baudrate
		# A zero D2XX timeout waits indefinitely; use at least one millisecond.
		timeouts = (max(1, round((self.timeout or 0) * 1000)),
			max(1, round((self.write_timeout or 1) * 1000)))
		if self._timeouts != timeouts:
			self._call('FT_SetTimeouts', *timeouts)
			self._timeouts = timeouts

	def _update_dtr_state(self) -> None:
		self._call('FT_SetDtr' if self.dtr else 'FT_ClrDtr')

	def _update_rts_state(self) -> None:
		self._call('FT_SetRts' if self.rts else 'FT_ClrRts')

	def _update_break_state(self) -> None:
		self._call('FT_SetBreakOn' if self.break_condition else 'FT_SetBreakOff')

	@property
	def cts(self) -> bool:
		status = c_uint32()
		self._call('FT_GetModemStatus', byref(status))
		return bool(status.value & 0x10)

	def read(self, size: int = 1) -> bytes:
		buffer = ctypes.create_string_buffer(size)
		actual = c_uint32()
		self._call('FT_Read', buffer, size, byref(actual))
		return buffer.raw[:actual.value]

	def write(self, data: bytes) -> int:
		data = bytes(data)
		actual = c_uint32()
		self._call('FT_Write', ctypes.c_char_p(data), len(data), byref(actual))
		return actual.value

	def reset_input_buffer(self) -> None:
		self._call('FT_Purge', 1)

	def reset_output_buffer(self) -> None:
		self._call('FT_Purge', 2)

	def _queues(self) -> tuple[int, int]:
		rx, tx, events = c_uint32(), c_uint32(), c_uint32()
		self._call('FT_GetStatus', byref(rx), byref(tx), byref(events))
		return rx.value, tx.value

	@property
	def in_waiting(self) -> int:
		return self._queues()[0]

	@property
	def out_waiting(self) -> int:
		return self._queues()[1]

	def flush(self) -> None:
		deadline = time.monotonic() + 1
		while True:
			if not self.out_waiting:
				return
			if time.monotonic() >= deadline:
				raise serial.SerialTimeoutException('FTDI transmit queue did not drain')
			time.sleep(0.001)

	def close(self) -> None:
		if not self.is_open:
			return
		try:
			try:
				if self._latency is not None and self._latency != 1:
					self._call('FT_SetLatencyTimer', self._latency)
			finally:
				self._call('FT_Close')
		finally:
			self.is_open = False

