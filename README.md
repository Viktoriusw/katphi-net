# Katphi TV (plugin premium de Katphi Browser)

Televisión en directo **P2P sin servidor central**. Quien emite usa OBS contra un servidor
RTMP local. Quien mira recibe el vídeo de otros espectadores a través de una malla P2P. Todo
el vídeo, los anuncios de sala y la moderación van firmados con la clave de la sala.

> Repositorio privado. El plugin **no** se publica en `katphi-browser` (público): se
> distribuye desde la tienda de plugins con licencia.

## Arquitectura

Tres redes lógicas sobre un mismo host P2P (Python puro + `cryptography`, sin binarios
externos):

| Red | Implementación | Ficheros |
|---|---|---|
| Descubrimiento de salas | GossipSub (`ktv/rooms/1`) con anuncios firmados y prueba de trabajo, más registro en la DHT para entrar por ID | `core/directory.py`, `core/pubsub.py`, `core/kademlia.py` |
| Distribución del vídeo | Malla push-pull por sala y calidad, con super-peers, tit-for-tat y trozos CMAF firmados | `core/stream/` |
| Chat | Un tema GossipSub por sala, con mensajes firmados y moderación firmada por la sala | `core/chat.py` |

Capa de transporte (`core/host.py`, `core/secure.py`, `core/relay.py`, `core/discovery.py`, `core/upnp.py`):

- TCP con handshake tipo Noise XX: X25519, firma Ed25519 y ChaCha20-Poly1305. Soporta apertura simultánea.
- Una conexión por pareja de nodos, multiplexada. Los mensajes de control tienen prioridad sobre los datos, y un limitador de subida controla el tráfico.
- Identify (sirve de STUN) y AutoNAT. Relay de circuitos con control de flujo por créditos. Hole punching TCP (DCUtR) y UPnP IGD.
- Entrada a la red: peers recordados, nodos de arranque, semillas DNS y multicast en LAN.

Ingesta (`core/media/`):

1. **OBS → RTMP local** (`127.0.0.1:1935`). Soporta Enhanced RTMP: H.264, HEVC, AV1 y VP9, con AAC u Opus.
2. **Reempaquetado sin recodificar** a fMP4/CMAF: segmentos de 1–2 s (los marca el intervalo de fotogramas clave de OBS) divididos en trozos de 500 ms.
3. **Firma** de cada trozo y del init con la clave de la sala.
4. **Calidad baja opcional** (480p) si hay ffmpeg instalado.

Reproducción (`core/httpserver.py`, `ui/player.py`): el nodo sirve el directo en
`http://127.0.0.1:<puerto>/<token>/live/<sala>/<calidad>.mp4`.

- **Reproductor nativo**: QtMultimedia (FFmpeg) decodifica H.264/AAC aunque el Qt WebEngine de PySide6 no lo haga.
- **Reproductor HTML con MSE**, para builds con códecs.
- **mpv/VLC**.

La clave de emisión es un token local que solo autoriza a OBS ante el plugin. Nunca sale del
equipo.

```
katphi_tv/            el plugin (lo que se instala en plugins/katphi_tv)
  plugin.py           PluginBase: panel lateral, botón y ventanas de reproducción
  core/               nodo P2P sin Qt (también funciona sin interfaz)
  ui/                 panel (Salas · Emitir · Red · Ajustes), reproductor y puente Qt↔asyncio
tests/                pytest: red, medios, extremo a extremo con ffmpeg e interfaz offscreen
tools/
  katphi_tv_node.py   nodo sin interfaz: arranque/relay comunitario, repetidor o emisión
  package_plugin.py   genera dist/katphi_tv-<versión>.zip para la tienda
integration/
  katphi-browser.patch  cambios necesarios en katphi-browser (ver abajo)
```

## Integración en Katphi Browser

El plugin no viaja en `katphi-browser`. Para que el navegador lo cargue con licencia hay que
aplicar `integration/katphi-browser.patch`:

```bash
cd katphi-browser
git apply ../katphi-net/integration/katphi-browser.patch
```

El parche hace tres cosas:

