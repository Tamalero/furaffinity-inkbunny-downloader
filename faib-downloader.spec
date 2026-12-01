# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for FA & Inkbunny Downloader (Type-2 AppImage build)

from PyInstaller.utils.hooks import collect_data_files

# Camoufox and its fingerprinting deps read data files that sit next to their
# modules at runtime (warnings.yml, fonts.json, webgl_data.db, fingerprint
# network zips, language registry…). PyInstaller only collects .py files unless
# told otherwise, so without these the FurAffinity login dies with
# FileNotFoundError the first time it has to open the browser.
CAMOUFOX_DATA_PACKAGES = (
    'camoufox',
    'browserforge',
    'apify_fingerprint_datapoints',
    'language_tags',
)
datas = [d for pkg in CAMOUFOX_DATA_PACKAGES for d in collect_data_files(pkg)]

a = Analysis(
    ['gui.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    hiddenimports=[
        'PyQt6.QtCore',
        'PyQt6.QtGui',
        'PyQt6.QtWidgets',
        'PyQt6.sip',
        'cryptography.fernet',
        'cryptography.hazmat.primitives.ciphers',
        'cryptography.hazmat.primitives.ciphers.algorithms',
        'cryptography.hazmat.primitives.ciphers.modes',
        'cryptography.hazmat.backends',
        'cryptography.hazmat.backends.openssl',
        'bs4',
        'lxml',
        'lxml.etree',
        'lxml._elementpath',
        'lxml.html',
        'playwright',
        'playwright.sync_api',
        'playwright._impl._sync_context_manager',
        'camoufox',
        'camoufox.sync_api',
        'camoufox.pkgman',
        'camoufox.addons',
        'camoufox.fingerprints',
        'camoufox.locale',
        'camoufox.webgl',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # numpy must NOT be excluded: camoufox.utils imports it at module load.
    excludes=['tkinter', 'matplotlib', 'scipy', 'pandas'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='faib-downloader',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    windowed=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='faib-downloader',
)
