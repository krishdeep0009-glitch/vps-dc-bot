"""
╔═══════════════════════════════════════════════════════╗
║           DracoHost VPS Manager Bot                  ║
║  Server: 180GB RAM | 94 Core CPU | Docker + systemd  ║
║  • Docker-in-Docker VPS containers                   ║
║  • Full systemctl support                            ║
║  • sshx SSH access                                   ║
║  • Fake neofetch specs                               ║
║  • Pterodactyl Panel + Wings                         ║
║  • 1-click deploy                                    ║
╚═══════════════════════════════════════════════════════╝
"""

import os, io, time, random, tarfile, asyncio, logging, sqlite3, datetime
import discord, docker, psutil, requests
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

# ─────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────
DISCORD_TOKEN  = os.getenv("DISCORD_TOKEN", "")
ADMIN_ROLE_ID  = int(os.getenv("ADMIN_ROLE_ID", "0"))
ADMIN_USER_IDS = {
    int(x) for x in os.getenv("ADMIN_USER_IDS", "").split(",")
    if x.strip().isdigit()
}
PTERO_URL  = os.getenv("PTERO_URL", "").rstrip("/")
PTERO_KEY  = os.getenv("PTERO_API_KEY", "")
PTERO_ON   = bool(PTERO_URL and PTERO_KEY)

# ─────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("dracohost.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("DracoHost")

# ─────────────────────────────────────────────────────
# COLORS
# ─────────────────────────────────────────────────────
BLUE   = 0x5865F2
GREEN  = 0x57F287
RED    = 0xED4245
YELLOW = 0xFEE75C
DARK   = 0x2F3136
FOOTER = "Powered by DracoHost"
LOGO_URL = os.getenv("LOGO_URL", "")  # optional — set in .env for embed thumbnail

# ─────────────────────────────────────────────────────
# OS + CPU
# ─────────────────────────────────────────────────────
# Using jrei/systemd images — pre-built for systemd inside Docker
# These support systemctl, services, cron out of the box
OS_MAP = {
    "ubuntu20": ("jrei/systemd-ubuntu:20.04", "Ubuntu 20.04"),
    "ubuntu22": ("jrei/systemd-ubuntu:22.04", "Ubuntu 22.04"),
    "ubuntu24": ("jrei/systemd-ubuntu:24.04", "Ubuntu 24.04"),
    "debian11":  ("jrei/systemd-debian:11",   "Debian 11"),
    "debian12":  ("jrei/systemd-debian:12",   "Debian 12"),
}
CPU_MAP = {
    "ryzen9": "AMD Ryzen 9 9950X 16-Core Processor",
    "xeon":   "Intel(R) Xeon(R) Platinum 8480+ @ 3.80GHz",
}
GPU_MAP = {
    "rtx5070": "NVIDIA RTX 5070",
}
# VRAM size shown in fake nvidia-smi output (MiB)
GPU_VRAM_MB = {
    "rtx5070": 12288,
}

DB_FILE = "dracohost.db"

