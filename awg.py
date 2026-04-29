"""Модуль AmneziaWG: генерация ключей, управление peers через UAPI, рендер .conf."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import os
import secrets as pysecrets
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from nacl.bindings import crypto_scalarmult_base

log = logging.getLogger("awg")


# --------------------------------------------------------------------------- #
# Key utilities (Curve25519, совместимо с WireGuard)
# --------------------------------------------------------------------------- #

def _clamp(priv: bytes) -> bytes:
    k = bytearray(priv)
    k[0] &= 248
    k[31] = (k[31] & 127) | 64
    return bytes(k)


def gen_keypair() -> tuple[str, str]:
    """Генерирует пару (private_b64, public_b64)."""
    priv = _clamp(pysecrets.token_bytes(32))
    pub = crypto_scalarmult_base(priv)
    return base64.b64encode(priv).decode(), base64.b64encode(pub).decode()


def gen_preshared() -> str:
    return base64.b64encode(pysecrets.token_bytes(32)).decode()


def pub_from_priv(priv_b64: str) -> str:
    priv = base64.b64decode(priv_b64)
    return base64.b64encode(crypto_scalarmult_base(priv)).decode()


def b64_to_hex(b64: str) -> str:
    return base64.b64decode(b64).hex()


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

@dataclass
class AWGSettings:
    iface: str
    listen_port: int
    server_priv_b64: str
    server_pub_b64: str
    subnet: ipaddress.IPv4Network
    dns: str
    mtu: int
    public_endpoint: str
    jc: int
    jmin: int
    jmax: int
    s1: int
    s2: int
    h1: int
    h2: int
    h3: int
    h4: int

    @classmethod
    def from_env(cls) -> "AWGSettings":
        subnet = ipaddress.IPv4Network(os.getenv("AWG_SUBNET", "10.66.66.0/24"))
        priv = os.getenv("AWG_SERVER_PRIVATE_KEY", "").strip()
        pub = os.getenv("AWG_SERVER_PUBLIC_KEY", "").strip()
        if not priv:
            priv, pub = gen_keypair()
            log.warning("AWG_SERVER_PRIVATE_KEY не задан — сгенерирован временный. "
                        "Запишите в .env для стабильности.")
        if not pub:
            pub = pub_from_priv(priv)
        return cls(
            iface=os.getenv("AWG_IFACE", "awg0"),
            listen_port=int(os.getenv("AWG_LISTEN_PORT", "51820")),
            server_priv_b64=priv,
            server_pub_b64=pub,
            subnet=subnet,
            dns=os.getenv("AWG_DNS", "1.1.1.1,1.0.0.1"),
            mtu=int(os.getenv("AWG_MTU", "1280")),
            public_endpoint=os.getenv("AWG_PUBLIC_ENDPOINT", "").strip()
            or f"127.0.0.1:{os.getenv('AWG_LISTEN_PORT', '51820')}",
            jc=int(os.getenv("AWG_JC", "4")),
            jmin=int(os.getenv("AWG_JMIN", "40")),
            jmax=int(os.getenv("AWG_JMAX", "70")),
            s1=int(os.getenv("AWG_S1", "0")),
            s2=int(os.getenv("AWG_S2", "0")),
            h1=int(os.getenv("AWG_H1", "1")),
            h2=int(os.getenv("AWG_H2", "2")),
            h3=int(os.getenv("AWG_H3", "3")),
            h4=int(os.getenv("AWG_H4", "4")),
        )

    def server_ip(self) -> ipaddress.IPv4Address:
        return self.subnet.network_address + 1


# --------------------------------------------------------------------------- #
# UAPI — говорим с amneziawg-go по юникс-сокету
# --------------------------------------------------------------------------- #

class UAPIError(RuntimeError):
    pass


class AWGManager:
    """Обёртка над UAPI amneziawg-go (userspace).

    amneziawg-go создаёт UNIX сокет по пути:
        /var/run/amneziawg/<iface>.sock
    Протокол — текстовый, key=value\\n, блок заканчивается пустой строкой.
    """

    def __init__(self, settings: AWGSettings):
        self.s = settings
        self.sock_path = f"/var/run/amneziawg/{settings.iface}.sock"

    # ---------- низкоуровневое чтение/запись UAPI ---------- #

    async def _send_recv(self, req: str) -> str:
        reader, writer = await asyncio.open_unix_connection(self.sock_path)
        try:
            writer.write(req.encode())
            await writer.drain()
            data = await reader.read(64 * 1024)
            return data.decode(errors="replace")
        finally:
            writer.close()
            with _suppress(Exception):
                await writer.wait_closed()

    async def get(self) -> dict[str, str]:
        """Возвращает плоский dict: последние peer-секции хранятся по ключу peer:<pubkey_hex>:field."""
        txt = await self._send_recv("get=1\n\n")
        res: dict[str, str] = {}
        current_peer: Optional[str] = None
        for line in txt.splitlines():
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k == "public_key":
                current_peer = v
                res[f"peer:{v}:_exists"] = "1"
            elif current_peer:
                res[f"peer:{current_peer}:{k}"] = v
            else:
                res[k] = v
        return res

    async def set_server(self) -> None:
        """Инициализация серверного интерфейса (без peers)."""
        req = [
            "set=1",
            f"private_key={b64_to_hex(self.s.server_priv_b64)}",
            f"listen_port={self.s.listen_port}",
            f"jc={self.s.jc}",
            f"jmin={self.s.jmin}",
            f"jmax={self.s.jmax}",
            f"s1={self.s.s1}",
            f"s2={self.s.s2}",
            f"h1={self.s.h1}",
            f"h2={self.s.h2}",
            f"h3={self.s.h3}",
            f"h4={self.s.h4}",
            "",
            "",
        ]
        out = await self._send_recv("\n".join(req))
        if "errno=0" not in out:
            raise UAPIError(f"awg set_server failed:\n{out}")

    async def add_peer(self, pub_b64: str, allowed_ip: str,
                       preshared_b64: Optional[str] = None) -> None:
        lines = [
            "set=1",
            f"public_key={b64_to_hex(pub_b64)}",
            f"allowed_ip={allowed_ip}",
            "replace_allowed_ips=true",
        ]
        if preshared_b64:
            lines.append(f"preshared_key={b64_to_hex(preshared_b64)}")
        lines += ["", ""]
        out = await self._send_recv("\n".join(lines))
        if "errno=0" not in out:
            raise UAPIError(f"add_peer failed:\n{out}")

    async def remove_peer(self, pub_b64: str) -> None:
        req = "\n".join([
            "set=1",
            f"public_key={b64_to_hex(pub_b64)}",
            "remove=true",
            "",
            "",
        ])
        out = await self._send_recv(req)
        if "errno=0" not in out:
            raise UAPIError(f"remove_peer failed:\n{out}")

    async def list_peers(self) -> list[dict[str, str]]:
        data = await self.get()
        peers: dict[str, dict[str, str]] = {}
        for k, v in data.items():
            if not k.startswith("peer:"):
                continue
            _, pub, field = k.split(":", 2)
            peers.setdefault(pub, {"public_key": pub})[field] = v
        return list(peers.values())

    # ---------- выдача IP ---------- #

    async def next_free_ip(self, taken_ips: set[str]) -> ipaddress.IPv4Address:
        host_ips = list(self.s.subnet.hosts())
        # .1 занят сервером
        server = self.s.server_ip()
        taken = set(taken_ips) | {str(server)}
        for ip in host_ips:
            if str(ip) == str(server):
                continue
            if str(ip) not in taken:
                return ip
        raise RuntimeError("Не осталось свободных IP в подсети")

    # ---------- .conf рендеринг ---------- #

    def render_client_config(self, *, client_priv_b64: str, client_ip: str,
                             preshared_b64: Optional[str] = None) -> str:
        lines = [
            "[Interface]",
            f"PrivateKey = {client_priv_b64}",
            f"Address = {client_ip}/32",
            f"DNS = {self.s.dns}",
            f"MTU = {self.s.mtu}",
            f"Jc = {self.s.jc}",
            f"Jmin = {self.s.jmin}",
            f"Jmax = {self.s.jmax}",
            f"S1 = {self.s.s1}",
            f"S2 = {self.s.s2}",
            f"H1 = {self.s.h1}",
            f"H2 = {self.s.h2}",
            f"H3 = {self.s.h3}",
            f"H4 = {self.s.h4}",
            "",
            "[Peer]",
            f"PublicKey = {self.s.server_pub_b64}",
        ]
        if preshared_b64:
            lines.append(f"PresharedKey = {preshared_b64}")
        lines += [
            "AllowedIPs = 0.0.0.0/0",
            f"Endpoint = {self.s.public_endpoint}",
            "PersistentKeepalive = 25",
        ]
        return "\n".join(lines) + "\n"


from contextlib import suppress as _suppress  # noqa: E402
