"""Prompt-delimited serial commands shared by ELM and STN adapters.

Keep partial replies and cancel monitoring without repeating a vehicle request.
Subclasses configure the host UART and the adapter command set.
"""
import threading
import time
from collections import deque

import serial

from ...exceptions import ChannelException, TimeoutException


class SerialCommandConnection:
	name = 'serial adapter'
	monitor_command = 'ATMA'
	max_message = 2048

	def __init__ (self, port: str) -> None:
		self.port = port
		self.serial: serial.Serial | None = None
		self.lock = threading.RLock()
		self._synchronised = True
		self._streaming = False
		self._partial = bytearray()
		self._received = deque()
		self._transmit_until = 0

	def is_open (self) -> bool:
		return self.serial is not None and self.serial.is_open

	def _write (self, text: str) -> None:
		if not self.is_open():
			raise ChannelException('{} is not open'.format(self.name))
		data = text.encode('ascii') + b'\r'
		self._synchronised = False
		self._write_bytes(data)

	def _write_bytes (self, data: bytes) -> None:
		try:
			if self.serial.write(data) != len(data):
				raise ChannelException('Incomplete {} command'.format(self.name))
		except OSError as exc:
			raise ChannelException(str(exc)) from exc

	def _read_bytes (self, size: int | None = None) -> bytes:
		if not self.is_open():
			raise ChannelException('{} is not open'.format(self.name))
		try:
			return self.serial.read(size if size is not None else self.serial.in_waiting or 1)
		except OSError as exc:
			raise ChannelException(str(exc)) from exc

	def _read_prompt (self, timeout: float) -> str:
		deadline = time.monotonic() + timeout
		response = bytearray()
		while time.monotonic() < deadline:
			response.extend(self._read_bytes())
			if response.endswith(b'>'):
				self._synchronised = True
				try:
					return response[:-1].decode('ascii')
				except UnicodeDecodeError as exc:
					raise ChannelException('Invalid {} serial response'.format(self.name)) from exc
			if len(response) > 16384:
				break
		self._synchronised = False
		raise TimeoutException('{} command prompt timed out'.format(self.name))

	def _lines (self, response: str, command: str = '') -> list[str]:
		lines = [line.strip() for line in response.replace('\n', '\r').split('\r') if line.strip()]
		return [line for line in lines if line != command]

	def command (self, text: str, timeout: float = 1) -> list[str]:
		with self.lock:
			self.stop_request()
			if not self._synchronised:
				# Cancel an incomplete AT exchange, never repeat its vehicle request.
				self._write_bytes(b' ')
				self._read_prompt(0.5)
			self._write(text)
			lines = self._lines(self._read_prompt(timeout), text)
			if '?' in lines:
				raise ChannelException('{} rejected command {}'.format(self.name, text))
			return lines

	def stop_request (self) -> None:
		'''Return to the command prompt without replaying a vehicle request.

		Keep responses arriving during cancellation for the channel's next read.
		A carriage return here would repeat the previous command at an idle prompt.
		'''
		with self.lock:
			if not self._streaming:
				return
			# Do not cancel while a raw request is still going onto the bus.
			remaining = self._transmit_until - time.perf_counter()
			if remaining > 0:
				time.sleep(remaining)
			self._write_bytes(b' ')
			tail = self._partial.decode('ascii') + self._read_prompt(0.5)
			self._partial.clear()
			self._streaming = False
			self._received.extend(self._lines(tail))

	def start_request (self, text: str, transmit_time: float = 0) -> None:
		with self.lock:
			self.stop_request()
			self._write(text)
			self._streaming = True
			self._transmit_until = time.perf_counter() + len(text) * 10 / self.serial.baudrate + transmit_time

	def read_line (self, timeout: float, monitor: str | None = None) -> str:
		'''Read one response while preserving partial lines and late replies.'''
		with self.lock:
			deadline = time.monotonic() + timeout
			while True:
				while self._received:
					line = self._received.popleft()
					if line not in ('NO DATA', 'STOPPED'):
						return line
				if time.monotonic() >= deadline:
					raise TimeoutException('No response from the ECU')
				if not self._streaming:
					self.start_request(monitor or self.monitor_command)
				for byte in self._read_bytes():
					if byte in (10, 13, 62):
						if self._partial:
							try:
								self._received.append(self._partial.decode('ascii').strip())
							except UnicodeDecodeError as exc:
								raise ChannelException('Invalid {} serial response'.format(self.name)) from exc
							self._partial.clear()
						if byte == 62:
							self._streaming = False
							self._synchronised = True
					else:
						self._partial.append(byte)
					if len(self._partial) > self.max_message * 2 + 32:
						raise ChannelException('{} receive line is too long'.format(self.name))

	def reset_buffers (self) -> None:
		with self.lock:
			self.stop_request()
			self._received.clear()
			self._partial.clear()