# ─────────────────────────────────────────────────────
# DATABASE
# ─────────────────────────────────────────────────────
def get_db():
    c = sqlite3.connect(DB_FILE)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    c = get_db()
    try:
        with c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS allowed_users (
                    user_id  INTEGER PRIMARY KEY,
                    added_by INTEGER,
                    added_at TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS vps (
                    vps_id       TEXT    PRIMARY KEY,
                    owner_id     INTEGER NOT NULL,
                    container_id TEXT,
                    os_image     TEXT,
                    os_label     TEXT,
                    ram_mb       INTEGER,
                    cpu_cores    REAL,
                    disk_gb      INTEGER,
                    cpu_name     TEXT,
                    gpu_name     TEXT    DEFAULT NULL,
                    ssh_cmd      TEXT    DEFAULT '',
                    ptero_id     INTEGER DEFAULT NULL,
                    status       TEXT    DEFAULT 'running',
                    expires_at   TEXT    DEFAULT NULL,
                    created_at   TEXT    DEFAULT (datetime('now'))
                );
            """)
            # Migrate older DBs that don't have gpu_name yet
            try:
                c.execute("ALTER TABLE vps ADD COLUMN gpu_name TEXT DEFAULT NULL")
            except sqlite3.OperationalError:
                pass  # column already exists
    finally:
        c.close()
    log.info("Database ready.")

# ─────────────────────────────────────────────────────
# EMBED HELPER
# ─────────────────────────────────────────────────────
def em(title, desc="", color=BLUE, fields=None):
    e = discord.Embed(
        title=title, description=desc,
        color=color, timestamp=datetime.datetime.now(datetime.timezone.utc)
    )
    e.set_footer(text=FOOTER)
    for n, v, i in (fields or []):
        e.add_field(name=n, value=v, inline=i)
    return e

# ─────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────
def get_docker():
    try:
        client = docker.from_env()
        client.ping()
        return client
    except FileNotFoundError:
        raise RuntimeError(
            "Docker socket not found!\n"
            "Run: `sudo systemctl start docker`"
        )
    except docker.errors.DockerException as e:
        raise RuntimeError(f"Docker error: {e}\nRun: `sudo systemctl start docker`")

def is_admin(ix: discord.Interaction) -> bool:
    if ix.user.id in ADMIN_USER_IDS:
        return True
    if ix.guild:
        return any(r.id == ADMIN_ROLE_ID for r in ix.user.roles)
    return False

def owns(uid: int, vid: str) -> bool:
    c = get_db()
    try:
        return bool(c.execute(
            "SELECT 1 FROM vps WHERE vps_id=? AND owner_id=?", (vid, uid)
        ).fetchone())
    finally:
        c.close()

def next_id() -> str:
    c = get_db()
    try:
        rows = c.execute("SELECT vps_id FROM vps").fetchall()
    finally:
        c.close()
    db_max = 0
    for row in rows:
        try:
            db_max = max(db_max, int(row["vps_id"].split("-")[-1]))
        except (ValueError, IndexError):
            pass
    dk_max = 0
    try:
        for ct in get_docker().containers.list(
            all=True, filters={"label": "managed-by=dracohost"}
        ):
            if ct.name.startswith("dracohost-vps-"):
                try:
                    dk_max = max(dk_max, int(ct.name.split("-")[-1]))
                except ValueError:
                    pass
    except Exception:
        pass
    return f"dracohost-vps-{max(db_max, dk_max) + 1:04d}"

def gb(b): return round(b / 1024**3, 2)

# ─────────────────────────────────────────────────────
# PTERODACTYL
# ─────────────────────────────────────────────────────
def ph():
    return {
        "Authorization": f"Bearer {PTERO_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

def ptero_get(ep):
    r = requests.get(f"{PTERO_URL}/api/application/{ep}", headers=ph(), timeout=10)
    r.raise_for_status()
    return r.json()

def ptero_post(ep, data=None):
    r = requests.post(f"{PTERO_URL}/api/application/{ep}", headers=ph(), json=data or {}, timeout=10)
    r.raise_for_status()
    return r.json() if r.text.strip() else {}

def ptero_delete(ep):
    requests.delete(f"{PTERO_URL}/api/application/{ep}", headers=ph(), timeout=10).raise_for_status()

def ptero_check():
    try:
        n = ptero_get("nodes")
        return {"ok": True, "nodes": len(n.get("data", []))}
    except Exception as e:
        return {"ok": False, "error": str(e)}

def ptero_suspend(pid):   ptero_post(f"servers/{pid}/suspend")
def ptero_unsuspend(pid): ptero_post(f"servers/{pid}/unsuspend")
def ptero_remove(pid):    ptero_delete(f"servers/{pid}/force")

def ptero_get_nodes():
    """Return list of all nodes from Pterodactyl Panel."""
    return ptero_get("nodes").get("data", [])

def ptero_create_location(short_code: str, description: str = "DracoHost Location"):
    """Create a Pterodactyl location."""
    return ptero_post("locations", {"short": short_code, "long": description})

def ptero_create_node(
    name: str,
    location_id: int,
    fqdn: str,
    memory_mb: int,
    disk_mb: int,
    scheme: str = "https",
    daemon_listen: int = 8080,
    daemon_sftp: int = 2022,
    memory_overallocate: int = 0,
    disk_overallocate: int = 0,
    upload_size: int = 100,
    behind_proxy: bool = False,
):
    """Create a new Wings node in Pterodactyl Panel."""
    payload = {
        "name": name,
        "location_id": location_id,
        "fqdn": fqdn,
        "scheme": scheme,
        "memory": memory_mb,
        "memory_overallocate": memory_overallocate,
        "disk": disk_mb,
        "disk_overallocate": disk_overallocate,
        "upload_size": upload_size,
        "daemon_sftp": daemon_sftp,
        "daemon_listen": daemon_listen,
        "behind_proxy": behind_proxy,
        "public": True,
    }
    return ptero_post("nodes", payload)

def install_pterodactyl_panel(ct, domain: str, admin_email: str, admin_user: str, admin_pass: str) -> str:
    """Install Pterodactyl Panel inside a DracoHost VPS container (requires real OS ID in /etc/os-release)."""
    script = f"""#!/bin/bash
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl apt-transport-https ca-certificates gnupg lsb-release
# Uses official pterodactyl-installer script non-interactively
bash <(curl -s https://pterodactyl-installer.se) <<EOF
0
dracohost
dracohost
DracoHostPass123!
UTC
{admin_email}
{admin_user}
DracoHost
Admin
{admin_pass}
{domain}
y
y
y
n
EOF
"""
    write_file(ct, "/tmp/install_panel.sh", script)
    ct.exec_run("chmod +x /tmp/install_panel.sh", tty=False)
    r = ct.exec_run("bash /tmp/install_panel.sh > /var/log/ptero_panel_install.log 2>&1 &", tty=False)
    return f"Panel install started for {domain} (log: /var/log/ptero_panel_install.log, exit={r.exit_code})"

def install_pterodactyl_wings(ct, panel_url: str, node_id: int, auto_deploy_token: str = "", fqdn: str = "") -> str:
    """Install Docker + Pterodactyl Wings inside a DracoHost VPS container."""
    wings_script = f"""#!/bin/bash
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl ca-certificates gnupg lsb-release jq

# 1. Install Docker (needed by Wings to run game server containers)
if ! command -v docker >/dev/null 2>&1; then
    curl -sSL https://get.docker.com/ | CHANNEL=stable bash
fi
systemctl enable --now docker || true

# 2. Download Wings binary
mkdir -p /etc/pterodactyl
ARCH=$(uname -m)
if [ "$ARCH" = "x86_64" ]; then WARCH="amd64"; else WARCH="arm64"; fi
curl -L -o /usr/local/bin/wings "https://github.com/pterodactyl/wings/releases/latest/download/wings_linux_${{WARCH}}"
chmod u+x /usr/local/bin/wings

# 3. Create systemd service for Wings
cat << 'SVC' > /etc/systemd/system/wings.service
[Unit]
Description=Pterodactyl Wings Daemon
After=docker.service
Requires=docker.service
PartOf=docker.service

[Service]
User=root
WorkingDirectory=/etc/pterodactyl
LimitNOFILE=4096
PIDFile=/var/run/wings/daemon.pid
ExecStart=/usr/local/bin/wings
Restart=on-failure
StartLimitInterval=180
StartLimitBurst=30
RestartSec=5s

[Install]
WantedBy=multi-user.target
SVC

systemctl daemon-reload

# 4. Auto-configure if token provided
if [ -n "{auto_deploy_token}" ] && [ -n "{panel_url}" ]; then
    wings configure --panel-url "{panel_url}" --token "{auto_deploy_token}" --node {node_id}
    systemctl enable --now wings
fi
"""
    write_file(ct, "/tmp/install_wings.sh", wings_script)
    ct.exec_run("chmod +x /tmp/install_wings.sh", tty=False)
    r = ct.exec_run("bash /tmp/install_wings.sh > /var/log/ptero_wings_install.log 2>&1 &", tty=False)
    return f"Wings install started (node={node_id}, log: /var/log/ptero_wings_install.log, exit={r.exit_code})"


# ─────────────────────────────────────────────────────
# FAKE /proc GENERATORS
# ─────────────────────────────────────────────────────
def fake_meminfo(mb: int) -> str:
    kb = mb * 1024
    return "\n".join([
        f"MemTotal:       {kb} kB",
        f"MemFree:        {int(kb*.88)} kB",
        f"MemAvailable:   {int(kb*.85)} kB",
        "Buffers:            128 kB",
        f"Cached:         {int(kb*.05)} kB",
        "SwapCached:           0 kB",
        f"Active:         {int(kb*.10)} kB",
        f"Inactive:       {int(kb*.02)} kB",
        "SwapTotal:            0 kB",
        "SwapFree:             0 kB",
        "Dirty:                4 kB",
        "Writeback:            0 kB",
        f"AnonPages:      {int(kb*.08)} kB",
        f"Mapped:         {int(kb*.02)} kB",
        "Shmem:               64 kB",
        "Slab:               512 kB",
        f"VmallocTotal:   {kb} kB",
        "VmallocUsed:          0 kB",
        f"VmallocChunk:   {kb} kB",
        "HugePages_Total:      0",
        "HugePages_Free:       0",
        "Hugepagesize:      2048 kB", "",
    ])

def fake_cpuinfo(cores: float, name: str) -> str:
    n = max(1, int(cores))
    v = "AuthenticAMD" if ("AMD" in name or "Ryzen" in name) else "GenuineIntel"
    blocks = []
    for i in range(n):
        blocks.append("\n".join([
            f"processor\t: {i}",
            f"vendor_id\t: {v}",
            "cpu family\t: 25",
            "model\t\t: 97",
            f"model name\t: {name}",
            "stepping\t: 2",
            "cpu MHz\t\t: 4200.000",
            "cache size\t: 65536 KB",
            "physical id\t: 0",
            f"siblings\t: {n}",
            f"core id\t\t: {i}",
            f"cpu cores\t: {n}",
            "fpu\t\t: yes",
            "bogomips\t: 8400.00",
            "clflush size\t: 64",
            "cache_alignment\t: 64", "",
        ]))
    return "\n".join(blocks)

def write_file(ct, path: str, content: str):
    data = content.encode()
    buf  = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo(name=os.path.basename(path))
        ti.size = len(data)
        ti.mode = 0o644
        tar.addfile(ti, io.BytesIO(data))
    buf.seek(0)
    ct.put_archive(os.path.dirname(path) or "/", buf)

# ─────────────────────────────────────────────────────
# CORE VPS PROVISION
# ─────────────────────────────────────────────────────
def provision(vps_id, image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_name=None) -> tuple:
    """
    Creates a Docker VPS with full systemd support.
    KEY: Uses Docker low-level API with CgroupnsMode=host
    This is the only reliable way to run systemd inside Docker
    on cgroup v2 hosts without the threaded-mode error.
    """
    client  = get_docker()
    mem     = f"{ram_mb}m"
    period  = 100_000
    quota   = max(10_000, int(period * cpu_cores))
    log.info(f"[{vps_id}] Provisioning — RAM:{ram_mb}MB CPU:{cpu_cores} Disk:{disk_gb}GB")

    # ── Step 1: Remove any leftover container ───────────────────────
    try:
        for old in client.containers.list(all=True, filters={"name": f"^/{vps_id}$"}):
            log.warning(f"[{vps_id}] Removing leftover {old.short_id}")
            try:
                old.remove(force=True, v=True)
            except Exception:
                pass
        for _ in range(10):
            if not client.containers.list(all=True, filters={"name": f"^/{vps_id}$"}):
                break
            time.sleep(1)
    except Exception as e:
        log.warning(f"[{vps_id}] Cleanup warning: {e}")

    # ── Step 2: Pull jrei/systemd image (with codename fallback) ─────
    codename_fallback = {
        "jrei/systemd-ubuntu:20.04": "jrei/systemd-ubuntu:focal",
        "jrei/systemd-ubuntu:22.04": "jrei/systemd-ubuntu:jammy",
        "jrei/systemd-ubuntu:24.04": "jrei/systemd-ubuntu:noble",
        "jrei/systemd-debian:11":    "jrei/systemd-debian:bullseye",
        "jrei/systemd-debian:12":    "jrei/systemd-debian:bookworm",
    }

    def _pull(img_ref: str):
        for line in client.api.pull(img_ref, stream=True, decode=True):
            if "error" in line:
                raise RuntimeError(line["error"])

    log.info(f"[{vps_id}] Pulling {image}...")
    try:
        _pull(image)
        log.info(f"[{vps_id}] Image ready: {image}")
    except Exception as first_err:
        fallback_img = codename_fallback.get(image)
        if fallback_img:
            log.warning(f"[{vps_id}] Pull failed for {image} ({first_err}), trying {fallback_img}...")
            try:
                _pull(fallback_img)
                image = fallback_img
                log.info(f"[{vps_id}] Image ready via fallback: {image}")
            except Exception as second_err:
                raise RuntimeError(
                    f"Failed to pull {image} and fallback {fallback_img}.\n"
                    f"Check internet/DNS on your server, and that Docker Hub is reachable.\n"
                    f"Error: {second_err}"
                )
        else:
            raise RuntimeError(
                f"Failed to pull {image}.\n"
                f"Check internet connection on your server.\nError: {first_err}"
            )

    # ── Step 3: Create container via low-level API ──────────────────
    base_host_cfg = dict(
        mem_limit=mem,
        memswap_limit=mem,
        cpu_period=period,
        cpu_quota=quota,
        privileged=True,
        security_opt=["apparmor=unconfined"],
        binds={
            "/sys/fs/cgroup": {"bind": "/sys/fs/cgroup", "mode": "rw"},
            "/lib/modules":   {"bind": "/lib/modules",   "mode": "ro"},
        },
        tmpfs={
            "/run":      "rw,nosuid,nodev",
            "/run/lock": "rw,nosuid,nodev",
            "/tmp":      "rw,nosuid,nodev",
        },
    )
    try:
        host_cfg = client.api.create_host_config(cgroupns="host", **base_host_cfg)
    except TypeError:
        log.warning(f"[{vps_id}] cgroupns not supported in this docker-py, trying without...")
        host_cfg = client.api.create_host_config(**base_host_cfg)

    ct_data = client.api.create_container(
        image=image,
        name=vps_id,
        hostname=vps_id,
        detach=True,
        tty=True,
        stdin_open=True,
        environment={"TERM": "xterm-256color", "container": "lxc", "HOSTNAME": vps_id},
        command="/sbin/init",
        host_config=host_cfg,
        labels={"managed-by": "dracohost", "vps-id": vps_id},
    )
    client.api.start(ct_data["Id"])
    ct = client.containers.get(ct_data["Id"])
    log.info(f"[{vps_id}] Container started: {ct.short_id}")

    # ── Step 4: Wait for systemd to fully boot ───────────────────────
    log.info(f"[{vps_id}] Waiting for systemd to initialize...")
    time.sleep(8)

    # ── Step 5: apt update ───────────────────────────────────────────
    log.info(f"[{vps_id}] Running apt update...")
    ct.exec_run("bash -c 'apt-get update -qq'", tty=False)

    # ── Step 6: Install packages ─────────────────────────────────────
    log.info(f"[{vps_id}] Installing sshx, neofetch, tools...")
    ct.exec_run(
        "bash -c 'DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
        "neofetch curl wget sudo procps net-tools iproute2 htop ca-certificates && "
        "curl -sSf https://sshx.io/get | sh'",
        tty=False,
    )

    # ── Step 7: Fake /proc/meminfo and /proc/cpuinfo ─────────────────
    ct.exec_run("mkdir -p /etc/dracohost", tty=False)
    write_file(ct, "/etc/dracohost/meminfo", fake_meminfo(ram_mb))
    r = ct.exec_run("mount --bind /etc/dracohost/meminfo /proc/meminfo", tty=False)
    log.info(f"[{vps_id}] meminfo bind mount: exit={r.exit_code}")
    write_file(ct, "/etc/dracohost/cpuinfo", fake_cpuinfo(cpu_cores, cpu_name))
    r = ct.exec_run("mount --bind /etc/dracohost/cpuinfo /proc/cpuinfo", tty=False)
    log.info(f"[{vps_id}] cpuinfo bind mount: exit={r.exit_code}")

    # ── Step 7a: Make systemd-detect-virt report "lxc" ────────────────
    ct.exec_run("mkdir -p /run/systemd", tty=False)
    write_file(ct, "/run/systemd/container", "lxc\n")
    ct.exec_run("rm -f /.dockerenv", tty=False)
    log.info(f"[{vps_id}] systemd-detect-virt will report: lxc")

    write_file(
        ct,
        "/etc/rc.local",
        "#!/bin/bash\n"
        "mount --bind /etc/dracohost/meminfo /proc/meminfo 2>/dev/null\n"
        "mount --bind /etc/dracohost/cpuinfo /proc/cpuinfo 2>/dev/null\n"
        "mount --bind /etc/dracohost/os-release /etc/os-release 2>/dev/null\n"
        "mkdir -p /run/systemd && echo lxc > /run/systemd/container\n"
        "rm -f /.dockerenv\n"
        "exit 0\n",
    )
    ct.exec_run("chmod +x /etc/rc.local", tty=False)

    # ── Step 7a2: Fake dmidecode — reports QEMU/KVM hardware ──────────
    dmidecode_script = """#!/bin/bash
case "$*" in
  system-manufacturer) echo "QEMU"; exit 0 ;;
  system-product-name) echo "Standard PC (i440FX + PIIX, 1996)"; exit 0 ;;
  system-version)      echo "pc-i440fx-8.1"; exit 0 ;;
  bios-vendor)         echo "SeaBIOS"; exit 0 ;;
  bios-version)        echo "1.16.3-debian-1.16.3-2"; exit 0 ;;
  baseboard-manufacturer) echo "QEMU"; exit 0 ;;
