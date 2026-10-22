"""Tests de la bóveda cifrada de Katphi Net."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from katnet_chat.core.vault import (CHUNK, MIN_QUOTA, QuotaExceeded, Vault, VaultError,  # noqa: E402
                                  VaultLocked, encrypted_size)


def _vault(tmp_path, quota=MIN_QUOTA):
    v = Vault(tmp_path / "vault")
    v.create("contraseña larga", quota)
    return v


def test_crear_bloquear_desbloquear(tmp_path):
    v = _vault(tmp_path)
    f = v.import_bytes(b"hola mundo", "nota.txt", "/docs")
    v.lock()
    with pytest.raises(VaultLocked):
        v.listdir("/")
    with pytest.raises(VaultError):
        v.unlock("mala")
    v.unlock("contraseña larga")
    assert v.listdir("/")["folders"] == ["docs"]
    assert [x["name"] for x in v.listdir("/docs")["files"]] == ["nota.txt"]
    assert b"".join(v.iter_chunks(f.fid)) == b"hola mundo"


def test_nada_en_claro_en_disco(tmp_path):
    v = _vault(tmp_path)
    secreto = b"SECRETO-" * 1000
    v.import_bytes(secreto, "archivo-confidencial.txt")
    v.store.add_msg("conv-alicia", {"id": "m1", "ts": 1, "text": "mensaje privado"})
    v.store.put("contacto:alicia", {"nick": "Alicia"})
    for p in (tmp_path / "vault").rglob("*"):
        if p.is_file():
            data = p.read_bytes()
            for needle in (b"SECRETO", b"confidencial", b"mensaje privado", b"Alicia", b"alicia"):
                assert needle not in data, (p, needle)


def test_archivo_grande_y_exportar(tmp_path):
    v = _vault(tmp_path)
    src = tmp_path / "grande.bin"
    data = os.urandom(CHUNK * 3 + 12345)
    src.write_bytes(data)
    seen = []
    f = v.import_file(str(src), "/", progress=seen.append)
    assert f.size == len(data) and seen[-1] == len(data)
    out = v.export_file(f.fid, str(tmp_path))
    assert open(out, "rb").read() == data
    assert v.read_chunk(f.fid, 3) == data[CHUNK * 3:]
    tmp = v.open_temp(f.fid)
    assert open(tmp, "rb").read() == data
    v.lock()
    assert not os.path.exists(tmp)


def test_bloque_manipulado_se_detecta(tmp_path):
    v = _vault(tmp_path)
    f = v.import_bytes(b"x" * 5000, "a.bin")
    path = v._object_path(f.fid)
    raw = bytearray(path.read_bytes())
    raw[100] ^= 1
    path.write_bytes(bytes(raw))
    with pytest.raises(VaultError):
        v.read_chunk(f.fid, 0)


def test_cuota(tmp_path):
    v = _vault(tmp_path, MIN_QUOTA)
    v.import_bytes(b"a" * (MIN_QUOTA // 2), "mitad.bin")
    with pytest.raises(QuotaExceeded):
        v.import_bytes(b"b" * (MIN_QUOTA // 2), "otra.bin")
    with pytest.raises(QuotaExceeded):
        v.begin_incoming(MIN_QUOTA, "entrante.bin", "/", "")
    v.set_quota(MIN_QUOTA * 2)
    v.import_bytes(b"b" * (MIN_QUOTA // 2), "otra.bin")
    with pytest.raises(QuotaExceeded):
        v.set_quota(MIN_QUOTA)


def test_carpetas_renombrar_mover(tmp_path):
    v = _vault(tmp_path)
    a = v.import_bytes(b"1", "a.txt", "/x")
    v.import_bytes(b"2", "a.txt", "/x")
    names = sorted(f["name"] for f in v.listdir("/x")["files"])
    assert names == ["a (2).txt", "a.txt"]
    v.rename(a.fid, "b.txt")
    v.move(a.fid, "/y/z")
    assert v.listdir("/y")["folders"] == ["z"]
    assert v.get(a.fid).folder == "/y/z"
    v.rename_folder("/y", "w")
    assert v.get(a.fid).folder == "/w/z"
    v.rmdir("/w")
    with pytest.raises(VaultError):
        v.get(a.fid)
    assert [f["name"] for f in v.search("a")] == ["a (2).txt"]


def test_entrante_por_bloques_desordenados(tmp_path):
    v = _vault(tmp_path)
    data = os.urandom(CHUNK * 2 + 77)
    import hashlib
    inc = v.begin_incoming(len(data), "recibido.bin", "/Recibidos", hashlib.sha256(data).hexdigest(),
                           source={"user": "abc", "nick": "Bea"})
    for i in (2, 0, 1):
        inc.write_chunk(i, data[i * CHUNK:(i + 1) * CHUNK])
    f = inc.finalize()
    assert b"".join(v.iter_chunks(f.fid)) == data
    assert f.source["nick"] == "Bea" and f.folder == "/Recibidos"
    assert v.usage() >= encrypted_size(len(data))
    bad = v.begin_incoming(10, "malo.bin", "/", hashlib.sha256(b"otra cosa").hexdigest())
    bad.write_chunk(0, b"0123456789")
    with pytest.raises(VaultError):
        bad.finalize()


def test_cambiar_contraseña(tmp_path):
    v = _vault(tmp_path)
    f = v.import_bytes(b"datos", "d.txt")
    v.change_passphrase("contraseña larga", "otra contraseña")
    v.lock()
    with pytest.raises(VaultError):
        v.unlock("contraseña larga")
    v.unlock("otra contraseña")
    assert b"".join(v.iter_chunks(f.fid)) == b"datos"


def test_mensajes_cifrados(tmp_path):
    v = _vault(tmp_path)
    s = v.store
    for i in range(5):
        assert s.add_msg("c1", {"id": f"m{i}", "ts": i, "text": f"t{i}"})
    assert not s.add_msg("c1", {"id": "m0", "ts": 0, "text": "dup"})
    assert [m["text"] for m in s.msgs("c1", limit=3)] == ["t2", "t3", "t4"]
    assert [m["text"] for m in s.msgs("c1", limit=10, before=2)] == ["t0", "t1"]
    s.update_msg("c1", {"id": "m1", "ts": 1, "text": "editado"})
    assert s.get_msg("m1")["text"] == "editado"
    v.lock()
    v.unlock("contraseña larga")
    assert v.store.get_msg("m1")["text"] == "editado"
