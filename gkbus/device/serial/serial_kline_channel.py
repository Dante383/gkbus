import logging
import os
import time

import serial

from ...channel import KLineChannel, KLineTiming
from ...exceptions import ChannelException, OpeningChannelException, TimeoutException
from ...utils import ms_to_ns, ns_to_ms
from ..obd_pin import ObdPin

logger = logging.getLogger(__name__)

#: how long fast init listens for the StartCommunication response
FAST_INIT_RESPONSE_TIMEOUT = 0.4
#: finish a fast-init burst after silence; allow the ECU's default 50 ms P2 delay
FAST_INIT_IDLE_TIMEOUT = 0.06
#: first byte most adapters leave in the buffer after a fast init that worked
FAST_INIT_EXPECTED_RESPONSES = (b'\x00', b'\x81', b'\xC1')
#: timing offsets fast init is retried with, in turn, while the response looks off
FAST_INIT_RETRY_OFFSETS_MS = (-2, 2)
#: time to wait for the echo on top of the time it takes to transmit the bytes
ECHO_TIMEOUT_MARGIN = 1.0
#: longest single wait on the port, longer reads are made of several. Changing the port's
#: timeout reconfigures the port - on USB adapters that's control transfers (2 ms a change with
#: an FTDI on Linux, at K-Line baudrates) in the middle of the traffic - so it's left alone
#: except when a read runs into its timeout
READ_SLICE = 0.1