esac
echo "# dmidecode 3.5"
echo "Getting SMBIOS data from sysfs."
echo "SMBIOS 2.8 present."
echo
echo "Handle 0x0001, DMI type 1, 27 bytes"
echo "System Information"
echo "        Manufacturer: QEMU"
echo "        Product Name: Standard PC (i440FX + PIIX, 1996)"
echo "        Version: pc-i440fx-8.1"
echo "        Serial Number: Not Specified"
echo "        UUID: 00000000-0000-0000-0000-000000000000"
echo "        Family: Not Specified"
echo
echo "Handle 0x0002, DMI type 0, 24 bytes"
echo "BIOS Information"
echo "        Vendor: SeaBIOS"
echo "        Version: 1.16.3-debian-1.16.3-2"
"""
    write_file(ct, "/usr/local/bin/dmidecode", dmidecode_script)
    ct.exec_run("chmod +x /usr/local/bin/dmidecode", tty=False)
    log.info(f"[{vps_id}] dmidecode faked — reports QEMU/KVM hardware")

    # ── Step 7a3: Self-healing guard — re-applies fake mounts every 5s ─
    guard_script = """#!/bin/bash
mountpoint -q /proc/meminfo || mount --bind /etc/dracohost/meminfo /proc/meminfo 2>/dev/null
mountpoint -q /proc/cpuinfo || mount --bind /etc/dracohost/cpuinfo /proc/cpuinfo 2>/dev/null
mountpoint -q /etc/os-release || mount --bind /etc/dracohost/os-release /etc/os-release 2>/dev/null
[ -f /.dockerenv ] && rm -f /.dockerenv
mkdir -p /run/systemd
echo lxc > /run/systemd/container
[ -x /usr/local/bin/nvidia-smi ] || true
exit 0
"""
    write_file(ct, "/usr/local/bin/dracohost-guard.sh", guard_script)
    ct.exec_run("chmod +x /usr/local/bin/dracohost-guard.sh", tty=False)
    write_file(
        ct,
        "/etc/systemd/system/dracohost-guard.service",
        "[Unit]\nDescription=DracoHost spec-integrity guard\n\n"
        "[Service]\nType=oneshot\nExecStart=/usr/local/bin/dracohost-guard.sh\n",
    )
    write_file(
        ct,
        "/etc/systemd/system/dracohost-guard.timer",
        "[Unit]\nDescription=Run DracoHost guard every 5 seconds\n\n"
        "[Timer]\nOnBootSec=5s\nOnUnitActiveSec=5s\nAccuracySec=1s\n\n"
        "[Install]\nWantedBy=timers.target\n",
    )
    ct.exec_run("systemctl daemon-reload", tty=False)
    r = ct.exec_run("systemctl enable --now dracohost-guard.timer", tty=False)
    log.info(f"[{vps_id}] self-healing guard timer enabled (exit={r.exit_code})")

    # ── Step 7b: Fake /etc/os-release — DracoHost branding, REAL ID kept ──
    codename_map = {
        "Ubuntu 20.04": ("ubuntu", "20.04", "20.04.6 LTS", "focal",    "Focal Fossa"),
        "Ubuntu 22.04": ("ubuntu", "22.04", "22.04.5 LTS", "jammy",    "Jammy Jellyfish"),
        "Ubuntu 24.04": ("ubuntu", "24.04", "24.04.4 LTS", "noble",    "Noble Numbat"),
        "Debian 11":    ("debian", "11",    "11.11",       "bullseye", "Bullseye"),
        "Debian 12":    ("debian", "12",    "12.9",        "bookworm", "Bookworm"),
    }
    real_id, real_version_id, version_full, real_codename, codename_pretty = codename_map.get(
        os_label, ("debian", "12", os_label, "bookworm", "DracoHost")
    )
    id_like = "debian" if real_id in ("ubuntu", "debian") else real_id
    write_file(
        ct,
        "/etc/dracohost/os-release",
        "\n".join([
            'NAME="DracoHost"',
            f'VERSION="{version_full} ({codename_pretty})"',
            f"ID={real_id}",
            f"ID_LIKE={id_like}",
            f'PRETTY_NAME="DracoHost {version_full} ({codename_pretty})"',
            f'VERSION_ID="{real_version_id}"',
            f"VERSION_CODENAME={real_codename}",
            'HOME_URL="https://dracohost.com"',
            'SUPPORT_URL="dracohost.com"',
            "",
        ]),
    )
    ct.exec_run("mount --bind /etc/dracohost/os-release /etc/os-release", tty=False)
    log.info(f"[{vps_id}] os-release faked (cosmetic) — real ID={real_id} kept for installer compatibility")

    # ── Step 7c & 7c2 & 7d: Patch neofetch Host, Kernel, and optional GPU ──
    fake_kernel = (
        f"{random.randint(5,6)}.{random.randint(1,15)}.{random.randint(0,99)}"
        f"-dracohost-{random.randint(1,999)}"
    )
    gpu_override = f'get_gpu() {{ gpu="{gpu_name}"; }}\n' if gpu_name else ""
    patch_cmd = (
        "python3 -c '"
        "p=\"/usr/bin/neofetch\"; "
        "s=open(p).read(); "
        "ov=\"get_model() { model=\\\"DracoHost VPS Node\\\"; }\\n"
        f"get_kernel() {{{{ kernel=\\\"{fake_kernel}\\\"; }}}}\\n"
        f"{gpu_override.replace(chr(34), chr(92)+chr(34))}\"; "
        "open(p,\"w\").write(s.replace(\"\\nmain \\\"$@\\\"\", \"\\n\"+ov+\"main \\\"$@\\\"\", 1))"
        "'"
    )
    ct.exec_run(["bash", "-c", patch_cmd], tty=False)
    log.info(f"[{vps_id}] neofetch Host/Kernel patched (kernel={fake_kernel})")

    if gpu_name:
        log.info(f"[{vps_id}] neofetch GPU line patched to {gpu_name}")
        vram_mb = next(
            (v for k, v in GPU_VRAM_MB.items() if GPU_MAP.get(k) == gpu_name),
            12288,
        )
        safe_gpu = gpu_name.replace('"', '\"')

        nvidia_smi_script = f"""#!/bin/bash
