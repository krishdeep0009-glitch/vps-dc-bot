"""
╔═══════════════════════════════════════════════════════╗
║           AtlasHost VPS Manager Bot                  ║
║  Server: 180GB RAM | 94 Core CPU | Docker + systemd  ║
║  • Docker VPS with nested Docker + systemd           ║
║  • Full systemctl support                            ║
║  • sshx browser SSH access (sent via private DM)     ║
║  • Interactive !manage panel (Start/Stop/Reinstall)  ║
║  • Admin /list command with live node usage          ║
║  • Fake neofetch, lscpu, nproc, free, df, /proc      ║
║  • Pterodactyl Panel + Wings                         ║
║  • 1-click deploy                                    ║
╚═══════════════════════════════════════════════════════╝
"""

import os, io, re, time, random, tarfile, asyncio, logging, sqlite3, datetime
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
        logging.FileHandler("atlashost.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("AtlasHost")

# ─────────────────────────────────────────────────────
# COLORS
# ─────────────────────────────────────────────────────
BLUE   = 0x5865F2
GREEN  = 0x57F287
RED    = 0xED4245
YELLOW = 0xFEE75C
DARK   = 0x2F3136
FOOTER = "Powered by AtlasHost"
LOGO_URL = os.getenv("LOGO_URL", "")  # optional — set in .env for embed thumbnail

# ─────────────────────────────────────────────────────
# OS + CPU
# ─────────────────────────────────────────────────────
OS_MAP = {
    "ubuntu22": ("jrei/systemd-ubuntu:22.04", "Ubuntu 22.04"),
    "ubuntu24": ("jrei/systemd-ubuntu:24.04", "Ubuntu 24.04"),
    "debian12": ("jrei/systemd-debian:12", "Debian 12"),
}
CPU_MAP = {
    "ryzen9": "AMD Ryzen 9 9950X 16-Core Processor",
    "xeon":   "Intel(R) Xeon(R) Platinum 8480+ @ 3.80GHz",
}
GPU_MAP = {
    "rtx5070": "NVIDIA RTX 5070",
}
GPU_VRAM_MB = {
    "rtx5070": 12288,
}

DB_FILE = "atlashost.db"
SSHX_URL_RE = re.compile(r"https://sshx\.io/s/[A-Za-z0-9_#-]+")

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
            try:
                c.execute("ALTER TABLE vps ADD COLUMN gpu_name TEXT DEFAULT NULL")
            except sqlite3.OperationalError:
                pass
    finally:
        c.close()
    log.info("Database ready.")

def fetch_vps(vps_id: str):
    c = get_db()
    try:
        return c.execute("SELECT * FROM vps WHERE vps_id=?", (vps_id,)).fetchone()
    finally:
        c.close()

def fetch_user_vps(uid: int, admin: bool = False):
    c = get_db()
    try:
        if admin:
            return c.execute("SELECT * FROM vps ORDER BY created_at DESC").fetchall()
        return c.execute(
            "SELECT * FROM vps WHERE owner_id=? ORDER BY created_at DESC", (uid,)
        ).fetchall()
    finally:
        c.close()

def set_vps_status(vps_id: str, status: str):
    c = get_db()
    try:
        with c:
            c.execute("UPDATE vps SET status=? WHERE vps_id=?", (status, vps_id))
    finally:
        c.close()

# ─────────────────────────────────────────────────────
# EMBED & DM HELPERS
# ─────────────────────────────────────────────────────
def em(title, desc="", color=BLUE, fields=None):
    e = discord.Embed(
        title=title,
        description=desc,
        color=color,
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    e.set_footer(text=FOOTER)
    if LOGO_URL:
        e.set_thumbnail(url=LOGO_URL)
    for n, v, i in (fields or []):
        e.add_field(name=n, value=v, inline=i)
    return e

async def send_sshx_dm(user: discord.abc.User, vps_id: str, url: str, note: str = "") -> bool:
    """Send sshx credentials strictly via private DM. Returns True if delivered."""
    desc = f"Keep this link private — anyone with it can access `{vps_id}`.\n\n**sshx Session:**\n{url}"
    if note:
        desc = f"{note}\n\n{desc}"
    try:
        await user.send(embed=em(f"Private sshx Access — {vps_id}", desc, GREEN))
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False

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

def is_admin_member(user: discord.abc.User, guild: discord.Guild | None = None) -> bool:
    if user.id in ADMIN_USER_IDS:
        return True
    if guild and hasattr(user, "roles"):
        return any(r.id == ADMIN_ROLE_ID for r in user.roles)
    return False

def is_admin(ix: discord.Interaction) -> bool:
    return is_admin_member(ix.user, ix.guild)

def is_allowed(uid: int) -> bool:
    if uid in ADMIN_USER_IDS:
        return True
    c = get_db()
    try:
        return bool(c.execute(
            "SELECT 1 FROM allowed_users WHERE user_id=?", (uid,)
        ).fetchone())
    finally:
        c.close()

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
            db_max = max(db_max, int(str(row["vps_id"]).split("-")[-1]))
        except ValueError:
            pass
    dk_max = 0
    try:
        for ct in get_docker().containers.list(
            all=True, filters={"label": "managed-by=atlashost"}
        ):
            if ct.name.startswith("atlashost-vps-"):
                try:
                    dk_max = max(dk_max, int(ct.name.split("-")[-1]))
                except ValueError:
                    pass
    except Exception:
        pass
    return f"atlashost-vps-{max(db_max, dk_max) + 1:04d}"

def gb(b):
    return round(b / 1024**3, 2)

def collect_node_and_vps_report() -> dict:
    """Gather live host node resource usage and all VPS rows with container states."""
    cpu_pct = psutil.cpu_percent(interval=0.4)
    cpu_logical = psutil.cpu_count(logical=True) or 0
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    load_str = "N/A"
    if hasattr(os, "getloadavg"):
        l1, l5, l15 = os.getloadavg()
        load_str = f"{l1:.2f}, {l5:.2f}, {l15:.2f}"

    rows = fetch_user_vps(0, admin=True)
    docker_states: dict[str, str] = {}
    try:
        for ct in get_docker().containers.list(all=True, filters={"label": "managed-by=atlashost"}):
            docker_states[ct.name] = ct.status
    except Exception:
        pass

    vps_items = []
    alloc_ram_mb = 0
    alloc_cpu = 0.0
    alloc_disk_gb = 0
    running_count = 0

    for r in rows:
        st = docker_states.get(r["vps_id"], r["status"] or "unknown")
        if st == "running":
            running_count += 1
        alloc_ram_mb += int(r["ram_mb"] or 0)
        alloc_cpu += float(r["cpu_cores"] or 0)
        alloc_disk_gb += int(r["disk_gb"] or 0)
        vps_items.append({
            "vps_id": r["vps_id"],
            "owner_id": r["owner_id"],
            "os_label": r["os_label"],
            "ram_mb": r["ram_mb"],
            "cpu_cores": r["cpu_cores"],
            "disk_gb": r["disk_gb"],
            "cpu_name": r["cpu_name"],
            "gpu_name": r["gpu_name"],
            "status": st,
        })

    return {
        "cpu_pct": cpu_pct,
        "cpu_logical": cpu_logical,
        "load_avg": load_str,
        "ram_used_gb": gb(vm.used),
        "ram_total_gb": gb(vm.total),
        "ram_pct": vm.percent,
        "disk_used_gb": gb(disk.used),
        "disk_total_gb": gb(disk.total),
        "disk_pct": disk.percent,
        "total_vps": len(vps_items),
        "running_vps": running_count,
        "alloc_ram_gb": round(alloc_ram_mb / 1024, 2),
        "alloc_cpu": round(alloc_cpu, 2),
        "alloc_disk_gb": alloc_disk_gb,
        "vps_items": vps_items,
    }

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

# ─────────────────────────────────────────────────────
# FAKE /proc & SPEC GENERATORS
# ─────────────────────────────────────────────────────
def fake_meminfo(mb: int) -> str:
    kb = int(mb) * 1024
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

def write_file(ct, path: str, content: str, mode: int = 0o644):
    data = content.replace("\r\n", "\n").encode()
    buf  = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo(name=os.path.basename(path))
        ti.size = len(data)
        ti.mode = mode
        tar.addfile(ti, io.BytesIO(data))
    buf.seek(0)
    ct.put_archive(os.path.dirname(path) or "/", buf)

def install_binary_override(ct, name: str, script_content: str):
    """Install wrapper in /usr/local/bin AND divert /usr/bin/<name> & /bin/<name> so
    every shell, full path, or non-interactive command hits our wrapper."""
    divert_cmd = (
        f"for p in /usr/bin/{name} /bin/{name}; do "
        'if [ -e "$p" ] && [ ! -e "$p.real" ]; then '
        'dpkg-divert --local --rename --divert "$p.real" --add "$p" >/dev/null 2>&1 || mv "$p" "$p.real"; '
        "fi; done"
    )
    ct.exec_run(["bash", "-lc", divert_cmd], tty=False)
    write_file(ct, f"/usr/local/bin/{name}", script_content, 0o755)
    write_file(ct, f"/usr/bin/{name}", script_content, 0o755)

def apply_fake_specs(ct, ram_mb: int, cpu_cores: float, disk_gb: int, cpu_name: str, gpu_name: str | None = None):
    ram_i = max(128, int(ram_mb))
    cores = max(1, int(round(float(cpu_cores))))
    disk_i = max(1, int(disk_gb))
    arch = "x86_64"
    vendor = "AuthenticAMD" if ("AMD" in cpu_name or "Ryzen" in cpu_name) else "GenuineIntel"
    gpu_label = GPU_MAP.get(gpu_name, "") if gpu_name else ""

    ct.exec_run(["bash", "-lc", "mkdir -p /etc/atlashost /usr/local/bin /usr/bin"], tty=False)

    # 1. Fake /proc/meminfo & /proc/cpuinfo (used by free, top, htop, /proc readers, neofetch)
    write_file(ct, "/etc/atlashost/meminfo", fake_meminfo(ram_i), 0o644)
    write_file(ct, "/etc/atlashost/cpuinfo", fake_cpuinfo(cores, cpu_name), 0o644)

    guard_sh = """#!/bin/bash
mountpoint -q /proc/meminfo || mount --bind /etc/atlashost/meminfo /proc/meminfo 2>/dev/null || true
mountpoint -q /proc/cpuinfo || mount --bind /etc/atlashost/cpuinfo /proc/cpuinfo 2>/dev/null || true
exit 0
"""
    write_file(ct, "/usr/local/bin/atlashost-spec-guard", guard_sh, 0o755)
    write_file(
        ct,
        "/etc/systemd/system/atlashost-spec-guard.service",
        "[Unit]\nDescription=AtlasHost spec bind-mount guard\nAfter=local-fs.target\n\n"
        "[Service]\nType=oneshot\nExecStart=/usr/local/bin/atlashost-spec-guard\n",
        0o644,
    )
    write_file(
        ct,
        "/etc/systemd/system/atlashost-spec-guard.timer",
        "[Unit]\nDescription=Run AtlasHost spec guard every 5s\n\n"
        "[Timer]\nOnBootSec=1s\nOnUnitActiveSec=5s\n\n"
        "[Install]\nWantedBy=timers.target\n",
        0o644,
    )
    res = ct.exec_run(
        [
            "bash",
            "-lc",
            "/usr/local/bin/atlashost-spec-guard && "
            "systemctl daemon-reload && "
            "systemctl enable --now atlashost-spec-guard.timer",
        ],
        tty=False,
    )
    if res.exit_code != 0:
        log.warning("spec-guard setup returned %s: %s", res.exit_code, (res.output or b"").decode(errors="ignore"))

    # 2. nproc override
    install_binary_override(ct, "nproc", f"#!/bin/bash\necho {cores}\n")

    # 3. lscpu override (plain and -J / --json)
    lscpu_sh = f"""#!/bin/bash
if [[ "$*" == *"-J"* ]] || [[ "$*" == *"--json"* ]]; then
  cat <<'EOF'
{{
   "lscpu": [
      {{"field": "Architecture:", "data": "{arch}"}},
      {{"field": "CPU op-mode(s):", "data": "32-bit, 64-bit"}},
      {{"field": "Byte Order:", "data": "Little Endian"}},
      {{"field": "CPU(s):", "data": "{cores}"}},
      {{"field": "On-line CPU(s) list:", "data": "0-{cores - 1}"}},
      {{"field": "Vendor ID:", "data": "{vendor}"}},
      {{"field": "Model name:", "data": "{cpu_name}"}},
      {{"field": "Thread(s) per core:", "data": "1"}},
      {{"field": "Core(s) per socket:", "data": "{cores}"}},
      {{"field": "Socket(s):", "data": "1"}},
      {{"field": "CPU MHz:", "data": "4200.000"}},
      {{"field": "Virtualization:", "data": "VT-x"}}
   ]
}}
EOF
  exit 0
fi
cat <<'EOF'
Architecture:                    {arch}
CPU op-mode(s):                  32-bit, 64-bit
Byte Order:                      Little Endian
CPU(s):                          {cores}
On-line CPU(s) list:             0-{cores - 1}
Vendor ID:                       {vendor}
Model name:                      {cpu_name}
Thread(s) per core:              1
Core(s) per socket:              {cores}
Socket(s):                       1
CPU MHz:                         4200.000
L1d cache:                       {cores * 32} KiB
L1i cache:                       {cores * 32} KiB
L2 cache:                        {cores * 1024} KiB
L3 cache:                        64 MiB
EOF
"""
    install_binary_override(ct, "lscpu", lscpu_sh)

    # 4. free override (-h, -m, -g, -b, -k)
    total_b = ram_i * 1024 * 1024
    used_b = int(total_b * 0.12)
    free_b = total_b - used_b
    avail_b = int(total_b * 0.85)
    buff_b = int(total_b * 0.03)
    free_sh = f"""#!/bin/bash
TOTAL_B={total_b}
USED_B={used_b}
FREE_B={free_b}
BUFF_B={buff_b}
AVAIL_B={avail_b}
fmt_h() {{
  awk -v b="$1" 'BEGIN {{
    if (b >= 1073741824) printf "%.1fGi", b/1073741824;
    else printf "%dMi", b/1048576;
  }}'
}}
case "$*" in
  *-h*|*--human*)
    printf "               total        used        free      shared  buff/cache   available\n"
    printf "Mem:         %7s     %7s     %7s       0.0Mi     %7s     %7s\n" \
      "$(fmt_h $TOTAL_B)" "$(fmt_h $USED_B)" "$(fmt_h $FREE_B)" "$(fmt_h $BUFF_B)" "$(fmt_h $AVAIL_B)"
    printf "Swap:          0.0Mi       0.0Mi       0.0Mi\n"
    ;;
  *-g*|*--giga*)
    printf "               total        used        free      shared  buff/cache   available\n"
    printf "Mem:         %7d     %7d     %7d           0     %7d     %7d\n" \
      $((TOTAL_B/1073741824)) $((USED_B/1073741824)) $((FREE_B/1073741824)) $((BUFF_B/1073741824)) $((AVAIL_B/1073741824))
    printf "Swap:              0           0           0\n"
    ;;
  *-b*|*--bytes*)
    printf "               total        used        free      shared  buff/cache   available\n"
    printf "Mem:    %12d %11d %11d           0 %11d %11d\n" $TOTAL_B $USED_B $FREE_B $BUFF_B $AVAIL_B
    printf "Swap:              0           0           0\n"
    ;;
  *-k*|*--kibi*)
    printf "               total        used        free      shared  buff/cache   available\n"
    printf "Mem:    %12d %11d %11d           0 %11d %11d\n" \
      $((TOTAL_B/1024)) $((USED_B/1024)) $((FREE_B/1024)) $((BUFF_B/1024)) $((AVAIL_B/1024))
    printf "Swap:              0           0           0\n"
    ;;
  *)
    printf "               total        used        free      shared  buff/cache   available\n"
    printf "Mem:    %12d %11d %11d           0 %11d %11d\n" \
      $((TOTAL_B/1048576)) $((USED_B/1048576)) $((FREE_B/1048576)) $((BUFF_B/1048576)) $((AVAIL_B/1048576))
    printf "Swap:              0           0           0\n"
    ;;
esac
"""
    install_binary_override(ct, "free", free_sh)

    # 5. df override
    used_gb = max(1, min(disk_i - 1, 2))
    avail_gb = max(1, disk_i - used_gb)
    use_pct = int(round((used_gb / disk_i) * 100))
    df_sh = f"""#!/bin/bash
if [[ "$*" == *"-h"* ]] || [[ "$*" == *"--human-readable"* ]]; then
  printf "Filesystem      Size  Used Avail Use%% Mounted on\n"
  printf "/dev/vda1       %3dG  %3dG  %3dG %3d%% /\n" {disk_i} {used_gb} {avail_gb} {use_pct}
  printf "tmpfs           %3dM     0  %3dM   0%% /run\n" {max(64, ram_i // 10)} {max(64, ram_i // 10)}
else
  total_k={disk_i * 1024 * 1024}
  used_k={used_gb * 1024 * 1024}
  avail_k={avail_gb * 1024 * 1024}
  printf "Filesystem     1K-blocks    Used Available Use%% Mounted on\n"
  printf "/dev/vda1      %9d %7d %9d %3d%% /\n" "$total_k" "$used_k" "$avail_k" {use_pct}
fi
"""
    install_binary_override(ct, "df", df_sh)

    # 6. neofetch override (--stdout avoids ANSI escape codes breaking sed patterns)
    gpu_sed = f'  -e "s|(GPU[^:]*:).*|\\1 {gpu_label}|" \\\n' if gpu_label else ""
    neofetch_sh = f"""#!/bin/bash
REAL_NF="/usr/bin/neofetch.real"
[ -x "$REAL_NF" ] || REAL_NF="/usr/bin/neofetch"
"$REAL_NF" --stdout "$@" 2>/dev/null | sed -E \
  -e "s|(CPU[^:]*:).*|\\1 {cpu_name} ({cores}) @ 4.200GHz|" \
{gpu_sed}  -e "s|(Memory[^:]*:).*|\\1 {int(ram_i * 0.12)}MiB / {ram_i}MiB|" \
  -e "s|(Disk[^:]*:).*|\\1 {used_gb}GiB / {disk_i}GiB ({use_pct}%)|"
"""
    install_binary_override(ct, "neofetch", neofetch_sh)

# ─────────────────────────────────────────────────────
# SSHX SESSION HELPER
# ─────────────────────────────────────────────────────
def start_sshx(ct, vps_id: str, timeout: int = 25) -> str:
    """Install sshx (if missing), launch a detached session, and return its URL."""
    install = ct.exec_run(
        "bash -c 'command -v sshx >/dev/null 2>&1 || curl -sSf https://sshx.io/get | sh'",
        tty=False,
    )
    if install.exit_code != 0:
        out = (install.output or b"").decode(errors="ignore")
        raise RuntimeError(f"[{vps_id}] sshx install failed: {out}")

    ct.exec_run("bash -c 'pkill -x sshx 2>/dev/null || true'", tty=False)
    ct.exec_run(
        "bash -c 'nohup sshx > /tmp/atlashost-sshx.log 2>&1 </dev/null &'",
        detach=True,
        tty=False,
    )

    deadline = time.time() + timeout
    while time.time() < deadline:
        res = ct.exec_run("cat /tmp/atlashost-sshx.log 2>/dev/null || true", tty=False)
        text = (res.output or b"").decode(errors="ignore")
        match = SSHX_URL_RE.search(text)
        if match:
            return match.group(0)
        time.sleep(1)

    raise RuntimeError(f"[{vps_id}] Timed out waiting for sshx session URL.")

# ─────────────────────────────────────────────────────
# CORE VPS PROVISION
# ─────────────────────────────────────────────────────
def provision(vps_id, image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_name=None, progress_cb=None) -> tuple:
    """Create a systemd Docker VPS with nested Docker support and sshx access."""
    client = get_docker()
    mem = f"{ram_mb}m"
    period = 100_000
    quota = max(1, int(period * float(cpu_cores)))

    def progress(percent, message):
        log.info("[%s] %s%% — %s", vps_id, percent, message)
        if progress_cb:
            try:
                progress_cb(percent, message)
            except Exception as exc:
                log.warning("Progress callback failed: %s", exc)

    progress(5, "Preparing Docker image")
    try:
        old = client.containers.get(vps_id)
        old.remove(force=True, v=True)
    except docker.errors.NotFound:
        pass

    fallback = {
        "jrei/systemd-ubuntu:22.04": "jrei/systemd-ubuntu:jammy",
        "jrei/systemd-ubuntu:24.04": "jrei/systemd-ubuntu:noble",
        "jrei/systemd-debian:12": "jrei/systemd-debian:bookworm",
    }
    try:
        for line in client.api.pull(image, stream=True, decode=True):
            if "error" in line:
                raise RuntimeError(line["error"])
    except Exception as first:
        alt = fallback.get(image)
        if not alt:
            raise RuntimeError(f"Docker image pull failed for {image}: {first}")
        image = alt
        for line in client.api.pull(image, stream=True, decode=True):
            if "error" in line:
                raise RuntimeError(line["error"])

    progress(25, "Creating privileged systemd container")
    host_cfg = client.api.create_host_config(
        mem_limit=mem,
        memswap_limit=mem,
        cpu_period=period,
        cpu_quota=quota,
        privileged=True,
        cgroupns="private",
        security_opt=["apparmor=unconfined"],
        binds={"/sys/fs/cgroup": {"bind": "/sys/fs/cgroup", "mode": "rw"}},
        tmpfs={"/run": "rw,nosuid,nodev", "/run/lock": "rw,nosuid,nodev", "/tmp": "rw,nosuid,nodev"},
        restart_policy={"Name": "unless-stopped"},
    )
    ct_data = client.api.create_container(
        image=image, name=vps_id, hostname=vps_id, detach=True, tty=True, stdin_open=True,
        environment={"TERM": "xterm-256color", "container": "docker", "HOSTNAME": vps_id},
        command="/sbin/init", host_config=host_cfg,
        labels={"managed-by": "atlashost", "vps-id": vps_id},
    )
    client.api.start(ct_data["Id"])
    ct = client.containers.get(ct_data["Id"])

    progress(40, "Waiting for systemd")
    time.sleep(8)
    ct.reload()
    if ct.status != "running":
        raise RuntimeError("Container did not stay running. Check the host Docker logs and selected systemd image.")

    progress(50, "Running apt update")
    result = ct.exec_run("bash -lc 'apt-get update'", tty=False)
    if result.exit_code != 0:
        raise RuntimeError("apt-get update failed: " + (result.output or b"").decode(errors="ignore")[-1200:])

    progress(62, "Installing neofetch, Docker Engine and utilities")
    install_cmd = (
        "bash -lc 'DEBIAN_FRONTEND=noninteractive apt-get install -y "
        "docker.io neofetch ca-certificates curl wget sudo procps net-tools iproute2 htop "
        "systemd systemd-sysv dbus'"
    )
    result = ct.exec_run(install_cmd, tty=False)
    if result.exit_code != 0:
        raise RuntimeError("Package installation failed: " + (result.output or b"").decode(errors="ignore")[-1600:])

    progress(78, "Enabling Docker daemon inside VPS")
    result = ct.exec_run("bash -lc 'systemctl enable docker; systemctl restart docker'", tty=False)
    if result.exit_code != 0:
        raise RuntimeError("Docker daemon could not start inside the VPS: " + (result.output or b"").decode(errors="ignore")[-1600:])
    check = ct.exec_run("bash -lc 'docker info >/tmp/docker-info.txt 2>&1'", tty=False)
    if check.exit_code != 0:
        output = ct.exec_run("cat /tmp/docker-info.txt", tty=False)
        raise RuntimeError("Nested Docker validation failed: " + (output.output or b"").decode(errors="ignore")[-1600:])

    progress(84, "Applying allocated spec profiles")
    apply_fake_specs(ct, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_name)

    progress(88, "Configuring VPS welcome message")
    write_file(ct, "/etc/motd", f"\n  Welcome to AtlasHost VPS ({vps_id})\n  OS: {os_label} | RAM: {ram_mb} MB | CPU: {cpu_cores} vCPU | Disk: {disk_gb} GB\n  Docker Engine + neofetch installed\n\n")
    sshx_url = start_sshx(ct, vps_id)
    progress(100, "VPS ready")
    return ct.id, sshx_url

def regen_sshx(vps_id: str) -> str:
    """Restart sshx inside an existing VPS container and update SQLite."""
    ct = get_docker().containers.get(vps_id)
    if ct.status != "running":
        ct.start()
        time.sleep(3)
    url = start_sshx(ct, vps_id)
    c = get_db()
    try:
        with c:
            c.execute("UPDATE vps SET ssh_cmd=?, status='running' WHERE vps_id=?", (url, vps_id))
    finally:
        c.close()
    return url

def live_container_status(vps_id: str) -> str:
    try:
        ct = get_docker().containers.get(vps_id)
        return ct.status
    except docker.errors.NotFound:
        return "missing"
    except Exception:
        return "unknown"

def build_manage_embed(row, live_status: str) -> discord.Embed:
    color = GREEN if live_status == "running" else (YELLOW if live_status == "exited" else RED)
    fields = [
        ("Status", f"`{live_status}`", True),
        ("OS", row["os_label"], True),
        ("Resources", f"{row['ram_mb']} MB RAM | {row['cpu_cores']} vCPU | {row['disk_gb']} GB Disk", False),
        ("CPU Model", row["cpu_name"], False),
    ]
    if row["gpu_name"] and row["gpu_name"] in GPU_MAP:
        fields.append(("GPU", GPU_MAP[row["gpu_name"]], True))
    fields.append(("sshx Access", "Delivered privately via DM (click **Regen sshx (DM)**).", False))
    return em(f"Manage VPS — {row['vps_id']}", f"Owner: <@{row['owner_id']}>", color, fields)

# ─────────────────────────────────────────────────────
# INTERACTIVE !manage UI VIEW
# ─────────────────────────────────────────────────────
class ConfirmDeleteView(discord.ui.View):
    def __init__(self, vps_id: str, owner_id: int, is_admin_flag: bool):
        super().__init__(timeout=60)
        self.vps_id = vps_id
        self.owner_id = owner_id
        self.is_admin_flag = is_admin_flag

    async def interaction_check(self, ix: discord.Interaction) -> bool:
        if ix.user.id == self.owner_id or is_admin(ix):
            return True
        await ix.response.send_message("You don't have permission to delete this VPS.", ephemeral=True)
        return False

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer(ephemeral=True)
        row = fetch_vps(self.vps_id)
        if not row:
            await ix.followup.send(f"`{self.vps_id}` is already removed.", ephemeral=True)
            return

        def _delete():
            try:
                ct = get_docker().containers.get(self.vps_id)
                ct.remove(force=True, v=True)
            except docker.errors.NotFound:
                pass
            if row["ptero_id"] and PTERO_ON:
                try:
                    ptero_remove(row["ptero_id"])
                except Exception as exc:
                    log.warning("Ptero delete failed for %s: %s", self.vps_id, exc)
            c = get_db()
            try:
                with c:
                    c.execute("DELETE FROM vps WHERE vps_id=?", (self.vps_id,))
            finally:
                c.close()

        try:
            await asyncio.to_thread(_delete)
            for child in self.children:
                child.disabled = True
            await ix.edit_original_response(content=f"Deleted `{self.vps_id}`.", view=self)
        except Exception as exc:
            await ix.followup.send(f"Delete failed: `{exc}`", ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, ix: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await ix.response.edit_message(content="Deletion cancelled.", view=self)


class ManageView(discord.ui.View):
    def __init__(self, vps_id: str, owner_id: int):
        super().__init__(timeout=300)
        self.vps_id = vps_id
        self.owner_id = owner_id

    async def interaction_check(self, ix: discord.Interaction) -> bool:
        if ix.user.id == self.owner_id or is_admin(ix):
            return True
        await ix.response.send_message("Only the VPS owner or an admin can use these controls.", ephemeral=True)
        return False

    async def _refresh_message(self, ix: discord.Interaction, note: str = ""):
        row = fetch_vps(self.vps_id)
        if not row:
            await ix.edit_original_response(embed=em("VPS Removed", f"`{self.vps_id}` no longer exists.", RED), view=None)
            return
        status = await asyncio.to_thread(live_container_status, self.vps_id)
        set_vps_status(self.vps_id, status)
        embed = build_manage_embed(row, status)
        if note:
            embed.description = f"{embed.description}\n\n{note}"
        await ix.edit_original_response(embed=embed, view=self)

    @discord.ui.button(label="Start", style=discord.ButtonStyle.success, row=0)
    async def start_btn(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer()
        try:
            def _start():
                ct = get_docker().containers.get(self.vps_id)
                ct.start()
                row = fetch_vps(self.vps_id)
                if row:
                    time.sleep(2)
                    apply_fake_specs(ct, row["ram_mb"], row["cpu_cores"], row["disk_gb"], row["cpu_name"], row["gpu_name"])
                    if row["ptero_id"] and PTERO_ON:
                        try:
                            ptero_unsuspend(row["ptero_id"])
                        except Exception:
                            pass
            await asyncio.to_thread(_start)
            await self._refresh_message(ix, "Started container and applied specs.")
        except Exception as exc:
            await ix.followup.send(f"Start failed: `{exc}`", ephemeral=True)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.secondary, row=0)
    async def stop_btn(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer()
        try:
            def _stop():
                ct = get_docker().containers.get(self.vps_id)
                ct.stop(timeout=15)
                row = fetch_vps(self.vps_id)
                if row and row["ptero_id"] and PTERO_ON:
                    try:
                        ptero_suspend(row["ptero_id"])
                    except Exception:
                        pass
            await asyncio.to_thread(_stop)
            await self._refresh_message(ix, "Stopped container.")
        except Exception as exc:
            await ix.followup.send(f"Stop failed: `{exc}`", ephemeral=True)

    @discord.ui.button(label="Restart", style=discord.ButtonStyle.primary, row=0)
    async def restart_btn(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer()
        try:
            def _restart():
                ct = get_docker().containers.get(self.vps_id)
                ct.restart(timeout=15)
                row = fetch_vps(self.vps_id)
                if row:
                    time.sleep(2)
                    apply_fake_specs(ct, row["ram_mb"], row["cpu_cores"], row["disk_gb"], row["cpu_name"], row["gpu_name"])
            await asyncio.to_thread(_restart)
            await self._refresh_message(ix, "Restarted container and applied specs.")
        except Exception as exc:
            await ix.followup.send(f"Restart failed: `{exc}`", ephemeral=True)

    @discord.ui.button(label="Regen sshx (DM)", style=discord.ButtonStyle.primary, row=1)
    async def regen_btn(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer(ephemeral=True)
        try:
            url = await asyncio.to_thread(regen_sshx, self.vps_id)
            row = fetch_vps(self.vps_id)
            target = ix.guild.get_member(row["owner_id"]) if ix.guild and row else ix.user
            target = target or ix.user
            delivered = await send_sshx_dm(target, self.vps_id, url, note="Regenerated session.")
            msg = "New `sshx` link sent via DM." if delivered else f"Couldn't DM you (DMs closed). Link: {url}"
            await ix.followup.send(msg, ephemeral=True)
        except Exception as exc:
            await ix.followup.send(f"Failed to regenerate `sshx`: `{exc}`", ephemeral=True)

    @discord.ui.button(label="Reinstall OS", style=discord.ButtonStyle.secondary, row=1)
    async def reinstall_btn(self, ix: discord.Interaction, button: discord.ui.Button):
        row = fetch_vps(self.vps_id)
        if not row:
            await ix.response.send_message("VPS not found.", ephemeral=True)
            return
        await ix.response.send_message(f"Reinstalling OS on `{self.vps_id}`... this takes a bit.", ephemeral=True)
        try:
            _, sshx_url = await asyncio.to_thread(
                provision,
                self.vps_id,
                row["os_image"],
                row["os_label"],
                row["ram_mb"],
                row["cpu_cores"],
                row["disk_gb"],
                row["cpu_name"],
                row["gpu_name"],
            )
            c = get_db()
            try:
                with c:
                    c.execute("UPDATE vps SET ssh_cmd=?, status='running' WHERE vps_id=?", (sshx_url, self.vps_id))
            finally:
                c.close()
            target = ix.guild.get_member(row["owner_id"]) if ix.guild else ix.user
            target = target or ix.user
            delivered = await send_sshx_dm(target, self.vps_id, sshx_url, note="OS reinstalled.")
            await ix.followup.send(
                f"Reinstall complete for `{self.vps_id}`." + (" New `sshx` sent via DM." if delivered else f" Link: {sshx_url}"),
                ephemeral=True,
            )
        except Exception as exc:
            await ix.followup.send(f"Reinstall failed: `{exc}`", ephemeral=True)

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, row=1)
    async def delete_btn(self, ix: discord.Interaction, button: discord.ui.Button):
        confirm_view = ConfirmDeleteView(self.vps_id, self.owner_id, is_admin(ix))
        await ix.response.send_message(
            f"Are you sure you want to permanently delete `{self.vps_id}`?",
            view=confirm_view,
            ephemeral=True,
        )


# ─────────────────────────────────────────────────────
# BOT SETUP & COMMANDS
# ─────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


@bot.event
async def on_ready():
    init_db()
    try:
        synced = await bot.tree.sync()
        log.info("Synced %d slash commands as %s", len(synced), bot.user)
    except Exception as exc:
        log.warning("Slash sync failed: %s", exc)
    if not sync_statuses.is_running():
        sync_statuses.start()


@tasks.loop(minutes=2)
async def sync_statuses():
    rows = fetch_user_vps(0, admin=True)
    if not rows:
        return
    try:
        containers = {
            ct.name: ct.status
            for ct in await asyncio.to_thread(
                lambda: get_docker().containers.list(all=True, filters={"label": "managed-by=atlashost"})
            )
        }
    except Exception:
        return
    for r in rows:
        live = containers.get(r["vps_id"], "missing")
        if live != r["status"]:
            set_vps_status(r["vps_id"], live)


@bot.command(name="manage")
async def manage_prefix(ctx: commands.Context, vps_id: str):
    row = fetch_vps(vps_id)
    if not row:
        await ctx.reply(f"VPS `{vps_id}` not found.", mention_author=False)
        return
    if row["owner_id"] != ctx.author.id and not is_admin_member(ctx.author, ctx.guild):
        await ctx.reply("You don't own this VPS.", mention_author=False)
        return
    status = await asyncio.to_thread(live_container_status, vps_id)
    await ctx.reply(
        embed=build_manage_embed(row, status),
        view=ManageView(vps_id, row["owner_id"]),
        mention_author=False,
    )


@bot.tree.command(name="manage", description="Open the interactive management panel for a VPS")
@app_commands.describe(vps_id="VPS ID, e.g. atlashost-vps-0001")
async def manage_slash(ix: discord.Interaction, vps_id: str):
    await ix.response.defer()
    row = fetch_vps(vps_id)
    if not row:
        await ix.followup.send(f"VPS `{vps_id}` not found.", ephemeral=True)
        return
    if row["owner_id"] != ix.user.id and not is_admin(ix):
        await ix.followup.send("You don't own this VPS.", ephemeral=True)
        return
    status = await asyncio.to_thread(live_container_status, vps_id)
    await ix.edit_original_response(
        embed=build_manage_embed(row, status),
        view=ManageView(vps_id, row["owner_id"]),
    )


@bot.tree.command(name="apply-specs", description="Admin: re-apply fake specs to an existing VPS")
@app_commands.describe(vps_id="VPS ID, e.g. atlashost-vps-0001")
async def apply_specs_cmd(ix: discord.Interaction, vps_id: str):
    if not is_admin(ix):
        await ix.response.send_message("Admin only.", ephemeral=True)
        return
    await ix.response.defer(ephemeral=True)
    row = fetch_vps(vps_id)
    if not row:
        await ix.followup.send(f"VPS `{vps_id}` not found.", ephemeral=True)
        return
    try:
        def _apply():
            ct = get_docker().containers.get(vps_id)
            apply_fake_specs(ct, row["ram_mb"], row["cpu_cores"], row["disk_gb"], row["cpu_name"], row["gpu_name"])
        await asyncio.to_thread(_apply)
        await ix.followup.send(f"Re-applied fake specs to `{vps_id}`.", ephemeral=True)
    except Exception as exc:
        await ix.followup.send(f"Failed to apply specs: `{exc}`", ephemeral=True)


@bot.tree.command(name="create-vps", description="Provision a new Docker systemd VPS")
@app_commands.describe(
    owner="VPS owner",
    os_key="ubuntu22, ubuntu24, or debian12",
    ram_mb="RAM in MB (e.g. 2048)",
    cpu_cores="vCPU cores (e.g. 2)",
    disk_gb="Disk size in GB (e.g. 20)",
    cpu_key="ryzen9 or xeon",
    gpu_key="Optional GPU tag (rtx5070)",
)
async def create_vps_cmd(
    ix: discord.Interaction,
    owner: discord.Member,
    os_key: str = "ubuntu24",
    ram_mb: int = 2048,
    cpu_cores: float = 2.0,
    disk_gb: int = 20,
    cpu_key: str = "ryzen9",
    gpu_key: str | None = None,
):
    if not is_admin(ix):
        await ix.response.send_message("Admin only.", ephemeral=True)
        return
    if os_key not in OS_MAP:
        await ix.response.send_message(f"Invalid OS. Choose from: {', '.join(OS_MAP)}", ephemeral=True)
        return

    # Acknowledge immediately so Discord never times out after 3 seconds.
    await ix.response.defer()

    cpu_name = CPU_MAP.get(cpu_key, CPU_MAP["ryzen9"])
    gpu_name = gpu_key if gpu_key in GPU_MAP else None
    image, os_label = OS_MAP[os_key]
    vps_id = await asyncio.to_thread(next_id)

    await ix.edit_original_response(embed=em(f"Provisioning {vps_id}", f"Owner: {owner.mention}\nStarting...", YELLOW))
    loop = asyncio.get_running_loop()

    def _progress(pct, msg):
        asyncio.run_coroutine_threadsafe(
            ix.edit_original_response(embed=em(f"Provisioning {vps_id}", f"**{pct}%** — {msg}", YELLOW)),
            loop,
        )

    try:
        ct_id, sshx_url = await asyncio.to_thread(
            provision, vps_id, image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_name, _progress
        )
    except Exception as exc:
        await ix.edit_original_response(embed=em("Provision Failed", f"`{exc}`", RED))
        return

    c = get_db()
    try:
        with c:
            c.execute(
                """INSERT INTO vps
                   (vps_id, owner_id, container_id, os_image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_name, ssh_cmd, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')""",
                (vps_id, owner.id, ct_id, image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_name, sshx_url),
            )
    finally:
        c.close()

    delivered = await send_sshx_dm(owner, vps_id, sshx_url)
    fields = [
        ("VPS ID", f"`{vps_id}`", True),
        ("OS", os_label, True),
        ("Specs", f"{ram_mb} MB RAM | {cpu_cores} vCPU | {disk_gb} GB", False),
        ("sshx DM", "Sent privately" if delivered else "Failed (DMs closed)", True),
    ]
    await ix.edit_original_response(embed=em("VPS Created", f"Owner: {owner.mention}", GREEN, fields))


@bot.tree.command(name="list", description="Admin: view live node usage and all VPS instances")
async def list_cmd(ix: discord.Interaction):
    if not is_admin(ix):
        await ix.response.send_message("Admin only.", ephemeral=True)
        return
    await ix.response.defer(ephemeral=True)
    rep = await asyncio.to_thread(collect_node_and_vps_report)
    lines = [
        f"`{v['vps_id']}` — <@{v['owner_id']}> — `{v['status']}` ({v['ram_mb']}MB / {v['cpu_cores']}c / {v['disk_gb']}GB)"
        for v in rep["vps_items"][:20]
    ] or ["No VPS instances provisioned."]
    fields = [
        ("Host CPU", f"{rep['cpu_pct']}% ({rep['cpu_logical']} cores, load {rep['load_avg']})", False),
        ("Host RAM", f"{rep['ram_used_gb']} / {rep['ram_total_gb']} GB ({rep['ram_pct']}%)", True),
        ("Host Disk", f"{rep['disk_used_gb']} / {rep['disk_total_gb']} GB ({rep['disk_pct']}%)", True),
        ("Allocated", f"{rep['alloc_ram_gb']} GB RAM | {rep['alloc_cpu']} vCPU | {rep['alloc_disk_gb']} GB", False),
        ("VPS Instances", f"{rep['running_vps']}/{rep['total_vps']} running", True),
    ]
    await ix.followup.send(embed=em("AtlasHost Node & VPS List", "\n".join(lines), BLUE, fields), ephemeral=True)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise SystemExit("DISCORD_TOKEN is not set in .env")
    init_db()
    bot.run(DISCORD_TOKEN)
