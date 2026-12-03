#!/usr/bin/env python3
"""qemu-pc98-launcher — GTK3 control panel for kaz's qemu-pc98 build.

Drives a qemu-pc98 build through its HMP monitor socket
(~/pc98-mon.sock, the same socket run-pc98.sh uses).  The QEMU
binary defaults to the in-tree build in ~/qemu-pc98 and can be
changed in the QEMU row (the choice is saved; $QEMU_PC98_BIN and
PATH are honoured as fallbacks):

The BASIC row optionally names a 32 KiB BASIC ROM image (the
clean-room interpreter) that replaces the fork's bundled stub
BASIC bank through the basic-rom machine property; the choice
is saved, and an empty row keeps the stub.

The VNCモード toggle serves the guest display over VNC instead
of an SDL window (QEMU builds with VNC enabled only) and opens a
viewer on it.  Under a Wayland desktop the SDL window may get no
relative mouse motion from an absolute host pointer, while VNC
delivers absolute pointer events, so the bus mouse works there.

- start QEMU with a machine type, HDD / HDD2 / FDD1 / FDD2 images,
  an optional PC-9801-86 sound board (YM2608 OPNA) and the optional
  pc98bioslog plugin
- optionally mount a host folder as a shared drive through the
  fork's fat98 block driver (its own IDE slot, index 2; the guest
  sees it as the next hard-disk letter, read/write or read-only)
- swap or eject FDD1 / FDD2 while QEMU is running
- reset, screenshot (saved as PNG under ~/pc98-shots), quit

If a QEMU started elsewhere already owns the monitor socket, the
panel attaches to it in control-only mode instead of starting a
second instance.  Closing the panel leaves QEMU running.

The HDD images can only be chosen at start time: QEMU cannot
hot-swap the IDE system disks of a running guest.  Two IDE hard
disks (HDD / HDD2) are supported, plus two SASI hard disks
(SASI / SASI2) through the fork's pc98-sasi board: an .hdi/.nhdi
image there is attached with the geometry from its header, which
is how 256-byte-sector hard disks are booted.

GTK3 is used because it renders with cairo: reliable on the Xfce
desktop and in headless X servers alike, with proper font smoothing
(the earlier Tk version's fonts looked jagged).
"""

import json
import locale
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import zlib

HOME = os.path.expanduser("~")
DEFAULT_QEMU_BIN = os.path.join(HOME, "qemu-pc98", "build",
                                "qemu-system-i386")
QEMU_BIN = DEFAULT_QEMU_BIN
MON_SOCK = os.path.join(HOME, "pc98-mon.sock")
BIOSLOG_SO = os.path.join(HOME, "pc98bioslog.so")
BIOSLOG_FILE = os.path.join(HOME, "pc98-bios.log")
VNC_QEMU_BIN = os.path.join(HOME, "qemu-pc98-vnc-wt", "build",
                            "qemu-system-i386")
# User-level VNC viewer installs live here (see vnc_viewer_command).
VNC_VIEWER_DIRS = [os.path.join(HOME, "tools", "vnc-viewer", "root",
                                "usr", "bin")]
SHOT_DIR = os.path.join(HOME, "pc98-shots")
SHARE = "/mnt/hgfs/share"
DEFAULT_HDD_CANDIDATES = [
    os.path.join(SHARE, "HDD1.raw"),
    os.path.join(HOME, "pc98-hdd.img"),
]
STATE_PATH = os.path.join(HOME, ".config", "qemu-pc98-launcher",
                          "state.json")
DIPSW_DEFAULT = (0x3e, 0x73, 0x7b)
DIPSW_DESCRIPTIONS = (
    (
        "ON: 400ライン系\nOFF: 200ライン系",
        "ON: 0（機種固有）\nOFF: 1（機種固有）",
        "ON: プラズマ表示を使用する\nOFF: 使用しない",
        "ON: 内蔵#3/#4・外付#1/#2\nOFF: 内蔵#1/#2・外付#3/#4",
        "ON: 同期方式コードを0にする\nOFF: 1にする（SW1-6と組合せ）",
        "ON: 同期方式コードを0にする\nOFF: 1にする（SW1-5と組合せ）",
        "ON: 512バイト\nOFF: 256バイト",
        "ON: 拡張（4096色中16色）\nOFF: 標準（8色）",
    ),
    (
        "ON: BASICモード\nOFF: ターミナルモード",
        "ON: 20行表示\nOFF: 25行表示",
        "ON: 内容を保持\nOFF: メモリースイッチを初期化",
        "ON: 内蔵固定ディスクを切り離す\nOFF: 使用する",
        "ON: 5 MHz\nOFF: 2.5 MHz",
        "ON: 内蔵IDEディスクを無効\nOFF: 有効",
        "ON: 0（機種固有）\nOFF: 1（機種固有）",
        "ON: PRXDUPD bit 5を1にする\nOFF: bit 5を0にする",
    ),
    (
        "ON: モードコード上位ビット=0\nOFF: 1（SW3-2と組合せ）",
        "ON: モードコード下位ビット=0\nOFF: 1（640K/1M/自動判別を選択）",
        "ON: 15秒後にモーター停止\nOFF: 停止制御をしない",
        "ON: 互換DMAクロック\nOFF: 高速クロック",
        "ON: 内蔵RAM領域を切り離す\nOFF: 有効にする",
        "ON: Lowモード\nOFF: Highモード",
        "ON: 0（機種固有）\nOFF: 1（機種固有）",
        "ON: BIOSへ286/386種別を通知\nOFF: V30種別を通知",
    ),
)


def _load_state():
    try:
        with open(STATE_PATH) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w") as f:
            json.dump(state, f)
    except OSError:
        pass


def _load_last_dir():
    d = _load_state().get("last_dir") or ""
    return d if os.path.isdir(d) else ""


LAST_DIR = _load_last_dir()


