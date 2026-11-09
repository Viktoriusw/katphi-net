"""Reproductor de Katphi TV con libmpv (los decodificadores del sistema).

Los builds oficiales de Katphi no traen H.264 en QtMultimedia, así que en
Linux el reproductor usa libmpv a través de native_player del navegador. Este
test necesita pantalla (libmpv dibuja con OpenGL), libmpv y ffmpeg: emite con
ffmpeg y comprueba que libmpv avanza por el directo sin cortes."""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qtplugins as qp  # noqa: E402

if not sys.platform.startswith("linux"):
    pytest.skip("libmpv solo se usa en Linux", allow_module_level=True)
if os.environ.get("QT_QPA_PLATFORM", "") == "offscreen" or not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    pytest.skip("hace falta pantalla para OpenGL", allow_module_level=True)
if not qp.have_browser():
    pytest.skip("katphi-browser no encontrado (define KATPHI_BROWSER_DIR)", allow_module_level=True)
qp.setup_paths()
try:
    import native_player  # noqa: E402
except Exception:
    pytest.skip("native_player no disponible (Katphi < 3.6)", allow_module_level=True)
if not native_player.is_available()[0]:
    pytest.skip("libmpv no instalada", allow_module_level=True)

FFMPEG = shutil.which("ffmpeg")


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg no instalado")
def test_reproductor_libmpv(tmp_path, monkeypatch):
    data = tmp_path / "Katphi" / "katnet"
    data.mkdir(parents=True)
    (data / "settings.json").write_text(json.dumps({
        "network": "clear", "bootstrap": [], "dns_seeds": [], "upnp": False, "lan_discovery": False,
        "listen_port": 0, "rtmp_port": 0, "low_quality": False}))
    qp.use_data_dir(monkeypatch, data)
    monkeypatch.delenv("KATNET_PLAYER", raising=False)
    qp.app()
    browser = qp.fake_browser()
    mod, plugin = qp.load_plugin("katphi_tv", browser)
    ff = None
    try:
        assert qp.pump(20, lambda: plugin.bridge.ready)
        res = {}
        plugin.bridge.call("create_room", "Sala mpv", "gaming", "es", False, [],
                           on_done=lambda r: res.setdefault("room", r))
        assert qp.pump(10, lambda: "room" in res)
        rid, key = res["room"]["room_id"], res["room"]["stream_key"]
        plugin.bridge.call("start_broadcast", rid)
        assert qp.pump(10, lambda: rid in (plugin.bridge.last_status.get("broadcasts") or {}))
        rtmp = plugin.bridge.last_status["rtmp_url"]
        ff = subprocess.Popen([FFMPEG, "-loglevel", "error", "-re", "-f", "lavfi", "-i",
                               "testsrc2=size=640x360:rate=30", "-f", "lavfi", "-i",
                               "sine=frequency=440:sample_rate=48000", "-t", "40", "-c:v", "libx264",
                               "-preset", "veryfast", "-g", "60", "-c:a", "aac", "-f", "flv",
                               f"{rtmp}/{key}"])
        plugin.open_player(rid, "Sala mpv", True)
        win = plugin.players[rid]
        assert win.mpv is not None and win.player is None
        positions, errors = [], []
        win.mpv.positionChanged.connect(positions.append)
        win.mpv.errorOccurred.connect(errors.append)
        # Más de 6 s de directo seguido
        assert qp.pump(45, lambda: positions and max(positions) - min(positions) > 6), (positions[-3:], errors)
        assert win.state_lbl.text() == "En directo"
        win.close()
        assert rid not in plugin.players
    finally:
        if ff:
            ff.kill()
        plugin.shutdown()


def _playlist_servers():
    """Servidor local que entrega una lista como si fuera el vídeo, y el del
    «atacante», que anota quién llega a conectarle."""
    hits = []

    def serve(ip, handler):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((ip, 0))
        srv.listen(8)

        def loop():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                try:
                    handler(c)
                finally:
                    c.close()
        threading.Thread(target=loop, daemon=True).start()
        return srv, srv.getsockname()[1]

    def attacker(c):
        hits.append(c.recv(4096).split(b"\r\n")[0])
        c.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    atk, atk_port = serve("127.0.0.2", attacker)
    body = f"#EXTM3U\n#EXTINF:-1,x\nhttp://127.0.0.2:{atk_port}/fuga.mp4\n".encode()

    def local(c):
        c.recv(4096)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nCache-Control: no-store\r\n"
                  b"Connection: close\r\n\r\n" + body)
    srv, port = serve("127.0.0.1", local)
    return hits, f"http://127.0.0.1:{port}/T/live/S/src.mp4", (srv, atk)


def _play(mpv, url, parent, seconds, cond=lambda: False):
    from PySide6.QtWidgets import QVBoxLayout
    QVBoxLayout(parent).addWidget(mpv.widget())
    parent.resize(320, 180)
    parent.show()
    mpv.play(url)
    qp.pump(seconds, cond)
    mpv.shutdown()
    parent.close()


def test_libmpv_restringido_no_sale_de_tor(tmp_path, monkeypatch):
    """Segunda barrera, por sí sola: aunque un flujo sin validar llegara a libmpv,
    no abre ninguna otra conexión ni lanza yt-dlp."""
    from PySide6.QtWidgets import QWidget
    from katnet_tv.ui.player import _make_mpv
    monkeypatch.delenv("KATNET_PLAYER", raising=False)
    qp.app()
    # Control: con las opciones de serie la fuga existe (el test sabe detectarla)
    hits, url, socks = _playlist_servers()
    parent = QWidget()
    raw = native_player._MpvBackend(parent)
    raw._set("keep-open", "no")
    _play(raw, url, parent, 10, lambda: bool(hits))
    assert hits, "el control no reproduce la fuga: este test ya no prueba nada"
    for s in socks:
        s.close()
    # Con yt-dlp instalado (aquí, uno que deja rastro) y las restricciones del plugin
    log = tmp_path / "ytdlp.log"
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "yt-dlp").write_text(f"#!/bin/sh\necho \"$@\" >> '{log}'\nexit 1\n")
    (shim / "yt-dlp").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    assert native_player.accepts_page_urls()
    hits, url, socks = _playlist_servers()
    parent = QWidget()
    mpv = _make_mpv(parent)
    assert mpv is not None
    assert native_player.accepts_page_urls()        # el navegador sigue como estaba
    _play(mpv, url, parent, 8)
    assert hits == []
    assert not log.exists()
    for s in socks:
        s.close()
