"""Build the Windows launcher and install its desktop shortcut."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent.parent
NAME = '手办AI'


def build_launcher(icon):
    build = ROOT / '_build_temp' / 'launcher'
    dist = build / 'dist'
    build.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        sys.executable, '-m', 'PyInstaller', '--onefile', '--windowed', '--noconfirm',
        '--name', NAME, '--icon', str(icon), '--distpath', str(dist),
        '--workpath', str(build / 'work'), '--specpath', str(build),
        str(ROOT / 'launcher_exe.py'),
    ], cwd=ROOT, check=True)
    exe = ROOT / f'{NAME}.exe'
    shutil.copyfile(dist / exe.name, exe)
    return exe


def install_shortcut(exe, icon, desktop_dir):
    # Changing the icon filename tells Explorer to fetch the new artwork.
    icon_id = hashlib.sha256(icon.read_bytes()).hexdigest()[:12]
    icon_dir = ROOT / 'icons'
    icon_dir.mkdir(exist_ok=True)
    shortcut_icon = icon_dir / f'launcher-{icon_id}.ico'
    shutil.copyfile(icon, shortcut_icon)
    env = dict(os.environ, FIGURINE_SHORTCUT_NAME=f'{NAME}.lnk',
               FIGURINE_SHORTCUT_TARGET=str(exe), FIGURINE_SHORTCUT_ICON=str(shortcut_icon),
               FIGURINE_SHORTCUT_DESKTOP=str(desktop_dir) if desktop_dir else '')
    subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', r'''
        $ErrorActionPreference = 'Stop'
        $shell = New-Object -ComObject WScript.Shell
        $desktop = $env:FIGURINE_SHORTCUT_DESKTOP
        if (-not $desktop) { $desktop = $shell.SpecialFolders.Item('Desktop') }
        $path = Join-Path $desktop $env:FIGURINE_SHORTCUT_NAME
        $target = $env:FIGURINE_SHORTCUT_TARGET
        $shortcut = $shell.CreateShortcut($path)
        $shortcut.TargetPath = $target
        $shortcut.Arguments = ''
        $shortcut.WorkingDirectory = Split-Path -Parent $target
        $shortcut.IconLocation = $env:FIGURINE_SHORTCUT_ICON + ',0'
        $shortcut.Save()
    '''], env=env, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desktop-dir', type=Path, help='Override the current user’s desktop folder')
    args = parser.parse_args()
    if os.name != 'nt':
        parser.error('Run this installer on Windows.')
    if args.desktop_dir and not args.desktop_dir.is_dir():
        parser.error('The desktop directory must already exist.')

    icon = ROOT / '手办AI启动器.ico'
    exe = build_launcher(icon)
    install_shortcut(exe, icon, args.desktop_dir.resolve() if args.desktop_dir else None)
    print(f'Built {exe} and installed the desktop shortcut.')


if __name__ == '__main__':
    main()
