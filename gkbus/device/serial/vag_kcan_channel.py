import logging
import threading
import time
from collections import deque

import serial

from ...channel import CanChannel, CanFilter, CanFrame, IsoTpLink, IsoTpParams
from ...exceptions import ChannelException, OpeningChannelException, TimeoutException

logger = logging.getLogger(__name__)

# The PIC's 40 MHz CAN clock uses twenty time quanta per bit.
CAN_TIMING = {125_000: 7, 250_000: 3, 500_000: 1, 1_000_000: 0}
# Host UART rate used by the adapter's CAN protocol, separate from the CAN bitrate.
SERIAL_BAUDRATE = 830_000
COMMAND_TIMEOUT = 1.0


class VagKCanChannel(CanChannel):
	'''
	Classic CAN through a VAG K+CAN Commander serial adapter. RTS selects its PIC CAN
	controller; clearing RTS returns the FTDI to K-Line. This is not a slcan adapter.
	Only standard (11 bit) identifiers are supported.

	The PIC sends command replies and CAN frames on the same serial stream. Receive
	and setup commands share a reader; ISO-TP uses the existing CanChannel link
	'''

	# Fewer serial bridge exchanges outweigh ECU encoding time.
	prefer_compressed_reads = True

	def __init__ (self, port: str, bitrate: int = 500_000,
		filters: list[CanFilter] | None = None) -> None:
		if bitrate not in CAN_TIMING:
			raise ValueError('Unsupported VAG K+CAN bitrate: {}'.format(bitrate))
		super().__init__(bitrate, filters)
		self.port = port
		self._serial: serial.Serial | None = None
		self._command_lock = threading.Lock()
		self._read_lock = threading.Lock()
		self._buffer = bytearray()
		self._frames = deque()
		self._discarded = 0
		self._error = None
		self._last_tx = 0.0

	def open (self) -> None:
		if self.is_open():
			return
		port = serial.Serial(port=None, baudrate=SERIAL_BAUDRATE, timeout=0.05,
			write_timeout=COMMAND_TIMEOUT)
		port.port = self.port
		port.dtr = False
		port.rts = False
		self._serial = port
		self._error = None
		self._last_tx = 0.0
		self._buffer.clear()
		self._frames.clear()
		self._discarded = 0
		try:
			port.open()
			# Select the PIC and clear stale bytes while it is held in reset.
			port.rts = True
			port.dtr = True
			time.sleep(0.1)
			port.reset_input_buffer()
			port.dtr = False
			time.sleep(0.1)
			self._command(0x55, bytes([CAN_TIMING[self.bitrate], 0xFA, 0x07]))
			self._apply_filters()
		except (OSError, ChannelException) as e:
			self.close()
			raise OpeningChannelException(e) from e

	def is_open (self) -> bool:
		return self._serial is not None and self._serial.is_open

	def close (self) -> None:
		port, self._serial = self._serial, None
		if port is not None:
			try:
				if port.is_open:
					port.rts = False
			finally:
				port.close()

	def send (self, frame: CanFrame) -> None:
		if frame.extended or not 0 <= frame.identifier <= 0x7FF:
			raise ValueError('VAG K+CAN requires an 11 bit CAN identifier')
		if len(frame.data) > 8:
			raise ValueError('Classic CAN frames contain at most 8 bytes')
		identifier = bytes([frame.identifier >> 3, (frame.identifier & 7) << 2, 0, 0])
		with self._command_lock:
			# The PIC has a small transmit queue. Account for a worst-case stuffed CAN
			# frame and controller service time instead of relying on USB latency.
			wait = self._last_tx + 135 / self.bitrate + 0.001 - time.monotonic()
			if wait > 0:
				time.sleep(wait)
			self._write(0x60, identifier + frame.data)
			self._last_tx = time.monotonic()

	def isotp (self, tx_id: int, rx_id: int, params: IsoTpParams | None = None) -> IsoTpLink:
		# Request one consecutive frame at a time to leave the PIC receive-buffer headroom.
		return super().isotp(tx_id, rx_id, params or IsoTpParams(blocksize=1))

	def _apply_filters (self) -> None:
		if not self.is_open() or self._error is not None:
			return
		# Keep unrelated ECU broadcasts out of the PIC's small receive buffers.
		# A common mask admits all requested filters; recv() checks each one exactly.
		identifier = self._filters[0].can_id if self._filters else 0
		mask = 0x7FF if self._filters else 0
		for item in self._filters:
			mask &= item.can_mask & ~(item.can_id ^ identifier)
		identifier &= mask
		match = bytes([identifier >> 3, (identifier & 7) << 2, 0, 0])
		# Bit 6 requests identifier-type matching (standard frames only).
		acceptance = bytes([mask >> 3, ((mask & 7) << 2) | 0x40, 0, 0])
		self._command(0x53, match * 6 + acceptance * 2)

	def recv (self, timeout: float) -> CanFrame:
		deadline = time.monotonic() + timeout
		with self._read_lock:
			while True:
				self._check_open()
				if self._frames:
					frame = self._frames.popleft()
				else:
					command, payload = self._read_packet(deadline)
					frame = self._decode_frame(payload) if command == 0x70 else None
				if frame is not None and self._matches_filters(frame):
					return frame
				if time.monotonic() >= deadline:
					raise TimeoutException

	def _check_open (self) -> None:
		if self._error is not None:
			raise ChannelException(self._error) from self._error
		if not self.is_open():
			raise ChannelException('VAG K+CAN channel is not open')

	def _command (self, command: int, data: bytes) -> None:
		with self._command_lock, self._read_lock:
			self._check_open()
			try:
				self._write(command, data)
				deadline = time.monotonic() + COMMAND_TIMEOUT
				while True:
					if time.monotonic() >= deadline:
						raise TimeoutException('VAG K+CAN command 0x{:02X} timed out'.format(command))
					reply, payload = self._read_packet(deadline, command)
					if reply == 0x70:
						frame = self._decode_frame(payload)
						if self._matches_filters(frame):
							self._frames.append(frame)
						continue
					if reply == 0x60:
						continue
					if reply != command or payload:
						raise ChannelException('Unexpected VAG K+CAN reply: {:02X} {}'.format(reply, payload.hex()))
					return
			except OSError as e:
				# A late acknowledgement must not be mistaken for the next command's reply.
				self._error = e
				if isinstance(e, ChannelException):
					raise
				raise ChannelException(e) from e

	def _write (self, command: int, data: bytes) -> None:
		self._check_open()
		try:
			packet = bytes([command, len(data)]) + data
			if self._serial.write(packet) != len(packet):
				raise serial.SerialTimeoutException('Incomplete VAG K+CAN command')
		except OSError as e:
			self._error = e
			raise ChannelException(e) from e

	def _decode_frame (self, payload: bytes) -> CanFrame:
		identifier = (payload[0] << 3) | ((payload[1] >> 2) & 7)
		return CanFrame(identifier, payload[4:], extended=False)

	def _read_packet (self, deadline: float, expected: int | None = None) -> tuple[int, bytes]:
		buffer = self._buffer
		port = self._serial
		first_read = True
		while True:
			self._check_open()
			while len(buffer) >= 2:
				command, length = buffer[:2]
				valid = (command == 0x70 and 4 <= length <= 12 or
					command in (0x53, 0x55, 0x60) and length == 0)
				# After damage, only a valid CAN frame or the pending setup reply can
				# restore framing. Never replay a CAN write on a missing PIC reply.
				if not valid or self._discarded and command not in (0x70, expected):
					del buffer[0]
					self._discarded += 1
					continue
				if len(buffer) < length + 2:
					break
				payload = bytes(buffer[2:length + 2])
				if command == 0x70 and (payload[1] & 0xE3 or payload[2:4] != b'\x00\x00'):
					del buffer[0]
					self._discarded += 1
					continue
				del buffer[:length + 2]
				if self._discarded:
					logger.warning('VAG K+CAN discarded %s damaged serial bytes; resynchronising', self._discarded)
					self._discarded = 0
				return command, payload
			try:
				waiting = port.in_waiting
				# A zero timeout still polls queued bytes once; continuous noise must
				# not keep an expired receive alive indefinitely.
				if time.monotonic() >= deadline and (not waiting or not first_read):
					raise TimeoutException('VAG K+CAN receive timed out')
				buffer.extend(port.read(min(waiting, 4096) or 1))
				first_read = False
			except TimeoutException:
				raise
			except OSError as e:
				self._error = e
				raise ChannelException(e) from e
