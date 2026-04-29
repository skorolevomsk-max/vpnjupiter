#!/usr/bin/env python3
"""Генерация пары ключей AmneziaWG (Curve25519 — совместимо с WireGuard)."""
import base64
import sys

try:
    from nacl.bindings import crypto_scalarmult_base
except ImportError:
    sys.stderr.write("ERROR: нужен pip install pynacl\n")
    sys.exit(1)

import secrets as pysecrets


def clamp(priv: bytes) -> bytes:
    k = bytearray(priv)
    k[0] &= 248
    k[31] = (k[31] & 127) | 64
    return bytes(k)


priv = clamp(pysecrets.token_bytes(32))
pub = crypto_scalarmult_base(priv)

print(f"AWG_SERVER_PRIVATE_KEY={base64.b64encode(priv).decode()}")
print(f"AWG_SERVER_PUBLIC_KEY={base64.b64encode(pub).decode()}")
