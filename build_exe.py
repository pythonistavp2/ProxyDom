#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сборка ProxyDom в один exe для GitHub Releases.
Запуск:  python build_exe.py                 (версия берётся из файла VERSION)
         python build_exe.py --version 1.1.0 (версия вручную)

Что делает:
  1) доставляет недостающие pip-пакеты (pyinstaller, pillow, pystray, httpx[http2], psutil, ...),
  2) готовит движок tg-ws-proxy (рядом, в кэше build_exe/dl или качает с GitHub),
  3) собирает ProxyDom.exe через PyInstaller (один файл, без консоли, с иконкой и метаданными),
  4) кладёт в Releases/ exe + zip + SHA256SUMS.txt для GitHub Releases.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile

# Windows-раннеры GitHub Actions используют cp1252 — без этого русский текст
# в print() падал бы с UnicodeEncodeError.
try:
    if getattr(sys.stdout, "reconfigure", None):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if getattr(sys.stderr, "reconfigure", None):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ZIP_URL = "https://github.com/Flowseal/tg-ws-proxy/archive/refs/heads/main.zip"
NEED = {
    "pyinstaller": "PyInstaller",
    "pillow": "PIL",
    "pystray": "pystray",
    "httpx[http2]": "httpx",
    "h2": "h2",
    "certifi": "certifi",
    "cryptography": "cryptography",
    "psutil": "psutil",
}
STAGE = os.path.join(HERE, "build_exe", "stage")
ICON = os.path.join(HERE, "icon.ico")
VERSION_FILE = os.path.join(HERE, "VERSION")


def run(cmd) -> None:
    print("+ " + " ".join(str(c) for c in cmd), flush=True)
    subprocess.check_call(cmd)


def read_version() -> str:
    try:
        with open(VERSION_FILE, "r", encoding="utf-8") as f:
            v = f.read().strip()
        if v:
            return v
    except OSError:
        pass
    return "1.1.0"


def ensure_deps(skip: bool = False) -> None:
    if skip:
        return
    missing = [pkg for pkg, mod in NEED.items() if importlib.util.find_spec(mod) is None]
    if not missing:
        print("[*] все зависимости сборки уже установлены", flush=True)
        return
    print(f"[*] ставлю недостающие пакеты: {' '.join(missing)}", flush=True)
    run([sys.executable, "-m", "pip", "install", *missing])


def _is_engine_dir(c: str) -> bool:
    return os.path.isfile(os.path.join(c, "proxy", "tg_ws_proxy.py"))


def find_engine() -> str | None:
    here = HERE
    candidates = [
        here,
        os.path.join(here, "tg-ws-proxy"),
        os.path.join(here, "tg-ws-proxy-main"),
        os.path.join(here, "tg-ws-proxy-src"),
    ]
    dl = os.path.join(here, "build_exe", "dl")
    if os.path.isdir(dl):
        try:
            for name in sorted(os.listdir(dl)):
                candidates.append(os.path.join(dl, name))
        except OSError:
            pass
    parent = os.path.dirname(here)
    candidates.append(parent)
    for c in candidates:
        if _is_engine_dir(c):
            return c
    return None


def download_engine(tmpdir: str) -> str:
    os.makedirs(tmpdir, exist_ok=True)
    zippath = os.path.join(tmpdir, "tg-ws-proxy.zip")
    print("[*] качаю движок tg-ws-proxy с GitHub...", flush=True)
    urllib.request.urlretrieve(REPO_ZIP_URL, zippath)
    with zipfile.ZipFile(zippath, "r") as z:
        z.extractall(tmpdir)
    try:
        os.remove(zippath)
    except OSError:
        pass
    for name in os.listdir(tmpdir):
        c = os.path.join(tmpdir, name)
        if _is_engine_dir(c):
            return c
    raise RuntimeError("в архиве нет proxy/tg_ws_proxy.py")


def prepare_stage() -> str:
    root = find_engine()
    if root:
        print(f"[*] движок найден: {root}", flush=True)
    else:
        root = download_engine(os.path.join(HERE, "build_exe", "dl"))
    if os.path.isdir(STAGE):
        shutil.rmtree(STAGE)
    os.makedirs(STAGE)
    shutil.copytree(os.path.join(root, "proxy"), os.path.join(STAGE, "proxy"))
    utils_src = os.path.join(root, "utils")
    if os.path.isdir(utils_src):
        shutil.copytree(utils_src, os.path.join(STAGE, "utils"))
    print(f"[*] stage готов: {STAGE}", flush=True)
    return STAGE


def make_icon(path: str = ICON) -> None:
    if os.path.isfile(path):
        print(f"[*] иконка: {path}", flush=True)
        return
    from PIL import Image, ImageDraw
    s = 256
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    r = s / 2
    d.ellipse([r - s * 30 / 64, r - s * 30 / 64,
               r + s * 30 / 64, r + s * 30 / 64], fill=(25, 25, 25, 255))
    d.ellipse([r - s * 26 / 64, r - s * 26 / 64,
               r + s * 26 / 64, r + s * 26 / 64], fill=(46, 204, 113, 255))
    d.ellipse([r - s * 12 / 64, r - s * 12 / 64,
               r + s * 12 / 64, r + s * 12 / 64], fill=(59, 158, 255, 255))
    img.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                          (64, 64), (128, 128), (256, 256)])
    print(f"[*] иконка создана: {path}", flush=True)


