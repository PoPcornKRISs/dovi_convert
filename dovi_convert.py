#!/usr/bin/env python3
"""
dovi_convert - Dolby Vision Profile 7 -> 8.1 Converter

Copyright (C) 2025-2026 cryptochrome

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program. If not, see <https://www.gnu.org/licenses/>.

DESCRIPTION:
  Automates conversion of Dolby Vision Profile 7 MKV files (UHD Blu-ray)
  into Profile 8.1. This ensures compatibility with devices that do not support
  the Enhancement Layer.
"""

from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
import http.server
import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

# =============================================================================
# CONSTANTS
# =============================================================================

VERSION = "8.2.0"
REPO_URL = "https://api.github.com/repos/cryptochrome/dovi_convert/releases/latest"

# ANSI formatting (always enabled)
BOLD = "\033[1m"
RESET = "\033[0m"

# ANSI colors (respect NO_COLOR standard: https://no-color.org/)
if os.environ.get("NO_COLOR"):
    RED = GREEN = YELLOW = MAGENTA = CYAN = BLUE = DEFAULT = ""
else:
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    BLUE = "\033[34m"
    DEFAULT = "\033[39m"

ANSI_ESCAPE_RE = re.compile(r"\033\[[0-9;]*m")

# Cache directory
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "dovi_convert"
UPDATE_FILE = CACHE_DIR / "latest_version"
STATUS_CACHE_FILE = CACHE_DIR / "status_cache.json"

# Config directory (saved media folders etc.)
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dovi_convert"
CONFIG_FILE = CONFIG_DIR / "config.json"

# Where to look for media folders when none are configured.
# Typical places for Proxmox LXC bind mounts, NAS shares, Docker volumes and home dirs.
MEDIA_SEARCH_ROOTS = ["/mnt", "/media", "/data", "/srv", "/storage", "/share", "/home", "/volume1"]

# Folder names never worth descending into while looking for media
# Folders where a download client keeps (and seeds) torrent data. Files there are left
# alone by `auto`: converting them would replace the torrent's data and break seeding.
# A hardlinked file is the same data as its library name, which is converted instead;
# after that the download copy is a separate file the client deletes when seeding ends.
DOWNLOAD_DIR_NAMES = {"downloads", "download", "completed", "complete", "incomplete",
                      "torrents", "torrent", "seeding", "seed"}

SKIP_DIR_NAMES = {
    "@eaDir", "#recycle", "#snapshot", "$RECYCLE.BIN", "System Volume Information",
    "lost+found", "node_modules", "__pycache__", "proc", "sys", "dev",
}

# Max folder depth below a search root when discovering media folders
DISCOVERY_MAX_DEPTH = 8

# Folder depth used by scan/convert --library
LIBRARY_RECURSIVE_DEPTH = 10

# Automatic conversion (auto / schedule)
AUTO_SETTLE_MINUTES = 30          # skip files modified more recently than this
HOOK_SETTLE_MINUTES = 2           # same, for single files announced by a hook
AUTO_LOCK_FILE = CACHE_DIR / "auto.lock"
SCHEDULE_UNIT = "dovi_convert-auto"
WEB_DEFAULT_PORT = 8090

# Extra free space kept on top of the estimate before converting
FREE_SPACE_MARGIN = 512 * 1024 * 1024

# dovi_tool GitHub releases (used when no package manager provides it)
DOVI_TOOL_RELEASE_API = "https://api.github.com/repos/quietvoid/dovi_tool/releases/latest"

# Make tools installed by `setup` visible to this process, also when it starts with a
# minimal PATH (e.g. `pct exec` from the Proxmox host leaves out /usr/local/bin)
_LOCAL_BIN = Path.home() / ".local" / "bin"
for _bin in (Path("/usr/local/bin"), _LOCAL_BIN):
    if (_bin / "dovi_tool").exists() and str(_bin) not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + str(_bin)

# Dependency map: command -> (brew, apt, dnf, pacman)
DEP_MAP = {
    "mkvmerge": ("mkvtoolnix", "mkvtoolnix", "mkvtoolnix", "mkvtoolnix"),
    "mkvextract": ("mkvtoolnix", "mkvtoolnix", "mkvtoolnix", "mkvtoolnix"),
    "dovi_tool": ("dovi_tool", "dovi_tool", "dovi_tool", "dovi_tool"),
    "mediainfo": ("mediainfo", "mediainfo", "mediainfo", "mediainfo"),
    "ffmpeg": ("ffmpeg", "ffmpeg", "ffmpeg", "ffmpeg"),
}

# =============================================================================
# DATA STRUCTURES
# =============================================================================

@dataclass
class VideoInfo:
    """Video track metadata from mkvmerge/mediainfo."""
    track_id: Optional[int] = None
    delay: int = 0
    language: str = "und"
    name: str = ""
    mi_info_string: str = ""
    fps: str = ""
    frame_count: int = 0
    mkvmerge_error: str = ""


@dataclass
class ScanResult:
    """Result of FEL complexity analysis."""
    verdict: str = "UNKNOWN"  # SAFE, COMPLEX, UNKNOWN
    reason: str = "Analysis failed"


@dataclass
class Config:
    """Runtime configuration flags."""
    debug_mode: bool = False
    safe_mode: bool = False
    force_mode: bool = False
    auto_yes: bool = False
    include_simple: bool = False
    delete_backup: bool = False
    candidates_only: bool = False
    hdr10_mode: bool = False
    verbose_mode: bool = False
    create_backup: bool = False
    temp_dir: Optional[Path] = None
    output_dir: Optional[Path] = None
    backup_source: Optional[Path] = None
    refresh_cache: bool = False


@dataclass
class ParsedArgs:
    """Structured result from argument parsing."""
    command: str = ""                 # "convert", "scan", "batch", etc.
    files: List[Path] = field(default_factory=list)
    directories: List[Path] = field(default_factory=list)
    recursive: bool = False           # Was -r/--recursive specified?
    recursive_depth: int = 1          # scan, batch, cleanup
    
    # Global flag (applies to all commands)
    debug: bool = False
    
    # Command-specific flags
    force: bool = False               # convert, batch
    safe: bool = False                # convert, batch, inspect
    yes: bool = False                 # batch, cleanup
    include_simple: bool = False      # batch
    delete_backup: bool = False       # convert, batch
    hdr10: bool = False               # convert
    candidates_only: bool = False     # scan
    verbose: bool = False             # convert (batch mode - show detailed output)
    create_backup: bool = False       # convert (create EL backup before conversion)
    library: bool = False             # scan, convert (use saved media folders)
    refresh: bool = False             # status (ignore cached results)
    json: bool = False                # status (machine-readable output)
    skip_install: bool = False        # setup (only check, don't install)
    schedule_time: Optional[str] = None  # schedule (HH:MM)
    schedule_every: Optional[str] = None # schedule (minutes)
    web_port: Optional[str] = None       # web
    web_host: Optional[str] = None       # web
    web_install: bool = False            # web
    web_uninstall: bool = False          # web
    web_show_link: bool = False          # web
    jellyfin_url: Optional[str] = None   # jellyfin
    jellyfin_key: Optional[str] = None   # jellyfin
    jellyfin_map: Optional[str] = None   # jellyfin (local=remote)
    jellyfin_off: bool = False           # jellyfin

    # Path options
    temp_dir: Optional[Path] = None   # convert, batch, backup, restore
    output_dir: Optional[Path] = None # convert, batch, backup, restore
    backup_source: Optional[Path] = None  # restore (external backup location)

@dataclass
class FlagDef:
    """Definition for a command-line flag."""
    long: str                           # "--temp"
    field: str                          # "temp_dir" (ParsedArgs field)
    commands: frozenset                 # frozenset({"convert", "batch"})
    short: Optional[str] = None         # "-t"
    takes_value: bool = False           # Does it require an argument?
    optional_value: bool = False        # Can the value be omitted? (for -r)
    default_value: Any = None           # Default when optional_value omitted


# =============================================================================
# FLAG REGISTRY - Single source of truth for all command-line flags
# =============================================================================

FLAGS = [
    # Global flag (applies to all commands)
    FlagDef("--debug", "debug",
            frozenset({"convert", "scan", "inspect", "cleanup", "update-check", "backup", "restore",
                       "setup", "status", "auto", "schedule", "jellyfin", "web"})),

    # convert flags
    FlagDef("--force", "force", frozenset({"convert"}), short="-f"),
    FlagDef("--safe", "safe", frozenset({"convert", "inspect"}), short="-s"),
    FlagDef("--delete", "delete_backup", frozenset({"convert", "auto", "schedule"})),
    FlagDef("--temp", "temp_dir", frozenset({"convert", "backup", "restore", "auto", "schedule"}), short="-t",
            takes_value=True),
    FlagDef("--output", "output_dir", frozenset({"convert", "backup", "restore"}), short="-o",
            takes_value=True),
    FlagDef("--backup", "create_backup", frozenset({"convert", "auto", "schedule"}), short="-b"),
    FlagDef("--hdr10", "hdr10", frozenset({"convert"})),
    FlagDef("--yes", "yes", frozenset({"convert", "cleanup", "setup"}), short="-y"),
    FlagDef("--include-simple", "include_simple", frozenset({"convert", "auto", "schedule"})),
    FlagDef("--recursive", "recursive", frozenset({"scan", "convert", "cleanup"}), short="-r",
            takes_value=True, optional_value=True, default_value=5),
    FlagDef("--verbose", "verbose", frozenset({"convert", "status"}), short="-v"),
    FlagDef("--library", "library", frozenset({"scan", "convert", "status"}), short="-L"),

    # scan only
    FlagDef("--candidates", "candidates_only", frozenset({"scan"})),

    # status only
    FlagDef("--refresh", "refresh", frozenset({"status", "scan", "convert"})),
    FlagDef("--json", "json", frozenset({"status"})),

    # jellyfin only
    FlagDef("--url", "jellyfin_url", frozenset({"jellyfin"}), takes_value=True),
    FlagDef("--api-key", "jellyfin_key", frozenset({"jellyfin"}), takes_value=True),
    FlagDef("--path-map", "jellyfin_map", frozenset({"jellyfin"}), takes_value=True),
    FlagDef("--off", "jellyfin_off", frozenset({"jellyfin"})),

    # web only
    FlagDef("--port", "web_port", frozenset({"web"}), takes_value=True),
    FlagDef("--host", "web_host", frozenset({"web"}), takes_value=True),
    FlagDef("--install", "web_install", frozenset({"web"})),
    FlagDef("--uninstall", "web_uninstall", frozenset({"web"})),
    FlagDef("--show-link", "web_show_link", frozenset({"web"})),

    # schedule only
    FlagDef("--time", "schedule_time", frozenset({"schedule"}), takes_value=True),
    FlagDef("--every", "schedule_every", frozenset({"schedule"}), takes_value=True),

    # setup only
    FlagDef("--skip-install", "skip_install", frozenset({"setup"})),

    # restore only
    FlagDef("--source", "backup_source", frozenset({"restore"}), takes_value=True),
]

# Build lookup tables (derived, not manually maintained)
FLAGS_BY_LONG: Dict[str, FlagDef] = {f.long: f for f in FLAGS}
FLAGS_BY_SHORT: Dict[str, FlagDef] = {f.short: f for f in FLAGS if f.short}
FLAGS_BY_FIELD: Dict[str, FlagDef] = {f.field: f for f in FLAGS}


@dataclass
class ConversionMetrics:
    """Metrics for a conversion operation."""
    start_time: float = 0.0
    orig_size: int = 0
    frame_count: int = 0
    fps: str = ""


@dataclass
class BatchStats:
    """Statistics for batch processing."""
    success_list: List[str] = field(default_factory=list)
    fail_list: List[Tuple[Path, str]] = field(default_factory=list)  # (path, error_reason)
    ignored_count: int = 0
    skipped_count: int = 0
    complex_count: int = 0
    success_simple_count: int = 0
    success_forced_count: int = 0
    success_simple_fel_count: int = 0
    converted_size: int = 0
    elapsed: float = 0.0
    queue_count: int = 0
    aborted: bool = False


# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================

def version_gt(v1: str, v2: str) -> bool:
    """Returns True if v1 > v2 (semantic version comparison, suffixes ignored)."""
    def parse(v):
        return v.lstrip("v").split("-", 1)[0]

    try:
        p1 = [int(x) for x in parse(v1).split(".")]
        p2 = [int(x) for x in parse(v2).split(".")]
    except ValueError:
        return False

    return p1 > p2





def is_wsl() -> bool:
    """Check if running in Windows Subsystem for Linux."""
    try:
        if Path("/proc/version").exists():
            with open("/proc/version", "r") as f:
                return "microsoft" in f.read().lower()
    except Exception:
        pass
    return False


def check_wsl_path_limit(filepath: Path) -> bool:
    """
    Check if a file in WSL is on a Windows drive and exceeds the 255 char limit.
    Uses /proc/mounts to robustly identify Windows filesystems (drvfs/9p).
    Fails HARD if system mounts cannot be read.
    """
    try:
        abs_path = str(filepath.resolve())
        best_match = None
        
        with open("/proc/mounts", "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    mount_point = parts[1]
                    fs_type = parts[2]
                    
                    if abs_path.startswith(mount_point):
                        # Keep the most specific mount point
                        if best_match is None or len(mount_point) > len(best_match[0]):
                             best_match = (mount_point, fs_type)
        
        if best_match:
            fs_type = best_match[1]
            if fs_type in ("drvfs", "9p") and len(abs_path) > 255:
                # Confirmed: Windows Drive + Long Path
                return True
                
    except Exception as e:
        # Fail Hard on Broken System
        print(f"\n{RED}Critical Error: Can't read /proc/mounts.{RESET}")
        print(f"{RED}Your WSL environment appears broken or is not supported.{RESET}")
        print(f"Debug: {e}")
        sys.exit(1)
        
    return False


def human_size_gb(size_bytes: int) -> str:
    """Convert bytes to human readable GB string."""
    gb = size_bytes / 1024 / 1024 / 1024
    return f"{gb:.2f} GB"


def get_file_size(filepath: Path) -> int:
    """Get file size in bytes."""
    try:
        return filepath.stat().st_size
    except OSError:
        return 0


def pq_to_nits(code_val: int) -> int:
    """Convert PQ code value (0-4095) to nits using ST.2084 EOTF."""
    if code_val <= 0:
        return 0
    
    # ST.2084 Constants
    m1 = 2610.0 / 16384.0
    m2 = 2523.0 / 32.0
    c1 = 3424.0 / 4096.0
    c2 = 2413.0 / 128.0
    c3 = 2392.0 / 128.0
    
    # Normalize 12-bit code value (0-4095) to 0-1
    V = code_val / 4095.0
    
    if V <= 0:
        return 0
    
    try:
        # Calculate V^(1/m2)
        vp = math.pow(V, 1.0 / m2)
        
        # Calculate max(vp - c1, 0)
        num = max(vp - c1, 0)
        
        # Calculate c2 - c3*vp
        den = c2 - c3 * vp
        if den == 0:
            den = 0.000001
        
        # Calculate R = (num / den)^(1/m1)
        base_val = max(num / den, 0)
        
        nits = 10000.0 * math.pow(base_val, 1.0 / m1)
        return int(round(nits))
    except (ValueError, OverflowError):
        return 0


def find_l1_values(obj, max_vals: list) -> None:
    """Recursively search JSON structure for L1 max_pq values, appending to max_vals."""
    if isinstance(obj, dict):
        for key in ["Level1", "l1", "L1"]:
            if key in obj:
                l1_data = obj[key]
                if isinstance(l1_data, dict):
                    for mkey in ["max_pq", "max", "Max"]:
                        if mkey in l1_data:
                            val = l1_data[mkey]
                            if isinstance(val, (int, float)):
                                max_vals.append(int(val))
        for v in obj.values():
            find_l1_values(v, max_vals)
    elif isinstance(obj, list):
        for item in obj:
            find_l1_values(item, max_vals)


def classify_hdr_string(mi: str) -> str:
    """Map a MediaInfo HDR description to 'p7', 'p8', 'dv_other', 'hdr' or 'sdr'.

    Mirrors the decision matrix in DoviConvertApp.determine_action.
    """
    if "dvhe.07" in mi or "Profile 7" in mi:
        return "p7"
    if "dvhe.08" in mi or "Profile 8" in mi:
        return "p8"
    if "Dolby Vision" in mi or "dvhe." in mi:
        return "dv_other"
    if "2094" in mi or "HLG" in mi or "Hybrid Log Gamma" in mi or "2086" in mi or "HDR10" in mi:
        return "hdr"
    return "sdr"


def progress_bar(fraction: float, width: int = 40) -> str:
    """Render a text progress bar, e.g. '██████░░░░'."""
    fraction = max(0.0, min(1.0, fraction))
    filled = int(round(fraction * width))
    return "█" * filled + "░" * (width - filled)


def truncate_middle(filename: str, max_width: int) -> str:
    """Truncate filename in the middle, preserving start and end."""
    if len(filename) <= max_width:
        return filename
    available = max_width - 3  # for "..."
    start_len = available // 2
    end_len = available - start_len
    return filename[:start_len] + "..." + filename[-end_len:]


# =============================================================================
# SPINNER CLASS
# =============================================================================

class Spinner:
    """Animated spinner with elapsed time display."""
    
    def __init__(self, label: str):
        self.label = label
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.start_time = 0.0
        
        # Check for UTF-8 support
        lang = os.environ.get("LANG", "") + os.environ.get("LC_ALL", "")
        self.use_braille = "UTF-8" in lang.upper()
        
        if self.use_braille:
            self.spinstr = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        else:
            self.spinstr = "|/-\\"
    
    def _spin(self) -> None:
        idx = 0
        while self.running:
            elapsed = int(time.time() - self.start_time)
            minutes = elapsed // 60
            seconds = elapsed % 60
            char = self.spinstr[idx % len(self.spinstr)]
            
            # Clear line and print
            sys.stdout.write(f"\r\033[K{self.label} {char} ({minutes}m {seconds:02d}s)")
            sys.stdout.flush()
            
            idx += 1
            time.sleep(0.1)
    
    def start(self) -> None:
        """Start the spinner."""
        self.running = True
        self.start_time = time.time()
        # No animation when output goes to a log or the systemd journal
        if not sys.stdout.isatty():
            sys.stdout.write(f"{self.label}\n")
            sys.stdout.flush()
            return
        # Hide cursor
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        self.thread = threading.Thread(target=self._spin, daemon=True)
        self.thread.start()
    
    def stop(self) -> None:
        """Stop the spinner."""
        self.running = False
        if self.thread:
            self.thread.join(timeout=0.5)
        if not sys.stdout.isatty():
            return
        # Show cursor
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


class CompactBatchSpinner:
    """Specialized spinner for compact batch mode table rows."""

    def __init__(self, prefix: str, filename: str, fmt_str: str, filename_width: int):
        self.prefix = prefix
        self.filename = filename
        self.fmt_str = fmt_str
        self.filename_width = filename_width
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.start_time = 0.0

        # Capture stdout at init time (before suppress_output() redirects it)
        self._stdout = sys.stdout

        # Check for UTF-8 support
        lang = os.environ.get("LANG", "") + os.environ.get("LC_ALL", "")
        self.use_braille = "UTF-8" in lang.upper()

        if self.use_braille:
            self.spinstr = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"
        else:
            self.spinstr = "|/-\\"

    def _spin(self) -> None:
        idx = 0
        while self.running:
            elapsed = int(time.time() - self.start_time)
            minutes = elapsed // 60
            seconds = elapsed % 60
            char = self.spinstr[idx % len(self.spinstr)]

            # Format: [prefix] filename   format   spinner (elapsed)
            progress = f"{char} ({minutes}m {seconds:02d}s)"
            line = f"{self.prefix} {self.filename:<{self.filename_width}}{self.fmt_str:<17}{progress}"
            self._stdout.write(f"\r\033[K{line}")
            self._stdout.flush()

            idx += 1
            time.sleep(0.1)

    def start(self) -> None:
        """Start the spinner."""
        self.running = True
        self.start_time = time.time()
        if not self._stdout.isatty():
            return  # log/journal: only the final row is written
        # Hide cursor
        self._stdout.write("\033[?25l")
        self._stdout.flush()
        self.thread = threading.Thread(target=self._spin, daemon=True)
        self.thread.start()

    def stop(self, success: bool) -> None:
        """Stop spinner and print final status."""
        self.running = False
        if self.thread:
            self.thread.join(timeout=0.5)
        if self._stdout.isatty():
            # Show cursor
            self._stdout.write("\033[?25h")
            self._stdout.flush()

        # Print final status
        if success:
            status = f"{GREEN}done{RESET}"
        else:
            status = f"{RED}failed{RESET}"

        line = f"{self.prefix} {self.filename:<{self.filename_width}}{self.fmt_str:<17}{status}"
        self._stdout.write(f"\r\033[K{line}\n")
        self._stdout.flush()


@contextmanager
def suppress_output():
    """Temporarily suppress stdout for compact batch mode."""
    old_stdout = sys.stdout
    sys.stdout = open(os.devnull, 'w')
    try:
        yield
    finally:
        sys.stdout.close()
        sys.stdout = old_stdout


# =============================================================================
# DEPENDENCY MANAGER
# =============================================================================

class DependencyManager:
    """Handles dependency checking and auto-installation."""
    
    PM_INDEX = {"brew": 0, "apt": 1, "dnf": 2, "pacman": 3}

    # Commands each command actually needs (others are only checked by `setup`)
    STATUS_DEPS = ["mediainfo"]
    
    @staticmethod
    def get_pkg_name(cmd: str, pm: str) -> str:
        """Get package name for command and package manager."""
        if cmd in DEP_MAP:
            idx = DependencyManager.PM_INDEX.get(pm, 0)
            return DEP_MAP[cmd][idx]
        return cmd
    
    @staticmethod
    def privilege_prefix() -> Optional[List[str]]:
        """Command prefix for system-wide installs.

        Returns [] when running as root (typical in a Proxmox LXC, where sudo is
        often not installed), ["sudo"] when sudo is available, None otherwise.
        """
        if sys.platform == "darwin":
            return []
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return []
        if shutil.which("sudo"):
            return ["sudo"]
        return None

    @staticmethod
    def check_pkg_available(pkg: str, pm: str) -> bool:
        """Check if package is available in repos."""
        try:
            if pm == "brew":
                result = subprocess.run(["brew", "info", pkg], capture_output=True)
            elif pm == "apt":
                result = subprocess.run(["apt-cache", "show", pkg], capture_output=True)
                # apt-cache show exits 0 for purely virtual packages, require real output
                return result.returncode == 0 and b"Package:" in result.stdout
            elif pm == "dnf":
                result = subprocess.run(["dnf", "info", pkg], capture_output=True)
            elif pm == "pacman":
                result = subprocess.run(["pacman", "-Si", pkg], capture_output=True)
            else:
                return False
            return result.returncode == 0
        except Exception:
            return False
    
    @staticmethod
    def detect_package_manager() -> Tuple[str, str, bool, bool]:
        """Detect package manager. Returns (pm, install_cmd, needs_sudo, is_arch)."""
        if sys.platform == "darwin":
            if shutil.which("brew"):
                return ("brew", "brew install", False, False)
            return ("", "", False, False)
        
        has_brew = shutil.which("brew") is not None
        prefix = DependencyManager.privilege_prefix()
        sudo = "sudo " if prefix else ""
        needs_sudo = bool(prefix)
        
        if shutil.which("apt-get"):
            return ("apt", f"{sudo}env DEBIAN_FRONTEND=noninteractive apt-get install -y", needs_sudo, False)
        if shutil.which("dnf"):
            return ("dnf", f"{sudo}dnf install -y", needs_sudo, False)
        if shutil.which("pacman"):
            return ("pacman", f"{sudo}pacman -S --noconfirm", needs_sudo, True)
        if has_brew:
            return ("brew", "brew install", False, False)
        
        return ("", "", False, False)
    
    @staticmethod
    def find_missing(cmds: Optional[List[str]] = None) -> List[str]:
        """Find missing dependencies (all of DEP_MAP, or only the given commands)."""
        missing = []
        for cmd in (cmds if cmds is not None else DEP_MAP.keys()):
            if not shutil.which(cmd):
                if cmd not in missing:
                    missing.append(cmd)
        return missing

    @staticmethod
    def get_tool_version(cmd: str) -> str:
        """Best-effort version string of an installed tool ('' if unknown)."""
        path = shutil.which(cmd)
        if not path:
            return ""
        flag = {"mediainfo": "--Version", "ffmpeg": "-version"}.get(cmd, "--version")
        try:
            result = subprocess.run([path, flag], capture_output=True, text=True, timeout=10)
        except Exception:
            return ""
        text = (result.stdout or "") + "\n" + (result.stderr or "")
        match = re.search(r"v?(\d+\.\d+(?:\.\d+)?)", text)
        return match.group(1) if match else ""

    @staticmethod
    def _apt_update(prefix: List[str]) -> None:
        """Refresh apt package lists (fresh LXC templates ship with empty lists)."""
        print("Refreshing package lists (apt-get update)... ", end="", flush=True)
        try:
            result = subprocess.run(
                prefix + ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update"],
                capture_output=True, timeout=600
            )
            print(f"{GREEN}Done.{RESET}" if result.returncode == 0 else f"{MAGENTA}Failed (continuing).{RESET}")
        except Exception:
            print(f"{MAGENTA}Failed (continuing).{RESET}")

    @staticmethod
    def install_dovi_tool_from_github() -> bool:
        """Download the latest static dovi_tool binary from GitHub releases.

        Installs to /usr/local/bin when running as root, else ~/.local/bin.
        Returns True on success.
        """
        if not sys.platform.startswith("linux"):
            return False
        arch = {
            "x86_64": "x86_64", "amd64": "x86_64",
            "aarch64": "aarch64", "arm64": "aarch64",
        }.get(platform.machine().lower())
        if not arch:
            print(f"{MAGENTA}Unsupported CPU architecture: {platform.machine()}{RESET} ", end="")
            return False

        headers = {"User-Agent": f"dovi_convert/{VERSION}", "Accept": "application/vnd.github+json"}
        try:
            req = urllib.request.Request(DOVI_TOOL_RELEASE_API, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                release = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"{RED}GitHub lookup failed ({e}).{RESET} ", end="")
            return False

        asset_url = None
        for asset in release.get("assets", []):
            name = asset.get("name", "")
            if name.endswith(".tar.gz") and f"{arch}-unknown-linux-musl" in name:
                asset_url = asset.get("browser_download_url")
                break
        if not asset_url:
            print(f"{RED}No Linux {arch} build in latest release.{RESET} ", end="")
            return False

        if hasattr(os, "geteuid") and os.geteuid() == 0:
            dest_dir = Path("/usr/local/bin")
        else:
            dest_dir = Path.home() / ".local" / "bin"
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory() as tmp:
                archive = Path(tmp) / "dovi_tool.tar.gz"
                req = urllib.request.Request(asset_url, headers={"User-Agent": headers["User-Agent"]})
                with urllib.request.urlopen(req, timeout=120) as resp, open(archive, "wb") as fh:
                    shutil.copyfileobj(resp, fh)
                with tarfile.open(archive, "r:gz") as tar:
                    member = next(
                        (m for m in tar.getmembers() if m.isfile() and Path(m.name).name == "dovi_tool"),
                        None
                    )
                    if member is None:
                        print(f"{RED}Archive has no dovi_tool binary.{RESET} ", end="")
                        return False
                    src = tar.extractfile(member)
                    if src is None:
                        return False
                    target = dest_dir / "dovi_tool"
                    tmp_target = dest_dir / ".dovi_tool.download"
                    with open(tmp_target, "wb") as out:
                        shutil.copyfileobj(src, out)
                    tmp_target.chmod(0o755)
                    tmp_target.replace(target)
        except Exception as e:
            print(f"{RED}Download failed ({e}).{RESET} ", end="")
            return False

        if str(dest_dir) not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + str(dest_dir)
            print(f"(installed to {dest_dir}; add it to your PATH) ", end="")
        return True
    
    @staticmethod
    def install_dependencies(missing: List[str], exit_on_failure: bool = True) -> bool:
        """Install missing dependencies. Returns True when everything got installed."""
        pm, pm_install, needs_sudo, is_arch = DependencyManager.detect_package_manager()
        prefix = DependencyManager.privilege_prefix()
        
        if not pm and missing != ["dovi_tool"]:
            print(f"{RED}Unsupported system.{RESET} Please install dependencies manually:")
            for dep in missing:
                print(f"  - {dep}")
            if exit_on_failure:
                sys.exit(1)
            return False

        if pm and pm != "brew" and prefix is None:
            print(f"{RED}Installing packages needs root.{RESET}")
            print("Run dovi_convert as root (default in a Proxmox LXC) or install sudo.")
            if exit_on_failure:
                sys.exit(1)
            return False
        
        if needs_sudo:
            print()
            print(f"{MAGENTA}Note: Installation requires administrator privileges.{RESET}")
            print("You may be prompted for your password.")
            print()

        # Fresh LXC/Debian templates have no package lists yet
        if pm == "apt" and any(cmd != "dovi_tool" for cmd in missing):
            DependencyManager._apt_update(prefix or [])
        
        installed = []
        failed = []
        manual = []
        already_installed = set()
        
        total = len(missing)
        for idx, cmd in enumerate(missing, 1):
            pkg = DependencyManager.get_pkg_name(cmd, pm) if pm else cmd
            install_cmd = pm_install
            
            if pkg in already_installed:
                # e.g. mkvextract arrives with the mkvtoolnix package
                if shutil.which(cmd):
                    installed.append(cmd)
                    continue
            
            print(f"[{idx}/{total}] Installing {cmd} ({pkg})... ", end="", flush=True)
            
            if not pm or not DependencyManager.check_pkg_available(pkg, pm):
                if cmd == "dovi_tool":
                    # 1) Homebrew, if present  2) static binary from GitHub releases
                    brew_pkg = DependencyManager.get_pkg_name(cmd, "brew")
                    if pm != "brew" and shutil.which("brew") and DependencyManager.check_pkg_available(brew_pkg, "brew"):
                        print("(via Homebrew) ", end="", flush=True)
                        install_cmd = "brew install"
                        pkg = brew_pkg
                    else:
                        print("(from GitHub releases) ", end="", flush=True)
                        if DependencyManager.install_dovi_tool_from_github() and shutil.which("dovi_tool"):
                            print(f"{GREEN}Done.{RESET}")
                            installed.append(cmd)
                        else:
                            print(f"{RED}Failed.{RESET}")
                            manual.append(cmd)
                        continue
                else:
                    print(f"{MAGENTA}Not in repos.{RESET}")
                    manual.append(cmd)
                    continue
            
            try:
                result = subprocess.run(
                    install_cmd.split() + [pkg],
                    capture_output=True,
                    timeout=900
                )
                if result.returncode == 0:
                    print(f"{GREEN}Done.{RESET}")
                    installed.append(cmd)
                    already_installed.add(pkg)
                else:
                    print(f"{RED}Failed.{RESET}")
                    failed.append(cmd)
            except Exception:
                print(f"{RED}Failed.{RESET}")
                failed.append(cmd)
        
        # Summary
        print()
        print("---------------------------------------------------")
        print(f"{BOLD}INSTALLATION SUMMARY{RESET}")
        print("---------------------------------------------------")
        
        if installed:
            print(f"Installed:    {GREEN}{' '.join(installed)}{RESET}")
        if failed:
            print(f"Failed:       {RED}{' '.join(failed)}{RESET}")
        if manual:
            print(f"Manual Setup: {MAGENTA}{' '.join(manual)}{RESET}")
        
        if manual or failed:
            print()
            needs_manual = manual + failed
            for dep in needs_manual:
                if dep == "dovi_tool":
                    print("dovi_tool must be installed manually:")
                    if is_arch:
                        print("  AUR:    https://aur.archlinux.org/packages/dovi_tool-bin")
                    print("  GitHub: https://github.com/quietvoid/dovi_tool/releases")
                    print("          (download the *-unknown-linux-musl.tar.gz build and put")
                    print("           the dovi_tool binary in /usr/local/bin)")
                else:
                    print(f"{dep} must be installed manually using your package manager.")
            
            print()
            print("Please install, then run dovi_convert again.")
            print("---------------------------------------------------")
            if exit_on_failure:
                sys.exit(1)
            return False
        
        print("---------------------------------------------------")
        print(f"{GREEN}All dependencies installed successfully!{RESET}")
        print()
        return True


# =============================================================================
# SYSTEM INFO
# =============================================================================

class SystemInfo:
    """Describes the machine dovi_convert runs on (used by `setup`)."""

    @staticmethod
    def os_name() -> str:
        try:
            for line in Path("/etc/os-release").read_text().splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
        except Exception:
            pass
        return f"{platform.system()} {platform.release()}"

    @staticmethod
    def container_type() -> str:
        """Return 'lxc', 'docker', other container name, or '' when not containerised."""
        try:
            result = subprocess.run(["systemd-detect-virt", "-c"], capture_output=True, text=True, timeout=5)
            value = result.stdout.strip()
            if value and value != "none":
                return value
        except Exception:
            pass
        try:
            value = Path("/run/systemd/container").read_text().strip()
            if value:
                return value
        except Exception:
            pass
        try:
            env = Path("/proc/1/environ").read_bytes().split(b"\0")
            for item in env:
                if item.startswith(b"container="):
                    return item.split(b"=", 1)[1].decode(errors="replace")
        except Exception:
            pass
        if Path("/.dockerenv").exists():
            return "docker"
        return ""


# =============================================================================
# MEDIA LIBRARY (saved folders, discovery, status cache)
# =============================================================================

class MediaLibrary:
    """Finds media folders on the system and remembers them in the config file."""

    MEDIA_SUFFIXES = (".mkv",)

    # ---- config -----------------------------------------------------------

    @staticmethod
    def load_config() -> Dict[str, Any]:
        try:
            data = json.loads(CONFIG_FILE.read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def save_config(data: Dict[str, Any]) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(CONFIG_FILE)

    @staticmethod
    def saved_dirs() -> List[Path]:
        """Saved media folders. DOVI_CONVERT_MEDIA_DIRS (':'-separated) overrides the config."""
        env = os.environ.get("DOVI_CONVERT_MEDIA_DIRS", "").strip()
        if env:
            return [Path(p) for p in env.split(os.pathsep) if p.strip()]
        dirs = MediaLibrary.load_config().get("media_dirs", [])
        return [Path(d) for d in dirs if isinstance(d, str)]

    @staticmethod
    def save_dirs(dirs: List[Path]) -> None:
        data = MediaLibrary.load_config()
        data["media_dirs"] = [str(Path(d).resolve()) for d in dirs]
        MediaLibrary.save_config(data)

    # ---- permissions ------------------------------------------------------

    @staticmethod
    def write_problem(folder: Path) -> Optional[str]:
        """Return why dovi_convert can't write in this folder (or in a folder holding
        one of its MKV files), or None when writing works.

        Conversion renames the original and writes the new file next to it, so the
        media folders must be writable. In an unprivileged LXC with a NAS share mounted
        from the Proxmox host this is often not the case.
        """
        targets = [folder]
        first = next(MediaLibrary.iter_media_files(folder), None)
        if first is not None and first.parent != folder:
            targets.append(first.parent)
        for target in targets:
            probe = target / f".dovi_convert_write_test.{os.getpid()}"
            try:
                probe.touch()
                probe.unlink()
            except Exception as e:
                try:
                    st = target.stat()
                    owner = f"owner uid {st.st_uid}, gid {st.st_gid}"
                except OSError:
                    owner = "owner unknown"
                return f"{target}: {e.__class__.__name__} ({owner})"
        return None

    @staticmethod
    def print_write_help(container: str) -> None:
        uid = os.geteuid() if hasattr(os, "geteuid") else 0
        print("  dovi_convert needs write access: it renames the original and writes the new file")
        print("  next to it. Fixes:")
        if container == "lxc":
            print("  - Unprivileged LXC: root in the container is uid 100000 on the Proxmox host. Files on")
            print("    the NAS owned by another user show up as 'nobody' (uid 65534) and are read-only.")
            print("    a) NFS: map all users to one account on the NAS (e.g. 'all_squash' to a user with")
            print("       write access), or give uid/gid 100000 write access to the share.")
            print("    b) SMB/CIFS mounted on the host: add uid=100000,gid=100000 (or a mapped user)")
            print("       to the mount options in /etc/fstab on the host, then remount.")
            print("    c) Or map your NAS user into the container with lxc.idmap in /etc/pve/lxc/<CTID>.conf.")
        else:
            print(f"  - Give user uid {uid} write access to the media folders, or run as a user who has it.")
        print("  - Check with:  touch <media folder>/test && rm <media folder>/test")

    # ---- walking ----------------------------------------------------------

    @staticmethod
    def is_media_file(name: str) -> bool:
        return name.lower().endswith(MediaLibrary.MEDIA_SUFFIXES) and not name.startswith("._")

    @staticmethod
    def _prune(dirnames: List[str]) -> None:
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and d not in SKIP_DIR_NAMES
        ]

    @staticmethod
    def in_download_dir(path: Path) -> bool:
        return any(part.lower() in DOWNLOAD_DIR_NAMES for part in path.parent.parts)

    @staticmethod
    def dedupe_hardlinks(files: List[Path]) -> Tuple[List[Path], List[Path]]:
        """Keep one name per file on disk, and leave out files in download folders
        (torrent data being seeded). Returns (kept, left_out)."""
        kept: List[Path] = []
        left_out: List[Path] = []
        seen: Dict[Tuple[int, int], Path] = {}
        linked: List[Tuple[Path, os.stat_result]] = []
        for f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            if MediaLibrary.in_download_dir(f):
                left_out.append(f)
            elif st.st_nlink > 1:
                linked.append((f, st))
            else:
                kept.append(f)
        for f, st in linked:
            key = (st.st_dev, st.st_ino)
            if key in seen:
                left_out.append(f)
            else:
                seen[key] = f
                kept.append(f)
        return kept, left_out

    @staticmethod
    def iter_media_files(root: Path, max_depth: Optional[int] = None) -> Iterator[Path]:
        """Yield MKV files below root (hidden and system folders skipped)."""
        root_str = str(root)
        base_depth = root_str.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root_str, onerror=lambda e: None):
            MediaLibrary._prune(dirnames)
            if max_depth is not None and dirpath.count(os.sep) - base_depth >= max_depth:
                dirnames[:] = []
            for name in filenames:
                if MediaLibrary.is_media_file(name):
                    yield Path(dirpath) / name

    @staticmethod
    def default_roots() -> List[Path]:
        """Existing, de-duplicated search roots."""
        roots: List[Path] = []
        seen = set()
        for r in MEDIA_SEARCH_ROOTS:
            p = Path(r)
            try:
                if not p.is_dir():
                    continue
                resolved = p.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            roots.append(p)
        return roots

    @staticmethod
    def discover(roots: List[Path], show_progress: bool = True) -> List[Tuple[Path, int, int]]:
        """Find folders that hold MKV files.

        Files are grouped per top-level folder below each search root, and each group is
        reported as the deepest folder that still contains all of its files. So
        /mnt/media/Movies/... and /mnt/media/TV/... become one library: /mnt/media.
        Returns [(folder, file_count, total_bytes)] sorted by path.
        """
        groups: Dict[Path, Dict[str, Any]] = {}
        dirs_seen = 0
        tty = show_progress and sys.stdout.isatty()

        for root in roots:
            root_str = str(root)
            base_depth = root_str.rstrip(os.sep).count(os.sep)
            for dirpath, dirnames, filenames in os.walk(root_str, onerror=lambda e: None):
                MediaLibrary._prune(dirnames)
                if dirpath.count(os.sep) - base_depth >= DISCOVERY_MAX_DEPTH:
                    dirnames[:] = []
                dirs_seen += 1
                if tty and dirs_seen % 250 == 0:
                    print(f"\r\033[K  {dirs_seen} folders checked...", end="", flush=True)

                media = [n for n in filenames if MediaLibrary.is_media_file(n)]
                if not media:
                    continue
                rel_parts = Path(dirpath).relative_to(root).parts
                key = root / rel_parts[0] if rel_parts else root
                group = groups.setdefault(key, {"dirs": [], "count": 0, "size": 0})
                group["dirs"].append(dirpath)
                group["count"] += len(media)
                for n in media:
                    try:
                        group["size"] += os.stat(os.path.join(dirpath, n)).st_size
                    except OSError:
                        pass

        if tty:
            print("\r\033[K", end="", flush=True)

        result = []
        for group in groups.values():
            folder = Path(os.path.commonpath(group["dirs"]))
            result.append((folder, group["count"], group["size"]))
        return sorted(result, key=lambda r: str(r[0]))


