'''
The CSS Electronics CANsub python-can plugin. python-can finds it through its entry point
metadata, and it reads the device's root certificate from its package
'''
from PyInstaller.utils.hooks import collect_data_files, copy_metadata

hiddenimports = ['python_can_cansub.cansub']
datas = copy_metadata('python-can-cansub') + collect_data_files('python_can_cansub')
