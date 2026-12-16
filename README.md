# Katphi Net: TV, Chat y Files (plugins premium de Katphi Browser)

Red privada **P2P sin servidor central** sobre Tor. Se vende como **tres plugins premium
independientes**, que se pueden instalar por separado o juntos:

| Plugin (id) | Qué hace | Paquete propio |
|---|---|---|
| **Katphi TV** (`katphi_tv`) | TV en directo: emites con OBS y los espectadores se reparten el vídeo entre ellos. | `katnet_tv` |
| **Katphi Chat** (`katphi_chat`) | Mensajería tipo Telegram (chats, grupos y canales cifrados de extremo a extremo) y **bóveda cifrada** en tu disco, del tamaño que elijas. | `katnet_chat` |
| **Katphi Files** (`katphi_files`) | Intercambio de archivos entre usuarios, cifrado, verificado y reanudable. | `katnet_files` |

Los tres comparten la base `katnet` (red, Tor, identidad, interfaz común), que va copiada
dentro de cada ZIP. **Toda la red funciona sobre Tor.**
Cada nodo es un servicio onion y se conecta a los demás solo a través de Tor.

> Los plugins se distribuyen desde la tienda de plugins de Katphi; su código es abierto (MIT).

## Cómo conviven los tres plugins

- **Un solo nodo por navegador**: el primer plugin que se carga arranca el nodo (una identidad,
  un proceso `tor`, una dirección onion) y los demás le añaden su módulo (`Feature`). Instalar o
  desinstalar uno no reinicia la red de los otros. El estado compartido vive en
  `sys._katnet_runtime` (`katnet/ui/runtime.py`), porque el gestor de plugins purga los
  módulos de un plugin al descargarlo y cada ZIP lleva su propia copia de `katnet`.
- **Una ventana** «Katphi Net» con barra lateral: cada plugin registra sus páginas, sus
  secciones de Ajustes y sus botones; Red y Ajustes son comunes. Cada plugin tiene además su
  botón en la barra lateral del navegador, que abre la ventana en su página.
- **Cada uno funciona solo**:
  - Katphi Files sin Chat: envías ofertas a un ID de usuario y lo recibido se guarda en
    `Descargas/Katphi` (configurable).
  - Katphi Chat sin Files: mensajería y bóveda completas; el botón de adjuntar no aparece.
  - Katphi TV solo: salas, emisión y chat de sala.
- **Juntos se integran**: con Chat + Files hay adjuntos en las conversaciones, envío desde la
  bóveda y descargas guardadas cifradas en la bóveda (también se puede elegir la bóveda como
  destino de una oferta directa).
- Un mensaje de chat a alguien que no tiene Katphi Chat no se pierde: nadie lo reclama en su
  nodo y se queda en su buzón de la red hasta que lo instale.

## Arquitectura

Python puro + `cryptography`; el único binario externo es `tor`.

```
katnet/               base común (va en los tres ZIP)
  node.py             NetNode: identidad, Tor, host, DHT, pubsub, relay, descubrimiento,
                      buzones, usuarios y registro de módulos (Feature); NodeThread
  users.py            ID de usuario, localizador en la DHT, entrega directa o al buzón,
                      despacho de sobres por tipo a cada módulo
  feature.py          interfaz de los módulos de producto
  host.py secure.py relay.py discovery.py upnp.py tor.py kademlia.py pubsub.py
  envelope.py mailbox.py identity.py wire.py config.py blobs.py headless.py
  ui/                 ventana común, Red y Ajustes, iconos SVG, estilo, puente Qt↔asyncio,
                      runtime compartido y base de los plugin.py
katnet_tv/            Katphi TV: core/ (servicio, directorio, malla, medios, chat de sala,
                      HTTP local) y ui/ (Salas · Emitir, reproductor, ajustes)
katnet_chat/          Katphi Chat: core/ (bóveda, mensajería, servicio) y ui/ (mensajes,
                      bóveda, pantalla de bloqueo, ajustes)
katnet_files/         Katphi Files: core/ (transferencias, servicio) y ui/ (Recibidos ·
                      Transferencias · Enviados, envío, ajustes)
plugins/
  katphi_tv/ katphi_chat/ katphi_files/   plugin.py, plugin_info.json y assets/ de cada uno
tests/                pytest: red, medios, mensajería, archivos, interfaz y empaquetado
tools/
  katnet_node.py      nodo sin interfaz: arranque/buzones/relay comunitario, repetidor o emisión
  package_plugins.py  genera los tres ZIP de la tienda en dist/
integration/
  katphi-browser.patch  cambios necesarios en katphi-browser (ver abajo)
```

