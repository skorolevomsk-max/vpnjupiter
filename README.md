# tg-vpn-bot (vpnjupiter)

Telegram-бот для продажи подписок на **AmneziaWG** VPN-сервер.

AmneziaWG — это форк WireGuard с обфускацией пакетов, разработанный командой
Amnezia. Работает там, где классический WireGuard заблокирован DPI (в т.ч. в РФ
и Иране). Официальные клиенты: <https://amnezia.org/downloads>.

## Возможности

- 🛒 Каталог тарифов (CRUD в админке)
- 💳 Оплаты: **CryptoBot**, **YooKassa**, **Telegram Stars**, ручной перевод по карте
- 🔐 Автогенерация клиентского `.conf` + QR-кода после оплаты
- ⏳ Автоистечение подписок (раз в минуту удаляются peer'ы с истекшим сроком)
- 👥 Админ: статистика, список подписок, выдать подписку вручную, рассылка,
  реквизиты, текст инструкции
- 🛡 Все обфускационные параметры (Jc/Jmin/Jmax/S1/S2/H1..H4) конфигурируются
  через `.env` и автоматически применяются к серверу и клиентским конфигам
- ⚙️ Работает без kernel-модуля (userspace `amneziawg-go` через `/dev/net/tun`)

## Архитектура

```
┌──────────────┐      Telegram      ┌────────────┐
│ пользователь │ ─────────────────▶ │  bot.py    │
└──────────────┘                    │ (aiogram)  │
                                    └─────┬──────┘
                                          │ UAPI (unix socket)
                                          ▼
                              ┌──────────────────────────┐
                              │   amneziawg-go (root)    │
                              │   iface awg0, UDP:51820  │
                              └───────┬──────────────────┘
                                      │
                                      ▼
                              NAT → iptables MASQUERADE
                              → internet
```

## Быстрый старт (Ubuntu 22.04+)

### 1. Зависимости

```bash
sudo apt-get update
sudo apt-get install -y golang-go git python3-pip python3-venv iptables qrencode
# Ubuntu 22.04 везёт go 1.18, нам нужен 1.23+:
curl -sL https://go.dev/dl/go1.23.4.linux-amd64.tar.gz -o /tmp/go.tar.gz
sudo rm -rf /usr/local/go && sudo tar -C /usr/local -xzf /tmp/go.tar.gz
export PATH=/usr/local/go/bin:$PATH
```

### 2. Сборка amneziawg-go

```bash
git clone https://github.com/amnezia-vpn/amneziawg-go.git /tmp/awg-go
cd /tmp/awg-go
go build -o "$PWD/bin/amneziawg-go" .   # положите бинарь в ./bin/
```

### 3. Клон и настройка бота

```bash
git clone https://github.com/skorolevomsk-max/vpnjupiter.git
cd vpnjupiter
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# ключи сервера
python server/make_server_keys.py    # выведет 2 строки — скопируйте в .env

cp .env.example .env
# Заполните BOT_TOKEN, ADMIN_IDS, LOG_CHANNEL_ID, AWG_PUBLIC_ENDPOINT,
# AWG_SERVER_PRIVATE_KEY, AWG_SERVER_PUBLIC_KEY, (опц.) CRYPTO_PAY_TOKEN,
# YOOKASSA_SHOP_ID/SECRET_KEY.
```

### 4. Запуск VPN-сервера и бота

```bash
# 1. Демон amneziawg-go (создаёт TUN, слушает UDP):
./server/awg-start.sh &

# 2. Бот (в другой консоли или под systemd):
source .venv/bin/activate
python bot.py
```

Бот на старте подключается к UAPI-сокету `/var/run/amneziawg/awg0.sock`,
загружает `private_key` + обфускационные параметры, восстанавливает peer'ы из
БД. После этого можно принимать покупки.

### 5. Клиент

Купив подписку в боте, пользователь получит файл `vpn-{id}.conf` и QR-код.
Импорт в Android/iOS: приложение AmneziaVPN → «+» → «Импорт из файла» или
сканировать QR.

## Переменные `.env`

См. `.env.example`. Ключевые:

- `BOT_TOKEN` — токен бота от `@BotFather`
- `ADMIN_IDS` — tg id админов через запятую (смотреть в `@userinfobot`)
- `LOG_CHANNEL_ID` — канал/чат для модерации ручных оплат (`-100xxxxxxxxxx`)
- `AWG_PUBLIC_ENDPOINT` — публичный адрес `host:port`, куда коннектятся клиенты
- `AWG_SERVER_PRIVATE_KEY` / `AWG_SERVER_PUBLIC_KEY` — пара ключей сервера
- `AWG_JC`, `AWG_JMIN`, `AWG_JMAX`, `AWG_S1`, `AWG_S2`, `AWG_H1..H4` —
  обфускационные параметры, одинаковые на сервере и клиентах
- `CRYPTO_PAY_TOKEN` — токен `@CryptoBot` (пусто = выключено)
- `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY` — YooKassa (оба = пусто → выключено)
- `STARS_ENABLED=true` — продажа через Telegram Stars
- `STARS_PER_RUB=0.2` — курс (0.2 = 2 Stars за 10 ₽)

## База данных

SQLite, файл по умолчанию `vpn.db`:

- `users(tg_id, username, full_name, balance_kop, created_at)`
- `tariffs(id, name, days, price_kop, star_price, is_active, position)`
- `subscriptions(id, user_id, tariff_id, client_priv_b64, client_pub_b64,
  preshared_b64, client_ip, expires_at, status)`
- `payments(id, user_id, tariff_id, subscription_id, method, amount_kop,
  status, invoice_id, moderation_msg_id, created_at)`
- `settings(key, value)`

## systemd-юнит (пример)

```ini
# /etc/systemd/system/awg-go.service
[Unit]
Description=AmneziaWG userspace (amneziawg-go)
After=network.target

[Service]
Type=simple
ExecStart=/home/ubuntu/vpnjupiter/server/awg-start.sh
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/vpn-bot.service
[Unit]
Description=Telegram VPN bot
After=awg-go.service
Requires=awg-go.service

[Service]
Type=simple
WorkingDirectory=/home/ubuntu/vpnjupiter
ExecStart=/home/ubuntu/vpnjupiter/.venv/bin/python bot.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Лицензия

MIT (см. `LICENSE` если добавите).
