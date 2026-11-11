"""Los tres ZIP de la tienda son independientes: se instalan en una carpeta
de plugins aislada (sin este repositorio en sys.path), se cargan como lo hace
el navegador, comparten un único nodo y sobreviven a que se desinstale uno
(el gestor de plugins purga sus módulos de sys.modules)."""

import os
import subprocess
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402

import qtplugins as qp  # noqa: E402

ROOT = qp.ROOT
sys.path.insert(0, os.path.join(ROOT, "tools"))
import package_plugins  # noqa: E402

PRODUCTS = package_plugins.PRODUCTS


def test_zips_llevan_solo_su_producto():
    for path in package_plugins.main():
        pid = os.path.basename(path).rsplit("-", 1)[0]
        names = zipfile.ZipFile(path).namelist()
        tops = {n.split("/")[1] for n in names if n.count("/") >= 1}
        assert all(n.startswith(pid + "/") for n in names)
        assert {"plugin.py", "plugin_info.json", "assets", "katnet", PRODUCTS[pid]} <= tops
        others = set(PRODUCTS.values()) - {PRODUCTS[pid]}
        assert not tops & others, f"{pid} incluye código de otro plugin"
        assert not any(n.endswith(".pyc") or "__pycache__" in n for n in names)


SCRIPT = r'''
import importlib.util, json, os, sys, time
from pathlib import Path
os.environ["QT_QPA_PLATFORM"] = "offscreen"
browser, plugins_dir, data = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
sys.path.insert(0, browser)
from PySide6.QtCore import QEventLoop
from PySide6.QtWidgets import QApplication, QMainWindow, QToolBar
app = QApplication([])

def pump(sec, cond):
    t0 = time.time()
    while time.time() - t0 < sec:
        app.processEvents(QEventLoop.AllEvents, 30)
        time.sleep(0.01)
        if cond():
            return True
    return cond()

class Browser(QMainWindow):
    def __init__(self):
        super().__init__()
        self.side_strip = QToolBar()

def load(pid):
    path = plugins_dir / pid / "plugin.py"
    sys.path.insert(0, str(path.parent))         # como UnifiedPluginManager.load_plugin
    spec = importlib.util.spec_from_file_location(f"plugins.{pid}.plugin", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert mod.initialize_plugin()
    inst = mod.get_plugin_instance()
    assert inst.initialize(b)
    b.side_strip.addAction(inst.get_sidebar_action())
    return mod, inst

def unload(pid, mod):                            # como UnifiedPluginManager.unload_plugin
    mod.get_plugin_instance().shutdown()
    root = (plugins_dir / pid).resolve()
    sys.modules.pop(f"plugins.{pid}.plugin", None)
    for name, m in list(sys.modules.items()):
        f = getattr(m, "__file__", None) if m is not None else None
        if f and root in Path(f).resolve().parents:
            sys.modules.pop(name, None)
    for e in list(sys.path):
        if e and Path(e).resolve() == root:
            sys.path.remove(e)

'''

# Falla si el repositorio (y no los plugins instalados) está en sys.path
GUARD = r'''
for mod in ("katnet", "katnet_tv", "katnet_chat", "katnet_files"):
    try:
        __import__(mod)
    except ImportError:
        continue
    raise SystemExit(f"{mod} importable sin instalar ningún plugin")
'''

STEPS = r'''
(data / "settings.json").write_text(json.dumps({"network": "clear", "bootstrap": [], "dns_seeds": [],
    "upnp": False, "lan_discovery": False, "listen_port": 0, "rtmp_port": 0, "low_quality": False,
    "listen_host": "127.0.0.1"}))
b = Browser()
m_tv, tv = load("katphi_tv")
import katnet.config as cfg, katnet.node as nodemod
cfg.default_data_dir = nodemod.default_data_dir = lambda: data
assert str(plugins_dir / "katphi_tv") in sys.modules["katnet"].__file__
m_chat, chat = load("katphi_chat")
m_files, files = load("katphi_files")
rt = tv.runtime
assert chat.runtime is rt and files.runtime is rt
br = rt.bridge
assert pump(20, lambda: br.ready and br.features == ["tv", "chat", "files"]), br.features
rt.open("chat")
assert list(rt.window.pages) == ["tv", "chat", "vault", "files", "search", "network", "settings"]
node = br.node

# Se desinstala Katphi TV, cuyo katnet era el cargado: el resto sigue igual
unload("katphi_tv", m_tv)
assert "katnet" not in sys.modules
assert pump(10, lambda: br.features == ["chat", "files"]), br.features
assert br.node is node and list(rt.window.pages) == ["chat", "vault", "files", "search", "network", "settings"]
res = {}
br.call("vault_create", "contraseña larga", 128, "", on_done=lambda r: res.setdefault("v", r),
        on_error=lambda e: res.setdefault("e", e))
assert pump(20, lambda: res), res
assert res.get("v", {}).get("unlocked"), res
gate = rt.window.pages["chat"]
assert pump(10, lambda: gate.currentWidget() is gate.inner)
rt.window.show_page("files")                     # importa módulos de nuevo (otra copia de katnet)
br.call("files_info", on_done=lambda r: res.setdefault("f", r))
assert pump(10, lambda: "f" in res) and res["f"]["chat"] is True

# Se vuelve a instalar Katphi TV con todo en marcha
m_tv, tv = load("katphi_tv")
assert tv.runtime is rt
assert pump(10, lambda: br.features == ["chat", "files", "tv"]), br.features
assert br.node is node
unload("katphi_files", m_files)
unload("katphi_chat", m_chat)
assert pump(10, lambda: br.features == ["tv"])
unload("katphi_tv", m_tv)
assert not hasattr(sys, "_katnet_runtime")
print("OK")
'''