def write_version_info(version: str) -> str:
    """Файл метаданных exe для Проводника Windows (Свойства -> Подробно)."""
    out = os.path.join(HERE, "build_exe", "version_info.txt")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    parts = [int(x) for x in (version.split(".") + ["0", "0", "0", "0"])[:4] if x.isdigit()]
    tuple4 = tuple(parts)
    text = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={tuple4},
    prodvers={tuple4},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('040904B0', [
        StringStruct('CompanyName', 'pythonistavp2'),
        StringStruct('FileDescription', 'ProxyDom - home proxies for PC and phone'),
        StringStruct('FileVersion', '{version}'),
        StringStruct('InternalName', 'ProxyDom'),
        StringStruct('LegalCopyright', 'MIT License'),
        StringStruct('OriginalFilename', 'ProxyDom.exe'),
        StringStruct('ProductName', 'ProxyDom'),
        StringStruct('ProductVersion', '{version}')
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    return out


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build(version: str, skip_deps: bool = False) -> None:
    for f in ("0-start-all-tray.py", "1-telegram-mtproxy.py", "2-dpi-proxy.py"):
        if not os.path.isfile(os.path.join(HERE, f)):
            print(f"[X] нет файла {f} рядом с build_exe.py", flush=True)
            sys.exit(1)
    ensure_deps(skip=skip_deps)
    stage = prepare_stage()
    make_icon()
    ver_info = write_version_info(version)

    sep = os.pathsep
    dist = os.path.join(HERE, "dist")
    work = os.path.join(HERE, "build_exe", "work")
    spec = os.path.join(HERE, "build_exe")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "ProxyDom",
        "--icon", ICON,
        "--version-file", ver_info,
        "--paths", stage,
        "--hidden-import", "proxy.tg_ws_proxy",
        "--collect-submodules", "proxy",
        "--collect-submodules", "utils",
        "--add-data", os.path.join(HERE, "1-telegram-mtproxy.py") + sep + "workers",
        "--add-data", os.path.join(HERE, "2-dpi-proxy.py") + sep + "workers",
        "--add-data", ICON + sep + ".",
        "--add-data", VERSION_FILE + sep + ".",
        "--collect-all", "httpx",
        "--collect-all", "httpcore",
        "--collect-all", "h2",
        "--collect-all", "hpack",
        "--collect-all", "hyperframe",
        "--collect-all", "certifi",
        "--collect-all", "cryptography",
        "--collect-all", "pystray",
        "--collect-all", "psutil",
        "--distpath", dist,
        "--workpath", work,
        "--specpath", spec,
        os.path.join(HERE, "0-start-all-tray.py"),
    ]
    run(cmd)

    exe = os.path.join(dist, "ProxyDom.exe")
    if not os.path.isfile(exe):
        print("[X] сборка не удалась, нет dist/ProxyDom.exe", flush=True)
        sys.exit(1)

    rel = os.path.join(HERE, "Releases")
    os.makedirs(rel, exist_ok=True)
    exe_name = f"ProxyDom-v{version}-win64.exe"
    zip_name = f"ProxyDom-v{version}-win64.zip"
    exe_out = os.path.join(rel, exe_name)
    zip_out = os.path.join(rel, zip_name)
    shutil.copyfile(exe, exe_out)
    with zipfile.ZipFile(zip_out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.write(exe, exe_name)
        for extra in ("README.md", "LICENSE", "VERSION"):
            p = os.path.join(HERE, extra)
            if os.path.isfile(p):
                z.write(p, extra)
    sums = f"{sha256(exe_out)}  {exe_name}\n{sha256(zip_out)}  {zip_name}\n"
    with open(os.path.join(rel, "SHA256SUMS.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write(sums)
    print("", flush=True)
    print("=" * 60, flush=True)
    print(f"  ГОТОВО: {exe_out}", flush=True)
    print(f"  ZIP:    {zip_out}", flush=True)
    print("  SHA256:", flush=True)
    for line in sums.strip().splitlines():
        print("   ", line, flush=True)
    print("  Заливай exe/zip/SHA256SUMS.txt в GitHub Releases.", flush=True)
    print("  Первый старт exe подольше (распаковка), SmartScreen может спросить —", flush=True)
    print("  это нормально для неподписанных сборок.", flush=True)
    print("=" * 60, flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Сборка ProxyDom.exe")
    ap.add_argument("--version", default=None,
                    help="версия для имени файла (по умолчанию — из файла VERSION)")
    ap.add_argument("--skip-deps", action="store_true",
                    help="не проверять/не ставить зависимости сборки")
    args = ap.parse_args()
    version = (args.version or read_version()).strip().lstrip("v") or read_version()
    build(version, skip_deps=args.skip_deps)


if __name__ == "__main__":
    main()