Sobre el mismo host P2P funcionan varias redes lógicas:

| Red | Implementación | Ficheros |
|---|---|---|
| Descubrimiento de salas (TV) | GossipSub (`ktv/rooms/1`) con anuncios firmados y prueba de trabajo, más registro en la DHT para entrar por ID | `katnet_tv/core/directory.py` |
| Distribución del vídeo (TV) | Malla push-pull por sala y calidad, con super-peers, tit-for-tat y trozos CMAF firmados | `katnet_tv/core/stream/` |
| Chat de sala (TV) | Un tema GossipSub por sala, con mensajes firmados y moderación firmada por la sala | `katnet_tv/core/roomchat.py` |
| Usuarios (Chat, Files) | Localizador firmado en la DHT, sobres cifrados entregados directamente o al buzón | `katnet/users.py`, `katnet/mailbox.py` |
| Grupos (Chat) | Tema GossipSub y buzón por época de clave | `katnet_chat/core/messenger.py` |
| Archivos (Files) | Peticiones de bloques verificadas con token | `katnet_files/core/files.py` |

Capa de transporte (`katnet/host.py`, `secure.py`, `relay.py`, `discovery.py`, `upnp.py`):

- TCP con handshake tipo Noise XX: X25519, firma Ed25519 y ChaCha20-Poly1305. Soporta apertura simultánea.
- Una conexión por pareja de nodos, multiplexada. Los mensajes de control tienen prioridad sobre los datos, y un limitador de subida controla el tráfico.
- Identify (sirve de STUN) y AutoNAT. Relay de circuitos con control de flujo por créditos. Hole punching TCP (DCUtR) y UPnP IGD.
- Entrada a la red: peers recordados, nodos de arranque, semillas DNS y multicast en LAN.

### Red Tor (por defecto: `network = "tor"`)

`katnet/tor.py` habla con Tor por su protocolo de control y por SOCKS5, sin dependencias externas.

- El nodo lanza **su propio proceso `tor`** (uno para los tres plugins), con carpeta y puertos propios, independiente del Tor del navegador. Busca el binario en el sistema, en la ruta configurada o en `bin/` dentro del plugin.
- Publica el puerto P2P (escuchando solo en 127.0.0.1) como **servicio onion v3**. Las direcciones son `onion:<56 caracteres>.onion:47100`.
- Todas las conexiones salientes van por el SOCKS5 de Tor, con circuitos aislados por destino. Entre dos usuarios hay 6 saltos de Tor y nadie ve las dos IPs a la vez.
- **Nunca se anuncia ni se guarda una IP**: ni en el directorio, ni en la DHT, ni en identify, ni en el peerstore. El nodo se niega a conectar a direcciones `tcp:`.
- Se desactiva todo lo que revela IPs: relay propio, AutoNAT, hole punching, UPnP, multicast en LAN y semillas DNS.
- El **ID de nodo y la dirección onion son nuevos en cada sesión**. La identidad de Katphi Chat y Files (`user.key`) sí se conserva, pero **nunca viaja en las salas de TV** (ver «Privacidad en las salas»).
- Los tiempos de espera se multiplican por 4. Con calidad automática se elige la calidad baja si existe, porque un circuito Tor da pocos Mbps.
- El modo `network = "clear"` (TCP directo, con relay, hole punching y UPnP) queda para pruebas y redes locales. Las dos redes no se mezclan.

