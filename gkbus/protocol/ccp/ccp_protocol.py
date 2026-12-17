import logging
from dataclasses import dataclass

from ...transport import TransportABC
from ..protocol_abc import ProtocolABC, ProtocolException
from .ccp_command import CcpCommand
from .ccp_response import CcpResponse, CcpResponseFrame, CcpReturnCode

logger = logging.getLogger(__name__)

class CcpException(ProtocolException):
	pass

class CcpNegativeResponseException(CcpException):
	def __init__ (self, return_code: CcpReturnCode) -> None:
		self.return_code = return_code

	def __str__ (self) -> str:
		return '{}: {} - {}'.format(self.return_code.category, hex(self.return_code.value), self.return_code.name)
	
	def __repr__ (self) -> str:
		return self.__str__()

@dataclass
class CcpRequestFrame:
	'''
	Also known as Command Receive Object - CRO. 
	Perhaps this should be renamed

	Structure: 
	1 byte - command code 
	1 byte - counter of transmitted frames
	6 bytes - command data
	'''
	command_code: int
	counter: int
	data: bytes

	def to_pdu (self) -> bytes:
		data = self.data + bytes([0x00]*(6-len(self.data))) # padding
		return bytes([self.command_code, self.counter]) + data

class CcpProtocol (ProtocolABC):
	'''
	CAN Calibration Protocol
	'''
	def __init__ (self, transport: TransportABC, byte_order: str = 'little'):
		'''
		CCP protocol doesn't specify byte order for parameters - it depends on the receiving ECU

		:param byte_order: 'little' or 'big'
		'''
		self.transport = transport
		self.byte_order = byte_order
		self.command_counter = 0
		if byte_order != 'little':
			raise NotImplementedError('Byte order switching isn\'t implemented yet. You can resort to manually setting data attribute on commands')

	def execute (self, command: CcpCommand) -> CcpResponse:
		'''Execute once and validate the response framing and command counter.'''
		frame = CcpRequestFrame(command.get_code(), self.command_counter, command.get_data())
		# A timed-out command may still have executed; never reuse its counter.
		self.command_counter = (self.command_counter + 1) & 0xFF
		response_pdu = bytes(self.transport.send_read_pdu(data=frame.to_pdu()))
		# Some resident loaders omit unused trailing bytes from their CAN reply.
		# Require the complete CRM header, without inventing missing payload data.
		if not 3 <= len(response_pdu) <= 8 or response_pdu[0] != 0xFF:
			raise CcpException('Invalid CCP command response')
		if response_pdu[2] != frame.counter:
			raise CcpException('CCP response counter does not match the request')

		# ------------------------------------------------------
		# FIX: tolerate non-standard return codes (e.g. 0xFF ECU)
		# ------------------------------------------------------
		raw_rc = response_pdu[1]

		try:
			rc = CcpReturnCode(raw_rc)
		except ValueError:

			class _RawReturnCode:
				def __init__(self, value):
					self.code = value
					self.value = value
					self.name = f"UNKNOWN_0x{value:02X}"
					self.category = "UNKNOWN"
					# Treat 0xFF (your ECU's "OK") as success
					self.success = (value == 0xFF or value == 0x00)

				def __repr__(self):
					return f"CcpReturnCode(code=0x{self.code:02X}, name={self.name})"

			rc = _RawReturnCode(raw_rc)

		response = CcpResponse(
			rc,
			CcpResponseFrame(
				packet_id=response_pdu[0],
				status=response_pdu[1],
				counter=response_pdu[2],
				data=response_pdu[3:8]
			)
		)

		response = self.handle_errors(response)

		return response

	def handle_errors(self, response: CcpResponse) -> CcpResponse:
		try:
			rc = response.return_code

			if rc.success:
				return response

			if rc == CcpReturnCode.CODE_UPDATE_REQUEST:
				return response
		except:
			pass

		raise CcpNegativeResponseException(response.return_code)
