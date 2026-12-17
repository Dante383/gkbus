'''Present Windows USB identities from Plug-and-Play, without opening device handles.'''

import ctypes
import re
import uuid
from ctypes import wintypes


def windows_parent_product(instance_id: str) -> str | None:
	'''Read the parent's cached bus-reported product name, without opening USB.'''
	class PropertyKey(ctypes.Structure):
		_fields_ = [('guid', ctypes.c_byte * 16), ('pid', wintypes.DWORD)]

	manager = ctypes.WinDLL('cfgmgr32')
	locate = manager.CM_Locate_DevNodeW
	locate.argtypes = [ctypes.POINTER(wintypes.ULONG), wintypes.LPCWSTR, wintypes.ULONG]
	locate.restype = wintypes.ULONG
	parent = manager.CM_Get_Parent
	parent.argtypes = [ctypes.POINTER(wintypes.ULONG), wintypes.ULONG, wintypes.ULONG]
	parent.restype = wintypes.ULONG
	get_property = manager.CM_Get_DevNode_PropertyW
	get_property.argtypes = [wintypes.ULONG, ctypes.POINTER(PropertyKey),
		ctypes.POINTER(wintypes.ULONG), ctypes.c_void_p,
		ctypes.POINTER(wintypes.ULONG), wintypes.ULONG]
	get_property.restype = wintypes.ULONG
	device, usb_parent = wintypes.ULONG(), wintypes.ULONG()
	if locate(ctypes.byref(device), instance_id, 0) or parent(ctypes.byref(usb_parent), device.value, 0):
		return None
	# DEVPKEY_Device_BusReportedDeviceDesc, from Windows' cached PnP properties.
	key = PropertyKey((ctypes.c_byte * 16).from_buffer_copy(
		uuid.UUID('540b947e-8b40-45bc-a8a2-6a0b894cbda2').bytes_le), 4)
	kind, size = wintypes.ULONG(), wintypes.ULONG()
	status = get_property(usb_parent.value, ctypes.byref(key), ctypes.byref(kind),
		None, ctypes.byref(size), 0)
	if status not in (0, 0x1A) or kind.value != 0x12 or not 0 < size.value <= 4096:
		return None
	buffer = ctypes.create_unicode_buffer(size.value // ctypes.sizeof(ctypes.c_wchar) + 1)
	if get_property(usb_parent.value, ctypes.byref(key), ctypes.byref(kind),
		buffer, ctypes.byref(size), 0):
		return None
	return buffer.value.strip() or None


def windows_usb_interface_paths(interface_guid: str) -> list[str]:
	'''Return present interface paths in SetupAPI index order, without opening them.'''
	class InterfaceData(ctypes.Structure):
		_fields_ = [('size', wintypes.DWORD), ('guid', ctypes.c_byte * 16),
			('flags', wintypes.DWORD), ('reserved', ctypes.c_void_p)]

	api = ctypes.WinDLL('setupapi', use_last_error=True)
	get = api.SetupDiGetClassDevsW
	get.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
	get.restype = wintypes.HANDLE
	enumerate_interface = api.SetupDiEnumDeviceInterfaces
	enumerate_interface.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
		wintypes.DWORD, ctypes.POINTER(InterfaceData)]
	enumerate_interface.restype = wintypes.BOOL
	detail = api.SetupDiGetDeviceInterfaceDetailW
	detail.argtypes = [wintypes.HANDLE, ctypes.POINTER(InterfaceData), ctypes.c_void_p,
		wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
	detail.restype = wintypes.BOOL
	destroy = api.SetupDiDestroyDeviceInfoList
	destroy.argtypes = [wintypes.HANDLE]
	destroy.restype = wintypes.BOOL
	guid = ctypes.create_string_buffer(uuid.UUID(interface_guid).bytes_le)
	handle = get(guid, None, None, 0x12)  # DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
	if handle == ctypes.c_void_p(-1).value:
		raise ctypes.WinError(ctypes.get_last_error())
	paths = []
	try:
		while True:
			entry = InterfaceData()
			entry.size = ctypes.sizeof(entry)
			if not enumerate_interface(handle, None, guid, len(paths), ctypes.byref(entry)):
				if ctypes.get_last_error() == 259:  # ERROR_NO_MORE_ITEMS
					return paths
				raise ctypes.WinError(ctypes.get_last_error())
			size = wintypes.DWORD()
			detail(handle, ctypes.byref(entry), None, 0, ctypes.byref(size), None)
			if size.value < 6:
				raise ctypes.WinError(ctypes.get_last_error())
			buffer = ctypes.create_string_buffer(size.value)
			ctypes.c_uint32.from_buffer(buffer).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
			if not detail(handle, ctypes.byref(entry), buffer, len(buffer), ctypes.byref(size), None):
				raise ctypes.WinError(ctypes.get_last_error())
			paths.append(ctypes.wstring_at(ctypes.addressof(buffer) + 4))
	finally:
		destroy(handle)


def windows_usb_devices() -> list[tuple[int, int, str]]:
	'''Return (VID, PID, instance suffix) from cached, present USB devnodes.'''
	manager = ctypes.WinDLL('cfgmgr32')
	size = manager.CM_Get_Device_ID_List_SizeW
	size.argtypes = [ctypes.POINTER(wintypes.ULONG), wintypes.LPCWSTR, wintypes.ULONG]
	size.restype = wintypes.ULONG
	get_ids = manager.CM_Get_Device_ID_ListW
	get_ids.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.ULONG, wintypes.ULONG]
	get_ids.restype = wintypes.ULONG
	# CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
	flags = 0x00000001 | 0x00000100
	for _ in range(3):
		length = wintypes.ULONG()
		status = size(ctypes.byref(length), 'USB', flags)
		if status:
			raise OSError('CM_Get_Device_ID_List_SizeW failed: 0x{:X}'.format(status))
		buffer = ctypes.create_unicode_buffer(max(1, length.value))
		status = get_ids('USB', buffer, len(buffer), flags)
		if status == 0:
			return [(int(vid, 16), int(pid, 16), number) for vid, pid, number in re.findall(
				r'USB\\VID_([0-9A-F]{4})&PID_([0-9A-F]{4})[^\\\x00]*\\([^\x00]+)', buffer[:], re.IGNORECASE)]
		if status != 0x1A:  # CR_BUFFER_SMALL: device list changed; query its size again.
			break
	raise OSError('CM_Get_Device_ID_ListW failed: 0x{:X}'.format(status))
