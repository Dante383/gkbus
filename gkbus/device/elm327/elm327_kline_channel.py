'''ELM327 K-Line with native KWP framing. Raw UART loaders are not supported.'''
from collections import deque
import time

from ...channel import KLineChannel, KLineTiming
from ...exceptions import ChannelException, ChannelNotSupportedException, OpeningChannelException, TimeoutException
from .connection import Elm327Connection


class Elm327KLineChannel(KLineChannel):

	max_discovery_baudrate = 10400
	max_baudrate = 10400
	max_kwp_payload = 8
	max_kwp_read_size = 240
	supports_ram_loader = False
	discovery_response_timeout = 1.0

	def __init__ (self, port: str, baudrate: int = 10400, timing: KLineTiming | None = None) -> None:
		super().__init__(baudrate, timing)
		self.connection = Elm327Connection(port)
		self._link = None

	def open (self) -> None:
		if self.is_open():
			return
		self.set_baudrate(self.baudrate)
		self.connection.open()
		try:
			self.connection.command('ATTP5')
			self.connection.command('ATIB10')
		except OSError as exc:
			self.close()
			raise OpeningChannelException(str(exc)) from exc

	def is_open (self) -> bool:
		return self.connection.is_open()

	def close (self) -> None:
		try:
			if self._link is not None:
				self._link.close()
		finally:
			self.connection.close()

	def set_baudrate (self, baudrate: int) -> None:
		if baudrate != 10400:
			raise ChannelNotSupportedException('This ELM327 K-Line driver supports 10400 baud')
		self.baudrate = baudrate

	def reset_buffers (self) -> None:
		self.connection.reset_buffers()
		if self._link is not None:
			self._link.responses.clear()

	def kwp2000 (self, tx_id: int, rx_id: int):
		return Elm327KwpLink(self, tx_id, rx_id)

	def open_bootstrap (self) -> None:
		raise ChannelNotSupportedException('ELM327 does not support raw BSL, MTOS or RSW loaders')

	def read (self, size: int, timeout: float) -> bytes:
		raise ChannelNotSupportedException('ELM327 requires its native KWP link; raw reads are not supported')

	def write (self, data: bytes) -> int:
		raise ChannelNotSupportedException('ELM327 requires its native KWP link; raw writes are not supported')

	def fast_init (self, payload: bytes) -> bytes:
		raise ChannelNotSupportedException('ELM327 requires its native KWP link for initialization')


class Elm327KwpLink:
	'''Delegate KWP header/checksum generation to ELM; return full received frames.

	Kwp2000OverKLineTransport still validates response lengths, addresses and
	checksums. The adapter cannot send PDUs longer than eight bytes.
	'''

	def __init__ (self, channel, tx_id: int, rx_id: int) -> None:
		self.channel = channel
		self.tx_id, self.rx_id = tx_id, rx_id
		self.responses = deque()
		self._last_response = 0

	def open (self) -> None:
		if self.channel._link is self:
			return
		if not self.channel.is_open():
			raise ChannelException('ELM327 channel is not open')
		if self.channel._link not in (None, self):
			raise ChannelException('Only one ELM327 KWP link can be open')
		# A nonzero length selects a three-byte KWP header. ELM inserts its length.
		self.channel.connection.command('ATSH81{:02X}{:02X}'.format(self.tx_id, self.rx_id))
		self.channel._link = self

	def close (self) -> None:
		try:
			self.channel.connection.stop_request()
		finally:
			self.responses.clear()
			if self.channel._link is self:
				self.channel._link = None

	def fast_init (self, pdu: bytes) -> None:
		if pdu != b'\x81':
			raise ChannelNotSupportedException('ELM327 fast init requires StartCommunication')
		connection = self.channel.connection
		connection.reset_buffers()
		self.responses.clear()
		connection.command('ATPC')
		connection.command('ATTP5')
		connection.command('ATSH81{:02X}{:02X}'.format(self.tx_id, self.rx_id))
		lines = connection.command('ATFI', 2)
		if not any('BUS INIT: OK' in line for line in lines):
			raise TimeoutException('ELM327 could not initialize K-Line')
		# ELM consumes the StartCommunication reply itself.

	def send (self, data: bytes, timeout: float) -> None:
		if not 1 <= len(data) <= self.channel.max_kwp_payload:
			raise ChannelNotSupportedException('ELM327 supports KWP requests of at most 8 bytes')
		gap = self.channel.timing.p3_min / 1000 - (time.monotonic() - self._last_response)
		if gap > 0:
			time.sleep(gap)
		# Stop after one frame. Later response-pending replies are monitored,
		# never obtained by repeating a potentially destructive request.
		connection = self.channel.connection
		if connection._streaming:
			connection.stop_request()
			connection.command('ATBI')
		# recv() validates the full reply without waiting for the ELM idle timer.
		connection.start_request(data.hex() + ('1' if len(data) < 8 else ''),
			(len(data) + 4) * 10 / self.channel.baudrate + 0.01)

	def recv (self, timeout: float) -> bytes:
		deadline = time.monotonic() + timeout
		while not self.responses:
			remaining = deadline - time.monotonic()
			if remaining <= 0:
				raise TimeoutException('No KWP response from the ECU')
			self.responses.extend(self._frames([self.channel.connection.read_line(remaining)]))
		self._last_response = time.monotonic()
		return self.responses.popleft()

	def _frames (self, lines: list[str]) -> list[bytes]:
		frames = []
		for line in lines:
			if line in ('NO DATA', 'STOPPED', 'OK') or line.startswith('BUS INIT: OK'):
				continue
			try:
				frames.append(bytes.fromhex(line))
			except ValueError as exc:
				raise ChannelException('ELM327: {}'.format(line)) from exc
		return frames