def remember_dir(path):
    """Record the directory of a chosen file/folder so the next
    picker opens there; persisted across restarts."""
    global LAST_DIR
    d = path if os.path.isdir(path) else os.path.dirname(path)
    if not d or not os.path.isdir(d):
        return
    LAST_DIR = d
    state = _load_state()
    state["last_dir"] = d
    _save_state(state)


def start_dir(current=""):
    """Where a picker opens: the current entry's directory first,
    then the remembered directory, then the home directory."""
    for cand in (current, LAST_DIR):
        if cand:
            d = cand if os.path.isdir(cand) else os.path.dirname(cand)
            if d and os.path.isdir(d):
                return d
    return HOME


def _is_executable(path):
    return bool(path) and os.path.isfile(path) and os.access(path,
                                                             os.X_OK)


def saved_qemu_bin():
    """The QEMU binary path saved in the settings, or "" when it is
    unset or no longer points at an executable."""
    path = os.path.expanduser(_load_state().get("qemu_bin") or "")
    return path if _is_executable(path) else ""


def set_qemu_bin(path):
    """Persist the chosen QEMU binary path in the settings file."""
    state = _load_state()
    state["qemu_bin"] = os.path.expanduser(path)
    _save_state(state)


BASIC_ROM_SIZE = 32768


def saved_basic_rom():
    """The BASIC ROM path saved in the settings, or "" when unset.

    Unlike the QEMU binary there is no fallback: an unset BASIC
    ROM simply means the fork's bundled stub BASIC bank runs.
    """
    return os.path.expanduser(_load_state().get("basic_rom") or "")


def set_basic_rom(path):
    """Persist the chosen BASIC ROM path ("" clears the choice)."""
    state = _load_state()
    if path:
        state["basic_rom"] = os.path.expanduser(path)
    else:
        state.pop("basic_rom", None)
    _save_state(state)


def basic_rom_error(path):
    """Why the chosen BASIC ROM cannot be used, or "" when it can.

    The fork's basic-rom machine property loads the file as the
    32 KiB BASIC bank and refuses anything else, so the same
    checks are made here to fail before QEMU is started.
    """
    if not path:
        return ""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        return f"BASIC ROMが見つかりません: {path}"
    if os.path.getsize(path) != BASIC_ROM_SIZE:
        return f"BASIC ROMのサイズが32 KiBではありません: {path}"
    return ""


def qemu_bin():
    """Resolve which QEMU binary to run.

    Priority: the saved setting, $QEMU_PC98_BIN, a qemu-system-i386
    found on PATH, then the in-tree build default.  Candidates that
    do not point at an executable are skipped; if none qualifies,
    the default is returned as-is so the caller can name it in an
    error message.
    """
    for cand in (saved_qemu_bin(),
                 os.environ.get("QEMU_PC98_BIN", ""),
                 shutil.which("qemu-system-i386") or "",
                 DEFAULT_QEMU_BIN):
        if _is_executable(cand):
            return cand
    return DEFAULT_QEMU_BIN


def qemu_child_env():
    """Environment for the spawned QEMU process.

    Based on the current environment, with the locally built QEMU
    dependencies prepended to LD_LIBRARY_PATH.  SDL_VIDEODRIVER
    defaults to x11: under a Wayland desktop SDL's native backend
    may receive no relative mouse motion (e.g. when the host feeds
    the session an absolute pointer), while the XWayland path
    works.  An explicitly set SDL_VIDEODRIVER is left untouched.
    """
    env = dict(os.environ)
    deps = os.path.join(HOME, "qemu-deps", "usr", "lib",
                        "x86_64-linux-gnu")
    env["LD_LIBRARY_PATH"] = deps + ":" + env.get("LD_LIBRARY_PATH", "")
    env.setdefault("SDL_VIDEODRIVER", "x11")
    return env


def saved_vnc_mode():
    """Whether VNC mode is on in the saved settings (default off)."""
    return bool(_load_state().get("vnc_mode"))


def set_vnc_mode(on):
    """Persist the VNC mode toggle in the settings file."""
    state = _load_state()
    if on:
        state["vnc_mode"] = True
    else:
        state.pop("vnc_mode", None)
    _save_state(state)


def saved_dipsw():
    """Return the three saved DIP switch bytes or NP21W defaults."""
    values = _load_state().get("dipsw")
    if (isinstance(values, list) and len(values) == 3 and
            all(type(value) is int and 0 <= value <= 0xff
                for value in values)):
        return tuple(values)
    return DIPSW_DEFAULT


def set_dipsw(values):
    """Persist SW1, SW2, and SW3 as byte values."""
    if len(values) != 3 or any(not 0 <= value <= 0xff
                               for value in values):
        raise ValueError("DIP switch values must be three bytes")
    state = _load_state()
    state["dipsw"] = list(values)
    _save_state(state)