# =============================================================================
# STATUS CACHE
# =============================================================================

class StatusCache:
    """Remembers the DV classification of each file (keyed by path, size and mtime)."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.entries: Dict[str, Dict[str, Any]] = {}
        self.dirty = False
        if enabled:
            try:
                data = json.loads(STATUS_CACHE_FILE.read_text())
                if isinstance(data, dict) and data.get("version") == 1:
                    self.entries = data.get("files", {})
            except Exception:
                pass

    def get(self, path: Path, st: os.stat_result) -> Optional[str]:
        entry = self.entries.get(str(path))
        if entry and entry.get("size") == st.st_size and entry.get("mtime") == int(st.st_mtime):
            return entry.get("category")
        return None

    def put(self, path: Path, st: os.stat_result, category: str) -> None:
        self.entries[str(path)] = {"size": st.st_size, "mtime": int(st.st_mtime), "category": category}
        self.dirty = True

    def save(self, keep_paths: Optional[set] = None) -> None:
        """Write the cache. Entries for files that vanished below the scanned folders are dropped."""
        if not self.dirty:
            return
        try:
            if keep_paths is not None:
                self.entries = {
                    p: e for p, e in self.entries.items()
                    if p in keep_paths or Path(p).exists()
                }
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATUS_CACHE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "files": self.entries}))
            tmp.replace(STATUS_CACHE_FILE)
            self.dirty = False
        except Exception:
            pass

class ScanCache:
    """Remembers FEL analysis verdicts (keyed by path, size and mtime), so re-scans are instant."""

    FILE = CACHE_DIR / "scan_cache.json"

    def __init__(self, enabled: bool = True):
        self.entries: Dict[str, Dict[str, Any]] = {}
        if enabled:
            try:
                data = json.loads(self.FILE.read_text())
                if isinstance(data, dict) and data.get("version") == 1:
                    self.entries = data.get("files", {})
            except Exception:
                pass

    def get(self, path: Path, st: os.stat_result) -> Optional[Dict[str, Any]]:
        entry = self.entries.get(str(path))
        if entry and entry.get("size") == st.st_size and entry.get("mtime") == int(st.st_mtime):
            return entry
        return None

    def put(self, path: Path, st: os.stat_result, verdict: str, reason: str) -> None:
        self.entries[str(path)] = {"size": st.st_size, "mtime": int(st.st_mtime),
                                   "verdict": verdict, "reason": reason}

    def save(self) -> None:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = self.FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "files": self.entries}))
            tmp.replace(self.FILE)
        except Exception:
            pass


class Activity:
    """Progress of the running conversion and a log of finished ones (read by the web UI)."""

    PROGRESS_FILE = CACHE_DIR / "progress.json"
    LOG_FILE = CACHE_DIR / "activity.jsonl"
    MAX_LINES = 500

    @staticmethod
    def set_progress(data: Optional[Dict[str, Any]]) -> None:
        try:
            if data is None:
                Activity.PROGRESS_FILE.unlink(missing_ok=True)
                return
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = Activity.PROGRESS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(Activity.PROGRESS_FILE)
        except Exception:
            pass

    @staticmethod
    def get_progress() -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(Activity.PROGRESS_FILE.read_text())
            pid = data.get("pid")
            if pid:
                os.kill(pid, 0)  # stale file from a process that died?
            return data
        except Exception:
            return None

    @staticmethod
    def log(event: str, path: Path, reason: str = "") -> None:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            entry = {"time": int(time.time()), "event": event, "file": str(path), "name": path.name}
            if reason:
                entry["reason"] = reason
            with open(Activity.LOG_FILE, "a") as fh:
                fh.write(json.dumps(entry) + "\n")
            # Keep the log short
            if Activity.LOG_FILE.stat().st_size > 200_000:
                lines = Activity.LOG_FILE.read_text().splitlines()[-Activity.MAX_LINES:]
                Activity.LOG_FILE.write_text("\n".join(lines) + "\n")
        except Exception:
            pass

    @staticmethod
    def recent(limit: int = 20) -> List[Dict[str, Any]]:
        try:
            lines = Activity.LOG_FILE.read_text().splitlines()
        except Exception:
            return []
        out = []
        for line in reversed(lines):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
            if len(out) >= limit:
                break
        return out


class StatusHistory:
    """Last status result per set of folders (for the 'since last check' line)."""

    FILE = CACHE_DIR / "status_history.json"

    @staticmethod
    def load() -> Dict[str, Dict[str, int]]:
        try:
            data = json.loads(StatusHistory.FILE.read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def save(data: Dict[str, Dict[str, int]]) -> None:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            StatusHistory.FILE.write_text(json.dumps(data, indent=2))
        except Exception:
            pass


# =============================================================================
# JELLYFIN
# =============================================================================

class Jellyfin:
    """Tells a Jellyfin server about converted files, so they show up and play right away.

    Settings come from the config file (`dovi_convert jellyfin --url ... --api-key ...`)
    or the JELLYFIN_URL / JELLYFIN_API_KEY environment variables.
    Optional path mapping for when Jellyfin sees the media at another path than this
    machine does (e.g. /mnt/media here, /media in the Jellyfin container):
    `--path-map /mnt/media=/media`.
    """

    @staticmethod
    def settings() -> Dict[str, Any]:
        cfg = MediaLibrary.load_config().get("jellyfin", {}) or {}
        url = os.environ.get("JELLYFIN_URL") or cfg.get("url", "")
        key = os.environ.get("JELLYFIN_API_KEY") or cfg.get("api_key", "")
        return {"url": url.rstrip("/"), "api_key": key, "path_map": cfg.get("path_map", {})}

    @staticmethod
    def configured() -> bool:
        s = Jellyfin.settings()
        return bool(s["url"] and s["api_key"])

    @staticmethod
    def _request(method: str, path: str, body: Optional[Dict[str, Any]] = None,
                 url: Optional[str] = None, api_key: Optional[str] = None) -> Tuple[int, Any]:
        s = Jellyfin.settings()
        base = (url or s["url"]).rstrip("/")
        key = api_key or s["api_key"]
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method, headers={
            "Authorization": f'MediaBrowser Client="dovi_convert", Device="dovi_convert", '
                             f'DeviceId="dovi_convert", Version="{VERSION}", Token="{key}"',
            "Content-Type": "application/json",
            "User-Agent": f"dovi_convert/{VERSION}",
        })
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw) if raw else None
            except ValueError:
                return resp.status, None

    @staticmethod
    def test(url: Optional[str] = None, api_key: Optional[str] = None) -> Tuple[bool, str]:
        """Check that the server answers and the key works. Returns (ok, message)."""
        try:
            _, info = Jellyfin._request("GET", "/System/Info", url=url, api_key=api_key)
            name = (info or {}).get("ServerName", "Jellyfin")
            version = (info or {}).get("Version", "?")
            return True, f"{name} (Jellyfin {version})"
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return False, "the API key was refused"
            return False, f"HTTP {e.code}"
        except Exception as e:
            return False, f"no answer ({e.__class__.__name__}: {e})"

    @staticmethod
    def item_path(item_id: str) -> Optional[str]:
        """Local path of a Jellyfin item (path map applied in reverse), or None."""
        if not Jellyfin.configured() or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", item_id):
            return None
        try:
            _, data = Jellyfin._request("GET", f"/Items?ids={item_id}&fields=Path&recursive=true")
        except Exception:
            return None
        items = (data or {}).get("Items") or []
        path = items[0].get("Path") if items else None
        if not path:
            return None
        for local, remote in sorted(Jellyfin.settings()["path_map"].items(), key=lambda kv: -len(kv[1])):
            remote = remote.rstrip("/")
            if path == remote or path.startswith(remote + "/"):
                return local.rstrip("/") + path[len(remote):]
        return path

    @staticmethod
    def find_local() -> Optional[str]:
        """Return the address of a Jellyfin server running on this machine, if any."""
        for url in ("http://127.0.0.1:8096",):
            try:
                req = urllib.request.Request(url + "/System/Info/Public",
                                             headers={"User-Agent": f"dovi_convert/{VERSION}"})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=3) as resp:
                    info = json.loads(resp.read() or b"{}")
                if "Version" in info or "ServerName" in info:
                    return url
            except Exception:
                continue
        return None

    @staticmethod
    def map_path(path: Path) -> str:
        p = str(path)
        for local, remote in sorted(Jellyfin.settings()["path_map"].items(), key=lambda kv: -len(kv[0])):
            local = local.rstrip("/")
            if p == local or p.startswith(local + "/"):
                return remote.rstrip("/") + p[len(local):]
        return p

    @staticmethod
    def notify(paths: List[Path]) -> None:
        """Ask Jellyfin to re-read the converted files (falls back to a full library scan)."""
        if not paths or not Jellyfin.configured():
            return
        print(f"Telling Jellyfin about {len(paths)} converted file(s)... ", end="", flush=True)
        updates = [{"Path": Jellyfin.map_path(p), "UpdateType": "Modified"} for p in paths]
        try:
            Jellyfin._request("POST", "/Library/Media/Updated", {"Updates": updates})
            print(f"{GREEN}Done.{RESET}")
            return
        except Exception:
            pass
        try:
            Jellyfin._request("POST", "/Library/Refresh")
            print(f"{GREEN}Done{RESET} (full library scan started).")
        except Exception as e:
            print(f"{MAGENTA}Failed ({e}). Jellyfin will pick the files up at its next scan.{RESET}")


# =============================================================================
# WEB INTERFACE
# =============================================================================

class WebUI:
    """Small built-in web interface (stdlib only): status, progress and run settings.

    Runs `dovi_convert status --json` and `dovi_convert auto` as child processes, so the
    web server itself never blocks and the CLI stays the single source of truth.
    """

    SERVICE_UNIT = "dovi_convert-web"
    SLOW_TTL = 600             # seconds between the slower checks (NAS write test, Jellyfin, tools)
    DAILY_REFRESH_HOUR = 5     # local hour for the once-a-day status refresh

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.exe = [sys.executable, str(Path(__file__).resolve())]
        self.lock = threading.Lock()
        self.status: Optional[Dict[str, Any]] = None
        self.status_error = ""
        self.refreshing = False
        self.job: Optional[subprocess.Popen] = None
        self.job_started = 0
        self.job_log = CACHE_DIR / "web_job.log"
        self.slow: Dict[str, Any] = {}
        self.slow_time = 0.0
        self.system = {"os": SystemInfo.os_name(), "container": SystemInfo.container_type()}
        self.hook_queue: List[Path] = []
        self.hook_event = threading.Event()
        config = MediaLibrary.load_config()
        self.token = config.get("web_token")
        if not self.token:
            import secrets
            self.token = secrets.token_urlsafe(18)
            config["web_token"] = self.token
            MediaLibrary.save_config(config)

    # ---- settings -------------------------------------------------------

    DEFAULT_SETTINGS = {"mode": "manual", "time": "03:00", "backup": "el", "include_simple": False}

    @staticmethod
    def settings() -> Dict[str, Any]:
        merged = dict(WebUI.DEFAULT_SETTINGS)
        merged.update(MediaLibrary.load_config().get("web", {}) or {})
        return merged

    @staticmethod
    def run_flags(settings: Dict[str, Any]) -> List[str]:
        flags = {"el": ["--backup", "--delete"], "full": [], "none": ["--delete"]}.get(settings.get("backup"), [])
        if settings.get("include_simple"):
            flags.append("--include-simple")
        return list(flags)

    def apply_settings(self, new: Dict[str, Any]) -> Tuple[bool, str]:
        settings = self.settings()
        mode = new.get("mode", settings["mode"])
        at = str(new.get("time", settings["time"]))
        backup = new.get("backup", settings["backup"])
        if mode not in ("manual", "night", "new") or backup not in ("el", "full", "none"):
            return False, "Ugyldig valg."
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", at):
            return False, "Tid må være TT:MM, f.eks. 03:00."
        settings.update({"mode": mode, "time": at, "backup": backup,
                         "include_simple": bool(new.get("include_simple", settings["include_simple"]))})
        config = MediaLibrary.load_config()
        config["web"] = settings
        MediaLibrary.save_config(config)

        if mode == "manual":
            args = ["schedule", "off"]
        elif mode == "night":
            args = ["schedule", "on", "--time", at] + self.run_flags(settings)
        else:
            # New files come in through the hook; a nightly run catches anything missed
            args = ["schedule", "on", "--time", at] + self.run_flags(settings)
        result = subprocess.run(self.exe + args, capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, NO_COLOR="1"))
        out = ANSI_ESCAPE_RE.sub("", (result.stdout + result.stderr)).strip()
        if result.returncode != 0:
            return False, "Lagret, men tidsplanen kunne ikke settes: " + out.splitlines()[0] if out else "Lagret, men tidsplanen feilet."
        return True, "Lagret."

    # ---- background work ------------------------------------------------

    def refresh_status(self) -> None:
        with self.lock:
            if self.refreshing:
                return
            self.refreshing = True

        def work():
            try:
                result = subprocess.run(self.exe + ["status", "--json", "-v"], capture_output=True,
                                        text=True, timeout=6 * 3600, env=dict(os.environ, NO_COLOR="1"))
                data = json.loads(result.stdout) if result.stdout.strip() else None
                with self.lock:
                    if data:
                        self.status, self.status_error = data, ""
                    else:
                        self.status_error = ANSI_ESCAPE_RE.sub("", result.stderr).strip()[-300:] or "Ingen data"
            except Exception as e:
                with self.lock:
                    self.status_error = str(e)
            finally:
                with self.lock:
                    self.refreshing = False

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _progress_with_fraction() -> Optional[Dict[str, Any]]:
        """Progress plus how far the current step has read the source file (0..1).

        Every step reads the original from start to end, so the read position of the
        process that has it open (from /proc/<pid>/fdinfo) is a good measure."""
        pr = Activity.get_progress()
        if not pr or not pr.get("file"):
            return pr
        try:
            target = os.path.realpath(pr["file"])
            size = os.path.getsize(target)
            best = 0
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                fd_dir = f"/proc/{pid}/fd"
                try:
                    fds = os.listdir(fd_dir)
                except OSError:
                    continue
                for fd in fds:
                    try:
                        if os.readlink(f"{fd_dir}/{fd}") != target:
                            continue
                        with open(f"/proc/{pid}/fdinfo/{fd}") as fh:
                            for line in fh:
                                if line.startswith("pos:"):
                                    best = max(best, int(line.split()[1]))
                                    break
                    except (OSError, ValueError):
                        continue
            if size:
                pr["fraction"] = round(min(best / size, 1.0), 4)
        except OSError:
            pass
        return pr

    def job_running(self) -> bool:
        return self.job is not None and self.job.poll() is None

    def start_job(self) -> Tuple[bool, str]:
        with self.lock:
            if self.job_running():
                return False, "En kjøring pågår allerede."
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            log = open(self.job_log, "w")
            self.job = subprocess.Popen(self.exe + ["auto"] + self.run_flags(self.settings()),
                                        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        env=dict(os.environ, NO_COLOR="1"))
            self.job_started = int(time.time())
            job = self.job

        def watch():
            job.wait()
            self.refresh_status()

        threading.Thread(target=watch, daemon=True).start()
        return True, "Konvertering startet."

    def stop_job(self) -> Tuple[bool, str]:
        with self.lock:
            if not self.job_running():
                return False, "Ingen kjøring å stoppe."
            self.job.send_signal(signal.SIGINT)  # dovi_convert cleans up and keeps the original
        return True, "Stopper etter at midlertidige filer er ryddet."

    def periodic(self) -> None:
        """Refresh the status only when something changed, plus once a day.

        Watching the local activity log (written after every converted/failed file, also by
        the systemd timer's runs) costs nothing; walking the NAS every few minutes would keep
        its disks awake.
        """
        self.refresh_status()
        last_mtime = self._activity_mtime()
        last_day = time.strftime("%Y-%m-%d")
        while True:
            time.sleep(60)
            mtime = self._activity_mtime()
            today = time.strftime("%Y-%m-%d")
            daily_due = today != last_day and time.localtime().tm_hour >= self.DAILY_REFRESH_HOUR
            # Refresh after every finished file, also during a run: the disks are awake
            # then anyway, and the status cache makes it a quick walk.
            if mtime != last_mtime or daily_due:
                last_mtime = mtime
                if daily_due:
                    last_day = today
                self.refresh_status()

    @staticmethod
    def _activity_mtime() -> float:
        try:
            return Activity.LOG_FILE.stat().st_mtime
        except OSError:
            return 0.0

    # ---- hook: convert one new file -------------------------------------

    def enqueue_hook(self, body: Dict[str, Any]) -> Tuple[bool, str]:
        """Accept {"path": "..."} / {"paths": [...]}, a Jellyfin webhook ({"ItemId": "..."}) or a
        Mediarium media-server webhook ({"source": "mediarium", "event": "refresh", "folders": [...]})."""
        if body.get("event") == "test":
            return True, "dovi_convert mottok testen."
        if self.settings().get("mode") != "new":
            return True, "Ignorert: «Ny film» er ikke valgt på nettsiden."
        paths: List[str] = []
        if isinstance(body.get("folders"), list):
            # Mediarium: folders that just got an import. Only video kinds; an empty list
            # means "scan everything", which the nightly run already covers.
            if body.get("kind") not in (None, "movie", "tv", "show", "episode"):
                return True, "Ignorert (ikke film eller serie)."
            roots = [d.resolve() for d in MediaLibrary.saved_dirs()]
            for folder in body["folders"]:
                if not isinstance(folder, str) or not folder.startswith("/"):
                    continue
                try:
                    fp = Path(folder).resolve()
                except OSError:
                    continue
                if not fp.is_dir() or not any(fp == r or r in fp.parents for r in roots):
                    continue
                paths.extend(str(f) for f in MediaLibrary.iter_media_files(fp, max_depth=3))
            if not paths:
                return True, "Ingen MKV-filer i mappene (sjekk mappe-oversettelsen i Mediarium)."
        if isinstance(body.get("path"), str):
            paths.append(body["path"])
        if isinstance(body.get("paths"), list):
            paths.extend(p for p in body["paths"] if isinstance(p, str))
        item_id = body.get("ItemId") or body.get("itemId") or body.get("item_id")
        if item_id and not paths:
            if body.get("ItemType") not in (None, "", "Movie", "Episode", "Video", "MusicVideo"):
                return True, "Ignorert (ikke en video)."
            path = Jellyfin.item_path(str(item_id))
            if not path:
                return False, "Fant ikke filen for dette Jellyfin-elementet."
            paths.append(path)
        if not paths:
            return False, "Mangler path eller ItemId."

        roots = [d.resolve() for d in MediaLibrary.saved_dirs()]
        accepted = []
        for raw in paths:
            p = Path(raw)
            if not p.is_absolute() or not MediaLibrary.is_media_file(p.name):
                continue
            try:
                p = p.resolve()
            except OSError:
                continue
            # Only files inside the saved media folders are converted
            if not any(p == r or r in p.parents for r in roots):
                continue
            accepted.append(p)
        if not accepted:
            return True, "Ingen MKV-filer i mediemappene å konvertere."
        with self.lock:
            for p in accepted:
                if p not in self.hook_queue:
                    self.hook_queue.append(p)
        self.hook_event.set()
        return True, f"{len(accepted)} fil(er) lagt i kø."

    def hook_worker(self) -> None:
        """Convert queued files one batch at a time, using the current backup settings."""
        while True:
            self.hook_event.wait()
            time.sleep(HOOK_SETTLE_MINUTES * 60)  # let the copy/import finish
            with self.lock:
                batch, self.hook_queue = list(self.hook_queue), []
                self.hook_event.clear()
            if not batch:
                continue
            settings = self.settings()
            if settings.get("mode") != "new":
                continue
            while True:
                with self.lock:
                    busy = self.job_running()
                if not busy:
                    CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    with self.lock:
                        log = open(self.job_log, "w")
                        self.job = subprocess.Popen(
                            self.exe + ["auto"] + self.run_flags(settings) + [str(p) for p in batch],
                            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            env=dict(os.environ, NO_COLOR="1"))
                        self.job_started = int(time.time())
                        job = self.job
                    if job.wait() != 75:  # 75 = another run held the lock: try again
                        break
                time.sleep(120)
            self.refresh_status()

    # ---- state for the page ---------------------------------------------

    @staticmethod
    def next_run() -> str:
        try:
            out = subprocess.run(["systemctl", "show", f"{SCHEDULE_UNIT}.timer", "-p", "NextElapseUSecRealtime",
                                  "--value"], capture_output=True, text=True, timeout=5).stdout.strip()
            return out if out and out != "n/a" else ""
        except Exception:
            return ""

    def state(self) -> Dict[str, Any]:
        with self.lock:
            status, error, refreshing = self.status, self.status_error, self.refreshing
            running = self.job_running()
        slow = self.slow_state()

        complex_known = 0
        if status and status.get("profile7_files"):
            cache = ScanCache()
            for f in status["profile7_files"]:
                entry = cache.entries.get(f)
                if entry and entry.get("verdict") == "COMPLEX":
                    complex_known += 1

        log_tail = ""
        if running or (self.job and self.job.poll() is not None):
            try:
                text = ANSI_ESCAPE_RE.sub("", self.job_log.read_text(errors="replace"))
                log_tail = "\n".join(line for line in text.splitlines()[-14:] if line.strip("=-"))
            except Exception:
                pass

        return {
            "version": VERSION,
            "status": status,
            "status_error": error,
            "refreshing": refreshing,
            "complex_known": complex_known,
            "progress": self._progress_with_fraction(),
            "job": {"running": running, "started": self.job_started, "log": log_tail},
            "activity": Activity.recent(8),
            "settings": self.settings(),
            "next_run": slow["next_run"],
            "folders": slow["folders"],
            "tools_missing": slow["tools_missing"],
            "system": self.system,
            "jellyfin": slow["jellyfin"],
            "hook_queue": len(self.hook_queue),
            "hook_key": self.token,
        }

    def slow_state(self, force: bool = False) -> Dict[str, Any]:
        """Checks that touch the NAS or the network, done at most every SLOW_TTL seconds."""
        if not force and self.slow and time.time() - self.slow_time < self.SLOW_TTL:
            return self.slow
        folders = []
        for d in MediaLibrary.saved_dirs():
            entry = {"path": str(d), "exists": d.is_dir(), "writable": False, "free": None}
            if entry["exists"]:
                entry["writable"] = MediaLibrary.write_problem(d) is None
                try:
                    entry["free"] = shutil.disk_usage(d).free
                except OSError:
                    pass
            folders.append(entry)
        jf = {"configured": Jellyfin.configured(), "ok": False, "name": ""}
        if jf["configured"]:
            jf["ok"], jf["name"] = Jellyfin.test()
        self.slow = {"folders": folders, "jellyfin": jf, "tools_missing": DependencyManager.find_missing(),
                     "next_run": self.next_run()}
        self.slow_time = time.time()
        return self.slow

    # ---- HTTP -----------------------------------------------------------

    def make_handler(self):
        ui = self

        class Handler(http.server.BaseHTTPRequestHandler):
            server_version = "dovi_convert"

            def log_message(self, fmt, *args):  # keep the journal quiet
                pass

            def _authorized(self) -> bool:
                cookies = self.headers.get("Cookie", "")
                for part in cookies.split(";"):
                    name, _, value = part.strip().partition("=")
                    if name == "dovi_key" and value == ui.token:
                        return True
                return False

            def _send(self, code: int, body: bytes, ctype: str, extra: Optional[Dict[str, str]] = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code: int, data: Any) -> None:
                self._send(code, json.dumps(data).encode("utf-8"), "application/json")

            def do_GET(self):
                from urllib.parse import urlparse, parse_qs
                url = urlparse(self.path)
                if url.path == "/":
                    key = parse_qs(url.query).get("key", [""])[0]
                    if key and key == ui.token:
                        # Serve the page directly instead of redirecting: a link opened from
                        # another app is a cross-site navigation, and browsers drop a Strict
                        # cookie on the redirected request, which showed the locked page.
                        # The page's script removes ?key from the address bar.
                        cookie = f"dovi_key={ui.token}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax"
                        self._send(200, WEB_HTML.encode("utf-8"), "text/html; charset=utf-8",
                                   {"Set-Cookie": cookie, "Referrer-Policy": "no-referrer"})
                        return
                    if not self._authorized():
                        self._send(401, WEB_LOCKED_HTML.encode("utf-8"), "text/html; charset=utf-8")
                        return
                    self._send(200, WEB_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if url.path == "/api/state":
                    if not self._authorized():
                        self._json(401, {"error": "unauthorized"})
                        return
                    self._json(200, ui.state())
                    return
                self._send(404, b"Not found", "text/plain")

            def do_POST(self):
                from urllib.parse import urlparse, parse_qs
                url = urlparse(self.path)
                if url.path == "/api/hook":
                    # Called by Jellyfin's Webhook plugin or a script: key in the URL or a header
                    auth = self.headers.get("Authorization", "")
                    bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                    key = (parse_qs(url.query).get("key", [""])[0] or self.headers.get("X-Api-Key", "")
                           or bearer)
                    if key != ui.token:
                        self._json(401, {"error": "unauthorized"})
                        return
                    length = min(int(self.headers.get("Content-Length", 0) or 0), 100_000)
                    try:
                        body = json.loads(self.rfile.read(length) or b"{}")
                    except ValueError:
                        body = {}
                    ok, msg = ui.enqueue_hook(body if isinstance(body, dict) else {})
                    self._json(200 if ok else 400, {"ok": ok, "message": msg})
                    return
                if not self._authorized():
                    self._json(401, {"error": "unauthorized"})
                    return
                length = min(int(self.headers.get("Content-Length", 0) or 0), 10_000)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = {}
                if self.path == "/api/run":
                    ok, msg = ui.start_job()
                elif self.path == "/api/stop":
                    ok, msg = ui.stop_job()
                elif self.path == "/api/refresh":
                    ui.refresh_status()
                    ok, msg = True, "Sjekker biblioteket..."
                elif self.path == "/api/settings":
                    ok, msg = ui.apply_settings(body if isinstance(body, dict) else {})
                    ui.slow_time = 0  # show the new schedule right away
                else:
                    self._json(404, {"error": "not found"})
                    return
                self._json(200 if ok else 400, {"ok": ok, "message": msg})

        return Handler

    @staticmethod
    def local_addresses() -> List[str]:
        import socket
        addrs = []
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))  # no packet is sent; picks the LAN interface
            addrs.append(s.getsockname()[0])
            s.close()
        except Exception:
            pass
        return addrs or ["127.0.0.1"]

    def serve(self) -> int:
        server_cls = http.server.ThreadingHTTPServer
        try:
            httpd = server_cls((self.host, self.port), self.make_handler())
        except OSError as e:
            print(f"{RED}Could not listen on {self.host}:{self.port}: {e}{RESET}")
            return 1
        threading.Thread(target=self.periodic, daemon=True).start()
        threading.Thread(target=self.hook_worker, daemon=True).start()
        print(f"{GREEN}dovi_convert web is running.{RESET} Open this link (it logs you in):")
        hosts = self.local_addresses() if self.host in ("0.0.0.0", "") else [self.host]
        for h in hosts:
            print(f"  http://{h}:{self.port}/?key={self.token}")
        print("Stop with Ctrl+C.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    @staticmethod
    def install_service(port: int) -> int:
        unit = Path("/etc/systemd/system") / f"{WebUI.SERVICE_UNIT}.service"
        if not (Path("/run/systemd/system").is_dir() and shutil.which("systemctl")):
            print(f"{RED}systemd is not running here.{RESET} Start it by hand: dovi_convert web --port {port}")
            return 1
        if not (hasattr(os, "geteuid") and os.geteuid() == 0):
            print(f"{RED}Run as root to install the service.{RESET}")
            return 1
        exe = shutil.which("dovi_convert") or f"{sys.executable} {Path(sys.argv[0]).resolve()}"
        unit.write_text(
            "[Unit]\n"
            "Description=dovi_convert web interface\n"
            "After=network-online.target remote-fs.target\n\n"
            "[Service]\n"
            f"Environment=HOME={Path.home()}\n"
            "Environment=NO_COLOR=1\n"
            f"ExecStart={exe} web --port {port}\n"
            "Restart=on-failure\n"
            "KillSignal=SIGINT\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        result = subprocess.run(["systemctl", "enable", "--now", f"{WebUI.SERVICE_UNIT}.service"],
                                capture_output=True, text=True)
        if result.returncode != 0:
            print(f"{RED}Could not start the service:{RESET} {result.stderr.strip()}")
            return 1
        token = MediaLibrary.load_config().get("web_token", "")
        print(f"{GREEN}Web interface installed and running on port {port}.{RESET}")
        for h in WebUI.local_addresses():
            print(f"  http://{h}:{port}/?key={token}")
        print(f"  Log: journalctl -u {WebUI.SERVICE_UNIT}.service")
        return 0

    @staticmethod
    def uninstall_service() -> int:
        unit = Path("/etc/systemd/system") / f"{WebUI.SERVICE_UNIT}.service"
        subprocess.run(["systemctl", "disable", "--now", f"{WebUI.SERVICE_UNIT}.service"], capture_output=True)
        unit.unlink(missing_ok=True)
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        print("Web interface service removed.")
        return 0


WEB_LOCKED_HTML = """<!doctype html><html lang="nb"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>dovi_convert</title></head>
<body style="margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0B0D12;color:#E8EAF0;font-family:system-ui,sans-serif">
<div style="max-width:420px;padding:24px;line-height:1.5"><h1 style="font-size:22px">dovi_convert</h1>
<p>Åpne lenken som <code>dovi_convert web</code> skrev ut (den slutter på <code>?key=…</code>).
Finner du den ikke, kjør <code>dovi_convert web --show-link</code> i containeren.</p>
<form method="get" action="/" style="display:flex;gap:8px;margin-top:16px">
<input name="key" placeholder="Nøkkel" autocomplete="off" style="flex:1;padding:10px;border-radius:8px;border:1px solid #2A2F3A;background:#12151C;color:#E8EAF0">
<button style="padding:10px 16px;border-radius:8px;border:0;background:#8B5CF6;color:#fff">Logg inn</button></form>
</div></body></html>"""

WEB_HTML = r"""<!doctype html>
<html lang="nb">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#0B0D12">
<title>dovi_convert</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">
<style>
:root{--bg:#0B0D12;--card:#12151D;--line:#1E2330;--text:#E8EAF0;--muted:#A3AABB;--accent:#8B7CF6;--warn:#F5B84A;--ok:#4ADE9A;--bad:#F87171}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 Inter,system-ui,sans-serif}
h1,h2,.num{font-family:'Space Grotesk',Inter,sans-serif}
a{color:#B4AAFF}
button{font:inherit;cursor:pointer}
.wrap{display:flex;flex-wrap:wrap;min-height:100vh}
nav{flex:1 1 220px;max-width:260px;padding:28px 18px;border-right:1px solid var(--line);display:flex;flex-direction:column;gap:24px}
.brand{display:flex;align-items:center;gap:10px;padding:0 8px;font:700 17px 'Space Grotesk',sans-serif}
.logo{width:34px;height:34px;border-radius:10px;background:var(--accent);display:flex;align-items:center;justify-content:center}
.sys{margin-top:auto;padding:14px;border-radius:12px;background:var(--card);border:1px solid var(--line);display:flex;flex-direction:column;gap:6px;font-size:13px}
main{flex:999 1 560px;min-width:0;max-width:1240px;padding:32px 40px 48px;display:flex;flex-direction:column;gap:20px}
header{display:flex;flex-wrap:wrap;align-items:flex-end;justify-content:space-between;gap:16px}
h1{margin:0;font-size:34px;font-weight:600;letter-spacing:-.02em}
.muted{color:var(--muted)}
.btns{display:flex;gap:10px;flex-wrap:wrap}
.btn{height:44px;padding:0 18px;border-radius:10px;border:1px solid #2A3040;background:var(--card);color:var(--text);font-weight:500}
.btn.primary{border:0;background:var(--accent);color:#0B0D12;font-weight:600}
.btn.danger{border-color:#5A2A33;color:#FCA5A5}
.btn:disabled{opacity:.5;cursor:default}
.card{padding:22px;border-radius:18px;background:var(--card);border:1px solid var(--line)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px}
.hero{grid-column:span 2;display:flex;flex-wrap:wrap;align-items:center;gap:28px}
.ring{position:relative;width:168px;height:168px;flex:none}
.ring .c{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
.num{font-size:32px;font-weight:700}
.bar{height:10px;border-radius:5px;background:#232838;overflow:hidden}
.bar>div{height:100%;border-radius:5px;background:var(--accent);transition:width .4s}
.bar.split{background:#F5B84A33;height:8px}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:16px;align-items:start}
.col{display:flex;flex-direction:column;gap:16px;min-width:0}
h2{margin:0;font-size:16px;font-weight:600}
.row{display:flex;justify-content:space-between;gap:12px}
.act{display:flex;align-items:center;gap:12px;padding:10px 0;border-top:1px solid #1B2029}
.dot{width:8px;height:8px;border-radius:4px;flex:none}
.ell{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.seg{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;padding:5px;border-radius:12px;background:var(--bg);border:1px solid var(--line)}
.seg button{height:44px;border-radius:8px;border:0;background:transparent;color:var(--muted);font-weight:600;font-size:13px}
.seg button[aria-checked=true]{background:var(--accent);color:#0B0D12}
.opt{display:flex;align-items:flex-start;gap:12px;width:100%;padding:14px;border-radius:12px;background:#0F1218;border:1px solid var(--line);color:var(--text);text-align:left}
.opt[aria-checked=true]{background:#1A1830;border-color:var(--accent)}
.opt .r{flex:none;margin-top:2px;width:16px;height:16px;border-radius:9px;border:2px solid #3A4152}
.opt[aria-checked=true] .r{border:5px solid var(--accent)}
.switch{flex:none;width:52px;height:30px;border-radius:15px;border:0;padding:3px;display:flex;background:#2A3040}
.switch[aria-checked=true]{background:var(--accent);justify-content:flex-end}
.switch span{width:24px;height:24px;border-radius:12px;background:#F3F4F8}
.jf{padding:16px;border-radius:14px;display:flex;flex-direction:column;gap:6px}
.jf.ok{background:#0F1A1A;border:1px solid #1D3B37}
.jf.no{background:#1A1610;border:1px solid #3B3220}
input[type=time]{height:44px;padding:0 12px;border-radius:10px;border:1px solid #2A3040;background:var(--bg);color:var(--text);font:inherit;color-scheme:dark}
pre{margin:0;white-space:pre-wrap;word-break:break-word;font:12px/1.5 ui-monospace,monospace;color:var(--muted);max-height:180px;overflow:auto}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);padding:12px 18px;border-radius:12px;background:#1E2230;border:1px solid #2E3446;opacity:0;transition:opacity .25s;pointer-events:none}
.toast.show{opacity:1}
.chip{padding:4px 10px;border-radius:999px;background:#181C27;color:#D2D6E0}
@media (max-width:720px){nav{max-width:none;flex-basis:100%;border-right:0;border-bottom:1px solid var(--line);padding:16px 18px;flex-direction:row;flex-wrap:wrap;align-items:center;gap:14px}.sys{margin:0;flex-basis:100%;flex-direction:row;flex-wrap:wrap;gap:4px 14px}main{padding:20px 16px 40px}.hero{grid-column:auto}h1{font-size:26px}}
@media (prefers-reduced-motion:reduce){.bar>div{transition:none}}
</style>
</head>
<body>
<div class="wrap">
<nav aria-label="dovi_convert">
  <div class="brand"><div class="logo"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#0B0D12" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h10a5 5 0 0 1 0 10H4z"/><path d="M14 7h6M14 17h6"/></svg></div>dovi_convert</div>
  <div class="sys" id="sys">…</div>
</nav>
<main>
  <header>
    <div><h1>Oversikt</h1><div class="muted" id="sub">Laster…</div></div>
    <div class="btns">
      <button class="btn" id="scan" type="button">Skann nå</button>
      <button class="btn primary" id="run" type="button">Start konvertering</button>
    </div>
  </header>

  <section class="grid" aria-label="Status">
    <div class="card hero">
      <div class="ring">
        <svg width="168" height="168" viewBox="0 0 168 168" role="img" id="ringsvg" aria-label="">
          <circle cx="84" cy="84" r="70" fill="none" stroke="#232838" stroke-width="14"/>
          <circle id="ringarc" cx="84" cy="84" r="70" fill="none" stroke="#8B7CF6" stroke-width="14" stroke-linecap="round" stroke-dasharray="0 440" transform="rotate(-90 84 84)"/>
        </svg>
        <div class="c"><div class="num" id="pct" style="font-size:40px">–</div><div class="muted" style="font-size:12px">konvertert</div></div>
      </div>
      <div style="flex:1 1 220px;display:flex;flex-direction:column;gap:12px">
        <div id="headline" style="font:600 22px/1.25 'Space Grotesk',sans-serif">Henter status…</div>
        <div class="muted" style="display:flex;flex-wrap:wrap;gap:18px">
          <span style="display:flex;align-items:center;gap:8px"><span class="dot" style="background:var(--accent);border-radius:3px;width:10px;height:10px"></span><span id="p8">Profile 8.1</span></span>
          <span style="display:flex;align-items:center;gap:8px"><span class="dot" style="background:var(--warn);border-radius:3px;width:10px;height:10px"></span><span id="p7">Profile 7</span></span>
        </div>
        <div id="delta" style="color:var(--ok);font-weight:500"></div>
      </div>
    </div>
    <div class="card" style="display:flex;flex-direction:column;gap:8px"><div class="muted">Gjenstår</div><div class="num" id="left" style="color:var(--warn)">–</div><div class="muted" id="leftsub"></div></div>
    <div class="card" style="display:flex;flex-direction:column;gap:8px"><div class="muted">Neste kjøring</div><div class="num" id="next">–</div><div class="muted" id="nextsub"></div></div>
  </section>

  <section class="card" id="nowcard" aria-label="Pågår nå" style="display:none;flex-direction:column;gap:14px">
    <div class="row" style="align-items:center"><div style="display:flex;align-items:center;gap:10px"><span class="dot" style="background:var(--accent);box-shadow:0 0 0 4px #2A2550"></span><h2>Pågår nå</h2></div>
    <button class="btn danger" id="stop" type="button" style="height:36px">Stopp</button></div>
    <div class="row" style="flex-wrap:wrap"><div id="nowname" style="font-size:18px;font-weight:600">…</div><div class="muted" id="nowinfo"></div></div>
    <div class="bar"><div id="nowbar" style="width:0%"></div></div>
    <pre id="log"></pre>
  </section>

  <div class="two">
    <div class="col">
      <section class="card" aria-label="Per mappe" style="display:flex;flex-direction:column;gap:16px"><h2>Per mappe</h2><div id="folders" style="display:flex;flex-direction:column;gap:16px"></div></section>
      <section class="card" aria-label="Siste aktivitet"><h2 style="margin-bottom:10px">Siste aktivitet</h2><div id="activity"></div></section>
    </div>

    <section class="card" aria-label="Kjøring" style="display:flex;flex-direction:column;gap:20px">
      <div><h2>Kjøring</h2><div class="muted">Velg hvordan dovi_convert jobber.</div></div>
      <div style="display:flex;flex-direction:column;gap:10px">
        <div style="font-weight:500">Når</div>
        <div class="seg" role="radiogroup" aria-label="Når" id="mode">
          <button type="button" role="radio" data-v="manual">Manuelt</button>
          <button type="button" role="radio" data-v="night">Hver natt</button>
          <button type="button" role="radio" data-v="new">Ny film</button>
        </div>
        <div id="timerow" style="display:flex;align-items:center;gap:12px"><label for="time" class="muted">Klokkeslett</label><input type="time" id="time" value="03:00"></div>
        <div class="muted" id="modehelp"></div>
        <div id="hookbox" style="display:none;padding:14px;border-radius:12px;background:#0F1218;border:1px solid var(--line);font-size:13px;line-height:1.5">
          <b style="font-weight:500">Mediarium (anbefalt):</b> Settings › Media servers and apps › Media servers › Add a media server › <i>Webhook</i>. Adresse og token under. Ser Mediarium filmene på en annen sti enn denne containeren (f.eks. <code>/movies</code>), legg inn <i>Folder mapping</i> til stien her (f.eks. <code>/mnt/media/Filmer</code>).
          <div style="display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:8px;margin-top:8px;align-items:center">
            <span class="muted">Adresse</span><code id="hookaddr" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding:8px 10px;border-radius:8px;background:var(--bg);border:1px solid var(--line)"></code><button class="btn" type="button" data-copy="hookaddr" style="height:36px">Kopier</button>
            <span class="muted">Token</span><code id="hooktoken" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;padding:8px 10px;border-radius:8px;background:var(--bg);border:1px solid var(--line)"></code><button class="btn" type="button" data-copy="hooktoken" style="height:36px">Kopier</button>
          </div>
          <div style="margin-top:10px"><b style="font-weight:500">Eller Jellyfin:</b> Webhook-plugin › <i>Generic Destination</i> med <code id="hookurl" style="word-break:break-all"></code>, huk av <i>Item Added</i> og <i>Send All Properties</i>.</div>
        </div>
      </div>
      <div style="display:flex;flex-direction:column;gap:10px" role="radiogroup" aria-label="Backup av originalen" id="backup">
        <div style="font-weight:500">Backup av originalen</div>
        <button type="button" role="radio" class="opt" data-v="el"><span class="r"></span><span><b style="font-weight:500">Kun forbedringslaget (.dovi)</b><br><span class="muted" style="font-size:13px">Ca. 10–15 % av filen. Originalen kan bygges opp igjen med <code>dovi_convert restore</code>.</span></span></button>
        <button type="button" role="radio" class="opt" data-v="full"><span class="r"></span><span><b style="font-weight:500">Hele originalen</b><br><span class="muted" style="font-size:13px">Tryggest, men krever like mye ekstra plass som filen.</span></span></button>
        <button type="button" role="radio" class="opt" data-v="none"><span class="r"></span><span><b style="font-weight:500">Ingen backup</b><br><span class="muted" style="font-size:13px">Sparer mest plass. Kan ikke angres.</span></span></button>
      </div>
      <div class="row" style="align-items:center">
        <div><div style="font-weight:500">Ta med Simple FEL</div><div class="muted" style="font-size:13px">Trolig trygge, men ikke 100 % sikre</div></div>
        <button type="button" class="switch" role="switch" id="simple" aria-label="Ta med Simple FEL" aria-checked="false"><span></span></button>
      </div>
      <div class="jf no" id="jf"></div>
      <button class="btn primary" id="save" type="button" style="height:46px">Lagre innstillinger</button>
    </section>
  </div>
</main>
</div>
<div class="toast" id="toast" role="status" aria-live="polite"></div>
<script>
if(location.search.indexOf("key=")>=0){history.replaceState(null,"",location.pathname);}
(function(){
  var $=function(id){return document.getElementById(id)};
  var draft=null, dirty=false, last=null;
  var MODE_HELP={manual:'Ingenting skjer før du trykker Start konvertering.',night:'Konverterer trygge filer hver natt. Filer som fortsatt kopieres hoppes over.',new:'Når Mediarium (eller Jellyfin) melder om en ny film, konverteres akkurat den filen. Klokkeslettet er en nattlig kjøring som fanger opp det som eventuelt ble glemt.'};
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
  function gb(b){if(b==null)return '';var t=b/1099511627776;return t>=1?t.toFixed(1).replace('.',',')+' TB':(b/1073741824).toFixed(0)+' GB'}
  function hm(ts){var d=new Date(ts*1000),n=new Date();var t=d.toLocaleTimeString('nb-NO',{hour:'2-digit',minute:'2-digit'});return d.toDateString()===n.toDateString()?t:d.toLocaleDateString('nb-NO',{day:'numeric',month:'short'})+' '+t}
  function toast(m){var t=$('toast');t.textContent=m;t.classList.add('show');clearTimeout(toast.h);toast.h=setTimeout(function(){t.classList.remove('show')},3500)}
  function post(path,body){return fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})}).then(function(r){return r.json()}).then(function(j){toast(j.message||'OK');load();return j})}

  function renderSettings(){
    var s=draft;
    Array.prototype.forEach.call($('mode').children,function(b){b.setAttribute('aria-checked',String(b.dataset.v===s.mode))});
    Array.prototype.forEach.call($('backup').querySelectorAll('.opt'),function(b){b.setAttribute('aria-checked',String(b.dataset.v===s.backup))});
    $('simple').setAttribute('aria-checked',String(!!s.include_simple));
    $('time').value=s.time; $('timerow').style.display=s.mode==='manual'?'none':'flex';
    $('hookbox').style.display=s.mode==='new'?'block':'none';
    $('modehelp').textContent=MODE_HELP[s.mode]||'';
  }
  function setDraft(k,v){draft[k]=v;dirty=true;renderSettings()}
  Array.prototype.forEach.call($('mode').children,function(b){b.onclick=function(){setDraft('mode',b.dataset.v)}});
  Array.prototype.forEach.call($('backup').querySelectorAll('.opt'),function(b){b.onclick=function(){setDraft('backup',b.dataset.v)}});
  $('simple').onclick=function(){setDraft('include_simple',!draft.include_simple)};
  $('time').onchange=function(){setDraft('time',$('time').value)};
  $('save').onclick=function(){post('/api/settings',draft).then(function(j){if(j.ok)dirty=false})};
  $('run').onclick=function(){post('/api/run')};
  $('stop').onclick=function(){post('/api/stop')};
  $('scan').onclick=function(){post('/api/refresh')};
  Array.prototype.forEach.call(document.querySelectorAll('[data-copy]'),function(btn){btn.onclick=function(){var t=$(btn.dataset.copy).textContent;if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(function(){toast('Kopiert')})}else{var r=document.createRange();r.selectNodeContents($(btn.dataset.copy));var sel=getSelection();sel.removeAllRanges();sel.addRange(r);try{document.execCommand('copy');toast('Kopiert')}catch(e){toast(t)}}}});

  function render(d){
    last=d;
    if(!dirty){draft=JSON.parse(JSON.stringify(d.settings));renderSettings()}
    var st=d.status, c=st&&st.counts;
    if(st&&st.percent_converted!=null){
      var p=st.percent_converted;$('pct').textContent=Math.round(p)+' %';
      $('ringarc').setAttribute('stroke-dasharray',(439.8*p/100).toFixed(1)+' 439.8');
      $('ringsvg').setAttribute('aria-label',Math.round(p)+' prosent konvertert');
      $('headline').textContent=c.profile8+' av '+(c.profile7+c.profile8)+' Dolby Vision-filer spilles nå som Profile 8.1';
    }else if(st){$('pct').textContent='–';$('headline').textContent='Fant ingen Dolby Vision Profile 7- eller 8-filer.'}
    else{$('headline').textContent=d.refreshing?'Sjekker biblioteket… (første gang kan ta litt tid)':(d.status_error||'Ingen status ennå.')}
    $('p8').textContent='Profile 8.1 · '+(c?c.profile8:'–');$('p7').textContent='Profile 7 · '+(c?c.profile7:'–');
    var delta='';if(st&&st.previous&&c){var x=c.profile8-st.previous.p8;if(x>0)delta='+'+x+' siden forrige sjekk'}$('delta').textContent=delta;
    $('left').textContent=c?c.profile7:'–';
    $('leftsub').textContent=c?(d.complex_known?d.complex_known+' av dem er Complex FEL og hoppes over':'Profile 7-filer som ikke er konvertert')+(st.profile7_bytes?' · '+gb(st.profile7_bytes):''):'';
    var s=d.settings;
    $('next').textContent=s.mode==='manual'?'Manuelt':s.time;
    $('hookurl').textContent=location.origin+'/api/hook?key='+d.hook_key;$('hookaddr').textContent=location.origin+'/api/hook';$('hooktoken').textContent=d.hook_key;
    var free=d.folders.length&&d.folders[0].free!=null?gb(d.folders[0].free)+' ledig':'';
    $('nextsub').textContent=[d.next_run?('neste: '+d.next_run.replace(/^\w+ /,'').replace(/:\d\d \w+$/,'')):'',free].filter(Boolean).join(' · ');
    $('sub').textContent=(d.refreshing?'Sjekker biblioteket nå…':'Dolby Vision-biblioteket ditt')+(st?' · sist sjekket '+hm(st.time):'');

    var pr=d.progress, running=d.job.running||!!pr;
    $('nowcard').style.display=running||d.job.log?'flex':'none';
    $('run').disabled=running;$('stop').style.display=running?'':'none';
    if(pr){$('nowname').textContent=pr.name;var mins=Math.max(0,Math.round((Date.now()/1000-pr.started)/60));
      var PH={backup:'Lager EL-backup',convert:'Konverterer video',mux:'Setter sammen ny fil',verify:'Sjekker resultatet'};
      var fr=pr.fraction!=null?pr.fraction:0, inFile=pr.steps?((pr.step-1)+(pr.phase==='verify'?0.5:fr))/pr.steps:0;
      var parts=['Fil '+pr.index+' av '+pr.total];
      if(pr.phase){parts.push('Steg '+pr.step+' av '+pr.steps+': '+(PH[pr.phase]||pr.phase)+(pr.fraction!=null&&pr.phase!=='verify'?' '+Math.round(fr*100)+' %':''))}
      parts.push(mins+' min');
      $('nowinfo').textContent=parts.join(' · ');$('nowbar').style.width=(100*((pr.index-1)+inFile)/Math.max(1,pr.total)).toFixed(1)+'%'}
    else{$('nowname').textContent=running?'Forbereder…':'Siste kjøring';$('nowinfo').textContent='';$('nowbar').style.width=running?'0%':'100%'}
    $('log').textContent=d.job.log||'';

    var groups=(st&&st.folders_breakdown||[]).filter(function(g){return g.profile7+g.profile8>0});
    $('folders').innerHTML=groups.length?groups.map(function(g){var t=g.profile7+g.profile8,p=Math.round(100*g.profile8/t);var name=g.folder.split('/').filter(Boolean).pop()||g.folder;
      return '<div style="display:flex;flex-direction:column;gap:8px"><div class="row"><span style="font-weight:500" title="'+esc(g.folder)+'">'+esc(name)+'</span><span class="muted">'+g.profile8+' / '+t+' · '+p+' %</span></div><div class="bar split"><div style="width:'+p+'%"></div></div></div>'}).join(''):'<div class="muted">Ingen Dolby Vision-filer funnet ennå.</div>';

    var col={converted:'var(--accent)',failed:'var(--bad)',skipped:'var(--warn)'},txt={converted:'Konvertert',failed:'Feilet',skipped:'Hoppet over'};
    $('activity').innerHTML=d.activity.length?d.activity.map(function(a){return '<div class="act"><span class="dot" style="background:'+(col[a.event]||'#6B7385')+'"></span><span class="ell" title="'+esc(a.reason||a.file)+'">'+esc((txt[a.event]||a.event)+': '+a.name+(a.reason?' · '+a.reason:''))+'</span><span class="muted" style="font-size:13px;flex:none">'+hm(a.time)+'</span></div>'}).join(''):'<div class="muted">Ingenting ennå.</div>';

    var jf=d.jellyfin;$('jf').className='jf '+(jf.ok?'ok':'no');
    $('jf').innerHTML=jf.ok?'<b style="font-weight:600">✓ Jellyfin tilkoblet</b><span style="color:#B9C7C4">'+esc(jf.name)+'. Får beskjed om hver ferdige fil, så filmen er klar med én gang.</span>':
      (jf.configured?'<b style="font-weight:600">Jellyfin svarer ikke</b><span class="muted">'+esc(jf.name)+'</span>':'<b style="font-weight:600">Jellyfin er ikke koblet til</b><span class="muted">Kjør <code>dovi_convert jellyfin</code> i containeren for å koble til.</span>');

    var tools=d.tools_missing.length?'<span style="color:var(--bad)">Mangler: '+esc(d.tools_missing.join(', '))+'</span>':'<span style="display:flex;align-items:center;gap:8px"><span class="dot" style="background:var(--ok)"></span>Alle verktøy OK</span>';
    var fl=d.folders.map(function(f){return '<span class="muted">'+esc(f.path)+' · '+(!f.exists?'<span style="color:var(--bad)">ikke funnet</span>':(f.writable?'skrivbar':'<span style="color:var(--bad)">skrivebeskyttet</span>'))+'</span>'}).join('');
    $('sys').innerHTML='<span class="muted">'+esc((d.system.container?d.system.container.toUpperCase()+' · ':'')+d.system.os)+'</span>'+tools+(fl||'<span class="muted">Ingen mapper lagret – kjør dovi_convert setup</span>');
  }
  // Poll every 5 s while something runs, every 30 s otherwise, never while the tab is hidden
  var timer=null;
  function schedule(){clearTimeout(timer);if(document.hidden)return;var busy=last&&(last.job.running||last.progress||last.refreshing||last.hook_queue);timer=setTimeout(load,busy?5000:30000)}
  function load(){fetch('/api/state').then(function(r){if(r.status===401){location.reload();return null}return r.json()}).then(function(d){if(d)render(d)}).catch(function(){$('sub').textContent='Mister kontakt med serveren…'}).then(schedule)}
  document.addEventListener('visibilitychange',function(){if(!document.hidden)load();else clearTimeout(timer)});
  load();
})();
</script>
</body>
</html>
"""


# =============================================================================
# UPDATE CHECKER
# =============================================================================

class UpdateChecker:
    """Handles version checking and update notifications."""
    
    @staticmethod
    def check_background() -> None:
        """Fetch latest version in background thread."""
        def _fetch():
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                req = urllib.request.Request(
                    REPO_URL,
                    headers={"User-Agent": "dovi_convert"}
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    data = json.loads(resp.read().decode())
                    tag = data.get("tag_name", "")
                    if tag:
                        UPDATE_FILE.write_text(tag)
            except Exception:
                pass
        
        thread = threading.Thread(target=_fetch, daemon=True)
        thread.start()
    
    @staticmethod
    def check_foreground() -> None:
        """Check for updates and display if available (from cache)."""
        if UPDATE_FILE.exists():
            try:
                latest = UPDATE_FILE.read_text().strip()
                if version_gt(latest, VERSION):
                    print(f"{BLUE}---------------------------------------------------{RESET}")
                    print(f"{BOLD}Update Available:{RESET} {GREEN}{latest}{RESET} (Current: v{VERSION})")
                    print("Get it at: https://github.com/cryptochrome/dovi_convert")
                    print(f"{BLUE}---------------------------------------------------{RESET}")
                    print()
            except Exception:
                pass
    
    @staticmethod
    def check_manual() -> None:
        """Manual update check with live fetch."""
        print(f"{BOLD}Checking for updates...{RESET}")
        try:
            req = urllib.request.Request(
                REPO_URL,
                headers={"User-Agent": "dovi_convert"}
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
                latest_tag = data.get("tag_name", "")
        except Exception:
            print(f"{RED}Error: Could not fetch update info from GitHub.{RESET}")
            return
        
        if not latest_tag:
            print(f"{RED}Error: Could not fetch update info from GitHub.{RESET}")
            return
        
        print(f"Latest version on GitHub: {latest_tag}")
        print(f"Installed version:        v{VERSION}")
        
        if version_gt(latest_tag, VERSION):
            print(f"\n{GREEN}Update Available!{RESET}")
            print("Download at: https://github.com/cryptochrome/dovi_convert")
        else:
            print(f"\n{GREEN}You are up to date.{RESET}")


# =============================================================================
# MEDIA TOOL WRAPPER
# =============================================================================

class MediaToolWrapper:
    """Wraps external media tools (ffmpeg, mediainfo, mkvmerge, dovi_tool)."""
    
    def __init__(self, debug_mode: bool = False):
        self.debug_mode = debug_mode
        self.debug_log = Path("dovi_convert_debug.log")
    
    def log(self, msg: str) -> None:
        """Write to debug log if enabled."""
        if self.debug_mode:
            timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(self.debug_log, "a") as f:
                f.write(f"[{timestamp}] {msg}\n")
    
    def run_logged(self, cmd: List[str], cwd: Optional[Path] = None) -> Tuple[int, str, str]:
        """Run command with logging. Returns (returncode, stdout, stderr)."""
        if self.debug_mode:
            self.log(f"--- Command: {' '.join(cmd)} ---")
        
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                cwd=cwd
            )
            
            if self.debug_mode and result.stdout:
                self.log(result.stdout)
            if self.debug_mode and result.stderr:
                self.log(result.stderr)
            
            return result.returncode, result.stdout, result.stderr
        except Exception as e:
            return 1, "", str(e)
    
    def get_video_info(self, filepath: Path) -> VideoInfo:
        """Extract video track information from MKV file."""
        info = VideoInfo()
        
        if not filepath.exists():
            info.mi_info_string = "FILE_NOT_FOUND"
            return info
        
        # 1. Get Track ID & Properties from mkvmerge
        try:
            result = subprocess.run(
                ["mkvmerge", "-J", str(filepath)],
                capture_output=True,
                text=True
            )
            if result.returncode != 0:
                # mkvmerge returns errors in stdout JSON, not stderr
                error_msg = ""
                try:
                    err_json = json.loads(result.stdout)
                    errors = err_json.get("errors", [])
                    if errors:
                        error_msg = errors[0].strip()
                except Exception:
                    error_msg = result.stderr.strip() if result.stderr else ""
                
                info.mi_info_string = "MKVMERGE_FAIL"
                info.mkvmerge_error = error_msg
                if self.debug_mode:
                    self.log(f"mkvmerge error: {filepath}")
                    self.log(f"Command: mkvmerge -J {filepath}")
                    self.log(f"Exit code: {result.returncode}")
                    self.log(f"Error: {error_msg or '(empty)'}")
                return info
            
            mkv_json = json.loads(result.stdout)
            
            # Find first video track
            for track in mkv_json.get("tracks", []):
                if track.get("type") == "video":
                    info.track_id = track.get("id")
                    props = track.get("properties", {})
                    info.delay = props.get("minimum_timestamp", 0)
                    info.language = props.get("language", "und")
                    info.name = props.get("track_name", "")
                    break
            
            if info.track_id is None:
                info.mi_info_string = "NO_TRACK"
                return info
                
        except Exception as e:
            info.mi_info_string = "MKVMERGE_FAIL"
            info.mkvmerge_error = str(e)
            if self.debug_mode:
                self.log(f"mkvmerge exception: {filepath}")
                self.log(f"Error: {e}")
            return info
        
        # 2. Get Dolby Vision profile from MediaInfo
        try:
            result = subprocess.run(
                ["mediainfo", "--Output=JSON", str(filepath)],
                capture_output=True,
                text=True
            )
            if result.returncode != 0:
                info.mi_info_string = "MEDIAINFO_FAIL"
                if self.debug_mode:
                    self.log(f"mediainfo error (code {result.returncode}): {result.stderr}")
                
                # Check for WSL Path Limit (Issue #14)
                if is_wsl() and check_wsl_path_limit(filepath):
                    info.mi_info_string = "MEDIAINFO_WSL_LIMIT"
                else:
                    info.mi_info_string = "MEDIAINFO_FAIL"
                return info
            
            # Check for empty output
            if not result.stdout.strip():
                info.mi_info_string = "MEDIAINFO_FAIL"
                if self.debug_mode:
                    self.log("MediaInfo Error: Empty stdout result")
                return info

            mi_json = json.loads(result.stdout)
            
            for track in mi_json.get("media", {}).get("track", []):
                if track.get("@type") == "Video":
                    hdr_format = track.get("HDR_Format", "") or ""
                    hdr_profile = track.get("HDR_Format_Profile", "") or ""
                    codec_id = track.get("CodecID", "") or ""
                    info.mi_info_string = f"{hdr_format} {hdr_profile} {codec_id}"
                    info.fps = track.get("FrameRate", "")
                    try:
                        info.frame_count = int(track.get("FrameCount", 0))
                    except (ValueError, TypeError):
                        info.frame_count = 0
                    break
                    
        except Exception as e:
            info.mi_info_string = "MEDIAINFO_FAIL"
            if self.debug_mode:
                self.log(f"MediaInfo Exception: {e}")
            return info
        
        return info

    
    def get_hdr_category(self, filepath: Path) -> str:
        """Fast format check (MediaInfo only, no RPU analysis).

        Returns one of: 'p7', 'p8', 'dv_other', 'hdr', 'sdr', 'error'.
        """
        try:
            result = subprocess.run(
                ["mediainfo", "--Output=JSON", str(filepath)],
                capture_output=True, text=True, timeout=300
            )
            if result.returncode != 0 or not result.stdout.strip():
                return "error"
            mi_json = json.loads(result.stdout)
        except Exception as e:
            if self.debug_mode:
                self.log(f"get_hdr_category failed for {filepath}: {e}")
            return "error"

        for track in mi_json.get("media", {}).get("track", []):
            if track.get("@type") == "Video":
                mi = " ".join(str(track.get(k, "") or "") for k in ("HDR_Format", "HDR_Format_Profile", "CodecID",
                                                                   "HDR_Format_Compatibility"))
                return classify_hdr_string(mi)
        return "error"

    def get_bl_peak(self, filepath: Path) -> tuple[int, bool]:
        """Get base layer peak brightness (MaxCLL) in nits. Returns (value, is_default)."""
        try:
            result = subprocess.run(
                ["mediainfo", "--Output=Video;%MaxCLL%", str(filepath)],
                capture_output=True,
                text=True
            )
            maxcll_str = result.stdout.strip()
            if maxcll_str and maxcll_str.isdigit():
                maxcll = int(maxcll_str)
                if maxcll >= 100:  # Sanity check
                    return (maxcll, False)
        except Exception as e:
            if self.debug_mode:
                self.log(f"get_bl_peak exception: {e}")
        
        return (1000, True)  # Default when MaxCLL unavailable

    
    def get_duration_ms(self, filepath: Path) -> int:
        """Get video duration in milliseconds."""
        try:
            result = subprocess.run(
                ["mediainfo", "--Output=Video;%Duration%", str(filepath)],
                capture_output=True,
                text=True
            )
            dur_str = result.stdout.strip().split(".")[0]
            return int(dur_str) if dur_str else 0
        except Exception:
            return 0
    
    def get_frame_count(self, filepath: Path) -> Optional[int]:
        """Get video frame count. Returns None if mediainfo fails or returns non-numeric output."""
        raw = ""
        try:
            result = subprocess.run(
                ["mediainfo", "--Output=Video;%FrameCount%", str(filepath)],
                capture_output=True,
                text=True
            )
            raw = result.stdout.strip()
            return int(raw)
        except ValueError:
            raw_display = f'"{raw}"' if raw else "(empty)"
            print(f"{YELLOW}⚠ Frame count unavailable (mediainfo returned: {raw_display}) — verification skipped{RESET}")
            self.log(f"get_frame_count failed for {filepath}: mediainfo returned {raw_display}")
            return None
        except Exception as e:
            self.log(f"get_frame_count failed for {filepath}: {e}")
            return None
    
    def get_fps(self, filepath: Path) -> str:
        """Get video frame rate."""
        try:
            result = subprocess.run(
                ["mediainfo", "--Output=Video;%FrameRate%", str(filepath)],
                capture_output=True,
                text=True
            )
            return result.stdout.strip()
        except Exception:
            return ""

    def get_frame_count_ffprobe(self, filepath: Path) -> int:
        """Get highly accurate frame count using ffprobe stream analysis (Slow)."""
        try:
            # -count_packets reads the actual stream
            cmd = [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-count_packets", "-show_entries", "stream=nb_read_packets",
                "-of", "default=noprint_wrappers=1:nokey=1", str(filepath)
            ]
            
            if self.debug_mode:
                self.log(f"Running strict frame count: {' '.join(cmd)}")
            
            result = subprocess.run(cmd, capture_output=True, text=True)
            return int(result.stdout.strip())
        except Exception as e:
            if self.debug_mode:
                self.log(f"ffprobe frame count failed: {e}")
            return 0


# =============================================================================
# HELP TEXT DISPLAY
# =============================================================================

class HelpText:
    """Handles all help and documentation display."""

    @staticmethod
    def print_usage() -> None:
        """Print quick usage help."""
        print()
        print(f"{BLUE}{BOLD}dovi_convert v{VERSION}{RESET}")
        print()
        print(f"{BOLD}Commands:{RESET}")
        print("  setup [dir]           Check system, install tools, find media folders.")
        print("  status [dir]          Show how much of your library is converted.")
        print("  auto                  Convert all safe files in the saved folders (unattended).")
        print("  schedule [on|off]     Run 'auto' every night (systemd timer).")
        print("  jellyfin              Connect Jellyfin so converted files show up at once.")
        print("  web                   Web interface: status, progress and settings.")
        print("  scan [path]           Scan file(s) or directory.")
        print("  inspect [file]        Full RPU structure inspection.")
        print("  convert [file|dir]    Convert files or directories.")
        print("  backup [file]         Create EL backup before conversion.")
        print("  restore [file]        Restore Profile 7 from backup.")
        print("  cleanup               Delete tool backups.")
        print("  update-check          Check for software updates.")
        print("  help                  Show full manual.")
        print()
        print(f"{MAGENTA}Run '{BOLD}dovi_convert help{RESET}{MAGENTA}' for all commands and options.{RESET}")
        print()

    @staticmethod
    def print_help() -> None:
        """Print detailed manual page."""
        help_text = f"""{BOLD}dovi_convert - Dolby Vision Profile 7 -> 8.1 Converter{RESET}

{BOLD}DESCRIPTION{RESET}
  This tool automates the conversion of Dolby Vision Profile 7 MKV files (UHD Blu-ray)
  into Profile 8.1. This ensures compatibility with devices that do not support the
  Enhancement Layer (Apple TV 4K, Shield, etc.), preventing fallback to HDR10.

{BOLD}THE CONVERSION{RESET}
  The conversion process strips the Enhancement Layer (EL) from the video while
  injecting the RPU (dynamic metadata) into the base layer. This creates a
  Profile 8.1 compatible file. All audio and subtitle tracks are preserved.

  {BOLD}Single File{RESET}: Convert individual files with full control.
  {BOLD}Batch Mode{RESET}: Recursively scans directories and batch-converts files.

{BOLD}MODES OF OPERATION{RESET}
  {BOLD}1. Standard Mode (Default){RESET}
     Pipes the video stream directly into the conversion tool.
     Fast, efficient, and requires zero temporary disk space.

  {BOLD}2. Safe Mode (--safe){RESET}
     Extracts the video track to a temporary file on disk, then converts.
     Slower, but robust against files with irregular timestamps or
     'Seamless Branching' structures (common on Disney/Marvel discs).
     The tool will automatically offer this mode if Standard conversion fails.

{BOLD}FILE SCANNING & ANALYSIS{RESET}
  {BOLD}Default Scan{RESET}
    When scanning MKV files, the tool first identifies the video format (HDR10,
    Dolby Vision Profile, etc.). For Profile 7 files with FEL, it analyzes the
    RPU metadata to distinguish between:
    1. {GREEN}Simple FEL / MEL{RESET}: No active brightness expansion detected. Likely safe to convert.
    2. {RED}Complex FEL{RESET}: Expands luminance beyond base layer. Conversion skipped.

  {BOLD}Inspection (Manual){RESET}
    For a definitive analysis, a dedicated inspection mode is available.
    It reads the entire file frame-by-frame to verify whether brightness
    expansion is present in the FEL. Use this to verify Simple FEL verdicts,
    or if you want absolute certainty.

{BOLD}AUTOMATIC BACKUPS{RESET}
  The tool automatically preserves your original file before any modification.
  It uses a specific naming convention to distinguish its backups from your own files.
  Backup File: {BLUE}[filename].mkv.bak.dovi_convert{RESET}

{BOLD}KNOWN LIMITATION: Single Video Track{RESET}
  The {BOLD}converted{RESET} file will contain exactly one video track (the main movie).
  Any secondary video streams (e.g., Picture-in-Picture commentary or Multi-Angle views)
  will be dropped because the conversion process isolates the main video track.

  {BOLD}No Risk of Data Loss:{RESET} Your original source file (containing all tracks)
  is automatically preserved as a backup. You can restore it if needed.

{BOLD}COMMANDS{RESET}

  {BOLD}setup [dir] [dir2] ...{RESET}
       First-time setup, made for Proxmox LXC / Debian / Ubuntu, but works anywhere.
       1. Shows the system (OS, container type, CPU) and which tools are installed.
       2. Installs missing tools (ffmpeg, mkvtoolnix, mediainfo via the package
          manager; dovi_tool from its GitHub releases if no package exists).
          Runs apt-get update first and works as root without sudo.
       3. Searches {', '.join(MEDIA_SEARCH_ROOTS)}
          for folders with MKV files and saves the ones you pick, so you
          never have to type the paths again (see --library and status).
          Pass folders to save exactly those instead of searching.
       Saved to: {BLUE}~/.config/dovi_convert/config.json{RESET}
       Override: DOVI_CONVERT_MEDIA_DIRS=/a:/b (colon separated).

       Options:
          {BOLD}-y, --yes{RESET}                 Install and save everything without asking.
          {BOLD}--skip-install{RESET}            Only check, don't install anything.

  {BOLD}status [dir] [dir2] ...{RESET}
       Shows how many percent of your Dolby Vision files are converted:
       Profile 8.1 files / (Profile 7 + Profile 8.1 files), plus a breakdown
       per folder and the change since the last check.
       Uses the saved media folders when no folder is given. Only reads the
       format with MediaInfo, so it is fast; results are cached per file.

       Options:
          {BOLD}-v, --verbose{RESET}             List the files that are still Profile 7.
          {BOLD}--refresh{RESET}                 Ignore the cache and re-read every file.
          {BOLD}--json{RESET}                    Print the result as JSON (for dashboards/scripts).

  {BOLD}auto [file ...]{RESET}
       Unattended conversion of the saved media folders (or only the given files),
       made for timers, cron and hooks. Repeat runs are cheap: files already known
       (from the cache) to be Profile 8.1, HDR10/SDR or Complex FEL are not opened.
       Never asks questions (like convert -y): converts MEL and safe files,
       skips Complex FEL and Simple FEL (unless --include-simple), skips files
       changed in the last {AUTO_SETTLE_MINUTES} minutes (still copying), and only runs once
       at a time. Prints the status afterwards.

       Options:
          {BOLD}-b, --backup{RESET}              Create EL backup (.dovi) before conversion.
          {BOLD}--delete{RESET}                  Delete the original after a successful conversion.
          {BOLD}--include-simple{RESET}          Also convert Simple FEL files.
          {BOLD}-t, --temp [path]{RESET}         Write temp files to a faster drive.

  {BOLD}web{RESET}
       Also takes POST /api/hook (key as ?key=, X-Api-Key or "Authorization: Bearer") with
       {{"path": "/mnt/media/.../film.mkv"}}, a Mediarium media-server Webhook (folders of
       a new import) or a Jellyfin Webhook plugin call (Item Added, Send All Properties)
       when the web page's "Ny film" mode is on: those files are converted 2 minutes later.
       Starts the web interface on port {WEB_DEFAULT_PORT}: percent converted, per-folder progress,
       the running conversion, recent activity and the run settings (when to run,
       backup type, Simple FEL), plus Start/Stop buttons. Prints a link with a login
       key; open it once per browser. Settings made there set up the schedule.

       Options:
          {BOLD}--port N{RESET}                  Port (default {WEB_DEFAULT_PORT}).
          {BOLD}--host ADDR{RESET}               Listen address (default 0.0.0.0, all).
          {BOLD}--install{RESET}                 Run it as a service that starts at boot (systemd).
          {BOLD}--uninstall{RESET}               Remove that service.
          {BOLD}--show-link{RESET}               Print the login link again.

  {BOLD}jellyfin{RESET}
       Connects a Jellyfin server. After every run that converted files, Jellyfin is
       told to re-read exactly those files (or does a library scan as a fallback),
       so they show up and play as Dolby Vision right away. Without options it shows
       and tests the connection. Backup files (.bak.dovi_convert, .dovi) are not
       media files, so Jellyfin ignores them.

       Options:
          {BOLD}--url URL{RESET}                 e.g. http://192.168.1.20:8096
          {BOLD}--api-key KEY{RESET}             From Jellyfin: Dashboard > API Keys.
          {BOLD}--path-map LOCAL=JELLYFIN{RESET} When Jellyfin sees the files at another path,
                                    e.g. /mnt/media=/media (comma separated for more).
          {BOLD}--off{RESET}                     Remove the connection.
       Environment: JELLYFIN_URL, JELLYFIN_API_KEY.

  {BOLD}schedule [on|off|show]{RESET}
       Runs 'auto' every night via a systemd timer ({SCHEDULE_UNIT}.timer).
       Needs root and systemd (Debian/Ubuntu LXC). Without systemd it prints a cron line.
       Options given to 'schedule on' (--backup, --delete, --include-simple, --temp)
       are passed on to 'auto'.

       Options:
          {BOLD}--time HH:MM{RESET}              Time of day. Default: 03:00.
          {BOLD}--every MIN{RESET}               Run every N minutes instead (e.g. 30), to pick up
                                    new files soon after they are copied in.

  {BOLD}scan [path] [path2] ...{RESET}
       Scan files or directories to identify format and conversion candidates.
       Detects HDR formats and analyzes Profile 7 files for FEL complexity.

       If no path is given, scans all MKV files in the current directory.

       Options:
          {BOLD}-r, --recursive [depth]{RESET}   Scan subdirectories. Default depth: 5.
          {BOLD}--candidates{RESET}              Show only conversion candidates (Profile 7).
          {BOLD}-L, --library{RESET}             Scan the saved media folders (see setup).
          {BOLD}--refresh{RESET}                 Re-analyze files even if a cached verdict exists.
       FEL verdicts are cached per file (path, size, modification time), so scanning
       the same files again is instant. Cache: ~/.cache/dovi_convert/scan_cache.json

  {BOLD}convert [file|dir] [file2|dir2] ...{RESET}
       Converts file(s) or directory contents to Profile 8.1.
       Skips 'Complex FEL' files to prevent data loss.
       The original file is NOT deleted; it is renamed to *.mkv.bak.dovi_convert.

       When files are specified: Converts them directly (inline mode).
       When directories are specified: Pre-scans all files, shows summary,
       then converts with confirmation (batch mode).

       Options:
          {BOLD}--hdr10{RESET}                   Convert to HDR10 instead of DoVi Profile 8.1.
                                    (Only available for single file conversions.)
          {BOLD}-b, --backup{RESET}              Create EL backup before conversion.
                                    Allows restoring to Profile 7 later.
          {BOLD}-f, --force{RESET}               Force convert 'Complex FEL' files.
          {BOLD}-t, --temp [path]{RESET}         Write temp files to a faster drive.
          {BOLD}-o, --output [path]{RESET}       Output directory for converted files.

       Additional options for directories:
          {BOLD}-r, --recursive [depth]{RESET}   Scan subdirectories. Default depth: 5.
          {BOLD}-L, --library{RESET}             Convert the saved media folders (see setup).
          {BOLD}-y, --yes{RESET}                 Skip prompts, skip Simple FEL files.
          {BOLD}-v, --verbose{RESET}             Show detailed per-file output (default is compact).
          {BOLD}--include-simple{RESET}          Allow auto-conversion of Simple FEL in Auto-Yes mode.
          {BOLD}--delete{RESET}                  Auto-delete backups after successful conversion.

  {BOLD}inspect [file]{RESET}
       Full frame-by-frame inspection of brightness metadata.
       Verifies whether the FEL contains active brightness expansion.
       Use this to verify Simple FEL verdicts, or if you want absolute certainty.

       Note: Reads entire file. Slower than the default scan.

       Options:
          {BOLD}-s, --safe{RESET}   Force Safe Mode (Disk Extraction fallback).

  {BOLD}backup [file]{RESET}
       Creates a compact backup of the Enhancement Layer (EL) before conversion.
       The backup archive ({BLUE}*.dovi{RESET}) is ~10-15% of the original file size.
       Use this to preserve restoration capability while freeing disk space.

       {BOLD}Single file only.{RESET} Use --backup with convert for batch operations.

       Options:
          {BOLD}-t, --temp [path]{RESET}     Write temp files to a faster drive.
          {BOLD}-o, --output [path]{RESET}   Output directory for the .dovi archive.

  {BOLD}restore [file]{RESET}
       Restores a Profile 7 FEL file from a P8.1 or HDR10 file + its .dovi backup.
       Output: {BLUE}[filename].restored.mkv{RESET}

       {BOLD}Single file only.{RESET} The backup archive must exist in the same directory
       as the input file, or be specified via --source.

       Options:
          {BOLD}--source [path]{RESET}       Path to the .dovi backup archive.
          {BOLD}-t, --temp [path]{RESET}     Write temp files to a faster drive.
          {BOLD}-o, --output [path]{RESET}   Output directory for the restored file.

  {BOLD}cleanup{RESET}
       Scans for and deletes {BLUE}*.mkv.bak.dovi_convert{RESET} files in the current directory.
       {BOLD}Safety Check:{RESET} Checks if 'Parent' MKV exists before deleting orphan backups.

       Options:
          {BOLD}-r, --recursive{RESET}   Recursive scan.
          {BOLD}-y, --yes{RESET}         Skip confirmation prompts.

  {BOLD}update-check{RESET}
       Checks if a newer version of dovi_convert is available.

{BOLD}OPTION DETAILS{RESET}

  {BOLD}-f, --force{RESET} (convert)
       {RED}Force Conversion.{RESET}
       Overrides the 'Complex FEL' detection. Use this if you want to convert
       a Complex FEL file despite the potential loss of brightness data.

  {BOLD}--include-simple{RESET} (convert)
       {MAGENTA}Auto-Include Simple FEL.{RESET}
       When using --yes (Auto-Yes), Simple FEL files are normally skipped to allow
       manual review. This flag includes them when converting directories.

  {BOLD}-s, --safe{RESET} (convert)
       {MAGENTA}Force Safe Mode (Extraction).{RESET}
       Forces extraction of the video track to disk before converting.
       This is the robust fallback method usually triggered automatically on error,
       but you can force it manually here for known problematic files.

  {BOLD}--delete{RESET} (convert)
       {RED}Auto-Delete Mode.{RESET}
       Automatically deletes the backup (Original Source) file immediately
       after a successful conversion and verification.
       Use this for large batches where you don't have disk space to store backups.

  {BOLD}-b, --backup{RESET} (convert)
       {CYAN}EL Backup Mode.{RESET}
       Creates a compact backup of the Enhancement Layer before conversion.
       The .dovi archive (~10-15% of original) allows restoring to Profile 7 later.
       Combine with --delete to free disk space while keeping restoration capability.

  {BOLD}--debug{RESET} (global)
       {MAGENTA}Debug Mode.{RESET}
       Generates a 'dovi_convert_debug.log' file in the current directory
       containing full ffmpeg/dovi_tool output. Essential for troubleshooting.

  {BOLD}-y, --yes{RESET} (convert, cleanup)
       {MAGENTA}Auto-Yes Mode.{RESET}
       Automatically answers 'Yes' to confirmation prompts.
       Simple FEL files are skipped unless --include-simple is also used.

  {BOLD}-t, --temp [path]{RESET} (convert)
       {MAGENTA}Temp Directory.{RESET}
       Write temporary files to a separate directory.
       Use this when source files are on slow storage (HDD, NAS).
       The temp directory should be on a fast drive (SSD/NVMe).

  {BOLD}-o, --output [path]{RESET} (convert)
       {MAGENTA}Output Directory.{RESET}
       Place converted files in specified directory.

       Files:       Placed directly in output directory.
       Directories: Basename of source preserved, subdirectories mirrored.

  {BOLD}--hdr10{RESET} (convert, files only)
       {MAGENTA}HDR10 Mode.{RESET}
       Converts to HDR10 (with HDR10+ metadata, if available in the source)
       instead of DoVi Profile 8.1. Read docs for use cases.

       Not available when converting directories.
"""
        # Use pager if available and stdout is a tty
        if shutil.which("less") and sys.stdout.isatty():
            try:
                proc = subprocess.Popen(
                    ["less", "-R"],
                    stdin=subprocess.PIPE,
                    text=True
                )
                proc.communicate(input=help_text)
                return
            except Exception:
                pass
        print(help_text)


# =============================================================================
# BACKUP MANAGER
# =============================================================================

class BackupManager:
    """Handles EL backup creation and restoration for Dolby Vision files."""

    ARCHIVE_EXTENSION = ".dovi"
    RESTORED_SUFFIX = ".restored"
    EL_FILENAME = "el.hevc"

    def __init__(self, app: 'DoviConvertApp'):
        self.app = app
        self.media = app.media
        self.config = app.config

    def _get_archive_path(self, filepath: Path) -> Path:
        """Determine archive output path based on config."""
        archive_name = filepath.stem + self.ARCHIVE_EXTENSION
        if self.config.output_dir:
            return self.config.output_dir / archive_name
        return filepath.parent / archive_name

    def _get_temp_path(self, filename: str, source_dir: Path) -> Path:
        """Get path for a temporary file, using --temp if specified, otherwise source directory."""
        if self.config.temp_dir:
            path = self.config.temp_dir / filename
        else:
            path = source_dir / filename
        self.app.temp_files.append(path)  # Register with app for Ctrl-C cleanup
        return path

    def locate_backup(self, filepath: Path) -> Optional[Path]:
        """Find .dovi archive for a given file.

        Search order:
        1. --source path if specified
        2. Same directory as the input file
        """
        # Check --source first
        if self.config.backup_source:
            source = Path(self.config.backup_source)
            if source.exists():
                return source
            return None

        # Check same directory
        archive_path = filepath.parent / (filepath.stem + self.ARCHIVE_EXTENSION)
        if archive_path.exists():
            return archive_path

        return None

    def verify_backup(self, archive_path: Path) -> Tuple[bool, str]:
        """Validate archive structure and contents.

        Returns (is_valid, error_message).
        """
        if not archive_path.exists():
            return False, f"Archive not found: {archive_path}"

        try:
            with tarfile.open(archive_path, "r") as tar:
                names = tar.getnames()
                if self.EL_FILENAME not in names:
                    return False, f"Archive missing required file: {self.EL_FILENAME}"
        except tarfile.TarError as e:
            return False, f"Invalid archive format: {e}"
        except Exception as e:
            return False, f"Failed to read archive: {e}"

        return True, ""

    def create_backup(self, filepath: Path) -> Tuple[int, Optional[Path], str]:
        """Extract EL and create .dovi archive.

        Args:
            filepath: Path to the Profile 7 MKV file

        Returns:
            (status, archive_path, error_message)
            status: 0=success, 1=error
        """
        archive_path = self._get_archive_path(filepath)

        # Check if archive already exists
        if archive_path.exists():
            return 1, None, f"Backup already exists: {archive_path}"

        # Temp file for EL extraction
        el_temp = self._get_temp_path(f"{filepath.stem}_el.hevc", filepath.parent)

        try:
            # Extract EL via ffmpeg | dovi_tool demux pipeline
            # ffmpeg extracts HEVC stream, dovi_tool extracts just the EL
            ffmpeg_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", str(filepath),
                "-map", "0:v:0",
                "-c:v", "copy",
                "-bsf:v", "hevc_mp4toannexb",
                "-f", "hevc", "-"
            ]

            dovi_cmd = ["dovi_tool", "demux", "--el-only", "-e", str(el_temp), "-"]

            if self.media.debug_mode:
                self.media.log(f"Backup: {' '.join(ffmpeg_cmd)} | {' '.join(dovi_cmd)}")

            ffmpeg_proc = subprocess.Popen(
                ffmpeg_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            self.app.active_procs.append(ffmpeg_proc)

            dovi_proc = subprocess.Popen(
                dovi_cmd,
                stdin=ffmpeg_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            self.app.active_procs.append(dovi_proc)

            # Allow ffmpeg to receive SIGPIPE
            ffmpeg_proc.stdout.close()

            _, dovi_stderr = dovi_proc.communicate()
            _, ffmpeg_stderr = ffmpeg_proc.communicate()

            self.app.active_procs.clear()

            # Check for user abort
            if ffmpeg_proc.returncode == -2 or dovi_proc.returncode == 130 or self.app.abort_requested:
                self.app._cleanup()
                return 130, None, "Aborted"

            if ffmpeg_proc.returncode != 0:
                stderr_text = ffmpeg_stderr.decode() if ffmpeg_stderr else ""
                self.app._cleanup()
                return 1, None, f"FFmpeg failed: {stderr_text}"

            if dovi_proc.returncode != 0:
                stderr_text = dovi_stderr.decode() if dovi_stderr else ""
                self.app._cleanup()
                return 1, None, f"dovi_tool demux failed: {stderr_text}"

            if not el_temp.exists() or el_temp.stat().st_size == 0:
                self.app._cleanup()
                return 1, None, "EL extraction produced empty output"

            # Package into uncompressed TAR
            try:
                with tarfile.open(archive_path, "w") as tar:
                    tar.add(el_temp, arcname=self.EL_FILENAME)
            except Exception as e:
                self.app._cleanup()
                return 1, None, f"Failed to create archive: {e}"

            self.app._cleanup()
            return 0, archive_path, ""

        except Exception as e:
            self.app._cleanup()
            return 1, None, f"Backup failed: {e}"

    def _has_dolby_vision(self, filepath: Path) -> bool:
        """Check if file has Dolby Vision metadata (P8.1) vs plain HDR10."""
        info = self.media.get_video_info(filepath)
        # P8.1 files have DoVi metadata, HDR10 does not
        return "Dolby Vision" in info.mi_info_string or "dvhe" in info.mi_info_string.lower()

    def restore_backup(self, filepath: Path) -> Tuple[int, Optional[Path], str]:
        """Restore Profile 7 from P8.1/HDR10 + .dovi archive.

        Args:
            filepath: Path to the P8.1 or HDR10 MKV file to restore

        Returns:
            (status, restored_path, error_message)
            status: 0=success, 1=error
        """
        # Locate backup
        archive_path = self.locate_backup(filepath)
        if not archive_path:
            search_loc = filepath.parent / (filepath.stem + self.ARCHIVE_EXTENSION)
            return 1, None, f"No backup found. Expected: {search_loc}"

        # Verify backup integrity
        is_valid, error = self.verify_backup(archive_path)
        if not is_valid:
            return 1, None, error

        # Determine output path
        restored_name = filepath.stem + self.RESTORED_SUFFIX + ".mkv"
        if self.config.output_dir:
            restored_path = self.config.output_dir / restored_name
        else:
            restored_path = filepath.parent / restored_name

        if restored_path.exists():
            return 1, None, f"Restored file already exists: {restored_path}"

        # Temp files (registered with app.temp_files via _get_temp_path for Ctrl-C cleanup)
        source_dir = filepath.parent
        bl_temp = self._get_temp_path(f"{filepath.stem}_bl.hevc", source_dir)
        bl_clean = self._get_temp_path(f"{filepath.stem}_bl_clean.hevc", source_dir)
        el_temp = self._get_temp_path(f"{filepath.stem}_el.hevc", source_dir)
        restored_hevc = self._get_temp_path(f"{filepath.stem}_restored.hevc", source_dir)

        try:
            # Step 1: Extract BL from current file
            ffmpeg_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(filepath),
                "-map", "0:v:0",
                "-c:v", "copy",
                "-bsf:v", "hevc_mp4toannexb",
                "-f", "hevc", str(bl_temp)
            ]

            if self.media.debug_mode:
                self.media.log(f"Restore BL extract: {' '.join(ffmpeg_cmd)}")

            proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.app.active_procs.append(proc)
            _, stderr = proc.communicate()
            if proc in self.app.active_procs:
                self.app.active_procs.remove(proc)

            if self.app.abort_requested:
                self.app._cleanup()
                return 130, None, "Aborted"

            if proc.returncode != 0:
                self.app._cleanup()
                return 1, None, f"Failed to extract base layer: {stderr.decode()}"

            # Step 2: Detect if P8.1 and sanitize BL
            has_dovi = self._has_dolby_vision(filepath)

            if has_dovi:
                # P8.1 has injected RPU that must be stripped
                dovi_remove_cmd = ["dovi_tool", "remove", str(bl_temp), "-o", str(bl_clean)]

                if self.media.debug_mode:
                    self.media.log(f"Restore RPU strip: {' '.join(dovi_remove_cmd)}")

                proc = subprocess.Popen(dovi_remove_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.app.active_procs.append(proc)
                _, stderr = proc.communicate()
                if proc in self.app.active_procs:
                    self.app.active_procs.remove(proc)

                if self.app.abort_requested:
                    self.app._cleanup()
                    return 130, None, "Aborted"

                if proc.returncode != 0:
                    self.app._cleanup()
                    return 1, None, f"Failed to strip RPU from base layer: {stderr.decode()}"
                # Delete original BL now that we have the cleaned version - saves ~48GB disk space
                try:
                    bl_temp.unlink()
                    if bl_temp in self.app.temp_files:
                        self.app.temp_files.remove(bl_temp)
                    if self.media.debug_mode:
                        self.media.log(f"Deleted intermediate file early: {bl_temp.name}")
                except Exception:
                    pass  # Non-fatal if deletion fails
                bl_for_mux = bl_clean
            else:
                # HDR10 - use BL directly
                bl_for_mux = bl_temp

            # Step 3: Unpack archive to get EL
            try:
                with tarfile.open(archive_path, "r") as tar:
                    # Extract el.hevc to temp location
                    member = tar.getmember(self.EL_FILENAME)
                    with tar.extractfile(member) as src:
                        with open(el_temp, "wb") as dst:
                            shutil.copyfileobj(src, dst, length=1 << 20)
            except Exception as e:
                self.app._cleanup()
                return 1, None, f"Failed to extract EL from archive: {e}"

            # Step 4: Verify frame counts match
            bl_frames = self.media.get_frame_count(filepath)
            # For EL, we trust it was created from the same source
            # A full verification would require parsing HEVC NAL units

            # Step 5: Rebuild FEL with dovi_tool mux
            mux_cmd = [
                "dovi_tool", "mux",
                "--bl", str(bl_for_mux),
                "--el", str(el_temp),
                "-o", str(restored_hevc)
            ]

            if self.media.debug_mode:
                self.media.log(f"Restore FEL mux: {' '.join(mux_cmd)}")

            proc = subprocess.Popen(mux_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.app.active_procs.append(proc)
            _, stderr = proc.communicate()
            if proc in self.app.active_procs:
                self.app.active_procs.remove(proc)

            if self.app.abort_requested:
                self.app._cleanup()
                return 130, None, "Aborted"

            if proc.returncode != 0:
                self.app._cleanup()
                return 1, None, f"Failed to rebuild FEL: {stderr.decode()}"

            # Step 6: Final mux with mkvmerge (video from restored, everything else from original)
            mkvmerge_cmd = ["mkvmerge", "-o", str(restored_path)]
            # Raw HEVC has no container timing: pass the frame rate like convert does
            fps = self.media.get_fps(filepath)
            try:
                if fps and float(fps) > 0:
                    mkvmerge_cmd += ["--default-duration", f"0:{fps}fps"]
            except ValueError:
                pass
            mkvmerge_cmd += [str(restored_hevc), "--no-video", str(filepath)]

            if self.media.debug_mode:
                self.media.log(f"Restore final mux: {' '.join(mkvmerge_cmd)}")

            proc = subprocess.Popen(mkvmerge_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.app.active_procs.append(proc)
            _, stderr = proc.communicate()
            if proc in self.app.active_procs:
                self.app.active_procs.remove(proc)

            if self.app.abort_requested:
                self.app._cleanup()
                return 130, None, "Aborted"

            if proc.returncode not in (0, 1):  # mkvmerge returns 1 for warnings
                self.app._cleanup()
                return 1, None, f"Failed to create restored MKV: {stderr.decode()}"

            # Verify restored file
            if not restored_path.exists() or restored_path.stat().st_size == 0:
                self.app._cleanup()
                return 1, None, "Restored file is empty or missing"

            # Verify frame count of restored file
            restored_frames = self.media.get_frame_count(restored_path)
            if bl_frames is not None and restored_frames is not None and abs(bl_frames - restored_frames) > 1:
                # Frame count mismatch - warn but don't fail
                print(f"\n{YELLOW}⚠ Warning: Frame count mismatch (original: {bl_frames}, restored: {restored_frames}){RESET}")
                print(f"  The restored file may have issues. Verify playback before deleting the original.")
                if self.media.debug_mode:
                    self.media.log(f"Frame count mismatch: original={bl_frames}, restored={restored_frames}")

            self.app._cleanup()
            return 0, restored_path, ""

        except Exception as e:
            self.app._cleanup()
            return 1, None, f"Restore failed: {e}"


# =============================================================================
# MAIN APPLICATION CLASS
# =============================================================================

class DoviConvertApp:
    """Main application controller."""
    
    def __init__(self, config: Config):
        self.config = config
        
        # Check for Native Windows (Not Supported)
        if os.name == 'nt':
            print(f"{RED}Error: Native Windows is not officially supported.{RESET}")
            print(f"       Please use {BOLD}WSL2 (Windows Subsystem for Linux){RESET} or {BOLD}Docker{RESET}.")
            sys.exit(1)
        
        self.media = MediaToolWrapper(debug_mode=config.debug_mode)
        self.batch_running = False
        self.abort_requested = False
        self.current_command: Optional[str] = None

        # Current file state
        self.video_info: Optional[VideoInfo] = None
        self.scan_result: Optional[ScanResult] = None
        self.dovi_status = ""
        self.action = ""
        
        # Temp files to cleanup
        self.temp_files: List[Path] = []

        # Active subprocesses for clean abort
        self.active_procs: List[subprocess.Popen] = []

        # Active spinner for clean abort
        self.active_spinner: Optional[Spinner] = None

        # Last failure reason (for compact batch mode error tracking)
        self.last_fail_reason: str = ""
        self.skip_reason: Optional[str] = None

        # Track backup archives created during session (for abort message)
        self.backup_archives_created: List[Path] = []

        self._backup_archive_path: Optional[Path] = None

        # (index, total) of the file being converted in a batch, for progress reporting
        self.progress_ctx: Optional[Tuple[int, int]] = None

        # Files converted in this run (for the Jellyfin library refresh)
        self.converted_paths: List[Path] = []

        # FEL analysis cache (created on first use)
        self.scan_cache: Optional['ScanCache'] = None

        # Setup signal handlers
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGTERM, self._handle_signal)
    
    def _handle_signal(self, signum: int, frame) -> None:
        """Handle interrupt signals."""
        self.abort_requested = True
        # Stop active spinner first to prevent output after our messages
        if self.active_spinner:
            self.active_spinner.stop()
            self.active_spinner = None
        # Terminate active subprocesses to unblock communicate()
        for proc in self.active_procs:
            try:
                proc.terminate()
            except Exception:
                pass
        for proc in self.active_procs:
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.active_procs.clear()
        self._cleanup()
        sys.stdout.write("\033[?25h")  # Ensure cursor visible
        # In batch mode, return to let the batch loop print its summary
        if self.batch_running:
            return

        # Context-appropriate interrupt messages
        cmd = self.current_command
        if cmd == "convert":
            print(f"\n{MAGENTA}[!] Process Interrupted by User.{RESET}")
            print(f"{MAGENTA}[!] Cleaning up temporary files... Done.{RESET}")
            print(f"{GREEN}[✓] Original Source file is safe and untouched.{RESET}")
            if self.backup_archives_created:
                if len(self.backup_archives_created) == 1:
                    print(f"{CYAN}[i] Backup preserved: {self.backup_archives_created[0].name}{RESET}")
                else:
                    print(f"{CYAN}[i] Backup(s) preserved: {len(self.backup_archives_created)} .dovi archive(s){RESET}")
        elif cmd == "backup":
            print(f"\nBackup cancelled.")
        elif cmd == "restore":
            print(f"\nRestore cancelled. Original file unchanged.")
        elif cmd == "scan":
            print(f"\nScan cancelled.")
        elif cmd == "inspect":
            print(f"\nInspect cancelled.")
        elif cmd == "cleanup":
            print(f"\nCleanup cancelled.")
        else:
            print(f"\nCancelled.")
        sys.exit(130)
    
    def _cleanup(self) -> None:
        """Clean up temporary files."""
        for tf in self.temp_files:
            try:
                if tf.exists():
                    tf.unlink()
            except Exception:
                pass
        self.temp_files.clear()

    def _cached_fel_complexity(self, filepath: Path) -> ScanResult:
        """check_fel_complexity with a per-file cache (path + size + mtime).

        Only definite verdicts are cached; failed analyses are retried next time.
        """
        if self.scan_cache is None:
            self.scan_cache = ScanCache(enabled=not self.config.refresh_cache)
        try:
            st = filepath.stat()
        except OSError:
            return self.check_fel_complexity(filepath)

        cached = self.scan_cache.get(filepath, st)
        if cached:
            return ScanResult(verdict=cached["verdict"], reason=cached["reason"])

        result = self.check_fel_complexity(filepath)
        failed = ("Insufficient data" in result.reason or "Extraction failed" in result.reason)
        if result.verdict in ("SAFE", "COMPLEX") and not failed and not self.abort_requested:
            self.scan_cache.put(filepath, st, result.verdict, result.reason)
            self.scan_cache.save()
        return result

    def check_fel_complexity(self, filepath: Path) -> ScanResult:
        """Analyze RPU to detect Complex FEL."""
        result = ScanResult()
        
        # 1. Determine probe points
        duration_ms = self.media.get_duration_ms(filepath)
        
        if duration_ms < 10000:
            timestamps = [0]
        else:
            dur_sec = duration_ms // 1000
            # Probe at 10 points (5% to 95%)
            timestamps = [
                int(dur_sec * 0.05), int(dur_sec * 0.15), int(dur_sec * 0.25),
                int(dur_sec * 0.35), int(dur_sec * 0.45), int(dur_sec * 0.55),
                int(dur_sec * 0.65), int(dur_sec * 0.75), int(dur_sec * 0.85),
                int(dur_sec * 0.95)
            ]
        
        # 2. Get base layer peak
        bl_peak, _ = self.media.get_bl_peak(filepath)
        threshold = bl_peak + 50
        
        if self.config.debug_mode:
            self.media.log(f"[Scan Debug] Base Layer Peak: {bl_peak} nits (Threshold: {threshold})")
        
        complex_signal = False
        probe_count = 0
        
        
        for t in timestamps:
            if self.abort_requested:
                break
            
            # Create temp files
            temp_hevc = filepath.parent / f"probe_{t}_{int(time.time())}_{os.getpid()}.hevc"
            temp_rpu = temp_hevc.with_suffix(".rpu")
            temp_json = temp_hevc.with_suffix(".json")
            
            self.temp_files.extend([temp_hevc, temp_rpu, temp_json])
            
            # Extract 1 second of HEVC
            ffmpeg_cmd = [
                "ffmpeg", "-y", "-v", "error" if not self.config.debug_mode else "info",
                "-analyzeduration", "100M", "-probesize", "100M",
                "-ss", str(t), "-i", str(filepath),
                "-map", "0:v:0", "-c:v", "copy", "-an", "-sn", "-dn",
                "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-t", "1",
                str(temp_hevc)
            ]
            
            try:
                result_proc = subprocess.run(
                    ffmpeg_cmd,
                    capture_output=True,
                    stdin=subprocess.DEVNULL
                )

            except Exception as e:
                if self.config.debug_mode:
                    self.media.log(f"probe ffmpeg exception @ {t}s: {e}")
                continue

            
            if not temp_hevc.exists() or temp_hevc.stat().st_size == 0:
                self._cleanup_probe_files([temp_hevc, temp_rpu, temp_json])
                continue
            
            # Extract RPU
            try:
                subprocess.run(
                    ["dovi_tool", "extract-rpu", str(temp_hevc), "-o", str(temp_rpu)],
                    capture_output=True
                )
            except Exception as e:
                if self.config.debug_mode:
                    self.media.log(f"probe dovi_tool extract-rpu exception: {e}")
            
            temp_hevc.unlink(missing_ok=True)
            
            if not temp_rpu.exists() or temp_rpu.stat().st_size == 0:
                self._cleanup_probe_files([temp_rpu, temp_json])
                continue
            
            # Export to JSON (use cwd + relative paths to avoid comma parsing issues)
            try:
                subprocess.run(
                    ["dovi_tool", "export", "-i", temp_rpu.name, "-d", f"all={temp_json.name}"],
                    capture_output=True,
                    cwd=filepath.parent
                )
            except Exception as e:
                if self.config.debug_mode:
                    self.media.log(f"probe dovi_tool export exception: {e}")
            
            temp_rpu.unlink(missing_ok=True)
            
            if not temp_json.exists() or temp_json.stat().st_size == 0:
                temp_json.unlink(missing_ok=True)
                continue
            
            probe_count += 1
            
            # Check for MEL
            try:
                json_content = temp_json.read_text()
                if '"el_type":"MEL"' in json_content:
                    result.verdict = "SAFE"
                    result.reason = "Minimal Enhancement Layer (MEL) Detected"
                    temp_json.unlink(missing_ok=True)
                    return result
                
                # Extract L1 max using simple parsing (no jq needed in Python)
                l1_max = self._extract_l1_max(json_content)
                
                if self.config.debug_mode:
                    self.media.log(f"[Scan Debug] Probe @ {t}s : L1 Raw={l1_max}")
                
                if l1_max is not None:
                    l1_nits = pq_to_nits(l1_max)
                    
                    if self.config.debug_mode:
                        self.media.log(f"[Scan Debug] Probe @ {t}s : L1={l1_max} -> {l1_nits} nits vs Threshold={threshold}")
                    
                    if l1_nits > threshold:
                        complex_signal = True
                        result.reason = f"Active Reconstruction (L1: {l1_nits} nits > BL: {bl_peak} nits @ {t}s)"
                        temp_json.unlink(missing_ok=True)
                        break
                        
            except Exception as e:
                if self.config.debug_mode:
                    self.media.log(f"[Scan Debug] Probe @ {t}s : Error parsing JSON: {e}")
            
            temp_json.unlink(missing_ok=True)
        
        if probe_count == 0:
            result.reason = "Extraction failed (No probes succeeded)"
            result.verdict = "COMPLEX"  # Default to Complex if we can't read it
            return result
        
        # Require at least 50% of probes to succeed for reliable verdict
        # (Only applies when we haven't already detected Complex - early break is fine)
        min_required = max(1, len(timestamps) // 2)
        if not complex_signal and probe_count < min_required:
            if self.config.debug_mode:
                self.media.log(f"Probe threshold not met: {probe_count}/{len(timestamps)} succeeded, {min_required} required")
            result.reason = f"Insufficient data ({probe_count}/{len(timestamps)} probes succeeded)"
            result.verdict = "COMPLEX"  # Default to Complex if data is unreliable
            return result
        
        if complex_signal:
            result.verdict = "COMPLEX"
        else:
            result.verdict = "SAFE"
            result.reason = "Static / Simple FEL (Safe to Convert)"
        
        return result
    
    def _extract_l1_max(self, json_content: str) -> Optional[int]:
        """Extract max L1 value from RPU JSON."""
        try:
            data = json.loads(json_content)
            max_vals = []
            
            find_l1_values(data, max_vals)
            return max(max_vals) if max_vals else None
        except Exception:
            return None

    def _extract_l1_stream(self, json_path: Path) -> List[int]:
        """
        Stream parser for RPU JSON. 
        Extracts 'max_pq' values line-by-line using low memory.
        """
        max_vals = []
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if "max_pq" in line:
                        # Expected format: "max_pq": 1234, or similar
                        # We use simple splitting to be robust against whitespace
                        try:
                            parts = line.split(":")
                            if len(parts) >= 2:
                                # Get the part after the colon, strip comma and whitespace
                                val_str = parts[1].strip().rstrip(",")
                                max_vals.append(int(val_str))
                        except (ValueError, IndexError):
                            continue
        except Exception:
            return []
        
        return max_vals

    
    def _cleanup_probe_files(self, files: List[Path]) -> None:
        """Clean up specific probe files."""
        for f in files:
            try:
                f.unlink(missing_ok=True)
            except Exception:
                pass
    
    def determine_action(self, filepath: Path) -> Tuple[str, str]:
        """Determine action based on video info and FEL analysis."""
        info = self.video_info
        if info is None:
            return (f"{RED}Error{RESET}", "ERROR")
        
        mi = info.mi_info_string
        
        if mi == "FILE_NOT_FOUND":
            return (f"{RED}File not found{RESET}", "ERROR")
        
        if mi == "NO_TRACK":
            return (f"{RED}No Video Track{RESET}", "SKIP")
        
        if mi == "MKVMERGE_FAIL":
            if info.mkvmerge_error:
                err_detail = info.mkvmerge_error.split('\n')[0][:60]
                return (f"{RED}mkvmerge: {err_detail}{RESET}", "ERROR")
            else:
                return (f"{RED}mkvmerge: failed (no details, use -debug){RESET}", "ERROR")

        if mi == "MEDIAINFO_FAIL":
            return (f"{RED}Error: MediaInfo failed (Check file inputs or installation){RESET}", "ERROR")

        if mi == "MEDIAINFO_WSL_LIMIT":
            return (f"{RED}Error: WSL limit reached. File path > 255 chars on Windows drive.{RESET}", "ERROR")
        
        # Decision matrix
        if "dvhe.07" in mi or "Profile 7" in mi:
            # Profile 7 detected - run FEL analysis
            self.scan_result = self._cached_fel_complexity(filepath)
            
            if self.scan_result.verdict == "COMPLEX":
                if "Insufficient data" in self.scan_result.reason or "Extraction failed" in self.scan_result.reason:
                    status = f"{RED}DV Profile 7 (Scan Failed){RESET}"
                    action = f"{RED}SKIP (error){RESET}"
                elif self.config.force_mode:
                    status = f"{RED}DV Profile 7 FEL (Complex){RESET}"
                    action = f"{RED}CONVERT (FORCED){RESET}"
                else:
                    status = f"{RED}DV Profile 7 FEL (Complex){RESET}"
                    action = f"{RED}SKIP{RESET}"
            elif self.scan_result.verdict == "SAFE":
                if "MEL" in self.scan_result.reason:
                    status = f"{GREEN}DV Profile 7 MEL (Safe){RESET}"
                    action = f"{GREEN}CONVERT{RESET}"
                else:
                    status = f"{BLUE}DV Profile 7 FEL (Simple){RESET}"
                    action = f"{BLUE}CONVERT*{RESET}"
            else:
                status = f"{MAGENTA}DV Profile 7 (Check Failed){RESET}"
                action = f"{MAGENTA}MANUAL CHECK{RESET}"
            
            return (status, action)
        
        elif "dvhe.08" in mi or "Profile 8" in mi:
            return (f"{DEFAULT}DV Profile 8.1{RESET}", "IGNORE")
        elif "dvhe.05" in mi or "Profile 5" in mi:
            return (f"{MAGENTA}DV Profile 5 (Stream){RESET}", "IGNORE")
        elif "Dolby Vision" in mi:
            return (f"{MAGENTA}DV Unknown Profile{RESET}", "IGNORE")
        else:
            # Granular HDR detection
            if "2094" in mi:
                return (f"{DEFAULT}HDR10+{RESET}", "IGNORE")
            elif "HLG" in mi or "Hybrid Log Gamma" in mi:
                return (f"{DEFAULT}HLG{RESET}", "IGNORE")
            elif "2086" in mi or "HDR10" in mi:
                return (f"{DEFAULT}HDR10{RESET}", "IGNORE")
            else:
                return (f"{DEFAULT}SDR{RESET}", "IGNORE")
    
    def analyze_file(self, filepath: Path) -> None:
        """Full analysis: get video info and determine action."""
        self.video_info = self.media.get_video_info(filepath)
        self.dovi_status, self.action = self.determine_action(filepath)

    
    def print_metrics(self, final_file: Path, frame_count: int, start_time: float, orig_size: int) -> None:
        """Print conversion metrics."""
        duration = int(time.time() - start_time)
        minutes = duration // 60
        seconds = duration % 60
        
        final_size = get_file_size(final_file)
        size_diff = orig_size - final_size
        if size_diff < 0:
            size_diff = 0
        
        orig_gb = human_size_gb(orig_size)
        final_gb = human_size_gb(final_size)
        
        # Dynamic unit for diff
        if size_diff >= 1073741824:
            diff_disp = f"{size_diff / 1024 / 1024 / 1024:.2f} GB"
        else:
            diff_disp = f"{size_diff / 1024 / 1024:.2f} MB"
        
        fps = frame_count // duration if duration > 0 else 0
        
        print("---------------------------------------------------")
        print(f"             {BOLD}CONVERSION METRICS{RESET}")
        print("---------------------------------------------------")
        print(f"Time Taken:    {minutes}m {seconds:02d}s")
        print(f"Orig Size:     {orig_gb}")
        print(f"Final Size:    {final_gb}")
        print(f"EL Discarded:  {diff_disp} (Space Saved)")
        print(f"Avg Speed:     {fps} fps")
        print("---------------------------------------------------")
    
    def convert_turbo(self, input_file: Path, output_file: Path) -> Tuple[int, str]:
        """Standard conversion using pipe mode. Returns (status, error_type)."""
        self._total_steps = 3
        spinner = Spinner("[1/3] Converting... ")
        self.active_spinner = spinner
        spinner.start()
        
        ffmpeg_stderr = b""
        dovi_stderr = b""
        
        try:
            # Create the pipe command
            ffmpeg_proc = subprocess.Popen(
                ["ffmpeg", "-y", "-v", "error", "-i", str(input_file),
                 "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            self.active_procs.append(ffmpeg_proc)

            # Choose dovi_tool command based on mode
            if self.config.hdr10_mode:
                dovi_cmd = ["dovi_tool", "remove", "-", "-o", str(output_file)]
            else:
                dovi_cmd = ["dovi_tool", "-m", "2", "convert", "--discard", "-", "-o", str(output_file)]

            dovi_proc = subprocess.Popen(
                dovi_cmd,
                stdin=ffmpeg_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            self.active_procs.append(dovi_proc)

            # Allow ffmpeg_proc to receive SIGPIPE
            ffmpeg_proc.stdout.close()

            _, dovi_stderr = dovi_proc.communicate()
            _, ffmpeg_stderr = ffmpeg_proc.communicate()

            ffmpeg_status = ffmpeg_proc.returncode
            dovi_status = dovi_proc.returncode

        except Exception as e:
            self.active_procs.clear()
            spinner.stop()
            self.active_spinner = None
            return (1, "UNKNOWN")

        self.active_procs.clear()

        spinner.stop()
        self.active_spinner = None
        
        # Check BOTH return codes - critical for catching hidden pipe errors
        if ffmpeg_status != 0:
            # ffmpeg failed - the data sent to dovi_tool may be incomplete/corrupt
            output_file.unlink(missing_ok=True)
            if self.config.debug_mode:
                self.media.log(f"ffmpeg failed with code {ffmpeg_status}: {ffmpeg_stderr.decode()}")
            
            stderr_text = ffmpeg_stderr.decode() if ffmpeg_stderr else ""
            if any(err in stderr_text for err in ["No space left on device", "Permission denied", "Read-only file system"]):
                print(stderr_text)
                return (1, "CRITICAL")
            
            # Treat any ffmpeg failure as a stream error
            return (1, "STREAM_ERROR")
        
        if dovi_status == 0:
            print(f"\r\033[K[1/3] Converting... Done.")
            return (0, "")
        
        # Check for user abort
        if dovi_status == 130 or self.abort_requested:
            output_file.unlink(missing_ok=True)
            return (130, "")
        
        output_file.unlink(missing_ok=True)
        
        # Error classification from dovi_tool
        stderr_text = dovi_stderr.decode() if dovi_stderr else ""
        
        if self.config.debug_mode:
            self.media.log(f"dovi_tool error (code {dovi_status}): {stderr_text or '(empty)'}")
        
        if any(err in stderr_text for err in ["No space left on device", "Permission denied", "Read-only file system"]):
            print(stderr_text)
            return (1, "CRITICAL")
        
        if any(err in stderr_text for err in ["Invalid data", "Invalid NAL unit", "conversion failed", "Error splitting"]):
            return (1, "STREAM_ERROR")
        
        print(stderr_text)
        return (1, "UNKNOWN")
    
    def convert_legacy(self, input_file: Path, output_file: Path) -> int:
        """Safe mode conversion using disk extraction."""
        self._total_steps = 4
        raw_temp = input_file.with_suffix(".raw.hevc")
        self.temp_files.append(raw_temp)

        if self.video_info is None or self.video_info.track_id is None:
            return 1

        # Extraction step
        spinner = Spinner("[1/4] Extracting... ")
        self.active_spinner = spinner
        spinner.start()

        ret, _, _ = self.media.run_logged(
            ["mkvextract", str(input_file), "tracks", f"{self.video_info.track_id}:{raw_temp}"]
        )
        spinner.stop()
        self.active_spinner = None

        if ret == 130 or self.abort_requested:
            return 130
        if ret != 0:
            return 1

        print(f"\r\033[K[1/4] Extracting... Done.")

        # Conversion step
        spinner = Spinner("[2/4] Converting... ")
        self.active_spinner = spinner
        spinner.start()

        # Choose dovi_tool command based on mode
        if self.config.hdr10_mode:
            dovi_cmd = ["dovi_tool", "remove", str(raw_temp), "-o", str(output_file)]
        else:
            dovi_cmd = ["dovi_tool", "-m", "2", "convert", "--discard", str(raw_temp), "-o", str(output_file)]

        ret, _, _ = self.media.run_logged(dovi_cmd)
        spinner.stop()
        self.active_spinner = None
        
        raw_temp.unlink(missing_ok=True)
        
        if ret == 0:
            print(f"\r\033[K[2/4] Converting... Done.")

        if ret == 130:
            return 130
        return ret

    def _convert_validate(self, filepath: Path, mode: str) -> Optional[int]:
        """Validate if file is ready for conversion. Returns return_code if should stop, None if ok."""
        if not filepath.exists():
            print(f"File not found: {filepath}")
            return 1
        
        self.analyze_file(filepath)
        
        # Safety check: Complex FEL
        if self.scan_result and self.scan_result.verdict == "COMPLEX":
            if self.config.force_mode:
                print(f"{RED}Complex FEL detected. Force Mode enabled. Proceeding...{RESET}")
            else:
                if mode == "auto":
                    return 2
                print(f"{RED}Error: Complex FEL detected (not safe to convert. Use -force to override).{RESET}")
                self.skip_reason = "Complex FEL (not safe to convert)"
                return 1
        
        # Simple FEL Advisory (skip in batch mode - already handled in pre-flight)
        if "FEL (Simple)" in self.dovi_status and mode == "manual":
            if self.config.include_simple:
                print(f"{BLUE}[i] Simple-FEL: Explicitly included (--include-simple).{RESET}")
            elif self.config.auto_yes:
                # Safety first: --yes without --include-simple skips Simple FEL
                print(f"{MAGENTA}[!] Simple FEL detected. Skipping (--yes without --include-simple).{RESET}")
                self.skip_reason = "Simple FEL (needs --include-simple)"
                return 1
            else:
                print(f"{MAGENTA}[!] WARNING: This is a 'Simple FEL' file.{RESET}")
                print("    Scan found no active brightness expansion.")
                print("    Use -inspect for a full RPU analysis if in doubt.")
                try:
                    reply = input("Proceed with conversion? (y/N) ").strip().lower()
                except EOFError:
                    reply = "n"
                if reply != "y":
                    print("Conversion cancelled.")
                    self.skip_reason = "Simple FEL: not confirmed"
                    return 1
        
        # Check if not Profile 7
        if self.action in ("IGNORE", "SKIP") or "CONVERT" not in self.action:
            if mode == "auto":
                return 2
            print(f"{RED}Error: Input file is not a Dolby Vision Profile 7 file.{RESET}")
            return 1
            
        return None

    def _convert_setup_paths(self, filepath: Path, batch_source_dir: Optional[Path] = None) -> Optional[Tuple[Path, Path, Path, Path]]:
        """Setup paths. Returns (conv_hevc, temp_mkv, backup_mkv, final_output_path) or None on error."""
        base_name = filepath.stem
        
        # Choose suffix based on conversion mode
        suffix = "hdr10" if self.config.hdr10_mode else "p81"
        
        # Use temp_dir for intermediate files if specified, otherwise use source directory
        # Route conv_hevc to temp_dir if specified (Design B: only HEVC goes to temp)
        if self.config.temp_dir:
            conv_hevc = self.config.temp_dir / f"{base_name}.{suffix}.hevc"
        else:
            conv_hevc = filepath.with_name(f"{base_name}.{suffix}.hevc")
        
        # temp_mkv uses .tmp extension to prevent automation retrigger
        # Always stays in source directory for efficient I/O
        temp_mkv = filepath.with_name(f"{base_name}.{suffix}.tmp")
        backup_mkv = filepath.with_suffix(".mkv.bak.dovi_convert")
        
        # Calculate final output path
        if self.config.output_dir:
            if batch_source_dir:
                # Batch mode: preserve basename and subdirectory structure
                batch_basename = batch_source_dir.name
                rel_path = filepath.relative_to(batch_source_dir)
                final_output_path = self.config.output_dir / batch_basename / rel_path
            else:
                # Convert mode: place directly in output directory
                final_output_path = self.config.output_dir / f"{base_name}.mkv"
            
            # Ensure output subdirectories exist
            final_output_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            # No -o flag: output in source directory (standard behavior)
            final_output_path = filepath
        
        self.temp_files.extend([conv_hevc, temp_mkv])
        
        if backup_mkv.exists():
            print(f"{RED}Skipping: Backup file already exists.{RESET}")
            return None
            
        return conv_hevc, temp_mkv, backup_mkv, final_output_path

    def _convert_perform_conversion(self, filepath: Path, conv_hevc: Path) -> int:
        """Run the actual conversion. Returns 0=success, 1=fail, 130=abort."""
        if self.config.safe_mode:
            if self.convert_legacy(filepath, conv_hevc) != 0:
                if self.abort_requested:
                    return 130
                self.last_fail_reason = "Safe mode extraction failed"
                print(f"{RED}Safe Mode Failed.{RESET}")
                return 1
            return 0
        else:
            turbo_res, fail_reason = self.convert_turbo(filepath, conv_hevc)

            if turbo_res == 0:
                return 0
            elif turbo_res == 130 or self.abort_requested:
                return 130
            else:
                print(f"{RED}Standard Mode Failed.{RESET}")

                if fail_reason == "CRITICAL":
                    self.last_fail_reason = "Disk full or permission denied"
                    print(f"{RED}CRITICAL ERROR: Disk Full or Permission Denied.{RESET}")
                    return 1
                elif fail_reason == "STREAM_ERROR":
                    self.last_fail_reason = "Stream/timestamp error (likely seamless branching)"
                    print(f"{MAGENTA}Reason: Stream/Timestamp Error (Likely Seamless Branching).{RESET}")
                else:
                    self.last_fail_reason = "Unknown conversion error"

                if self.batch_running:
                    print(f"{MAGENTA}Batch Mode: Skipping file. Retry manually with -safe.{RESET}")
                    return 1
                else:
                    print(f"{MAGENTA}Suggestion: This file may require Safe Mode (Disk Extraction).{RESET}")
                    try:
                        reply = input("Retry with Safe Mode? (Y/n) ").strip().lower()
                    except EOFError:
                        reply = "n"
                    if reply == "n":
                        return 1

                    print("[Retry] ", end="")
                    if self.convert_legacy(filepath, conv_hevc) != 0:
                        if self.abort_requested:
                            return 130
                        self.last_fail_reason = "Safe mode fallback also failed"
                        print(f"{RED}Safe Mode also failed.{RESET}")
                        return 1
                    return 0

    def _convert_mux(self, filepath: Path, conv_hevc: Path, temp_mkv: Path, fps_orig: str, total_steps: int = 3) -> int:
        """Mux the new file. Returns 0=success, 1=fail, 130=abort."""
        mux_args = ["-o", str(temp_mkv)]
        
        if self.video_info and self.video_info.delay != 0:
            mux_args.extend(["--sync", f"0:{self.video_info.delay}"])
        
        mux_args.extend(["--default-duration", f"0:{fps_orig}fps"])
        mux_args.extend(["--language", f"0:{self.video_info.language if self.video_info else 'und'}"])
        
        if self.video_info and self.video_info.name:
            mux_args.extend(["--track-name", f"0:{self.video_info.name}"])
        
        mux_args.append(str(conv_hevc))
        mux_args.extend(["--no-video", str(filepath)])
        
        mux_step = total_steps - 1
        spinner = Spinner(f"[{mux_step}/{total_steps}] Muxing (Cloning Metadata + {fps_orig}fps)... ")
        self.active_spinner = spinner
        spinner.start()

        ret, _, _ = self.media.run_logged(["mkvmerge"] + mux_args)
        spinner.stop()
        self.active_spinner = None

        if ret == 130 or self.abort_requested:
            return 130
        if ret != 0:
            self.last_fail_reason = "Mux failed"
            print(f"{RED}Mux Failed.{RESET}")
            return 1

        print(f"\r\033[K[{mux_step}/{total_steps}] Muxing (Cloning Metadata + {fps_orig}fps)... Done.")
        return 0

    def _convert_finalize(self, filepath: Path, temp_mkv: Path, backup_mkv: Path, conv_hevc: Path, start_time: float, orig_size: int, final_output_path: Path, total_steps: int = 3) -> int:
        """Verify, swap and print metrics. Returns 0=success, 1=fail."""
        # Step 4: Verification
        print(f"[{total_steps}/{total_steps}] Verifying... ", end="", flush=True)

        frames_orig = self.media.get_frame_count(filepath)
        frames_new = self.media.get_frame_count(temp_mkv)

        if frames_orig is None or frames_new is None:
            print(f"\r\033[K[{total_steps}/{total_steps}] Verifying... {YELLOW}Skipped{RESET} (see warning above)")
        elif frames_orig != frames_new:
            # DVY-33: Smart Verification Fallback
            # MediaInfo metadata in the source might be wrong (e.g. Avatar.mkv).
            # We run a slow but accurate ffprobe stream count on the ORIGINAL file to double-check.
            print(f"\r\033[K[{total_steps}/{total_steps}] Verifying... {MAGENTA}Metadata Mismatch ({frames_orig} vs {frames_new}). Checking Stream...{RESET}")

            ff_orig = self.media.get_frame_count_ffprobe(filepath)

            if ff_orig == frames_new:
                 print(f"\r\033[K[{total_steps}/{total_steps}] Verifying... {GREEN}Success!{RESET} (Source Metadata was incorrect)")
                 if self.config.debug_mode:
                     self.media.log(f"Frame verification mismatch resolved: MI_Orig={frames_orig}, FF_Orig={ff_orig}, New={frames_new}")
            else:
                self.last_fail_reason = f"Frame mismatch (expected {ff_orig}, got {frames_new})"
                print(f"\r\033[K[{total_steps}/{total_steps}] Verifying... {RED}FAIL: Frame mismatch!{RESET} (Stream Verified: {ff_orig} vs {frames_new})")
                return 1
        else:
            print(f"\r\033[K[{total_steps}/{total_steps}] Verifying... {GREEN}Success!{RESET}")
        
        # Step 4b: Playback compatibility (what Jellyfin/Plex/players look at)
        playback_problem = self._verify_playback(filepath, temp_mkv)
        if playback_problem:
            self.last_fail_reason = f"Playback check failed: {playback_problem}"
            print(f"{RED}Playback check failed:{RESET} {playback_problem}")
            print("The original file was left untouched.")
            return 1

        # Print metrics
        self.print_metrics(temp_mkv, frames_new or 0, start_time, orig_size)
        
        # Step 5: Create backup and move output
        try:
            filepath.rename(backup_mkv)
        except OSError as e:
            print(f"{RED}Error: Could not rename original file to backup: {e}{RESET}")
            return 1

        self.last_output_path = final_output_path
        if final_output_path == filepath:
            # No -o flag: rename .tmp to .mkv in same directory
            try:
                temp_mkv.rename(filepath)
            except OSError as e:
                print(f"{RED}Error: Could not place converted file: {e}{RESET}")
                try:
                    backup_mkv.rename(filepath)
                    print(f"Original restored successfully.")
                except OSError:
                    print(f"Could not restore original — it is saved as: {BLUE}{backup_mkv}{RESET}")
                return 1
        else:
            # With -o: move to destination and rename .tmp to .mkv
            spinner = Spinner("Moving to output directory... ")
            self.active_spinner = spinner
            spinner.start()
            try:
                shutil.move(str(temp_mkv), str(final_output_path))
            except OSError as e:
                spinner.stop()
                self.active_spinner = None
                print(f"\r\033[K{RED}Error: Could not move converted file to output directory: {e}{RESET}")
                try:
                    backup_mkv.rename(filepath)
                    print(f"Original restored successfully.")
                except OSError:
                    print(f"Could not restore original — it is saved as: {BLUE}{backup_mkv}{RESET}")
                return 1
            spinner.stop()
            self.active_spinner = None
            print(f"\r\033[KMoving to output directory... Done.")
            print(f"Output saved to: {BLUE}{final_output_path}{RESET}")
        
        if self.config.delete_backup:
            backup_mkv.unlink()
            print(f"{MAGENTA}Original Source deleted (--delete active).{RESET}")
        else:
            print(f"Original Source saved as: {BLUE}{backup_mkv}{RESET}")

        # Show EL backup location if --backup was used
        if self._backup_archive_path:
            print(f"Enhancement Layer backed up as: {CYAN}{self._backup_archive_path}{RESET}")
            self._backup_archive_path = None  # Reset for next conversion

        conv_hevc.unlink(missing_ok=True)
        self.converted_paths.append(final_output_path)
        return 0

    def _track_summary(self, filepath: Path) -> Optional[Dict[str, int]]:
        """Count tracks per type with mkvmerge (None if it can't be read)."""
        try:
            result = subprocess.run(["mkvmerge", "-J", str(filepath)], capture_output=True, text=True, timeout=120)
            data = json.loads(result.stdout)
        except Exception:
            return None
        counts: Dict[str, int] = {}
        for track in data.get("tracks", []):
            counts[track.get("type", "?")] = counts.get(track.get("type", "?"), 0) + 1
        counts["chapters"] = sum(c.get("num_entries", 0) for c in data.get("chapters", []))
        return counts

    def _verify_playback(self, original: Path, converted: Path) -> Optional[str]:
        """Check that the new file is what media servers expect. Returns a problem or None.

        - The video is detected as Dolby Vision Profile 8.1 (or HDR10 in --hdr10 mode),
          so Jellyfin/Plex show and play it as Dolby Vision, with HDR10 fallback.
        - Every audio and subtitle track and the chapters are still there.
        """
        category = self.media.get_hdr_category(converted)
        expected = "hdr" if self.config.hdr10_mode else "p8"
        if category != expected:
            wanted = "HDR10" if expected == "hdr" else "Dolby Vision Profile 8.1"
            return f"new file is not detected as {wanted} (got: {category})"

        before = self._track_summary(original)
        after = self._track_summary(converted)
        if before is None or after is None:
            return None  # can't compare; frame check already passed
        for kind in ("audio", "subtitles", "chapters"):
            if after.get(kind, 0) < before.get(kind, 0):
                return f"{kind} missing ({before.get(kind, 0)} before, {after.get(kind, 0)} after)"
        if after.get("video", 0) < 1:
            return "no video track in the new file"
        return None

    def _check_free_space(self, filepath: Path) -> Optional[str]:
        """Return a message if the file systems involved lack room for this conversion.

        Conversion writes the video stream (HEVC, at most the file size) to the temp
        dir or source folder, and the new MKV (about the file size) to the source folder,
        then to --output if given. The original stays as backup unless --delete.
        """
        try:
            size = filepath.stat().st_size
        except OSError:
            return None
        hevc_dir = self.config.temp_dir or filepath.parent
        needs: Dict[int, Tuple[Path, int]] = {}

        def add(folder: Path, amount: int) -> None:
            try:
                dev = folder.stat().st_dev
            except OSError:
                return
            prev = needs.get(dev, (folder, 0))
            needs[dev] = (prev[0], prev[1] + amount)

        add(hevc_dir, size)
        add(filepath.parent, int(size * 1.05))
        if self.config.output_dir:
            add(self.config.output_dir, int(size * 1.05))

        for folder, amount in needs.values():
            try:
                free = shutil.disk_usage(folder).free
            except OSError:
                continue
            if free < amount + FREE_SPACE_MARGIN:
                return (f"{folder} has {human_size_gb(free)} free, needs about "
                        f"{human_size_gb(amount + FREE_SPACE_MARGIN)}.")
        return None

    def cmd_convert(self, filepath: Path, mode: str = "manual", batch_source_dir: Optional[Path] = None) -> int:
        """Convert a single file. Returns 0=success, 1=error, 2=skip, 130=abort.

        Also publishes progress and an activity entry for the web interface.
        """
        idx, total = self.progress_ctx or (1, 1)
        self._progress_base = {"file": str(filepath), "name": filepath.name, "index": idx,
                               "total": total, "started": int(time.time()), "pid": os.getpid()}
        Activity.set_progress(self._progress_base)
        res = 130
        self.skip_reason = None
        try:
            res = self._cmd_convert(filepath, mode, batch_source_dir)
        finally:
            Activity.set_progress(None)
            if res == 0:
                Activity.log("converted", filepath)
            elif res == 1 and getattr(self, "skip_reason", None):
                # Refused or declined on purpose: not a failure.
                Activity.log("skipped", filepath, self.skip_reason)
            elif res == 1:
                Activity.log("failed", filepath, self.last_fail_reason)
            elif res == 2:
                Activity.log("skipped", filepath, self.last_fail_reason)
            self.progress_ctx = None
        return res

    def _set_phase(self, phase: str, step: int, steps: int) -> None:
        """Tell the web interface which step of the current file is running."""
        base = getattr(self, "_progress_base", None)
        if base:
            Activity.set_progress(dict(base, phase=phase, step=step, steps=steps))

    def _cmd_convert(self, filepath: Path, mode: str = "manual", batch_source_dir: Optional[Path] = None) -> int:
        """Convert a single file (see cmd_convert)."""

        # 1. Validation
        res = self._convert_validate(filepath, mode)
        if res is not None:
            return res

        # 1a. Free space check (a NAS that fills up mid-conversion leaves half-written files)
        space_problem = self._check_free_space(filepath)
        if space_problem:
            self.last_fail_reason = "Not enough free space"
            print(f"{RED}Skipping: not enough free space.{RESET} {space_problem}")
            return 1

        # Only print Processing line in manual mode (batch mode already announces the file)
        if mode == "manual":
            print(f"{BOLD}Processing:{RESET} {filepath}")

        # 1b. Create EL backup if --backup flag is set
        self._backup_archive_path = None  # Reset for this conversion
        phase_steps = 3
        if self.config.create_backup:
            phase_steps = 4
            self._set_phase("backup", 1, phase_steps)
            backup_mgr = BackupManager(self)
            archive_path = backup_mgr._get_archive_path(filepath)

            if archive_path.exists():
                self._backup_archive_path = archive_path  # Track for final output
                self.backup_archives_created.append(archive_path)  # Track for abort message
                if mode == "manual" or self.config.verbose_mode:
                    print(f"  {BLUE}Backup already exists:{RESET} {archive_path.name}")
            else:
                if mode == "manual" or self.config.verbose_mode:
                    spinner = Spinner("Creating EL backup... ")
                    spinner.start()

                status, archive_path, error = backup_mgr.create_backup(filepath)

                if mode == "manual" or self.config.verbose_mode:
                    spinner.stop()

                if status == 130:
                    return 130  # User abort

                if status != 0:
                    if mode == "manual" or self.config.verbose_mode:
                        print(f"\r\033[K{RED}Backup failed:{RESET} {error}")
                    return 1

                self._backup_archive_path = archive_path  # Track for final output
                self.backup_archives_created.append(archive_path)  # Track for abort message

                if mode == "manual" or self.config.verbose_mode:
                    archive_size = get_file_size(archive_path)
                    print(f"\r\033[KCreating EL backup... Done. ({human_size_gb(archive_size)})")
        
        # 2. Setup (Get FPS and paths)
        fps_orig = self.media.get_fps(filepath)
        if not fps_orig:
            print(f"{RED}Error: Could not detect Frame Rate.{RESET}")
            return 1
            
        paths = self._convert_setup_paths(filepath, batch_source_dir)
        if not paths:
            return 1
        conv_hevc, temp_mkv, backup_mkv, final_output_path = paths
        
        # Initialize metrics
        start_time = time.time()
        orig_size = get_file_size(filepath)
        
        # 3. Conversion
        try:
            self._set_phase("convert", phase_steps - 2, phase_steps)
            res = self._convert_perform_conversion(filepath, conv_hevc)
            if res != 0:
                return res
                
            # 4. Muxing
            total_steps = getattr(self, '_total_steps', 3)
            self._set_phase("mux", phase_steps - 1, phase_steps)
            res = self._convert_mux(filepath, conv_hevc, temp_mkv, fps_orig, total_steps)
            if res != 0:
                return res
            self._set_phase("verify", phase_steps, phase_steps)

            # 5. Finalize
            return self._convert_finalize(filepath, temp_mkv, backup_mkv, conv_hevc, start_time, orig_size, final_output_path, total_steps)
            
        finally:
            # Critical Cleanup: Ensures temp files are deleted even if we return early (e.g. Frame Mismatch)
            self._cleanup()
    
    def cmd_check_single(self, filepath: Path) -> None:
        """Scan and report on a single file."""
        self.analyze_file(filepath)
        
        if self.video_info and self.video_info.mi_info_string == "FILE_NOT_FOUND":
            print(f"{RED}Error: File '{filepath}' not found.{RESET}")
            return
        
        delay_ms = (self.video_info.delay // 1000000) if self.video_info else 0
        name = filepath.name
        
        print("---------------------------------------------------")
        print(f"{BOLD}File:{RESET}   {name}")
        print(f"{BOLD}Status:{RESET} {self.dovi_status}")
        print(f"{BOLD}Action:{RESET} {self.action}")
        print("---------------------------------------------------")
        
        # Simple FEL Advisory
        if "FEL (Simple)" in self.dovi_status:
            print()
            self._print_simple_fel_advisory()
    
    def cmd_check_all(self, max_depth: int = 1, files: List[Path] = None) -> None:
        """Scan all MKV files in directory or provided list."""
        if files:
            location = f"{len(files)} file(s)"
        elif max_depth > 1:
            location = f"recursively ({max_depth} levels deep)"
        else:
            location = "in current directory"
        
        print(f"{BLUE}Running Scanning {location}...{RESET}")
        
        # Use provided files or find them
        mkv_files = files if files else self._find_mkv_files(max_depth)
        
        # DVY-35: Early return if no files found
        if not mkv_files:
            print("No MKV files found.")
            return
        
        filename_width = 50
        format_width = 36

        # Print table header
        print(f"{'Filename':<{filename_width}} {'Format':<{format_width}} Action")
        print("-" * 96)
        
        simple_count = 0
        candidate_count = 0
        filtered_count = 0
        candidates_only = self.config.candidates_only
        
        # Only show directory headers if multiple directories
        unique_dirs = len(set(f.parent for f in mkv_files))
        show_headers = unique_dirs > 1
        current_directory = None
        
        for mkv_file in mkv_files:
            self.analyze_file(mkv_file)
            
            # DVY-46: Filter for candidates only
            is_candidate = "CONVERT" in self.action
            if candidates_only and not is_candidate:
                filtered_count += 1
                continue
            
            if is_candidate:
                candidate_count += 1
            
            # Directory header for grouping (only if multiple directories)
            if show_headers and mkv_file.parent != current_directory:
                if current_directory is not None:
                    print()  # Blank line between directories
                print(f"{BOLD}DIRECTORY: {mkv_file.parent}{RESET}")
                current_directory = mkv_file.parent
            
            name = mkv_file.name
            if len(name) > filename_width:
                name = name[: filename_width - 3] + "..."
            
            if "FEL (Simple)" in self.dovi_status:
                simple_count += 1
            
            status_visible_len = len(ANSI_ESCAPE_RE.sub("", self.dovi_status))
            status_padding = max(0, format_width - status_visible_len)
            print(f"{name:<{filename_width}} {self.dovi_status}{' ' * status_padding} {self.action}")

        # DVY-46: Summary for candidates-only mode
        if candidates_only:
            if candidate_count == 0:
                print("\nNo conversion candidates found.")
            else:
                print(f"\nShowing {candidate_count} candidate(s). {filtered_count} file(s) filtered.")
        
        # Conditional Advisory
        if simple_count > 0:
            print()
            self._print_simple_fel_advisory()
    
    def _print_simple_fel_advisory(self) -> None:
        """Print the Simple FEL advisory block."""
        print("=" * 96)
        print(f"{RED}*{RESET}{BOLD}ADVISORY: UNDERSTANDING 'SIMPLE' (BLUE) VERDICTS{RESET}")
        print("-" * 96)
        print(f"{BOLD}What is 'Simple FEL'?{RESET}")
        print("It means the scan detected no active brightness expansion over the Base Layer. This")
        print("suggests the file is likely safe to convert. But:")
        print()
        print(f"{BOLD}How accurate is the scan?{RESET}")
        print("The script takes 10 samples at different timestamps of the video to analyze peak brightness in")
        print("the FEL. While this is statistically accurate enough to determine whether the FEL expands luminance")
        print("over the Base Layer, it can't guarantee a definitive result. If accurate preservation is paramount")
        print("for a specific file, please verify it with -inspect before converting.")
        print("=" * 96)
    
    def _find_mkv_files(self, max_depth: int, paths: List[Path] = None) -> List[Path]:
        """
        Find MKV files up to max_depth.
        If paths provided, search those. Otherwise search current directory.
        """
        files = []
        
        # Default to current directory if no paths specified
        search_dirs = paths if paths else [Path.cwd()]
        
        for search_path in search_dirs:
            if search_path.is_file():
                # Direct file - include if it's an MKV
                if search_path.suffix.lower() == ".mkv" and not search_path.name.startswith("._"):
                    files.append(search_path)
            elif search_path.is_dir():
                # Directory - glob for MKV files
                if max_depth == 1:
                    for f in search_path.glob("*.mkv"):
                        if not f.name.startswith("._"):
                            files.append(f)
                else:
                    for depth in range(max_depth + 1):
                        pattern = "/".join(["*"] * depth) + "/*.mkv" if depth > 0 else "*.mkv"
                        for f in search_path.glob(pattern):
                            if not f.name.startswith("._") and "._" not in str(f):
                                files.append(f)
        
        return sorted(set(files))
    
    def collect_inputs(self, args: List[str], command: str, depth: int = 1) -> List[Path]:
        """
        Shared input handler - the 'bouncer'.
        Validates inputs based on command rules and returns list of files to process.
        
        Rules:
        - convert: Both files and directories allowed
        - scan: Both files and directories allowed
        """
        files: List[Path] = []
        directories: List[Path] = []
        
        for arg in args:
            path = Path(arg)
            if path.is_file():
                files.append(path)
            elif path.is_dir():
                directories.append(path)
            else:
                print(f"{RED}Error: '{arg}' not found.{RESET}")
                sys.exit(1)
        
        # If directories provided, find MKV files in them
        if directories:
            files.extend(self._find_mkv_files(depth, directories))
        
        # If no args at all, default to current directory (for scan only)
        if not args and command == "scan":
            files = self._find_mkv_files(depth)
        
        return sorted(set(files), key=lambda f: str(f))
    
    
    def _build_batch_source_map(self, source_dirs: List[Path], max_depth: int) -> Dict[Path, Path]:
        """
        Map files to their source directories and detect basename collisions.
        Only called when -o flag is used.
        
        Args:
            source_dirs: List of directories specified by user
            max_depth: Recursion depth for file discovery
            
        Returns:
            Dictionary mapping file_path -> source_directory
            
        Raises:
            SystemExit: If basename collision detected
        """
        # Pre-flight check: detect basename collisions
        basenames = [d.name for d in source_dirs]
        if len(basenames) != len(set(basenames)):
            # Find duplicates
            seen = {}
            duplicates = {}
            for d in source_dirs:
                basename = d.name
                if basename in seen:
                    if basename not in duplicates:
                        duplicates[basename] = [seen[basename]]
                    duplicates[basename].append(d)
                else:
                    seen[basename] = d
            
            # Format error message
            print(f"{RED}Error: Basename collision detected.{RESET}")
            for basename, paths in duplicates.items():
                print(f"\nMultiple source directories share the same name '{basename}':")
                for p in paths:
                    print(f"  - {p}")
                print(f"\nBoth would write to: {self.config.output_dir}/{basename}/")
            
            print(f"\n{BOLD}Solution:{RESET} Process directories separately:")
            for i, (basename, paths) in enumerate(duplicates.items()):
                for j, p in enumerate(paths):
                    suffix = f"_{j+1}" if len(paths) > 1 else ""
                    print(f"  dovi_convert -batch {p} -o {self.config.output_dir}/{basename}{suffix}/")
            
            sys.exit(1)
        
        # Build file-to-source mapping
        file_map: Dict[Path, Path] = {}
        for source_dir in source_dirs:
            files = self._find_mkv_files(max_depth, [source_dir])
            for file in files:
                file_map[file] = source_dir

        return file_map

    def _get_error_suggestion(self, reason: str) -> Optional[str]:
        """Get suggestion based on error reason."""
        reason_lower = reason.lower()
        if "stream" in reason_lower or "timestamp" in reason_lower or "seamless" in reason_lower:
            return f"Retry with {BOLD}--safe{RESET} flag"
        if "frame mismatch" in reason_lower:
            return f"Retry with {BOLD}--safe{RESET} flag"
        if "free space" in reason_lower:
            return f"Free up space, or use {BOLD}--temp{RESET} on another drive / {BOLD}--backup --delete{RESET}"
        if "disk" in reason_lower or "permission" in reason_lower:
            return None  # User must fix manually
        return f"Run with {BOLD}--debug{RESET} flag and check dovi_convert_debug.log"

    def _print_compact_summary(self, stats: BatchStats) -> None:
        """Print compact end-of-batch summary."""
        print()
        print("=" * 96)
        if stats.aborted:
            print(f"{MAGENTA}{BOLD}BATCH ABORTED BY USER{RESET}")
        else:
            print(f"{BOLD}BATCH COMPLETE{RESET}")
        print("=" * 96)

        minutes = int(stats.elapsed) // 60
        seconds = int(stats.elapsed) % 60
        size_str = human_size_gb(stats.converted_size)

        print(f"Converted:     {GREEN}{len(stats.success_list)}{RESET} files ({size_str})")
        print(f"Failed:        {RED}{len(stats.fail_list)}{RESET} file{'s' if len(stats.fail_list) != 1 else ''}")
        if stats.aborted and stats.queue_count > 0:
            skipped = stats.queue_count - len(stats.success_list) - len(stats.fail_list)
            if skipped > 0:
                print(f"Skipped:       {MAGENTA}{skipped}{RESET} file{'s' if skipped != 1 else ''} (aborted)")
        if self.backup_archives_created:
            count = len(self.backup_archives_created)
            print(f"Backups:       {CYAN}{count}{RESET} .dovi archive{'s' if count != 1 else ''} preserved")
        print(f"Time elapsed:  {minutes}m {seconds:02d}s")
        if self.config.output_dir:
            print(f"Output:        {BLUE}{self.config.output_dir}{RESET}")

        if stats.fail_list:
            print()
            print("-" * 96)
            print(f"{RED}FAILED CONVERSIONS:{RESET}")
            print()
            for i, (filepath, reason) in enumerate(stats.fail_list, 1):
                print(f"{i}. {BOLD}{filepath.name}{RESET}")
                print(f"   Path:       {filepath.parent}/")
                print(f"   Error:      {reason}")
                suggestion = self._get_error_suggestion(reason)
                if suggestion:
                    print(f"   Suggestion: {suggestion}")
                print()

        print("=" * 96)
        print()

    def _print_verbose_summary(self, stats: BatchStats) -> None:
        """Print verbose end-of-batch summary."""
        print()
        print("=" * 51)
        if stats.aborted:
            print(f"{MAGENTA}{BOLD}BATCH ABORTED BY USER{RESET}")
        else:
            print(f"{BOLD}BATCH COMPLETE{RESET}")
        print("=" * 51)

        # Build converted line with breakdown
        if stats.success_simple_count > 0 or stats.success_forced_count > 0:
            total_converted = len(stats.success_list)
            parts = []
            if stats.success_simple_count > 0:
                mel_count = stats.success_simple_count - stats.success_simple_fel_count
                if stats.success_simple_fel_count > 0 and mel_count > 0:
                    parts.append(f"{stats.success_simple_fel_count} Simple FEL")
                    parts.append(f"{mel_count} MEL")
                elif stats.success_simple_fel_count > 0:
                    parts.append(f"{stats.success_simple_fel_count} Simple FEL")
                else:
                    parts.append(f"{stats.success_simple_count} MEL")
            if stats.success_forced_count > 0:
                parts.append(f"{stats.success_forced_count} Complex FEL")
            breakdown = f" ({', '.join(parts)})" if parts else ""
            print(f"Converted:     {GREEN}{total_converted}{RESET} files{breakdown}")
        else:
            print(f"Converted:     {GREEN}0{RESET} files")

        print(f"Failed:        {RED}{len(stats.fail_list)}{RESET} file{'s' if len(stats.fail_list) != 1 else ''}")

        if stats.aborted and stats.queue_count > 0:
            skipped = stats.queue_count - len(stats.success_list) - len(stats.fail_list)
            if skipped > 0:
                print(f"Skipped:       {MAGENTA}{skipped}{RESET} file{'s' if skipped != 1 else ''} (aborted)")

        if self.backup_archives_created:
            count = len(self.backup_archives_created)
            print(f"Backups:       {CYAN}{count}{RESET} .dovi archive{'s' if count != 1 else ''} preserved")

        if stats.fail_list:
            print()
            print("-" * 51)
            print(f"{RED}FAILED CONVERSIONS:{RESET}")
            print()
            for i, (filepath, reason) in enumerate(stats.fail_list, 1):
                print(f"{i}. {BOLD}{filepath.name}{RESET}")
                print(f"   Path:       {filepath.parent}/")
                print(f"   Error:      {reason}")
                suggestion = self._get_error_suggestion(reason)
                if suggestion:
                    print(f"   Suggestion: {suggestion}")
                print()

        print("=" * 51)
        print()

    def cmd_batch(self, max_depth: int = 1, files: List[Path] = None, source_dirs: List[Path] = None) -> None:
        """Batch processing of directory or provided file list."""

        conversion_queue: List[Path] = []
        file_kind: Dict[Path, str] = {}  # Track classification: "mel", "simple_fel", "forced"

        # Use BatchStats to track all statistics in one place
        stats = BatchStats()
        total_batch_size = 0
        
        if files:
            print(f"{BOLD}Processing {len(files)} file(s)...{RESET}")
        else:
            print(f"{BOLD}Scanning for Profile 7 files (Depth: {max_depth})...{RESET}")
        
        # Use provided files or find them
        mkv_files = files if files else self._find_mkv_files(max_depth)
        
        for mkv_file in mkv_files:
            self.analyze_file(mkv_file)
            
            is_simple_fel = "FEL (Simple)" in self.dovi_status
            
            if "CONVERT" in self.action:
                conversion_queue.append(mkv_file)
                
                if "FORCED" in self.action:
                    file_kind[mkv_file] = "forced"
                elif is_simple_fel:
                    file_kind[mkv_file] = "simple_fel"
                else:
                    file_kind[mkv_file] = "mel"
                
                total_batch_size += get_file_size(mkv_file)
                
            elif self.action == "IGNORE":
                stats.ignored_count += 1
            elif self.scan_result and self.scan_result.verdict == "COMPLEX":
                stats.complex_count += 1
            else:
                stats.skipped_count += 1

        if len(conversion_queue) == 0 and stats.complex_count == 0:
            print(f"No Profile 7 files found (Ignored: {stats.ignored_count}).")
            self.batch_running = False
            return
        
        # Count by classification
        simple_fel_files = [f for f in conversion_queue if file_kind.get(f) == "simple_fel"]
        simple_fel_count = len(simple_fel_files)
        simple_fel_excluded = False
        
        # Ask about Simple FEL files BEFORE showing summary (so summary is accurate)
        if simple_fel_count > 0 and not self.config.include_simple:
            if self.config.auto_yes:
                # --yes without --include-simple: skip Simple FEL files
                print(f"\n{MAGENTA}[!] {simple_fel_count} Simple-FEL file(s) detected.{RESET}")
                print(f"    To analyze, use {BOLD}inspect{RESET}. To include, add {BOLD}--include-simple{RESET}.")
                print(f"    Skipping {simple_fel_count} file(s). Proceeding with remaining files...")
                simple_fel_excluded = True
            else:
                # Interactive: ask user
                print(f"\n{MAGENTA}[!] Found {simple_fel_count} 'Simple FEL' file(s).{RESET}")
                print(f"    For details, run {BOLD}scan{RESET} first.")
                try:
                    reply = input("    Include Simple-FEL files in batch? (y/N) ").strip().lower()
                except EOFError:
                    reply = "n"
                
                if reply != "y":
                    simple_fel_excluded = True
            
            if simple_fel_excluded:
                conversion_queue = [f for f in conversion_queue if f not in simple_fel_files]
        
        # Compute counts from the final queue
        queue_count = len(conversion_queue)
        mel_count = sum(1 for f in conversion_queue if file_kind.get(f) == "mel")
        simple_fel_in_queue = sum(1 for f in conversion_queue if file_kind.get(f) == "simple_fel")
        forced_count = sum(1 for f in conversion_queue if file_kind.get(f) == "forced")
        
        # Early exit if nothing to convert
        if queue_count == 0:
            print(f"\n{MAGENTA}No files eligible for conversion.{RESET}")
            if stats.complex_count > 0 or stats.ignored_count > 0 or stats.skipped_count > 0:
                print(f"  Ignored: {stats.ignored_count} (Not P7), Complex FEL: {stats.complex_count} (Unsafe), Skipped: {stats.skipped_count} (Invalid)")
            if simple_fel_excluded:
                print(f"  Simple FEL: {simple_fel_count} (Excluded)")
            self.batch_running = False
            return
        
        # Recalculate total size after potential exclusions
        total_batch_size = sum(get_file_size(f) for f in conversion_queue)
        total_size_gb = human_size_gb(total_batch_size)
        
        print(f"\n{BOLD}Batch Overview:{RESET}")
        
        if mel_count > 0:
            print(f"  Convert:        {GREEN}{mel_count}{RESET}   (MEL - Safe)")
        if simple_fel_in_queue > 0:
            print(f"  Convert:        {BLUE}{simple_fel_in_queue}{RESET}   (Simple FEL - Likely Safe)")
        if simple_fel_excluded and simple_fel_count > 0:
            print(f"  Skip:           {MAGENTA}{simple_fel_count}{RESET}   (Simple FEL - Excluded)")
        if forced_count > 0:
            print(f"  Convert:        {MAGENTA}{forced_count}{RESET}   (Complex FEL - Forced)")
        if stats.complex_count > 0:
            print(f"  Skip:           {RED}{stats.complex_count}{RESET}   (Complex FEL)")
        print(f"  Queue Size:     {BLUE}{total_size_gb}{RESET} ({queue_count} file(s))")

        # Show note about ignored/invalid files if any
        if stats.ignored_count > 0 or stats.skipped_count > 0:
            parts = []
            if stats.ignored_count > 0:
                parts.append(f"{stats.ignored_count} ignored (not Profile 7)")
            if stats.skipped_count > 0:
                parts.append(f"{stats.skipped_count} invalid")
            print(f"  Note:           {', '.join(parts)}")

        # Proceed with conversion
        if self.config.auto_yes:
            print(f"\n{MAGENTA}Auto-Yes (-y) active. Starting conversion immediately...{RESET}")
            time.sleep(2)
        else:
            try:
                reply = input("\nShow file list? (y/N) ").strip().lower()
            except EOFError:
                reply = "n"
            
            if reply == "y":
                print(f"\n{BOLD}Conversion Queue:{RESET}")
                for f in conversion_queue:
                    print(f" - {f}")
            
            try:
                reply = input(f"\nProceed with conversion of {queue_count} file(s)? (Y/n) ").strip().lower()
            except EOFError:
                reply = "n"
            
            if reply not in ("y", ""):
                print("Batch cancelled.")
                self.batch_running = False
                return
        
        # Build file-to-source mapping if -o flag is used
        file_source_map: Dict[Path, Path] = {}
        if self.config.output_dir and source_dirs:
            file_source_map = self._build_batch_source_map(source_dirs, max_depth)

        # Store queue count for summary calculations
        stats.queue_count = queue_count

        # Determine output mode: compact (default) or verbose (--verbose)
        compact_mode = not self.config.verbose_mode

        if compact_mode:
            # Compact mode: table-based output
            print()
            print("=" * 96)
            self.batch_running = True
            print(f"{BOLD}BATCH PROCESSING STARTED{RESET}")
            print("=" * 96)
            print()
            print(f"Format: {GREEN}MEL{RESET} = Safe | {BLUE}sFEL{RESET} = Simple FEL | {MAGENTA}cFEL{RESET} = Complex FEL (Forced)")
            print()

            # Calculate layout dimensions
            digit_width = len(str(queue_count))
            prefix_width = digit_width * 2 + 4  # [N/N] + space
            filename_width = 96 - prefix_width - 8 - 15  # table - prefix - format - progress

            # Print header
            header_filename = f"{'Filename':<{filename_width + prefix_width}}"
            print(f"{header_filename}{'Format':<8}Progress")
            print("-" * 96)

            # Directory header tracking
            unique_dirs = len(set(f.parent for f in conversion_queue))
            show_dir_headers = unique_dirs > 1
            current_directory: Optional[Path] = None

            batch_start_time = time.time()

            for idx, filepath in enumerate(conversion_queue, 1):
                if self.abort_requested:
                    break

                # Directory header
                if show_dir_headers and filepath.parent != current_directory:
                    if current_directory is not None:
                        print()
                    print(f"{BOLD}DIRECTORY: {filepath.parent}{RESET}")
                    current_directory = filepath.parent

                # Format columns
                prefix = f"[{idx:>{digit_width}}/{queue_count}]"
                name = truncate_middle(filepath.name, filename_width - 4)  # -4 for spacing before format column
                kind = file_kind.get(filepath, "mel")
                fmt_map = {"mel": f"{GREEN}MEL{RESET}", "simple_fel": f"{BLUE}sFEL{RESET}",
                           "forced": f"{MAGENTA}cFEL{RESET}"}
                fmt_str = fmt_map.get(kind, "???")

                # Start spinner
                spinner = CompactBatchSpinner(prefix, name, fmt_str, filename_width)
                spinner.start()

                # Re-analyze and convert with suppressed output
                self.progress_ctx = (idx, queue_count)
                self.analyze_file(filepath)
                self.last_fail_reason = ""
                batch_source = file_source_map.get(filepath, None)

                with suppress_output():
                    res = self.cmd_convert(filepath, "auto", batch_source)

                # Finish row
                if res == 130 or self.abort_requested:
                    spinner.stop(False)
                    break
                elif res == 0:
                    spinner.stop(True)
                    stats.success_list.append(filepath.name)
                    stats.converted_size += get_file_size(self.last_output_path)
                    if self.scan_result and self.scan_result.verdict == "COMPLEX":
                        stats.success_forced_count += 1
                    else:
                        stats.success_simple_count += 1
                        if "Simple" in self.dovi_status:
                            stats.success_simple_fel_count += 1
                elif res == 2:
                    spinner.stop(False)
                    stats.skipped_count += 1
                else:
                    spinner.stop(False)
                    stats.fail_list.append((filepath, self.last_fail_reason or "Unknown error"))

            self.batch_running = False

            # Print compact summary (always show, even on abort)
            stats.elapsed = time.time() - batch_start_time
            stats.aborted = self.abort_requested
            self._print_compact_summary(stats)

        else:
            # Verbose mode: original detailed output
            print()
            print("=" * 51)
            self.batch_running = True
            print("BATCH PROCESSING STARTED")
            print("=" * 51)

            for idx, filepath in enumerate(conversion_queue, 1):
                if self.abort_requested:
                    break

                print("Batch:")
                print(f"{BOLD}[{idx}/{queue_count}]{RESET} {filepath.name}")
                print("---------------------------------------------------")

                # Re-analyze for fresh state
                self.progress_ctx = (idx, queue_count)
                self.analyze_file(filepath)
                self.last_fail_reason = ""

                # Get source directory from map (None if -o not used or file not in map)
                batch_source = file_source_map.get(filepath, None)

                res = self.cmd_convert(filepath, "auto", batch_source)

                if res == 130 or self.abort_requested:
                    break
                elif res == 0:
                    stats.success_list.append(filepath.name)
                    if self.scan_result and self.scan_result.verdict == "COMPLEX":
                        stats.success_forced_count += 1
                    else:
                        stats.success_simple_count += 1
                        if "Simple" in self.dovi_status:
                            stats.success_simple_fel_count += 1
                elif res == 2:
                    stats.skipped_count += 1
                else:
                    stats.fail_list.append((filepath, self.last_fail_reason or "Unknown error"))

            self.batch_running = False

            stats.aborted = self.abort_requested
            self._print_verbose_summary(stats)

    def cmd_backup(self, filepath: Path) -> int:
        """Create EL backup for a Profile 7 file.

        Returns: 0=success, 1=error
        """
        if not filepath.exists():
            print(f"{RED}File not found:{RESET} {filepath}")
            return 1

        if not filepath.suffix.lower() == ".mkv":
            print(f"{RED}Not an MKV file:{RESET} {filepath}")
            return 1

        # Check if file is Profile 7 FEL
        print(f"Analyzing: {BOLD}{filepath.name}{RESET}")
        info = self.media.get_video_info(filepath)

        if "Dolby Vision" not in info.mi_info_string:
            print(f"{RED}Not a Dolby Vision file.{RESET}")
            return 1

        # Check for FEL (Profile 7)
        is_profile_7 = "dvhe.07" in info.mi_info_string.lower() or "profile 7" in info.mi_info_string.lower()
        if not is_profile_7:
            print(f"{RED}Not a Profile 7 FEL file.{RESET} Only Profile 7 files can be backed up.")
            return 1

        # Create backup manager and execute
        backup_mgr = BackupManager(self)

        print(f"Creating backup...")
        spinner = Spinner("Extracting Enhancement Layer... ")
        spinner.start()

        status, archive_path, error = backup_mgr.create_backup(filepath)

        spinner.stop()

        if status != 0:
            print(f"\r\033[K{RED}Backup failed:{RESET} {error}")
            return 1

        # Report success
        archive_size = get_file_size(archive_path)
        orig_size = get_file_size(filepath)
        ratio = (archive_size / orig_size * 100) if orig_size > 0 else 0

        print(f"\r\033[KExtracting Enhancement Layer... Done.")
        print()
        print(f"{GREEN}Backup created successfully.{RESET}")
        print(f"  Archive: {BOLD}{archive_path}{RESET}")
        print(f"  Size: {human_size_gb(archive_size)} ({ratio:.1f}% of original)")
        return 0

    def cmd_restore(self, filepath: Path) -> int:
        """Restore Profile 7 from backup.

        Returns: 0=success, 1=error
        """
        if not filepath.exists():
            print(f"{RED}File not found:{RESET} {filepath}")
            return 1

        if not filepath.suffix.lower() == ".mkv":
            print(f"{RED}Not an MKV file:{RESET} {filepath}")
            return 1

        # Create backup manager
        backup_mgr = BackupManager(self)

        # Check if backup exists
        archive_path = backup_mgr.locate_backup(filepath)
        if not archive_path:
            expected = filepath.parent / (filepath.stem + BackupManager.ARCHIVE_EXTENSION)
            print(f"{RED}No backup found.{RESET}")
            print(f"  Expected: {expected}")
            if self.config.backup_source:
                print(f"  --source: {self.config.backup_source} (not found)")
            else:
                print(f"  Hint: Use --source to specify an alternate backup location.")
            return 1

        # Verify backup
        is_valid, error = backup_mgr.verify_backup(archive_path)
        if not is_valid:
            print(f"{RED}Invalid backup:{RESET} {error}")
            return 1

        print(f"Restoring: {BOLD}{filepath.name}{RESET}")
        print(f"  Using backup: {archive_path}")

        spinner = Spinner("Restoring Profile 7... ")
        spinner.start()

        status, restored_path, error = backup_mgr.restore_backup(filepath)

        spinner.stop()

        if status != 0:
            print(f"\r\033[K{RED}Restore failed:{RESET} {error}")
            return 1

        # Verify restored file
        restored_size = get_file_size(restored_path)
        info = self.media.get_video_info(restored_path)

        print(f"\r\033[KRestoring Profile 7... Done.")
        print()
        print(f"{GREEN}Restore completed successfully.{RESET}")
        print(f"  Restored file: {BOLD}{restored_path}{RESET}")
        print(f"  Size: {human_size_gb(restored_size)}")

        # Show format from mediainfo
        if "dvhe.07" in info.mi_info_string.lower():
            print(f"  Format: {GREEN}Profile 7 ({info.mi_info_string}){RESET}")
        else:
            print(f"  Format: {MAGENTA}Could not verify Profile 7{RESET} (check with 'dovi_convert scan')")

        return 0

    # =========================================================================
    # MEDIA LIBRARY: setup + status
    # =========================================================================

    def resolve_library_dirs(self, explicit: Optional[List[Path]] = None, discover: bool = True) -> List[Path]:
        """Folders to work on: explicit paths, else saved folders, else auto-discovered ones."""
        if explicit:
            return explicit

        saved = MediaLibrary.saved_dirs()
        existing = [d for d in saved if d.is_dir()]
        for d in saved:
            if d not in existing:
                print(f"{MAGENTA}Saved media folder not found (not mounted?): {d}{RESET}")
        if existing or not discover:
            return existing

        print(f"{MAGENTA}No media folders saved yet. Searching the usual places...{RESET}")
        found = MediaLibrary.discover(MediaLibrary.default_roots())
        if found:
            print(f"Found {len(found)} folder(s) with MKV files. "
                  f"Run '{BOLD}dovi_convert setup{RESET}' to save them for next time.")
        return [f[0] for f in found]

    def cmd_setup(self, search_dirs: List[Path], skip_install: bool = False) -> int:
        """Check the system, install what's missing and find media folders."""
        auto_yes = self.config.auto_yes

        def ask(question: str, default_yes: bool = True) -> bool:
            if auto_yes:
                return True
            suffix = "(Y/n)" if default_yes else "(y/N)"
            try:
                reply = input(f"{question} {suffix} ").strip().lower()
            except EOFError:
                return default_yes
            if not reply:
                return default_yes
            return reply in ("y", "yes", "j", "ja")

        print()
        print(f"{BLUE}{BOLD}dovi_convert setup{RESET}")
        print("=" * 60)

        # ---- 1. System ------------------------------------------------------
        container = SystemInfo.container_type()
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        print(f"{BOLD}System{RESET}")
        print(f"  OS:         {SystemInfo.os_name()}")
        print(f"  Container:  {container.upper() if container else 'none detected'}")
        print(f"  CPU:        {platform.machine()}")
        print(f"  Python:     {platform.python_version()}")
        print(f"  User:       {'root' if is_root else os.environ.get('USER', '?')}")
        print()

        # ---- 2. Dependencies ------------------------------------------------
        print(f"{BOLD}Tools{RESET}")
        for cmd in DEP_MAP:
            if shutil.which(cmd):
                version = DependencyManager.get_tool_version(cmd)
                print(f"  {GREEN}✓{RESET} {cmd:<12} {version}")
            else:
                print(f"  {RED}✗{RESET} {cmd:<12} {RED}missing{RESET}")
        print()

        deps_ok = True
        missing = DependencyManager.find_missing()
        if missing:
            if skip_install:
                print(f"{MAGENTA}Missing tools were not installed (--skip-install).{RESET}")
                deps_ok = False
            elif ask(f"Install missing tools ({', '.join(missing)}) now?"):
                deps_ok = DependencyManager.install_dependencies(missing, exit_on_failure=False)
            else:
                deps_ok = False
            print()
        else:
            print(f"{GREEN}All required tools are installed.{RESET}")
            print()

        # ---- 3. Command on PATH ---------------------------------------------
        script = Path(sys.argv[0]).resolve()
        if not shutil.which("dovi_convert") and script.is_file() and script.suffix == ".py":
            target = Path("/usr/local/bin/dovi_convert")
            if is_root and ask(f"Install this script as '{target}' so you can just type 'dovi_convert'?"):
                try:
                    shutil.copy2(script, target)
                    target.chmod(0o755)
                    print(f"{GREEN}Installed {target}{RESET}")
                except Exception as e:
                    print(f"{RED}Could not install to {target}: {e}{RESET}")
                print()

        # ---- 4. Media folders -----------------------------------------------
        print(f"{BOLD}Media folders{RESET}")
        saved = MediaLibrary.saved_dirs()
        if saved:
            print("  Currently saved:")
            for d in saved:
                state = "" if d.is_dir() else f"  {RED}(not found){RESET}"
                print(f"    {d}{state}")
            print()

        if search_dirs:
            # The user told us where the media is: save exactly those folders
            valid = [d.resolve() for d in search_dirs if d.is_dir()]
            for d in search_dirs:
                if d not in valid:
                    print(f"  {RED}Not a folder: {d}{RESET}")
            if not valid:
                return 1
            for d in valid:
                count = sum(1 for _ in MediaLibrary.iter_media_files(d))
                print(f"  {d}  ({count} MKV files)")
            chosen = valid
        else:
            roots = MediaLibrary.default_roots()
            print(f"  Searching for MKV files in: {', '.join(str(r) for r in roots) or '(nothing to search)'}")
            found = MediaLibrary.discover(roots)
            if not found:
                print(f"  {MAGENTA}No MKV files found.{RESET}")
                if container == "lxc":
                    print("  Tip: in an LXC the media share has to be mounted into the container first,")
                    print("       e.g. on the Proxmox host:  pct set <CTID> -mp0 /path/on/host,mp=/mnt/media")
                print("  You can also point setup at the folder: dovi_convert setup /path/to/media")
                print()
                return 0 if deps_ok else 1

            print()
            for idx, (folder, count, size) in enumerate(found, 1):
                print(f"  [{idx}] {folder}  ({count} MKV files, {human_size_gb(size)})")
            print()

            if auto_yes:
                chosen = [f[0] for f in found]
            else:
                try:
                    reply = input("Save which folders? Enter = all, numbers like 1,3, or 'n' for none: ").strip().lower()
                except EOFError:
                    reply = ""
                if reply in ("n", "no", "nei", "none"):
                    chosen = []
                elif not reply or reply in ("a", "all", "alle"):
                    chosen = [f[0] for f in found]
                else:
                    chosen = []
                    for part in re.split(r"[,\s]+", reply):
                        if part.isdigit() and 1 <= int(part) <= len(found):
                            chosen.append(found[int(part) - 1][0])

        if chosen:
            try:
                MediaLibrary.save_dirs(chosen)
                print(f"{GREEN}Saved {len(chosen)} media folder(s) to {CONFIG_FILE}{RESET}")
            except Exception as e:
                print(f"{RED}Could not save {CONFIG_FILE}: {e}{RESET}")
                deps_ok = False
            print()
            print(f"{BOLD}Write access{RESET}")
            problems = 0
            for d in chosen:
                problem = MediaLibrary.write_problem(d)
                if problem:
                    problems += 1
                    print(f"  {RED}✗{RESET} {problem}")
                else:
                    print(f"  {GREEN}✓{RESET} {d}")
            if problems:
                print()
                print(f"  {RED}Scanning and status work, but converting will fail in these folders.{RESET}")
                MediaLibrary.print_write_help(container)
                deps_ok = False
        else:
            print("No folders saved.")
        print()

        # ---- 5. Jellyfin -----------------------------------------------------
        print(f"{BOLD}Jellyfin{RESET}")
        if Jellyfin.configured():
            ok, msg = Jellyfin.test()
            print(f"  {GREEN + '✓' if ok else RED + '✗'}{RESET} {Jellyfin.settings()['url']}  ({msg})")
        elif auto_yes:
            print("  Not connected (run 'dovi_convert jellyfin' to set it up).")
        else:
            local = Jellyfin.find_local()
            if local:
                print(f"  Found Jellyfin on this machine: {local}")
                prompt = f"  Jellyfin address (Enter = {local}, '-' to skip): "
            else:
                prompt = "  Jellyfin address, e.g. http://192.168.1.20:8096 (Enter to skip): "
            try:
                jf_url = input(prompt).strip()
            except EOFError:
                jf_url = "-"
            if local and not jf_url:
                jf_url = local
            if jf_url == "-":
                jf_url = ""
            if jf_url:
                if not re.match(r"^https?://", jf_url):
                    jf_url = "http://" + jf_url
                try:
                    jf_key = input("  API key (Jellyfin: Dashboard > API Keys): ").strip()
                except EOFError:
                    jf_key = ""
                ok, msg = Jellyfin.test(jf_url, jf_key) if jf_key else (False, "no API key")
                if ok:
                    data = MediaLibrary.load_config()
                    entry = {"url": jf_url.rstrip("/"), "api_key": jf_key, "path_map": {}}
                    for d in MediaLibrary.saved_dirs():
                        try:
                            remote = input(f"  Where does Jellyfin see {d}? (Enter = same path): ").strip()
                        except EOFError:
                            remote = ""
                        if remote and remote.rstrip("/") != str(d):
                            entry["path_map"][str(d)] = remote
                    data["jellyfin"] = entry
                    MediaLibrary.save_config(data)
                    print(f"  {GREEN}✓ Connected to {msg}{RESET}")
                else:
                    print(f"  {RED}✗ Could not connect: {msg}.{RESET} Try later with 'dovi_convert jellyfin'.")
            else:
                print("  Skipped.")
        print()

        print(f"{BOLD}Next steps{RESET}")
        print("  dovi_convert status                      How much is converted already")
        print("  dovi_convert scan --library --candidates Which files can be converted")
        print("  dovi_convert convert --library           Convert everything that is safe")
        print("  dovi_convert web --install               Web interface on port 8090 (starts at boot)")
        print()
        return 0 if deps_ok else 1

    def cmd_status(self, dirs: List[Path], verbose: bool = False, refresh: bool = False,
                   json_out: Optional[Any] = None) -> int:
        """Show how much of the Dolby Vision library is already Profile 8.1."""
        if not dirs:
            print("No media folders to check. Run 'dovi_convert setup' or pass a folder.")
            return 1

        # Collect files (overlapping folders are counted once)
        files: List[Tuple[Path, Path]] = []  # (library_dir, file)
        seen = set()
        for lib in dirs:
            for f in MediaLibrary.iter_media_files(lib):
                key = str(f)
                if key not in seen:
                    seen.add(key)
                    files.append((lib, f))

        # Torrent data in download folders and second hardlinked names aren't library
        # files of their own (the same rule `auto` follows)
        kept, left_out = MediaLibrary.dedupe_hardlinks([f for _, f in files])
        if left_out:
            keep = set(kept)
            files = [(lib, f) for lib, f in files if f in keep]
            print(f"{BLUE}[i] Not counted: {len(left_out)} file(s) in download folders or hardlinked twice.{RESET}")

        print(f"{BLUE}Checking {len(files)} MKV file(s) in {len(dirs)} folder(s)...{RESET}")
        if not files:
            return 0

        cache = StatusCache(enabled=True)
        tty = sys.stdout.isatty()
        counts: Dict[str, int] = {k: 0 for k in ("p7", "p8", "dv_other", "hdr", "sdr", "error")}
        sizes: Dict[str, int] = {k: 0 for k in counts}
        by_group: Dict[Path, Dict[str, int]] = {}
        p7_files: List[Path] = []
        error_files: List[Path] = []
        converted_by_tool = 0
        cached_hits = 0

        try:
            for idx, (lib, f) in enumerate(files, 1):
                if self.abort_requested:
                    break
                try:
                    st = f.stat()
                except OSError:
                    continue
                category = None if refresh else cache.get(f, st)
                if category is None:
                    if tty:
                        name = truncate_middle(f.name, 50)
                        print(f"\r\033[K  [{idx}/{len(files)}] {name}", end="", flush=True)
                    category = self.media.get_hdr_category(f)
                    if category != "error":
                        cache.put(f, st, category)
                else:
                    cached_hits += 1

                counts[category] += 1
                sizes[category] += st.st_size
                if category == "p7":
                    p7_files.append(f)
                elif category == "error":
                    error_files.append(f)
                elif category == "p8":
                    if (f.with_suffix(".mkv.bak.dovi_convert").exists()
                            or (f.parent / (f.stem + BackupManager.ARCHIVE_EXTENSION)).exists()):
                        converted_by_tool += 1

                # Breakdown: per saved folder, or per first-level subfolder when only one
                if len(dirs) > 1:
                    group_key = lib
                else:
                    rel = f.relative_to(lib).parts
                    group_key = lib / rel[0] if len(rel) > 1 else lib
                g = by_group.setdefault(group_key, {"p7": 0, "p8": 0})
                if category in g:
                    g[category] += 1
        finally:
            if tty:
                print("\r\033[K", end="", flush=True)
            cache.save(keep_paths=seen)

        dv_total = counts["p7"] + counts["p8"]

        # Trend since the previous status run
        history = StatusHistory.load()
        dirs_key = "|".join(sorted(str(d) for d in dirs))
        previous = history.get(dirs_key)
        if not self.abort_requested:
            history[dirs_key] = {"time": int(time.time()), "p7": counts["p7"], "p8": counts["p8"]}
            StatusHistory.save(history)

        if json_out is not None:
            report = {
                "version": VERSION,
                "time": int(time.time()),
                "folders": [str(d) for d in dirs],
                "files": len(files),
                "percent_converted": round(counts["p8"] / dv_total * 100, 1) if dv_total else None,
                "counts": {
                    "profile8": counts["p8"], "profile7": counts["p7"], "dolby_vision_other": counts["dv_other"],
                    "hdr": counts["hdr"], "sdr": counts["sdr"], "unreadable": counts["error"],
                },
                "profile7_bytes": sizes["p7"],
                "converted_with_backup": converted_by_tool,
                "previous": previous,
                "folders_breakdown": [
                    {"folder": str(k), "profile8": v["p8"], "profile7": v["p7"]}
                    for k, v in sorted(by_group.items(), key=lambda kv: str(kv[0]))
                ],
            }
            if verbose:
                report["profile7_files"] = [str(f) for f in p7_files]
                report["unreadable_files"] = [str(f) for f in error_files]
            json_out.write(json.dumps(report, indent=2) + "\n")
            json_out.flush()
            return 0

        print()
        print("=" * 64)
        print(f"{BOLD}DOLBY VISION CONVERSION STATUS{RESET}")
        print("=" * 64)
        for d in dirs:
            print(f"  {d}")
        print()

        if dv_total == 0:
            print("No Dolby Vision Profile 7 or 8 files found.")
        else:
            pct = counts["p8"] / dv_total * 100
            color = GREEN if pct >= 99.95 else (YELLOW if pct >= 50 else RED)
            print(f"  {BOLD}Converted:{RESET} {color}{progress_bar(counts['p8'] / dv_total)} {pct:5.1f} %{RESET}")
            print(f"             {counts['p8']} of {dv_total} Dolby Vision files are Profile 8.1")
        print()

        rows = [
            ("Profile 8.1 (done)", "p8", GREEN),
            ("Profile 7 (not converted)", "p7", RED),
            ("Other Dolby Vision (P5...)", "dv_other", DEFAULT),
            ("HDR10 / HDR10+ / HLG", "hdr", DEFAULT),
            ("SDR", "sdr", DEFAULT),
            ("Could not be read", "error", MAGENTA),
        ]
        for label, key, color in rows:
            if counts[key] == 0 and key in ("dv_other", "error"):
                continue
            extra = ""
            if key == "p8" and converted_by_tool:
                extra = f"  ({converted_by_tool} with dovi_convert backup next to it)"
            if key == "p7" and counts[key]:
                extra = f"  ({human_size_gb(sizes[key])})"
            print(f"  {color}{label:<28}{RESET} {counts[key]:>6}{extra}")

        if len(by_group) > 1 and dv_total:
            print()
            print(f"{BOLD}  Per folder{RESET}")
            for group_key in sorted(by_group, key=str):
                g = by_group[group_key]
                total = g["p7"] + g["p8"]
                if total == 0:
                    continue
                gpct = g["p8"] / total * 100
                print(f"  {progress_bar(g['p8'] / total, 20)} {gpct:5.1f} %  {g['p8']:>4}/{total:<4} {group_key}")

        if previous and dv_total and not self.abort_requested:
            delta = counts["p8"] - previous.get("p8", 0)
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(previous.get("time", 0)))
            if delta:
                print(f"\n  Since last check ({when}): {'+' if delta > 0 else ''}{delta} Profile 8.1 file(s)")

        if verbose and p7_files:
            print()
            print(f"{BOLD}  Not converted yet (Profile 7){RESET}")
            for f in p7_files:
                print(f"    {f}")
        if verbose and error_files:
            print()
            print(f"{BOLD}  Could not be read{RESET}")
            for f in error_files:
                print(f"    {f}")

        print()
        if counts["p7"]:
            print(f"  Note: some Profile 7 files are 'Complex FEL' and are skipped on purpose.")
            print(f"  Next: {BOLD}dovi_convert scan --library --candidates{RESET}"
                  f"{'' if verbose else '   (or status -v to list the files)'}")
        if cached_hits:
            print(f"  {cached_hits} file(s) taken from cache (use --refresh to re-read all).")
        print()
        return 0

    # =========================================================================
    # AUTOMATIC CONVERSION: auto + schedule
    # =========================================================================

    def cmd_auto(self, dirs: List[Path], only_files: Optional[List[Path]] = None,
                 settle_minutes: int = AUTO_SETTLE_MINUTES) -> int:
        """Unattended run: convert every safe Profile 7 file in the saved folders (or only the
        given files), then show status.

        - Never prompts (implies --yes; Simple FEL files are skipped unless --include-simple).
        - Cheap on repeat runs: files whose format is cached and isn't Profile 7, and files
          with a cached Complex FEL verdict, are skipped without being opened.
        - Skips files changed in the last `settle_minutes` (still being copied/imported).
        - Only one run at a time (lock file).
        """
        if not dirs and not only_files:
            print(f"{RED}No media folders saved. Run 'dovi_convert setup' first.{RESET}")
            return 1

        import fcntl
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        lock_fh = open(AUTO_LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(f"{MAGENTA}Another automatic run is still busy. Exiting.{RESET}")
            return 75 if only_files else 0  # EX_TEMPFAIL: the hook queue retries later

        try:
            self.config.auto_yes = True
            print(f"{BLUE}{BOLD}dovi_convert auto{RESET} - {time.strftime('%Y-%m-%d %H:%M')}")

            if only_files:
                files = sorted({f for f in only_files if f.is_file() and MediaLibrary.is_media_file(f.name)})
                print(f"Files: {len(files)}")
                check_dirs = sorted({f.parent for f in files})
            else:
                print(f"Folders: {', '.join(str(d) for d in dirs)}")
                check_dirs = dirs

            writable = []
            for d in check_dirs:
                problem = MediaLibrary.write_problem(d)
                if problem:
                    print(f"{RED}No write access, skipping folder: {problem}{RESET}")
                else:
                    writable.append(d)
            if not writable:
                if check_dirs:
                    MediaLibrary.print_write_help(SystemInfo.container_type())
                    return 1
                print("No files to check.")
                return 0

            if only_files:
                files = [f for f in files if f.parent in writable]
            else:
                dirs = writable
                files = []
                for d in dirs:
                    files.extend(MediaLibrary.iter_media_files(d))

            files, linked_out = MediaLibrary.dedupe_hardlinks(files)
            if linked_out:
                print(f"{BLUE}[i] {len(linked_out)} file(s) in download folders or hardlinked twice left out "
                      f"(the library copy is converted; converting torrent data would break seeding).{RESET}")

            # Cheap pre-filter using the caches (no file is opened for known files)
            status_cache = StatusCache()
            scan_cache = ScanCache()
            cutoff = time.time() - settle_minutes * 60
            ready: List[Path] = []
            settling = already_ok = complex_known = 0
            for f in files:
                try:
                    st = f.stat()
                except OSError:
                    continue
                if st.st_mtime > cutoff:
                    settling += 1
                    continue
                category = status_cache.get(f, st)
                if category is None:
                    category = self.media.get_hdr_category(f)
                    if category != "error":
                        status_cache.put(f, st, category)
                if category not in ("p7", "error"):
                    already_ok += 1
                    continue
                cached = scan_cache.get(f, st)
                if cached and cached.get("verdict") == "COMPLEX" and not self.config.force_mode:
                    complex_known += 1
                    continue
                ready.append(f)
            status_cache.save()

            if already_ok:
                print(f"{already_ok} file(s) already Profile 8.1 or not Dolby Vision Profile 7.")
            if complex_known:
                print(f"{complex_known} Complex FEL file(s) skipped (cached verdict).")
            if settling:
                print(f"{MAGENTA}Skipping {settling} file(s) changed in the last {settle_minutes} min "
                      f"(probably still copying).{RESET}")

            if ready:
                self.cmd_batch(LIBRARY_RECURSIVE_DEPTH, sorted(ready), None if only_files else dirs)
            else:
                print("Nothing to convert.")

            print()
            if only_files:
                return 0
            return self.cmd_status(dirs)
        finally:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            finally:
                lock_fh.close()

    def cmd_jellyfin(self, url: Optional[str], api_key: Optional[str], path_map: Optional[str], off: bool) -> int:
        """Show, set, test or remove the Jellyfin connection."""
        config = MediaLibrary.load_config()
        current = config.get("jellyfin", {}) or {}

        if off:
            config.pop("jellyfin", None)
            MediaLibrary.save_config(config)
            print("Jellyfin connection removed.")
            return 0

        if url or api_key or path_map:
            new = dict(current)
            if url:
                if not re.match(r"^https?://", url):
                    print(f"{RED}Error: --url must start with http:// or https:// (e.g. http://192.168.1.20:8096){RESET}")
                    return 1
                new["url"] = url.rstrip("/")
            if api_key:
                new["api_key"] = api_key
            if path_map:
                mapping = dict(new.get("path_map", {}))
                for pair in path_map.split(","):
                    if "=" not in pair:
                        print(f"{RED}Error: --path-map takes local=jellyfin, e.g. /mnt/media=/media{RESET}")
                        return 1
                    local, remote = pair.split("=", 1)
                    mapping[local.strip().rstrip("/") or "/"] = remote.strip()
                new["path_map"] = mapping
            if new.get("url") and new.get("api_key"):
                ok, msg = Jellyfin.test(new["url"], new["api_key"])
                if not ok:
                    print(f"{RED}Could not connect to {new['url']}: {msg}{RESET}")
                    print("Nothing was saved.")
                    return 1
                print(f"{GREEN}Connected to {msg}.{RESET}")
            config["jellyfin"] = new
            MediaLibrary.save_config(config)
            print(f"Saved to {CONFIG_FILE}")
            if not (new.get("url") and new.get("api_key")):
                print("Still needed: " + " and ".join(
                    k for k, v in (("--url", new.get("url")), ("--api-key", new.get("api_key"))) if not v))
            return 0

        # Show
        settings = Jellyfin.settings()
        if not Jellyfin.configured():
            print("Jellyfin is not connected.")
            print()
            print("Connect it so converted files show up and play right away:")
            print("  1. In Jellyfin: Dashboard > API Keys > + (name it dovi_convert)")
            print("  2. dovi_convert jellyfin --url http://<jellyfin-ip>:8096 --api-key <key>")
            print("  3. If Jellyfin sees the media at another path (other container):")
            print("     dovi_convert jellyfin --path-map /mnt/media=/media")
            return 0
        ok, msg = Jellyfin.test()
        state = f"{GREEN}connected{RESET} to {msg}" if ok else f"{RED}not reachable{RESET}: {msg}"
        print(f"Jellyfin: {settings['url']}  {state}")
        for local, remote in settings["path_map"].items():
            print(f"  Path map: {local} -> {remote}")
        print("After each run, converted files are sent to Jellyfin to be re-read.")
        return 0 if ok else 1

    def cmd_schedule(self, action: str, at_time: Optional[str], forward_flags: List[str],
                     every: Optional[str] = None) -> int:
        """Install, remove or show a systemd timer that runs `dovi_convert auto` every night."""
        action = action or "show"
        unit_dir = Path("/etc/systemd/system")
        service = unit_dir / f"{SCHEDULE_UNIT}.service"
        timer = unit_dir / f"{SCHEDULE_UNIT}.timer"
        has_systemd = Path("/run/systemd/system").is_dir() and shutil.which("systemctl") is not None
        exe = shutil.which("dovi_convert") or f"{sys.executable} {Path(sys.argv[0]).resolve()}"

        if action == "show":
            if not has_systemd:
                print("systemd is not running here. Use cron instead, e.g. (crontab -e):")
                print(f"  0 3 * * *  {exe} auto >> {CACHE_DIR / 'auto.log'} 2>&1")
                return 0
            if not timer.exists():
                print("No schedule set. Turn it on with: dovi_convert schedule on [--time 03:00]")
                return 0
            print(f"{BOLD}Schedule{RESET} ({timer})")
            for line in timer.read_text().splitlines():
                if line.startswith("OnCalendar="):
                    print(f"  Runs: {line.split('=', 1)[1]}")
            for line in service.read_text().splitlines() if service.exists() else []:
                if line.startswith("ExecStart="):
                    print(f"  Command: {line.split('=', 1)[1]}")
            subprocess.run(["systemctl", "list-timers", "--no-pager", f"{SCHEDULE_UNIT}.timer"])
            print(f"  Log: journalctl -u {SCHEDULE_UNIT}.service")
            return 0

        if action not in ("on", "off"):
            print("Usage: dovi_convert schedule [on|off|show] [--time HH:MM]")
            return 1
        if not has_systemd:
            print(f"{RED}systemd is not running here.{RESET} Add a cron job instead (crontab -e):")
            print(f"  0 3 * * *  {exe} auto {' '.join(forward_flags)} >> {CACHE_DIR / 'auto.log'} 2>&1")
            return 1
        if not (hasattr(os, "geteuid") and os.geteuid() == 0):
            print(f"{RED}Run as root to change the schedule.{RESET}")
            return 1

        if action == "off":
            subprocess.run(["systemctl", "disable", "--now", f"{SCHEDULE_UNIT}.timer"], capture_output=True)
            for unit in (timer, service):
                unit.unlink(missing_ok=True)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
            print(f"{GREEN}Automatic conversion turned off.{RESET}")
            return 0

        if every:
            if not every.isdigit() or not (int(every) in (5, 10, 15, 20, 30) or (int(every) % 60 == 0 and 60 <= int(every) <= 720)):
                print(f"{RED}Error: --every takes minutes: 5, 10, 15, 20, 30, or whole hours (60, 120, ... 720).{RESET}")
                return 1
            minutes = int(every)
            calendar = f"*:0/{minutes}" if minutes < 60 else f"*-*-* 0/{minutes // 60}:00:00"
            when = f"every {minutes} minutes" if minutes < 60 else f"every {minutes // 60} hour(s)"
        else:
            at_time = at_time or "03:00"
            if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", at_time):
                print(f"{RED}Error: --time must be HH:MM (24h), e.g. 03:00{RESET}")
                return 1
            calendar = f"*-*-* {at_time}:00"
            when = f"every day at {at_time}"
        if not MediaLibrary.saved_dirs():
            print(f"{RED}No media folders saved. Run 'dovi_convert setup' first.{RESET}")
            return 1

        exec_line = " ".join([exe, "auto"] + forward_flags)
        service.write_text(
            "[Unit]\n"
            "Description=dovi_convert: convert Dolby Vision Profile 7 files to 8.1\n"
            "After=local-fs.target remote-fs.target network-online.target\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"Environment=HOME={Path.home()}\n"
            "Environment=NO_COLOR=1\n"
            f"ExecStart={exec_line}\n"
            "Nice=10\n"
            "IOSchedulingClass=idle\n"
        )
        timer.write_text(
            "[Unit]\n"
            "Description=Run dovi_convert auto on a schedule\n\n"
            "[Timer]\n"
            f"OnCalendar={calendar}\n"
            "Persistent=true\n"
            f"RandomizedDelaySec={'30s' if every else '5min'}\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        result = subprocess.run(["systemctl", "enable", "--now", f"{SCHEDULE_UNIT}.timer"],
                                capture_output=True, text=True)
        if result.returncode != 0:
            print(f"{RED}Could not enable the timer:{RESET} {result.stderr.strip()}")
            return 1
        print(f"{GREEN}Automatic conversion is on: {when}.{RESET}")
        print(f"  Command: {exec_line}")
        print(f"  Run now:  systemctl start {SCHEDULE_UNIT}.service")
        print(f"  Log:      journalctl -u {SCHEDULE_UNIT}.service")
        if "--delete" not in forward_flags:
            print(f"  {MAGENTA}Note:{RESET} originals are kept as *.mkv.bak.dovi_convert, which needs free space")
            print("        for a full copy per file. Add --backup --delete to keep only the small .dovi EL backup.")
        return 0

    def cmd_cleanup(self, recursive: bool = False) -> None:
        """Clean up backup files."""
        if recursive:
            print(f"{BOLD}Scanning for .bak.dovi_convert files (Recursive)...{RESET}")
        else:
            print(f"{BOLD}Scanning for .bak.dovi_convert files (Current Directory)...{RESET}")
        
        files: List[Path] = []
        total_size = 0
        cwd = Path.cwd()
        
        # Find backup files
        pattern = "**/*.mkv.bak.dovi_convert" if recursive else "*.mkv.bak.dovi_convert"
        
        for f in cwd.glob(pattern):
            parent_file = Path(str(f).replace(".bak.dovi_convert", ""))
            
            if parent_file.exists():
                files.append(f)
                total_size += get_file_size(f)
            else:
                print(f"{MAGENTA}Skipping Orphan Backup:{RESET} {f.name}")
        
        if not files:
            print("No valid backup files found.")
            return
        
        print(f"\n{BOLD}Files found:{RESET}")
        for f in files:
            print(f" - {f}")
        
        size_gb = human_size_gb(total_size)
        print(f"\nFound {BOLD}{len(files)} valid backups{RESET} utilizing {BOLD}{size_gb}{RESET}.")
        
        if self.config.auto_yes:
            print(f"{MAGENTA}Auto-Yes (-y) active. Deleting files...{RESET}")
            reply = "y"
        else:
            try:
                reply = input("Delete them? (y/N) ").strip().lower()
            except EOFError:
                reply = "n"
        
        if reply == "y":
            for f in files:
                f.unlink()
                print(f"Deleted: {f.name}")
        else:
            print("Cancelled.")
    
    def _inspect_mel_fast_pass(self, filepath: Path) -> bool:
        """Run a quick check for MEL to avoid full scan if possible. Returns True if MEL detected."""
        spinner = Spinner("Checking EL Structure (Pre-Flight)... ")
        spinner.start()
        
        mel_detected = False
        pf_hevc = filepath.parent / f"inspect_pf_{int(time.time())}_{os.getpid()}.hevc"
        pf_rpu = pf_hevc.with_suffix(".rpu")
        pf_json = pf_hevc.with_suffix(".json")
        
        try:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(filepath),
                 "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-t", "1",
                 str(pf_hevc)],
                capture_output=True,
                stdin=subprocess.DEVNULL
            )
            
            if pf_hevc.exists() and pf_hevc.stat().st_size > 0:
                subprocess.run(
                    ["dovi_tool", "extract-rpu", str(pf_hevc), "-o", str(pf_rpu)],
                    capture_output=True
                )
                
                if pf_rpu.exists() and pf_rpu.stat().st_size > 0:
                    # Use cwd + relative paths to avoid comma parsing issues
                    subprocess.run(
                        ["dovi_tool", "export", "-i", pf_rpu.name, "-d", f"all={pf_json.name}"],
                        capture_output=True,
                        cwd=filepath.parent
                    )
                    
                    if pf_json.exists() and pf_json.stat().st_size > 0:
                        content = pf_json.read_text()
                        if '"el_type":"MEL"' in content:
                            mel_detected = True
        except Exception as e:
            if self.config.debug_mode:
                self.media.log(f"MEL fast pass exception: {e}")
        
        pf_hevc.unlink(missing_ok=True)
        pf_rpu.unlink(missing_ok=True)
        pf_json.unlink(missing_ok=True)
        spinner.stop()
        
        if mel_detected:
            print(f"\r\033[KChecking EL Structure... Done (MEL Detected).")
            print("---------------------------------------------------")
            print(f"{BOLD}VERDICT:{RESET}    {GREEN}MEL (Minimal Enhancement Layer){RESET}")
            print("---------------------------------------------------")
            print(f"{BOLD}ADVISORY:{RESET}")
            print("File is identified as MEL (empty enhancement layer).")
            print("It contains no video data to discard.")
            print("Absolutely safe to convert.")
            print("=" * 51)
            print()
            return True
        
        print(f"\r\033[KChecking EL Structure... Done (FEL Detected - Proceeding).")
        return False

    def _inspect_extract_rpu_loop(self, filepath: Path, temp_rpu: Path) -> bool:
        """Handle RPU extraction with retry logic. Returns True on success."""
        use_safe_mode = self.config.safe_mode
        
        while True:
            if not use_safe_mode:
                spinner = Spinner("Extracting RPU... ")
                spinner.start()
                
                try:
                    ffmpeg_proc = subprocess.Popen(
                        ["ffmpeg", "-v", "error", "-i", str(filepath),
                         "-map", f"0:{self.video_info.track_id}",
                         "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE
                    )
                    self.active_procs.append(ffmpeg_proc)

                    dovi_proc = subprocess.Popen(
                        ["dovi_tool", "extract-rpu", "-", "-o", str(temp_rpu)],
                        stdin=ffmpeg_proc.stdout,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE
                    )
                    self.active_procs.append(dovi_proc)

                    ffmpeg_proc.stdout.close()
                    _, dovi_stderr = dovi_proc.communicate()
                    _, ffmpeg_stderr = ffmpeg_proc.communicate()

                    self.active_procs.clear()

                    ffmpeg_status = ffmpeg_proc.returncode
                    dovi_status = dovi_proc.returncode

                    if ffmpeg_status != 0:
                        status = 1
                        if self.config.debug_mode:
                            self.media.log(f"ffmpeg failed: {ffmpeg_stderr.decode() if ffmpeg_stderr else 'Unknown error'}")
                    else:
                        status = dovi_status
                except Exception:
                    self.active_procs.clear()
                    status = 1
                
                spinner.stop()
                
                if status == 0 and temp_rpu.exists() and temp_rpu.stat().st_size > 0:
                    print(f"\r\033[KExtracting RPU... Done.")
                    return True
                else:
                    print(f"\r\033[KExtracting RPU... {RED}Failed.{RESET}")
                    temp_rpu.unlink(missing_ok=True)
                    
                    if self.config.auto_yes:
                        print(f"{MAGENTA}Retrying with Safe Mode (Auto-Yes).{RESET}")
                        use_safe_mode = True
                        continue
                    else:
                        try:
                            reply = input("Retry using Safe Mode (Extraction to Disk)? [Y/n] ").strip().lower()
                        except EOFError:
                            reply = "n"
                        if reply in ("y", ""):
                            use_safe_mode = True
                            continue
                        else:
                            print(f"{RED}Aborted.{RESET}")
                            return False
            else:
                raw_temp = filepath.parent / f"inspect_temp_{int(time.time())}_{os.getpid()}.hevc"
                
                spinner = Spinner("Extracting Track (Safe Mode)... ")
                spinner.start()
                
                ret, _, _ = self.media.run_logged(
                    ["mkvextract", str(filepath), "tracks", f"{self.video_info.track_id}:{raw_temp}"]
                )
                spinner.stop()
                
                if ret != 0:
                    print(f"\n{RED}Extracting Track Failed.{RESET}")
                    raw_temp.unlink(missing_ok=True)
                    return False
                
                print(f"\r\033[KExtracting Track... Done.")
                
                spinner = Spinner("Extracting RPU... ")
                spinner.start()
                
                ret, _, _ = self.media.run_logged(
                    ["dovi_tool", "extract-rpu", str(raw_temp), "-o", str(temp_rpu)]
                )
                spinner.stop()
                raw_temp.unlink(missing_ok=True)
                
                if ret == 0 and temp_rpu.exists() and temp_rpu.stat().st_size > 0:
                    print(f"\r\033[KExtracting RPU... Done.")
                    return True
                else:
                    print(f"\n{RED}RPU Extraction Failed.{RESET}")
                    temp_rpu.unlink(missing_ok=True)
                    return False

    def _inspect_analyze_peak(self, temp_json: Path) -> Tuple[int, int]:
        """Analyze L1 metadata for peak brightness. Returns (peak_nits, frame_count)."""
        spinner = Spinner("Calculating Peak Brightness (99.9th)... ")
        spinner.start()
        
        try:
            # 1. Try Fast Stream Parser (Low Memory)
            max_vals = self._extract_l1_stream(temp_json)
            
            if not max_vals:
                # 2. Fallback to Deep JSON Parse
                if self.config.debug_mode:
                    print(f"\n{MAGENTA}[!] Fast stream scan failed. Falling back to deep JSON parse...{RESET}")
                
                json_content = temp_json.read_text()
                data = json.loads(json_content)
                
                max_vals = []
                find_l1_values(data, max_vals)
            
            max_vals.sort()
            frame_count = len(max_vals)
            if frame_count > 0:
                idx = int(frame_count * 0.999)
                robust_peak = max_vals[min(idx, len(max_vals) - 1)]
            else:
                robust_peak = 0
                
        except Exception:
            frame_count = 0
            robust_peak = 0
        
        spinner.stop()
        
        if robust_peak > 0:
            robust_peak = pq_to_nits(robust_peak)
            
        return robust_peak, frame_count

    def _inspect_print_report(self, filepath: Path, peak_nits: int, frame_count: int) -> None:
        """Print the final inspection report."""
        print(f"\r\033[KCalculating Peak Brightness... Done.")
        
        bl_peak, is_default = self.media.get_bl_peak(filepath)
        threshold = bl_peak + 50
        
        if frame_count == 0:
            verdict = f"{MAGENTA}NO L1 METADATA{RESET}"
            advisory = f"{RED}WARNING:{RESET} No valid L1 brightness metadata found in FEL.\nThis is unusual for non-MEL files. Proceed with caution."
            robust_peak_str = "N/A"
        elif peak_nits > threshold:
            verdict = f"{RED}COMPLEX FEL (Active Brightness Expansion){RESET}"
            diff = peak_nits - bl_peak
            advisory = f"{BOLD}ADVISORY:{RESET}\nFEL Peak ({peak_nits} nits) exceeds Base Layer ({bl_peak} nits) by {diff} nits.\nThis indicates active brightness expansion in the FEL.\nConversion will likely cause clipping or tone-mapping errors."
            robust_peak_str = str(peak_nits)
        else:
            verdict = f"{GREEN}SIMPLE / SAFE{RESET}"
            advisory = f"{BOLD}ADVISORY:{RESET}\nFEL Peak ({peak_nits} nits) is within safe range of Base Layer ({bl_peak} nits).\nSafe to convert."
            robust_peak_str = str(peak_nits)
        
        default_suffix = " (default)" if is_default else ""
        print(f"{'Base Layer Peak (MaxCLL):':<26} {bl_peak} nits{default_suffix}")
        print(f"{'L1 Analysis:':<26} {frame_count} frames analyzed")
        print(f"{'FEL Peak Brightness:':<26} {robust_peak_str} nits")
        
        if frame_count == 0:
            print(f"{'Brightness Expansion:':<26} N/A")
        elif peak_nits > threshold:
            print(f"{'Brightness Expansion:':<26} {RED}+{diff} nits (Active){RESET}")
        else:
            print(f"{'Brightness Expansion:':<26} {GREEN}None (Safe){RESET}")
        print("---------------------------------------------------")
        print(f"{BOLD}VERDICT:{RESET}    {verdict}")
        print("---------------------------------------------------")
        print(advisory)
        print("=" * 51)
        print()

    def cmd_inspect(self, filepath: Path) -> None:
        """Full frame-by-frame RPU inspection."""
        if not filepath.exists():
            print(f"{RED}Error: File '{filepath}' not found.{RESET}")
            return
        
        # Basic validation
        self.video_info = self.media.get_video_info(filepath)
        mi = self.video_info.mi_info_string
        
        if "dvhe.07" not in mi and "Profile 7" not in mi:
            print(f"{RED}Error: File is not Dolby Vision Profile 7.{RESET}")
            print(f"Detected: {self.dovi_status} (Info: {mi})")
            return
        
        print()
        print("=" * 51)
        print("FULL RPU STRUCTURE INSPECTION")
        print("=" * 51)
        print(f"File:       {BOLD}{filepath.name}{RESET}")
        print("Format:     DV Profile 7 (Scanning...)")
        print("---------------------------------------------------")
        
        # 1. MEL Fast Pass
        if self._inspect_mel_fast_pass(filepath):
            return
            
        # 2. Extract RPU
        ts = int(time.time())
        temp_rpu = filepath.parent / f"inspect_{ts}_{os.getpid()}.rpu"
        temp_json = filepath.parent / f"inspect_{ts}_{os.getpid()}.json"
        self.temp_files.extend([temp_rpu, temp_json])
        
        if not self._inspect_extract_rpu_loop(filepath, temp_rpu):
            return
            
        # 3. Export Metadata
        spinner = Spinner("Exporting Metadata... ")
        spinner.start()
        
        # Use cwd + relative paths to avoid comma parsing issues
        ret, _, _ = self.media.run_logged(
            ["dovi_tool", "export", "-i", temp_rpu.name, "-d", f"all={temp_json.name}"],
            cwd=filepath.parent
        )
        
        spinner.stop()
        temp_rpu.unlink(missing_ok=True)
        
        if ret != 0 or not temp_json.exists() or temp_json.stat().st_size == 0:
            print(f"\r\033[KExporting Metadata... {RED}Failed.{RESET}")
            temp_json.unlink(missing_ok=True)
            return
        
        print(f"\r\033[KExporting Metadata... Done.")
        
        # 4. Analyze
        peak_nits, frame_count = self._inspect_analyze_peak(temp_json)
        temp_json.unlink(missing_ok=True)
        
        # 5. Print Report
        self._inspect_print_report(filepath, peak_nits, frame_count)


# =============================================================================
# ARGUMENT PARSING
# =============================================================================

# Valid flags per command - derived from FLAGS registry
COMMAND_FLAGS = {
    cmd: {f.field for f in FLAGS if cmd in f.commands}
    for cmd in ["convert", "scan", "inspect", "cleanup", "update-check", "backup", "restore",
                "setup", "status", "auto", "schedule", "jellyfin", "web"]
}
COMMAND_FLAGS["help"] = set()  # help takes no flags

# Legacy command mapping for helpful error messages
LEGACY_COMMANDS = {
    "-convert": "convert",
    "-scan": "scan",
    "-check": "scan",
    "-batch": "convert",  # batch merged into convert
    "-inspect": "inspect",
    "-cleanup": "cleanup",
    "-update-check": "update-check",
    "-help": "help",
}


def parse_args(argv: List[str]) -> ParsedArgs:
    """Parse command-line arguments into structured result."""
    parsed = ParsedArgs()
    args = argv[1:]  # Skip script name

    if not args:
        return parsed  # No command

    # Handle --help anywhere in arguments
    if "--help" in args:
        HelpText.print_help()
        sys.exit(0)

    # Check for legacy command syntax
    if args[0] in LEGACY_COMMANDS:
        new_cmd = LEGACY_COMMANDS[args[0]]
        print(f"{RED}Error: '{args[0]}' syntax was removed in v8.0.0{RESET}")
        print(f"Use instead: dovi_convert {new_cmd} ...")
        print(f"Run 'dovi_convert help' for the new syntax.")
        sys.exit(1)

    # Extract command
    parsed.command = args[0]
    rest = args[1:]

    # Parse flags and arguments using FLAGS registry
    i = 0
    while i < len(rest):
        arg = rest[i]

        # Look up flag in registry
        flag = FLAGS_BY_LONG.get(arg) or FLAGS_BY_SHORT.get(arg)

        if flag:
            if flag.takes_value:
                # Check if next arg exists and isn't a flag
                has_value = (i + 1 < len(rest) and not rest[i + 1].startswith("-"))

                if has_value:
                    value = rest[i + 1]
                    # Handle type conversion based on field
                    if flag.field in ("temp_dir", "output_dir"):
                        setattr(parsed, flag.field, Path(value))
                    elif flag.field == "backup_source":
                        parsed.backup_source = value
                    elif flag.field in ("schedule_time", "schedule_every", "jellyfin_url", "jellyfin_key",
                                        "jellyfin_map", "web_port", "web_host"):
                        setattr(parsed, flag.field, value)
                    elif flag.field == "recursive":
                        parsed.recursive = True
                        try:
                            parsed.recursive_depth = int(value)
                        except ValueError:
                            print(f"{RED}Error: --recursive requires an integer depth.{RESET}")
                            sys.exit(1)
                    i += 2
                elif flag.optional_value:
                    # Flag like -r without a number
                    if flag.field == "recursive":
                        parsed.recursive = True
                        parsed.recursive_depth = flag.default_value
                    i += 1
                else:
                    print(f"{RED}Error: {arg} requires an argument.{RESET}")
                    sys.exit(1)
            else:
                # Boolean flag
                setattr(parsed, flag.field, True)
                i += 1
            continue

        # Unknown flag
        if arg.startswith("-"):
            print(f"{RED}Error: Unknown flag '{arg}'{RESET}")
            print("Run 'dovi_convert help' for available options.")
            sys.exit(1)

        # Positional argument (file or directory)
        path = Path(arg)
        if path.is_dir():
            parsed.directories.append(path)
        else:
            # Treat as file (let command handle non-existent paths)
            parsed.files.append(path)

        i += 1

    return parsed


def apply_library(app: 'DoviConvertApp', parsed: ParsedArgs) -> bool:
    """--library: add the saved media folders as recursive directory inputs."""
    dirs = app.resolve_library_dirs()
    if not dirs:
        print(f"{RED}Error: No media folders found. Run 'dovi_convert setup' first.{RESET}")
        return False
    parsed.directories.extend(d for d in dirs if d not in parsed.directories)
    if not parsed.recursive:
        parsed.recursive = True
        parsed.recursive_depth = LIBRARY_RECURSIVE_DEPTH
    print(f"{BLUE}Using media folders: {', '.join(str(d) for d in dirs)}{RESET}")
    return True


def dispatch_command(app: 'DoviConvertApp', parsed: ParsedArgs) -> int:
    """Route to appropriate command handler. Returns exit code."""
    
    # Validate flags are applicable to this command
    if parsed.command and parsed.command not in ("help", ""):
        allowed = COMMAND_FLAGS.get(parsed.command, set())
        
        # Map of flag names to their display names and values
        # Validate using FLAGS registry
        for flag in FLAGS:
            value = getattr(parsed, flag.field, None)
            # Special case: recursive stores bool in .recursive, depth in .recursive_depth
            if flag.field == "recursive":
                value = parsed.recursive

            if value and flag.field not in allowed:
                print(f"{RED}Error: {flag.long} is not applicable to '{parsed.command}' command.{RESET}")
                return 1
    
    # Transfer parsed flags to app config
    app.config.force_mode = parsed.force
    app.config.safe_mode = parsed.safe
    app.config.auto_yes = parsed.yes
    app.config.debug_mode = parsed.debug
    app.config.include_simple = parsed.include_simple
    app.config.delete_backup = parsed.delete_backup
    app.config.hdr10_mode = parsed.hdr10
    app.config.candidates_only = parsed.candidates_only
    app.config.verbose_mode = parsed.verbose
    app.config.create_backup = parsed.create_backup
    app.config.temp_dir = parsed.temp_dir
    app.config.output_dir = parsed.output_dir
    app.config.backup_source = Path(parsed.backup_source) if parsed.backup_source else None
    app.config.refresh_cache = parsed.refresh

    # Validate temp/output dirs if specified
    if parsed.temp_dir:
        if not parsed.temp_dir.exists():
            print(f"{RED}Error: Temp directory does not exist: {parsed.temp_dir}{RESET}")
            return 1
        if not parsed.temp_dir.is_dir():
            print(f"{RED}Error: Temp path is not a directory: {parsed.temp_dir}{RESET}")
            return 1
        # Writability check
        try:
            test_file = parsed.temp_dir / ".dovi_convert_write_test"
            test_file.touch()
            test_file.unlink()
        except Exception:
            print(f"{RED}Error: Temp directory is not writable: {parsed.temp_dir}{RESET}")
            return 1
    
    if parsed.output_dir:
        try:
            parsed.output_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"{RED}Error: Could not create output directory: {parsed.output_dir}{RESET}")
            print(f"       {e}")
            return 1
        if not parsed.output_dir.is_dir():
            print(f"{RED}Error: Output path is not a directory: {parsed.output_dir}{RESET}")
            return 1
        # Writability check
        try:
            test_file = parsed.output_dir / ".dovi_convert_write_test"
            test_file.touch()
            test_file.unlink()
        except Exception:
            print(f"{RED}Error: Output directory is not writable: {parsed.output_dir}{RESET}")
            return 1
    
    # Dispatch to command handlers
    app.current_command = parsed.command

    if parsed.command == "":
        UpdateChecker.check_foreground()
        HelpText.print_usage()
        UpdateChecker.check_background()
        return 0

    elif parsed.command == "help":
        UpdateChecker.check_foreground()
        HelpText.print_help()
        return 0
    
    elif parsed.command == "setup":
        return app.cmd_setup(parsed.directories + [p for p in parsed.files], parsed.skip_install)

    elif parsed.command == "status":
        for p in parsed.files:
            print(f"{RED}Error: '{p}' is not a folder.{RESET}")
            return 1
        if parsed.json:
            # Machine-readable report on stdout; all notices and progress go to stderr
            real_stdout = sys.stdout
            with redirect_stdout(sys.stderr):
                dirs = app.resolve_library_dirs(parsed.directories)
                return app.cmd_status(dirs, verbose=parsed.verbose, refresh=parsed.refresh,
                                      json_out=real_stdout)
        dirs = app.resolve_library_dirs(parsed.directories)
        return app.cmd_status(dirs, verbose=parsed.verbose, refresh=parsed.refresh)

    elif parsed.command == "auto":
        if parsed.files:
            # Only these files (e.g. from the web hook); settle time is shorter
            return app.cmd_auto([], only_files=[p.resolve() for p in parsed.files],
                                settle_minutes=HOOK_SETTLE_MINUTES)
        return app.cmd_auto(app.resolve_library_dirs(parsed.directories, discover=False))

    elif parsed.command == "web":
        try:
            port = int(parsed.web_port or WEB_DEFAULT_PORT)
        except ValueError:
            print(f"{RED}Error: --port must be a number.{RESET}")
            return 1
        if parsed.web_uninstall:
            return WebUI.uninstall_service()
        if parsed.web_install:
            WebUI(parsed.web_host or "0.0.0.0", port)  # makes sure a login key exists
            return WebUI.install_service(port)
        ui = WebUI(parsed.web_host or "0.0.0.0", port)
        if parsed.web_show_link:
            for h in WebUI.local_addresses():
                print(f"Web page:  http://{h}:{port}/?key={ui.token}")
                print(f"Hook URL:  http://{h}:{port}/api/hook?key={ui.token}")
            return 0
        return ui.serve()

    elif parsed.command == "jellyfin":
        return app.cmd_jellyfin(parsed.jellyfin_url, parsed.jellyfin_key, parsed.jellyfin_map, parsed.jellyfin_off)

    elif parsed.command == "schedule":
        action = parsed.files[0].name if parsed.files else ""
        forward = []
        if parsed.create_backup:
            forward.append("--backup")
        if parsed.delete_backup:
            forward.append("--delete")
        if parsed.include_simple:
            forward.append("--include-simple")
        if parsed.temp_dir:
            forward += ["--temp", str(parsed.temp_dir.resolve())]
        return app.cmd_schedule(action, parsed.schedule_time, forward, parsed.schedule_every)

    elif parsed.command == "scan":
        if parsed.library:
            if not apply_library(app, parsed):
                return 1
        inputs = parsed.files + parsed.directories
        files = app.collect_inputs(
            [str(p) for p in inputs] if inputs else [],
            "scan",
            parsed.recursive_depth
        )
        if len(files) == 1:
            app.cmd_check_single(files[0])
        else:
            app.cmd_check_all(parsed.recursive_depth, files if inputs else None)
        return 0
    
    elif parsed.command == "convert":
        if parsed.library:
            if not apply_library(app, parsed):
                return 1
        if not (parsed.files or parsed.directories):
            print("Usage: dovi_convert convert [file|dir] ...")
            return 1
        
        # Determine mode: directories trigger batch-style pre-scan
        inputs = parsed.files + parsed.directories
        batch_mode = len(parsed.directories) > 0
        
        # --hdr10 restriction in batch mode
        if batch_mode and parsed.hdr10:
            print(f"{RED}Error: --hdr10 is not available when processing directories.{RESET}")
            print("       HDR10 conversion should be done one file at a time.")
            return 1
        
        # Warn if --recursive used without directories
        if parsed.recursive and not parsed.directories:
            print(f"{MAGENTA}Note: --recursive ignored (no directories provided).{RESET}")
        
        # Block mixed inputs (files + directories) with -o to prevent output path collisions
        if batch_mode and app.config.output_dir and parsed.files:
            print(f"{RED}Error: Cannot use -o with mixed directories and files.{RESET}")
            print(f"  Reason: Files with the same name could overwrite each other in the output folder.")
            print(f"  Solution: Run directories and files separately:")
            print(f"    dovi convert {parsed.directories[0]} -o {app.config.output_dir}")
            print(f"    dovi convert {parsed.files[0]} -o {app.config.output_dir}")
            return 1
        
        files = app.collect_inputs(
            [str(p) for p in inputs],
            "convert",
            parsed.recursive_depth
        )
        if not files:
            print(f"{RED}Error: No valid MKV files found.{RESET}")
            return 1
        
        if batch_mode:
            # Batch-style: pre-scan with summary and confirmation
            source_dirs = parsed.directories if parsed.directories else None
            app.cmd_batch(parsed.recursive_depth, files, source_dirs)
            return 0
        elif len(files) == 1:
            return app.cmd_convert(files[0], "manual")
        else:
            # Multiple explicit files: inline processing
            success_count = 0
            fail_list = []
            for idx, filepath in enumerate(files, 1):
                print(f"\n{'=' * 51}")
                print(f"[{idx}/{len(files)}] {filepath.name}")
                print("=" * 51)
                result = app.cmd_convert(filepath, "manual")
                if result == 0:
                    success_count += 1
                elif result == 130:
                    break
                else:
                    fail_list.append(filepath.name)
            print(f"\n{'=' * 51}")
            print(f"Processed {success_count} of {len(files)} files.")
            if fail_list:
                print(f"Failed: {', '.join(fail_list)}")
            print("=" * 51)
            print()
            return 0 if not fail_list else 1
    
    elif parsed.command == "inspect":
        if not parsed.files:
            print("Usage: dovi_convert inspect [file]")
            return 1
        app.cmd_inspect(parsed.files[0])
        return 0
    
    elif parsed.command == "backup":
        if not parsed.files:
            print("Usage: dovi_convert backup <file>")
            return 1
        if len(parsed.files) > 1:
            print(f"{RED}Error: backup command only supports single files.{RESET}")
            return 1
        return app.cmd_backup(parsed.files[0])

    elif parsed.command == "restore":
        if not parsed.files:
            print("Usage: dovi_convert restore <file>")
            return 1
        if len(parsed.files) > 1:
            print(f"{RED}Error: restore command only supports single files.{RESET}")
            return 1
        return app.cmd_restore(parsed.files[0])

    elif parsed.command == "cleanup":
        app.cmd_cleanup(parsed.recursive)
        return 0

    elif parsed.command == "update-check":
        UpdateChecker.check_manual()
        return 0
    
    else:
        print(f"{RED}Unknown command: {parsed.command}{RESET}")
        print("Run 'dovi_convert help' for available commands.")
        return 1


# =============================================================================
# MAIN ENTRY POINT
# =============================================================================

def main() -> None:
    """Main entry point."""
    # Pre-flight: Ghost directory check
    try:
        Path.cwd()
    except OSError:
        print(f"{RED}Error: Ghost directory detected.{RESET} Please 'cd .' or restart terminal.")
        sys.exit(1)
    
    # Parse arguments first, so the dependency check can depend on the command
    parsed = parse_args(sys.argv)

    # Pre-flight: Dependency check
    # - setup handles dependencies itself
    # - status only needs mediainfo
    # - help/usage/update-check need nothing
    if parsed.command in ("setup", "help", "", "update-check", "schedule", "jellyfin"):
        missing = []
    elif parsed.command in ("status", "web"):
        missing = DependencyManager.find_missing(DependencyManager.STATUS_DEPS)
    else:
        missing = DependencyManager.find_missing()
    if missing:
        print(f"{RED}Missing dependencies:{RESET} {' '.join(missing)}")
        print(f"Tip: '{BOLD}dovi_convert setup{RESET}' checks and installs everything in one go.")
        print()
        try:
            reply = input("Would you like to install them automatically? (y/N) ").strip().lower()
        except EOFError:
            reply = "n"
        
        if reply == "y":
            if sys.platform == "darwin" and not shutil.which("brew"):
                print()
                print(f"{MAGENTA}Homebrew is not installed.{RESET}")
                print("It's the recommended way to install dependencies on macOS.")
                print()
                print("Install it from: https://brew.sh")
                print()
                print("Then run dovi_convert again.")
                sys.exit(1)
            DependencyManager.install_dependencies(missing)
        else:
            print()
            print("Please install the missing dependencies manually:")
            for dep in missing:
                if dep == "dovi_tool":
                    print(f"  - dovi_tool: https://github.com/quietvoid/dovi_tool")
                else:
                    print(f"  - {dep}")
            
            if sys.platform == "darwin" and not shutil.which("brew"):
                print()
                print("Tip: Install Homebrew (https://brew.sh) - a universal package manager.")
                print("     Once installed, dovi_convert will use it to install dependencies automatically.")
            sys.exit(1)
    
    # Create app with config
    config = Config(debug_mode=parsed.debug)
    app = DoviConvertApp(config)
    
    # Dispatch command
    exit_code = dispatch_command(app, parsed)

    # Let Jellyfin know about converted files right away
    Jellyfin.notify(app.converted_paths)
    
    # Trigger background update check on clean exit
    UpdateChecker.check_background()
    
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
