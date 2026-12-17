'''Bounded, prompt-delimited AT/ST exchanges shared by the OBDLink bus channels.

The host UART is independent of the vehicle bus. Settings are volatile: no EEPROM
commands, firmware updates or automatic replay of diagnostic writes are used.
'''

import math

import serial

from ...exceptions import ChannelException, OpeningChannelException
from ..serial.command_connection import SerialCommandConnection

UART_BAUDRATE = 1_000_000
MAX_MESSAGE = 2048


class ObdLinkConnection(SerialCommandConnection):
	'''One native serial connection shared by the adapter's bus channels.

	Commands end at the STN prompt. Stream cancellation consumes that prompt
	without replaying the previous vehicle request.
	'''


	name = 'OBDLink'
	monitor_command = 'STM'

	def open (self) -> None:
		if self.is_open():
			return
		try:
			self.serial = serial.Serial(self.port, 115200, timeout=0.05, write_timeout=1)
			for rate in (115200, UART_BAUDRATE, 38400, 9600):
				# A redundant assignment reapplies the Windows DCB and wait mask.
				if self.serial.baudrate != rate:
					self.serial.baudrate = rate
				self.serial.reset_input_buffer()
				self._synchronised = True
				try:
					if any(line.startswith('STN') for line in self.command('STI', 0.3)):
						break
				except ChannelException:
					continue
			else:
				raise OpeningChannelException('No OBDLink/STN command interface on {}'.format(self.port))
			for command in ('ATE0', 'ATL0', 'ATS0', 'ATAT0', 'ATAL', 'STPC', 'STBRT100'):
				self.command(command)
			if self.serial.baudrate != UART_BAUDRATE:
				self._set_uart(UART_BAUDRATE)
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
					self.command('STPC', 0.5)
					self._set_uart(115200)
			except (OSError, ChannelException):
				pass
			finally:
				self.serial.close()
				self.serial = None
				self._streaming = False
				self._received.clear()
				self._partial.clear()

	def _set_uart (self, baudrate: int) -> None:
		# STSBR acknowledges at the old rate, then prints its prompt at the new one.
		self._write('STSBR{}'.format(baudrate))
		ack = self.serial.read_until(b'\r')
		if ack.strip() != b'OK':
			raise ChannelException('OBDLink rejected the host UART baudrate')
		self.serial.baudrate = baudrate
		self._read_prompt(1)

	def start_exchange (self, data: bytes, transmit_time: float = 0) -> None:
		'''Transmit raw serial data, leaving reception active for subsequent reads.'''
		with self.lock:
			# STPX can override STPCB. A raw stream must not gain a checksum byte
			# that the RAM kernel would interpret as another command or parameter.
			self.start_request(self._request(data, 'T:32767,R:255,F:10001'), transmit_time)

	def _request (self, data: bytes, parameters: str) -> str:
		if not data or len(data) > MAX_MESSAGE:
			raise ValueError('OBDLink messages must contain 1 to {} bytes'.format(MAX_MESSAGE))
		if len(data) > 48:
			# DATA> avoids the adapter's shorter command-line buffer.
			if self.command('STPX {},L:{}'.format(parameters, len(data))) != ['DATA']:
				raise ChannelException('OBDLink did not request message data')
			return data.hex()
		return 'STPX {},D:{}'.format(parameters, data.hex())

	def exchange (self, data: bytes, timeout: float, header: str = '') -> list[bytes]:
		# Older SX firmware limits STPX's override to a signed 16-bit timeout.
		milliseconds = max(1, min(32767, math.ceil(timeout * 1000)))
		parameters = '{}T:{},R:1'.format('H:{},'.format(header) if header else '', milliseconds)
		with self.lock:
			return self.messages(self.command(self._request(data, parameters), timeout + 0.5))

	def receive (self, timeout: float) -> list[bytes]:
		return self.messages([self.read_line(timeout)])

	def messages (self, lines: list[str]) -> list[bytes]:
		messages = []
		for line in lines:
			if line == 'NO DATA':
				continue
			try:
				messages.append(bytes.fromhex(line))
			except ValueError as exc:
				raise ChannelException('OBDLink: {}'.format(line)) from exc
		if messages:
			# A received reply confirms the serial request has finished transmitting.
			self._transmit_until = 0
		return messages