### Privacidad en las salas

**El vídeo no puede sacar al espectador de Tor.** La firma solo prueba que los datos son del dueño de la sala, y cualquiera puede crear una. Una lista de reproducción firmada como si fuera vídeo haría que mpv o FFmpeg se conectaran a la URL indicada, fuera de Tor, y revelaría la IP del espectador. Por eso hay dos barreras independientes:

1. **Validador** (`katnet_tv/core/media/validate.py`): solo se acepta exactamente lo que escribe `fmp4.py` (`ftyp`+`moov` y `moof`+`mdat`, lista cerrada de cajas y códecs, `dref` autocontenida). Se aplica al recibir de la red y otra vez antes de entregar al reproductor, así que cubre cualquier reproductor y sistema. Si falla, se corta la reproducción y la sala queda bloqueada y sin reenviarse durante la sesión.
2. **libmpv restringido** (`katnet_tv/ui/player.py`): demuxer fijado a MP4 y sin yt-dlp. Si no se pueden aplicar las restricciones, no se usa libmpv.

**Claves por sala** (`katnet_tv/core/roomchat.py`):

- Quien solo mira firma su presencia con una clave nueva en cada entrada.
- Al escribir se usa una clave derivada de `user.key` y de la sala: estable en esa sala (los baneos funcionan) y no relacionable con otras. Por eso bloquear a un usuario, también en listas comunitarias, solo vale para esa sala.
- El dueño escribe con la clave de la sala. Su clave de usuario no se publica.
- Sin apodo elegido, `anon-xxxx` sale de la clave de la sala. Un apodo propio sí es reconocible entre salas.
- La secuencia de pubsub es aleatoria, para no delatar que dos claves salen del mismo nodo.

**Lo que no cubre:**

- Un nodo conectado directamente a ti ve tu ID de nodo de la sesión y a qué salas te suscribes (`ps.sub`), y puede relacionarlas durante esa sesión.
- El validador no mira dentro de los códecs: un fallo de memoria en un decodificador sigue siendo posible. Falta ejecutar el reproductor en un proceso sin red.
- Tor no protege frente a quien observe los dos extremos del tráfico, ni frente a lo que el emisor muestra en su vídeo.

Ingesta de Katphi TV (`katnet_tv/core/media/`):

1. **OBS → RTMP local** (`127.0.0.1:1935`). Soporta Enhanced RTMP: H.264, HEVC, AV1 y VP9, con AAC u Opus.
2. **Reempaquetado sin recodificar** a fMP4/CMAF: segmentos de 1–2 s (los marca el intervalo de fotogramas clave de OBS) divididos en trozos de 500 ms.
3. **Firma** de cada trozo y del init con la clave de la sala.
4. **Calidad baja opcional** (480p) si hay ffmpeg instalado.

Reproducción (`katnet_tv/core/httpserver.py`, `katnet_tv/ui/player.py`): el nodo sirve el directo en
`http://127.0.0.1:<puerto>/<token>/live/<sala>/<calidad>.mp4`.

- **Reproductor nativo**: QtMultimedia (FFmpeg) decodifica H.264/AAC aunque el Qt WebEngine de PySide6 no lo haga.
- **Reproductor HTML con MSE**, para builds con códecs.
- **mpv/VLC**.

La clave de emisión es un token local que solo autoriza a OBS ante el plugin. Nunca sale del
equipo.

## Katphi Chat: bóveda cifrada (`katnet_chat/core/vault.py`)

