import logging
from collections.abc import Iterable

from ..exceptions import DeviceException
from .device_abc import Bus, DeviceABC
from .j2534 import J2534Device
from .python_can import PythonCanDevice
from .serial import RossTechDevice, SerialKLineDevice, VagKCanDevice
from .obdlink import ObdLinkDevice
from .elm327 import Elm327Device
from .socketcan import SocketCanDevice

logger = logging.getLogger(__name__)

#: every known device type, in the order discover() lists them. J2534 goes last: a J2534
#: driver doesn't mean its adapter is plugged in, and on Windows that can't be told
DEVICE_TYPES: list[type[DeviceABC]] = [
	PythonCanDevice, SocketCanDevice, VagKCanDevice, RossTechDevice, ObdLinkDevice, Elm327Device, SerialKLineDevice, J2534Device,
]

def _identify_serial_device (device: DeviceABC) -> DeviceABC:
	'''Use explicit cached product names; generic USB bridge names are ambiguous.'''
	if type(device) is not SerialKLineDevice:
		return device
	products = {
		'obdlink sx': ObdLinkDevice,
		'elm327': Elm327Device,
		'vag k+can': VagKCanDevice,
		'vag k+can commander': VagKCanDevice,
	}
	adapter = products.get((device.product or '').strip().casefold())
	if adapter is None:
		return device
	return adapter(device.port, device.manufacturer, device.serial_number,
		hardware_id=device.hardware_id, product=device.product)


def discover (buses: Iterable[Bus] | None = None) -> list[DeviceABC]:
	'''
	Find connected devices of every known type that support any of the requested buses.
	Nothing is opened

	:param buses: buses you're interested in, e.g. {Bus.KLINE, Bus.CANBUS}.
		All buses if not provided
	:return: unopened device instances
	'''
	wanted = frozenset(Bus) if buses is None else frozenset(buses)
	devices: list[DeviceABC] = []

	for device_type in DEVICE_TYPES:
		# A serial product name can identify an adapter that also supports CAN.
		if not device_type.buses & wanted and device_type is not SerialKLineDevice:
			continue
		try:
			# a device can support fewer buses than its type, e.g. a CAN only J2534 adapter
			for device in device_type.discover():
				device = _identify_serial_device(device)
				if device.buses & wanted:
					devices.append(device)
		except Exception as e:
			logger.warning('Discovering {} devices failed: {}'.format(device_type.__name__, e))

	return devices

def find_device (port: str, buses: Iterable[Bus] | None = None) -> DeviceABC:
	'''
	Create a device from a port string, e.g. /dev/ttyUSB0, COM3, can0, pcan:PCAN_USBBUS1
	or j2534:openport.
	Nothing is scanned or opened

	:param buses: only consider device types supporting any of these buses
	:raises DeviceException: no device type recognises the port
	'''
	wanted = frozenset(Bus) if buses is None else frozenset(buses)
	# serial ports are asked last, since anything could be one
	for device_type in sorted(DEVICE_TYPES, key=lambda x: issubclass(x, SerialKLineDevice)):
		if not device_type.buses & wanted:
			continue
		device = device_type.from_port(port)
		if device is not None:
			return device
	raise DeviceException('No device found for port {}'.format(port))