- **`unified_plugin_manager.py`**: añade `katphi_tv` a `plugin_configs_data`. Sin esa entrada, `get_plugin_access()` lo trata como desconocido y no lo carga aunque haya licencia.
- **`katphi_*.spec`**: añade imports ocultos (módulos de la biblioteca estándar y primitivas de `cryptography`). Los plugins descargados no pasan por el análisis de PyInstaller.
- **`unified_plugin_config.json`**: añade la ficha del catálogo.

En el **backend**:

- Dar de alta el plugin `katphi_tv` (licencias y prueba de 7 días).
- Publicar el ZIP de `python3 tools/package_plugin.py` en `/api/plugins/katphi_tv/download`.

Para desarrollar sin licencia, desde el código fuente:

```bash
ln -s "$PWD/katphi_tv" ../katphi-browser/plugins/katphi_tv   # o copiarlo
cd ../katphi-browser && KATPHI_DEV=1 python3 main.py
```

`plugins/plugin_config.json` debe tener `"katphi_tv": {"enabled": true, "dev_mode": true}`.

## Puertas de la red (hay que desplegarlas)

Sin servidor central, pero el primer contacto necesita nodos conocidos. Los valores por
defecto (`core/config.py`) apuntan a:

- `tv-boot1.katphi.com:47100` y `tv-boot2.katphi.com:47100` (nodos de arranque)
- `tv-seeds.katphi.com` (semilla DNS: registros A/AAAA con más nodos)

**Esos nombres aún no existen.** En uno o más servidores con IP pública:

```bash
python3 tools/katphi_tv_node.py --port 47100 --data /var/lib/katphi-tv
```

Abre el puerto TCP 47100 y crea los registros DNS. Estos nodos hacen de DHT, relay y
directorio. Cualquier usuario puede ejecutar uno y añadirlo en Ajustes → Nodos de arranque.
También pueden repetir una sala para aportar subida: `--seed <ID de sala>`.

## OBS

Ajustes → Emisión → Servicio *Personalizado*: el servidor y la clave que muestra el panel
Emitir. En Salida conviene:

- **Intervalo de fotogramas clave: 2 s.**
- Control de tasa CBR.
- Un bitrate que la subida aguante con margen.

## Pruebas

```bash
pip install PySide6 cryptography pytest      # y ffmpeg en el sistema
KATPHI_BROWSER_DIR=../katphi-browser python3 -m pytest
```

| Fichero | Qué cubre |
|---|---|
| `test_katphi_tv_core.py` | Cifrado, host, DHT, pubsub, relay/NAT, directorio con prueba de trabajo, chat/moderación, listas de bloqueo. |
| `test_katphi_tv_media.py` | AMF0, SPS, Enhanced RTMP, fMP4, trozos firmados. Ingesta real con ffmpeg: H.264/AAC, HEVC y entrada a mitad de emisión. |
| `test_katphi_tv_network.py` | OBS (ffmpeg) → emisor con subida limitada → 7 espectadores + 1 detrás de NAT. Se forma el árbol de 2 saltos, funciona el chat y el vídeo decodifica sin errores desde el espectador NAT. Un nodo que altera el vídeo queda bloqueado. |
| `test_katphi_tv_ui.py` | El plugin se monta en una ventana tipo navegador. Crea una sala y emite. El reproductor QtMultimedia muestra más de 6 s seguidos sin cortes y el chat funciona. Necesita `katphi-browser`. |

## Límites conocidos

- **Latencia**: unos 5–10 s según el número de saltos y el búfer de QtMultimedia. Twitch ronda los 2–5 s.
- **Hole punching TCP**: solo en Linux y macOS. En Windows se usa siempre relay.
- **NAT simétrico**: cuando el hole punching falla, la conexión se queda en relay (más latencia).
- **Ancho de banda**: lo aportan los espectadores. Con muchos espectadores de poca subida, la sala depende de los super-peers y de los nodos repetidores.
- **Privacidad**: los peers ven la IP de los demás. El *modo privacidad* lo enruta todo por relays, a costa de latencia.
- **Contenido**: no hay moderación central. Hay filtros locales, listas comunitarias firmadas y salas bloqueadas que no se reenvían. Conviene revisar el aspecto legal antes de lanzar.
