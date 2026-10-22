# Katphi Net (plugin premium de Katphi Browser)

Red privada **P2P sin servidor central** sobre Tor, con cuatro funciones:

- **TV en directo**: emites con OBS y los espectadores se reparten el vídeo entre ellos.
- **Mensajería** tipo Telegram: chats, grupos y canales cifrados de extremo a extremo.
- **Intercambio de archivos** entre usuarios.
- **Bóveda cifrada** en tu disco, del tamaño que elijas, donde se guardan tus archivos, los que recibes y el historial de mensajes.

**Toda la red funciona sobre Tor: ningún usuario conoce la IP de otro.** Cada nodo es un
servicio onion y se conecta a los demás solo a través de Tor. El id interno del plugin sigue
siendo `katphi_tv`.

> Repositorio privado. El plugin **no** se publica en `katphi-browser` (público): se
> distribuye desde la tienda de plugins con licencia.

## Arquitectura

Tres redes lógicas sobre un mismo host P2P (Python puro + `cryptography`; el único binario
externo es `tor`):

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

### Red Tor (por defecto: `network = "tor"`)

`core/tor.py` habla con Tor por su protocolo de control y por SOCKS5, sin dependencias externas.

- El plugin lanza **su propio proceso `tor`**, con carpeta y puertos propios, independiente del Tor del navegador. Busca el binario en el sistema, en la ruta configurada o en `katphi_tv/bin/`.
- Publica el puerto P2P (escuchando solo en 127.0.0.1) como **servicio onion v3**. Las direcciones son `onion:<56 caracteres>.onion:47100`.
- Todas las conexiones salientes van por el SOCKS5 de Tor, con circuitos aislados por destino. Entre dos usuarios hay 6 saltos de Tor y nadie ve las dos IPs a la vez.
- **Nunca se anuncia ni se guarda una IP**: ni en el directorio, ni en la DHT, ni en identify, ni en el peerstore. El nodo se niega a conectar a direcciones `tcp:`.
- Se desactiva todo lo que revela IPs: relay propio, AutoNAT, hole punching, UPnP, multicast en LAN y semillas DNS.
- El **ID de nodo y la dirección onion son nuevos en cada sesión**: no se puede seguir a la misma máquina entre sesiones ni entre salas. La identidad de chat (`user.key`) sí se conserva.
- Los tiempos de espera se multiplican por 4. Con calidad automática se elige la calidad baja si existe, porque un circuito Tor da pocos Mbps.
- El modo `network = "clear"` (TCP directo, con relay, hole punching y UPnP) queda para pruebas y redes locales. Las dos redes no se mezclan.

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

## Bóveda cifrada (`core/vault.py`)

- **Contraseña y clave maestra**: la contraseña del usuario, pasada por scrypt, protege una clave maestra aleatoria. Cambiar la contraseña solo vuelve a cifrar esa clave.
- **Archivos**: cada uno se cifra por bloques de 1 MiB con ChaCha20-Poly1305 y una clave propia. El nonce es el número de bloque y el último va marcado, así que no se pueden reordenar ni truncar. Los bloques se escriben en cualquier orden (descargas desde varias fuentes).
- **Índice cifrado**: nombres, carpetas y origen. En el disco solo hay bloques opacos.
- **Mensajes**: SQLite con cada fila cifrada. Las claves de fila son HMAC: no se ve con quién hablas.
- **Cuota elegida por el usuario**: nada se escribe si no cabe.
- **Bloqueo automático** por inactividad. Las copias descifradas para abrir un archivo se sobrescriben y se borran al bloquear.

## Mensajería (`core/messenger.py`, `core/envelope.py`, `core/mailbox.py`)

- **Identidad**: tu ID de usuario es tu clave pública Ed25519 permanente, en base32; es lo que compartes. De la misma semilla sale la clave X25519 de cifrado.
- **Localizador**: el nodo cambia de dirección onion en cada sesión, así que publicas en la DHT un registro firmado con tu dirección actual.
- **Sobres cifrados de extremo a extremo**:
  - Mensajes directos: X25519 efímera y firma Ed25519 del remitente, que cubre también la clave del destinatario. Relleno a tramos de tamaño.
  - Grupos: clave simétrica de la época actual.
- **Entrega**: directa si el destinatario está conectado, con acuse. Si no, al **buzón en la DHT**, que solo su dueño puede vaciar. Confirmaciones de entrega y lectura.
- **Contactos**: solicitudes de mensaje de desconocidos y bloqueo.
- **Mensajes**: responder, editar y borrar (para todos o solo para mí).
- **Grupos y canales**:
  - Estado firmado por un administrador: miembros, roles (propietario, administrador, miembro), nombre y época de la clave.
  - Al expulsar a alguien cambia la clave, y con ella el tema pubsub y el buzón del grupo.
  - Enlaces de invitación (`kn-g-…`).
  - En los canales solo publican los administradores.

## Archivos (`core/files.py`)

- **Oferta**: va dentro del mensaje cifrado y firmado: nombre, tamaño, SHA-256, raíz de las huellas de bloque y un token secreto.
- **Descarga**:
  - Comprueba la cuota y la lista de huellas.
  - Verifica cada bloque.
  - Descarga en paralelo, se puede pausar y reanudar, también tras reiniciar.
  - Lo recibido queda **cifrado en la bóveda**, en `/Recibidos/<conversación>`.
  - Los archivos pequeños se descargan solos (límite configurable).

