# -*- mode: python ; coding: utf-8 -*-
# PyInstaller debug spec para diagnosticar crash de startup no Windows.
# Produz executavel COM console para mostrar traceback em tempo real.

block_cipher = None

a = Analysis(
    ['sync_app.py'],
    pathex=['Z:\\src'],
    binaries=[],
    datas=[],
    hiddenimports=[
        'pystray._win32',
        'PIL._imaging',
        'PIL.ImageDraw',
        'tkinter',
        'tkinter.ttk',
        'tkinter.filedialog',
        'tkinter.messagebox',
        'tkinter.simpledialog',
        'watchdog.observers',
        'watchdog.observers.winapi',
        'watchdog.events',
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='GDriveSyncDebug',
    debug=True,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    windowed=False,
    uac_admin=False,
)
