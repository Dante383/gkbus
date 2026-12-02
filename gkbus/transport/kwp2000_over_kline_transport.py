import logging

from ..channel import KLineChannel
from ..exceptions import ChannelException, TimeoutException
from .transport_abc import PacketDirection, TransportABC

logger = logging.getLogger(__name__)

#: how long to wait for each frame the ECU sends in response to fast init
FAST_INIT_DRAIN_TIMEOUT = 0.4


def _debug (msg: str) -> None:
	if logger.isEnabledFor(logging.DEBUG):
		logger.debug(msg)


class Kwp2000OverKLineTransport (TransportABC):
	'''
	KWP2000 over K-Line (ISO 14230): every PDU is wrapped in a frame with a length byte,
	target and source addresses and a checksum
	'''

	channel: KLineChannel

	def __init__ (self, channel: KLineChannel, tx_id: int, rx_id: int, timeout: float = 2) -> None:
		'''
		:param channel: K-Line channel, e.g. from device.kline()
		:param tx_id: target address (the ECU)
		:param rx_id: source address (the tester)
		:param timeout: seconds to wait for a response
		'''
		super().__init__(channel, tx_id, rx_id, timeout)

	def send_pdu (self, pdu: bytes) -> int:
		data = self.build_payload(pdu)

		self._write(data)
		self._record(PacketDirection.OUTGOING, data)

		return len(pdu)

	def read_pdu (self, timeout: float | None = None) -> bytes:
		timeout = self._timeout(timeout)
		frame = self._read(4, timeout)
		frame += self._read(self._frame_size(frame) - len(frame), timeout)
		data = self._decode_frame(frame)
		self._record(PacketDirection.INCOMING, frame)
		return data

	def _frame_size (self, header: bytes) -> int:
		if len(header) < 4 or header[0] < 0x80:
			raise ChannelException('Invalid K-Line response header')
		# An empty length field puts the PDU length after the addresses.
		if header[0] == 0x80:
			return header[3] + 5
		return header[0] - 0x80 + 4

	def _decode_frame (self, frame: bytes) -> bytes:
		if len(frame) != self._frame_size(frame):
			raise ChannelException('K-Line response length mismatch')
		if frame[1:3] != bytes([self.rx_id, self.tx_id]):
			raise ChannelException('K-Line response address mismatch')
		if self.calculate_checksum(frame[:-1]) != frame[-1]:
			raise ChannelException('K-Line response checksum mismatch')
		header_size = 4 if frame[0] == 0x80 else 3
		return frame[header_size:-1]

	def init (self, init_pdu: bytes | None = None) -> bool:
		'''
		Open the channel if not opened already and, if a StartCommunication PDU is provided,
		wake up the ECU with ISO14230 fast init.

		Use the same frame validation as normal reads for the fast-init response.
		Otherwise drain a response; the first real request confirms the link.

		:param init_pdu: StartCommunication PDU to send as part of the fast init
		'''
		self.open()

		if init_pdu is None:
			return True

		response = self.channel.fast_init(self.build_payload(init_pdu))
		# Serial adapters can prepend break and request echo bytes. Look for a
		# complete incoming frame, without interpreting its KWP service.
		for offset in range(len(response)):
			frame = response[offset:]
			try:
				self._decode_frame(frame)
			except ChannelException:
				continue
			self._record(PacketDirection.INCOMING, frame)
			return True

		try:
			self.read_pdu(timeout=FAST_INIT_DRAIN_TIMEOUT)
		except TimeoutException:
			pass

		return True

	def calculate_checksum (self, payload: bytes) -> int:
		return sum(payload) & 0xFF

	def build_payload (self, data: bytes) -> bytes:
		data_length = len(data)

		# The format byte has six length bits; larger PDUs use the extra byte.
		if (data_length < 64):
			counter = 0x80 + data_length
		else:
			counter = 0x80
			data = bytes([data_length]) + data

		payload = bytes([counter, self.tx_id, self.rx_id])
		payload += data
		payload += self.calculate_checksum(payload).to_bytes(1, 'big')

		return payload

	def _write (self, data: bytes) -> int:
		_debug('K-Line sending: {}'.format(' '.join([hex(x) for x in list(data)])))
		return self.channel.write(data)

	def _read (self, length: int, timeout: float) -> bytes:
		_debug('K-Line trying to read {} bytes'.format(length))
		data = self.channel.read(length, timeout)
		_debug('K-Line success: {}'.format(' '.join([hex(x) for x in list(data)])))
		return data
