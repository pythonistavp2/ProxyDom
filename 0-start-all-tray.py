#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ============================================================================
# ProxyDom v1.1.0 — [0/3] START ВСЁ ВМЕСТЕ (трей + панель + сайт)
# Запуск из исходников:  python 0-start-all-tray.py
#   - открывается ОБЫЧНОЕ окно (видно что происходит), его можно ЗАКРЫТЬ
#     в любой момент БЕЗ ПОСЛЕДСТВИЙ — прокси живут в фоне под иконкой в трее;
#   - двойной клик по иконке в трее (или пункт меню) открывает ПАНЕЛЬ:
#     статус, подключение телефона, настройки и живые логи обоих прокси;
#   - локальный САЙТ для телефона: http://IP-ПК:8899 — статус, подключение
#     в Telegram одной кнопкой, перезапуск и настройки с телефона;
#   - упавшие воркеры автоматически перезапускаются (watchdog);
#   - python 0-start-all-tray.py --background  -> тихо, только трей
#   - --install-autostart / --remove-autostart -> автозапуск Windows
#   - --version -> показать версию
# Файлы рядом: 1-telegram-mtproxy.py  2-dpi-proxy.py  secret.txt  settings.json  logs/
# ============================================================================
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "ProxyDom"
VERSION_FALLBACK = "1.1.0"

if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))  # рядом с exe
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
TG_SCRIPT = os.path.join(HERE, "1-telegram-mtproxy.py")
DPI_SCRIPT = os.path.join(HERE, "2-dpi-proxy.py")
SECRET_FILE = os.path.join(HERE, "secret.txt")
SETTINGS_FILE = os.path.join(HERE, "settings.json")
LOCK_FILE = os.path.join(HERE, "supervisor.lock")
STATE_FILE = os.path.join(HERE, "state.json")
LOG_DIR = os.path.join(HERE, "logs")
TG_LOG = os.path.join(LOG_DIR, "tg-1443.log")
DPI_LOG = os.path.join(LOG_DIR, "dpi-8888.log")
STARTUP_BAT_NAME = "home-proxies-autostart.bat"
REPO_URL = "https://github.com/pythonistavp2/ProxyDom"
RELEASES_URL = REPO_URL + "/releases"


def _read_version() -> str:
    bases = []
    mp = getattr(sys, "_MEIPASS", None)
    if mp:
        bases.append(str(mp))
    bases.append(HERE)
    for base in bases:
        try:
            with open(os.path.join(base, "VERSION"), "r", encoding="utf-8") as f:
                v = f.read().strip()
            if v:
                return v
        except OSError:
            continue
    return VERSION_FALLBACK


APP_VERSION = _read_version()

DEFAULTS = {"tg_port": 1443, "dpi_port": 8888, "delay": 0.005, "web_port": 8899}
CUR = dict(DEFAULTS)  # текущие настройки (файл -> аргументы -> панель)

procs: dict = {"tg": None, "dpi": None}
_open_logs: dict = {}
WANT = {"tg": False, "dpi": False}          # каким воркерам положено работать
RESTARTS = {"tg": 0, "dpi": 0}              # сколько раз watchdog поднимал воркер
_fail_window = {"tg": [], "dpi": []}        # времена перезапусков для backoff
_proc_lock = threading.RLock()
_watchdog_stop = threading.Event()
TRAY_ICON = None

_panel_thread = None
_panel_raise = threading.Event()
_panel_close_req = threading.Event()

WATCHDOG_INTERVAL = 3.0
WATCHDOG_MAX_FAILS_PER_MIN = 5


def log(msg: str = "") -> None:
    try:  # под pythonw консоли нет — молча терпим
        print(msg, flush=True)
    except Exception:
        pass


# ---------- настройки ----------

def load_settings() -> None:
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        for k in DEFAULTS:
            if k in data:
                CUR[k] = data[k]
    except Exception:
        pass
    # приводим типы и значения к безопасным
    ok, _, vals = parse_settings(
        {"tg_port": CUR.get("tg_port", DEFAULTS["tg_port"]),
         "dpi_port": CUR.get("dpi_port", DEFAULTS["dpi_port"]),
         "web_port": CUR.get("web_port", DEFAULTS["web_port"]),
         "delay": CUR.get("delay", DEFAULTS["delay"])})
    if ok and vals:
        CUR.update(vals)
    else:
        CUR.update(DEFAULTS)


def save_settings() -> None:
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(CUR, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"[X] не смог сохранить settings.json: {e}")


# ---------- сеть/инфо ----------

def get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ip = ""
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = ""
    finally:
        try:
            s.close()
        except Exception:
            pass
    if not ip or ip.startswith("127."):
        try:
            cand = socket.gethostbyname(socket.gethostname())
            if cand and not cand.startswith("127."):
                ip = cand
        except Exception:
            pass
    return ip if ip and not ip.startswith("127.") else "127.0.0.1"


def port_in_use(port: int) -> bool:
    if not port:
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("0.0.0.0", int(port)))
        return False
    except OSError:
        return True
    finally:
        try:
            s.close()
        except Exception:
            pass


def read_secret() -> str:
    try:
        with open(SECRET_FILE, "r", encoding="utf-8") as f:
            s = f.read().strip().lower()
        if s.startswith("dd"):
            s = s[2:]
        return s
    except Exception:
        return ""


def phone_text() -> str:
    lan = get_lan_ip()
    s = read_secret()
    lines = [
        f"Телефон должен быть в ТОМ ЖЕ Wi-Fi, что и ПК ({lan}).",
        "",
        "Telegram: Настройки -> Данные и память -> Прокси -> MTProto:",
        f"  сервер {lan}  порт {CUR['tg_port']}",
    ]
    if s:
        lines.append(f"  secret dd{s}")
        lines.append(f"  ссылка tg://proxy?server={lan}&port={CUR['tg_port']}&secret=dd{s}")
    else:
        lines.append("  (secret появится в secret.txt после старта TG-прокси)")
    lines += [
        "",
        "Браузер/YouTube/Discord: Wi-Fi -> прокси вручную ->",
        f"  сервер {lan}  порт {CUR['dpi_port']}",
        "",
        "Сайт управления: " + (site_url() or "выключен (WEB-порт = 0)"),
    ]
    return "\n".join(lines)


def read_tail(path: str, max_lines: int = 400, max_bytes: int = 40000) -> str:
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, sz - max_bytes))
            data = f.read()
        lines = data.decode("utf-8", "replace").splitlines()
        if sz > max_bytes and lines:
            lines = lines[1:]
        out = "\n".join(lines[-max_lines:])
        return out if out.strip() else "(пока пусто)"
    except Exception:
        return "(пока пусто — логи появятся после старта)"


# ---------- процессы прокси (всегда в фоне, без окон) ----------

def is_alive(name: str) -> bool:
    with _proc_lock:
        p = procs.get(name)
    try:
        return bool(p and p.poll() is None)
    except Exception:
        return False


def _kill_pid_tree(pid: int) -> None:
    """Гасим процесс и всё его дерево. На Windows — taskkill /T."""
    if not pid or pid == os.getpid():
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            import signal
            try:
                os.killpg(pid, signal.SIGTERM)
            except Exception:
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    pass
    except Exception:
        pass


def stop_one(name: str) -> None:
    # Гасим всё дерево (TG-скрипт порождает внучатый процесс),
    # иначе порт останется занят.
    with _proc_lock:
        WANT[name] = False
        p = procs.get(name)
        procs[name] = None
        fh = _open_logs.pop(name, None)
    if fh is not None:
        try:
            fh.close()
        except Exception:
            pass
    if p is not None:
        try:
            if p.poll() is None:
                _kill_pid_tree(p.pid)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    _save_state()


def start_one(name: str, reason: str = "manual") -> bool:
    # Всегда БЕЗ окна: консоль тут только просмотрщик, закрытие безопасно.
    stop_one(name)
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        # В exe воркеры — это мы сами с флагом --run-worker
        cmd = [sys.executable, "--run-worker", name,
               "--tg-port", str(CUR["tg_port"]),
               "--dpi-port", str(CUR["dpi_port"]),
               "--delay", str(CUR["delay"]),
               "--web-port", str(CUR["web_port"])]
    elif name == "tg":
        cmd = [sys.executable, TG_SCRIPT, "--port", str(CUR["tg_port"])]
    else:
        cmd = [sys.executable, DPI_SCRIPT, "--port", str(CUR["dpi_port"]),
               "--delay", str(CUR["delay"])]
    log_fh = None
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        fname = "tg-1443.log" if name == "tg" else "dpi-8888.log"
        log_fh = open(os.path.join(LOG_DIR, fname), "a",
                      encoding="utf-8", buffering=1)
        note = "" if reason == "manual" else f" ({reason})"
        log_fh.write(f"\n===== старт {time.strftime('%Y-%m-%d %H:%M:%S')}{note} =====\n")
        log_fh.flush()
        with _proc_lock:
            _open_logs[name] = log_fh
    except Exception:
        log_fh = None
    flags = 0
    if os.name == "nt" and not frozen:
        # в windowed-exe консоли и так нет
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.Popen(
            cmd, cwd=HERE, creationflags=flags, start_new_session=True,
            stdout=log_fh, stderr=subprocess.STDOUT if log_fh else None,
            stdin=subprocess.DEVNULL)
        with _proc_lock:
            procs[name] = p
            WANT[name] = True
        _save_state()
        return True
    except Exception as e:
        log(f"[X] не смог запустить {name}: {e}")
        with _proc_lock:
            WANT[name] = False
            procs[name] = None
            fh = _open_logs.pop(name, None)
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        _save_state()
        return False


def start_all() -> None:
    start_one("tg")
    time.sleep(1)
    start_one("dpi")


def stop_all() -> None:
    stop_one("tg")
    stop_one("dpi")