def binary_supports_vnc(path):
    """Whether the QEMU binary at path was built with VNC support.

    "-display help" does not list vnc even on VNC builds of this
    QEMU, but "-help" only documents the -display vnc / -vnc
    options when VNC is compiled in, so that text is the test.
    """
    try:
        out = subprocess.run([path, "-help"], env=qemu_child_env(),
                             capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = out.stdout + out.stderr
    return any(line.startswith("-display vnc=") or
               line.startswith("-vnc ")
               for line in text.splitlines())


def _port_in_use(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def pick_vnc_display(first=9):
    """The first VNC display number, counting up from `first`,
    whose TCP port (5900 + display) is not already in use on
    localhost."""
    n = first
    while n < first + 100 and _port_in_use(5900 + n):
        n += 1
    return n


def wait_vnc_port(display, proc, timeout=5.0):
    """Wait until a VNC server accepts a connection on the display
    port; False when the QEMU process exits first or the timeout
    passes."""
    deadline = time.time() + timeout
    port = 5900 + display
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        if _port_in_use(port):
            return True
        time.sleep(0.1)
    return False


def vnc_viewer_command(display):
    """(argv, env) opening a VNC viewer on the given display, or
    None when no viewer is installed.

    Viewers on PATH win; user-level installs in VNC_VIEWER_DIRS are
    the fallback, with their private library directory prepended to
    LD_LIBRARY_PATH in env.  Each viewer takes the address in its
    own form: gvncviewer and the TigerVNC viewers want
    host:display, GNOME Connections and Vinagre want a vnc:// URL,
    and Remmina wants it after -c.
    """
    port = 5900 + display
    for name in ("gvncviewer", "vncviewer", "xtigervncviewer",
                 "gnome-connections", "remmina", "vinagre"):
        exe = shutil.which(name)
        libdir = ""
        if not exe:
            for d in VNC_VIEWER_DIRS:
                cand = os.path.join(d, name)
                if _is_executable(cand):
                    exe = cand
                    lib = os.path.join(
                        os.path.dirname(os.path.dirname(cand)),
                        "lib", "x86_64-linux-gnu")
                    if os.path.isdir(lib):
                        libdir = lib
                    break
        if not exe:
            continue
        if name == "remmina":
            args = ["-c", f"vnc://localhost:{port}"]
        elif name in ("gnome-connections", "vinagre"):
            args = [f"vnc://localhost:{port}"]
        else:
            args = [f"localhost:{display}"]
        env = dict(os.environ)
        if libdir:
            env["LD_LIBRARY_PATH"] = (libdir + ":" +
                                      env.get("LD_LIBRARY_PATH", ""))
        return [exe] + args, env
    return None


def fmt_for(path):
    ext = os.path.splitext(path)[1].lower()
    return {".d88": "d88", ".fdi": "fdi", ".nfd": "nfd"}.get(ext, "raw")


def _hdi_header(path):
    """The parsed HDI header fields, or None.

    An HDI file prepends a header (4096 bytes in practice) to the raw
    disk data.  Its fields are little-endian u32: header size at 0x08,
    data size at 0x0C, then sector size, sectors/track, heads and
    cylinders.  Returns (header size, data size, sector size,
    sectors/track, heads, cylinders).  The sanity checks make sure
    the header really describes the file before it is trusted.
    """
    try:
        with open(path, "rb") as f:
            hdr = f.read(0x20)
        if len(hdr) < 0x20:
            return None
        hsize, dsize, sec, spt, heads, cyls = struct.unpack_from(
            "<6I", hdr, 0x08)
        fsize = os.path.getsize(path)
    except OSError:
        return None
    if hsize < 0x20 or hsize >= fsize:
        return None
    if not sec or not spt or not heads or not cyls:
        return None
    if not dsize or dsize > fsize - hsize:
        return None
    return hsize, dsize, sec, spt, heads, cyls


def hdi_data_region(path):
    """(offset, size) of the disk-data region of an HDI image, or None.

    The QEMU fork has no HDI block driver, so an .hdi attached as a
    plain file exposes the header as the first sectors and the BIOS
    finds no IPL; the raw offset/size wrapper in hdd_drive_args()
    hides the header instead.
    """
    hdr = _hdi_header(path)
    if hdr is None:
        return None
    return hdr[0], hdr[1]


def hdd_drive_args(path, index):
    """QEMU -drive arguments for one IDE hard-disk slot.

    Plain images keep the historical form.  An .hdi image is wrapped
    in the raw block driver with an offset, so QEMU sees only the
    data region (the same bytes a stripped .raw file would present);
    writes still land in the real file at the shifted offset.  An
    .hdi whose header fails the sanity checks falls back to a plain
    attach, with a warning on stderr.
    """
    if os.path.splitext(path)[1].lower() == ".hdi":
        region = hdi_data_region(path)
        if region is not None:
            off, size = region
            return ["-drive",
                    f"if=ide,index={index},driver=raw,offset={off},"
                    f"size={size},file.driver=file,file.filename={path}"]
        print(f"warning: {path}: HDI header not understood; "
              "attaching as a plain image", file=sys.stderr)
    return ["-drive", f"file={path},if=ide,index={index},format=raw"]


def sasi_drive_args(paths):
    """QEMU arguments for the SASI slots (a list of up to two paths).

    Each image becomes an if=none drive named sasi<unit>, and one
    pc98-sasi device binds the drives.  For an .hdi/.nhdi image the
    data region is exposed through the same raw offset/size wrapper
    as the IDE path, and the geometry properties are filled from the
    image header: the board serves 256-byte blocks, so the header
    geometry is what the guest must see.  An image whose header
    fails the sanity checks (or a plain raw image) is attached
    without geometry properties, with a warning on stderr for the
    header case.
    """
    args = []
    dev = []
    for unit, path in enumerate(paths):
        if not path:
            continue
        drive_id = f"sasi{unit}"
        ext = os.path.splitext(path)[1].lower()
        hdr = _hdi_header(path) if ext in (".hdi", ".nhdi") else None
        if ext in (".hdi", ".nhdi") and hdr is None:
            print(f"warning: {path}: HDI header not understood; "
                  "attaching as a plain image", file=sys.stderr)
        if hdr is not None:
            off, size, sec, spt, heads, cyls = hdr
            args += ["-drive",
                     f"if=none,id={drive_id},driver=raw,offset={off},"
                     f"size={size},file.driver=file,"
                     f"file.filename={path}"]
            dev += [f"drive{unit}={drive_id}",
                    f"cylinders{unit}={cyls}", f"heads{unit}={heads}",
                    f"sectors{unit}={spt}"]
            if sec != 256:
                print(f"warning: {path}: sector size {sec}, but the "
                      "SASI board serves 256-byte blocks",
                      file=sys.stderr)
        else:
            args += ["-drive",
                     f"file={path},if=none,id={drive_id},format=raw"]
            dev += [f"drive{unit}={drive_id}"]
    if dev:
        args += ["-device", "pc98-sasi," + ",".join(dev)]
    return args


# Interrupt lines the PC-9801-86 sound board can be jumpered to.
# Which line a sound driver waits on depends on the software, so the
# launcher offers the plausible set; 12 is the historical default.
OPNA_IRQ_CHOICES = (3, 5, 6, 10, 12, 13)


def build_command(machine="pc9821", hdd="", hdd2="", sasi="",
                  sasi2="", fd1="", fd2="",
                  bioslog=False, sound=True, sound_irq=12, share="",
                  share_ro=False, icount_shift=None, basic_rom="",
                  vnc_display=None, dipsw=DIPSW_DEFAULT):
    if len(dipsw) != 3 or any(not 0 <= value <= 0xff for value in dipsw):
        raise ValueError("DIP switch values must be three bytes")
    dipsw_value = dipsw[0] | (dipsw[1] << 8) | (dipsw[2] << 16)
    machine = f"{machine},dipsw=0x{dipsw_value:06x}"
    if basic_rom:
        # The basic-rom machine property loads the file as the
        # BASIC bank in place of the bundled stub.
        machine = f"{machine},basic-rom={basic_rom}"
    # VNC mode replaces the SDL window with a VNC server on the
    # given display; without it the display is SDL as before.
    display = "sdl" if vnc_display is None else f"vnc=:{vnc_display}"
    cmd = [qemu_bin(), "-machine", machine, "-display", display,
           "-monitor", f"unix:{MON_SOCK},server,nowait"]
    if icount_shift is not None:
        # Pace the guest with QEMU's instruction counter instead of
        # freezing the process: SIGSTOP duty-cycling made the guest
        # miss vsync pulses (vsync-paced openings broke) and starved
        # the audio buffer.  With icount + align, virtual time tracks
        # real time, so vsync-paced code keeps its correct speed and
        # only the CPU throughput is capped (shift 7 measured at a
        # 386-class ~2.6M loop iterations/s with ~real-time frames).
        cmd += ["-icount", f"shift={icount_shift},align=on,sleep=on"]
    if sound:
        cmd += ["-audiodev", "sdl,id=snd",
                "-device", f"pc98-opna,audiodev=snd,irq={sound_irq}"]
    if bioslog:
        cmd += ["-plugin", f"{BIOSLOG_SO},log={BIOSLOG_FILE}"]
    if hdd:
        cmd += hdd_drive_args(hdd, 0)
    if hdd2:
        cmd += hdd_drive_args(hdd2, 1)
    if sasi or sasi2:
        cmd += sasi_drive_args([sasi, sasi2])
    if share:
        mode = "ro" if share_ro else "rw"
        cmd += ["-drive",
                f"file=fat98:{mode}:{share},format=raw,if=ide,index=2"]
    for unit, path in ((0, fd1), (1, fd2)):
        if path:
            cmd += ["-drive",
                    f"file={path},if=floppy,unit={unit},"
                    f"format={fmt_for(path)},readonly=on"]
        else:
            # Attach the empty drive itself, read-only: without a
            # device there is nothing for a later HMP "change" to swap
            # media into (and DOS never assigns the drive a letter);
            # without readonly=on the change itself fails with
            # "Image is read-only" because the d88/fdi/nfd drivers
            # cannot open media read-write.
            cmd += ["-drive", f"if=floppy,unit={unit},readonly=on"]
    return cmd


def create_fixed_image(path, size_mb):
    """Create a fixed-size (preallocated) raw disk image."""
    size = int(size_mb) * 1024 * 1024
    try:
        subprocess.run(["fallocate", "-l", str(size), path],
                       check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        with open(path, "wb") as f:
            f.truncate(size)


def monitor_alive():
    if not os.path.exists(MON_SOCK):
        return False
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(1.0)
        s.connect(MON_SOCK)
        s.close()
        return True
    except OSError:
        return False


def hmp(command):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5.0)
    s.connect(MON_SOCK)
    try:
        s.recv(4096)
        s.sendall((command + "\n").encode())
        time.sleep(0.3)
        out = b""
        s.settimeout(1.0)
        try:
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                out += chunk
                if out.rstrip().endswith(b"(qemu)"):
                    break
        except socket.timeout:
            pass
        return out.decode(errors="replace")
    finally:
        s.close()


def ppm_to_png(ppm_path, png_path):
    with open(ppm_path, "rb") as f:
        data = f.read()
    parts = data.split(b"\n", 3)
    dims = parts[1].split()
    w, h = int(dims[0]), int(dims[1])
    raw = parts[3]
    stride = w * 3
    rows = b"".join(b"\x00" + raw[i * stride:(i + 1) * stride]
                    for i in range(h))

    def chunk(tag, payload):
        c = struct.pack(">I", len(payload)) + tag + payload
        return c + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(rows, 6))
           + chunk(b"IEND", b""))
    with open(png_path, "wb") as f:
        f.write(png)


