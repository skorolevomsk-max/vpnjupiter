#!/usr/bin/env bash
# Запускает amneziawg-go (userspace) и настраивает интерфейс.
# Требует: sudo, /dev/net/tun, /home/ubuntu/vpn-bot/bin/amneziawg-go, .env рядом.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
cd "$HERE"

if [ ! -f .env ]; then
  echo "ERROR: $HERE/.env not found"
  exit 1
fi

# shellcheck disable=SC1091
set -a; source .env; set +a

: "${AWG_IFACE:=awg0}"
: "${AWG_LISTEN_PORT:=51820}"
: "${AWG_SUBNET:=10.66.66.0/24}"
: "${AWG_MTU:=1280}"
SERVER_IP=$(python3 -c "import ipaddress,os; n=ipaddress.IPv4Network('$AWG_SUBNET'); print(n.network_address + 1)")
PREFIX=$(python3 -c "import ipaddress; print(ipaddress.IPv4Network('$AWG_SUBNET').prefixlen)")

# Удаляем старый интерфейс, если остался
sudo ip link del "$AWG_IFACE" 2>/dev/null || true
sudo rm -f "/var/run/amneziawg/$AWG_IFACE.sock" 2>/dev/null || true
sudo mkdir -p /var/run/amneziawg

# Запускаем демон amneziawg-go в foreground
echo "Starting amneziawg-go on $AWG_IFACE (port $AWG_LISTEN_PORT)"
sudo -E WG_PROCESS_FOREGROUND=1 \
  "$HERE/bin/amneziawg-go" -f "$AWG_IFACE" &
AWGPID=$!

# Ждём появления сокета
for i in $(seq 1 20); do
  if [ -S "/var/run/amneziawg/$AWG_IFACE.sock" ]; then
    break
  fi
  sleep 0.25
done
if [ ! -S "/var/run/amneziawg/$AWG_IFACE.sock" ]; then
  echo "ERROR: awg socket not appeared"
  kill "$AWGPID" || true
  exit 1
fi

# Делаем сокет доступным обычному пользователю ubuntu
sudo chmod 666 "/var/run/amneziawg/$AWG_IFACE.sock"

# Настраиваем IP и MTU
sudo ip addr add "$SERVER_IP/$PREFIX" dev "$AWG_IFACE"
sudo ip link set mtu "$AWG_MTU" up dev "$AWG_IFACE"

# NAT наружу через eth0
ETHIFACE=$(ip -4 route get 1.1.1.1 | awk '/dev/ {for(i=1;i<=NF;i++) if ($i=="dev") print $(i+1); exit}')
sudo iptables -t nat -C POSTROUTING -s "$AWG_SUBNET" -o "$ETHIFACE" -j MASQUERADE 2>/dev/null || \
  sudo iptables -t nat -A POSTROUTING -s "$AWG_SUBNET" -o "$ETHIFACE" -j MASQUERADE
sudo iptables -C FORWARD -i "$AWG_IFACE" -j ACCEPT 2>/dev/null || \
  sudo iptables -A FORWARD -i "$AWG_IFACE" -j ACCEPT
sudo iptables -C FORWARD -o "$AWG_IFACE" -j ACCEPT 2>/dev/null || \
  sudo iptables -A FORWARD -o "$AWG_IFACE" -j ACCEPT
echo 1 | sudo tee /proc/sys/net/ipv4/ip_forward >/dev/null

echo "AmneziaWG up on $AWG_IFACE ($SERVER_IP/$PREFIX), listening UDP $AWG_LISTEN_PORT"
echo "Bot will configure private_key + obfuscation params on startup"
wait "$AWGPID"
