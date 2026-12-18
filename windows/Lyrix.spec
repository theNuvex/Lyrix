# -*- mode: python ; coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-only
# pyinstaller --noconfirm --clean Lyrix.spec    ->    dist/Lyrix.exe   (build.bat does exactly this)
import os
import re

from PyInstaller.utils.hooks import collect_all, collect_submodules

here = SPECPATH
core = os.path.abspath(os.path.join(here, "..", "core"))      # server, translator, media_push and the page are shared with the Android app

version = re.search(r'__version__\s*=\s*"([^"]+)"', open(os.path.join(core, "version.py"), encoding="utf-8").read()).group(1)
nums = ", ".join(str(int(n)) for n in (version.split(".") + ["0", "0", "0"])[:4])

# file properties of the exe (right click > Properties > Details)
os.makedirs(os.path.join(here, "build"), exist_ok=True)
version_file = os.path.join(here, "build", "version_info.txt")
with open(version_file, "w", encoding="utf-8") as f:
    f.write(f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(filevers=({nums}), prodvers=({nums}), mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable(u'040904B0', [
      StringStruct(u'CompanyName', u'theNuvex'),
      StringStruct(u'FileDescription', u'Lyrix'),
      StringStruct(u'FileVersion', u'{version}'),
      StringStruct(u'InternalName', u'Lyrix'),
      StringStruct(u'OriginalFilename', u'Lyrix.exe'),
      StringStruct(u'ProductName', u'Lyrix'),
      StringStruct(u'ProductVersion', u'{version}')])]),
    VarFileInfo([VarStruct(u'Translation', [1033, 1200])])
  ]
)
""")

datas = [(os.path.join(core, "static"), "static")]           # the page and the fonts
binaries = []
hiddenimports = ["translator", "media_push", "version", "anyio._backends._asyncio"]
for pkg in ("uvicorn", "websockets", "yt_dlp"):              # imported by name at run time, PyInstaller can't see them
    hiddenimports += collect_submodules(pkg)
try:                                                         # winsdk reads the playing song
    d, b, h = collect_all("winsdk")
    datas += d
    binaries += b
    hiddenimports += h
except Exception:
    pass

a = Analysis([os.path.join(core, "server.py")], pathex=[core], binaries=binaries, datas=datas, hiddenimports=hiddenimports,
             excludes=["tkinter", "pytest", "IPython", "matplotlib", "numpy"], noarchive=False)
pyz = PYZ(a.pure)
# one file: the page and fonts are packed inside and unpacked to a temp folder while it runs
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="Lyrix", console=True, upx=False,
          icon=os.path.join(here, "icon.ico"), version=version_file)