## Interfaz (`ui/`)

El botón de la barra lateral abre la ventana de Katphi Net.

- **Barra de navegación**: TV, Mensajes, Bóveda, Transferencias, Red y Ajustes.
- **Iconos**: SVG propios (`ui/icons.py`), sin emojis ni símbolos, teñidos con los colores del tema activo y repintados al cambiarlo.
- **Pantalla de bloqueo**: para crear la bóveda (contraseña, tamaño, ubicación) o abrirla.
- **Mensajes**: lista de conversaciones y burbujas con estado de entrega. Diálogos de grupo, contactos y perfil.
- **Bóveda**: explorador con carpetas, búsqueda y arrastrar y soltar.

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

Sin servidor central, pero el primer contacto necesita nodos conocidos. En la red Tor son
direcciones onion, y la lista por defecto (`DEFAULT_BOOTSTRAP` en `core/config.py`) **está
vacía hasta que despliegues los primeros nodos**. En cualquier servidor con Tor instalado
(no hace falta IP pública ni abrir puertos):

```bash
python3 tools/katphi_tv_node.py --data /var/lib/katphi-tv
# → Para usarlo como arranque:  <id>@<56 caracteres>.onion:47100
```

El nodo sin interfaz usa identidad y dirección onion **persistentes**, para que la puerta de
entrada no cambie. Añade esa línea a `DEFAULT_BOOTSTRAP`, o cada usuario puede ponerla en
Ajustes → Nodos de arranque. Estos nodos hacen de DHT y directorio, y pueden repetir una sala
para aportar subida: `--seed <ID de sala>`.

**Tor en los equipos de los usuarios:** en Linux y macOS basta con el paquete `tor`. En
Windows hace falta `tor.exe`: puedes incluir el *Tor Expert Bundle* en el ZIP del plugin,
en `katphi_tv/bin/tor.exe`, que se busca antes que el del sistema. También se puede indicar
en Ajustes un Tor ya en marcha (su puerto de control).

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
| `test_katphi_tv_tor.py` | Con Tor simulado: directo completo de 5 nodos solo por direcciones `.onion`, sin ningún intento de conexión a IPs y sin ninguna IP en directorio, DHT, peerstore ni conexiones. Con una **red Tor privada real** (3 autoridades y 3 relays locales, `tests/tornet.py`): directo de OBS a 2 espectadores por servicios onion de verdad, y el vídeo decodifica. Se salta si no hay `tor` (o con `KATPHI_SKIP_TORNET=1`). |
| `test_katphi_net_vault.py` | Bóveda: nada en claro en disco, bloques manipulados, cuota, carpetas, entrada desordenada, cambio de contraseña, mensajes cifrados. |
| `test_katphi_net_messaging.py` | 4 nodos: mensajes directos con entrega y lectura, editar y borrar; buzón para un usuario desconectado que vuelve; grupo con expulsión y rotación de clave; enlace de invitación; canal. Archivos: descarga automática, archivo grande con pausa y reanudación, cuota insuficiente, token falso. |
| `test_katphi_net_ui.py` | Ventana completa con un segundo usuario real: crear la bóveda, solicitud de mensaje, chatear, archivo recibido en la bóveda, importar, transferencias, grupo, bloquear y desbloquear. |
| `test_katphi_tv_ui.py` | El plugin se monta en una ventana tipo navegador. Crea una sala y emite. El reproductor QtMultimedia muestra más de 6 s seguidos sin cortes y el chat funciona. Necesita `katphi-browser`. |

## Límites conocidos

- **Latencia y ancho de banda en Tor**:
  - Cada conexión pasa por 6 saltos de Tor y un circuito da pocos Mbps.
  - Arrancar Tor y publicar el servicio onion lleva de unos segundos a un minuto.
  - Entrar en una sala tarda más que por TCP directo, porque cada vecino nuevo requiere un circuito.
  - Para directos en Tor conviene la calidad baja (unos 1 Mbps).
- **Carga sobre la red Tor**: el vídeo usa la red de voluntarios de Tor. Con muchos usuarios conviene limitar el bitrate.
- **Listas de bloqueo por URL**: se descargan directamente, no por Tor. Las ve el servidor de la lista, no los usuarios.
- **Ancho de banda de la malla**: lo aportan los espectadores. Con muchos espectadores de poca subida, la sala depende de los super-peers y de los nodos repetidores.
- **Mensajería**:
  - Los sobres tienen secreto hacia adelante solo del lado del remitente, sin doble ratchet al estilo Signal. Si se compromete la clave de un usuario, se pueden leer los mensajes que recibió.
  - Los cambios de un grupo se envían a cada miembro, así que está pensado para grupos de hasta unos cientos.
  - Entrar por enlace necesita que un administrador esté conectado en algún momento.
- **Archivos**: se descargan del remitente; quien ya los tiene puede servirlos, pero aún no se buscan otras fuentes automáticamente.
- **Contenido**: no hay moderación central. Hay filtros locales, listas comunitarias firmadas y salas bloqueadas que no se reenvían. Conviene revisar el aspecto legal antes de lanzar.
