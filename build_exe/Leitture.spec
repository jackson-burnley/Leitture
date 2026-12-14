# -*- mode: python ; coding: utf-8 -*-
# Receita do PyInstaller para gerar o Leitture.exe.
# Caminhos relativos à pasta do projeto, para funcionar em qualquer computador/pasta.
import os

ROOT = os.path.dirname(SPECPATH)   # SPECPATH = pasta deste arquivo (build_exe)
ICON = os.path.join(ROOT, 'icone', 'coruja.ico')

a = Analysis(
    [os.path.join(ROOT, 'leitor_pdf.py')],
    pathex=[ROOT],
    binaries=[],
    datas=[(ICON, 'icone')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'PIL', 'onnxruntime', 'networkx', 'tkinter', 'PySide6.QtWebEngineCore', 'PySide6.QtQuick', 'PySide6.QtQml'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Leitture',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[ICON],
)
