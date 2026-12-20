# AtlasHost Docker VPS Manager

Discord VPS manager using **Docker containers** (not LXC containers). The bot creates systemd-based Docker VPS containers and enables nested Docker so a user can attempt to run services such as Pterodactyl Wings inside their VPS.

## Included

- `bot.py` — Discord bot source.
- `host_setup.sh` — installs Docker Engine and Python tooling on a Debian/Ubuntu host.
- `requirements.txt` — Python dependencies.
- `.env.example` — configuration template.
- `atlashost.service` — systemd unit for 24/7 operation.

## Supported guest OS choices

The current bot offers:
- Ubuntu 22.04
- Ubuntu 24.04
- Debian 12

The host setup script supports Debian/Ubuntu hosts. The guest OS choices are Docker images; they are not LXC root filesystems.

## Requirements

- Dedicated Debian/Ubuntu Linux VPS or server with systemd.
- Root access for Docker host setup and Docker API access.
- Working internet and Discord bot token.
- Enough host RAM, CPU and disk for the VPS containers.

**Security warning:** Docker API access is effectively host-root access. The bot's created VPS containers use privileged mode and relaxed AppArmor/cgroup settings to support nested Docker. Only run this on a dedicated host and only provision accounts you trust. Never mount `/var/run/docker.sock` inside customer containers. Privileged nested Docker is not a strong security boundary.

## Install

Upload/extract this package on the host, then:

```bash
cd /root/AtlasHost_Docker_Bot_Package
chmod +x host_setup.sh
bash host_setup.sh

mkdir -p /opt/atlashost
cp bot.py requirements.txt .env.example atlashost.service /opt/atlashost/
cd /opt/atlashost

python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

cp .env.example .env
nano .env
chmod 600 .env
```

Set `DISCORD_TOKEN` and `ADMIN_USER_IDS` in `.env`. `ADMIN_USER_IDS` accepts comma-separated Discord user IDs. `ADMIN_ROLE_ID` is optional. Pterodactyl API settings are optional and should be left blank unless you have a correctly scoped Application API key.

## Run a foreground test

```bash
cd /opt/atlashost
./venv/bin/python bot.py
```

If it logs in successfully, stop it with `Ctrl+C`.

## Enable 24/7 service

```bash
cp /opt/atlashost/atlashost.service /etc/systemd/system/atlashost.service
systemctl daemon-reload
systemctl enable --now atlashost
systemctl status atlashost --no-pager
```

Logs:

```bash
journalctl -u atlashost -f
```

Restart / stop / start:

```bash
systemctl restart atlashost
systemctl stop atlashost
systemctl start atlashost
```

## Important notes

1. Nested Docker is host-kernel dependent. `docker info` inside a newly provisioned guest is checked by the bot, but success on one host does not guarantee every host/provider supports it.
2. Pterodactyl Wings may require additional networking, cgroup, storage-driver and kernel support. Test Wings on a disposable VPS before offering it to users. This package does not guarantee Wings compatibility.
3. Do not advertise disk limits as enforced unless a separate storage quota mechanism has been configured and tested. A stored disk value alone does not enforce a quota.
4. Hardware strings displayed by the bot are presentation values and do not change the physical host CPU/GPU.
5. Keep backups of `/opt/atlashost/atlashost.db` and `/var/lib/docker`. Do not delete either when updating.
6. Never publish `.env`, bot tokens, API keys, SSHX URLs, or database files.

## Update bot source

Stop the service, back up the database, replace `bot.py`, reinstall requirements, then restart:

```bash
systemctl stop atlashost
cp /opt/atlashost/atlashost.db /opt/atlashost/atlashost.db.backup 2>/dev/null || true
# Copy the new bot.py and requirements.txt into /opt/atlashost
cd /opt/atlashost
./venv/bin/pip install -r requirements.txt
systemctl start atlashost
```
