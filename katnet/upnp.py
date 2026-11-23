"""
Apertura automática de puerto con UPnP IGD (SSDP + SOAP, solo biblioteca estándar).

Si el router lo permite, el nodo pasa a ser alcanzable desde Internet sin que
el usuario toque nada: puede recibir conexiones, hacer de relay y de
super-peer. Las funciones son bloqueantes; se llaman desde un executor.
"""
from __future__ import annotations

from katnet._tr import tr
import logging
import re
import socket
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

SSDP_ADDR = ("239.255.255.250", 1900)
SERVICES = ("urn:schemas-upnp-org:service:WANIPConnection:2",
            "urn:schemas-upnp-org:service:WANIPConnection:1",
            "urn:schemas-upnp-org:service:WANPPPConnection:1")


def _discover(timeout: float = 2.0) -> Optional[str]:
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
           'MAN: "ssdp:discover"\r\nMX: 2\r\n'
           "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n").encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.settimeout(timeout)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.sendto(msg, SSDP_ADDR)
        while True:
            data, _ = s.recvfrom(4096)
            m = re.search(rb"(?im)^location:\s*(\S+)", data)
            if m:
                return m.group(1).decode("ascii", "replace")
    except OSError:
        return None
    finally:
        s.close()


def _control_url(location: str) -> Optional[Tuple[str, str]]:
    with urllib.request.urlopen(location, timeout=3) as r:
        root = ET.fromstring(r.read(256 * 1024))
    ns = {"d": "urn:schemas-upnp-org:device-1-0"}
    base = root.findtext("d:URLBase", default="", namespaces=ns) or location
    for svc in root.iter("{urn:schemas-upnp-org:device-1-0}service"):
        stype = svc.findtext("d:serviceType", default="", namespaces=ns)
        if stype in SERVICES:
            ctrl = svc.findtext("d:controlURL", default="", namespaces=ns)
            return urllib.parse.urljoin(base, ctrl), stype
    return None


def _soap(url: str, service: str, action: str, args: dict) -> str:
    body = "".join(f"<{k}>{v}</{k}>" for k, v in args.items())
    envelope = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                f'<u:{action} xmlns:u="{service}">{body}</u:{action}></s:Body></s:Envelope>')
    req = urllib.request.Request(url, data=envelope.encode(), headers={
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": f'"{service}#{action}"'})
    with urllib.request.urlopen(req, timeout=4) as r:
        return r.read(64 * 1024).decode("utf-8", "replace")


def _local_ip_towards(url: str) -> str:
    host = urllib.parse.urlparse(url).hostname or "192.168.1.1"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 1900))
        return s.getsockname()[0]
    finally:
        s.close()


class PortMapping:
    def __init__(self):
        self.control: Optional[Tuple[str, str]] = None
        self.external_ip: Optional[str] = None
        self.external_port: Optional[int] = None

    def map(self, port: int, description: str = "Katphi Net") -> Optional[Tuple[str, int]]:
        """Abre ``port`` TCP. Devuelve (ip externa, puerto externo) o None."""
        try:
            location = _discover()
            if not location:
                return None
            self.control = _control_url(location)
            if not self.control:
                return None
            url, service = self.control
            internal = _local_ip_towards(url)
            for ext in (port, port + 1, port + 2):
                try:
                    _soap(url, service, "AddPortMapping", {
                        "NewRemoteHost": "", "NewExternalPort": ext, "NewProtocol": "TCP",
                        "NewInternalPort": port, "NewInternalClient": internal,
                        "NewEnabled": 1, "NewPortMappingDescription": description,
                        "NewLeaseDuration": 3600})
                    self.external_port = ext
                    break
                except Exception:
                    continue
            if not self.external_port:
                return None
            xml = _soap(url, service, "GetExternalIPAddress", {})
            m = re.search(r"<NewExternalIPAddress>([^<]+)</NewExternalIPAddress>", xml)
            self.external_ip = m.group(1).strip() if m else None
            logger.info(tr("UPnP: puerto %s abierto como %s:%s"), port, self.external_ip,
                        self.external_port)
            return (self.external_ip, self.external_port) if self.external_ip else None
        except Exception as e:
            logger.debug(tr("UPnP no disponible: %s"), e)
            return None

    def unmap(self) -> None:
        if not self.control or not self.external_port:
            return
        url, service = self.control
        try:
            _soap(url, service, "DeletePortMapping", {
                "NewRemoteHost": "", "NewExternalPort": self.external_port, "NewProtocol": "TCP"})
        except Exception:
            pass
        self.external_port = None
