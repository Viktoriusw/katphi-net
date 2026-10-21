#!/usr/bin/env python3
"""Empaqueta el plugin para la tienda de Katphi: dist/katphi_tv-<versión>.zip

El ZIP lleva la carpeta katphi_tv/ en la raíz, como espera el instalador
de plugins del navegador.
"""
import json
import os
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "katphi_tv")


def main() -> str:
    with open(os.path.join(PLUGIN, "plugin_info.json"), encoding="utf-8") as f:
        version = json.load(f)["version"]
    os.makedirs(os.path.join(ROOT, "dist"), exist_ok=True)
    out = os.path.join(ROOT, "dist", f"katphi_tv-{version}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(PLUGIN):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in sorted(files):
                if name.endswith((".pyc", ".pyo")):
                    continue
                path = os.path.join(base, name)
                z.write(path, os.path.relpath(path, ROOT))
    return out


if __name__ == "__main__":
    print(main())