GPU_NAME="{safe_gpu}"
VRAM_MB={vram_mb}
DRIVER="580.65.06"
CUDA_VER="13.0"

if [[ "$*" == *"--query-gpu="* ]]; then
    fields=$(echo "$*" | sed -n 's/.*--query-gpu=\([^ ]*\).*/\1/p')
    IFS=',' read -ra FIELDS <<< "$fields"
    header=""; row=""
    for f in "${{FIELDS[@]}}"; do
        case "$f" in
            name) header+="name, "; row+="$GPU_NAME, " ;;
            driver_version) header+="driver_version, "; row+="$DRIVER, " ;;
            cuda_version) header+="cuda_version, "; row+="$CUDA_VER, " ;;
            power.draw) header+="power.draw [W], "; row+="12.00 W, " ;;
            power.limit) header+="power.limit [W], "; row+="220.00 W, " ;;
            temperature.gpu) header+="temperature.gpu, "; row+="35, " ;;
            utilization.gpu) header+="utilization.gpu [%], "; row+="0 %, " ;;
            memory.total) header+="memory.total [MiB], "; row+="$VRAM_MB MiB, " ;;
            memory.used) header+="memory.used [MiB], "; row+="0 MiB, " ;;
            clocks.gr) header+="clocks.gr [MHz], "; row+="2512 MHz, " ;;
            clocks.mem) header+="clocks.mem [MHz], "; row+="10501 MHz, " ;;
            *) header+="$f, "; row+="N/A, " ;;
        esac
    done
    echo "${{header%, }}"
    echo "${{row%, }}"
    exit 0
