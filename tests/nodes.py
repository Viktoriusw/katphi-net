"""Fábrica de nodos para los tests: el nodo común con los módulos pedidos."""
from katnet.node import NetNode
from katnet_chat.core.service import ChatFeature
from katnet_files.core.service import FilesFeature
from katnet_tv.core.service import TVFeature


def make_node(data_dir, settings=None, *, tv=True, chat=True, files=True,
              enable_rtmp=True, enable_http=True) -> NetNode:
    feats = []
    if tv:
        feats.append(TVFeature(enable_rtmp=enable_rtmp, enable_http=enable_http))
    if chat:
        feats.append(ChatFeature())
    if files:
        feats.append(FilesFeature())
    return NetNode(data_dir, settings, features=feats)


# Compatibilidad con los tests de la versión de un solo plugin
TVNode = make_node
