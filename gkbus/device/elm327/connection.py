'''ELM327 AT commands over a native serial port; no STN extensions are used.'''
import time

import serial
from serial.tools.list_ports import comports

from ...exceptions import ChannelException, OpeningChannelException
from ..serial.command_connection import SerialCommandConnection


class Elm327Connection(SerialCommandConnection):

	name = 'ELM327'
	version = None

	def _identify (self) -> str | None:
		'''Read identity after a possible stale reply or partial command.

		A wrong-rate probe can leave a partial line in the adapter. Once a prompt
		is received, ATI is safe to repeat; vehicle requests are never replayed.
		'''
		for _ in range(2):
			try:
				lines = self.command('ATI', 0.5)
			except ChannelException:
				if not self._synchronised:
					return None
				continue
			identity = next((line for line in lines if line.startswith('ELM327')), None)
			if identity is not None:
				return identity
		return None

	def _set_host_baudrate (self, rate: int) -> bool:
		'''Confirm a volatile UART change; unsupported adapters retain their rate.'''
		previous = self.serial.baudrate
		if rate == previous:
			return True
		try:
			self.command('ATBRT64')  # Allow 500 ms for the host UART change.
			self._write('ATBRD{:02X}'.format(round(4000000 / rate)))
			for expected in (b'OK', b'ELM327'):
				deadline = time.monotonic() + 1
				line = bytearray()
				while time.monotonic() < deadline:
					line.extend(self.serial.read(1))
					if line.endswith(b'\r'):
						if line.strip():
							break
						line.clear()
				if not line.strip().startswith(expected):
					break
				if expected == b'OK':
					self.serial.baudrate = rate
			else:
				# A blank line confirms BRD only after its new-rate identity reply.
				self._write_bytes(b'\r')
				if 'OK' in self._lines(self._read_prompt(1)):
					return True
		except (OSError, ValueError, ChannelException):
			pass
		# Without confirmation ELM returns to its previous rate after two BRT periods.
		time.sleep(1.1)
		self.serial.baudrate = previous
		self.serial.reset_input_buffer()
		self._synchronised = True
		if self._identify() is None:
			raise ChannelException('ELM327 UART baudrate recovery failed')
		return False

	def open (self) -> None:
		if self.is_open():
			return
		try:
			self.serial = serial.Serial(self.port, 38400, timeout=0.02, write_timeout=1)
			for rate in (38400, 500000, 115200, 9600):
				if self.serial.baudrate != rate:
					self.serial.baudrate = rate
				self.serial.reset_input_buffer()
				self._synchronised = True
				identity = self._identify()
				if identity is not None:
					self.version = identity[len('ELM327'):].strip() or None
					break
			else:
				raise OpeningChannelException('No ELM327 command interface on {}'.format(self.port))
			self._entry_baudrate = self.serial.baudrate
			for command in ('ATE0', 'ATL0', 'ATS0', 'ATH1', 'ATR1', 'ATAT0', 'ATAL', 'ATSW00', 'ATST19'):
				self.command(command)
			# RFCOMM baud settings do not configure the Bluetooth module's UART.
			bluetooth = self.port.startswith('/dev/rfcomm') or any(
				port.device == self.port and 'BTHENUM' in port.hwid.upper()
				for port in comports())
			if not bluetooth:
				self._set_host_baudrate(500000)
		except (OSError, ChannelException) as exc:
			if self.serial is not None:
				self.serial.close()
			self.serial = None
			raise OpeningChannelException(str(exc)) from exc

	def close (self) -> None:
		with self.lock:
			if self.serial is None:
				return
			try:
				if self.serial.is_open:
					try:
						self.command('ATPC', 0.5)
					finally:
						self._set_host_baudrate(self._entry_baudrate)
			except (OSError, ChannelException):
				pass
			finally:
				self.serial.close()
				self.serial = None
				self._streaming = False
				self._received.clear()
				self._partial.clear()
