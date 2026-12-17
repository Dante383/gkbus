'''Classic CAN and ISO-TP through the standard ELM327 AT interface.

The adapter supplies receive flow control. Python checks ISO-TP lengths and
sequence numbers and segments outgoing PDUs. No diagnostic request is replayed.
'''
from collections import deque
import math
import time

from ...channel import CanChannel, CanFilter, CanFrame, IsoTpLink, IsoTpParams
from ...exceptions import ChannelException, ChannelNotSupportedException, TimeoutException
from .connection import Elm327Connection


class Elm327CanChannel(CanChannel):

	prefer_compressed_reads = True
	receive_window = 1
	# Native KWP is validated first; RAM-loader CAN protocols require separate qualification.
	supports_ram_loader = False

	def __init__ (self, port: str, bitrate: int = 500000, filters: list[CanFilter] | None = None) -> None:
		super().__init__(bitrate, filters)
		self.connection = Elm327Connection(port)
		self._link = None
		self._mode = None
		self._tx_id = None

	def open (self) -> None:
		if self.bitrate not in (250000, 500000):
			raise ChannelNotSupportedException('ELM327 CAN supports 250 or 500 Kbps')
		self.connection.open()

	def is_open (self) -> bool:
		return self.connection.is_open()

	def close (self) -> None:
		try:
			if self._link is not None:
				self._link.close()
		finally:
			self.connection.close()
			self._mode = self._tx_id = None

	def _configure (self, extended: bool, native: bool) -> None:
		mode = (extended, native)
		if self._mode == mode:
			return
		protocol = (7 if extended else 6) + (2 if self.bitrate == 250000 else 0)
		for command in ('ATPC', 'ATTP{}'.format(protocol), 'ATH1', 'ATD0', 'ATCAF0',
			'ATCFC{}'.format(int(native)), 'ATR1', 'ATBI'):
			self.connection.command(command)
		self._mode = mode
		self._tx_id = None

	def _header (self, identifier: int, extended: bool) -> str:
		return ('{:08X}' if extended else '{:03X}').format(identifier)

	def _set_header (self, identifier: int, extended: bool) -> None:
		if self._tx_id != identifier:
			self.connection.command('ATSH' + self._header(identifier, extended))
			self._tx_id = identifier

	def _apply_filters (self) -> None:
		if self._mode is None or self._mode[1]:
			return
		extended = self._mode[0]
		item = self._filters[0] if len(self._filters) == 1 else CanFilter(0, 0)
		self.connection.command('ATCM' + self._header(item.can_mask, extended))
		self.connection.command('ATCF' + self._header(item.can_id, extended))

	def _raw (self, extended: bool) -> None:
		if self._link is not None:
			raise ChannelException('Close the ELM327 ISO-TP link before using raw CAN')
		if self._mode != (extended, False):
			self._configure(extended, False)
			self._apply_filters()

	def send (self, frame: CanFrame) -> None:
		if len(frame.data) != 8:
			raise ChannelNotSupportedException('ELM327 raw CAN requires eight-byte frames')
		with self.connection.lock:
			self._raw(frame.extended)
			self._set_header(frame.identifier, frame.extended)
			self.connection.start_request(frame.data.hex(), 160 / self.bitrate + 0.002)

	def recv (self, timeout: float) -> CanFrame:
		with self.connection.lock:
			self._raw(self._mode[0] if self._mode else False)
			deadline = time.monotonic() + timeout
			while True:
				frames = self._frames([self.connection.read_line(max(0, deadline - time.monotonic()))])
				for frame in frames:
					if self._matches_filters(frame):
						return frame

	def _frames (self, lines: list[str]) -> list[CanFrame]:
		frames = []
		for line in lines:
			if line in ('OK', 'NO DATA', 'STOPPED'):
				continue
			line = line.replace(' ', '')
			extended = len(line) % 2 == 0
			header = 8 if extended else 3
			try:
				frame = CanFrame(int(line[:header], 16), bytes.fromhex(line[header:]), extended)
			except ValueError as exc:
				raise ChannelException('ELM327: {}'.format(line)) from exc
			if not 1 <= len(frame.data) <= 8:
				raise ChannelException('Invalid ELM327 CAN frame')
			frames.append(frame)
		return frames

	def isotp (self, tx_id: int, rx_id: int, params: IsoTpParams | None = None):
		return Elm327IsoTpLink(self, tx_id, rx_id, params)


