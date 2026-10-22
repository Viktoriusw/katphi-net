#!/usr/bin/env python3
"""Nodo de Katphi Net sin interfaz (arranque, buzones, relay, repetidor o emisión).

    python3 tools/katnet_node.py --help
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from katnet.headless import main  # noqa: E402

if __name__ == "__main__":
    main(sys.argv[1:])
