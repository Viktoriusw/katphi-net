#!/usr/bin/env python3
"""Empaqueta los tres plugins premium para la tienda de Katphi:

    dist/katphi_tv-<versión>.zip      Katphi TV
    dist/katphi_chat-<versión>.zip    Katphi Chat (mensajería + bóveda)
    dist/katphi_files-<versión>.zip   Katphi Files

Cada ZIP lleva en la raíz la carpeta del plugin, como espera el instalador
del navegador, con dentro su plugin.py, plugin_info.json, assets/, la base
común ``katnet`` y solo el paquete de su producto (``katnet_tv``,
``katnet_chat`` o ``katnet_files``). Así cada plugin funciona solo y no
incluye el código de los otros.

    python3 tools/package_plugins.py [katphi_tv katphi_chat katphi_files]
"""
import json
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRODUCTS = {"katphi_tv": "katnet_tv", "katphi_chat": "katnet_chat", "katphi_files": "katnet_files"}
SHARED = "katnet"


def _add_tree(z: zipfile.ZipFile, src: str, arc_prefix: str) -> None:
    for base, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            if name.endswith((".pyc", ".pyo")):
                continue
            path = os.path.join(base, name)
            z.write(path, os.path.join(arc_prefix, os.path.relpath(path, src)))


def package(plugin_id: str) -> str:
    plugin_dir = os.path.join(ROOT, "plugins", plugin_id)
    with open(os.path.join(plugin_dir, "plugin_info.json"), encoding="utf-8") as f:
        version = json.load(f)["version"]
    os.makedirs(os.path.join(ROOT, "dist"), exist_ok=True)
    out = os.path.join(ROOT, "dist", f"{plugin_id}-{version}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        _add_tree(z, plugin_dir, plugin_id)
        _add_tree(z, os.path.join(ROOT, SHARED), os.path.join(plugin_id, SHARED))
        pkg = PRODUCTS[plugin_id]
        _add_tree(z, os.path.join(ROOT, pkg), os.path.join(plugin_id, pkg))
    return out


def main(argv=None) -> list:
    ids = list(argv or []) or list(PRODUCTS)
    return [package(pid) for pid in ids]


if __name__ == "__main__":
    for path in main(sys.argv[1:]):
        print(path)
