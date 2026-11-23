"""
Nodo de Katphi Net sin interfaz.

Sirve para montar las "puertas" comunitarias de la red (arranque + DHT +
buzones + relay) en un servidor y, si el módulo de Katphi TV está
disponible, para repetir una sala (aporta subida como super-peer) o emitir
desde un servidor.

    python tools/katnet_node.py --port 47100
    python tools/katnet_node.py --seed <ID de sala>
    python tools/katnet_node.py --broadcast "Mi sala" --rtmp-host 0.0.0.0

(o ``python -m katnet.headless ...`` desde la raíz de katphi-net).
"""
from __future__ import annotations

from katnet._tr import tr
import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from .config import Settings
from .identity import b32
from .node import NetNode


def tv_feature(**kw):
    """El módulo de TV, si está instalado junto al nodo (katnet_tv)."""
    try:
        from katnet_tv.core.service import TVFeature
    except ImportError:
        return None
    return TVFeature(**kw)


def groupdir_feature():
    """Directorio de grupos públicos de Katphi Chat, sin bóveda ni mensajería:
    una puerta lo guarda y lo reparte para que el buscador no empiece vacío."""
    try:
        from katnet_chat.core.groupdir import GroupDirectory
    except ImportError:
        return None
    from .feature import Feature

    class GroupDirFeature(Feature):
        name = "groupdir"

        def attach(self, node) -> None:
            super().attach(node)
            self.directory = GroupDirectory(node.host, node.pubsub)

        async def start(self) -> None:
            self.directory.start()

        async def stop(self) -> None:
            self.directory.stop()

        def status(self) -> dict:
            return {"public_groups": len({g for g, _ in self.directory.entries})}

    return GroupDirFeature()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=tr("Nodo de Katphi Net sin interfaz"))
    p.add_argument("--data", type=Path, default=Path("./katnet_data"),
                   help=tr("carpeta de datos (claves, peers, ajustes)"))
    p.add_argument("--network", choices=("tor", "clear"), default="tor",
                   help=tr("tor (por defecto: nadie conoce la IP de nadie) o clear (TCP directo)"))
    p.add_argument("--tor-binary", default="", help=tr("ruta del binario tor"))
    p.add_argument("--tor-control", default="", help=tr("host:puerto de control de un Tor ya en marcha"))
    p.add_argument("--port", type=int, default=47100,
                   help=tr("puerto P2P (en Tor, puerto virtual del servicio onion)"))
    p.add_argument("--host", default="0.0.0.0", help=tr("dirección de escucha P2P"))
    p.add_argument("--bootstrap", action="append", default=None,
                   help=tr("nodo de arranque (host:puerto o id@host:puerto); repetible"))
    p.add_argument("--no-default-bootstrap", action="store_true",
                   help=tr("no usar los nodos de arranque por defecto"))
    p.add_argument("--upload", type=int, default=0, help=tr("límite de subida en kbps (0 = sin límite)"))
    p.add_argument("--no-relay", action="store_true", help=tr("no hacer de relay"))
    p.add_argument("--no-upnp", action="store_true")
    p.add_argument("--no-lan", action="store_true")
    p.add_argument("--super-peer", choices=("auto", "on", "off"), default="auto")
    p.add_argument("--seed", action="append", default=[], metavar=tr("SALA"),
                   help=tr("repetir una sala (unirse a su malla y aportar subida)"))
    p.add_argument("--quality", default="src", choices=("src", "low"))
    p.add_argument("--broadcast", metavar=tr("TÍTULO"), help=tr("crear/usar una sala y aceptar OBS"))
    p.add_argument("--category", default="other")
    p.add_argument("--rtmp-host", default="127.0.0.1")
    p.add_argument("--rtmp-port", type=int, default=1935)
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


async def run(args) -> None:
    args.data.mkdir(parents=True, exist_ok=True)
    s = Settings.load(args.data)
    s.listen_host, s.listen_port = args.host, args.port
    s.network = args.network
    s.tor_binary, s.tor_control = args.tor_binary, args.tor_control
    # Una puerta de entrada necesita una dirección estable
    s.persistent_identity = True
    s.upload_kbps = args.upload
    s.relay_enabled = not args.no_relay
    s.upnp = not args.no_upnp
    s.lan_discovery = not args.no_lan
    s.super_peer = args.super_peer
    s.rtmp_host, s.rtmp_port = args.rtmp_host, args.rtmp_port
    if args.no_default_bootstrap:
        s.dns_seeds = []
    s.use_default_bootstrap = not args.no_default_bootstrap
    if args.bootstrap:
        s.bootstrap = list(args.bootstrap)
    s.save()
    tv = tv_feature(enable_rtmp=bool(args.broadcast), enable_http=False)
    if tv is None and (args.seed or args.broadcast):
        sys.exit(tr("--seed y --broadcast necesitan el módulo de Katphi TV (katnet_tv)"))
    gdir = groupdir_feature()
    node = NetNode(args.data, s, features=[f for f in (tv, gdir) if f is not None])
    await node.start()
    print(tr("Nodo {value}", value=b32(node.host.peer_id)))
    if node.tor_mode:
        print(tr("Conectando a Tor…"))
        while node.host.onion_addr is None:
            if node.tor.state == "error":
                print(tr("Error de Tor: {error}", error=node.tor.error))
                await node.stop()
                return
            await asyncio.sleep(1)
        host_port = node.host.onion_addr[len("onion:"):]
        print(tr("Para usarlo como arranque:  {value}@{host_port}", value=b32(node.host.peer_id), host_port=host_port))
    else:
        print(tr("Para usarlo como arranque:  {value}@<IP pública>:{listen_port}", value=b32(node.host.peer_id), listen_port=node.host.listen_port))
    for room_id in args.seed:
        info = await node.watch(room_id, args.quality)
        print(tr("Repitiendo la sala {value} ({value2})", value=info['room_id'][:8], value2=info['rendition']))
    if args.broadcast:
        room = next((r for r in node.rooms.values() if r.title == args.broadcast), None)
        room_id = room.room_id if room else node.create_room(args.broadcast, args.category)["room_id"]
        info = await node.start_broadcast(room_id)
        print(tr("Sala {room_id}", room_id=room_id))
        print(tr("OBS → Servidor: {value}   Clave: {value2}", value=info['rtmp_url'], value2=info['stream_key']))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 60)
            except asyncio.TimeoutError:
                st = node.status()
                logging.info(tr("conexiones=%s dht=%s alcanzable=%s relay=%s salas=%s grupos=%s perfiles=%s "
                             "↓%skbps ↑%skbps"),
                             st["connections"], st["dht_peers"], st["reachable"],
                             st["relay_circuits"], st.get("rooms_online", "-"),
                             st.get("public_groups", "-"), len(node.profiles.profiles),
                             st["rx_kbps"], st["tx_kbps"])
    finally:
        await node.stop()


def main(argv=None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main(sys.argv[1:])