class Elm327IsoTpLink(IsoTpLink):
	'''One ISO-TP conversation, with paced receive flow control inside ELM.'''

	def __init__ (self, channel, tx_id: int, rx_id: int, params=None) -> None:
		super().__init__(tx_id, rx_id, params)
		self.channel = channel
		self._opened = False
		self._response_mode = None
		self._responses = deque()
		self._received = bytearray()
		self._length = 0
		self._sequence = 1

	def open (self) -> None:
		if self._opened:
			return
		if not self.channel.is_open() or self.channel._link is not None:
			raise ChannelException('ELM327 CAN channel is closed or already has an ISO-TP link')
		if self.params.padding is None:
			raise ChannelNotSupportedException('ELM327 ISO-TP requires padded CAN frames')
		if self.params.blocksize or not 0 <= self.params.stmin <= 127:
			raise ChannelNotSupportedException('ELM327 receive flow control requires blocksize 0 and stmin 0..127 ms')
		extended = max(self.tx_id, self.rx_id) > 0x7FF
		channel = self.channel
		channel._configure(extended, True)
		channel._set_header(self.tx_id, extended)
		# A slow host UART needs spacing to drain the adapter's receive buffer.
		minimum_stmin = 0 if channel.connection.serial.baudrate >= 500000 else 10
		separation = max(minimum_stmin, math.ceil(self.params.stmin))
		for command in ('ATR1', 'ATCRA' + channel._header(self.rx_id, extended),
			'ATFCSH' + channel._header(self.tx_id, extended),
			'ATFCSD3000{:02X}'.format(separation), 'ATFCSM1'):
			channel.connection.command(command)
		channel._link = self
		self._response_mode = True
		self._opened = True

	def is_open (self) -> bool:
		return self._opened and self.channel.is_open()

	def close (self) -> None:
		try:
			self.channel.connection.stop_request()
		finally:
			self._opened = False
			self._response_mode = None
			self._responses.clear()
			self._received.clear()
			self._length = 0
			if self.channel._link is self:
				self.channel._link = None

	def _exchange (self, data: bytes, timeout: float, response: bool = True) -> list[CanFrame]:
		connection = self.channel.connection
		deadline = time.monotonic() + timeout
		if self._response_mode != response:
			connection.command('ATR{}'.format(int(response)), min(timeout, 1))
			self._response_mode = response
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			raise TimeoutException('ELM327 ISO-TP transmission timed out')
		padding = self.params.padding if self.params.padding is not None else 0
		data = data.ljust(8, bytes([padding]))
		if not response:
			return self.channel._frames(connection.command(data.hex(), remaining))
		# Read frames as they arrive. Do not wait for the adapter's idle timeout.
		# recv() checks the complete ISO-TP reply before the next request starts.
		connection.start_request(data.hex(), 160 / self.channel.bitrate + 0.002)
		return self.channel._frames([connection.read_line(remaining)])

	def _collect (self, frames: list[CanFrame]) -> None:
		for frame in frames:
			if frame.identifier != self.rx_id:
				continue
			data = frame.data
			kind = data[0] >> 4
			if kind == 0:
				length = data[0] & 15
				if not 1 <= length <= min(7, len(data) - 1) or self._length:
					raise ChannelException('Invalid ELM327 ISO-TP single frame')
				self._responses.append(data[1:1 + length])
			elif kind == 1:
				if len(data) != 8 or self._length:
					raise ChannelException('Invalid ELM327 ISO-TP first frame')
				self._length = (data[0] & 15) << 8 | data[1]
				if self._length <= 7:
					raise ChannelException('Invalid ELM327 ISO-TP message length')
				self._received = bytearray(data[2:])
				self._sequence = 1
			elif kind == 2:
				if not self._length or data[0] & 15 != self._sequence:
					raise ChannelException('ELM327 ISO-TP consecutive-frame sequence mismatch')
				if len(data) - 1 < min(7, self._length - len(self._received)):
					raise ChannelException('Truncated ELM327 ISO-TP consecutive frame')
				self._received.extend(data[1:])
				self._sequence = (self._sequence + 1) & 15
				if len(self._received) >= self._length:
					self._responses.append(bytes(self._received[:self._length]))
					self._received.clear()
					self._length = 0
			elif kind != 3:
				raise ChannelException('Invalid ELM327 ISO-TP frame type')

	def send (self, data: bytes, timeout: float) -> None:
		if not self.is_open():
			raise ChannelException('ELM327 ISO-TP link is not open')
		if not 1 <= len(data) <= 4095:
			raise ValueError('ISO-TP payload must contain 1..4095 bytes')
		with self.channel.connection.lock:
			deadline = time.monotonic() + timeout
			def exchange(frame, response=True):
				remaining = deadline - time.monotonic()
				if remaining <= 0:
					raise TimeoutException('ELM327 ISO-TP transmission timed out')
				return self._exchange(frame, remaining, response)
			self._responses.clear()
			self._received.clear()
			self._length = 0
			if len(data) <= 7:
				self._collect(exchange(bytes([len(data)]) + data))
				return
			frames = exchange(bytes([0x10 | len(data) >> 8, len(data) & 255]) + data[:6])
			position, sequence, count = 6, 1, 0
			blocksize = separation = 0
			while position < len(data):
				if count == 0:
					control = next((frame.data for frame in frames
						if frame.identifier == self.rx_id and frame.data[0] >> 4 == 3), None)
					if control is None or len(control) < 3 or control[0] != 0x30:
						raise ChannelException('ELM327 did not receive ISO-TP continue-to-send flow control')
					blocksize = control[1]
					value = control[2]
					if value > 127 and not 0xF1 <= value <= 0xF9:
						raise ChannelException('Invalid ISO-TP flow-control separation time')
					separation = value / 1000 if value <= 127 else (value - 0xF0) / 10000
				if separation:
					time.sleep(separation)
				chunk = data[position:position + 7]
				position += len(chunk)
				count += 1
				boundary = bool(blocksize and count == blocksize)
				frames = exchange(bytes([0x20 | sequence]) + chunk,
					response=position == len(data) or boundary)
				sequence = (sequence + 1) & 15
				if boundary:
					count = 0
			self._collect(frames)

	def recv (self, timeout: float) -> bytes:
		if not self.is_open():
			raise ChannelException('ELM327 ISO-TP link is not open')
		with self.channel.connection.lock:
			deadline = time.monotonic() + timeout
			while not self._responses:
				remaining = deadline - time.monotonic()
				if remaining <= 0:
					raise TimeoutException('No CAN response from the ECU')
				self._collect(self.channel._frames([self.channel.connection.read_line(remaining)]))
			return self._responses.popleft()