if "--build-command" in sys.argv:
    hdd = next((p for p in DEFAULT_HDD_CANDIDATES if os.path.exists(p)), "")
    print(build_command(hdd=hdd))
    sys.exit(0)

# Pango uses LC_CTYPE to choose CJK glyph forms.  Some desktop launchers
# export LC_ALL=C.UTF-8 even when LANG is Japanese, which selects Chinese
# punctuation and glyph shapes for this Japanese interface.
os.environ.pop("LC_ALL", None)
os.environ["LC_CTYPE"] = "ja_JP.UTF-8"
try:
    locale.setlocale(locale.LC_ALL, "")
except locale.Error:
    pass

import gi

# kaz's desktop is Xfce on X11; without this, GTK may pick the
# Wayland backend when the environment points at Wayland and the
# window never reaches the X display.  Force X11 (the environment
# may already carry a value, so this is not setdefault).
os.environ["GDK_BACKEND"] = "x11"

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402


class DriveRow(Gtk.Box):
    """One image-picker row; FD rows also get runtime swap/eject.

    With folder=True the picker selects a directory (shared folder).
    """

    def __init__(self, label, runtime, folder=False):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.folder = folder
        lab = Gtk.Label(label=label)
        lab.set_width_chars(6)
        lab.set_xalign(0)
        self.pack_start(lab, False, False, 0)
        self.entry = Gtk.Entry()
        self.pack_start(self.entry, True, True, 0)
        pick = Gtk.Button(label="選択…")
        pick.connect("clicked", self._on_pick)
        self.pack_start(pick, False, False, 0)
        clear = Gtk.Button(label="クリア")
        clear.connect("clicked", lambda *_: self.entry.set_text(""))
        self.pack_start(clear, False, False, 0)
        self.swap_btn = None
        self.eject_btn = None
        if runtime:
            self.swap_btn = Gtk.Button(label="入替…")
            self.pack_start(self.swap_btn, False, False, 0)
            self.eject_btn = Gtk.Button(label="イジェクト")
            self.pack_start(self.eject_btn, False, False, 0)

    def _on_pick(self, _btn):
        win = self.get_toplevel()
        action = (Gtk.FileChooserAction.SELECT_FOLDER if self.folder
                  else Gtk.FileChooserAction.OPEN)
        dialog = Gtk.FileChooserDialog(
            title="フォルダを選択" if self.folder else "イメージを選択",
            parent=win, action=action)
        dialog.add_buttons("_キャンセル", Gtk.ResponseType.CANCEL,
                           "_開く", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        dialog.set_current_folder(start_dir(self.entry.get_text()))
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            path = dialog.get_filename()
            if path:
                remember_dir(path)
                self.entry.set_text(path)
        dialog.destroy()

    @property
    def path(self):
        return os.path.expanduser(self.entry.get_text().strip())

    @path.setter
    def path(self, value):
        self.entry.set_text(value)


class BinaryRow(Gtk.Box):
    """Picker row for the QEMU binary; the choice is persisted in
    the settings file and used for the next start."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL,
                         spacing=6)
        lab = Gtk.Label(label="QEMU")
        lab.set_width_chars(6)
        lab.set_xalign(0)
        self.pack_start(lab, False, False, 0)
        self.entry = Gtk.Entry()
        self.entry.set_text(qemu_bin())
        self.entry.connect("activate", lambda *_: self.commit())
        self.entry.connect("focus-out-event", self._on_focus_out)
        self.pack_start(self.entry, True, True, 0)
        pick = Gtk.Button(label="選択…")
        pick.connect("clicked", self._on_pick)
        self.pack_start(pick, False, False, 0)

    @property
    def path(self):
        return os.path.expanduser(self.entry.get_text().strip())

    def commit(self):
        """Save the path currently shown in the entry, if any."""
        if self.path:
            set_qemu_bin(self.path)

    def _on_focus_out(self, *_args):
        """Commit on focus loss too, so a pasted or typed path
        takes effect without pressing Enter first."""
        self.commit()
        return False

    def _on_pick(self, _btn):
        dialog = Gtk.FileChooserDialog(
            title="QEMUバイナリを選択", parent=self.get_toplevel(),
            action=Gtk.FileChooserAction.OPEN)
        dialog.add_buttons("_キャンセル", Gtk.ResponseType.CANCEL,
                           "_開く", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        dialog.set_current_folder(start_dir(self.path))
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            path = dialog.get_filename()
            if path:
                remember_dir(path)
                self.entry.set_text(path)
                self.commit()
        dialog.destroy()


class BasicRomRow(Gtk.Box):
    """Picker row for the BASIC ROM image; the choice is persisted
    in the settings file and used for the next start.  An empty
    row keeps the fork's bundled stub BASIC bank."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL,
                         spacing=6)
        lab = Gtk.Label(label="BASIC")
        lab.set_width_chars(6)
        lab.set_xalign(0)
        self.pack_start(lab, False, False, 0)
        self.entry = Gtk.Entry()
        self.entry.set_text(saved_basic_rom())
        self.entry.connect("activate", lambda *_: self.commit())
        self.entry.connect("focus-out-event", self._on_focus_out)
        self.pack_start(self.entry, True, True, 0)
        pick = Gtk.Button(label="選択…")
        pick.connect("clicked", self._on_pick)
        self.pack_start(pick, False, False, 0)
        clear = Gtk.Button(label="クリア")
        clear.connect("clicked", self._on_clear)
        self.pack_start(clear, False, False, 0)

    @property
    def path(self):
        return os.path.expanduser(self.entry.get_text().strip())

    def commit(self):
        """Save the path currently shown in the entry."""
        set_basic_rom(self.path)

    def _on_focus_out(self, *_args):
        """Commit on focus loss too, so a pasted or typed path
        takes effect without pressing Enter first."""
        self.commit()
        return False

    def _on_clear(self, _btn):
        self.entry.set_text("")
        self.commit()

    def _on_pick(self, _btn):
        dialog = Gtk.FileChooserDialog(
            title="BASIC ROMイメージを選択",
            parent=self.get_toplevel(),
            action=Gtk.FileChooserAction.OPEN)
        dialog.add_buttons("_キャンセル", Gtk.ResponseType.CANCEL,
                           "_開く", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        dialog.set_current_folder(start_dir(self.path))
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            path = dialog.get_filename()
            if path:
                remember_dir(path)
                self.entry.set_text(path)
                self.commit()
        dialog.destroy()


class LauncherWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="qemu-pc98 ランチャー")
        self.set_default_size(760, -1)
        self.proc = None
        self.viewer_proc = None
        self.current_fd = ["", ""]

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_margin_top(10)
        root.set_margin_bottom(10)
        root.set_margin_start(10)
        root.set_margin_end(10)
        self.add(root)

        notebook = Gtk.Notebook()
        root.pack_start(notebook, True, True, 0)
        main_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        notebook.append_page(main_page, Gtk.Label(label="起動設定"))

        opt = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        opt.pack_start(Gtk.Label(label="マシン:"), False, False, 0)
        self.rb_9821 = Gtk.RadioButton(label="pc9821")
        self.rb_9801 = Gtk.RadioButton(label="pc9801",
                                       group=self.rb_9821)
        self.rb_9821.set_active(True)
        opt.pack_start(self.rb_9821, False, False, 0)
        opt.pack_start(self.rb_9801, False, False, 0)
        self.sound_chk = Gtk.CheckButton(label="86音源")
        self.sound_chk.set_active(True)
        opt.pack_start(self.sound_chk, False, False, 0)
        opt.pack_start(Gtk.Label(label="IRQ:"), False, False, 0)
        self.irq_combo = Gtk.ComboBoxText()
        for irq in OPNA_IRQ_CHOICES:
            self.irq_combo.append_text(str(irq))
        self.irq_combo.set_active(OPNA_IRQ_CHOICES.index(12))
        opt.pack_start(self.irq_combo, False, False, 0)
        self.log_chk = Gtk.CheckButton(label="BIOSログ")
        opt.pack_start(self.log_chk, False, False, 0)
        self.vnc_chk = Gtk.CheckButton(label="VNCモード")
        self.vnc_chk.set_active(saved_vnc_mode())
        self.vnc_chk.connect(
            "toggled",
            lambda btn: set_vnc_mode(btn.get_active()))
        opt.pack_start(self.vnc_chk, False, False, 0)
        self.speed_chk = Gtk.CheckButton(label="速度制限")
        opt.pack_start(self.speed_chk, False, False, 0)
        speed_adj = Gtk.Adjustment(value=7, lower=4, upper=10,
                                   step_increment=1, page_increment=1)
        self.speed_spin = Gtk.SpinButton(adjustment=speed_adj,
                                         numeric=True)
        opt.pack_start(self.speed_spin, False, False, 0)
        opt.pack_start(Gtk.Label(label="（大きいほど遅い）"),
                       False, False, 0)
        main_page.pack_start(opt, False, False, 0)

        dipsw_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        dipsw_page.set_margin_top(8)
        dipsw_page.set_margin_start(8)
        dipsw_page.set_margin_end(8)
        intro = Gtk.Label(
            label=("各ビットをトグルスイッチで設定します。ONはビット0、OFFはビット1です。\n"
                   "PC-9821のセットアップ項目です。項目や割当は機種により異なります。\n"
                   "設定変更は次回起動時から反映されます。\n"
                   "NP21W既定値: SW1=3e / SW2=73 / SW3=7b"))
        intro.set_xalign(0)
        intro.set_line_wrap(True)
        intro.set_max_width_chars(90)
        dipsw_page.pack_start(intro, False, False, 0)
        self.dipsw_controls = [[], [], []]
        self.dipsw_state_labels = [[], [], []]
        bank_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for bank, (value, descriptions) in enumerate(
                zip(saved_dipsw(), DIPSW_DESCRIPTIONS)):
            frame = Gtk.Frame(label=f"SW{bank + 1}")
            switches = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=3)
            switches.set_margin_top(6)
            switches.set_margin_bottom(6)
            switches.set_margin_start(6)
            switches.set_margin_end(6)
            self.dipsw_controls[bank] = []
            self.dipsw_state_labels[bank] = []
            for bit in range(8):
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                              spacing=6)
                state = "ON" if not value & (1 << bit) else "OFF"
                bit_label = Gtk.Label(label=f"SW{bank + 1}-{bit + 1}")
                bit_label.set_xalign(0)
                row.pack_start(bit_label, False, False, 0)
                toggle = Gtk.Switch()
                toggle.set_active(not bool(value & (1 << bit)))
                toggle.connect("notify::active", self._on_dipsw_toggled,
                               bank, bit)
                self.dipsw_controls[bank].append(toggle)
                off_label = Gtk.Label(label="OFF")
                on_label = Gtk.Label(label="ON")
                off_label.set_markup("<b>OFF</b>" if state == "OFF" else "OFF")
                on_label.set_markup("<b>ON</b>" if state == "ON" else "ON")
                self.dipsw_state_labels[bank].append(
                    (off_label, on_label))
                row.pack_start(off_label, False, False, 0)
                row.pack_start(toggle, False, False, 0)
                row.pack_start(on_label, False, False, 0)
                description = Gtk.Label(label=descriptions[bit])
                description.set_xalign(0)
                description.set_line_wrap(True)
                description.set_max_width_chars(18)
                row.pack_start(description, True, True, 0)
                switches.pack_start(row, False, False, 0)
            frame.add(switches)
            bank_box.pack_start(frame, True, True, 0)
        dipsw_page.pack_start(bank_box, False, False, 0)
        dipsw_scroll = Gtk.ScrolledWindow()
        dipsw_scroll.set_policy(Gtk.PolicyType.AUTOMATIC,
                                Gtk.PolicyType.AUTOMATIC)
        dipsw_scroll.add(dipsw_page)
        notebook.append_page(dipsw_scroll, Gtk.Label(label="DIPSW"))

        self.qemu_row = BinaryRow()
        main_page.pack_start(self.qemu_row, False, False, 0)
        self.basic_row = BasicRomRow()
        main_page.pack_start(self.basic_row, False, False, 0)
        self.hdd_row = DriveRow("HDD", runtime=False)
        main_page.pack_start(self.hdd_row, False, False, 0)
        self.hdd2_row = DriveRow("HDD2", runtime=False)
        main_page.pack_start(self.hdd2_row, False, False, 0)
        self.sasi_row = DriveRow("SASI", runtime=False)
        main_page.pack_start(self.sasi_row, False, False, 0)
        self.sasi2_row = DriveRow("SASI2", runtime=False)
        main_page.pack_start(self.sasi2_row, False, False, 0)
        share_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                            spacing=6)
        self.share_row = DriveRow("共有", runtime=False, folder=True)
        share_box.pack_start(self.share_row, True, True, 0)
        self.share_ro_chk = Gtk.CheckButton(label="読取専用")
        share_box.pack_start(self.share_ro_chk, False, False, 0)
        main_page.pack_start(share_box, False, False, 0)
        self.fd_rows = [DriveRow("FDD1", runtime=True),
                        DriveRow("FDD2", runtime=True)]
        for unit, row in enumerate(self.fd_rows):
            row.swap_btn.connect("clicked",
                                 lambda *_a, u=unit: self.swap_fd_dialog(u))
            row.eject_btn.connect("clicked",
                                  lambda *_a, u=unit: self.eject_fd(u))
            main_page.pack_start(row, False, False, 0)

        ctl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.start_btn = Gtk.Button(label="起動")
        self.start_btn.connect("clicked", lambda *_: self.start())
        ctl.pack_start(self.start_btn, False, False, 0)
        self.reset_btn = Gtk.Button(label="リセット")
        self.reset_btn.connect("clicked", lambda *_: self.reset())
        ctl.pack_start(self.reset_btn, False, False, 0)
        self.shot_btn = Gtk.Button(label="スクリーンショット")
        self.shot_btn.connect("clicked", lambda *_: self.screenshot())
        ctl.pack_start(self.shot_btn, False, False, 0)
        self.quit_btn = Gtk.Button(label="QEMU終了")
        self.quit_btn.connect("clicked", lambda *_: self.quit_qemu())
        ctl.pack_start(self.quit_btn, False, False, 0)
        self.create_btn = Gtk.Button(label="HDD作成…")
        self.create_btn.connect("clicked",
                                lambda *_: self.create_hdd_dialog())
        ctl.pack_start(self.create_btn, False, False, 0)
        main_page.pack_start(ctl, False, False, 0)

        self.status = Gtk.Label(label="")
        self.status.set_xalign(0)
        main_page.pack_start(self.status, False, False, 0)

        self.show_all()
        hdd = next((p for p in DEFAULT_HDD_CANDIDATES
                    if os.path.exists(p)), "")
        self.hdd_row.path = hdd
        self._refresh()
        GLib.timeout_add(1000, self._refresh)

    # -- state ------------------------------------------------------
    def _own_running(self):
        return self.proc is not None and self.proc.poll() is None

    def _refresh(self):
        own = self._own_running()
        alive = own or monitor_alive()
        for row in self.fd_rows:
            row.swap_btn.set_sensitive(alive)
            row.eject_btn.set_sensitive(alive)
        self.start_btn.set_sensitive(not alive)
        self.reset_btn.set_sensitive(alive)
        self.shot_btn.set_sensitive(alive)
        self.quit_btn.set_sensitive(alive)
        if own:
            text = "実行中（このランチャーから起動）"
        elif alive:
            text = "実行中（外部で起動されたQEMUに接続）"
        else:
            text = "未起動"
        fd = [os.path.basename(p) if p else "（なし）"
              for p in self.current_fd]
        self.status.set_text(f"{text}　FDD1: {fd[0]}　FDD2: {fd[1]}")
        return True

    # -- actions ----------------------------------------------------
    def start(self):
        if monitor_alive():
            self._refresh()
            return
        self.qemu_row.commit()
        binary = qemu_bin()
        if not _is_executable(binary):
            dialog = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text=f"QEMUバイナリが見つかりません: {binary}")
            dialog.run()
            dialog.destroy()
            return
        self.basic_row.commit()
        rom_error = basic_rom_error(self.basic_row.path)
        if rom_error:
            dialog = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text=rom_error)
            dialog.run()
            dialog.destroy()
            return
        vnc_display = None
        if self.vnc_chk.get_active():
            if not binary_supports_vnc(binary):
                text = ("このQEMUバイナリはVNCが無効なビルドです:\n"
                        f"{binary}")
                if _is_executable(VNC_QEMU_BIN):
                    text += ("\n\nVNC対応ビルドがQEMU行で選択できます:\n"
                             f"{VNC_QEMU_BIN}")
                dialog = Gtk.MessageDialog(
                    transient_for=self, modal=True,
                    message_type=Gtk.MessageType.ERROR,
                    buttons=Gtk.ButtonsType.OK,
                    text=text)
                dialog.run()
                dialog.destroy()
                return
            vnc_display = pick_vnc_display()
        machine = "pc9821" if self.rb_9821.get_active() else "pc9801"
        fd1, fd2 = self.fd_rows[0].path, self.fd_rows[1].path
        shift = (self.speed_spin.get_value_as_int()
                 if self.speed_chk.get_active() else None)
        cmd = build_command(machine=machine, hdd=self.hdd_row.path,
                            hdd2=self.hdd2_row.path,
                            sasi=self.sasi_row.path,
                            sasi2=self.sasi2_row.path,
                            fd1=fd1, fd2=fd2,
                            bioslog=self.log_chk.get_active(),
                            sound=self.sound_chk.get_active(),
                            sound_irq=int(
                                self.irq_combo.get_active_text()),
                            share=self.share_row.path,
                            share_ro=self.share_ro_chk.get_active(),
                            icount_shift=shift,
                            basic_rom=self.basic_row.path,
                            vnc_display=vnc_display,
                            dipsw=self._current_dipsw())
        self.proc = subprocess.Popen(cmd, env=qemu_child_env(),
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        self.current_fd = [fd1, fd2]
        if vnc_display is not None:
            self._open_vnc_viewer(vnc_display)
        self._refresh()

    def _current_dipsw(self):
        return tuple(sum((1 << bit) for bit, toggle in enumerate(bank)
                         if not toggle.get_active())
                     for bank in self.dipsw_controls)

    def _on_dipsw_toggled(self, _toggle, _property, _bank, _bit):
        off_label, on_label = self.dipsw_state_labels[_bank][_bit]
        off_label.set_markup("OFF" if _toggle.get_active() else "<b>OFF</b>")
        on_label.set_markup("<b>ON</b>" if _toggle.get_active() else "ON")
        values = self._current_dipsw()
        set_dipsw(values)

    def _open_vnc_viewer(self, display):
        """Open a VNC viewer on a just-started VNC-mode QEMU.

        Waits for the VNC port to accept a connection first.  The
        viewer is left running, like QEMU itself; when no viewer is
        installed (or QEMU did not come up), a dialog shows the
        address instead.  QEMU keeps running either way.
        """
        port = 5900 + display
        ready = wait_vnc_port(display, self.proc)
        found = vnc_viewer_command(display) if ready else None
        if found is not None:
            argv, env = found
            try:
                self.viewer_proc = subprocess.Popen(
                    argv, env=env, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True)
                return
            except OSError:
                pass
        if ready:
            text = (f"VNCサーバーを起動しました: localhost:{port}"
                    f"（表示 :{display}）\n"
                    "VNCビューアが見つからないため、"
                    "自動では開けませんでした。")
        else:
            text = "QEMUのVNCサーバーが応答しませんでした。"
        dialog = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK,
            text=text)
        dialog.run()
        dialog.destroy()

    def _change(self, unit, path):
        hmp(f'change floppy{unit} "{path}" {fmt_for(path)}')
        self.current_fd[unit] = path
        row = self.fd_rows[unit]
        if row.path != path:
            row.path = path
        self._refresh()

    def swap_fd_dialog(self, unit):
        dialog = Gtk.FileChooserDialog(
            title="入れ替えるイメージを選択", parent=self,
            action=Gtk.FileChooserAction.OPEN)
        dialog.add_buttons("_キャンセル", Gtk.ResponseType.CANCEL,
                           "_開く", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        dialog.set_current_folder(start_dir(self.fd_rows[unit].path))
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            path = dialog.get_filename()
            if path:
                remember_dir(path)
                self._change(unit, path)
        dialog.destroy()

    def eject_fd(self, unit):
        hmp(f"eject floppy{unit}")
        self.current_fd[unit] = ""
        self.fd_rows[unit].path = ""
        self._refresh()

    def create_hdd_dialog(self):
        dialog = Gtk.Dialog(title="固定HDDイメージ作成", parent=self,
                            modal=True)
        dialog.add_buttons("_キャンセル", Gtk.ResponseType.CANCEL,
                           "作成", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.ACCEPT)
        area = dialog.get_content_area()
        area.set_spacing(6)
        area.set_margin_top(10)
        area.set_margin_bottom(10)
        area.set_margin_start(10)
        area.set_margin_end(10)

        dest_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                           spacing=6)
        dest_row.pack_start(Gtk.Label(label="保存先:"), False, False, 0)
        dest_entry = Gtk.Entry()
        dest_entry.set_text(os.path.join(HOME, "newdisk.img"))
        dest_entry.set_hexpand(True)
        dest_row.pack_start(dest_entry, True, True, 0)
        pick = Gtk.Button(label="選択…")
        dest_row.pack_start(pick, False, False, 0)
        area.pack_start(dest_row, False, False, 0)

        def on_pick(_btn):
            chooser = Gtk.FileChooserDialog(
                title="保存先を選択", parent=dialog,
                action=Gtk.FileChooserAction.SAVE)
            chooser.add_buttons("_キャンセル", Gtk.ResponseType.CANCEL,
                                "_保存", Gtk.ResponseType.ACCEPT)
            chooser.set_do_overwrite_confirmation(True)
            chooser.set_filename(dest_entry.get_text())
            if chooser.run() == Gtk.ResponseType.ACCEPT:
                path = chooser.get_filename()
                if path:
                    remember_dir(path)
                    dest_entry.set_text(path)
            chooser.destroy()

        pick.connect("clicked", on_pick)

        size_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                           spacing=6)
        size_row.pack_start(Gtk.Label(label="サイズ:"), False, False, 0)
        adj = Gtk.Adjustment(value=500, lower=1, upper=16384,
                             step_increment=1, page_increment=100)
        spin = Gtk.SpinButton(adjustment=adj, numeric=True)
        size_row.pack_start(spin, False, False, 0)
        size_row.pack_start(Gtk.Label(label="MB（固定サイズで作成）"),
                            False, False, 0)
        area.pack_start(size_row, False, False, 0)

        dialog.show_all()
        accepted = dialog.run() == Gtk.ResponseType.ACCEPT
        path = dest_entry.get_text().strip()
        size_mb = spin.get_value_as_int()
        dialog.destroy()
        if not accepted or not path:
            return
        create_fixed_image(path, size_mb)
        for row in (self.hdd_row, self.hdd2_row):
            if not row.path:
                row.path = path
                break
        self._refresh()

    def reset(self):
        hmp("system_reset")

    def quit_qemu(self):
        if monitor_alive():
            try:
                hmp("quit")
            except OSError:
                pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
            self.proc = None
        self.current_fd = ["", ""]
        self._refresh()

    def screenshot(self):
        os.makedirs(SHOT_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        ppm = os.path.join(SHOT_DIR, f".shot-{stamp}.ppm")
        png = os.path.join(SHOT_DIR, f"shot-{stamp}.png")
        hmp(f"screendump {ppm}")
        ppm_to_png(ppm, png)
        os.unlink(ppm)
        return png


class LauncherApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="jp.local.qemu-pc98-launcher")

    def do_activate(self):
        win = self.get_active_window()
        if win is None:
            win = LauncherWindow(self)
        win.present()


def main():
    app = LauncherApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
