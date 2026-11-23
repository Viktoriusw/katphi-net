"""Katphi Net Plus: el nodo recibe el estado del navegador y cada módulo aplica
sus límites (archivos de hasta 100 MB y emisión hasta 720p sin Plus)."""

import asyncio
import os
import sys
import types
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katnet.config import Settings  # noqa: E402
from katnet.identity import KeyPair, b64  # noqa: E402
from katnet.plus import (FREE_MAX_BROADCAST_HEIGHT, FREE_MAX_FILE_BYTES,  # noqa: E402
                         PlusRequired, PlusUnverified)
from katnet_tv.core.service import Broadcast, OwnedRoom  # noqa: E402
from nodes import make_node  # noqa: E402
from plus_tickets import TicketServer, install  # noqa: E402


def settings(**kw):
    return Settings(network="clear", listen_host="127.0.0.1", listen_port=0, upnp=False,
                    lan_discovery=False, bootstrap=[], dns_seeds=[], rtmp_port=0,
                    low_quality=False, upload_kbps=0, **kw)


def node(tmp_path):
    return make_node(tmp_path / "n", settings(files_dir=str(tmp_path / "dl")),
                     enable_rtmp=False, enable_http=False)


def test_estado_plus_y_limites_por_modulo(tmp_path):
    n = node(tmp_path)
    files, tv = n.feature("files"), n.feature("tv")
    assert n.plus is False and n.status()["plus"] is False
    assert files.files.max_share_size == FREE_MAX_FILE_BYTES
    assert tv.max_broadcast_height() == FREE_MAX_BROADCAST_HEIGHT

    events = []
    n.listeners.append(lambda ev, data: events.append(ev))
    assert n.set_plus(True) is True
    assert n.status()["plus"] is True and "status" in events
    assert files.files.max_share_size is None
    assert tv.max_broadcast_height() is None

    n.set_plus(False)
    assert files.files.max_share_size == FREE_MAX_FILE_BYTES


def test_archivo_grande_necesita_plus(tmp_path, monkeypatch):
    server = install(monkeypatch, TicketServer())
    n = node(tmp_path)
    files = n.feature("files").files
    big = tmp_path / "grande.bin"
    with open(big, "wb") as f:
        f.truncate(FREE_MAX_FILE_BYTES + 1)
    small = tmp_path / "pequeno.txt"
    small.write_text("hola")

    async def main():
        with pytest.raises(PlusRequired) as e:
            await files.offer_from_path(str(big))
        assert "Katphi Net Plus" in str(e.value) and "100 MB" in str(e.value)
        assert (await files.offer_from_path(str(small)))["size"] == 4
        n.set_plus(True)
        # Con Plus hace falta además el ticket firmado (si no, los demás la rechazarían)
        with pytest.raises(PlusUnverified):
            await files.offer_from_path(str(big))
        n.add_plus_tickets({b64(n.user_key.public): server.issue(n.user_key.public)})
        offer = await files.offer_from_path(str(big))
        assert offer["size"] == FREE_MAX_FILE_BYTES + 1 and "plus" in offer

    asyncio.run(main())


class FakeTV:
    """Lo que Broadcast usa de TVFeature."""

    def __init__(self, plus):
        self.plus = plus
        self.node = SimpleNamespace(plus=plus, plus_ticket=lambda key, at=None: None)
        self.events = []
        self.settings = SimpleNamespace(chunk_ms=1000, low_quality=False, low_quality_height=480,
                                        low_quality_kbps=900)

    def max_broadcast_height(self, room_key=None):
        return None if self.plus else FREE_MAX_BROADCAST_HEIGHT

    def emit(self, event, data):
        self.events.append((event, data))

    def rtmp_url(self):
        return "rtmp://127.0.0.1/live"

    def viewer_count(self, _room):
        return 0


class FakeSwarm:
    sid = b"s" * 16

    def __init__(self):
        self.init = None
        self.pieces = []

    def set_init(self, rec):
        self.init = rec

    def add_local_piece(self, piece):
        self.pieces.append(piece)

    def bitrate_kbps(self):
        return 0

    def info(self):
        return {}


def init_of(height):
    return SimpleNamespace(iv=0, data=b"init", codecs="avc1", video=SimpleNamespace(width=height * 16 // 9,
                                                                                     height=height))


@pytest.mark.parametrize("plus,height,publicado", [
    (False, 720, True), (False, 1080, False), (True, 1080, True)])
def test_emision_hd_necesita_plus(plus, height, publicado):
    tv = FakeTV(plus)
    bc = Broadcast(tv, OwnedRoom(KeyPair(), "sala"))
    bc.src = FakeSwarm()
    bc.state = "live"           # sin tareas de anuncio en el test
    bc.new_session()
    bc._on_init(init_of(height))
    assert (bc.src.init is not None) is publicado
    assert bc.source_rejected is (not publicado)
    info = bc.info()
    if publicado:
        assert info["notice"] == ""
    else:
        assert "720p" in info["notice"] and "Katphi Net Plus" in info["notice"]
        # las piezas de vídeo no permitido no se publican
        bc._on_piece(SimpleNamespace(pn=0, iv=0), b"x")
        assert bc.src.pieces == []
        # OBS reconecta a 720p: se publica
        bc.publishing = False
        bc.new_session()
        bc._on_init(init_of(720))
        assert bc.src.init is not None and bc.notice == ""


def test_licencia_del_navegador(monkeypatch):
    from katnet.ui import plus_watch

    monkeypatch.delenv("KATPHI_DEV", raising=False)
    lic = SimpleNamespace(is_licensed=True, expires_at=None)
    bi = SimpleNamespace(current_user=object(), access_token="t", plugin_licenses={"katphi_net_plus": lic})
    monkeypatch.setitem(sys.modules, "backend_integration", types.SimpleNamespace(backend_integration=bi))
    assert plus_watch.browser_has_plus() is True
    lic.expires_at = "2000-01-01T00:00:00"
    assert plus_watch.browser_has_plus() is False
    lic.expires_at = "2999-01-01T00:00:00+00:00"
    assert plus_watch.browser_has_plus() is True
    bi.access_token = None                      # sesión cerrada
    assert plus_watch.browser_has_plus() is False
    bi.access_token = "t"
    bi.plugin_licenses = {}
    assert plus_watch.browser_has_plus() is False
    # Modo desarrollo: se puede forzar desde el código fuente
    monkeypatch.setenv("KATPHI_DEV", "1")
    monkeypatch.setenv("KATNET_PLUS", "1")
    assert plus_watch.browser_has_plus() is True