- **Contraseña y clave maestra**: la contraseña del usuario, pasada por scrypt, protege una clave maestra aleatoria. Cambiar la contraseña solo vuelve a cifrar esa clave.
- **Archivos**: cada uno se cifra por bloques de 1 MiB con ChaCha20-Poly1305 y una clave propia. El nonce es el número de bloque y el último va marcado, así que no se pueden reordenar ni truncar. Los bloques se escriben en cualquier orden (descargas desde varias fuentes).
- **Índice cifrado**: nombres, carpetas y origen. En el disco solo hay bloques opacos.
- **Mensajes**: SQLite con cada fila cifrada. Las claves de fila son HMAC: no se ve con quién hablas.
- **Cuota elegida por el usuario**: nada se escribe si no cabe.
- **Bloqueo automático** por inactividad. Las copias descifradas para abrir un archivo se sobrescriben y se borran al bloquear.

## Katphi Chat: mensajería (`katnet_chat/core/messenger.py`, `katnet/users.py`, `katnet/envelope.py`)

- **Identidad**: tu ID de usuario es tu clave pública Ed25519 permanente, en base32; es lo que compartes. De la misma semilla sale la clave X25519 de cifrado.
- **Localizador** (base común, también lo usa Files): el nodo cambia de dirección onion en cada sesión, así que publicas en la DHT un registro firmado con tu dirección actual.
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

## Katphi Files (`katnet_files/core/files.py`)

- **Oferta**: nombre, tamaño, SHA-256, raíz de las huellas de bloque y un token secreto. Viaja
  en un sobre cifrado y firmado: directamente a un ID de usuario (tipo `foffer`) o, con
  Katphi Chat, como adjunto de un mensaje.
- **El destinatario decide**: las ofertas directas aparecen en Recibidos y se aceptan a la
  carpeta de descargas o (con Chat) a la bóveda; también se pueden rechazar o bloquear al
  remitente. Los adjuntos pequeños del chat se descargan solos (límite configurable).
- **Descarga**: lista de huellas verificada, cada bloque verificado, en paralelo, se puede
  pausar y reanudar también tras reiniciar. En la bóveda se comprueba la cuota antes.
- **Envío**: el remitente sirve el archivo mientras el navegador esté abierto; las ofertas que
  no se pudieron entregar se reintentan. Lo descargado también se puede servir a otros.
- **Estado** (ofertas, transferencias, archivos compartidos): cifrado en disco con una clave
  derivada de tu clave de usuario.
- Si se cierra la bóveda, las descargas hacia ella se pausan y siguen al abrirla.

## Interfaz (`katnet/ui/` y `ui/` de cada producto)

El botón de cada plugin en la barra lateral abre la ventana de Katphi Net en su página.

- **Barra de navegación**: las páginas de los plugins instalados (TV, Mensajes, Bóveda,
  Archivos) y las comunes Red y Ajustes. Con Chat aparece el botón de bloquear la bóveda.
- **Iconos**: SVG propios (`katnet/ui/icons.py`), sin emojis ni símbolos, teñidos con los
  colores del tema activo y repintados al cambiarlo.
- **Pantalla de la bóveda**: para crearla (contraseña, tamaño, ubicación) o abrirla; protege
  Mensajes y Bóveda.
- **Mensajes**: lista de conversaciones y burbujas con estado de entrega. Diálogos de grupo,
  contactos y perfil.
- **Bóveda**: explorador con carpetas, búsqueda y arrastrar y soltar.
- **Archivos**: Recibidos (ofertas), Transferencias y Enviados; diálogo de envío con
  usuarios recientes (y contactos, con Chat).
- **Ajustes**: General y Red comunes, más las secciones de cada plugin.

## Integración en Katphi Browser

Los plugins no viajan en `katphi-browser`. Para que el navegador los cargue con licencia hay
que aplicar `integration/katphi-browser.patch`:

```bash
cd katphi-browser
git apply ../katphi-net/integration/katphi-browser.patch
```

El parche hace tres cosas:

- **`unified_plugin_manager.py`**: añade `katphi_tv`, `katphi_chat` y `katphi_files` a
  `plugin_configs_data`. Sin esa entrada, `get_plugin_access()` trata el plugin como
  desconocido y no lo carga aunque haya licencia.
- **`katphi_*.spec`**: añade imports ocultos (módulos de la biblioteca estándar y primitivas
  de `cryptography`). Los plugins descargados no pasan por el análisis de PyInstaller.
