'''Native ISO-TP diagnostics and raw CAN frames through the STN command interface.'''

from collections import deque
import time

from ...channel import CanChannel, CanFilter, CanFrame, IsoTpLink, IsoTpParams
from ...exceptions import ChannelException, TimeoutException
from .connection import ObdLinkConnection


class ObdLinkCanChannel(CanChannel):
	'''Raw CAN or one native ISO-TP link on the adapter's shared command stream.'''

	prefer_compressed_reads = True
	# Raw-frame bursts fit comfortably in the SX's 2 KiB receive buffer.
	receive_window = 16

	def __init__ (self, port: str, bitrate: int = 500000, filters: list[CanFilter] | None = None) -> None:
		super().__init__(bitrate, filters)
		self.connection = ObdLinkConnection(port)
		self._link = None
		self._raw_extended = None
		self._tx_id = None

	def open (self) -> None:
		self.connection.open()

	def is_open (self) -> bool:
		return self.connection.is_open()

	def close (self) -> None:
		try:
			if self._link is not None:
				self._link.close()
			self.connection.close()
		finally:
			self._raw_extended = None
			self._tx_id = None

	def _raw_mode (self, extended: bool = False) -> None:
		if self._link is not None:
			raise ChannelException('Close the OBDLink ISO-TP link before using raw CAN')
		if self._raw_extended == extended:
			return
		self._configure_protocol(32 if extended else 31)
		for command in (
			'STPBR{}'.format(self.bitrate), 'ATH1', 'ATD0', 'ATCAF0',
			'STCSEGT0', 'STCSEGR0', 'ATCFC0', 'STCMM1', 'STPTRQ1', 'STPTO32767'):
			self.connection.command(command)
		self._raw_extended = extended
		self._tx_id = None
		self._apply_filters()

	def _configure_protocol (self, protocol: int) -> None:
		# SX retains formatting flags across raw/ISO-TP preset changes. Restore
		# volatile defaults first; ATD does not write the adapter's saved settings.
		for command in ('ATD', 'ATE0', 'ATL0', 'ATS0', 'ATAT0', 'ATAL', 'STP{}'.format(protocol)):
			self.connection.command(command)

	def _apply_filters (self) -> None:
		if self._raw_extended is None:
			return
		self.connection.command('STFAC')
		format_id = '{:08X}' if self._raw_extended else '{:03X}'
		for item in self._filters:
			self.connection.command('STFAP{},{}'.format(
				format_id.format(item.can_id), format_id.format(item.can_mask)))

	def send (self, frame: CanFrame) -> None:
		if not 1 <= len(frame.data) <= 8:
			raise ValueError('OBDLink raw CAN frames must contain 1 to 8 bytes')
		with self.connection.lock:
			self._raw_mode(frame.extended)
			if self._tx_id != frame.identifier:
				self.connection.command(('ATSH{:08X}' if frame.extended else 'ATSH{:03X}').format(frame.identifier))
				self._tx_id = frame.identifier
			# STPX enables ISO-TP segmentation; ordinary hex preserves the raw frame.
			self.connection.start_request(frame.data.hex(), 160 / self.bitrate + 0.002)

	def recv (self, timeout: float):
		with self.connection.lock:
			self._raw_mode(self._raw_extended or False)
			deadline = time.monotonic() + timeout
			while True:
				line = self.connection.read_line(max(0, deadline - time.monotonic())).replace(' ', '')
				# Both identifier widths can be received, regardless of the TX preset.
				extended = len(line) % 2 == 0
				header_size = 8 if extended else 3
				try:
					frame = CanFrame(int(line[:header_size], 16), bytes.fromhex(line[header_size:]), extended)
				except ValueError as exc:
					raise ChannelException('OBDLink: {}'.format(line)) from exc
				if not 0 < len(frame.data) <= 8:
					raise ChannelException('Invalid OBDLink CAN frame: {}'.format(line))
				if self._matches_filters(frame):
					return frame

	def isotp (self, tx_id: int, rx_id: int, params: IsoTpParams | None = None):
		return ObdLinkIsoTpLink(self, tx_id, rx_id, params)


class ObdLinkIsoTpLink(IsoTpLink):
	'''Native STN segmentation and flow control; owns the channel until closed.'''

	def __init__ (self, channel: ObdLinkCanChannel, tx_id: int, rx_id: int, params=None) -> None:
		super().__init__(tx_id, rx_id, params)
		self.channel = channel
		self._opened = False
		self._responses = deque()

	def open (self) -> None:
		if self._opened:
			return
		if self.channel._link is not None:
			raise ChannelException('Only one OBDLink ISO-TP link can be open')
		if not self.channel.is_open():
			raise ChannelException('OBDLink CAN channel is not open')
		if self.params.stmin or self.params.blocksize:
			raise ValueError('OBDLink uses its native ISO-TP receive timing')
		extended = max(self.tx_id, self.rx_id) > 0x7FF
		self._header = '{:08X}' if extended else '{:03X}'
		tx, rx = self._header.format(self.tx_id), self._header.format(self.rx_id)
		mask = '1FFFFFFF' if extended else '7FF'
		self.channel.connection.reset_buffers()
		self.channel._raw_extended = None
		self.channel._configure_protocol(34 if extended else 33)
		for command in ('ATH0',
			'STPBR{}'.format(self.channel.bitrate), 'ATCAF1', 'ATCFC1', 'STCSEGR1', 'STCMM1', 'STCFCPC',
			'STCFCPA{},{}'.format(tx, rx), 'STFAP{},{}'.format(rx, mask)):
			self.channel.connection.command(command)
		self.channel._link = self
		self._opened = True

	def is_open (self) -> bool:
		return self._opened and self.channel.is_open()

	def close (self) -> None:
		self._opened = False
		self._responses.clear()
		if self.channel._link is self:
			self.channel._link = None

	def send (self, data: bytes, timeout: float) -> None:
		if not self.is_open():
			raise ChannelException('OBDLink ISO-TP link is not open')
		self._responses.clear()
		self._responses.extend(self.channel.connection.exchange(data, timeout, self._header.format(self.tx_id)))
		if not self._responses:
			raise TimeoutException('No CAN response from the ECU')

	def recv (self, timeout: float) -> bytes:
		if not self.is_open():
			raise ChannelException('OBDLink ISO-TP link is not open')
		if not self._responses:
			# Listen without transmitting another request (e.g. after response-pending).
			self._responses.extend(self.channel.connection.receive(timeout))
		if not self._responses:
			raise TimeoutException('No CAN response from the ECU')
		return self._responses.popleft()
