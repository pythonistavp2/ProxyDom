#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ============================================================================
# ProxyDom v1.1.0 — [2/3] DPI BYPASS PROXY :8888 (HTTP + SOCKS5, TCP-фрагментация TLS)
# Что это: обход DPI для YouTube / Discord / GoogleVideo в браузере.
#          Без DNS, без WinDivert, без прав администратора.
# Порт: 8888 (HTTP-прокси и SOCKS5 на одном порту).
# Запуск: отдельно:  python 2-dpi-proxy.py
#          вместе:   python 0-start-all-tray.py  (сидит в трее)
# Ограничение: везёт TCP. Голос Discord (UDP) через него не идёт.
# ============================================================================
"""
Домашний обход без DNS и без WinDivert.
Запуск на ПК:  python 2-dpi-proxy.py
  - слушает 0.0.0.0:8888 (HTTP-прокси + SOCKS5 на одном порту)
  - режет TLS ClientHello на куски с микрозадержкой (аналог zapret multisplit),
    DPI не узнаёт SNI и пропускает youtube / discord / googlevideo по TCP.
  - ПК: прописать прокси 127.0.0.1:8888
  - Телефон в том же Wi-Fi: прокси вручную = LAN_IP ПК : 8888
Только стандартная библиотека, без прав администратора.
Ограничение честно: HTTP/SOCKS везут TCP. Текст/видео работают.
Голос Discord и QUIC это UDP - через такой прокси не идут, в браузере
они сами падают в TCP-режим, в нативных приложениях голос может молчать.
Для голоса нужен WinDivert (zapret) или VPN.
"""
from __future__ import annotations

import argparse
import os
import select
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

try:
    # Консоль Windows часто в cp1251 и падает на символах вне её.
    if getattr(sys.stdout, "reconfigure", None):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if getattr(sys.stderr, "reconfigure", None):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BUF = 64 * 1024
TIMEOUT = 15.0
IDLE_TIMEOUT = 60.0


def read_version() -> str:
    if getattr(sys, "frozen", False):
        bases = [os.path.dirname(os.path.abspath(sys.executable))]
    else:
        bases = [os.path.dirname(os.path.abspath(__file__))]
    mp = getattr(sys, "_MEIPASS", None)
    if mp:
        bases.insert(0, str(mp))
    for base in bases:
        try:
            with open(os.path.join(base, "VERSION"), "r", encoding="utf-8") as f:
                v = f.read().strip()
            if v:
                return v
        except OSError:
            continue
    return "1.1.0"


VERSION = read_version()


def log(*a):
    try:
        print(*a, flush=True)
    except Exception:
        pass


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


def tune_socket(sock: socket.socket) -> None:
    """Отключаем алгоритм Нейгла: прокси должен пересылать мелкие куски сразу."""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


def send_fragmented(sock: socket.socket, data: bytes, delay: float) -> None:
    """Режем ClientHello: 1 байт + кусок до 512 + остаток, с паузой."""
    if not data:
        return
    parts = []
    if len(data) > 1:
        parts.append(data[:1])
        if len(data) > 512:
            parts.append(data[1:512])
            parts.append(data[512:])
        else:
            parts.append(data[1:])
    else:
        parts.append(data)
    for i, p in enumerate(parts):
        if not p:
            continue
        sock.sendall(p)
        if delay > 0 and i < len(parts) - 1:
            time.sleep(delay)


def is_tls_hello(data: bytes) -> bool:
    return len(data) >= 3 and data[0] == 0x16 and data[1] == 0x03


def pipe_direct(a: socket.socket, b: socket.socket) -> None:
    """Перекачка a -> b до EOF/таймаута, затем аккуратно закрываем полуканалы."""
    try:
        while True:
            r, _, _ = select.select([a], [], [], IDLE_TIMEOUT)
            if not r:
                break
            d = a.recv(BUF)
            if not d:
                break
            b.sendall(d)
    except Exception:
        pass
    try:
        a.shutdown(socket.SHUT_RD)
    except Exception:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except Exception:
        pass