def _worker_cmdline(pid: int) -> str:
    """Командная строка процесса — чтобы не убить чужой процесс с тем же PID."""
    if os.name != "nt":
        try:
            with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
                return f.read().decode("utf-8", "replace")
        except Exception:
            return ""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return (r.stdout or "").strip()
    except Exception:
        return ""


def _kill_stale_workers() -> None:
    """После аварийного завершения супервизора гасим его осиротевшие воркеры."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    workers = data.get("workers") if isinstance(data, dict) else None
    if not isinstance(workers, dict):
        return
    markers = ("--run-worker", "telegram-mtproxy", "dpi-proxy", "tg_ws_proxy", "proxydom")
    for name, pid in workers.items():
        try:
            pid = int(pid)
        except Exception:
            continue
        if pid <= 0 or pid == os.getpid() or not _pid_alive(pid):
            continue
        cmd = _worker_cmdline(pid).lower()
        if any(m in cmd for m in markers):
            log(f"[!] Останавливаю зависший {str(name).upper()}-прокси от прошлого запуска (PID {pid})")
            _kill_pid_tree(pid)


def watchdog_loop() -> None:
    """Следит, чтобы запущенные воркеры были живы, и поднимает упавшие."""
    while not _watchdog_stop.wait(WATCHDOG_INTERVAL):
        for name in ("tg", "dpi"):
            try:
                with _proc_lock:
                    wanted = WANT[name]
                    alive = bool(procs.get(name) and procs[name].poll() is None)
                if not wanted or alive:
                    continue
                now = time.time()
                fails = [t for t in _fail_window[name] if now - t < 60.0]
                _fail_window[name] = fails
                if len(fails) >= WATCHDOG_MAX_FAILS_PER_MIN:
                    # воркер падает сразу после старта — не устраиваем цикл,
                    # пробуем снова, когда окно в минуту очистится
                    continue
                fails.append(now)
                RESTARTS[name] += 1
                reason = f"автоперезапуск #{RESTARTS[name]}"
                log(f"[!] {name.upper()}-прокси не работает — перезапускаю ({reason})")
                start_one(name, reason=reason)
            except Exception as e:
                log(f"[!] watchdog ({name}): {e}")


# ---------- один супервизор ----------

def _pid_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        if os.name == "nt":
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if h:
                code = ctypes.c_ulong(0)
                ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
                ctypes.windll.kernel32.CloseHandle(h)
                if ok and code.value == 259:  # STILL_ACTIVE
                    return True
                # процесс мог не отдать код выхода — считаем живым по факту открытия
                return bool(ok) and code.value == 259
            return False
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def supervisor_running() -> bool:
    try:
        with open(LOCK_FILE, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        return _pid_alive(pid)
    except Exception:
        return False


def acquire_lock() -> bool:
    """Атомарно занимаем lock-файл. False — супервизор уже запущен."""
    if supervisor_running():
        return False
    try:
        if os.path.isfile(LOCK_FILE):
            os.remove(LOCK_FILE)  # lock от мёртвого процесса
    except OSError:
        pass
    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(fd, str(os.getpid()).encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        return False
    except Exception:
        try:
            with open(LOCK_FILE, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
            return True
        except Exception:
            return False


def remove_lock() -> None:
    try:
        if os.path.isfile(LOCK_FILE):
            with open(LOCK_FILE, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
            if pid == os.getpid():
                os.remove(LOCK_FILE)
    except Exception:
        pass


def _save_state() -> None:
    with _proc_lock:
        data = {"supervisor_pid": os.getpid(), "workers": {}}
        for k in ("tg", "dpi"):
            p = procs.get(k)
            try:
                alive = bool(p is not None and p.poll() is None)
            except Exception:
                alive = False
            data["workers"][k] = p.pid if alive else None
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def remove_state() -> None:
    for p in (STATE_FILE, STATE_FILE + ".tmp"):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass


def is_pythonw() -> bool:
    return sys.executable.lower().endswith("pythonw.exe")


def pythonw_exe() -> str:
    py = sys.executable
    if py.lower().endswith("python.exe"):
        cand = py[:-len("python.exe")] + "pythonw.exe"
        if os.path.isfile(cand):
            return cand
    return py


def resource_base() -> str:
    # В exe файлы-воркеры лежат в _MEIPASS/workers, иначе — рядом со скриптом
    mp = getattr(sys, "_MEIPASS", None)
    return str(mp) if mp else HERE


def self_path() -> str:
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable)
    return os.path.abspath(__file__)


def run_bundled_worker(which: str) -> None:
    # Режим воркера внутри exe: исполняет скрипт-воркер этим же интерпретатором.
    if sys.stdout is None:
        try:
            sys.stdout = open(os.devnull, "w")
        except Exception:
            pass
    if sys.stderr is None:
        sys.stderr = sys.stdout
    name = "1-telegram-mtproxy.py" if which == "tg" else "2-dpi-proxy.py"
    path = os.path.join(resource_base(), "workers", name)
    if not os.path.isfile(path):
        path = os.path.join(HERE, name)  # fallback для .py-режима
    if which == "tg":
        sys.argv = [path, "--port", str(CUR["tg_port"])]
    else:
        sys.argv = [path, "--port", str(CUR["dpi_port"]),
                    "--delay", str(CUR["delay"])]
    import runpy
    runpy.run_path(path, run_name="__main__")


def spawn_supervisor() -> bool:
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--detached",
               "--tg-port", str(CUR["tg_port"]),
               "--dpi-port", str(CUR["dpi_port"]),
               "--delay", str(CUR["delay"]),
               "--web-port", str(CUR["web_port"])]
    else:
        cmd = [pythonw_exe(), self_path(), "--detached",
               "--tg-port", str(CUR["tg_port"]),
               "--dpi-port", str(CUR["dpi_port"]),
               "--delay", str(CUR["delay"]),
               "--web-port", str(CUR["web_port"])]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    subprocess.Popen(cmd, cwd=HERE, creationflags=flags,
                     stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL)
    return True


# ---------- буфер обмена / окна ----------

UI_BG = "#0f1318"
UI_CARD = "#171d25"
UI_CARD2 = "#1e2630"
UI_BORDER = "#2b3543"
UI_TEXT = "#e9eef5"
UI_MUTED = "#8fa0b3"
UI_GREEN = "#2ecc71"
UI_RED = "#ff5f5f"
UI_BLUE = "#4aa3ff"
UI_YELLOW = "#f5c451"


def copy_text(s: str) -> bool:
    try:
        import tkinter
        r = tkinter.Tk()
        r.withdraw()
        r.clipboard_clear()
        r.clipboard_append(s)
        r.update()
        r.destroy()
        return True
    except Exception as e:
        log(f"[X] буфер обмена недоступен: {e}")
        return False


def open_logs_dir() -> None:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.name == "nt":
            os.startfile(LOG_DIR)  # type: ignore
        else:
            log(f"[*] логи: {LOG_DIR}")
    except Exception as e:
        log(f"[X] не смог открыть логи: {e}")


def _icon_path() -> str:
    for base in (resource_base(), HERE):
        p = os.path.join(base, "icon.ico")
        if os.path.isfile(p):
            return p
    return ""


def _notify(title: str, message: str) -> None:
    """Всплывающее уведомление из трея (если доступно)."""
    try:
        if TRAY_ICON is not None:
            TRAY_ICON.notify(message, title)
    except Exception:
        pass


def _dark_button(parent, text, command, bg=UI_CARD2, fg=UI_TEXT, hover=None,
                 padx=14, pady=8, **kw):
    import tkinter as tk
    b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                  activebackground=hover or bg, activeforeground=fg,
                  relief="flat", bd=0, highlightthickness=0, cursor="hand2",
                  font=("Segoe UI", 10, "bold"), padx=padx, pady=pady, **kw)
    if hover:
        b.bind("<Enter>", lambda e: b.configure(bg=hover))
        b.bind("<Leave>", lambda e: b.configure(bg=bg))
    return b


def show_phone_info() -> None:
    """Окно «Настройки для телефона» с кнопкой копирования."""
    txt = phone_text()
    log("\n" + txt + "\n")

    def run_window() -> None:
        try:
            import tkinter as tk
            r = tk.Tk()
            r.title(f"{APP_NAME} {APP_VERSION} — настройки для телефона")
            r.configure(bg=UI_BG)
            r.geometry("680x400")
            r.minsize(560, 340)
            ico = _icon_path()
            if ico:
                try:
                    r.iconbitmap(ico)
                except Exception:
                    pass
            tk.Label(r, text="Подключение телефона", bg=UI_BG, fg=UI_TEXT,
                     font=("Segoe UI", 15, "bold")).pack(anchor="w", padx=16, pady=(14, 8))
            box = tk.Text(r, bg=UI_CARD, fg=UI_TEXT, relief="flat", bd=0,
                          font=("Consolas", 10), wrap="word", padx=12, pady=10,
                          highlightthickness=1, highlightbackground=UI_BORDER,
                          insertbackground=UI_TEXT, height=12)
            box.insert("1.0", txt)
            box.configure(state="disabled")
            box.pack(fill="both", expand=True, padx=16, pady=(0, 10))
            row = tk.Frame(r, bg=UI_BG)
            row.pack(fill="x", padx=16, pady=(0, 14))

            def do_copy() -> None:
                try:
                    r.clipboard_clear()
                    r.clipboard_append(txt)
                    r.update()
                    btn_copy.configure(text="Скопировано ✓")
                    r.after(1500, lambda: btn_copy.configure(text="Скопировать"))
                except Exception:
                    pass

            btn_copy = _dark_button(row, "Скопировать", do_copy,
                                    bg="#1f7a4a", fg="#ffffff", hover="#27955b")
            btn_copy.pack(side="left")
            _dark_button(row, "Закрыть", r.destroy).pack(side="right")
            r.mainloop()
        except Exception as e:
            log(f"[!] окно настроек для телефона недоступно: {e}")

    threading.Thread(target=run_window, daemon=True, name="phone-window").start()


def open_in_browser(url: str) -> None:
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception as e:
        log(f"[X] не смог открыть браузер: {e}")


# ---------- локальный сайт для телефона ----------

WEB = {"server": None, "thread": None}

DASH_HTML = """<!DOCTYPE html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f1318">
<title>ProxyDom — панель управления</title>
<style>
:root{--bg:#0f1318;--card:#171d25;--card2:#1e2630;--line:#2b3543;--text:#e9eef5;--muted:#8fa0b3;--green:#2ecc71;--red:#ff5f5f;--blue:#4aa3ff;--radius:16px}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:radial-gradient(1100px 560px at 50% -10%,#18222d 0,#0f1318 62%);color:var(--text);min-height:100vh;padding:16px 14px 28px}
.wrap{max-width:760px;margin:0 auto}
header{display:flex;align-items:center;gap:12px;margin:2px 2px 16px}
.logo{width:42px;height:42px;border-radius:13px;background:linear-gradient(135deg,#2ecc71,#4aa3ff);display:flex;align-items:center;justify-content:center;font-weight:800;color:#08121c;font-size:17px;box-shadow:0 6px 18px rgba(46,204,113,.25);flex:none}
h1{font-size:20px;margin:0;letter-spacing:.2px}
.sub{font-size:12.5px;color:var(--muted);margin-top:2px}
.pill{margin-left:auto;font-size:12px;font-weight:700;padding:5px 10px;border-radius:999px;background:var(--card2);border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.pill.ok{color:#0b1a10;background:var(--green);border-color:transparent}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:14px}
.card h2{font-size:12.5px;text-transform:uppercase;letter-spacing:.8px;color:var(--muted);margin:0 0 10px;font-weight:700}
.stat{display:flex;align-items:center;gap:10px}
.dot{width:12px;height:12px;border-radius:50%;background:var(--muted);flex:none;box-shadow:0 0 0 4px rgba(143,160,179,.12)}
.dot.on{background:var(--green);box-shadow:0 0 0 4px rgba(46,204,113,.16)}
.dot.off{background:var(--red);box-shadow:0 0 0 4px rgba(255,95,95,.14)}
.state{font-size:17px;font-weight:700}
.meta{font-size:12.5px;color:var(--muted);margin-top:4px}
p{margin:6px 0 10px;font-size:14px;line-height:1.55}
code{font-family:ui-monospace,Consolas,monospace;background:#0b0f14;border:1px solid var(--line);padding:2px 7px;border-radius:8px;font-size:13px;word-break:break-all}
.btn{appearance:none;border:0;border-radius:12px;padding:11px 14px;font-size:14px;font-weight:700;font-family:inherit;background:var(--card2);color:var(--text);cursor:pointer;transition:transform .06s ease,filter .15s ease;min-height:44px;display:inline-flex;align-items:center;justify-content:center;text-align:center;text-decoration:none}
.btn:hover{filter:brightness(1.14)}
.btn:active{transform:scale(.97)}
.btn:disabled{opacity:.5;cursor:default}
.btn.green{background:#1f7a4a;color:#fff}
.btn.red{background:#7a2a2a;color:#fff}
.btn.block{display:flex;width:100%;margin-bottom:6px}
.row{display:flex;gap:8px;flex-wrap:wrap}
.row .btn{flex:1 1 150px}
.conn .row{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:8px}
.conn .btn{width:100%}
.note{font-size:12px;color:var(--muted);margin:8px 0 0;line-height:1.45}
.fields{display:grid;grid-template-columns:1fr 1fr;gap:10px}
label.f{display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--muted)}
input[type=text],input[type=number]{background:#0b0f14;border:1px solid var(--line);border-radius:10px;color:var(--text);padding:10px;font-size:15px;font-family:inherit;width:100%;outline:none;min-height:42px}
input:focus{border-color:var(--blue)}
.chk{display:flex;align-items:center;gap:8px;font-size:14px;margin:12px 0;color:var(--text)}
.chk input{width:18px;height:18px;accent-color:var(--green)}
.msg{font-size:13px;margin-top:8px;min-height:18px;color:var(--muted)}
.msg.ok{color:var(--green)}
.msg.err{color:var(--red)}
.tabs{display:flex;gap:6px;margin-bottom:8px}
.tab{flex:1;border:1px solid var(--line);background:var(--card2);color:var(--muted);border-radius:10px;padding:9px;font-weight:700;font-size:13px;cursor:pointer;font-family:inherit}
.tab.active{color:var(--text);border-color:#3d5a7a;background:#203044}
pre{background:#0b0f14;border:1px solid var(--line);border-radius:12px;padding:10px;font:12px/1.45 ui-monospace,Consolas,monospace;color:#cfd8e3;max-height:260px;overflow:auto;white-space:pre-wrap;word-break:break-word;margin:0}
footer{text-align:center;font-size:12px;color:var(--muted);margin-top:16px;line-height:1.5}
@media(max-width:520px){.fields{grid-template-columns:1fr}.grid{grid-template-columns:1fr}.conn .row{grid-template-columns:1fr}}
</style></head>
<body><div class="wrap">
<header><div class="logo">PD</div><div><h1>ProxyDom</h1><div class="sub">Домашние прокси для ПК и телефона</div></div><div class="pill" id="online">подключение…</div></header>

<div class="grid">
 <div class="card"><h2>Telegram · MTProto</h2><div class="stat"><span class="dot" id="tg_dot"></span><span class="state" id="tg_state">…</span></div><div class="meta" id="tg_meta">порт …</div></div>
 <div class="card"><h2>Браузер · DPI</h2><div class="stat"><span class="dot" id="dpi_dot"></span><span class="state" id="dpi_state">…</span></div><div class="meta" id="dpi_meta">порт …</div></div>
</div>

<div class="card conn" style="margin-bottom:12px"><h2>Подключить телефон</h2>
 <div id="conn_tg"></div>
 <div id="conn_dpi"></div>
 <p class="note">Телефон должен быть в той же Wi-Fi сети, что и ПК. Сайт работает только внутри домашней сети.</p>
</div>

<div class="card" style="margin-bottom:12px"><h2>Управление</h2>
 <div class="row" id="controls">
  <button class="btn" type="button" onclick="ctl('restart_tg')">Перезапустить TG</button>
  <button class="btn" type="button" onclick="ctl('restart_dpi')">Перезапустить DPI</button>
  <button class="btn" type="button" onclick="ctl('restart_all')">Перезапустить всё</button>
  <button class="btn red" type="button" onclick="ctl('stop_all')">Остановить всё</button>
  <button class="btn green" type="button" onclick="ctl('start_all')">Запустить всё</button>
 </div>
 <div class="msg" id="ctl_msg"></div>
</div>

<div class="card" style="margin-bottom:12px"><h2>Настройки</h2>
 <form onsubmit="save(event)">
  <div class="fields">
   <label class="f">Порт Telegram<input id="s_tg" type="number" inputmode="numeric" min="1" max="65535"></label>
   <label class="f">Порт DPI (браузер)<input id="s_dpi" type="number" inputmode="numeric" min="1" max="65535"></label>
   <label class="f">WEB-порт сайта (0 — выкл)<input id="s_web" type="number" inputmode="numeric" min="0" max="65535"></label>
   <label class="f">Задержка фрагментации, с<input id="s_delay" type="text" inputmode="decimal"></label>
  </div>
  <label class="chk"><input type="checkbox" id="s_auto"> Автозапуск Windows (тихо, только трей)</label>
  <button class="btn green block" id="save_btn" type="submit">Сохранить и применить</button>
  <div class="msg" id="save_msg"></div>
 </form>
 <p class="note">WEB-порт 0 отключает сайт. После смены WEB-порта открой новый адрес. Смена портов или задержки перезапускает прокси.</p>
</div>

<div class="card" style="margin-bottom:12px"><h2>Логи</h2>
 <div class="tabs"><button class="tab active" id="tab_tg" type="button" onclick="showLog('tg')">Telegram</button><button class="tab" id="tab_dpi" type="button" onclick="showLog('dpi')">DPI</button></div>
 <pre id="log">…</pre>
 <label class="chk"><input type="checkbox" id="auto_log" checked> обновлять автоматически</label>
</div>

<footer><span id="ver">ProxyDom</span> · только для домашней сети<br>Голос Discord (UDP) через DPI-прокси не идёт — это ограничение метода.</footer>
</div>
<script>
const $ = (id) => document.getElementById(id);
let S = {}, activeLog = 'tg', busy = false, connKey = '';
function toast(id, text, cls){ const e = $(id); e.textContent = text; e.className = 'msg' + (cls ? ' ' + cls : ''); }
async function jget(p){ const r = await fetch(p, {cache: 'no-store'}); if(!r.ok) throw new Error('http ' + r.status); return r.json(); }
async function jpost(p, b){
 const r = await fetch(p, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-ProxyDom': '1'}, body: JSON.stringify(b || {})});
 return r.json();
}
async function copy(t, btn){
 try{
  if(navigator.clipboard && navigator.clipboard.writeText){ await navigator.clipboard.writeText(t); }
  else { const a = document.createElement('textarea'); a.value = t; a.style.position = 'fixed'; a.style.opacity = '0'; document.body.appendChild(a); a.select(); document.execCommand('copy'); a.remove(); }
  if(btn){ const old = btn.textContent; btn.textContent = 'Скопировано ✓'; setTimeout(() => { btn.textContent = old; }, 1400); }
 }catch(e){ alert('Не удалось скопировать: ' + t); }
}
function el(tag, cls, text){ const e = document.createElement(tag); if(cls) e.className = cls; if(text !== undefined) e.textContent = text; return e; }
function syncInputs(){
 const ae = document.activeElement;
 if(ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT')) return;
 $('s_tg').value = S.tg_port; $('s_dpi').value = S.dpi_port; $('s_web').value = S.web_port;
 $('s_delay').value = S.delay; $('s_auto').checked = !!S.autostart;
}
function buildConn(){
 const key = [S.lan, S.tg_port, S.dpi_port, S.secret].join('|');
 if(key === connKey) return;
 connKey = key;
 const ct = $('conn_tg'); ct.textContent = '';
 if(S.secret){
  const p = el('p');
  p.append('Telegram: сервер ', el('code', '', S.lan), ' · порт ', el('code', '', String(S.tg_port)), ' · secret ', el('code', '', 'dd' + S.secret));
  ct.append(p);
  const row = el('div', 'row');
  const a = el('a', 'btn green', 'Открыть в Telegram'); a.href = S.tg_link; row.append(a);
  const b1 = el('button', 'btn', 'Скопировать TG-ссылку'); b1.type = 'button'; b1.onclick = () => copy(S.tg_link, b1); row.append(b1);
  ct.append(row);
 } else {
  ct.append(el('p', 'note', 'Telegram: secret появится, когда TG-прокси запустится.'));
 }
 const cd = $('conn_dpi'); cd.textContent = '';
 const p2 = el('p');
 p2.append('Браузер / YouTube / Discord: прокси ', el('code', '', S.lan + ':' + S.dpi_port));
 cd.append(p2);
 const row2 = el('div', 'row');
 const b2 = el('button', 'btn', 'Скопировать адрес DPI'); b2.type = 'button'; b2.onclick = () => copy(S.lan + ':' + S.dpi_port, b2); row2.append(b2);
 cd.append(row2);
}
function setStatus(){
 if(!S.version) return;
 $('ver').textContent = 'ProxyDom v' + S.version;
 $('tg_dot').className = 'dot ' + (S.tg_alive ? 'on' : 'off');
 $('dpi_dot').className = 'dot ' + (S.dpi_alive ? 'on' : 'off');
 $('tg_state').textContent = S.tg_alive ? 'работает' : 'остановлен';
 $('dpi_state').textContent = S.dpi_alive ? 'работает' : 'остановлен';
 $('tg_meta').textContent = 'порт ' + S.tg_port + ' · перезапусков: ' + S.restarts.tg;
 $('dpi_meta').textContent = 'порт ' + S.dpi_port + ' · перезапусков: ' + S.restarts.dpi;
}
async function refresh(){
 try{
  S = await jget('/api/status');
  $('online').textContent = 'на связи'; $('online').className = 'pill ok';
 }catch(e){
  $('online').textContent = 'нет связи с ПК'; $('online').className = 'pill';
  return;
 }
 setStatus(); buildConn(); syncInputs();
}
async function ctl(a){
 if(busy) return;
 busy = true;
 document.querySelectorAll('#controls .btn').forEach((b) => { b.disabled = true; });
 toast('ctl_msg', 'выполняю…', '');
 try{
  const r = await jpost('/api/control', {action: a});
  toast('ctl_msg', r.ok ? 'готово' : ('ошибка' + (r.error ? ': ' + r.error : '')), r.ok ? 'ok' : 'err');
 }catch(e){ toast('ctl_msg', 'ошибка сети', 'err'); }
 setTimeout(() => { busy = false; document.querySelectorAll('#controls .btn').forEach((b) => { b.disabled = false; }); refresh(); }, 1300);
}
async function save(ev){
 ev.preventDefault();
 const b = {
  tg_port: parseInt($('s_tg').value, 10),
  dpi_port: parseInt($('s_dpi').value, 10),
  web_port: parseInt($('s_web').value, 10),
  delay: parseFloat(String($('s_delay').value).replace(',', '.')),
  autostart: $('s_auto').checked
 };
 toast('save_msg', 'сохраняю…', '');
 $('save_btn').disabled = true;
 try{
  const r = await jpost('/api/settings', b);
  if(r.ok){
   toast('save_msg', 'применено' + (r.reconnect ? (' — открой на телефоне ' + r.reconnect) : ''), 'ok');
   if(r.reconnect){ setTimeout(() => { location.href = r.reconnect; }, 2000); }
  } else { toast('save_msg', 'ошибка: ' + (r.error || 'неизвестно'), 'err'); }
 }catch(e){ toast('save_msg', 'ошибка сети', 'err'); }
 $('save_btn').disabled = false;
 refresh();
}
async function loadLog(){
 const which = activeLog;
 try{
  const t = await (await fetch('/api/logs?which=' + which, {cache: 'no-store'})).text();
  const pre = $('log');
  const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
  if(pre.textContent !== t){ pre.textContent = t || '(пока пусто)'; }
  if(stick) pre.scrollTop = pre.scrollHeight;
 }catch(e){}
}
function showLog(which){
 activeLog = which;
 $('tab_tg').classList.toggle('active', which === 'tg');
 $('tab_dpi').classList.toggle('active', which === 'dpi');
 $('log').textContent = '…';
 loadLog();
}
setInterval(() => { if($('auto_log').checked) loadLog(); }, 4000);
setInterval(refresh, 3000);
refresh(); loadLog();
</script></body></html>"""


def site_url() -> str:
    if not CUR.get("web_port"):
        return ""
    return f"http://{get_lan_ip()}:{CUR['web_port']}"


def status_payload() -> dict:
    lan = get_lan_ip()
    s = read_secret()
    return {
        "app": APP_NAME, "version": APP_VERSION,
        "tg_alive": is_alive("tg"), "dpi_alive": is_alive("dpi"),
        "tg_wanted": WANT["tg"], "dpi_wanted": WANT["dpi"],
        "tg_port": CUR["tg_port"], "dpi_port": CUR["dpi_port"],
        "delay": CUR["delay"], "web_port": CUR["web_port"],
        "autostart": autostart_enabled(), "lan": lan, "secret": s,
        "site_url": site_url(),
        "tg_link": (f"tg://proxy?server={lan}&port={CUR['tg_port']}&secret=dd{s}"
                    if s else ""),
        "restarts": {"tg": RESTARTS["tg"], "dpi": RESTARTS["dpi"]},
    }


def _parse_int(v) -> int:
    if isinstance(v, bool):
        raise ValueError("bool")
    if isinstance(v, int):
        return v
    s = str(v).strip()
    if not s or not (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
        raise ValueError("not int")
    return int(s)


def parse_settings(data: dict) -> tuple[bool, str, dict | None]:
    try:
        tg = _parse_int(data.get("tg_port"))
        dpi = _parse_int(data.get("dpi_port"))
        web = _parse_int(data.get("web_port"))
        delay = float(str(data.get("delay")).replace(",", ".").strip())
    except (TypeError, ValueError):
        return False, "порты — целые числа, задержка — число", None
    if not (1 <= tg <= 65535 and 1 <= dpi <= 65535):
        return False, "порты 1–65535", None
    if not (0 <= web <= 65535):
        return False, "WEB-порт 0–65535 (0 = выкл)", None
    if not (0 <= delay <= 1):
        return False, "задержка 0–1", None
    if tg == dpi or (web and (web == tg or web == dpi)):
        return False, "порты должны различаться", None
    return True, "", {"tg_port": tg, "dpi_port": dpi, "web_port": web, "delay": delay}


def validate_settings(data: dict) -> tuple[bool, str]:
    ok, err, _ = parse_settings(data)
    return ok, err


def apply_settings(data: dict) -> dict:
    ok, err, vals = parse_settings(data if isinstance(data, dict) else {})
    if not ok or not vals:
        return {"ok": False, "error": err}
    old = dict(CUR)
    for key, label in (("tg_port", "TG"), ("dpi_port", "DPI"), ("web_port", "WEB")):
        p = vals[key]
        if p and p != old[key] and port_in_use(p):
            return {"ok": False, "error": f"порт {p} ({label}) занят другой программой"}
    CUR.update(vals)
    want_auto = data.get("autostart")
    if isinstance(want_auto, bool):
        if want_auto:
            if not install_autostart():
                CUR.update(old)
                return {"ok": False, "error": "не удалось включить автозапуск"}
        else:
            remove_autostart()
    save_settings()
    restart_needed = (CUR["tg_port"] != old["tg_port"]
                      or CUR["dpi_port"] != old["dpi_port"]
                      or CUR["delay"] != old["delay"])
    if restart_needed:
        start_all()
    if CUR["web_port"] != old["web_port"]:
        if not start_web():
            CUR["web_port"] = old["web_port"]
            save_settings()
            start_web()
            return {"ok": False, "error": f"не удалось занять WEB-порт {vals['web_port']}"}
        if CUR["web_port"]:
            return {"ok": True, "reconnect": f"http://{get_lan_ip()}:{CUR['web_port']}"}
    return {"ok": True}


class DashHandler(BaseHTTPRequestHandler):
    server_version = f"ProxyDom/{APP_VERSION}"

    def log_message(self, fmt, *args):  # тихо, иначе спам
        pass

    def _send(self, body: bytes, ctype: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", code)

    def _post_allowed(self) -> bool:
        # Защита от CSRF: обычная HTML-форма или сторонний сайт не смогут
        # отправить POST без нашего заголовка и без совпадения Origin/Host.
        if (self.headers.get("X-ProxyDom") or "").strip() != "1":
            return False
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        for hname in ("Origin", "Referer"):
            val = (self.headers.get(hname) or "").strip().lower()
            if not val:
                continue
            authority = val.split("://", 1)[-1].split("/", 1)[0]
            if authority != host:
                return False
        return True

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(DASH_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/status":
            self._json(status_payload())
        elif path == "/api/logs":
            which = "dpi" if "which=dpi" in self.path else "tg"
            self._send(read_tail(DPI_LOG if which == "dpi" else TG_LOG,
                                 max_lines=200).encode("utf-8"),
                       "text/plain; charset=utf-8")
        elif path == "/favicon.ico":
            ico = _icon_path()
            try:
                with open(ico, "rb") as f:
                    data = f.read()
                self._send(data, "image/x-icon")
            except Exception:
                self._send(b"", "image/x-icon", 204)
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if not self._post_allowed():
            self._json({"ok": False, "error": "forbidden"}, 403)
            return
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except Exception:
            ln = 0
        if ln > 16384:
            self._json({"ok": False, "error": "too large"}, 413)
            return
        data = {}
        if ln > 0:
            try:
                raw = self.rfile.read(ln)
                data = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json({"ok": False, "error": "bad json"}, 400)
                return
        if not isinstance(data, dict):
            data = {}
        if path == "/api/control":
            a = data.get("action")
            actions = {
                "restart_tg": lambda: start_one("tg"),
                "restart_dpi": lambda: start_one("dpi"),
                "restart_all": start_all,
                "stop_all": stop_all,
                "start_all": start_all,
            }
            fn = actions.get(a)
            if fn is None:
                self._json({"ok": False, "error": "unknown action"}, 400)
                return
            threading.Thread(target=fn, daemon=True).start()
            self._json({"ok": True})
        elif path == "/api/settings":
            self._json(apply_settings(data))
        elif path == "/api/autostart":
            on = bool(data.get("on"))
            ok = install_autostart() if on else remove_autostart()
            self._json({"ok": bool(ok)})
        else:
            self._json({"ok": False, "error": "not found"}, 404)


def start_web() -> bool:
    stop_web()
    port = int(CUR.get("web_port") or 0)
    if not port:
        return True
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", port), DashHandler)
        srv.daemon_threads = True
        WEB["server"] = srv
        t = threading.Thread(target=srv.serve_forever, daemon=True, name="web")
        t.start()
        WEB["thread"] = t
        log(f"[*] сайт для телефона: {site_url()}")
        return True
    except Exception as e:
        log(f"[X] сайт не стартовал на порту {port}: {e}")
        WEB["server"] = None
        return False


def stop_web() -> None:
    srv = WEB.get("server")
    WEB["server"] = None
    WEB["thread"] = None
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass


# ---------- автозапуск Windows ----------

def startup_dir() -> str | None:
    if os.name != "nt":
        return None
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return os.path.join(appdata, "Microsoft", "Windows",
                        "Start Menu", "Programs", "Startup")


def autostart_bat() -> str | None:
    d = startup_dir()
    return os.path.join(d, STARTUP_BAT_NAME) if d else None


def autostart_enabled() -> bool:
    p = autostart_bat()
    return bool(p and os.path.isfile(p))


def install_autostart() -> bool:
    p = autostart_bat()
    if not p:
        log("[X] автозапуск настраивается только на Windows")
        return False
    try:
        with open(p, "w", encoding="utf-8") as f:
            f.write("@echo off\r\n")
            f.write("chcp 65001 >nul\r\n")
            if getattr(sys, "frozen", False):
                f.write(f'start "" /min "{self_path()}" '
                        f"--detached --tg-port {CUR['tg_port']} "
                        f"--dpi-port {CUR['dpi_port']} --delay {CUR['delay']} "
                        f"--web-port {CUR['web_port']}\r\n")
            else:
                f.write(f'start "" /min "{pythonw_exe()}" "{self_path()}" '
                        f"--detached --tg-port {CUR['tg_port']} "
                        f"--dpi-port {CUR['dpi_port']} --delay {CUR['delay']} "
                        f"--web-port {CUR['web_port']}\r\n")
        log(f"[*] автозапуск включён: {p}")
        return True
    except Exception as e:
        log(f"[X] не смог записать автозапуск: {e}")
        return False


def remove_autostart() -> bool:
    p = autostart_bat()
    if not p:
        log("[X] автозапуск настраивается только на Windows")
        return False
    try:
        if os.path.isfile(p):
            os.remove(p)
            log("[*] автозапуск выключен")
        else:
            log("[*] автозапуска и не было")
        return True
    except Exception as e:
        log(f"[X] не смог убрать автозапуск: {e}")
        return False


# ---------- панель: обзор, настройки, логи ----------

def show_panel() -> None:
    global _panel_thread
    if _panel_thread is not None and _panel_thread.is_alive():
        _panel_raise.set()  # уже открыта — просто поднять
        return
    try:
        import tkinter  # noqa: F401
    except Exception:
        log("[!] панель недоступна (нет tkinter) — открываю папку логов")
        open_logs_dir()
        return
    _panel_raise.clear()
    _panel_close_req.clear()
    _panel_thread = threading.Thread(target=panel_main, daemon=True, name="panel")
    _panel_thread.start()


def panel_main() -> None:
    import tkinter as tk
    from tkinter import ttk, scrolledtext

    root = tk.Tk()
    root.title(f"{APP_NAME} {APP_VERSION} — панель управления")
    root.geometry("920x680")
    root.minsize(840, 620)
    root.configure(bg=UI_BG)
    ico = _icon_path()
    if ico:
        try:
            root.iconbitmap(ico)
        except Exception:
            pass

    # ---- стили ----
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("TNotebook", background=UI_BG, borderwidth=0, tabmargins=[0, 0, 0, 0])
    style.configure("TNotebook.Tab", background=UI_BG, foreground=UI_MUTED,
                    padding=[18, 9], font=("Segoe UI", 10, "bold"), borderwidth=0,
                    focuscolor=UI_BG)
    style.map("TNotebook.Tab",
              background=[("selected", UI_CARD2), ("active", UI_CARD)],
              foreground=[("selected", UI_TEXT), ("active", UI_TEXT)])
    style.configure("TEntry", fieldbackground="#0b0f14", foreground=UI_TEXT,
                    insertcolor=UI_TEXT, bordercolor=UI_BORDER, lightcolor=UI_BORDER,
                    darkcolor=UI_BORDER, padding=7)
    style.configure("TCheckbutton", background=UI_CARD, foreground=UI_TEXT,
                    focuscolor=UI_CARD, font=("Segoe UI", 10))

    # ---- шапка ----
    header = tk.Frame(root, bg=UI_BG)
    header.pack(fill="x", padx=18, pady=(14, 4))
    tk.Label(header, text=APP_NAME, bg=UI_BG, fg=UI_TEXT,
             font=("Segoe UI", 20, "bold")).pack(side="left")
    tk.Label(header, text=f" v{APP_VERSION} ", bg=UI_GREEN, fg="#0b1a10",
             font=("Segoe UI", 9, "bold"), padx=6, pady=2).pack(side="left", padx=(8, 0), pady=(6, 0))
    tk.Label(header, text="домашние прокси для ПК и телефона", bg=UI_BG, fg=UI_MUTED,
             font=("Segoe UI", 10)).pack(side="left", padx=(12, 0), pady=(6, 0))
    head_state = tk.Label(header, text="", bg=UI_BG, fg=UI_MUTED,
                          font=("Segoe UI", 10, "bold"))
    head_state.pack(side="right", pady=(6, 0))

    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=14, pady=(4, 12))

    # ================= ВКЛАДКА «ОБЗОР» =================
    tab_over = tk.Frame(nb, bg=UI_BG)
    nb.add(tab_over, text="Обзор")

    cards_row = tk.Frame(tab_over, bg=UI_BG)
    cards_row.pack(fill="x", padx=6, pady=(12, 8))
    cards_row.columnconfigure(0, weight=1, uniform="card")
    cards_row.columnconfigure(1, weight=1, uniform="card")

    def make_status_card(parent, column: int, title: str) -> dict:
        f = tk.Frame(parent, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
        f.grid(row=0, column=column, sticky="nsew", padx=(0, 6) if column == 0 else (6, 0))
        top = tk.Frame(f, bg=UI_CARD)
        top.pack(fill="x", padx=14, pady=(12, 0))
        cv = tk.Canvas(top, width=16, height=16, bg=UI_CARD, highlightthickness=0)
        cv.pack(side="left", padx=(0, 8))
        oval = cv.create_oval(2, 2, 14, 14, fill=UI_MUTED, outline="")
        tk.Label(top, text=title, bg=UI_CARD, fg=UI_MUTED,
                 font=("Segoe UI", 10, "bold")).pack(side="left")
        state_lbl = tk.Label(f, text="…", bg=UI_CARD, fg=UI_TEXT,
                             font=("Segoe UI", 16, "bold"))
        state_lbl.pack(anchor="w", padx=14, pady=(4, 0))
        sub_lbl = tk.Label(f, text="", bg=UI_CARD, fg=UI_MUTED, font=("Segoe UI", 9))
        sub_lbl.pack(anchor="w", padx=14, pady=(0, 12))
        return {"frame": f, "canvas": cv, "oval": oval, "state": state_lbl, "sub": sub_lbl}

    tg_card = make_status_card(cards_row, 0, "TELEGRAM · MTPROTO")
    dpi_card = make_status_card(cards_row, 1, "БРАУЗЕР · DPI")

    # --- подключение телефона ---
    conn_card = tk.Frame(tab_over, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
    conn_card.pack(fill="x", padx=6, pady=6)
    tk.Label(conn_card, text="Подключение телефона (тот же Wi-Fi)", bg=UI_CARD, fg=UI_MUTED,
             font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=14, pady=(12, 4))
    tg_info = tk.Label(conn_card, text="", bg=UI_CARD, fg=UI_TEXT, justify="left",
                       anchor="w", font=("Consolas", 10))
    tg_info.pack(fill="x", padx=14, pady=2)
    dpi_info = tk.Label(conn_card, text="", bg=UI_CARD, fg=UI_TEXT, justify="left",
                        anchor="w", font=("Consolas", 10))
    dpi_info.pack(fill="x", padx=14, pady=2)
    site_info = tk.Label(conn_card, text="", bg=UI_CARD, fg=UI_MUTED, justify="left",
                         anchor="w", font=("Consolas", 9))
    site_info.pack(fill="x", padx=14, pady=(2, 8))
    conn_btns = tk.Frame(conn_card, bg=UI_CARD)
    conn_btns.pack(fill="x", padx=14, pady=(0, 12))

    # --- управление ---
    ctl_card = tk.Frame(tab_over, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
    ctl_card.pack(fill="x", padx=6, pady=(6, 12))
    tk.Label(ctl_card, text="Управление", bg=UI_CARD, fg=UI_MUTED,
             font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=14, pady=(12, 6))
    ctl_btns = tk.Frame(ctl_card, bg=UI_CARD)
    ctl_btns.pack(fill="x", padx=14, pady=(0, 12))
    ctl_status = tk.Label(ctl_card, text="", bg=UI_CARD, fg=UI_MUTED,
                          font=("Segoe UI", 9), anchor="w")
    ctl_status.pack(fill="x", padx=14, pady=(0, 10))

    # ================= ВКЛАДКА «НАСТРОЙКИ» =================
    tab_set = tk.Frame(nb, bg=UI_BG)
    nb.add(tab_set, text="Настройки")

    set_card = tk.Frame(tab_set, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
    set_card.pack(fill="x", padx=6, pady=(12, 6))
    tk.Label(set_card, text="Порты и поведение прокси", bg=UI_CARD, fg=UI_MUTED,
             font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=14, pady=(12, 6))

    tg_port_var = tk.StringVar(value=str(CUR["tg_port"]))
    dpi_port_var = tk.StringVar(value=str(CUR["dpi_port"]))
    web_port_var = tk.StringVar(value=str(CUR["web_port"]))
    delay_var = tk.StringVar(value=str(CUR["delay"]))
    autostart_var = tk.BooleanVar(value=autostart_enabled())
    status_var = tk.StringVar(value="")
    web_var = tk.StringVar(value="")

    form = tk.Frame(set_card, bg=UI_CARD)
    form.pack(fill="x", padx=14, pady=(0, 4))
    fields = [
        ("Порт Telegram (MTProto)", tg_port_var, "по умолчанию 1443"),
        ("Порт DPI (браузер)", dpi_port_var, "по умолчанию 8888"),
        ("WEB-порт сайта", web_port_var, "8899; 0 — выключить сайт"),
        ("Задержка фрагментации, сек", delay_var, "обычно 0.005 (0.002–0.02)"),
    ]
    for i, (label, var, hint) in enumerate(fields):
        tk.Label(form, text=label, bg=UI_CARD, fg=UI_TEXT,
                 font=("Segoe UI", 10)).grid(row=i, column=0, sticky="w", padx=(0, 10), pady=6)
        ttk.Entry(form, textvariable=var, width=10).grid(row=i, column=1, sticky="w", padx=(0, 12), pady=6)
        tk.Label(form, text=hint, bg=UI_CARD, fg=UI_MUTED,
                 font=("Segoe UI", 9)).grid(row=i, column=2, sticky="w", pady=6)

    ttk.Checkbutton(set_card, text="Автозапуск Windows (тихо, только трей)",
                    variable=autostart_var).pack(anchor="w", padx=14, pady=(6, 4))
    set_status_lbl = tk.Label(set_card, textvariable=status_var, bg=UI_CARD, fg=UI_GREEN,
                              font=("Segoe UI", 9), justify="left", anchor="w", wraplength=820)
    set_status_lbl.pack(fill="x", padx=14, pady=(4, 2))
    tk.Label(set_card, textvariable=web_var, bg=UI_CARD, fg=UI_BLUE,
             font=("Segoe UI", 9), anchor="w").pack(fill="x", padx=14, pady=(0, 12))

    set_btns = tk.Frame(tab_set, bg=UI_BG)
    set_btns.pack(fill="x", padx=6, pady=6)

    set_hint = tk.Frame(tab_set, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
    set_hint.pack(fill="x", padx=6, pady=6)
    tk.Label(set_hint, bg=UI_CARD, fg=UI_MUTED, justify="left", anchor="w", wraplength=840,
             font=("Segoe UI", 9),
             text=("Сохранение применяет настройки сразу: при смене портов TG/DPI или задержки "
                   "прокси перезапускаются. После смены WEB-порта открой на телефоне новый адрес. "
                   "Настройки хранятся в settings.json рядом с программой.")
             ).pack(fill="x", padx=14, pady=10)

    # ================= ВКЛАДКА «ЛОГИ» =================
    tab_log = tk.Frame(nb, bg=UI_BG)
    nb.add(tab_log, text="Логи")

    log_top = tk.Frame(tab_log, bg=UI_BG)
    log_top.pack(fill="x", padx=6, pady=(12, 4))
    pause_var = tk.BooleanVar(value=False)
    autoscroll_var = tk.BooleanVar(value=True)

    def make_log_box(parent, title: str):
        head = tk.Frame(parent, bg=UI_BG)
        head.pack(fill="x", padx=6, pady=(6, 2))
        lbl = tk.Label(head, text=title, bg=UI_BG, fg=UI_MUTED,
                       font=("Segoe UI", 9, "bold"))
        lbl.pack(side="left")
        box = scrolledtext.ScrolledText(
            parent, height=11, state="disabled", bg="#0b0f14", fg="#cfd8e3",
            insertbackground=UI_TEXT, relief="flat", bd=0, padx=10, pady=8,
            font=("Consolas", 9), wrap="word", highlightthickness=1,
            highlightbackground=UI_BORDER, highlightcolor=UI_BORDER)
        box.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        try:
            box.vbar.configure(bg=UI_CARD2, troughcolor=UI_BG, activebackground=UI_BORDER,
                               highlightthickness=0, bd=0, relief="flat", width=10)
        except Exception:
            pass
        return lbl, box

    tg_log_lbl, txt_tg = make_log_box(tab_log, "Telegram")
    dpi_log_lbl, txt_dpi = make_log_box(tab_log, "DPI")

    # ================= ВКЛАДКА «О ПРОГРАММЕ» =================
    tab_about = tk.Frame(nb, bg=UI_BG)
    nb.add(tab_about, text="О программе")
    about_card = tk.Frame(tab_about, bg=UI_CARD, highlightbackground=UI_BORDER, highlightthickness=1)
    about_card.pack(fill="x", padx=6, pady=(12, 6))
    tk.Label(about_card, text=f"{APP_NAME} v{APP_VERSION}", bg=UI_CARD, fg=UI_TEXT,
             font=("Segoe UI", 15, "bold")).pack(anchor="w", padx=14, pady=(14, 4))
    about_text = (
        "Домашние прокси для ПК и телефона в одной Wi-Fi сети.\n\n"
        "• Telegram (MTProto, порт по умолчанию 1443) — на базе Flowseal/tg-ws-proxy.\n"
        "• DPI-прокси для браузера (HTTP + SOCKS5, порт по умолчанию 8888) — "
        "фрагментация TLS ClientHello, без WinDivert и прав администратора.\n"
        "• Трей, панель управления и локальный сайт для телефона (порт 8899).\n\n"
        "Ограничение: голос Discord (UDP) через DPI-прокси не идёт — это ограничение метода.\n"
        "Сайт управления работает только внутри домашней сети — не пробрасывай его порт в интернет.\n\n"
        "Автор: pythonistavp2 (tgsk56). Лицензия MIT. Проект не связан с Telegram, Discord, "
        "YouTube/Google, Flowseal и bol-van."
    )
    tk.Label(about_card, text=about_text, bg=UI_CARD, fg=UI_MUTED, justify="left",
             anchor="w", wraplength=840, font=("Segoe UI", 10)).pack(fill="x", padx=14, pady=(0, 12))
    about_btns = tk.Frame(tab_about, bg=UI_BG)
    about_btns.pack(fill="x", padx=6, pady=4)

    # ---- действия ----
    def run_bg(fn, ok_msg: str = "") -> None:
        def work():
            try:
                fn()
                if ok_msg:
                    root.after(0, lambda: ctl_status.configure(text=ok_msg, fg=UI_GREEN))
            except Exception as e:
                root.after(0, lambda: ctl_status.configure(text=f"Ошибка: {e}", fg=UI_RED))
        threading.Thread(target=work, daemon=True).start()

    def act_restart_tg() -> None:
        root.after(0, lambda: ctl_status.configure(text="Перезапускаю Telegram…", fg=UI_MUTED))
        run_bg(lambda: start_one("tg"), "Telegram перезапущен")

    def act_restart_dpi() -> None:
        root.after(0, lambda: ctl_status.configure(text="Перезапускаю DPI…", fg=UI_MUTED))
        run_bg(lambda: start_one("dpi"), "DPI-прокси перезапущен")

    def act_restart_all() -> None:
        root.after(0, lambda: ctl_status.configure(text="Перезапускаю всё…", fg=UI_MUTED))
        run_bg(start_all, "Оба прокси перезапущены")

    def act_start_all() -> None:
        root.after(0, lambda: ctl_status.configure(text="Запускаю всё…", fg=UI_MUTED))
        run_bg(start_all, "Оба прокси запущены")

    def act_stop_all() -> None:
        root.after(0, lambda: ctl_status.configure(text="Останавливаю всё…", fg=UI_MUTED))
        run_bg(stop_all, "Оба прокси остановлены")

    def act_copy_tg() -> None:
        copy_tg_link()
        root.after(0, lambda: ctl_status.configure(
            text="TG-ссылка скопирована" if read_secret() else "secret ещё не готов — подожди пару секунд",
            fg=UI_GREEN if read_secret() else UI_YELLOW))

    def act_copy_dpi() -> None:
        copy_dpi_addr()
        root.after(0, lambda: ctl_status.configure(text="Адрес DPI скопирован", fg=UI_GREEN))

    def act_open_site() -> None:
        url = site_url()
        if not url:
            ctl_status.configure(text="Сайт выключен (WEB-порт = 0)", fg=UI_YELLOW)
            return
        open_in_browser(f"http://127.0.0.1:{CUR['web_port']}")

    def act_open_logs() -> None:
        open_logs_dir()

    def act_copy_logs() -> None:
        if copy_text(read_tail(TG_LOG, max_lines=200) + "\n\n--- DPI ---\n" + read_tail(DPI_LOG, max_lines=200)):
            ctl_status.configure(text="Логи скопированы в буфер обмена", fg=UI_GREEN)

    # кнопки подключения (обзор)
    _dark_button(conn_btns, "Скопировать TG-ссылку", act_copy_tg,
                 bg="#1f7a4a", fg="#ffffff", hover="#27955b").pack(side="left", padx=(0, 8))
    _dark_button(conn_btns, "Скопировать адрес DPI", act_copy_dpi).pack(side="left", padx=(0, 8))
    _dark_button(conn_btns, "Настройки телефона…", show_phone_info).pack(side="left", padx=(0, 8))
    _dark_button(conn_btns, "Открыть сайт", act_open_site).pack(side="left")

    # кнопки управления (обзор)
    _dark_button(ctl_btns, "Запустить всё", act_start_all,
                 bg="#1f7a4a", fg="#ffffff", hover="#27955b").pack(side="left", padx=(0, 8))
    _dark_button(ctl_btns, "Остановить всё", act_stop_all,
                 bg="#7a2a2a", fg="#ffffff", hover="#963434").pack(side="left", padx=(0, 8))
    _dark_button(ctl_btns, "Перезапустить TG", act_restart_tg).pack(side="left", padx=(0, 8))
    _dark_button(ctl_btns, "Перезапустить DPI", act_restart_dpi).pack(side="left", padx=(0, 8))
    _dark_button(ctl_btns, "Перезапустить всё", act_restart_all).pack(side="left")

    # кнопки настроек
    def on_apply() -> None:
        apply_btn.configure(state="disabled")
        status_var.set("Применяю…")
        set_status_lbl.configure(fg=UI_MUTED)
        data = {
            "tg_port": tg_port_var.get().strip(),
            "dpi_port": dpi_port_var.get().strip(),
            "web_port": web_port_var.get().strip(),
            "delay": delay_var.get().strip(),
            "autostart": bool(autostart_var.get()),
        }

        def work() -> None:
            res = apply_settings(data)

            def done() -> None:
                try:
                    apply_btn.configure(state="normal")
                except Exception:
                    pass
                if res.get("ok"):
                    if res.get("reconnect"):
                        status_var.set(f"Применено. Новый адрес сайта: {res['reconnect']}")
                    else:
                        status_var.set(f"Применено: TG :{CUR['tg_port']}, DPI :{CUR['dpi_port']}, WEB :{CUR['web_port']}")
                    set_status_lbl.configure(fg=UI_GREEN)
                else:
                    status_var.set("Ошибка: " + str(res.get("error", "неизвестная ошибка")))
                    set_status_lbl.configure(fg=UI_RED)
            try:
                root.after(0, done)
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    apply_btn = _dark_button(set_btns, "Сохранить и применить", on_apply,
                             bg="#1f7a4a", fg="#ffffff", hover="#27955b")
    apply_btn.pack(side="left", padx=(0, 8))
    _dark_button(set_btns, "Перезапустить всё", act_restart_all).pack(side="left", padx=(0, 8))
    _dark_button(set_btns, "Остановить всё", act_stop_all,
                 bg="#7a2a2a", fg="#ffffff", hover="#963434").pack(side="left", padx=(0, 8))
    _dark_button(set_btns, "Настройки телефона…", show_phone_info).pack(side="left")

    # кнопки логов
    ttk.Checkbutton(log_top, text="Пауза", variable=pause_var).pack(side="left", padx=(0, 12))
    ttk.Checkbutton(log_top, text="Автопрокрутка", variable=autoscroll_var).pack(side="left")
    _dark_button(log_top, "Обновить логи", lambda: refresh_logs(force=True),
                 padx=10, pady=5).pack(side="right")
    _dark_button(log_top, "Скопировать", act_copy_logs, padx=10, pady=5).pack(side="right", padx=(0, 6))
    _dark_button(log_top, "Открыть папку логов", act_open_logs, padx=10, pady=5).pack(side="right", padx=(0, 6))

    # кнопки «о программе»
    _dark_button(about_btns, "Открыть GitHub", lambda: open_in_browser(REPO_URL)).pack(side="left", padx=(0, 8))
    _dark_button(about_btns, "Проверить обновления", lambda: open_in_browser(RELEASES_URL)).pack(side="left", padx=(0, 8))
    _dark_button(about_btns, "Открыть папку логов", act_open_logs).pack(side="left")

    # ---- обновление интерфейса ----
    last_log = {"tg": None, "dpi": None}

    def set_log(widget, text: str, auto_scroll: bool) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("end", text)
        widget.configure(state="disabled")
        if auto_scroll:
            widget.see("end")

    def refresh_logs(force: bool = False) -> None:
        if pause_var.get() and not force:
            return
        for key, widget in (("tg", txt_tg), ("dpi", txt_dpi)):
            text = read_tail(TG_LOG if key == "tg" else DPI_LOG)
            if force or last_log[key] != text:
                last_log[key] = text
                try:
                    set_log(widget, text, bool(autoscroll_var.get()))
                except Exception:
                    pass

    def update_card(card: dict, alive: bool, port: int, restarts: int) -> None:
        color = UI_GREEN if alive else UI_RED
        card["canvas"].itemconfigure(card["oval"], fill=color)
        card["state"].configure(text="работает" if alive else "остановлен",
                                fg=UI_TEXT if alive else UI_RED)
        card["sub"].configure(text=f"порт {port}  ·  перезапусков: {restarts}")

    def refresh() -> None:
        try:
            if not root.winfo_exists():
                return
            lan = get_lan_ip()
            secret = read_secret()
            tg_ok, dpi_ok = is_alive("tg"), is_alive("dpi")
            update_card(tg_card, tg_ok, int(CUR["tg_port"]), RESTARTS["tg"])
            update_card(dpi_card, dpi_ok, int(CUR["dpi_port"]), RESTARTS["dpi"])
            if tg_ok and dpi_ok:
                head_state.configure(text="● оба прокси работают", fg=UI_GREEN)
            elif tg_ok or dpi_ok:
                head_state.configure(text="● работает частично", fg=UI_YELLOW)
            else:
                head_state.configure(text="● прокси остановлены", fg=UI_RED)
            if secret:
                tg_info.configure(text=f"Telegram:  {lan}  ·  порт {CUR['tg_port']}  ·  secret dd{secret}")
            else:
                tg_info.configure(text="Telegram:  secret появится после старта TG-прокси")
            dpi_info.configure(text=f"Браузер:   {lan}:{CUR['dpi_port']}")
            url = site_url()
            site_info.configure(text=f"Сайт для телефона:  {url}" if url else "Сайт выключен (WEB-порт = 0)")
            tg_log_lbl.configure(text=f"Telegram — порт {CUR['tg_port']}")
            dpi_log_lbl.configure(text=f"DPI — порт {CUR['dpi_port']}")
            web_var.set(f"Сайт для телефона: {url}" if url else "Сайт выключен (WEB-порт = 0)")
            refresh_logs()
        except Exception:
            return
        try:
            root.after(1000, refresh)
        except Exception:
            pass

    def poll() -> None:
        try:
            if _panel_close_req.is_set():
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            if _panel_raise.is_set():
                _panel_raise.clear()
                try:
                    root.deiconify()
                    root.lift()
                    root.focus_force()
                except Exception:
                    pass
            root.after(200, poll)
        except Exception:
            pass

    # Закрытие крестиком = просто закрыть панель, прокси продолжают работать
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    refresh()
    poll()
    root.mainloop()


# ---------- трей ----------

def ensure_tray_deps() -> bool:
    need = []
    try:
        import pystray  # noqa: F401
    except ImportError:
        need.append("pystray")
    try:
        import PIL  # noqa: F401
    except ImportError:
        need.append("Pillow")
    if not need:
        return True
    log(f"[*] Ставлю зависимости трея: {' '.join(need)}")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", *need])
        return True
    except Exception as e:
        log(f"[!] pip install не удался: {e}")
        return False


def make_icon_image():
    try:
        from PIL import Image
        ico = _icon_path()
        if ico:
            return Image.open(ico).convert("RGBA")
    except Exception:
        pass
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([2, 2, 62, 62], fill=(25, 25, 25, 255))
    d.ellipse([8, 8, 56, 56], fill=(46, 204, 113, 255))    # TG: зелёный
    d.ellipse([22, 22, 42, 42], fill=(59, 158, 255, 255))   # DPI: синий
    return img


def run_tray() -> None:
    import pystray

    def status_text(item):
        tg = "работает" if is_alive("tg") else "ОСТАНОВЛЕН"
        dpi = "работает" if is_alive("dpi") else "ОСТАНОВЛЕН"
        return f"TG :{CUR['tg_port']} — {tg} | DPI :{CUR['dpi_port']} — {dpi}"

    def tg_text(item):
        return f"Перезапустить Telegram :{CUR['tg_port']}"

    def dpi_text(item):
        return f"Перезапустить DPI :{CUR['dpi_port']}"

    def autostart_text(item):
        return ("Автозапуск Windows: ВКЛ (выключить)"
                if autostart_enabled() else "Автозапуск Windows: выкл (включить)")

    def threaded(fn):
        def wrap(icon, item):
            threading.Thread(target=fn, daemon=True).start()
        return wrap

    def on_autostart():
        if autostart_enabled():
            remove_autostart()
        else:
            install_autostart()

    def on_exit(icon, item):
        log("[*] Останавливаю всё и выхожу...")
        _watchdog_stop.set()
        _panel_close_req.set()
        time.sleep(0.3)
        stop_all()
        remove_state()
        try:
            icon.stop()
        except Exception:
            pass

    def noop(icon, item):
        pass

    def on_open_site(icon, item):
        def work():
            if not CUR.get("web_port"):
                log("[!] сайт выключен (web_port = 0)")
                _notify(APP_NAME, "Сайт выключен (WEB-порт = 0)")
                return
            open_in_browser(f"http://127.0.0.1:{CUR['web_port']}")
        threading.Thread(target=work, daemon=True).start()

    menu = pystray.Menu(
        pystray.MenuItem("Открыть панель (обзор и настройки)",
                         threaded(show_panel), default=True),
        pystray.MenuItem(status_text, noop, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(tg_text, threaded(lambda: start_one("tg"))),
        pystray.MenuItem(dpi_text, threaded(lambda: start_one("dpi"))),
        pystray.MenuItem("Перезапустить всё", threaded(start_all)),
        pystray.MenuItem("Остановить всё", threaded(stop_all)),
        pystray.MenuItem("Запустить всё", threaded(start_all)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Настройки для телефона...", threaded(show_phone_info)),
        pystray.MenuItem("Открыть сайт (этот ПК)", on_open_site),
        pystray.MenuItem("Скопировать TG-ссылку (телефон)", threaded(copy_tg_link)),
        pystray.MenuItem("Скопировать адрес DPI (телефон)", threaded(copy_dpi_addr)),
        pystray.MenuItem("Открыть папку логов", threaded(open_logs_dir)),
        pystray.MenuItem(autostart_text, threaded(on_autostart)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход (остановить всё)", on_exit),
    )
    global TRAY_ICON
    TRAY_ICON = pystray.Icon("proxydom", make_icon_image(),
                             f"{APP_NAME} v{APP_VERSION}: TG :{CUR['tg_port']} + DPI :{CUR['dpi_port']}",
                             menu)
    TRAY_ICON.run()


def copy_tg_link() -> None:
    s = read_secret()
    if not s:
        log("[!] secret.txt пока пуст — TG-прокси ещё стартует")
        _notify(APP_NAME, "Secret ещё не готов — подожди пару секунд")
        return
    lan = get_lan_ip()
    if copy_text(f"tg://proxy?server={lan}&port={CUR['tg_port']}&secret=dd{s}"):
        log("[*] TG-ссылка для телефона скопирована")
        _notify(APP_NAME, "TG-ссылка скопирована в буфер обмена")


def copy_dpi_addr() -> None:
    if copy_text(f"{get_lan_ip()}:{CUR['dpi_port']}"):
        log("[*] адрес DPI-прокси для телефона скопирован")
        _notify(APP_NAME, "Адрес DPI скопирован в буфер обмена")


# ---------- режимы запуска ----------

def run_supervisor(with_tray: bool) -> None:
    if not acquire_lock():
        log("[!] ProxyDom уже запущен — выхожу (это окно можно закрыть)")
        return
    _watchdog_stop.clear()
    wd_thread = None
    try:
        _kill_stale_workers()
        start_all()
        start_web()
        wd_thread = threading.Thread(target=watchdog_loop, daemon=True, name="watchdog")
        wd_thread.start()
        lan = get_lan_ip()
        log("")
        log("=" * 60)
        log(f"  {APP_NAME} v{APP_VERSION} — ОБА ПРОКСИ ЗАПУЩЕНЫ (в фоне, окон у них нет):")
        log(f"  [1/3] Telegram  127.0.0.1:{CUR['tg_port']}  (телефон: {lan}:{CUR['tg_port']})")
        log(f"  [2/3] DPI proxy 127.0.0.1:{CUR['dpi_port']}  (телефон: {lan}:{CUR['dpi_port']})")
        log("  Двойной клик по иконке в трее — панель: обзор, настройки и логи.")
        if CUR.get("web_port"):
            log(f"  Сайт для телефона: {site_url()}  (тот же Wi-Fi)")
        log("=" * 60)
        if with_tray and ensure_tray_deps():
            run_tray()
        else:
            if with_tray:
                log("[!] Трей недоступен — слежу за прокси в этой консоли. Стоп: Ctrl+C")
            try:
                while not _watchdog_stop.wait(1.0):
                    pass
            except KeyboardInterrupt:
                pass
    finally:
        _watchdog_stop.set()
        stop_web()
        stop_all()
        remove_state()
        remove_lock()


def run_viewer() -> None:
    # Видимое окно-наблюдатель: показывает живые логи, закрыть можно всегда.
    lan = get_lan_ip()
    log("")
    log("=" * 60)
    log(f"  {APP_NAME} v{APP_VERSION} — это окно только для просмотра.")
    log("  Его можно закрыть в любой момент: прокси живут в фоне под иконкой в трее.")
    log(f"  [1/3] Telegram  127.0.0.1:{CUR['tg_port']}  (телефон: {lan}:{CUR['tg_port']})")
    log(f"  [2/3] DPI proxy 127.0.0.1:{CUR['dpi_port']}  (телефон: {lan}:{CUR['dpi_port']})")
    if CUR.get("web_port"):
        log(f"  Сайт для телефона: {site_url()}  (тот же Wi-Fi)")
    log("  Двойной клик по иконке в трее — панель: обзор, настройки и логи.")
    log("  Стоп всего: правый клик по трею -> Выход. Стоп этого окна: Ctrl+C")
    log("=" * 60)
    offs = {}
    for key, path in (("TG", TG_LOG), ("DPI", DPI_LOG)):
        try:
            offs[key] = os.path.getsize(path)
        except Exception:
            offs[key] = 0
        tail = read_tail(path, max_lines=15).splitlines()
        for line in tail[-15:]:
            log(f"[{key}] {line}")
    try:
        while True:
            time.sleep(0.5)
            for key, path in (("TG", TG_LOG), ("DPI", DPI_LOG)):
                try:
                    if not os.path.isfile(path):
                        continue
                    sz = os.path.getsize(path)
                    if sz < offs[key]:
                        offs[key] = 0
                    if sz > offs[key]:
                        with open(path, "rb") as f:
                            f.seek(offs[key])
                            data = f.read()
                        offs[key] = sz
                        for line in data.decode("utf-8", "replace").splitlines():
                            log(f"[{key}] {line}")
                except Exception:
                    pass
    except KeyboardInterrupt:
        log("Окно просмотра закрыто. Прокси продолжают работать в фоне.")


def main() -> None:
    ap = argparse.ArgumentParser(description=f"{APP_NAME} {APP_VERSION}: TG + DPI, трей, панель и сайт")
    ap.add_argument("--tg-port", type=int, default=None)
    ap.add_argument("--dpi-port", type=int, default=None)
    ap.add_argument("--delay", type=float, default=None)
    ap.add_argument("--web-port", type=int, default=None,
                    help="порт сайта для телефона (8899, 0 = выкл)")
    ap.add_argument("--no-tray", action="store_true", help="супервизор в этой консоли, без трея")
    ap.add_argument("--background", action="store_true",
                    help="тихо: только трей, без окна просмотра")
    ap.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--run-worker", choices=["tg", "dpi"], default=None,
                    help=argparse.SUPPRESS)
    ap.add_argument("--install-autostart", action="store_true",
                    help="прописать в автозапуск Windows и выйти")
    ap.add_argument("--remove-autostart", action="store_true",
                    help="убрать из автозапуска Windows и выйти")
    ap.add_argument("--version", action="store_true", help="показать версию и выйти")
    args = ap.parse_args()

    if args.version:
        log(f"{APP_NAME} {APP_VERSION}")
        return

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    load_settings()
    if args.tg_port is not None:
        CUR["tg_port"] = args.tg_port
    if args.dpi_port is not None:
        CUR["dpi_port"] = args.dpi_port
    if args.delay is not None:
        CUR["delay"] = args.delay
    if args.web_port is not None:
        CUR["web_port"] = args.web_port

    if args.run_worker:
        run_bundled_worker(args.run_worker)
        return

    if args.install_autostart:
        sys.exit(0 if install_autostart() else 1)
    if args.remove_autostart:
        sys.exit(0 if remove_autostart() else 1)

    frozen = bool(getattr(sys, "frozen", False))
    if not frozen:
        # В exe воркеры упакованы внутрь, файлы рядом не нужны
        missing = [p for p in (TG_SCRIPT, DPI_SCRIPT) if not os.path.isfile(p)]
        if missing:
            log("[X] Рядом должны лежать:")
            log("    1-telegram-mtproxy.py")
            log("    2-dpi-proxy.py")
            log("  Положи все три файла в одну папку.")
            sys.exit(1)

    # Супервизор: detached-процесс, pythonw, явный --no-tray
    # или упакованный exe (у windowed-exe консоли нет, вьювер ему не нужен).
    if args.detached or args.no_tray or is_pythonw() or frozen:
        run_supervisor(with_tray=not args.no_tray)
        return

    # Обычный запуск: супервизор в фон, а это окно — безопасный просмотр
    if not supervisor_running():
        try:
            spawn_supervisor()
            time.sleep(2.2)
        except Exception as e:
            log(f"[!] не смог уйти в фон ({e}) — работаю супервизором в этом окне")
            run_supervisor(with_tray=True)
            return
    if args.background:
        return  # тихо: только трей
    run_viewer()


if __name__ == "__main__":
    main()
