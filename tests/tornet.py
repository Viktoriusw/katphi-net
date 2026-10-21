"""
Red Tor privada local para pruebas (al estilo de chutney).

Arranca autoridades de directorio y relays con el binario ``tor`` del
sistema en modo TestingTorNetwork, todo en 127.0.0.1. Los clientes (los
nodos de Katphi TV) reciben las líneas ``DirAuthority`` para usar esta red
en lugar de la red Tor pública. Así se prueban servicios onion reales sin
salir del equipo.

    net = TorTestNet(Path("/tmp/net"), authorities=3, relays=2)
    net.start(); net.wait_consensus()
    cfg = net.client_config()      # extra_config para TorService
    ...
    net.stop()
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

TEST_OPTIONS = {
    "TestingTorNetwork": "1",
    "AssumeReachable": "1",
    "TestingDirAuthVoteGuard": "*",
    "TestingDirAuthVoteHSDir": "*",
    "TestingDirAuthVoteExit": "*",
    "TestingV3AuthInitialVotingInterval": "5",
    "TestingV3AuthInitialVoteDelay": "2",
    "TestingV3AuthInitialDistDelay": "2",
    "V3AuthVotingInterval": "10",
    "V3AuthVoteDelay": "2",
    "V3AuthDistDelay": "2",
    "TestingMinExitFlagThreshold": "0",
    "PathsNeededToBuildCircuits": "0.25",
}


def available() -> bool:
    return bool(shutil.which("tor") and shutil.which("tor-gencert"))


class TorTestNet:
    def __init__(self, root: Path, authorities: int = 3, relays: int = 2, base_port: int = 0):
        self.root = Path(root)
        self.n_auth = authorities
        self.n_relay = relays
        self.base = base_port or (20000 + (os.getpid() % 200) * 50)
        self.procs: List[subprocess.Popen] = []
        self.dir_lines: List[str] = []
        self.tor = shutil.which("tor")

    def _args(self, cfg: Dict[str, object]) -> List[str]:
        args = [self.tor, "-f", os.devnull, "--ignore-missing-torrc"]
        for k, v in cfg.items():
            for value in (v if isinstance(v, list) else [v]):
                args += ["--" + k, str(value)]
        return args

    def _fingerprint(self, ddir: Path, orport: int) -> str:
        out = subprocess.run([self.tor, "--list-fingerprint", "-f", os.devnull,
                              "--ignore-missing-torrc", "--DataDirectory", str(ddir),
                              "--ORPort", f"127.0.0.1:{orport}", "--Nickname", "x"],
                             capture_output=True, text=True, timeout=60)
        m = re.search(r"([0-9A-F]{4}(?: [0-9A-F]{4}){9})", out.stdout)
        if not m:
            raise RuntimeError("no se obtuvo la huella del relay: " + out.stdout + out.stderr)
        return m.group(1).replace(" ", "")

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        nodes = []
        for i in range(self.n_auth + self.n_relay):
            ddir = self.root / f"n{i}"
            ddir.mkdir(exist_ok=True)
            os.chmod(ddir, 0o700)
            orport, dirport = self.base + 2 * i, self.base + 2 * i + 1
            nodes.append((i, ddir, orport, dirport, i < self.n_auth))
        for i, ddir, orport, dirport, is_auth in nodes:
            if not is_auth:
                continue
            keys = ddir / "keys"
            keys.mkdir(exist_ok=True)
            subprocess.run(["tor-gencert", "--create-identity-key", "-m", "12",
                            "-a", f"127.0.0.1:{dirport}",
                            "-i", str(keys / "authority_identity_key"),
                            "-s", str(keys / "authority_signing_key"),
                            "-c", str(keys / "authority_certificate"),
                            "--passphrase-fd", "0"],
                           input="\n", capture_output=True, text=True, check=True, timeout=60)
            cert = (keys / "authority_certificate").read_text()
            v3 = re.search(r"fingerprint ([0-9A-F]{40})", cert).group(1)
            fp = self._fingerprint(ddir, orport)
            self.dir_lines.append(f"auth{i} orport={orport} no-v2 v3ident={v3} "
                                  f"127.0.0.1:{dirport} {fp}")
        for i, ddir, orport, dirport, is_auth in nodes:
            cfg: Dict[str, object] = dict(TEST_OPTIONS)
            cfg.update({"DataDirectory": ddir, "Nickname": f"{'auth' if is_auth else 'relay'}{i}",
                        "ORPort": f"127.0.0.1:{orport}", "DirPort": f"127.0.0.1:{dirport}",
                        "Address": "127.0.0.1",
                        "SocksPort": "0", "ControlPort": "0", "ContactInfo": "test@localhost",
                        "ExitPolicy": "reject *:*", "DirAuthority": self.dir_lines,
                        "Log": f"notice file {ddir / 'tor.log'}", "RunAsDaemon": "0"})
            if is_auth:
                cfg.update({"AuthoritativeDirectory": "1", "V3AuthoritativeDirectory": "1"})
            err = open(ddir / "stderr.log", "w")
            self.procs.append(subprocess.Popen(self._args(cfg), stdout=err, stderr=err))

    def client_config(self) -> Dict[str, object]:
        cfg: Dict[str, object] = {k: TEST_OPTIONS[k] for k in
                                  ("TestingTorNetwork", "PathsNeededToBuildCircuits")}
        cfg["DirAuthority"] = list(self.dir_lines)
        return cfg

    def wait_consensus(self, timeout: float = 120) -> bool:
        """Espera a que las autoridades publiquen un consenso con todos los relays."""
        deadline = time.time() + timeout
        log = self.root / "n0" / "tor.log"
        while time.time() < deadline:
            text = log.read_text(errors="replace") if log.exists() else ""
            # El primer consenso aún puede no incluir todos los relays
            if text.count("Published microdesc consensus") >= 2:
                return True
            for i, p in enumerate(self.procs):
                if p.poll() is not None:
                    err = (self.root / f"n{i}" / "stderr.log").read_text(errors="replace")
                    raise RuntimeError(f"el nodo n{i} de la red de pruebas terminó:\n{err[-2000:]}")
            time.sleep(1)
        return False

    def stop(self) -> None:
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        self.procs.clear()