def relay(client: socket.socket, remote: socket.socket, delay: float,
          initial: bytes = b"", fragment_initial: bool = False) -> None:
    """Двусторонний релей.

    initial — уже прочитанные байты от клиента (их отправляем первыми).
    fragment_initial=True — если это TLS ClientHello, режем его на куски.
    """
    for s in (client, remote):
        try:
            s.settimeout(None)
        except Exception:
            pass
    tune_socket(client)
    tune_socket(remote)
    t = threading.Thread(target=pipe_direct, args=(remote, client), daemon=True)
    t.start()
    try:
        if initial:
            if fragment_initial and is_tls_hello(initial):
                send_fragmented(remote, initial, delay)
            else:
                remote.sendall(initial)
        while True:
            r, _, _ = select.select([client], [], [], IDLE_TIMEOUT)
            if not r:
                break
            d = client.recv(BUF)
            if not d:
                break
            remote.sendall(d)
    except Exception:
        pass
    finally:
        for s in (client, remote):
            try:
                s.close()
            except Exception:
                pass


def split_hostport(target: str, default_port: int) -> tuple[str, int]:
    """'host:port', '[::1]:443' или 'host' -> (host, port)."""
    target = target.strip()
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        if rest.startswith(":"):
            return host, int(rest[1:])
        return host, default_port
    if ":" in target:
        h, p = target.rsplit(":", 1)
        return h, int(p)
    return target, default_port


