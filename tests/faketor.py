"""
Tor simulado para pruebas rápidas: puerto de control + SOCKS5.

Implementa lo que usa core/tor.py (PROTOCOLINFO, AUTHENTICATE, GETINFO,
ADD_ONION, DEL_ONION...). Cada ADD_ONION crea una dirección .onion falsa
que apunta al puerto local del nodo; el SOCKS5 solo conecta a esas
direcciones. Cualquier intento de conectar a una IP o a un nombre que no sea
.onion se registra en ``clearnet_attempts`` (y se rechaza): los tests
comprueban que está vacío.
"""
from __future__ import annotations

import asyncio
import base64
import os
import struct
from typing import Dict, List, Tuple


class FakeTor:
    def __init__(self):
        self.onions: Dict[str, int] = {}
        self.clearnet_attempts: List[Tuple[str, int]] = []
        self.connections = 0
        self._servers = []
        self.control_port = 0
        self.socks_port = 0

    async def start(self) -> None:
        ctl = await asyncio.start_server(self._control, "127.0.0.1", 0)
        socks = await asyncio.start_server(self._socks, "127.0.0.1", 0)
        self._servers = [ctl, socks]
        self.control_port = ctl.sockets[0].getsockname()[1]
        self.socks_port = socks.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for s in self._servers:
            s.close()

    @property
    def control(self) -> str:
        return f"127.0.0.1:{self.control_port}"

    async def _control(self, reader, writer) -> None:
        def send(*lines):
            writer.write("".join(l + "\r\n" for l in lines).encode())
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    return
                line = raw.decode().strip()
                cmd = line.split(" ", 1)[0].upper()
                if cmd == "PROTOCOLINFO":
                    send("250-PROTOCOLINFO 1", "250-AUTH METHODS=NULL",
                         '250-VERSION Tor="0.4.9.0"', "250 OK")
                elif cmd in ("AUTHENTICATE", "TAKEOWNERSHIP", "SIGNAL", "DEL_ONION"):
                    send("250 OK")
                elif cmd == "GETINFO":
                    key = line.split(" ", 1)[1]
                    if key == "status/bootstrap-phase":
                        send('250-status/bootstrap-phase=NOTICE BOOTSTRAP PROGRESS=100 '
                             'TAG=done SUMMARY="Done"', "250 OK")
                    elif key == "net/listeners/socks":
                        send(f'250-net/listeners/socks="127.0.0.1:{self.socks_port}"', "250 OK")
                    else:
                        send(f"552 Unrecognized key \"{key}\"")
                elif cmd == "ADD_ONION":
                    target = int(line.rsplit(",127.0.0.1:", 1)[1])
                    sid = base64.b32encode(os.urandom(35)).decode().lower()[:56]
                    self.onions[sid] = target
                    send(f"250-ServiceID={sid}", "250 OK")
                else:
                    send("510 Unrecognized command")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def _socks(self, reader, writer) -> None:
        try:
            ver, n = await reader.readexactly(2)
            methods = await reader.readexactly(n)
            method = 2 if 2 in methods else 0
            writer.write(bytes([5, method]))
            if method == 2:
                await reader.readexactly(1)
                ulen = (await reader.readexactly(1))[0]
                await reader.readexactly(ulen)
                plen = (await reader.readexactly(1))[0]
                await reader.readexactly(plen)
                writer.write(b"\x01\x00")
            head = await reader.readexactly(4)
            atyp = head[3]
            if atyp == 3:
                host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            elif atyp == 1:
                host = ".".join(str(b) for b in await reader.readexactly(4))
            else:
                host = (await reader.readexactly(16)).hex()
            (port,) = struct.unpack(">H", await reader.readexactly(2))
            sid = host[:-6] if host.endswith(".onion") else None
            if sid is None or sid not in self.onions:
                if sid is None:
                    self.clearnet_attempts.append((host, port))
                writer.write(b"\x05\x04\x00\x01" + b"\0" * 6)
                await writer.drain()
                writer.close()
                return
            up_r, up_w = await asyncio.open_connection("127.0.0.1", self.onions[sid])
            writer.write(b"\x05\x00\x00\x01" + b"\0" * 6)
            await writer.drain()
            self.connections += 1

            async def pipe(r, w):
                try:
                    while True:
                        data = await r.read(65536)
                        if not data:
                            break
                        w.write(data)
                        await w.drain()
                except (ConnectionError, asyncio.CancelledError):
                    pass
                finally:
                    try:
                        w.close()
                    except Exception:
                        pass
            await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))
        except (ConnectionError, asyncio.IncompleteReadError):
            try:
                writer.close()
            except Exception:
                pass
