"""
╔═══════════════════════════════════════════════════════╗
║           AtlasHost VPS Manager Bot                  ║
║  Server: 180GB RAM | 94 Core CPU | Docker + systemd  ║
║  • Docker VPS with nested Docker + systemd                   ║
║  • Full systemctl support                            ║
║  • sshx browser SSH access (sent via private DM)     ║
║  • Interactive !manage panel (Start/Stop/Reinstall)  ║
║  • Admin /list command with live node usage          ║
║  • Fake neofetch specs                               ║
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
        row = c.execute("SELECT vps_id FROM vps ORDER BY vps_id DESC LIMIT 1").fetchone()
    finally:
        c.close()
    db_num = 1 if not row else int(row["vps_id"].split("-")[-1]) + 1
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
    return f"atlashost-vps-{max(db_num, dk_max + 1):04d}"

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
    # Remove only an existing container with this exact managed VPS name.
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
    # Nested Docker requires privileged mode + cgroup access. This is intentionally
    # isolated to the VPS container; never mount the host Docker socket into it.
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
    # Validate nested Docker daemon; do not expose the host Docker socket.
    check = ct.exec_run("bash -lc 'docker info >/tmp/docker-info.txt 2>&1'", tty=False)
    if check.exit_code != 0:
        output = ct.exec_run("cat /tmp/docker-info.txt", tty=False)
        raise RuntimeError("Nested Docker validation failed: " + (output.output or b"").decode(errors="ignore")[-1600:])

    progress(88, "Configuring VPS welcome message")
    write_file(ct, "/etc/motd", f"\n  Welcome to AtlasHost VPS ({vps_id})\n  OS: {os_label} | RAM: {ram_mb} MB | CPU: {cpu_cores} vCPU\n  Docker Engine + neofetch installed\n\n")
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
class ManageView(discord.ui.View):
    def __init__(self, vps_id: str, requester_id: int, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.vps_id = vps_id
        self.requester_id = requester_id

    async def interaction_check(self, ix: discord.Interaction) -> bool:
        if ix.user.id == self.requester_id or is_admin(ix):
            return True
        await ix.response.send_message(
            embed=em("Access Denied", "Only the person who opened this control panel or an admin can use these controls.", RED),
            ephemeral=True,
        )
        return False

    async def _refresh_panel(self, ix: discord.Interaction):
        row = await asyncio.to_thread(fetch_vps, self.vps_id)
        if not row:
            for child in self.children:
                child.disabled = True
            return await ix.message.edit(
                embed=em("VPS Deleted", f"`{self.vps_id}` no longer exists.", RED),
                view=self,
            )
        status = await asyncio.to_thread(live_container_status, self.vps_id)
        await ix.message.edit(embed=build_manage_embed(row, status), view=self)

    @discord.ui.button(label="Start", style=discord.ButtonStyle.success, row=0)
    async def btn_start(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer(ephemeral=True)
        try:
            def _start():
                ct = get_docker().containers.get(self.vps_id)
                if ct.status != "running":
                    ct.start()
                    time.sleep(3)
                set_vps_status(self.vps_id, "running")
            await asyncio.to_thread(_start)
            await self._refresh_panel(ix)
            await ix.followup.send(embed=em("Started", f"`{self.vps_id}` is now running.", GREEN), ephemeral=True)
        except Exception as e:
            await ix.followup.send(embed=em("Start Failed", f"`{e}`", RED), ephemeral=True)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, row=0)
    async def btn_stop(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer(ephemeral=True)
        try:
            def _stop():
                ct = get_docker().containers.get(self.vps_id)
                if ct.status == "running":
                    ct.stop(timeout=10)
                set_vps_status(self.vps_id, "stopped")
            await asyncio.to_thread(_stop)
            await self._refresh_panel(ix)
            await ix.followup.send(embed=em("Stopped", f"`{self.vps_id}` has been stopped.", YELLOW), ephemeral=True)
        except Exception as e:
            await ix.followup.send(embed=em("Stop Failed", f"`{e}`", RED), ephemeral=True)

    @discord.ui.button(label="Restart", style=discord.ButtonStyle.primary, row=0)
    async def btn_restart(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer(ephemeral=True)
        try:
            def _restart():
                ct = get_docker().containers.get(self.vps_id)
                ct.restart(timeout=10)
                time.sleep(5)
                return regen_sshx(self.vps_id)
            url = await asyncio.to_thread(_restart)
            dm_ok = await send_sshx_dm(ix.user, self.vps_id, url, note="Your VPS restarted and a fresh sshx session is ready.")
            await self._refresh_panel(ix)
            msg = "Restarted and sent the new sshx link to your DMs." if dm_ok else "Restarted, but I could not DM you. Enable DMs from server members and click **Regen sshx (DM)**."
            await ix.followup.send(embed=em("Restarted", msg, GREEN if dm_ok else YELLOW), ephemeral=True)
        except Exception as e:
            await ix.followup.send(embed=em("Restart Failed", f"`{e}`", RED), ephemeral=True)

    @discord.ui.button(label="Regen sshx (DM)", style=discord.ButtonStyle.secondary, row=1)
    async def btn_regen_sshx(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer(ephemeral=True)
        try:
            url = await asyncio.to_thread(regen_sshx, self.vps_id)
            dm_ok = await send_sshx_dm(ix.user, self.vps_id, url, note="Here is your newly regenerated sshx link.")
            await self._refresh_panel(ix)
            if dm_ok:
                await ix.followup.send(embed=em("sshx Sent", "Sent your new sshx link privately to your DMs.", GREEN), ephemeral=True)
            else:
                await ix.followup.send(embed=em("DMs Closed", "Enable DMs from server members so I can send your sshx link privately.", YELLOW), ephemeral=True)
        except Exception as e:
            await ix.followup.send(embed=em("sshx Failed", f"`{e}`", RED), ephemeral=True)

    @discord.ui.button(label="Reinstall OS", style=discord.ButtonStyle.danger, row=1)
    async def btn_reinstall(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.send_message(
            embed=em(
                "Confirm OS Reinstallation",
                f"⚠️ Reinstalling `{self.vps_id}` will permanently erase **all files and data** inside this VPS.\n\nYou will choose Ubuntu or Debian after confirming. This cannot be undone.",
                RED,
            ),
            view=ReinstallConfirmView(self.vps_id, self.requester_id),
            ephemeral=True,
        )

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, row=1)
    async def btn_delete(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.defer(ephemeral=True)
        try:
            def _rm():
                try:
                    ct = get_docker().containers.get(self.vps_id)
                    ct.remove(force=True, v=True)
                except docker.errors.NotFound:
                    pass
                c = get_db()
                try:
                    with c:
                        c.execute("DELETE FROM vps WHERE vps_id=?", (self.vps_id,))
                finally:
                    c.close()
            await asyncio.to_thread(_rm)
            await self._refresh_panel(ix)
            await ix.followup.send(embed=em("Deleted", f"`{self.vps_id}` has been deleted.", YELLOW), ephemeral=True)
        except Exception as e:
            await ix.followup.send(embed=em("Delete Failed", f"`{e}`", RED), ephemeral=True)


class ReinstallConfirmView(discord.ui.View):
    def __init__(self, vps_id: str, requester_id: int):
        super().__init__(timeout=90)
        self.vps_id = vps_id
        self.requester_id = requester_id

    async def interaction_check(self, ix: discord.Interaction) -> bool:
        if ix.user.id == self.requester_id or is_admin(ix):
            return True
        await ix.response.send_message("This confirmation belongs to another user.", ephemeral=True)
        return False

    @discord.ui.button(label="Yes, continue", style=discord.ButtonStyle.danger)
    async def confirm(self, ix: discord.Interaction, button: discord.ui.Button):
        options = [discord.SelectOption(label=label, value=key) for key, (_, label) in OS_MAP.items()]
        await ix.response.edit_message(
            embed=em("Choose Operating System", "Select the OS to install. Existing VPS data will be erased.", YELLOW),
            view=ReinstallOSSelectView(self.vps_id, self.requester_id, options),
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, ix: discord.Interaction, button: discord.ui.Button):
        await ix.response.edit_message(embed=em("Reinstall Cancelled", "No VPS data was changed.", GREEN), view=None)


class ReinstallOSSelectView(discord.ui.View):
    def __init__(self, vps_id: str, requester_id: int, options):
        super().__init__(timeout=120)
        self.vps_id = vps_id
        self.requester_id = requester_id
        self.os_select.options = options

    async def interaction_check(self, ix: discord.Interaction) -> bool:
        if ix.user.id == self.requester_id or is_admin(ix):
            return True
        await ix.response.send_message("This OS selection belongs to another user.", ephemeral=True)
        return False

    @discord.ui.select(placeholder="Select Ubuntu or Debian", min_values=1, max_values=1)
    async def os_select(self, ix: discord.Interaction, select: discord.ui.Select):
        await ix.response.defer(ephemeral=True, thinking=True)
        key = select.values[0]
        image, label = OS_MAP[key]
        row = await asyncio.to_thread(fetch_vps, self.vps_id)
        if not row:
            return await ix.followup.send(embed=em("Not Found", "This VPS record no longer exists.", RED), ephemeral=True)
        try:
            ct_id, url = await asyncio.to_thread(
                provision, self.vps_id, image, label, row["ram_mb"], row["cpu_cores"],
                row["disk_gb"], row["cpu_name"], row["gpu_name"],
            )
            c = get_db()
            try:
                with c:
                    c.execute(
                        "UPDATE vps SET container_id=?, os_image=?, os_label=?, ssh_cmd=?, status='running' WHERE vps_id=?",
                        (ct_id, image, label, url, self.vps_id),
                    )
            finally:
                c.close()
            dm_ok = await send_sshx_dm(ix.user, self.vps_id, url, note="Your VPS has been reinstalled with a fresh OS.")
            await ix.followup.send(
                embed=em("OS Reinstalled", f"`{self.vps_id}` is now running **{label}**.\nAll previous VPS data was erased.\nSSHX DM: {'sent' if dm_ok else 'not delivered; run /sshx'}", GREEN if dm_ok else YELLOW),
                ephemeral=True,
            )
        except Exception as exc:
            await ix.followup.send(embed=em("Reinstall Failed", f"`{exc}`", RED), ephemeral=True)


class ManageSelectView(discord.ui.View):
    def __init__(self, rows, requester_id: int, timeout: float = 180):
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        options = [
            discord.SelectOption(
                label=r["vps_id"],
                description=f"{r['os_label']} • {r['ram_mb']}MB • {r['cpu_cores']} vCPU",
                value=r["vps_id"],
            )
            for r in rows[:25]
        ]
        select = discord.ui.Select(placeholder="Choose a VPS to manage...", options=options)
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, ix: discord.Interaction):
        if ix.user.id != self.requester_id and not is_admin(ix):
            return await ix.response.send_message(
                embed=em("Access Denied", "Run `!manage` yourself to pick your VPS.", RED),
                ephemeral=True,
            )
        vid = ix.data["values"][0]
        row = await asyncio.to_thread(fetch_vps, vid)
        if not row:
            return await ix.response.send_message(
                embed=em("Not Found", f"`{vid}` no longer exists.", RED),
                ephemeral=True,
            )
        status = await asyncio.to_thread(live_container_status, vid)
        await ix.response.edit_message(
            embed=build_manage_embed(row, status),
            view=ManageView(vid, ix.user.id),
        )

# ─────────────────────────────────────────────────────
# DISCORD BOT + PREFIX (!manage) & SLASH COMMANDS
# ─────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    init_db()
    try:
        synced = await bot.tree.sync()
        log.info(f"Synced {len(synced)} slash commands as {bot.user}")
    except Exception as e:
        log.error(f"Slash sync failed: {e}")

@bot.command(name="manage")
async def manage_prefix(ctx: commands.Context, vps_id: str | None = None):
    """Open interactive VPS control panel (Start, Stop, Restart, Reinstall, Regen sshx -> DM, Delete)."""
    admin = is_admin_member(ctx.author, ctx.guild)
    if vps_id:
        row = await asyncio.to_thread(fetch_vps, vps_id)
        if not row:
            return await ctx.send(embed=em("Not Found", f"`{vps_id}` was not found.", RED))
        if not (admin or row["owner_id"] == ctx.author.id):
            return await ctx.send(embed=em("Access Denied", "You do not own this VPS.", RED))
        status = await asyncio.to_thread(live_container_status, vps_id)
        return await ctx.send(
            embed=build_manage_embed(row, status),
            view=ManageView(vps_id, ctx.author.id),
        )

    rows = await asyncio.to_thread(fetch_user_vps, ctx.author.id, admin)
    if not rows:
        return await ctx.send(embed=em("No VPS Found", "You don't have any VPS instances yet.", YELLOW))
    if len(rows) == 1:
        row = rows[0]
        status = await asyncio.to_thread(live_container_status, row["vps_id"])
        return await ctx.send(
            embed=build_manage_embed(row, status),
            view=ManageView(row["vps_id"], ctx.author.id),
        )
    await ctx.send(
        embed=em("Select a VPS", "Pick one of your VPS instances from the menu below.", BLUE),
        view=ManageSelectView(rows, ctx.author.id),
    )

@bot.tree.command(name="list", description="[Admin] List all VPS instances and live host node usage")
async def list_admin(ix: discord.Interaction):
    if not is_admin(ix):
        return await ix.response.send_message(
            embed=em("Access Denied", "This command is restricted to administrators.", RED),
            ephemeral=True,
        )
    await ix.response.defer(ephemeral=True)
    report = await asyncio.to_thread(collect_node_and_vps_report)

    lines = []
    for item in report["vps_items"][:20]:
        gpu_tag = f" | GPU: {GPU_MAP[item['gpu_name']]}" if item["gpu_name"] in GPU_MAP else ""
        lines.append(
            f"• **`{item['vps_id']}`** (`{item['status']}`) — Owner: <@{item['owner_id']}>\n"
            f"  OS: {item['os_label']} | RAM: {item['ram_mb']} MB | CPU: {item['cpu_cores']} vCPU | Disk: {item['disk_gb']} GB{gpu_tag}"
        )
    if len(report["vps_items"]) > 20:
        lines.append(f"… and {len(report['vps_items']) - 20} more VPS instance(s).")

    vps_block = "\n".join(lines) if lines else "No VPS instances provisioned yet."
    fields = [
        ("Host CPU Usage", f"`{report['cpu_pct']:.1f}%` ({report['cpu_logical']} threads)\nLoad avg: `{report['load_avg']}`", True),
        ("Host RAM Usage", f"`{report['ram_used_gb']} / {report['ram_total_gb']} GB` (`{report['ram_pct']:.1f}%`)", True),
        ("Host Disk Usage", f"`{report['disk_used_gb']} / {report['disk_total_gb']} GB` (`{report['disk_pct']:.1f}%`)", True),
        (
            "VPS Allocation Summary",
            f"Total VPS: **{report['total_vps']}** (Running: **{report['running_vps']}**)\n"
            f"Allocated: `{report['alloc_ram_gb']} GB` RAM | `{report['alloc_cpu']}` vCPU | `{report['alloc_disk_gb']} GB` Disk",
            False,
        ),
        ("Provisioned VPS Instances", vps_block[:1024], False),
    ]
    await ix.followup.send(
        embed=em("AtlasHost Node Usage & VPS List", "", BLUE, fields),
        ephemeral=True,
    )

@bot.tree.command(name="create-vps", description="Deploy a new AtlasHost VPS (sshx sent via private DM)")
@app_commands.choices(
    os_key=[app_commands.Choice(name=label, value=key) for key, (_, label) in OS_MAP.items()],
    cpu_key=[app_commands.Choice(name=label, value=key) for key, label in CPU_MAP.items()],
)
async def create_vps(
    ix: discord.Interaction,
    os_key: str,
    ram_mb: int,
    cpu_cores: float,
    disk_gb: int = 20,
    cpu_key: str = "ryzen9",
    gpu_key: str | None = None,
    owner: discord.Member | None = None,
):
    if not (is_admin(ix) or is_allowed(ix.user.id)):
        return await ix.response.send_message(
            embed=em("Access Denied", "You are not authorized to create VPS instances.", RED),
            ephemeral=True,
        )
    await ix.response.defer()
    target = owner or ix.user
    image, os_label = OS_MAP[os_key]
    cpu_name = CPU_MAP[cpu_key]
    vid = await asyncio.to_thread(next_id)
    loop = asyncio.get_running_loop()
    async def update_progress(percent, message):
        filled = percent // 5
        bar = "█" * filled + "░" * (20 - filled)
        await ix.edit_original_response(embed=em(
            f"Creating AtlasHost VPS — {vid}",
            f"`[{bar}]` **{percent}%**\n{message}\n\nPlease wait while the container is configured.", BLUE
        ))
    def progress_cb(percent, message):
        asyncio.run_coroutine_threadsafe(update_progress(percent, message), loop)
    await update_progress(1, "Starting provisioning")
    try:
        ct_id, sshx_url = await asyncio.to_thread(
            provision, vid, image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_key, progress_cb
        )
    except Exception as e:
        return await ix.followup.send(embed=em("Provision Failed", f"`{e}`", RED))

    c = get_db()
    try:
        with c:
            c.execute(
                """
                INSERT INTO vps
                (vps_id, owner_id, container_id, os_image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_name, ssh_cmd, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')
                """,
                (vid, target.id, ct_id, image, os_label, ram_mb, cpu_cores, disk_gb, cpu_name, gpu_key, sshx_url),
            )
    finally:
        c.close()

    dm_ok = await send_sshx_dm(target, vid, sshx_url, note="Your new AtlasHost VPS has been successfully created.")
    dm_note = (
        f"Sent privately to {target.mention}'s DMs."
        if dm_ok
        else f"Could not DM {target.mention} (DMs closed). Run `!manage {vid}` and click **Regen sshx (DM)** after enabling DMs."
    )
    fields = [
        ("VPS ID", f"`{vid}`", True),
        ("Operating System", os_label, True),
        ("RAM", f"{ram_mb} MB", True),
        ("CPU", f"{cpu_cores} vCPU — {cpu_name}", False),
        ("Disk", f"{disk_gb} GB", True),
    ]
    if gpu_key and gpu_key in GPU_MAP:
        fields.append(("GPU", GPU_MAP[gpu_key], True))
    fields.append(("sshx Access", dm_note, False))

    await ix.followup.send(
        embed=em(
            "VPS Successfully Created",
            f"{target.mention}'s VPS has been successfully created with the following specs:",
            GREEN if dm_ok else YELLOW,
            fields,
        )
    )

@bot.tree.command(name="sshx", description="Send or regenerate the sshx link for a VPS via private DM")
async def sshx_cmd(ix: discord.Interaction, vps_id: str, regenerate: bool = False):
    if not (is_admin(ix) or owns(ix.user.id, vps_id)):
        return await ix.response.send_message(
            embed=em("Access Denied", "You do not own this VPS.", RED),
            ephemeral=True,
        )
    await ix.response.defer(ephemeral=True)
    try:
        if regenerate:
            url = await asyncio.to_thread(regen_sshx, vps_id)
        else:
            row = await asyncio.to_thread(fetch_vps, vps_id)
            if not row:
                return await ix.followup.send(embed=em("Not Found", f"`{vps_id}` not found.", RED), ephemeral=True)
            url = row["ssh_cmd"] or await asyncio.to_thread(regen_sshx, vps_id)
        dm_ok = await send_sshx_dm(ix.user, vps_id, url)
        if dm_ok:
            await ix.followup.send(embed=em("Sent to DM", f"Your private sshx link for `{vps_id}` was sent to your DMs.", GREEN), ephemeral=True)
        else:
            await ix.followup.send(embed=em("DMs Closed", "Please enable DMs from server members so I can send your sshx link privately.", YELLOW), ephemeral=True)
    except Exception as e:
        await ix.followup.send(embed=em("sshx Error", f"`{e}`", RED), ephemeral=True)

@bot.tree.command(name="restart-vps", description="Restart a VPS and DM its fresh sshx link")
async def restart_vps(ix: discord.Interaction, vps_id: str):
    if not (is_admin(ix) or owns(ix.user.id, vps_id)):
        return await ix.response.send_message(
            embed=em("Access Denied", "You do not own this VPS.", RED),
            ephemeral=True,
        )
    await ix.response.defer(ephemeral=True)
    try:
        def _restart():
            ct = get_docker().containers.get(vps_id)
            ct.restart()
            time.sleep(5)
            return regen_sshx(vps_id)

        url = await asyncio.to_thread(_restart)
        dm_ok = await send_sshx_dm(ix.user, vps_id, url, note="Your VPS restarted and a fresh sshx link is ready.")
        msg = "New sshx link sent privately to your DMs." if dm_ok else "Restarted, but DMs are closed. Enable DMs and run `/sshx`."
        await ix.followup.send(embed=em(f"VPS Restarted — {vps_id}", msg, GREEN if dm_ok else YELLOW), ephemeral=True)
    except Exception as e:
        await ix.followup.send(embed=em("Restart Error", f"`{e}`", RED), ephemeral=True)

@bot.tree.command(name="delete-vps", description="Delete a VPS container and its database record")
async def delete_vps(ix: discord.Interaction, vps_id: str):
    if not (is_admin(ix) or owns(ix.user.id, vps_id)):
        return await ix.response.send_message(
            embed=em("Access Denied", "You do not own this VPS.", RED),
            ephemeral=True,
        )
    await ix.response.defer(ephemeral=True)
    try:
        def _rm():
            try:
                ct = get_docker().containers.get(vps_id)
                ct.remove(force=True, v=True)
            except docker.errors.NotFound:
                pass
            c = get_db()
            try:
                with c:
                    c.execute("DELETE FROM vps WHERE vps_id=?", (vps_id,))
            finally:
                c.close()

        await asyncio.to_thread(_rm)
        await ix.followup.send(embed=em("VPS Deleted", f"`{vps_id}` removed.", YELLOW), ephemeral=True)
    except Exception as e:
        await ix.followup.send(embed=em("Delete Error", f"`{e}`", RED), ephemeral=True)

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN missing in environment / .env")
    bot.run(DISCORD_TOKEN)