- **`unified_plugin_config.json`**: añade las tres fichas del catálogo.

En el **backend**:

- Dar de alta los tres plugins (licencias y prueba de 7 días cada uno).
- Generar los ZIP con `python3 tools/package_plugins.py`. El navegador descarga cada ZIP de
  `/api/plugins/<id>/file` y antes pide su SHA-256 a `/api/plugins/<id>/checksum`; sin
  checksum válido no instala nada. Cada ZIP lleva `<id>/plugin.py`, `plugin_info.json`,
  `assets/`, `katnet/` y solo el paquete de su producto.

Para desarrollar sin licencia, desde el código fuente:

```bash
python3 tools/package_plugins.py
cd ../katphi-browser/plugins && for z in ../../katphi-net/dist/*.zip; do unzip -o "$z"; done
cd .. && KATPHI_DEV=1 python3 main.py
```

`plugins/plugin_config.json` debe tener cada id con `{"enabled": true, "dev_mode": true}`.

Los datos (claves, ajustes, bóveda por defecto) están en `~/.local/share/Katphi/katnet`
(`%APPDATA%\Katphi\katnet` en Windows). La carpeta `katphi_tv` de la versión 1.0 se
renombra sola.

## Entrar en la red sin nodos de arranque

Mientras no haya puertas desplegadas, dos usuarios pueden encontrarse igualmente:

- **Enlace de sala** (Katphi TV → Emitir → «Invitar a espectadores»): `ktv1/<sala>/<nodo>`.
  Quien lo pega en Salas → «Entrar por ID o enlace» se conecta directamente con el emisor,
  recibe su lista de salas y ve el directo.
- **Dirección de nodo** (página Red): `id@xxxx.onion:47100`. Cualquier usuario puede pasar la
  suya; otro la pega en «Conectar con otros usuarios» (con «Recordar» queda como nodo de
  arranque). Desde ese nodo se encuentran los demás.
- La dirección onion cambia en cada sesión. Con «Dirección fija» en Ajustes → Red se mantiene
  (útil para quien hace de punto de encuentro), a cambio de que su nodo sea reconocible entre
  sesiones.

## Puertas de la red (hay que desplegarlas)

Sin servidor central, pero el primer contacto necesita nodos conocidos. En la red Tor son
direcciones onion, y la lista por defecto (`DEFAULT_BOOTSTRAP` en `katnet/config.py`) **está
vacía hasta que despliegues los primeros nodos**. En cualquier servidor con Tor instalado
(no hace falta IP pública ni abrir puertos):

```bash
python3 tools/katnet_node.py --data /var/lib/katnet
# → Para usarlo como arranque:  <id>@<56 caracteres>.onion:47100
```

El nodo sin interfaz usa identidad y dirección onion **persistentes**, para que la puerta de
entrada no cambie. Añade esa línea a `DEFAULT_BOOTSTRAP`, o cada usuario puede ponerla en
Ajustes → Nodos de arranque. Estos nodos hacen de DHT, buzones y directorio, y (con
`katnet_tv` junto al nodo) pueden repetir una sala para aportar subida: `--seed <ID de sala>`.

