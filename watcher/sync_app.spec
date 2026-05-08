# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec para o app de bandeja do Windows.
# Produz um executável sem janela de console (windowed=True).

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
    name='GDriveSync',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    windowed=True,
    uac_admin=False,
)