@pytest.mark.skipif(not qp.have_browser(), reason="katphi-browser no encontrado")
def test_zips_instalados_juntos_y_por_separado(tmp_path):
    pytest.importorskip("PySide6.QtWidgets")
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    for path in package_plugins.main():
        zipfile.ZipFile(path).extractall(plugins_dir)
    (tmp_path / "katnet_probe_guard.py").write_text(GUARD)
    script = tmp_path / "run.py"
    script.write_text(SCRIPT + GUARD + STEPS)
    data = tmp_path / "data"
    data.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["HOME"] = str(tmp_path)
    r = subprocess.run([sys.executable, "-P", str(script), qp.BROWSER, str(plugins_dir), str(data)],
                       cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-3000:] + r.stderr[-6000:]


MIXED = r'''
(data / "settings.json").write_text(json.dumps({"network": "clear", "bootstrap": [], "dns_seeds": [],
    "upnp": False, "lan_discovery": False, "listen_port": 0, "rtmp_port": 0, "low_quality": False,
    "listen_host": "127.0.0.1"}))
b = Browser()
# Katphi Chat (núcleo antiguo) arranca antes que Katphi TV (núcleo nuevo)
m_chat, chat = load("katphi_chat")
import katnet.config as cfg, katnet.node as nodemod
cfg.default_data_dir = nodemod.default_data_dir = lambda: data
assert "katphi_tv" in sys.modules["katnet"].__file__, sys.modules["katnet"].__file__
m_tv, tv = load("katphi_tv")
br = tv.runtime.bridge
assert pump(20, lambda: br.ready and br.features == ["chat", "tv"]), br.features
assert pump(10, lambda: br.last_status.get("node_address")), br.last_status
print("OK")
'''


@pytest.mark.skipif(not qp.have_browser(), reason="katphi-browser no encontrado")
@pytest.mark.parametrize("nested", [False, True])
def test_plugin_sin_actualizar_no_impone_su_nucleo(tmp_path, nested):
    """Caso real (2026-11-07): Katphi Chat con un katnet antiguo cargaba primero
    y Katphi TV se quedaba sin dirección de nodo, así que nunca aparecía el
    enlace para compartir la sala. Ahora se usa el katnet más nuevo instalado,
    también con la estructura anidada que deja la tienda (<id>/<id>/)."""
    pytest.importorskip("PySide6.QtWidgets")
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    for path in package_plugins.main():
        pid = os.path.basename(path).rsplit("-", 1)[0]
        if pid == "katphi_files":
            continue
        zipfile.ZipFile(path).extractall(plugins_dir / pid if nested else plugins_dir)
    node_py = plugins_dir / "katphi_chat" / ("katphi_chat" if nested else "") / "katnet" / "node.py"
    src = node_py.read_text("utf-8")
    old = next(line for line in src.splitlines() if line.startswith("VERSION = "))
    node_py.write_text(src.replace(old, 'VERSION = "1.1.0"'), "utf-8")
    script = tmp_path / "run.py"
    load_dir = 'plugins_dir / pid / pid' if nested else 'plugins_dir / pid'
    script.write_text(SCRIPT.replace('path = plugins_dir / pid / "plugin.py"',
                                     f'path = {load_dir} / "plugin.py"') + GUARD + MIXED)
    data = tmp_path / "data"
    data.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["HOME"] = str(tmp_path)
    r = subprocess.run([sys.executable, "-P", str(script), qp.BROWSER, str(plugins_dir), str(data)],
                       cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and "OK" in r.stdout, r.stdout[-3000:] + r.stderr[-6000:]