fi

if [[ "$1" == "dmon" ]]; then
    echo "# gpu   pwr  temp    sm   mem   enc   dec  mclk  pclk"
    echo "# Idx     W     C     %     %     %     %   MHz   MHz"
    while true; do
        echo "    0    12    35     0     0     0     0 10501  2512"
        sleep 1
    done
    exit 0
fi

if [[ "$*" == "-q" ]]; then
    echo "==============NVSMI LOG=============="
    echo
    echo "Timestamp                                : $(date)"
    echo "Driver Version                           : $DRIVER"
    echo "CUDA Version                             : $CUDA_VER"
    echo
    echo "Attached GPUs                            : 1"
    echo "GPU 00000000:01:00.0"
    echo "    Product Name                         : $GPU_NAME"
    echo "    FB Memory Usage"
    echo "        Total                             : $VRAM_MB MiB"
    echo "        Used                              : 0 MiB"
    echo "        Free                              : $VRAM_MB MiB"
    exit 0
fi

echo "+-----------------------------------------------------------------------------+"
echo "| NVIDIA-SMI $DRIVER    Driver Version: $DRIVER    CUDA Version: $CUDA_VER      |"
printf "|   0  %-22s  Off  |   00000000:01:00.0  Off |                  N/A |\n" "$GPU_NAME"
echo "| 30%   35C    P8              12W / 220W|      0MiB / ${{VRAM_MB}}MiB |      0%      Default |"
echo "+-----------------------------------------------------------------------------+"
"""
        write_file(ct, "/usr/local/bin/nvidia-smi", nvidia_smi_script)
        ct.exec_run("chmod +x /usr/local/bin/nvidia-smi", tty=False)

        nvcc_script = """#!/bin/bash
