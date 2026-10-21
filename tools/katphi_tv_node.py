#!/usr/bin/env python3
"""Nodo de Katphi TV sin interfaz (arranque, relay, repetidor o emisión).

    python3 tools/katphi_tv_node.py --help
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from katphi_tv.core.headless import main  # noqa: E402

if __name__ == "__main__":
    main(sys.argv[1:])
