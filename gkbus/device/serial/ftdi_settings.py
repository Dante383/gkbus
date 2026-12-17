'''Optional Windows FTDI driver settings, separate from serial communication.

Registry changes persist across connections and may require USB reconnection.
Reading these settings never opens an adapter. Elevation is requested only by
the application after user confirmation; normal communication does not require it.
'''

import logging
import os
import subprocess
import sys
from pathlib import Path

import serial.tools.list_ports

from ...exceptions import DeviceException

logger = logging.getLogger(__name__)


def get_latency_timer (port: str) -> int | None:
	'''Return the Windows FTDI driver's latency timer in milliseconds, if available'''
	try:
		import winreg
		with _latency_timer_key(port, winreg.KEY_READ) as key:
			value = winreg.QueryValueEx(key, 'LatencyTimer')[0]
			return value if isinstance(value, int) and 1 <= value <= 255 else None
	except (ImportError, OSError):
		return None

def set_latency_timer (port: str, milliseconds: int) -> bool:
	'''
	Save the Windows FTDI driver's latency timer. Requires registry write permission;
	Windows may require reconnecting the adapter before the driver applies the value

	:return: True if saved, False if invalid or unavailable; failures log a warning
	'''
	if not isinstance(milliseconds, int) or isinstance(milliseconds, bool) or not 1 <= milliseconds <= 255:
		logger.warning('FTDI latency timer must be between 1 and 255 milliseconds')
		return False
	try:
		import winreg
		with _latency_timer_key(port, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
			winreg.SetValueEx(key, 'LatencyTimer', 0, winreg.REG_DWORD, milliseconds)
	except (ImportError, OSError) as e:
		logger.warning('Could not change the FTDI latency timer: {}'.format(e))
		return False
	return True

def _latency_timer_key (port: str, access: int):
	import winreg
	for adapter in serial.tools.list_ports.comports():
		if adapter.device.casefold() != port.casefold() or adapter.vid != 0x0403 or not adapter.serial_number:
			continue
		path = ('SYSTEM\\CurrentControlSet\\Enum\\FTDIBUS\\'
			'VID_{:04X}+PID_{:04X}+{}\\0000\\Device Parameters').format(
				adapter.vid, adapter.pid, adapter.serial_number)
		key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, access)
		try:
			matches = winreg.QueryValueEx(key, 'PortName')[0].casefold() == port.casefold()
		except OSError:
			key.Close()
			raise
		if matches:
			return key
		key.Close()
	raise OSError('No FTDI driver settings found for {}'.format(port))


LATENCY_HELPER = '--set-ftdi-latency'


def run_latency_helper(arguments):
	"""Handle the private, settings-only entry point before starting the CLI or GUI."""
	if not arguments or arguments[0] != LATENCY_HELPER:
		return None
	if os.name != 'nt' or len(arguments) != 3:
		return 1
	from serial.tools import list_ports
	port, serial_number = arguments[1:]
	# Recheck the USB identity after elevation, in case the adapter was unplugged.
	if not any(p.device.casefold() == port.casefold() and p.vid == 0x0403
			and p.serial_number == serial_number for p in list_ports.comports()):
		return 1
	return 0 if set_latency_timer(port, 1) and get_latency_timer(port) == 1 else 1


def elevate_latency_timer(port):
	"""Request UAC for one registry update; never open the adapter or start diagnostics."""
	import ctypes
	from ctypes import wintypes
	from serial.tools import list_ports

	adapter = next((p for p in list_ports.comports()
		if p.device.casefold() == port.casefold() and p.vid == 0x0403 and p.serial_number), None)
	if adapter is None:
		raise DeviceException('The selected FTDI adapter is no longer connected')
	arguments = [LATENCY_HELPER, adapter.device, adapter.serial_number]
	root = str(Path(__file__).resolve().parents[3])
	if not getattr(sys, 'frozen', False):
		arguments = ['-m', __name__, *arguments]

	class ShellExecuteInfo(ctypes.Structure):
		_fields_ = [
			('cbSize', wintypes.DWORD), ('fMask', wintypes.ULONG), ('hwnd', wintypes.HWND),
			('lpVerb', wintypes.LPCWSTR), ('lpFile', wintypes.LPCWSTR),
			('lpParameters', wintypes.LPCWSTR), ('lpDirectory', wintypes.LPCWSTR),
			('nShow', ctypes.c_int), ('hInstApp', wintypes.HINSTANCE),
			('lpIDList', ctypes.c_void_p), ('lpClass', wintypes.LPCWSTR),
			('hkeyClass', wintypes.HKEY), ('dwHotKey', wintypes.DWORD),
			('hIcon', wintypes.HANDLE), ('hProcess', wintypes.HANDLE),
		]

	shell = ctypes.WinDLL('shell32', use_last_error=True)
	kernel = ctypes.WinDLL('kernel32', use_last_error=True)
	shell.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
	shell.ShellExecuteExW.restype = wintypes.BOOL
	kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
	kernel.WaitForSingleObject.restype = wintypes.DWORD
	kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
	kernel.GetExitCodeProcess.restype = wintypes.BOOL
	kernel.CloseHandle.argtypes = [wintypes.HANDLE]
	kernel.CloseHandle.restype = wintypes.BOOL
	info = ShellExecuteInfo()
	info.cbSize = ctypes.sizeof(info)
	info.fMask = 0x00000040 | 0x00000400  # Keep the process handle; suppress shell error dialogs.
	info.lpVerb, info.lpFile = 'runas', sys.executable
	info.lpParameters, info.lpDirectory = subprocess.list2cmdline(arguments), root
	info.nShow = 0  # No extra console window.
	if not shell.ShellExecuteExW(ctypes.byref(info)):
		error = ctypes.get_last_error()
		if error == 1223:  # ERROR_CANCELLED: the user declined the UAC prompt.
			raise DeviceException('Administrator permission was cancelled; the latency timer was not changed')
		raise DeviceException('Could not start the adapter settings helper: {}'.format(ctypes.WinError(error)))
	try:
		if kernel.WaitForSingleObject(info.hProcess, 60000) != 0:
			raise DeviceException('The adapter settings helper did not finish within 60 seconds')
		code = wintypes.DWORD()
		if not kernel.GetExitCodeProcess(info.hProcess, ctypes.byref(code)) or code.value != 0:
			raise DeviceException('The adapter settings helper could not save the latency timer')
	finally:
		kernel.CloseHandle(info.hProcess)


if __name__ == '__main__':
	sys.exit(run_latency_helper(sys.argv[1:]) or 0)