class SerialKLineChannel(KLineChannel):
	'''
	K-Line through a serial port (KKL cables and the like), using pyserial.
	Any pyserial URL works as the port too, e.g. loop:// for testing.

	P3_MIN separates requests from the last received byte. P4_MIN optionally spaces request
	bytes; its default of zero sends them back to back. Responses are read by their length,
	so P1_MAX isn't used.
	'''
	# Optional adapter-specific ceiling used by host-side baud discovery.
	max_discovery_baudrate = None

	def __init__ (
		self,
		port: str,
		baudrate: int = 10400,
		pin: ObdPin = ObdPin.K_LINE,
		timing: KLineTiming | None = None,
	) -> None:
		'''
		:param port: serial port, for example /dev/ttyUSB0 or COM3
		:param pin: OBD pin the adapter's K-Line is wired to, just recorded
		:param timing: P3_MIN and optional P4_MIN pacing, see the class description
		'''
		super().__init__(baudrate, timing)
		self.port = port
		self.pin = ObdPin(pin)
		self._serial: serial.SerialBase | None = None
		self._low_latency = False
		self._paced_write_active = False
		self._original_write_timeout = None
		#: when the last bytes came in (time.perf_counter()), P3_MIN is counted from it
		self._last_rx = 0.0

	def open (self) -> None:
		self._open(reset_adapter=True)

	def open_bootstrap (self) -> None:
		'''Keep DTR/RTS inactive: a pulse can spoil the boot ROM's baud detection.'''
		self._open(reset_adapter=False)

	def _open (self, reset_adapter: bool) -> None:
		if self._serial is not None:
			return
		try:
			self._serial = self._open_serial(reset_adapter=reset_adapter)
		except serial.SerialException as e:
			raise OpeningChannelException(e) from e

		try:
			if reset_adapter:
				self._reset_adapter()
				self._set_kline_mode()
			else:
				self._set_bootstrap_mode()
			# Control-line changes can leave an echo or a late response queued.
			# Allow the adapter to settle before discarding the remaining input.
			self._serial.reset_input_buffer()
			self._serial.reset_output_buffer()
			time.sleep(0.1)
			self._serial.reset_input_buffer()
			self.set_timing(self.timing)
		except (serial.SerialException, OSError) as e:
			self.close()
			raise OpeningChannelException(e) from e
		self._low_latency = self._set_low_latency(True)

	def _open_serial (self, reset_adapter: bool = True) -> serial.SerialBase:
		port = serial.serial_for_url(self.port, self.baudrate, timeout=READ_SLICE, do_not_open=True)
		if not reset_adapter:
			port.dtr = False
			port.rts = False
		port.open()
		return port

	def is_open (self) -> bool:
		return self._serial is not None

	def close (self) -> None:
		if self._serial is None:
			return
		if self._low_latency:
			self._set_low_latency(False)
			self._low_latency = False
		port, self._serial = self._serial, None
		self._paced_write_active = False
		try:
			port.break_condition = False
			port.reset_input_buffer()
			port.reset_output_buffer()
		except (serial.SerialException, OSError) as e:
			logger.info('Couldn\'t flush socket buffer before closing: {}'.format(e))
		finally:
			port.close()

	def read (self, size: int, timeout: float) -> bytes:
		data = self._read(size, timeout)
		if len(data) < size:
			raise TimeoutException
		return data

	def write (self, data: bytes) -> int:
		'''
		Sent once P3_MIN has passed since the last byte came in. Returns once the echo is back,
		which also means the bytes are out
		'''
		port = self._port()
		if self.timing.p4_max is not None and self.timing.p4_min > 0:
			return self._write_paced(data)
		self._wait_p3()
		if self.timing.p4_min > 0 and len(data) > 1:
			bytes_written = 0
			echo = bytearray()
			for index, byte in enumerate(data):
				if index:
					time.sleep(self.timing.p4_min / 1000)
				part = bytes([byte])
				written = port.write(part)
				received = self._read(written, self._echo_timeout(written))
				if written != 1 or received != part:
					raise ChannelException('K-Line byte echo missing or different than sent payload')
				# Wait for the echo before starting P4: USB writes can otherwise
				# queue together despite sleeps between calls to port.write().
				bytes_written += written
				echo.extend(received)
		else:
			bytes_written = port.write(data)
			echo = self._read(bytes_written, self._echo_timeout(bytes_written))
		if (echo != data):
			logger.error('K-Line echo different than sent payload! \nPayload: {}\nEcho: {}'.format(
				' '.join([hex(x) for x in list(data)]),
				' '.join([hex(x) for x in list(echo)])
			))

		return bytes_written

	def check_baudrate_echo (self, baudrate: int, data: bytes) -> bool:
		'''Check a safe caller-supplied probe at a trial rate, then restore the channel.

		Use only on an idle diagnostic bus, before changing the ECU's baudrate.
		This checks the cable's local echo, not an ECU response.
		'''
		if not data:
			raise ValueError('A baudrate echo check requires probe data')
		previous = self.baudrate
		self._wait_p3()
		try:
			self.set_baudrate(baudrate)
			self.reset_buffers()
			written = self._port().write(data)
			return written == len(data) and self._read(written, self._echo_timeout(written)) == data
		finally:
			self.set_baudrate(previous)
			# Let any partial character at the ECU's unchanged rate expire before
			# a real diagnostic request; discard the probe's remaining echo too.
			time.sleep(max(0.060, self.timing.p3_min / 1000))
			self.reset_buffers()

	def _write_paced (self, data: bytes) -> int:
		'''Finish only complete frames; abandon an expired prefix before its checksum is sent.'''
		port = self._port()
		for attempt in range(4):
			self._wait_p3()
			last = time.perf_counter()
			for index, byte in enumerate(data):
				if index:
					deadline = time.perf_counter() + self.timing.p4_min / 1000
					while time.perf_counter() < deadline:
						pass
					if time.perf_counter() - last > self.timing.p4_max / 1000:
						logger.info('Abandoning an incomplete request after an excessive byte gap')
						time.sleep(max(0.060, self.timing.p3_min / 1000))
						self.reset_buffers()
						break
				if self.timing.p4_prefix is not None and index >= self.timing.p4_prefix:
					# Header echoes and P4 confirm the paced prefix before the burst.
					for offset in range(index, len(data), self.timing.p4_burst_size):
						if time.perf_counter() - last > self.timing.p4_max / 1000:
							# No checksum was sent: let the receiver discard this prefix.
							logger.info('Abandoning an incomplete burst after an excessive byte gap')
							time.sleep(max(0.100, self.timing.p3_min / 1000))
							self.reset_buffers()
							break
						remaining = data[offset:offset + self.timing.p4_burst_size]
						last = time.perf_counter() + len(remaining) * 10 / self.baudrate
						if port.write(remaining) != len(remaining) or self._read(len(remaining), self._echo_timeout(len(remaining))) != remaining:
							raise ChannelException('K-Line burst echo missing or different than sent payload')
					else:
						return len(data)
					break
				part = bytes([byte])
				last = time.perf_counter()
				if port.write(part) != 1 or self._read(1, self._echo_timeout(1)) != part:
					raise ChannelException('K-Line byte echo missing or different than sent payload')
			else:
				return len(data)
		raise ChannelException('Repeated excessive gaps prevented request transmission')

	def set_timing (self, timing: KLineTiming) -> None:
		super().set_timing(timing)
		if os.name == 'nt' and self._serial is not None:
			# The echo confirms transmission. Waiting separately for WriteFile completion
			# can stall the next byte past the ECU's receive deadline on Windows.
			if timing.p4_max is not None and not self._paced_write_active:
				self._original_write_timeout = self._serial.write_timeout
				self._serial.write_timeout = 0
				self._paced_write_active = True
			elif timing.p4_max is None and self._paced_write_active:
				self._serial.write_timeout = self._original_write_timeout
				self._paced_write_active = False

	def set_baudrate (self, baudrate: int) -> None:
		self.baudrate = baudrate
		if self._serial is not None:
			self._serial.baudrate = baudrate
			self._serial.flush()

	def reset_buffers (self) -> None:
		port = self._port()
		port.reset_input_buffer()
		port.reset_output_buffer()

	def fast_init (self, payload: bytes) -> bytes:
		'''
		Bit-banged fast init. If the response looks off, it's retried 2ms longer, then 2ms
		shorter - the timing of cheap adapters isn't exact
		'''
		response = self._fast_init(payload, timing_offset_ms=0)
		# @todo: find out if there is some way to self-test and automatically measure
		# the timing offset we should apply
		for offset in FAST_INIT_RETRY_OFFSETS_MS:
			if response[0:1] in FAST_INIT_EXPECTED_RESPONSES:
				break
			response = self._fast_init(payload, timing_offset_ms=offset)
		return response

	def _fast_init (self, payload: bytes, timing_offset_ms: int = 0) -> bytes:
		'''
		Perform FastInit by bringing the bus down for 25ms and then up for 25ms,
		followed by a payload

		:return: input buffer contents (up to 40 bytes)
		'''
		port = self._port()
		fastinit_time = ms_to_ns(25-timing_offset_ms)

		# FastInit low
		port.break_condition = True
		start_time = time.perf_counter_ns()

		# this is commented for now, as it doesn't seem to provide anything
		# other than messing with the timing. if it indeed doesn't solve
		# any issue, it'll be removed completely
		#port.flush()  # Ensure the break is sent immediately

		while (time.perf_counter_ns() - start_time) < fastinit_time:
			pass  # Busy-wait until 25 ms has passed
		elapsed_time_low = time.perf_counter_ns() - start_time

		# FastInit high
		port.break_condition = False
		start_time = time.perf_counter_ns()

		# this is commented for now, as it doesn't seem to provide anything
		# other than messing with the timing. if it indeed doesn't solve
		# any issue, it'll be removed completely
		#port.flush()  # Ensure the break is sent immediately

		while (time.perf_counter_ns() - start_time) < fastinit_time:
			pass  # Busy-wait until 25 ms has passed
		elapsed_time_high = time.perf_counter_ns() - start_time

		port.write(bytes(payload))

		'''
		Sure-fire way to clear out the incoming buffer.
		socket.reset_input_buffer() didn't provide reliable results, probably due to timing.
		Why are we clearing out the incoming buffer?
		On genuine FTDI chips and some of the knockoffs, there'd be 0x00 in the buffer,
		then the request echo, and StartCommunication response afterwards.
		...
		On some chips, there'd be no 0x00. On some chips, there'd be no echo.
		On some chips, the response would be completely malformed,
		on some chips it'd be missing first 1-4 bytes, which would offset
		the buffer and trigger "echo different than sent payload" errors.
		--
		After giving it some thought, we realized we don't care about the StartCommunication
		response. We don't have to know if fastinit was successful, the upcoming
		StartDiagnosticSession request will tell us that.

		Is this the perfect solution? Probably not, but we're dealing with non-perfect
		hardware, and we want to support all of it.
		'''
		response = self._read(40, FAST_INIT_RESPONSE_TIMEOUT, idle_timeout=FAST_INIT_IDLE_TIMEOUT)

		logger.debug('K-Line FastInit: response: {!r}, time low: {}, time high: {}'.format(
			response, ns_to_ms(elapsed_time_low), ns_to_ms(elapsed_time_high)
		))
		return response

	def _reset_adapter (self) -> None:
		'''
		Flip the Data Terminal Ready state.
		This is required on some of the knock-off adapters, which will otherwise fail
		to perform Fast Init
		'''
		port = self._port()
		port.dtr = True
		time.sleep(0.1)
		port.dtr = False
		time.sleep(0.1)

	def _set_bootstrap_mode (self) -> None:
		'''Plain serial adapters need only their inactive K-Line control states.'''
		self._set_kline_mode()

	def _set_kline_mode (self) -> None:
		'''
		Set the adapter to KLine (KKL) mode by flipping DTR and RTS to 0.
		This is required on some of the knock-off adapters, which will otherwise fail
		to perform Fast Init
		'''
		port = self._port()
		port.dtr = False
		port.rts = False
		if os.name == 'nt' and isinstance(port, serial.Serial):
			# EscapeCommFunction changes the pins, but leaves the DCB's enabled
			# control modes behind. Windows reuses those modes on the next open.
			import ctypes
			from serial import win32
			state = win32.DCB()
			if not win32.GetCommState(port._port_handle, ctypes.byref(state)):
				raise serial.SerialException('Could not read serial control-line settings')
			if state.fDtrControl != win32.DTR_CONTROL_DISABLE or state.fRtsControl != win32.RTS_CONTROL_DISABLE:
				state.fDtrControl = win32.DTR_CONTROL_DISABLE
				state.fRtsControl = win32.RTS_CONTROL_DISABLE
				if not win32.SetCommState(port._port_handle, ctypes.byref(state)):
					raise serial.SerialException('Could not retain inactive serial control lines')
		time.sleep(0.1)

	def _set_low_latency (self, enabled: bool) -> bool:
		'''
		USB serial chips hold on to received bytes for a while before handing them over - the
		FTDI latency timer, 16 ms by default. Low latency mode (Linux only, no root needed)
		brings it down to 1 ms, so responses are in and the next request can go out sooner.
		Windows keeps the driver's setting (Device Manager, port settings, advanced)

		:return: whether the mode was changed
		'''
		set_mode = getattr(self._port(), 'set_low_latency_mode', None)
		if set_mode is None:
			return False
		try:
			set_mode(enabled)
		except (ValueError, NotImplementedError, serial.SerialException, OSError) as e:
			logger.debug('Couldn\'t set low latency mode on {}: {}'.format(self.port, e))
			return False
		return True

	def _wait_p3 (self) -> None:
		'''
		Sleep until P3_MIN has passed since the last byte came in
		'''
		wait = self._last_rx + self.timing.p3_min / 1000 - time.perf_counter()
		if wait > 0:
			time.sleep(wait)

	def _read (self, size: int, timeout: float, idle_timeout: float | None = None) -> bytes:
		'''
		Up to `size` bytes. Optional idle timeout ends a burst after bytes stop arriving;
		ordinary reads retain their full deadline and existing packet-sized reads.
		'''
		port = self._port()
		if size <= 0:
			return b''
		deadline = time.perf_counter() + timeout
		data = bytearray()
		# pyserial reapplies the entire Windows DCB when timeout changes. Some
		# FTDI drivers can block in SetCommState during fast init. Keep the native
		# port's standing timeout and poll queued bytes for shorter/idle waits.
		native_windows = os.name == 'nt' and isinstance(port, serial.Serial)
		while True:
			remaining = max(deadline - time.perf_counter(), 0)
			if native_windows and idle_timeout is not None and data:
				remaining = min(remaining, max(self._last_rx + idle_timeout - time.perf_counter(), 0))
			if native_windows and (idle_timeout is not None or remaining < port.timeout):
				waiting = min(port.in_waiting, size - len(data))
				if not waiting:
					if remaining <= 0:
						return bytes(data)
					time.sleep(min(0.001, remaining))
					continue
				chunk = port.read(waiting)
			else:
				wait = min(remaining, READ_SLICE)
				if idle_timeout is not None and data:
					wait = min(wait, idle_timeout)
				if not native_windows and port.timeout != wait:
					port.timeout = wait
				chunk = port.read(1 if idle_timeout is not None else size - len(data))
			if chunk:
				data += chunk
				self._last_rx = time.perf_counter()
			if idle_timeout is not None and data and not chunk:
				return bytes(data)
			if len(data) >= size or (not native_windows and remaining <= READ_SLICE and (idle_timeout is None or not chunk)):
				return bytes(data)

	def _echo_timeout (self, size: int) -> float:
		return self._transmission_time(size) + ECHO_TIMEOUT_MARGIN

	def _transmission_time (self, size: int) -> float:
		'''
		Seconds it takes to send `size` bytes, 10 bits each
		'''
		return size * 10 / self.baudrate

	def _port (self) -> serial.SerialBase:
		if self._serial is None:
			raise ChannelException('K-Line channel {} is not open'.format(self.port))
		return self._serial