def _http_error(client: socket.socket, code: str) -> None:
    try:
        client.sendall(f"HTTP/1.1 {code}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("latin-1"))
    except Exception:
        pass
    try:
        client.close()
    except Exception:
        pass


def handle_http(client: socket.socket, first: bytes, delay: float) -> None:
    remote = None
    try:
        head = first
        client.settimeout(5)
        while b"\r\n\r\n" not in head and len(head) < 65536:
            d = client.recv(BUF)
            if not d:
                break
            head += d
        if b"\r\n\r\n" not in head:
            _http_error(client, "400 Bad Request")
            return
        head_part, extra = head.split(b"\r\n\r\n", 1)
        try:
            request_line = head_part.split(b"\r\n", 1)[0].decode("latin-1")
        except Exception:
            _http_error(client, "400 Bad Request")
            return
        parts = request_line.split()
        if len(parts) < 2:
            _http_error(client, "400 Bad Request")
            return
        method, target = parts[0].upper(), parts[1]

        if method == "CONNECT":
            try:
                h, p = split_hostport(target, 443)
                remote = socket.create_connection((h, p), timeout=TIMEOUT)
            except Exception:
                _http_error(client, "502 Bad Gateway")
                return
            try:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            except Exception:
                try:
                    remote.close()
                except Exception:
                    pass
                try:
                    client.close()
                except Exception:
                    pass
                return
            # Клиент может прислать ClientHello сразу вместе с CONNECT (extra).
            first_data = extra
            if not first_data:
                try:
                    client.settimeout(TIMEOUT)
                    first_data = client.recv(BUF)
                except Exception:
                    first_data = b""
            if not first_data:
                try:
                    remote.close()
                except Exception:
                    pass
                try:
                    client.close()
                except Exception:
                    pass
                return
            relay(client, remote, delay, initial=first_data, fragment_initial=True)
            return

        # обычный GET http://host/path
        if target.startswith("http://"):
            try:
                u = urlsplit(target)
                h = u.hostname or ""
                port = u.port or 80
                path = u.path or "/"
                if u.query:
                    path += "?" + u.query
                if not h:
                    raise ValueError("no host")
            except Exception:
                _http_error(client, "400 Bad Request")
                return
            try:
                remote = socket.create_connection((h, port), timeout=TIMEOUT)
            except Exception:
                _http_error(client, "502 Bad Gateway")
                return
            # переписываем абсолютный URI в относительный
            lines = head_part.split(b"\r\n")
            lines[0] = f"{method} {path} HTTP/1.1".encode("latin-1")
            new_head = b"\r\n".join(lines) + b"\r\n\r\n" + extra
            try:
                remote.sendall(new_head)
            except Exception:
                _http_error(client, "502 Bad Gateway")
                return
            relay(client, remote, 0)
            return

        _http_error(client, "400 Bad Request")
    except Exception:
        for s in (client, remote):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass


class _Reader:
    """Буферизованное чтение из сокета: не теряет байты, пришедшие «вперёд»."""

    def __init__(self, sock: socket.socket, buf: bytes = b""):
        self.sock = sock
        self.buf = bytearray(buf)

    def read(self, n: int) -> bytes:
        while len(self.buf) < n:
            d = self.sock.recv(BUF)
            if not d:
                raise ConnectionError("eof")
            self.buf.extend(d)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def _socks_reply(client: socket.socket, rep: int) -> None:
    try:
        client.sendall(bytes([0x05, rep, 0x00, 0x01, 0, 0, 0, 0, 0, 0]))
    except Exception:
        pass


def handle_socks5(client: socket.socket, first: bytes, delay: float) -> None:
    remote = None
    try:
        client.settimeout(TIMEOUT)
        r = _Reader(client, first)
        ver, nmethods = r.read(2)
        if ver != 5:
            client.close()
            return
        r.read(nmethods)
        client.sendall(b"\x05\x00")  # no auth
        req = r.read(4)             # VER CMD RSV ATYP
        ver, cmd, _, atyp = req[0], req[1], req[2], req[3]
        if ver != 5 or cmd != 1:    # поддерживаем только CONNECT
            _socks_reply(client, 0x07)
            try:
                client.close()
            except Exception:
                pass
            return
        if atyp == 1:               # IPv4
            host = socket.inet_ntoa(r.read(4))
        elif atyp == 3:             # domain
            ln = r.read(1)[0]
            host = r.read(ln).decode("utf-8", "replace")
        elif atyp == 4:             # IPv6
            host = socket.inet_ntop(socket.AF_INET6, r.read(16))
        else:
            _socks_reply(client, 0x08)
            try:
                client.close()
            except Exception:
                pass
            return
        port = int.from_bytes(r.read(2), "big")
        leftover = r.take()         # данные, пришедшие сразу после запроса
        try:
            remote = socket.create_connection((host, port), timeout=TIMEOUT)
        except Exception:
            _socks_reply(client, 0x05)
            try:
                client.close()
            except Exception:
                pass
            return
        try:
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        except Exception:
            try:
                remote.close()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
            return
        relay(client, remote, delay if port in (443, 8443) else 0,
              initial=leftover, fragment_initial=True)
    except Exception:
        for s in (client, remote):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass


def handle_client(conn: socket.socket, delay: float) -> None:
    try:
        conn.settimeout(5)
        first = conn.recv(4096)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return
    if not first:
        try:
            conn.close()
        except Exception:
            pass
        return
    try:
        if first[0] == 0x05:
            handle_socks5(conn, first, delay)
        else:
            handle_http(conn, first, delay)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def main() -> None:
    ap = argparse.ArgumentParser(description="Домашний прокси для ПК и телефона (HTTP+SOCKS5, TCP-фрагментация TLS)")
    ap.add_argument("--port", type=int, default=8888)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--delay", type=float, default=0.005, help="пауза между кусками ClientHello, сек (0.002-0.02)")
    args = ap.parse_args()
    if os.name == "nt" and not getattr(sys, "frozen", False):  # подпись окна в панели задач
        try:
            os.system(f"title [2/3] ProxyDom DPI Proxy :{args.port}")
        except Exception:
            pass

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((args.host, args.port))
    except OSError as e:
        log(f"[X] Порт {args.port} занят: {e}")
        sys.exit(1)
    srv.listen(100)
    lan = get_lan_ip()
    log("")
    log("=" * 60)
    log(f"  ProxyDom v{VERSION} — DPI-прокси запущен")
    log(f"  Слушаю: {args.host}:{args.port}  (HTTP + SOCKS5, задержка {args.delay} с)")
    log("")
    log(f"  ПК:        127.0.0.1:{args.port}")
    log(f"  ТЕЛЕФОН:   {lan}:{args.port}  (тот же Wi-Fi!)")
    log("")
    log("  ПК Windows: Параметры -> Сеть и Интернет -> Прокси ->")
    log(f"              вручную HTTP+S/HTTPS 127.0.0.1:{args.port}")
    log("  Android: Wi-Fi -> долгая тап по сети -> Прокси вручную ->")
    log(f"           имя {lan} порт {args.port}")
    log("  iPhone: Wi-Fi -> (i) сети -> Прокси вручную ->")
    log(f"          сервер {lan} порт {args.port}")
    log("  Telegram Desktop: Настройки -> Продвинутые -> Тип соединения ->")
    log(f"              SOCKS5/HTTP 127.0.0.1:{args.port}")
    log("")
    log("  Если YouTube долго стартует - это QUIC/UDP мимо прокси,")
    log("  браузер сам упадёт в TCP. Можно отключить QUIC в chrome://flags.")
    log("  Голос Discord (UDP) через прокси не идёт - это ограничение метода,")
    log("  текст/видео идут. Для голоса нужен zapret/WinDivert.")
    log("  Стоп: Ctrl+C")
    log("=" * 60)
    try:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            threading.Thread(target=handle_client, args=(conn, args.delay), daemon=True).start()
    except KeyboardInterrupt:
        log("\nОстановлено.")
    finally:
        try:
            srv.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
