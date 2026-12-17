"""Build dist/WizTray.exe: a single windowed executable."""

import os

import PyInstaller.__main__

from wiztray.icons import write_ico

ROOT = os.path.dirname(os.path.abspath(__file__))
ICO = os.path.join(ROOT, "build", "wiztray.ico")

os.makedirs(os.path.dirname(ICO), exist_ok=True)
write_ico(ICO)

PyInstaller.__main__.run([
    os.path.join(ROOT, "run.py"),
    "--name", "WizTray",
    "--onefile",
    "--windowed",
    "--noconfirm",
    "--clean",
    "--icon", ICO,
    "--hidden-import", "pystray._win32",
    "--hidden-import", "pynput.keyboard._win32",
    "--hidden-import", "pynput.mouse._win32",
    "--distpath", os.path.join(ROOT, "dist"),
    "--workpath", os.path.join(ROOT, "build"),
    "--specpath", os.path.join(ROOT, "build"),
])
