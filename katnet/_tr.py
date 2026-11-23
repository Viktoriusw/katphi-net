"""
Textos de Katphi Net en el idioma del navegador (español / inglés).

Todo Katphi Net (katnet, katnet_tv, katnet_chat, katnet_files) importa
``from katnet._tr import tr``. Con un navegador que tiene i18n (3.6.2+) se
registra el catálogo de katnet/i18n_catalog.py y tr() traduce; con un
navegador anterior, o en un nodo de arranque sin navegador, tr() devuelve el
texto en español tal cual.
"""

try:
    from i18n import register_catalog as _register, tr  # noqa: F401
except ImportError:  # navegador sin i18n o nodo sin interfaz
    def tr(text, **kw):
        if not kw:
            return text
        try:
            return text.format(**kw)
        except (KeyError, IndexError, ValueError):
            return text
else:
    try:
        from katnet.i18n_catalog import EN as _EN, ES as _ES
        _register(_EN, "en")
        _register(_ES, "es")
    except Exception:  # catálogo ausente: textos en español
        pass