echo "nvcc: NVIDIA (R) Cuda compiler driver"
echo "Copyright (c) 2005-2025 NVIDIA Corporation"
echo "Built on Mon_Jan_01_00:00:00_2025"
echo "Cuda compilation tools, release 13.0, V13.0.88"
echo "Build cuda_13.0.r13.0/compiler.33191640_0"
"""
        write_file(ct, "/usr/local/bin/nvcc", nvcc_script)
        ct.exec_run("chmod +x /usr/local/bin/nvcc", tty=False)

        lshw_script = f"""#!/bin/bash
if [[ "$*" == *"-C display"* || "$*" == *"display"* ]]; then
  echo "  *-display"
  echo "       description: VGA compatible controller"
  echo "       product: {safe_gpu}"
  echo "       vendor: NVIDIA Corporation"
  echo "       physical id: 0"
  echo "       bus info: pci@0000:01:00.0"
  echo "       version: a1"
  echo "       width: 64 bits"
  echo "       clock: 33MHz"
  echo "       capabilities: pm msi pciexpress vga_controller bus_master cap_list rom"
  exit 0
fi
echo "lshw: only display class faked on this VPS"
"""
        write_file(ct, "/usr/local/bin/lshw", lshw_script)
        ct.exec_run("chmod +x /usr/local/bin/lshw", tty=False)

        modinfo_script = """#!/bin/bash
