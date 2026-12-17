'''Raw K-Line through STN commands; framing stays with the transport or loader.'''

import math
import time
from dataclasses import replace

from ...channel import KLineChannel, KLineTiming
from ...exceptions import OpeningChannelException, TimeoutException
from .connection import ObdLinkConnection


class ObdLinkKLineChannel(KLineChannel):
	'''Raw K-Line bytes through STN; KWP framing belongs to the transport.'''

	discovery_response_timeout = 0.25
	# STN1130 can lose replies at 750k in both KWP and raw-loader exchanges.
	# Keep automatic handoffs within the qualified range; explicit rates remain.
	max_discovery_baudrate = 375000
	max_loader_baudrate = 375000
	# Raw ISO reception has a smaller FIFO than the advertised CAN message buffer.
	max_read_size = 240
	max_write_size = 240
	# At this rate, KWP bulk writes can omit the SX's whole-millisecond byte gap.
	max_unpaced_write_baudrate = 57692
	# ASCII command round trips dominate small raw-kernel exchanges.
	prefer_streaming_reads = True

	def __init__ (self, port: str, baudrate: int = 10400, timing: KLineTiming | None = None) -> None:
		timing = timing if timing is not None else KLineTiming()
		super().__init__(baudrate, replace(timing, p4_min=max(1, math.ceil(timing.p4_min))))
		self.connection = ObdLinkConnection(port)
		self._buffer = bytearray()
		self._last_read = 0

	def open (self) -> None:
		if self.is_open():
			return
		self.connection.open()
		try:
			self._configure()
		except OSError as exc:
			self.close()
			raise OpeningChannelException(str(exc)) from exc

	def _configure (self) -> None:
		# Raw ISO mode leaves complete KWP frames to gkbus. The SX's native KWP
		# mode restricts transmitted data to 64 bytes, too small for TransferData.
		for command in ('STPC', 'STP21', 'ATH1', 'STPCB0', 'STFAC', 'STFAP00,00', 'STIAT0', 'STIP1X20'):
			self.connection.command(command)
		self.set_baudrate(self.baudrate)

	def is_open (self) -> bool:
		return self.connection.is_open()

	def close (self) -> None:
		self.connection.close()
		self._buffer.clear()

	def set_baudrate (self, baudrate: int) -> None:
		if self.is_open():
			self.connection.command('STPBR{}'.format(baudrate))
			self.connection.command('STPCB0')
			# Keep the selected gaps and receive timing across baudrate changes.
			self.set_timing(self.timing)
		self.baudrate = baudrate

	def set_timing (self, timing: KLineTiming) -> None:
		timing = replace(timing, p4_min=math.ceil(timing.p4_min))
		if self.is_open():
			self.connection.command('STPTRQ{}'.format(max(1, math.ceil(timing.p3_min))))
			# STIP4 accepts whole milliseconds; STN times the request bytes itself.
			self.connection.command('STIP4{}'.format(timing.p4_min))
			self.connection.command('STIP1X{}'.format(max(1, math.ceil(timing.p1_max))))
		super().set_timing(timing)

	def reset_buffers (self) -> None:
		self.connection.reset_buffers()
		self._buffer.clear()

	def fast_init (self, payload: bytes) -> bytes:
		self._buffer.clear()
		self.connection.command('STPC')
		self.connection.command('STP25')
		self.connection.command('ATH1')
		self.connection.command('STPTO400')
		response = self.connection.messages(self.connection.command(
			'STIFI25,25,{}'.format(payload.hex()), 1))
		self._configure()
		return b''.join(response)

	def write (self, data: bytes) -> int:
		# Cancelling STPX reception also ends the adapter's request-gap tracking.
		# Keep P3 relative to the last response, as the serial K-Line channel does.
		remaining = self.timing.p3_min / 1000 - (time.perf_counter() - self._last_read)
		if remaining > 0:
			time.sleep(remaining)
		transmit_time = len(data) * 10 / self.baudrate + (
			self.timing.p3_min + max(0, len(data) - 1) * self.timing.p4_min) / 1000
		# Leave a USB/frame boundary before another request can cancel reception.
		self.connection.start_exchange(data, transmit_time + 0.020)
		return len(data)

	def _read (self, size: int, timeout: float) -> bytes:
		deadline = time.monotonic() + timeout
		while len(self._buffer) < size:
			try:
				line = self.connection.read_line(max(0, deadline - time.monotonic()), monitor='STMA')
			except TimeoutException:
				break
			self._buffer.extend(b''.join(self.connection.messages([line])))
		data = bytes(self._buffer[:size])
		del self._buffer[:size]
		if data:
			self._last_read = time.perf_counter()
		return data

	def read (self, size: int, timeout: float) -> bytes:
		data = self._read(size, timeout)
		if len(data) < size:
			raise TimeoutException('No K-Line response from the ECU')
		return data
