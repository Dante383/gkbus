import logging
import threading
import time
from dataclasses import dataclass

from ...channel import KLineChannel
from ...exceptions import ChannelException
from ..protocol_abc import ProtocolABC, ProtocolException
from .commands import AccessTimingParameters, StartDiagnosticSession
from .enums import TimingParameterIdentifier
from .kwp2000_command import Kwp2000Command
from .kwp2000_negative_status import Kwp2000NegativeStatus, Kwp2000NegativeStatusIdentifierEnum
from .kwp2000_response import Kwp2000Response, Kwp2000ResponseFrame

logger = logging.getLogger(__name__)

class Kwp2000Exception(ProtocolException):
	pass

class Kwp2000NegativeResponseException(Kwp2000Exception):
	def __init__ (self, status: Kwp2000NegativeStatus) -> None:
		self.status = status

	def __str__ (self) -> str:
		return '{} - {}'.format(hex(self.status.identifier), self.status.message)
	
	def __repr__ (self) -> str:
		return self.__str__()

@dataclass
class Kwp2000RequestFrame:
	service_identifier: int
	data: bytes

	def to_pdu (self) -> bytes:
		return self.service_identifier.to_bytes(1, 'big') + self.data

class Kwp2000Protocol (ProtocolABC):
	def __init__ (self, transport) -> None:
		super().__init__(transport)
		self._execute_lock = threading.Lock()
		self._keepalive_event = threading.Event()
		self._keepalive_thread = None
		self.keepalive_command = None
		self.keepalive_delay = 1.5
		self._last_execution_time = 0

	def init (self, init_command: Kwp2000Command, keepalive_command: Kwp2000Command | None = None, keepalive_delay: float = 1.5) -> bool:
		# Reinitializing must stop the previous tester-present thread first.
		self._stop_keepalive()
		init_frame = Kwp2000RequestFrame(init_command.get_service_identifier(), init_command.get_data())
		self.transport.init(init_frame.to_pdu())

		self.keepalive_command = keepalive_command
		self.keepalive_delay = keepalive_delay
		self._last_execution_time = time.time()
		if keepalive_command:
			self._start_keepalive()

		return True # there should be some error checking - but at this stage its hard to determine whether we succeeded


	def execute (self, command: Kwp2000Command, retries: int = 0, timeout: float | None = None, retry_callback=None) -> Kwp2000Response:
		'''
		Execute a command and return the response.

		:param retries: additional attempts after a channel error, only for commands safe to repeat.
			Negative responses and response-pending waits are not retried
		:param timeout: seconds to wait for the initial response on each attempt,
			the transport's timeout if not provided
		:param retry_callback: called before each retry with its number and the retry limit
		'''
		if retries < 0:
			raise ValueError('Retries must be nonnegative')
		frame = Kwp2000RequestFrame(command.get_service_identifier(), command.get_data())

		with self._execute_lock:
			if self._resets_timing(command):
				self._reset_channel_timing()
			channel = getattr(self.transport, 'channel', None)
			for attempt in range(retries + 1):
				try:
					if timeout is not None:
						self.transport.send_pdu(frame.to_pdu())
						response_pdu = self.transport.read_pdu(timeout=timeout)
					else:
						response_pdu = self.transport.send_read_pdu(data=frame.to_pdu())
					break
				except ChannelException:
					if attempt == retries:
						raise
					logger.info('Retrying command 0x%02X (%s/%s)', frame.service_identifier, attempt + 1, retries)
					if retry_callback is not None:
						retry_callback(attempt + 1, retries)
					if isinstance(channel, KLineChannel):
						# Let a late reply finish before clearing the input and sending again.
						time.sleep(max(0.060, channel.get_timing().p3_min / 1000))
						channel.reset_buffers()
			self._last_execution_time = time.time()

			response = self.handle_errors(
				Kwp2000Response(Kwp2000ResponseFrame(status=response_pdu[0], data=response_pdu[1:]))
			)

		return response

	@staticmethod
	def _resets_timing (command: Kwp2000Command) -> bool:
		'''
		Whether the ECU goes back to its default timing after this command
		'''
		sid = command.get_service_identifier()
		if sid == StartDiagnosticSession.service_identifier:
			return True
		return sid == AccessTimingParameters.service_identifier \
			and command.get_data()[:1] == bytes([TimingParameterIdentifier.SET_TIMING_PARAMETERS_TO_DEFAULT_VALUES.value])

	def _reset_channel_timing (self) -> None:
		'''
		Timing negotiated with AccessTimingParameters only lasts until the next
		StartDiagnosticSession: then the ECU is back on its defaults (the SIMK43 drops requests
		sent sooner than ~55 ms after its response again). Follow it, so a short P3_MIN
		set with set_timing() doesn't outlive the session it was negotiated in. Done before
		sending - waiting longer is always safe, so a timeout or a negative response errs
		on the safe side. Renegotiate and call set_timing() again to go fast in the new session
		'''
		channel = getattr(self.transport, 'channel', None)
		if isinstance(channel, KLineChannel) and channel.get_timing() != channel.default_timing:
			logger.debug('Session change, K-Line timing back to %s', channel.default_timing)
			channel.reset_timing()

	def handle_errors (self, response: Kwp2000Response) -> Kwp2000Response:
		if response.success():
			return response

		if response.frame.data[1] == Kwp2000NegativeStatusIdentifierEnum.REQUEST_CORRECTLY_RECEIVED_RESPONSE_PENDING.value:
			logger.info('ECU is busy, request received, response pending.')

			response_pdu = self.transport.read_pdu()
			self._last_execution_time = time.time()
			return self.handle_errors(Kwp2000Response(Kwp2000ResponseFrame(status=response_pdu[0], data=response_pdu[1:])))

		raise Kwp2000NegativeResponseException(Kwp2000NegativeStatus(identifier=response.frame.data[1]))

	def _keepalive (self) -> None:
		'''
		Send the keepalive command if keepalive_delay seconds elapsed since the last transmitted frame
		'''
		try:
			while not self._keepalive_event.is_set():
				# like a sleep, but closing doesn't have to wait it out
				if self._keepalive_event.wait(1):
					break
				if not self.transport.is_open(): 
					# this is solving a problem introduced by time.sleep 
					# being at the beginning of the loop instead of the end
					# time.sleep at the beginning is solving another problem
					# i dont remember what problem.
					break
				elapsed_time = time.time() - self._last_execution_time if self._last_execution_time else float('inf')
				if elapsed_time >= self.keepalive_delay:
					try:
						self.execute(self.keepalive_command)
					except (ChannelException, Kwp2000NegativeResponseException):
						break
		except KeyboardInterrupt:
			pass
	def _start_keepalive (self) -> None:
		'''
		Start the keep-alive thread
		'''
		if self.keepalive_command is None or (self._keepalive_thread is not None and self._keepalive_thread.is_alive()):
			return
		self._keepalive_event.clear()
		self._keepalive_thread = threading.Thread(target=self._keepalive)
		self._keepalive_thread.start()

	def _stop_keepalive (self) -> None:
		self._keepalive_event.set()
		if self._keepalive_thread is not None:
			self._keepalive_thread.join()
			self._keepalive_thread = None

	def close (self) -> None:
		self._stop_keepalive()
		super().close()