**Tor en los equipos de los usuarios:** en Linux y macOS basta con el paquete `tor`. En
Windows hace falta `tor.exe`: puedes incluir el *Tor Expert Bundle* en el ZIP del plugin,
en `<plugin>/bin/tor.exe`, que se busca antes que el del sistema. También se puede indicar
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
| `test_katphi_tv_privacy.py` | Validador con formatos reales y maliciosos. Emisor malicioso con nodos reales, Tor simulado y **red Tor privada real**: la sala se bloquea y nadie conecta con el atacante, con libmpv de verdad. Ninguna clave permanente en las salas, claves por sala, listas de bloqueo solo por Tor y datos en disco. |
| `test_katphi_tv_mpv.py` | libmpv en ventana real (necesita pantalla; lanzarlo aparte): directo sin cortes y, con un control que reproduce la fuga, que las restricciones la impiden y no se lanza yt-dlp. |
| `test_katphi_net_vault.py` | Bóveda: nada en claro en disco, bloques manipulados, cuota, carpetas, entrada desordenada, cambio de contraseña, mensajes cifrados. |
| `test_katnet_split.py` | Los productos por separado: Files sin Chat (ofertas a la carpeta, nombres repetidos, bloqueo de remitente), Files con bóveda, mensaje de chat a quien no tiene Chat (se queda en el buzón), Chat sin Files, y módulos que se añaden y quitan con el nodo en marcha. |
| `test_packaging.py` | Cada ZIP lleva solo su producto. Los tres ZIP se instalan en una carpeta aislada, se cargan como en el navegador, comparten un nodo y sobreviven a desinstalar cualquiera (con la purga de módulos del gestor) y a reinstalarlo. |
| `test_katphi_net_messaging.py` | 4 nodos: mensajes directos con entrega y lectura, editar y borrar; buzón para un usuario desconectado que vuelve; grupo con expulsión y rotación de clave; enlace de invitación; canal. Archivos: descarga automática, archivo grande con pausa y reanudación, cuota insuficiente, token falso. |
| `test_katphi_net_ui.py` | Plugins Chat + Files en una ventana tipo navegador con un segundo usuario real: crear la bóveda, solicitud de mensaje, chatear, archivo recibido en la bóveda, importar, transferencias, grupo, bloquear y desbloquear, desinstalar Files en caliente. Files solo: oferta aceptada a la carpeta; instalar TV y quitar Files con el mismo nodo. |
| `test_katphi_tv_ui.py` | Katphi TV solo en una ventana tipo navegador. Crea una sala y emite. El reproductor QtMultimedia muestra más de 6 s seguidos sin cortes y el chat funciona. Necesita `katphi-browser`. |

## Límites conocidos

- **Latencia y ancho de banda en Tor**:
  - Cada conexión pasa por 6 saltos de Tor y un circuito da pocos Mbps.
  - Arrancar Tor y publicar el servicio onion lleva de unos segundos a un minuto.
  - Entrar en una sala tarda más que por TCP directo, porque cada vecino nuevo requiere un circuito.
  - Para directos en Tor conviene la calidad baja (unos 1 Mbps).
- **Carga sobre la red Tor**: el vídeo usa la red de voluntarios de Tor. Con muchos usuarios conviene limitar el bitrate.
- **Listas de bloqueo por URL**: en Tor se descargan solo por Tor, y tienen que ser `https` o `.onion`, sin redirecciones. Su servidor no ve la IP del usuario.
- **Nodos recordados**: en Tor solo se guardan los de dirección fija. Tras reiniciar, para volver a entrar hace falta un nodo de arranque o un enlace.
- **Ancho de banda de la malla**: lo aportan los espectadores. Con muchos espectadores de poca subida, la sala depende de los super-peers y de los nodos repetidores.
- **Mensajería**:
  - Los sobres tienen secreto hacia adelante solo del lado del remitente, sin doble ratchet al estilo Signal. Si se compromete la clave de un usuario, se pueden leer los mensajes que recibió.
  - Los cambios de un grupo se envían a cada miembro, así que está pensado para grupos de hasta unos cientos.
  - Entrar por enlace necesita que un administrador esté conectado en algún momento.
- **Archivos**: se descargan del remitente; quien ya los tiene puede servirlos, pero aún no se buscan otras fuentes automáticamente.
- **Contenido**: no hay moderación central. Hay filtros locales, listas comunitarias firmadas y salas bloqueadas que no se reenvían. Conviene revisar el aspecto legal antes de lanzar.

## Licencia

Código abierto con licencia [MIT](LICENSE). Forma parte de
[Katphi Browser](https://github.com/Viktoriusw/katphi-browser): el navegador y todos sus plugins
son de código abierto.