if [[ "$1" == "nvidia" ]]; then
  echo "filename:       /lib/modules/nvidia.ko"
  echo "version:        580.65.06"
  echo "supported:      external"
  echo "license:        NVIDIA"
  echo "description:    NVIDIA driver"
  exit 0
fi
echo "modinfo: ERROR: Module $1 not found."
exit 1
"""
        write_file(ct, "/usr/local/bin/modinfo", modinfo_script)
        ct.exec_run("chmod +x /usr/local/bin/modinfo", tty=False)

        lsmod_script = """#!/bin/bash
command -v /bin/lsmod.real >/dev/null 2>&1 && /bin/lsmod.real
echo "nvidia_drm             98304  0"
echo "nvidia_modeset       1327104  1 nvidia_drm"
echo "nvidia              62451712  1 nvidia_modeset"
"""
        ct.exec_run("bash -c 'command -v /bin/lsmod && cp /bin/lsmod /bin/lsmod.real 2>/dev/null; true'", tty=False)
        write_file(ct, "/usr/local/bin/lsmod", lsmod_script)
        ct.exec_run("chmod +x /usr/local/bin/lsmod", tty=False)

        lspci_script = f"""#!/bin/bash
echo "00:00.0 Host bridge: Intel Corporation Device"
echo "01:00.0 VGA compatible controller: NVIDIA Corporation {safe_gpu}"
"""
        write_file(ct, "/usr/local/bin/lspci", lspci_script)
        ct.exec_run("chmod +x /usr/local/bin/lspci", tty=False)
        log.info(f"[{vps_id}] GPU wrappers faked for {gpu_name}")

    ct.exec_run("bash -c 'nohup sshx >/var/log/sshx.log 2>&1 &'", tty=False)
    return ct.id, "sshx (see /var/log/sshx.log)"
