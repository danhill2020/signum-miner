#!/usr/bin/env python3
"""Signum Miner desktop UI.

A control panel around the ``signum-miner`` and ``signum-plotter`` binaries:

* **Dashboard** – live status parsed from the miner's log output (block,
  scoop, round time, read speed, capacity, accepted deadlines, pool state,
  unreadable plots), a round-time history chart, a per-drive table from the
  disk-health report and the periodic metrics report.
* **Config** – a typed editor for ``config.yaml`` that keeps the comments and
  order of the file intact, with a *Validate* button that runs
  ``signum-miner --check``.
* **Plotter** – creates new plot files with ``signum-plotter`` on the CPU or a
  GPU, continuing after the account's existing plots.
* **Logs** – the raw miner output with level colouring and a level filter.

The pure-logic parts (``ConfigDocument``, ``LogStats``, ``PlotterStats``,
``find_binary`` ...) have no GUI dependency so they can be unit tested; see
``tests/ui``.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:  # the GUI toolkit is optional for importing the logic in tests
    import tkinter as tk
    from tkinter import filedialog, messagebox
    import customtkinter as ctk
except ImportError:  # pragma: no cover - exercised only without Tk
    tk = None  # type: ignore[assignment]
    ctk = None  # type: ignore[assignment]

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]

import yaml

APP_NAME = "Signum Miner"
HERE = Path(__file__).resolve().parent
LOGO_PATH = HERE / "src" / "windows" / "miner_logo.ico"
NONCE_BYTES = 262144

# ---------------------------------------------------------------------------
# Signum palette.  The green is the colour of the Signum "S" in the bundled
# logo (rgb 2,160,58); the dark surfaces are tinted towards it so the accent
# sits naturally on them.
# ---------------------------------------------------------------------------
SIGNUM_GREEN = "#02A03A"
SIGNUM_GREEN_HOVER = "#13B84F"
SIGNUM_GREEN_DARK = "#067A30"
BG = "#0D1512"
SURFACE = "#15211B"
SURFACE_ALT = "#1C2B23"
BORDER = "#27392F"
TEXT = "#E9F3EC"
TEXT_MUTED = "#93AD9C"
WARN = "#E3B341"
ERROR = "#F06A5A"


def apply_signum_theme() -> None:
    """Recolour CustomTkinter's built-in green theme to the Signum palette."""
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("green")
    t = ctk.ThemeManager.theme
    t["CTk"]["fg_color"] = [BG, BG]
    t["CTkToplevel"]["fg_color"] = [BG, BG]
    t["CTkFrame"]["fg_color"] = [SURFACE, SURFACE]
    t["CTkFrame"]["top_fg_color"] = [SURFACE_ALT, SURFACE_ALT]
    t["CTkFrame"]["border_color"] = [BORDER, BORDER]
    t["CTkButton"]["fg_color"] = [SIGNUM_GREEN, SIGNUM_GREEN]
    t["CTkButton"]["hover_color"] = [SIGNUM_GREEN_HOVER, SIGNUM_GREEN_HOVER]
    t["CTkButton"]["text_color"] = ["#06130B", "#06130B"]
    t["CTkButton"]["text_color_disabled"] = [TEXT_MUTED, TEXT_MUTED]
    t["CTkLabel"]["text_color"] = [TEXT, TEXT]
    t["CTkEntry"]["fg_color"] = [BG, BG]
    t["CTkEntry"]["border_color"] = [BORDER, BORDER]
    t["CTkEntry"]["text_color"] = [TEXT, TEXT]
    t["CTkEntry"]["placeholder_text_color"] = [TEXT_MUTED, TEXT_MUTED]
    t["CTkTextbox"]["fg_color"] = [BG, BG]
    t["CTkTextbox"]["border_color"] = [BORDER, BORDER]
    t["CTkTextbox"]["text_color"] = [TEXT, TEXT]
    t["CTkTextbox"]["scrollbar_button_color"] = [BORDER, BORDER]
    t["CTkTextbox"]["scrollbar_button_hover_color"] = [SIGNUM_GREEN_DARK, SIGNUM_GREEN_DARK]
    t["CTkSwitch"]["progress_color"] = [SIGNUM_GREEN, SIGNUM_GREEN]
    t["CTkSwitch"]["button_color"] = [TEXT, TEXT]
    t["CTkSwitch"]["button_hover_color"] = [TEXT, TEXT]
    t["CTkSwitch"]["fg_color"] = [BORDER, BORDER]
    t["CTkSwitch"]["text_color"] = [TEXT, TEXT]
    t["CTkOptionMenu"]["fg_color"] = [SURFACE_ALT, SURFACE_ALT]
    t["CTkOptionMenu"]["button_color"] = [SIGNUM_GREEN_DARK, SIGNUM_GREEN_DARK]
    t["CTkOptionMenu"]["button_hover_color"] = [SIGNUM_GREEN, SIGNUM_GREEN]
    t["CTkOptionMenu"]["text_color"] = [TEXT, TEXT]
    t["CTkScrollableFrame"]["label_fg_color"] = [SURFACE_ALT, SURFACE_ALT]
    t["CTkScrollbar"]["button_color"] = [BORDER, BORDER]
    t["CTkScrollbar"]["button_hover_color"] = [SIGNUM_GREEN_DARK, SIGNUM_GREEN_DARK]
    t["CTkSegmentedButton"]["selected_color"] = [SIGNUM_GREEN, SIGNUM_GREEN]
    t["CTkSegmentedButton"]["selected_hover_color"] = [SIGNUM_GREEN_HOVER, SIGNUM_GREEN_HOVER]
    t["CTkSegmentedButton"]["unselected_color"] = [SURFACE_ALT, SURFACE_ALT]
    t["CTkSegmentedButton"]["unselected_hover_color"] = [BORDER, BORDER]
    t["CTkSegmentedButton"]["fg_color"] = [BORDER, BORDER]
    t["CTkSegmentedButton"]["text_color"] = [TEXT, TEXT]
    t["CTkProgressBar"]["fg_color"] = [BORDER, BORDER]
    t["CTkProgressBar"]["progress_color"] = [SIGNUM_GREEN, SIGNUM_GREEN]


# ---------------------------------------------------------------------------
# Config file handling that keeps comments and ordering
# ---------------------------------------------------------------------------

KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:(.*)$")


def yaml_scalar(value) -> str:
    """Render a scalar the way a human would write it in config.yaml."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    s = str(value)
    if s == "" or re.search(r"[:#'\"\[\]{}\\]|^\s|\s$", s) or s.lower() in (
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "null",
        "~",
    ):
        return "'" + s.replace("'", "''") + "'"
    return s


def _split_value_comment(rest: str) -> tuple[str, str]:
    """Split ``value   # comment`` into (value, comment) respecting quotes."""
    in_quote = None
    for i, ch in enumerate(rest):
        if in_quote:
            if ch == in_quote:
                in_quote = None
        elif ch in ("'", '"'):
            in_quote = ch
        elif ch == "#" and (i == 0 or rest[i - 1].isspace()):
            return rest[:i].rstrip(), rest[i:]
    return rest.rstrip(), ""


class ConfigDocument:
    """A ``config.yaml`` kept as text so edits do not destroy comments."""

    def __init__(self, text: str = ""):
        self.lines = text.splitlines()

    @classmethod
    def load(cls, path: Path) -> "ConfigDocument":
        return cls(path.read_text(encoding="utf-8-sig"))

    def text(self) -> str:
        return "\n".join(self.lines) + ("\n" if self.lines else "")

    def save(self, path: Path) -> None:
        path.write_text(self.text(), encoding="utf-8")

    def data(self) -> dict:
        return yaml.safe_load(self.text()) or {}

    # -- locating blocks -------------------------------------------------
    def _find(self, key: str) -> Optional[int]:
        for i, line in enumerate(self.lines):
            m = KEY_RE.match(line)
            if m and m.group(1) == key:
                return i
        return None

    def _block_end(self, start: int) -> int:
        """Index one past the last line belonging to the block at ``start``."""
        end = start + 1
        while end < len(self.lines):
            line = self.lines[end]
            if line.strip() == "" or line[0] in " \t":
                end += 1
                continue
            break
        # Blank lines between blocks stay with the next block.
        while end > start + 1 and self.lines[end - 1].strip() == "":
            end -= 1
        return end

    # -- editing ---------------------------------------------------------
    def set_scalar(self, key: str, value) -> None:
        rendered = yaml_scalar(value)
        idx = self._find(key)
        if idx is None:
            self.lines.append(f"{key}: {rendered}")
            return
        m = KEY_RE.match(self.lines[idx])
        assert m
        old_value, comment = _split_value_comment(m.group(2).strip())
        if old_value == "" and self._block_end(idx) > idx + 1:
            # Was a block (list/map); collapse it to a scalar.
            del self.lines[idx + 1 : self._block_end(idx)]
        pad = ""
        if comment:
            # Keep the comment roughly where it was.
            old_width = len(f"{key}: {old_value}")
            pad = " " * max(1, len(m.group(0)) - len(comment) - old_width)
        self.lines[idx] = f"{key}: {rendered}{pad}{comment}".rstrip()

    def _set_block(self, key: str, body: list[str]) -> None:
        idx = self._find(key)
        if idx is None:
            if self.lines and self.lines[-1].strip():
                self.lines.append("")
            self.lines.append(f"{key}:")
            self.lines.extend(body)
            return
        m = KEY_RE.match(self.lines[idx])
        assert m
        _, comment = _split_value_comment(m.group(2).strip())
        end = self._block_end(idx)
        head = f"{key}:" + (f"  {comment}" if comment else "")
        self.lines[idx:end] = [head] + body

    def set_list(self, key: str, items: list) -> None:
        self._set_block(key, [f"  - {yaml_scalar(v)}" for v in items])

    def set_map(self, key: str, mapping: dict) -> None:
        self._set_block(key, [f"  {yaml_scalar(k)}: {yaml_scalar(v)}" for k, v in mapping.items()])

    def remove(self, key: str) -> None:
        idx = self._find(key)
        if idx is not None:
            del self.lines[idx : self._block_end(idx)]


# ---------------------------------------------------------------------------
# Option metadata for the typed editor
# ---------------------------------------------------------------------------


@dataclass
class Option:
    key: str
    label: str
    kind: str  # "str" | "int" | "bool" | "choice" | "list" | "map"
    help: str = ""
    choices: tuple = ()
    default: object = None


def choice_value(opt: "Option", value) -> str:
    """The menu entry for a choice option's YAML value.

    YAML 1.1 (PyYAML) reads an unquoted `off` as the boolean False, so a
    hand-written `logfile_log_level: off` must still show (and save) as "off"
    rather than "false", which the miner would ignore and fall back to its
    default level.
    """
    if isinstance(value, bool):
        value = "on" if value else "off"
    text = str(value).lower()
    return text if text in opt.choices else str(opt.default)


OPTION_GROUPS: list[tuple[str, list[Option]]] = [
    (
        "Pool and plots",
        [
            Option("url", "Pool / wallet URL", "str", "e.g. https://pool.example.com:8080", default=""),
            Option("plot_dirs", "Plot directories", "list", "One directory per line", default=[]),
            Option(
                "account_id_to_secret_phrase",
                "Solo mining passphrases",
                "map",
                "account id: passphrase (leave empty for pool mining)",
                default={},
            ),
        ],
    ),
    (
        "Performance",
        [
            Option("cpu_threads", "Hashing threads", "int", "0 = all cores", default=0),
            Option("cpu_worker_task_count", "CPU worker tasks", "int", "buffers in flight, 4 is good", default=4),
            Option("io_buffer_size", "Read size (bytes)", "int", "multiple of 4096; 16 MiB = 16777216", default=16777216),
            Option("hdd_use_direct_io", "Direct I/O", "bool", "bypass the page cache (recommended)", default=True),
            Option("hdd_reader_thread_count", "Reader threads", "int", "0 = one per drive", default=0),
            Option("hdd_wakeup_after", "Drive wake-up (s)", "int", "read every drive after this idle time; 0 = off", default=240),
            Option("cpu_thread_pinning", "Pin hashing threads", "bool", default=False),
        ],
    ),
    (
        "Mining",
        [
            Option("submit_only_best", "Submit only best deadline", "bool", default=True),
            Option("early_submit_deadline", "Submit immediately below (s)", "int", "a deadline this short is sent at once; 0 = off", default=600),
            Option("target_deadline", "Target deadline (s)", "int", "only submit deadlines below this", default=4294967295),
            Option("get_mining_info_interval", "Poll interval (ms)", "int", default=3000),
            Option("timeout", "Request timeout (ms)", "int", default=5000),
            Option("capacity_check_interval", "Rescan plots every (s)", "int", default=21600),
            Option("plot_missing_grace", "Keep missing plots for (s)", "int", "retry a vanished plot before dropping it", default=3600),
            Option("send_proxy_details", "Send proxy headers", "bool", "X-Capacity / X-Miner for proxies", default=False),
            Option(
                "account_id_to_target_deadline",
                "Per-account target deadlines",
                "map",
                "account id: deadline",
                default={},
            ),
        ],
    ),
    (
        "Logging and monitoring",
        [
            Option(
                "status_listen",
                "Status endpoint",
                "str",
                "e.g. 0.0.0.0:9100 to watch this miner from the GUI on another PC; empty = off",
                default="",
            ),
            Option("console_log_level", "Console level", "choice", choices=("off", "error", "warn", "info", "debug", "trace"), default="info"),
            Option("logfile_log_level", "Log file level", "choice", choices=("off", "error", "warn", "info", "debug", "trace"), default="warn"),
            Option("logfile_max_count", "Log files to keep", "int", default=10),
            Option("logfile_max_size", "Log file size (MiB)", "int", default=20),
            Option("show_progress", "Progress bar (terminal only)", "bool", default=True),
            Option("show_drive_stats", "Per-drive speed lines", "bool", default=False),
        ],
    ),
]


# ---------------------------------------------------------------------------
# Log parsing for the dashboard
# ---------------------------------------------------------------------------

LEVEL_RE = re.compile(r"\[(TRACE|DEBUG|INFO|WARN|ERROR)\s*\]")
# The default console pattern is verbose; show "time level message" instead.
COMPACT_RE = re.compile(
    r"^\r?(?P<time>\d\d:\d\d:\d\d)(?:\.\d+)?(?:[+-]\d{4})?\s+\[(?P<level>TRACE|DEBUG|INFO|WARN|ERROR)\s*\]"
    r"(?:\s+\[[^\]]*\])*\s*(?:-\s*[\w:]+:)?\s?(?P<msg>.*)$"
)
BLOCK_RE = re.compile(r"new block: height=(\d+), scoop=(\d+)")
ROUND_RE = re.compile(r"round finished: roundtime=(\d+)ms, speed=([\d.]+)MiB/s")
ACCEPTED_RE = re.compile(r"deadline accepted: account=(\d+), nonce=(\d+), deadline=(\d+)")
NOT_ACCEPTED_RE = re.compile(r"submission not accepted|deadlines mismatch")
CAPACITY_RE = re.compile(r"total capacity[:=]\s*([\d.]+) TiB")
LOADED_RE = re.compile(r"plot files loaded: total drives=(\d+), total capacity=([\d.]+) TiB")
DIR_RE = re.compile(r"path=(.+?), files=(\d+), size=([\d.]+) TiB(.*)$")
BACKEND_RE = re.compile(r"hashing backend: (.+?), (\d+) logical CPU")
UNREADABLE_RE = re.compile(r"(\d+) plot file\(s\) are unreadable")
DROPPED_RE = re.compile(r"dropping (.+?) from the capacity")
OUTAGE_RE = re.compile(r"error getting mining info")
RESOLVED_RE = re.compile(r"outage resolved")
INTERRUPTED_RE = re.compile(r"round for height \d+ interrupted")
VERSION_RE = re.compile(r"signum-miner v([\d.]+)")
DRIVE_HEALTH_RE = re.compile(
    r"Drive (\S+): (\S+) (HEALTHY|WARNING|CRITICAL) \(errors: (\d+)/(\d+), rate: ([\d.]+)%, consecutive: (\d+)"
    r"(?:; last round ([\d.]+)s at ([\d.]+) MiB/s, slowest ([\d.]+)s)?"
)
EFFECTIVE_RE = re.compile(
    r"Account (\d+): ([\d.]+) TiB of ([\d.]+) TiB plotted \((\d+)%\), 90% range ([\d.]+)-([\d.]+) TiB over (\d+) blocks"
)
COLLECTING_RE = re.compile(r"Account (\d+): collecting \((\d+) of (\d+) blocks\), ([\d.]+) TiB plotted")
METRICS_START = "=== MINER METRICS ==="
HEALTH_START = "=== DISK HEALTH ==="
ROUND_HISTORY = 120


def compact_log_line(line: str) -> str:
    m = COMPACT_RE.match(line.rstrip())
    if not m:
        return line.rstrip()
    return f"{m.group('time')} {m.group('level'):<5} {m.group('msg')}"


def format_deadline(seconds: int) -> str:
    if seconds >= 10**12:
        return "none"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            parts.append(f"{seconds // size}{unit}")
            seconds %= size
    parts.append(f"{seconds}s")
    return " ".join(parts[:3])


@dataclass
class DriveHealth:
    drive: str
    status: str
    failed: int
    total: int
    rate: float
    consecutive: int
    last_round_s: float = 0.0
    speed: float = 0.0
    slowest_s: float = 0.0


@dataclass
class AccountCapacity:
    """Effective capacity of one account as inferred from its deadlines."""

    account: int
    plotted_tib: float
    effective_tib: Optional[float] = None
    low_tib: Optional[float] = None
    high_tib: Optional[float] = None
    blocks: int = 0
    needed: int = 10


def parse_capacity_report(text: str) -> dict:
    """Effective-capacity lines of the miner's metrics report -> {account: AccountCapacity}."""
    out = {}
    for line in text.splitlines():
        if m := EFFECTIVE_RE.search(line):
            acc = int(m.group(1))
            out[acc] = AccountCapacity(
                account=acc,
                plotted_tib=float(m.group(3)),
                effective_tib=float(m.group(2)),
                low_tib=float(m.group(5)),
                high_tib=float(m.group(6)),
                blocks=int(m.group(7)),
            )
        elif m := COLLECTING_RE.search(line):
            acc = int(m.group(1))
            out[acc] = AccountCapacity(account=acc, plotted_tib=float(m.group(4)), blocks=int(m.group(2)), needed=int(m.group(3)))
    return out


@dataclass
class LogStats:
    version: str = ""
    backend: str = ""
    cpus: int = 0
    height: int = 0
    scoop: int = 0
    block_started: float = 0.0
    rounds: int = 0
    last_round_ms: int = 0
    last_speed: float = 0.0
    round_history: list = field(default_factory=list)  # (round_ms, speed)
    capacity_tib: float = 0.0
    drives: int = 0
    dirs: list = field(default_factory=list)
    accepted: int = 0
    rejected: int = 0
    best_deadline: Optional[int] = None
    best_deadline_height: int = 0
    last_accepted: str = ""
    pool_state: str = "waiting"
    unreadable: int = 0
    dropped: list = field(default_factory=list)
    interrupted: int = 0
    errors: int = 0
    warnings: int = 0
    metrics_report: str = ""
    health_report: str = ""
    drive_health: dict = field(default_factory=dict)
    accounts: dict = field(default_factory=dict)  # account -> AccountCapacity
    uptime_secs: Optional[int] = None
    pool_url: str = ""
    _capture: Optional[str] = None
    _capture_lines: list = field(default_factory=list)

    def feed(self, line: str) -> None:
        line = line.rstrip("\r\n")
        text = line.strip()

        # Multi-line reports: capture until the next timestamped line.
        if self._capture:
            if LEVEL_RE.search(line):
                self._finish_capture()
            else:
                self._capture_lines.append(text)
                self._parse_health_line(text)
                return
        if METRICS_START in text:
            self._capture, self._capture_lines = "metrics", []
            return
        if HEALTH_START in text:
            self._capture, self._capture_lines = "health", []
            return

        level = LEVEL_RE.search(line)
        if level:
            if level.group(1) == "ERROR":
                self.errors += 1
            elif level.group(1) == "WARN":
                self.warnings += 1

        if m := VERSION_RE.search(text):
            self.version = m.group(1)
        if m := BACKEND_RE.search(text):
            self.backend, self.cpus = m.group(1), int(m.group(2))
        if m := BLOCK_RE.search(text):
            self.height, self.scoop = int(m.group(1)), int(m.group(2))
            self.block_started = time.time()
            self.pool_state = "connected"
        if m := ROUND_RE.search(text):
            self.rounds += 1
            self.last_round_ms, self.last_speed = int(m.group(1)), float(m.group(2))
            self.round_history.append((self.last_round_ms, self.last_speed))
            del self.round_history[:-ROUND_HISTORY]
        if m := ACCEPTED_RE.search(text):
            self.accepted += 1
            dl = int(m.group(3))
            if self.best_deadline_height != self.height or self.best_deadline is None or dl < self.best_deadline:
                self.best_deadline, self.best_deadline_height = dl, self.height
            self.last_accepted = f"{format_deadline(dl)} (nonce {m.group(2)})"
        if NOT_ACCEPTED_RE.search(text):
            self.rejected += 1
        if m := LOADED_RE.search(text):
            self.drives, self.capacity_tib = int(m.group(1)), float(m.group(2))
        elif m := CAPACITY_RE.search(text):
            self.capacity_tib = float(m.group(1))
        if m := DIR_RE.search(text):
            self.dirs = [d for d in self.dirs if d[0] != m.group(1)]
            self.dirs.append((m.group(1), int(m.group(2)), float(m.group(3)), m.group(4).strip()))
        if m := UNREADABLE_RE.search(text):
            self.unreadable = int(m.group(1))
        if m := DROPPED_RE.search(text):
            self.dropped.append(m.group(1))
        if OUTAGE_RE.search(text):
            self.pool_state = "unreachable"
        if RESOLVED_RE.search(text):
            self.pool_state = "connected"
        if INTERRUPTED_RE.search(text):
            self.interrupted += 1

    def _parse_health_line(self, text: str) -> None:
        m = DRIVE_HEALTH_RE.search(text)
        if not m:
            return
        self.drive_health[m.group(1)] = DriveHealth(
            drive=m.group(1),
            status=m.group(3),
            failed=int(m.group(4)),
            total=int(m.group(5)),
            rate=float(m.group(6)),
            consecutive=int(m.group(7)),
            last_round_s=float(m.group(8) or 0),
            speed=float(m.group(9) or 0),
            slowest_s=float(m.group(10) or 0),
        )

    def _finish_capture(self) -> None:
        body = "\n".join(l for l in self._capture_lines if l)
        if self._capture == "metrics":
            self.metrics_report = body
            accounts = parse_capacity_report(body)
            if accounts:
                self.accounts = accounts
        elif self._capture == "health":
            self.health_report = body
        self._capture, self._capture_lines = None, []

    def flush(self) -> None:
        if self._capture:
            self._finish_capture()


def status_url(address: str) -> str:
    """What the user typed (host:port, a URL, 0.0.0.0:port) -> the /status URL."""
    a = address.strip()
    if not a:
        raise ValueError("enter the miner's status address, e.g. pi5.local:9100")
    if "://" not in a:
        a = "http://" + a
    scheme, rest = a.split("://", 1)
    hostport, _, _path = rest.partition("/")
    if not hostport:
        raise ValueError(f"no host in '{address}'")
    host, sep, port = hostport.rpartition(":")
    if not sep or not port.isdigit():
        raise ValueError(f"'{address}' needs a port, e.g. {hostport}:9100")
    if not host:
        raise ValueError(f"no host in '{address}'")
    if host in ("0.0.0.0", "[::]", "::"):
        # The miner listens on every interface; reach it on this machine.
        host = "127.0.0.1"
    return f"{scheme}://{host}:{port}/status"


def stats_from_status(js: dict) -> "LogStats":
    """Map the miner's /status JSON onto the fields the dashboard shows."""
    s = LogStats()
    s.version = js.get("version", "")
    s.backend = js.get("backend", "")
    s.uptime_secs = js.get("uptime_secs")
    pool = js.get("pool") or {}
    s.pool_state = pool.get("state", "waiting")
    s.pool_url = pool.get("url", "")
    block = js.get("block") or {}
    s.height = block.get("height") or 0
    s.scoop = block.get("scoop") or 0
    if block.get("age_secs") is not None:
        s.block_started = time.time() - block["age_secs"]
    cap = js.get("capacity") or {}
    s.capacity_tib = cap.get("plotted_tib") or 0.0
    s.drives = cap.get("drives") or 0
    s.unreadable = cap.get("plots_unreadable") or 0
    best = None
    for a in cap.get("accounts") or []:
        acc = AccountCapacity(
            account=a["account_id"],
            plotted_tib=a.get("plotted_tib") or 0.0,
            effective_tib=a.get("effective_tib"),
            low_tib=a.get("effective_low_tib"),
            high_tib=a.get("effective_high_tib"),
            blocks=a.get("blocks") or 0,
        )
        s.accounts[acc.account] = acc
        d = a.get("best_deadline")
        if d is not None and (best is None or d < best):
            best = d
    s.best_deadline, s.best_deadline_height = best, s.height
    rounds = js.get("rounds") or {}
    s.rounds = rounds.get("completed") or 0
    s.interrupted = rounds.get("interrupted") or 0
    s.last_round_ms = rounds.get("last_ms") or 0
    s.last_speed = rounds.get("last_speed_mibs") or 0.0
    s.round_history = [(int(ms), float(speed)) for ms, speed in rounds.get("history") or []][-ROUND_HISTORY:]
    subs = js.get("submissions") or {}
    s.accepted = subs.get("accepted") or 0
    s.rejected = subs.get("failed") or 0
    last = subs.get("last_accepted")
    if last:
        s.last_accepted = f"{format_deadline(last['deadline'])} (nonce {last['nonce']})"
    errors = js.get("errors") or {}
    s.errors = (errors.get("io") or 0) + (errors.get("network") or 0)
    for d in js.get("drives") or []:
        reads = d.get("reads") or 0
        failed = d.get("failed_reads") or 0
        s.drive_health[d["id"]] = DriveHealth(
            drive=d["id"],
            status=(d.get("status") or "healthy").upper(),
            failed=failed,
            total=reads,
            rate=failed * 100.0 / reads if reads else 0.0,
            consecutive=d.get("consecutive_errors") or 0,
            last_round_s=(d.get("last_round_ms") or 0) / 1000,
            speed=d.get("last_speed_mibs") or 0.0,
            slowest_s=(d.get("slowest_round_ms") or 0) / 1000,
        )
    for d in js.get("dirs") or []:
        bus = f"({d['bus']})" if d.get("bus") else ""
        if not d.get("readable", True):
            bus = (bus + " unreadable").strip()
        s.dirs.append((d["path"], d.get("files") or 0, (d.get("nonces") or 0) / 4 / 1024 / 1024, bus))

    lines = []
    if s.uptime_secs is not None:
        lines.append(f"Uptime: {format_deadline(s.uptime_secs)}")
    if s.pool_url:
        lines.append(f"Pool: {s.pool_url} ({s.pool_state})")
    if rounds.get("avg_ms") is not None:
        lines.append(f"Rounds: {s.rounds} completed, {s.interrupted} interrupted; avg {rounds['avg_ms'] / 1000:.1f}s, max {(rounds.get('max_ms') or 0) / 1000:.1f}s")
    lines.append(f"Submissions: {s.accepted} accepted, {s.rejected} failed")
    lines.append(f"Errors: {errors.get('io') or 0} I/O, {errors.get('network') or 0} network")
    if s.accounts:
        lines.append("Effective capacity (best deadlines of up to 360 blocks):")
        for a in s.accounts.values():
            if a.effective_tib is None:
                lines.append(f"  {a.account}: collecting ({a.blocks} of 10 blocks), {fmt_tib(a.plotted_tib)} plotted")
            else:
                pct = a.effective_tib / a.plotted_tib * 100 if a.plotted_tib else 0
                lines.append(f"  {a.account}: {fmt_tib(a.effective_tib)} of {fmt_tib(a.plotted_tib)} ({pct:.0f}%)")
                lines.append(f"      90% range {fmt_tib(a.low_tib or 0)} - {fmt_tib(a.high_tib or 0)}, {a.blocks} blocks")
    s.metrics_report = "\n".join(lines)
    return s


def effective_summary(accounts: dict) -> tuple[str, str, float]:
    """(value, sub-line, percent of plotted) for the effective-capacity tile; percent -1 = unknown."""
    if not accounts:
        return "–", "after 10 blocks", -1.0
    ready = [a for a in accounts.values() if a.effective_tib is not None]
    if not ready:
        a = max(accounts.values(), key=lambda a: a.blocks)
        return "…", f"collecting {a.blocks}/{a.needed} blocks", -1.0
    eff = sum(a.effective_tib for a in ready)
    plotted = sum(a.plotted_tib for a in ready)
    pct = eff / plotted * 100 if plotted else 0.0
    blocks = min(a.blocks for a in ready)
    value = f"{eff * 1.0995:.2f} TB" if eff >= 1 else f"{eff * 1024:.1f} GiB"
    return value, f"{pct:.0f}% of plotted · {blocks} blocks", pct


class StatusPoller(threading.Thread):
    """Fetches a miner's /status JSON every few seconds in the background."""

    def __init__(self, url: str, interval: float = 2.0):
        super().__init__(daemon=True)
        self.url = url
        self.interval = interval
        self.latest: Optional[dict] = None
        self.latest_at = 0.0
        self.error = ""
        self._halt = threading.Event()
        # A LAN address must not go through an HTTP proxy from the environment.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def fetch_once(self) -> None:
        try:
            with self._opener.open(self.url, timeout=3) as r:
                self.latest = json.loads(r.read().decode("utf-8"))
                self.latest_at = time.time()
                self.error = ""
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.error = str(getattr(e, "reason", e))

    def run(self) -> None:
        while not self._halt.is_set():
            self.fetch_once()
            self._halt.wait(self.interval)

    def stop(self) -> None:
        self._halt.set()

    def fresh(self, max_age: float = 10.0) -> bool:
        return self.latest is not None and time.time() - self.latest_at < max_age


# ---------------------------------------------------------------------------
# Plotter output parsing
# ---------------------------------------------------------------------------

PLOT_PROGRESS_RE = re.compile(
    r"progress: ([\d.]+)% \((\d+)/(\d+) nonces\), (\d+) nonces/min \(([\d.]+) MB/s\), elapsed (.+?), eta (.+)$"
)
PLOT_DONE_RE = re.compile(r"^done: (\d+) nonces in (.+?) \((\d+) nonces/min, ([\d.]+) MB/s\)")
PLOT_ERROR_RE = re.compile(r"^error: (.*)$")
PLOT_RESUME_RE = re.compile(r"^resuming: (\d+) of (\d+) nonces were already on disk")
PLOT_DEVICE_RE = re.compile(r"^(\d+):(\d+)\s+(.+)$")


@dataclass
class PlotterStats:
    percent: float = 0.0
    done: int = 0
    total: int = 0
    rate: int = 0
    mb_s: float = 0.0
    elapsed: str = ""
    eta: str = ""
    finished: bool = False
    error: str = ""
    output_path: str = ""
    resumed_from: int = 0

    def feed(self, line: str) -> None:
        text = line.strip()
        if m := PLOT_RESUME_RE.search(text):
            self.resumed_from = int(m.group(1))
        elif m := PLOT_PROGRESS_RE.search(text):
            self.percent = float(m.group(1))
            self.done, self.total = int(m.group(2)), int(m.group(3))
            self.rate, self.mb_s = int(m.group(4)), float(m.group(5))
            self.elapsed, self.eta = m.group(6), m.group(7)
        elif m := PLOT_DONE_RE.search(text):
            self.finished = True
            self.percent = 100.0
            self.done = self.total = int(m.group(1))
            self.elapsed, self.rate, self.mb_s = m.group(2), int(m.group(3)), float(m.group(4))
            if "-> " in text:
                self.output_path = text.split("-> ", 1)[1].strip()
        elif m := PLOT_ERROR_RE.search(text):
            self.error = m.group(1)


def parse_device_list(output: str) -> list[tuple[str, str]]:
    """``signum-plotter --list-devices`` lines -> [("0:0", "description"), ...]."""
    devices = []
    for line in output.splitlines():
        m = PLOT_DEVICE_RE.match(line.strip())
        if m:
            devices.append((f"{m.group(1)}:{m.group(2)}", m.group(3).strip()))
    return devices


# ---------------------------------------------------------------------------
# Locating the binaries, remembering settings
# ---------------------------------------------------------------------------


def find_binary(start: Path = HERE, name: str = "signum-miner") -> Optional[Path]:
    names = [name + ".exe", name] if os.name == "nt" else [name]
    candidates = []
    for n in names:
        candidates += [
            start / n,
            start / "target" / "release" / n,
            start / "target" / "debug" / n,
            Path.cwd() / n,
        ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    found = shutil.which(name)
    return Path(found) if found else None


def settings_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "signum-miner" / "ui.json"


def load_settings() -> dict:
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    try:
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def accounts_in_dirs(dirs: list) -> list[int]:
    """Account ids that already have plot files in any of ``dirs``."""
    seen = []
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            parts = name.split("_")
            if len(parts) == 3 and all(p.isdigit() for p in parts):
                acc = int(parts[0])
                if acc not in seen:
                    seen.append(acc)
    return sorted(seen)


# ---------------------------------------------------------------------------
# The GUI
# ---------------------------------------------------------------------------

FONT = "Segoe UI" if os.name == "nt" else "DejaVu Sans"
MONO = "Consolas" if os.name == "nt" else "DejaVu Sans Mono"


def png_photo(img, size: int):
    """A Tk PhotoImage of a Pillow image via PNG data (no PIL.ImageTk needed)."""
    import base64
    import io

    buf = io.BytesIO()
    img.resize((size, size)).save(buf, "PNG")
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))


def fmt_tib(tib: float) -> str:
    """TiB for display, switching to GiB below 1 TiB."""
    if tib >= 1:
        return f"{tib:.2f} TiB"
    if tib * 1024 >= 1:
        return f"{tib * 1024:.2f} GiB"
    return f"{tib * 1024 * 1024:.1f} MiB"


class StatTile(ctk.CTkFrame if ctk else object):
    def __init__(self, master, title: str, value: str = "–", sub: str = "", accent: str = TEXT):
        super().__init__(master, corner_radius=12, fg_color=SURFACE, border_width=1, border_color=BORDER)
        self.grid_columnconfigure(0, weight=1)
        self.title = ctk.CTkLabel(self, text=title.upper(), font=(FONT, 10, "bold"), text_color=TEXT_MUTED, anchor="w")
        self.title.grid(row=0, column=0, sticky="w", padx=14, pady=(10, 0))
        self.value = ctk.CTkLabel(self, text=value, font=(FONT, 22, "bold"), text_color=accent, anchor="w")
        self.value.grid(row=1, column=0, sticky="w", padx=14)
        self.sub = ctk.CTkLabel(self, text=sub, font=(FONT, 11), text_color=TEXT_MUTED, anchor="w")
        self.sub.grid(row=2, column=0, sticky="w", padx=14, pady=(0, 10))

    def set(self, value: str, sub: str = "", accent: Optional[str] = None) -> None:
        self.value.configure(text=value, **({"text_color": accent} if accent else {}))
        self.sub.configure(text=sub)


class RoundChart(ctk.CTkFrame if ctk else object):
    """Bar chart of recent round times; bars turn amber/red as they approach the block time."""

    def __init__(self, master):
        super().__init__(master, corner_radius=12, fg_color=SURFACE, border_width=1, border_color=BORDER)
        self.canvas = tk.Canvas(self, bg=SURFACE, highlightthickness=0, height=120)
        self.canvas.pack(fill="both", expand=True, padx=10, pady=(6, 8))
        self.canvas.bind("<Configure>", lambda _e: self.redraw())
        self.history: list = []

    def update_history(self, history: list) -> None:
        if history != self.history:
            self.history = list(history)
            self.redraw()

    def redraw(self) -> None:
        c = self.canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if w < 20 or h < 20:
            return
        c.create_text(4, 4, text="ROUND TIME, LAST %d ROUNDS" % ROUND_HISTORY, anchor="nw", fill=TEXT_MUTED, font=(FONT, 9, "bold"))
        if not self.history:
            c.create_text(w / 2, h / 2, text="no rounds yet", fill=TEXT_MUTED, font=(FONT, 11))
            return
        top, bottom, left = 22, h - 16, 4
        values = [ms / 1000 for ms, _ in self.history[-ROUND_HISTORY:]]
        vmax = max(max(values), 10.0)
        scale = (bottom - top) / vmax
        # Reference line at 180 s (the warning threshold) when in range.
        if vmax >= 60:
            y = bottom - min(180, vmax) * scale
            c.create_line(left, y, w - 4, y, fill=WARN, dash=(3, 3))
            c.create_text(w - 6, y - 2, text="180 s", anchor="se", fill=WARN, font=(FONT, 8))
        n = len(values)
        slot = (w - left - 4) / max(n, 30)
        bar = max(2, slot - 1)
        for i, v in enumerate(values):
            x = left + i * slot
            colour = ERROR if v > 180 else WARN if v > 120 else SIGNUM_GREEN
            c.create_rectangle(x, bottom - v * scale, x + bar, bottom, fill=colour, outline="")
        last = values[-1]
        c.create_text(4, h - 2, text=f"last {last:.1f} s · avg {sum(values) / n:.1f} s · max {max(values):.1f} s", anchor="sw", fill=TEXT_MUTED, font=(FONT, 9))


class MinerUI:
    def __init__(self, master, config_path: Optional[Path] = None):
        self.master = master
        master.title(APP_NAME)
        self.settings = load_settings()
        master.geometry(self.settings.get("geometry", "1180x760"))
        master.minsize(960, 640)
        master.configure(fg_color=BG)

        self.binary = find_binary()
        self.plotter_binary = find_binary(name="signum-plotter")
        default_cfg = config_path or Path(self.settings.get("config_path") or (HERE / "config.yaml"))
        self.config_path = tk.StringVar(value=str(default_cfg))
        self.doc = ConfigDocument()
        self.config_data: dict = {}
        self.process: Optional[subprocess.Popen] = None
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.stats = LogStats()
        self.log_lines: list[tuple[str, str]] = []
        self.log_filter = tk.StringVar(value="all")
        self.autoscroll = tk.BooleanVar(value=True)
        self.option_vars: dict[str, object] = {}
        self.started_at: Optional[float] = None
        # Status endpoint polling: of the local miner (when its config has
        # status_listen) or of a miner on another machine.
        self.poller: Optional[StatusPoller] = None
        self.remote_address = tk.StringVar(value=self.settings.get("remote_address", ""))
        self.remote_mode = False
        self.log_search = tk.StringVar()

        self.plot_process: Optional[subprocess.Popen] = None
        self.plot_queue: "queue.Queue[str]" = queue.Queue()
        self.plot_stats = PlotterStats()
        self.plot_devices: list[tuple[str, str]] = []

        self._load_logo()
        self._build_layout()
        self.load_config()
        self.show_page(self.settings.get("page", "dashboard"))
        master.bind("<Control-s>", lambda _e: self.save_options())
        master.bind("<Control-S>", lambda _e: self.save_options())
        self._tick()

    # -- construction ----------------------------------------------------
    def _load_logo(self) -> None:
        self.logo = None
        self._logo_photo = None
        if Image is None or not LOGO_PATH.exists():
            return
        try:
            img = Image.open(LOGO_PATH)
            img.size  # force load of the largest frame
            img = img.convert("RGBA")
        except Exception:
            return
        try:
            from PIL import ImageTk
        except ImportError:
            ImageTk = None
        try:
            if ImageTk is not None:
                self.logo = ctk.CTkImage(light_image=img, dark_image=img, size=(56, 56))
                self._icon = ImageTk.PhotoImage(img.resize((64, 64)))
            else:
                # Pillow without its Tk module (Debian / Raspberry Pi OS python3-pil
                # without python3-pil.imagetk): let Tk decode PNG data itself.
                self._logo_photo = png_photo(img, 56)
                self._icon = png_photo(img, 64)
            self.master.iconphoto(True, self._icon)
        except Exception:
            self.logo = None

    def _muted_button(self, master, text, command, width=90):
        return ctk.CTkButton(master, text=text, width=width, fg_color=SURFACE_ALT, text_color=TEXT, hover_color=BORDER, command=command)

    def _build_layout(self) -> None:
        self.master.grid_columnconfigure(1, weight=1)
        self.master.grid_rowconfigure(0, weight=1)

        # Sidebar ------------------------------------------------------
        side = ctk.CTkFrame(self.master, width=220, corner_radius=0, fg_color=SURFACE)
        side.grid(row=0, column=0, sticky="nsw")
        side.grid_propagate(False)
        side.grid_rowconfigure(6, weight=1)

        brand = ctk.CTkFrame(side, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=18, pady=(22, 10))
        if self.logo:
            ctk.CTkLabel(brand, image=self.logo, text="").pack(side="left")
        elif self._logo_photo is not None:
            tk.Label(brand, image=self._logo_photo, bg=SURFACE, bd=0, highlightthickness=0).pack(side="left")
        txt = ctk.CTkFrame(brand, fg_color="transparent")
        txt.pack(side="left", padx=(10, 0))
        ctk.CTkLabel(txt, text="SIGNUM", font=(FONT, 20, "bold"), text_color=SIGNUM_GREEN).pack(anchor="w")
        ctk.CTkLabel(txt, text="miner", font=(FONT, 13), text_color=TEXT_MUTED).pack(anchor="w")

        self.nav_buttons = {}
        pages = [("dashboard", "Dashboard"), ("config", "Config"), ("plotter", "Plotter"), ("logs", "Logs")]
        for row, (key, label) in enumerate(pages, start=1):
            b = ctk.CTkButton(
                side,
                text=label,
                anchor="w",
                height=40,
                corner_radius=8,
                fg_color="transparent",
                hover_color=SURFACE_ALT,
                text_color=TEXT,
                font=(FONT, 14),
                command=lambda k=key: self.show_page(k),
            )
            b.grid(row=row, column=0, sticky="ew", padx=12, pady=3)
            self.nav_buttons[key] = b

        ctrl = ctk.CTkFrame(side, fg_color="transparent")
        ctrl.grid(row=7, column=0, sticky="ew", padx=12, pady=(10, 8))
        self.start_btn = ctk.CTkButton(ctrl, text="▶  Start mining", height=42, font=(FONT, 14, "bold"), command=self.start_miner)
        self.start_btn.pack(fill="x", pady=(0, 6))
        self.stop_btn = ctk.CTkButton(
            ctrl,
            text="■  Stop",
            height=36,
            fg_color=SURFACE_ALT,
            hover_color=ERROR,
            text_color=TEXT,
            state="disabled",
            command=self.stop_miner,
        )
        self.stop_btn.pack(fill="x")

        self.status_dot = ctk.CTkLabel(side, text="●  Idle", font=(FONT, 12), text_color=TEXT_MUTED, anchor="w")
        self.status_dot.grid(row=8, column=0, sticky="ew", padx=20, pady=(0, 6))
        bin_text = f"binary: {self.binary.name}" if self.binary else "binary: not found"
        self.binary_label = ctk.CTkLabel(side, text=bin_text, font=(FONT, 10), text_color=TEXT_MUTED if self.binary else ERROR, anchor="w")
        self.binary_label.grid(row=9, column=0, sticky="ew", padx=20, pady=(0, 16))

        # Pages --------------------------------------------------------
        self.pages = {}
        container = ctk.CTkFrame(self.master, fg_color="transparent")
        container.grid(row=0, column=1, sticky="nsew", padx=18, pady=16)
        container.grid_columnconfigure(0, weight=1)
        container.grid_rowconfigure(0, weight=1)
        builders = (
            ("dashboard", self._build_dashboard),
            ("config", self._build_config),
            ("plotter", self._build_plotter),
            ("logs", self._build_logs),
        )
        for key, builder in builders:
            frame = ctk.CTkFrame(container, fg_color="transparent")
            frame.grid(row=0, column=0, sticky="nsew")
            builder(frame)
            self.pages[key] = frame
        self.master.after(200, self.detect_gpus_in_background)

    def _build_dashboard(self, page) -> None:
        page.grid_columnconfigure((0, 1, 2, 3), weight=1, uniform="tiles")
        page.grid_rowconfigure(4, weight=1)

        head = ctk.CTkFrame(page, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 10))
        ctk.CTkLabel(head, text="Dashboard", font=(FONT, 22, "bold")).pack(side="left")
        self.head_sub = ctk.CTkLabel(head, text="", font=(FONT, 12), text_color=TEXT_MUTED)
        self.head_sub.pack(side="left", padx=14, pady=(6, 0))
        self.remote_btn = self._muted_button(head, "Connect", self.toggle_remote, 96)
        self.remote_btn.pack(side="right")
        remote_entry = ctk.CTkEntry(head, textvariable=self.remote_address, width=190, placeholder_text="pi5.local:9100")
        remote_entry.pack(side="right", padx=(6, 6))
        remote_entry.bind("<Return>", lambda _e: self.toggle_remote())
        ctk.CTkLabel(head, text="Watch a miner at", font=(FONT, 12), text_color=TEXT_MUTED).pack(side="right")

        self.tiles = {}
        specs = [
            ("status", "Status", "Idle", "", TEXT_MUTED),
            ("capacity", "Capacity", "–", "no plots loaded", TEXT),
            ("block", "Block", "–", "waiting for pool", TEXT),
            ("round", "Last round", "–", "", TEXT),
            ("deadline", "Best deadline", "–", "this block", SIGNUM_GREEN),
            ("accepted", "Accepted", "0", "submissions", TEXT),
            ("effective", "Pool can see", "–", "after 10 blocks", TEXT),
            ("health", "Drives", "–", "", TEXT),
        ]
        for i, (key, title, value, sub, accent) in enumerate(specs):
            tile = StatTile(page, title, value, sub, accent)
            tile.grid(row=1 + i // 4, column=i % 4, sticky="nsew", padx=5, pady=5)
            self.tiles[key] = tile

        self.chart = RoundChart(page)
        self.chart.grid(row=3, column=0, columnspan=4, sticky="nsew", padx=5, pady=5)

        panes = ctk.CTkFrame(page, fg_color="transparent")
        panes.grid(row=4, column=0, columnspan=4, sticky="nsew", pady=(6, 0))
        panes.grid_columnconfigure((0, 1), weight=1, uniform="panes")
        panes.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(panes, text="Drives and plot directories", font=(FONT, 12, "bold"), text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w", padx=6)
        ctk.CTkLabel(panes, text="Miner metrics", font=(FONT, 12, "bold"), text_color=TEXT_MUTED).grid(row=0, column=1, sticky="w", padx=6)
        self.dirs_box = ctk.CTkTextbox(panes, font=(MONO, 11), state="disabled", wrap="none")
        self.dirs_box.grid(row=1, column=0, sticky="nsew", padx=5, pady=4)
        self.metrics_box = ctk.CTkTextbox(panes, font=(MONO, 11), state="disabled", wrap="none")
        self.metrics_box.grid(row=1, column=1, sticky="nsew", padx=5, pady=4)

    def _build_config(self, page) -> None:
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)

        head = ctk.CTkFrame(page, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ctk.CTkLabel(head, text="Config", font=(FONT, 22, "bold")).pack(side="left")
        ctk.CTkLabel(head, text="Ctrl+S saves", font=(FONT, 11), text_color=TEXT_MUTED).pack(side="left", padx=14, pady=(6, 0))
        ctk.CTkButton(head, text="Save", width=90, command=self.save_options).pack(side="right", padx=(6, 0))
        self._muted_button(head, "Validate", self.validate_config).pack(side="right", padx=(6, 0))
        self._muted_button(head, "Reload", self.load_config).pack(side="right", padx=(6, 0))

        path_row = ctk.CTkFrame(page, fg_color="transparent")
        path_row.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ctk.CTkLabel(path_row, text="File", text_color=TEXT_MUTED).pack(side="left", padx=(4, 8))
        ctk.CTkEntry(path_row, textvariable=self.config_path).pack(side="left", fill="x", expand=True)
        self._muted_button(path_row, "Browse", self.browse_config, 80).pack(side="left", padx=(6, 0))

        self.config_tabs = ctk.CTkTabview(page, fg_color=SURFACE, segmented_button_fg_color=BORDER)
        self.config_tabs.grid(row=2, column=0, sticky="nsew")
        self.options_tab = self.config_tabs.add("Settings")
        self.raw_tab = self.config_tabs.add("Raw YAML")

        self.options_frame = ctk.CTkScrollableFrame(self.options_tab, fg_color="transparent")
        self.options_frame.pack(fill="both", expand=True)
        self.options_frame.grid_columnconfigure(1, weight=1)

        self.raw_text = ctk.CTkTextbox(self.raw_tab, font=(MONO, 12), wrap="none")
        self.raw_text.pack(fill="both", expand=True, padx=4, pady=4)
        raw_btns = ctk.CTkFrame(self.raw_tab, fg_color="transparent")
        raw_btns.pack(fill="x", padx=4, pady=(0, 4))
        ctk.CTkLabel(raw_btns, text="Edits here replace the whole file; the Settings tab keeps your comments.", text_color=TEXT_MUTED, font=(FONT, 11)).pack(side="left")
        ctk.CTkButton(raw_btns, text="Save raw YAML", width=130, command=self.save_raw).pack(side="right")

    def _build_plotter(self, page) -> None:
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(3, weight=1)

        head = ctk.CTkFrame(page, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ctk.CTkLabel(head, text="Plotter", font=(FONT, 22, "bold")).pack(side="left")
        sub = "creates PoC2 plot files with signum-plotter" if self.plotter_binary else "signum-plotter binary not found (cargo build --release)"
        ctk.CTkLabel(head, text=sub, font=(FONT, 12), text_color=TEXT_MUTED if self.plotter_binary else ERROR).pack(side="left", padx=14, pady=(6, 0))

        form = ctk.CTkFrame(page, fg_color=SURFACE, corner_radius=12, border_width=1, border_color=BORDER)
        form.grid(row=1, column=0, sticky="ew")
        form.grid_columnconfigure(1, weight=1, minsize=440)
        saved = self.settings.get("plotter", {})

        def row(r, label, widget, help_text=""):
            ctk.CTkLabel(form, text=label, anchor="w").grid(row=r, column=0, sticky="w", padx=(14, 12), pady=6)
            widget.grid(row=r, column=1, sticky="ew", pady=6)
            hint = None
            if help_text:
                hint = ctk.CTkLabel(form, text=help_text, text_color=TEXT_MUTED, font=(FONT, 11), anchor="w")
                hint.grid(row=r, column=2, sticky="w", padx=(10, 14))
            return hint

        self.plot_account = tk.StringVar(value=saved.get("account", ""))
        row(0, "Account id", ctk.CTkEntry(form, textvariable=self.plot_account), "numeric Signum account id")

        dir_row = ctk.CTkFrame(form, fg_color="transparent")
        dir_row.grid_columnconfigure(0, weight=1)
        self.plot_dir = tk.StringVar(value=saved.get("directory", ""))
        ctk.CTkEntry(dir_row, textvariable=self.plot_dir).grid(row=0, column=0, sticky="ew")
        self._muted_button(dir_row, "Browse", self.browse_plot_dir, 80).grid(row=0, column=1, padx=(6, 0))
        self.plot_dir_menu = ctk.CTkOptionMenu(dir_row, values=["configured plot dirs"], width=170, command=lambda v: self.plot_dir.set(v))
        self.plot_dir_menu.grid(row=0, column=2, padx=(6, 0))
        row(1, "Directory", dir_row, "where the plot file is written")

        self.plot_size = tk.StringVar(value=saved.get("size_gb", "100"))
        row(2, "Size (GB)", ctk.CTkEntry(form, textvariable=self.plot_size, width=140), "1 GB = 4096 nonces; one file per run")

        self.plot_start = tk.StringVar(value=saved.get("start", ""))
        row(3, "Start nonce", ctk.CTkEntry(form, textvariable=self.plot_start, width=200), "empty = continue after the account's plots in the directory")

        dev_row = ctk.CTkFrame(form, fg_color="transparent")
        self.plot_device = tk.StringVar(value=saved.get("device", "CPU"))
        self.plot_device_menu = ctk.CTkOptionMenu(dev_row, values=["CPU"], variable=self.plot_device, width=300)
        self.plot_device_menu.pack(side="left")
        self._muted_button(dev_row, "Detect GPUs", self.detect_gpus, 110).pack(side="left", padx=(6, 0))
        self.plot_device_hint = row(4, "Device", dev_row, "GPU needs a build with the opencl feature")

        self.plot_threads = tk.StringVar(value=saved.get("threads", ""))
        row(5, "CPU threads", ctk.CTkEntry(form, textvariable=self.plot_threads, width=140), "empty = all cores (CPU plotting only)")

        self.plot_mem = tk.StringVar(value=saved.get("mem_gb", ""))
        row(6, "Memory (GB)", ctk.CTkEntry(form, textvariable=self.plot_mem, width=140), "write buffers; empty = a quarter of RAM; more = bigger writes")

        self.plot_low_priority = tk.BooleanVar(value=bool(saved.get("low_priority", True)))
        row(7, "Priority", ctk.CTkCheckBox(form, text="low (keeps the miner responsive)", variable=self.plot_low_priority), "an unfinished plot resumes when started again")

        btns = ctk.CTkFrame(form, fg_color="transparent")
        btns.grid(row=8, column=0, columnspan=3, sticky="ew", padx=14, pady=(8, 12))
        self.plot_start_btn = ctk.CTkButton(btns, text="▶  Start plotting", height=38, font=(FONT, 13, "bold"), command=self.start_plotter)
        self.plot_start_btn.pack(side="left")
        self.plot_stop_btn = ctk.CTkButton(btns, text="■  Stop", height=38, fg_color=SURFACE_ALT, hover_color=ERROR, text_color=TEXT, state="disabled", command=self.stop_plotter)
        self.plot_stop_btn.pack(side="left", padx=(8, 0))
        self._muted_button(btns, "Benchmark (no write)", self.bench_plotter, 170).pack(side="left", padx=(8, 0))
        self.plot_note = ctk.CTkLabel(btns, text="", text_color=TEXT_MUTED, font=(FONT, 11))
        self.plot_note.pack(side="left", padx=14)

        prog = ctk.CTkFrame(page, fg_color="transparent")
        prog.grid(row=2, column=0, sticky="ew", pady=(10, 4))
        prog.grid_columnconfigure(0, weight=1)
        self.plot_bar = ctk.CTkProgressBar(prog, height=14)
        self.plot_bar.set(0)
        self.plot_bar.grid(row=0, column=0, sticky="ew", padx=4)
        self.plot_progress_label = ctk.CTkLabel(prog, text="idle", text_color=TEXT_MUTED, font=(FONT, 12), anchor="w")
        self.plot_progress_label.grid(row=1, column=0, sticky="w", padx=4, pady=(4, 0))

        self.plot_log = ctk.CTkTextbox(page, font=(MONO, 11), state="disabled", wrap="none")
        self.plot_log.grid(row=3, column=0, sticky="nsew", pady=(4, 0))

    def _build_logs(self, page) -> None:
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)
        head = ctk.CTkFrame(page, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ctk.CTkLabel(head, text="Logs", font=(FONT, 22, "bold")).pack(side="left")
        search = ctk.CTkEntry(head, textvariable=self.log_search, width=220, placeholder_text="search…")
        search.pack(side="left", padx=(18, 0))
        self.log_search.trace_add("write", lambda *_a: self._render_logs())
        self._muted_button(head, "Clear", self.clear_logs, 80).pack(side="right")
        self._muted_button(head, "Save…", self.save_logs, 80).pack(side="right", padx=(6, 6))
        ctk.CTkSwitch(head, text="Follow", variable=self.autoscroll).pack(side="right", padx=12)
        ctk.CTkOptionMenu(head, values=["all", "info+", "warn+", "error"], variable=self.log_filter, width=100, command=lambda _v: self._render_logs()).pack(side="right", padx=6)
        ctk.CTkLabel(head, text="Show", text_color=TEXT_MUTED).pack(side="right")

        self.log_text = ctk.CTkTextbox(page, font=(MONO, 11), state="disabled", wrap="none")
        self.log_text.grid(row=1, column=0, sticky="nsew")
        inner = self.log_text._textbox
        inner.tag_configure("ERROR", foreground=ERROR)
        inner.tag_configure("WARN", foreground=WARN)
        inner.tag_configure("INFO", foreground=TEXT)
        inner.tag_configure("DEBUG", foreground=TEXT_MUTED)
        inner.tag_configure("TRACE", foreground=TEXT_MUTED)
        inner.tag_configure("good", foreground=SIGNUM_GREEN)

    # -- navigation ------------------------------------------------------
    def show_page(self, key: str) -> None:
        if key not in self.pages:
            key = "dashboard"
        for k, b in self.nav_buttons.items():
            b.configure(fg_color=SIGNUM_GREEN_DARK if k == key else "transparent", text_color="#FFFFFF" if k == key else TEXT)
        self.pages[key].tkraise()
        self.current_page = key

    # -- config ----------------------------------------------------------
    def browse_config(self) -> None:
        path = filedialog.askopenfilename(initialfile=self.config_path.get(), filetypes=[("YAML", "*.yaml *.yml"), ("All files", "*")])
        if path:
            self.config_path.set(path)
            self.load_config()

    def load_config(self) -> None:
        path = Path(self.config_path.get())
        try:
            self.doc = ConfigDocument.load(path)
        except OSError as e:
            self.doc = ConfigDocument("")
            self._set_text(self.raw_text, "")
            self.populate_options({})
            if path.name != "config.yaml" or path.exists():
                messagebox.showerror(APP_NAME, f"Failed to load config:\n{e}")
            return
        try:
            data = self.doc.data()
        except yaml.YAMLError as e:
            messagebox.showerror(APP_NAME, f"{path} is not valid YAML:\n{e}")
            data = {}
        self.config_data = data
        self._set_text(self.raw_text, self.doc.text())
        self.populate_options(data)
        self._refresh_plotter_defaults()

    def populate_options(self, data: dict) -> None:
        for w in self.options_frame.winfo_children():
            w.destroy()
        self.option_vars.clear()
        row = 0
        for group, options in OPTION_GROUPS:
            ctk.CTkLabel(self.options_frame, text=group, font=(FONT, 13, "bold"), text_color=SIGNUM_GREEN).grid(row=row, column=0, columnspan=3, sticky="w", padx=6, pady=(14 if row else 4, 4))
            row += 1
            for opt in options:
                value = data.get(opt.key, opt.default)
                ctk.CTkLabel(self.options_frame, text=opt.label, anchor="w").grid(row=row, column=0, sticky="w", padx=(10, 12), pady=4)
                if opt.kind == "bool":
                    var = tk.BooleanVar(value=bool(value))
                    ctk.CTkSwitch(self.options_frame, text="", variable=var, width=50).grid(row=row, column=1, sticky="w", pady=4)
                elif opt.kind == "choice":
                    var = tk.StringVar(value=choice_value(opt, value))
                    ctk.CTkOptionMenu(self.options_frame, values=list(opt.choices), variable=var, width=140).grid(row=row, column=1, sticky="w", pady=4)
                elif opt.kind in ("list", "map"):
                    box = ctk.CTkFrame(self.options_frame, fg_color="transparent")
                    box.grid_columnconfigure(0, weight=1)
                    var = ctk.CTkTextbox(box, height=84, font=(MONO, 12))
                    if opt.kind == "list":
                        var.insert("1.0", "\n".join(str(v) for v in (value or [])))
                    else:
                        var.insert("1.0", "\n".join(f"{k}: {v}" for k, v in (value or {}).items()))
                    var.grid(row=0, column=0, sticky="ew")
                    if opt.key == "plot_dirs":
                        self._muted_button(box, "Add folder…", lambda v=var: self.add_plot_dir(v), 110).grid(row=0, column=1, sticky="n", padx=(6, 0))
                    box.grid(row=row, column=1, sticky="ew", pady=4)
                else:
                    var = tk.StringVar(value="" if value is None else str(value))
                    ctk.CTkEntry(self.options_frame, textvariable=var, width=320).grid(row=row, column=1, sticky="ew", pady=4)
                ctk.CTkLabel(self.options_frame, text=opt.help, text_color=TEXT_MUTED, font=(FONT, 11), anchor="w").grid(row=row, column=2, sticky="w", padx=10)
                self.option_vars[opt.key] = (opt, var)
                row += 1

    def add_plot_dir(self, textbox) -> None:
        path = filedialog.askdirectory(title="Add plot directory")
        if path:
            current = textbox.get("1.0", "end").rstrip("\n")
            textbox.delete("1.0", "end")
            textbox.insert("1.0", (current + "\n" if current else "") + path)

    def collect_options(self) -> tuple[dict, list[str]]:
        """Read the editor widgets; returns (values, errors)."""
        values, errors = {}, []
        for key, (opt, var) in self.option_vars.items():
            try:
                if opt.kind == "bool":
                    values[key] = bool(var.get())
                elif opt.kind == "int":
                    raw = var.get().strip().replace("_", "")
                    if raw == "":
                        continue
                    values[key] = int(raw)
                elif opt.kind == "choice":
                    values[key] = var.get()
                elif opt.kind == "list":
                    items = [l.strip() for l in var.get("1.0", "end").splitlines() if l.strip()]
                    values[key] = items
                elif opt.kind == "map":
                    mapping = {}
                    for l in var.get("1.0", "end").splitlines():
                        if not l.strip():
                            continue
                        if ":" not in l:
                            raise ValueError(f"'{l.strip()}' is not 'key: value'")
                        k, v = l.split(":", 1)
                        k, v = k.strip(), v.strip()
                        mapping[int(k) if k.isdigit() else k] = int(v) if v.isdigit() else v
                    values[key] = mapping
                else:
                    values[key] = var.get().strip()
            except ValueError as e:
                errors.append(f"{opt.label}: {e}")
        return values, errors

    def apply_options_to_doc(self, values: dict) -> None:
        for key, (opt, _var) in self.option_vars.items():
            if key not in values:
                continue
            value = values[key]
            if opt.kind == "str" and value == "" and key not in self.doc.data():
                continue
            if opt.kind == "list":
                self.doc.set_list(key, value)
            elif opt.kind == "map":
                if value:
                    self.doc.set_map(key, value)
                else:
                    self.doc.remove(key)
            else:
                self.doc.set_scalar(key, value)

    def save_options(self) -> None:
        if getattr(self, "current_page", "") != "config":
            return
        values, errors = self.collect_options()
        if errors:
            messagebox.showerror(APP_NAME, "Please fix these settings first:\n\n" + "\n".join(errors))
            return
        if not values.get("url"):
            messagebox.showerror(APP_NAME, "The pool / wallet URL is required.")
            return
        self.apply_options_to_doc(values)
        try:
            self.doc.save(Path(self.config_path.get()))
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Failed to save config:\n{e}")
            return
        self.config_data = self.doc.data()
        self._set_text(self.raw_text, self.doc.text())
        self._refresh_plotter_defaults()
        self.set_status("Config saved")
        if self.process and self.process.poll() is None:
            messagebox.showinfo(APP_NAME, "Saved. Restart the miner to apply the new settings.")

    def save_raw(self) -> None:
        text = self.raw_text.get("1.0", "end").rstrip("\n") + "\n"
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as e:
            messagebox.showerror(APP_NAME, f"Not valid YAML:\n{e}")
            return
        self.doc = ConfigDocument(text)
        try:
            self.doc.save(Path(self.config_path.get()))
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Failed to save config:\n{e}")
            return
        self.config_data = self.doc.data()
        self.populate_options(self.config_data)
        self._refresh_plotter_defaults()
        self.set_status("Config saved")

    def validate_config(self) -> None:
        if not self.binary:
            messagebox.showerror(APP_NAME, "signum-miner binary not found next to miner_ui.py or in target/release.")
            return
        values, errors = self.collect_options()
        if errors:
            messagebox.showerror(APP_NAME, "Please fix these settings first:\n\n" + "\n".join(errors))
            return
        # Validate what is on screen without touching the real file.
        import tempfile

        self.apply_options_to_doc(values)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as tmp:
            tmp.write(self.doc.text())
            tmp_path = tmp.name
        try:
            proc = subprocess.run(
                [str(self.binary), "--config", tmp_path, "--check"],
                capture_output=True,
                text=True,
                timeout=120,
                cwd=str(Path(self.config_path.get()).parent),
            )
            output = (proc.stdout + proc.stderr).strip()
            if proc.returncode == 0:
                messagebox.showinfo(APP_NAME, "Configuration check passed.\n\n" + output[-3000:])
            else:
                messagebox.showerror(APP_NAME, "Configuration check failed:\n\n" + output[-3000:])
        except (OSError, subprocess.TimeoutExpired) as e:
            messagebox.showerror(APP_NAME, f"Could not run the check: {e}")
        finally:
            os.unlink(tmp_path)

    # -- miner process ---------------------------------------------------
    def start_miner(self) -> None:
        if not self.binary:
            messagebox.showerror(APP_NAME, "signum-miner binary not found.\nBuild it with `cargo build --release` or put it next to miner_ui.py.")
            return
        config = Path(self.config_path.get())
        if not config.exists():
            messagebox.showerror(APP_NAME, f"Config file not found:\n{config}")
            return
        cmd = [str(self.binary), "--config", str(config)]
        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=str(config.parent),
                encoding="utf-8",
                errors="replace",
            )
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Failed to start miner:\n{e}")
            self.process = None
            return
        self.stats = LogStats()
        self.started_at = time.time()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.set_status("Mining", SIGNUM_GREEN)
        listen = str(self.config_data.get("status_listen") or "").strip()
        if listen and not self.remote_mode:
            try:
                self._start_poller(status_url(listen))
            except ValueError:
                pass
        threading.Thread(target=self._pump_output, args=(self.process, self.log_queue), daemon=True).start()
        self.show_page("dashboard")

    def stop_miner(self) -> None:
        self._terminate(self.process)
        self._miner_exited()

    @staticmethod
    def _terminate(proc: Optional[subprocess.Popen]) -> None:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    @staticmethod
    def _pump_output(proc: subprocess.Popen, q: "queue.Queue") -> None:
        assert proc.stdout
        for line in proc.stdout:
            q.put(line)
        q.put(None)  # sentinel: process ended

    def _miner_exited(self) -> None:
        code = self.process.poll() if self.process else None
        self.process = None
        if not self.remote_mode:
            self._stop_poller()
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        if code not in (None, 0, -15):
            self.set_status(f"Miner exited with status {code}", ERROR)
        else:
            self.set_status("Stopped", TEXT_MUTED)

    # -- status endpoint -----------------------------------------------------
    def _start_poller(self, url: str) -> None:
        self._stop_poller()
        self.poller = StatusPoller(url)
        self.poller.start()

    def _stop_poller(self) -> None:
        if self.poller:
            self.poller.stop()
            self.poller = None

    def toggle_remote(self) -> None:
        """Watch (or stop watching) a miner that runs elsewhere, e.g. a headless Pi."""
        if self.remote_mode:
            self._stop_poller()
            self.remote_mode = False
            self.remote_btn.configure(text="Connect")
            self.start_btn.configure(state="normal" if not self.process else "disabled")
            self.stats = LogStats()
            self.set_status("Idle", TEXT_MUTED)
            return
        if self.process and self.process.poll() is None:
            messagebox.showinfo(APP_NAME, "Stop the miner on this computer first, then connect to the other one.")
            return
        try:
            url = status_url(self.remote_address.get())
        except ValueError as e:
            messagebox.showerror(APP_NAME, str(e))
            return
        self._start_poller(url)
        self.remote_mode = True
        self.remote_btn.configure(text="Disconnect")
        self.start_btn.configure(state="disabled")
        self.set_status(f"Connecting to {url.split('://', 1)[1].split('/')[0]}…", WARN)
        self.settings["remote_address"] = self.remote_address.get().strip()

    def view_stats(self) -> LogStats:
        """What the dashboard shows: the status endpoint when we have it, else the log."""
        if self.poller and self.poller.fresh():
            js = self.poller.latest
            s = stats_from_status(js)
            if not self.remote_mode:
                # Log-only details the endpoint does not carry.
                s.warnings, s.cpus = self.stats.warnings, self.stats.cpus
            return s
        return self.stats

    # -- plotter ---------------------------------------------------------
    def _refresh_plotter_defaults(self) -> None:
        dirs = [str(d) for d in (self.config_data.get("plot_dirs") or [])]
        if dirs:
            self.plot_dir_menu.configure(values=dirs)
            if not self.plot_dir.get():
                self.plot_dir.set(dirs[0])
        if not self.plot_account.get():
            accounts = accounts_in_dirs(dirs)
            if accounts:
                self.plot_account.set(str(accounts[0]))
            else:
                keys = list((self.config_data.get("account_id_to_secret_phrase") or {}).keys()) or list(
                    (self.config_data.get("account_id_to_target_deadline") or {}).keys()
                )
                if keys:
                    self.plot_account.set(str(keys[0]))

    def browse_plot_dir(self) -> None:
        path = filedialog.askdirectory(title="Plot directory", initialdir=self.plot_dir.get() or None)
        if path:
            self.plot_dir.set(path)

    def _list_devices(self) -> str:
        """Output of ``signum-plotter --list-devices`` (raises on failure)."""
        proc = subprocess.run([str(self.plotter_binary), "--list-devices"], capture_output=True, text=True, timeout=60)
        return proc.stdout + proc.stderr

    def _apply_devices(self, output: str) -> None:
        self.plot_devices = parse_device_list(output)
        values = ["CPU"] + [f"GPU {spec}  {desc}" for spec, desc in self.plot_devices]
        self.plot_device_menu.configure(values=values)
        if self.plot_device.get() not in values:
            # A remembered GPU that is no longer present; fall back to the CPU.
            self.plot_device.set("CPU")
        if self.plot_devices:
            hint = f"{len(self.plot_devices)} OpenCL device(s) found; pick one to plot on the GPU"
        else:
            first = output.strip().splitlines()[0] if output.strip() else "no OpenCL devices found"
            hint = first if len(first) < 90 else first[:87] + "..."
        if hasattr(self, "plot_device_hint"):
            self.plot_device_hint.configure(text=hint)

    def detect_gpus(self) -> None:
        if not self.plotter_binary:
            messagebox.showerror(APP_NAME, "signum-plotter binary not found.")
            return
        try:
            output = self._list_devices()
        except (OSError, subprocess.TimeoutExpired) as e:
            messagebox.showerror(APP_NAME, f"Could not list devices: {e}")
            return
        self._apply_devices(output)

    def detect_gpus_in_background(self) -> None:
        """Fill the device list on startup without blocking the window."""
        if not self.plotter_binary:
            return

        def work():
            try:
                output = self._list_devices()
            except (OSError, subprocess.TimeoutExpired):
                return
            try:
                self.master.after(0, lambda: self._apply_devices(output))
            except RuntimeError:
                pass  # window already closed

        threading.Thread(target=work, daemon=True).start()

    def _plotter_command(self, bench: bool) -> Optional[list[str]]:
        if not self.plotter_binary:
            messagebox.showerror(APP_NAME, "signum-plotter binary not found next to miner_ui.py or in target/release.\nBuild it with `cargo build --release` (add `--features opencl` for GPU plotting).")
            return None
        account = self.plot_account.get().strip()
        if not account.isdigit():
            messagebox.showerror(APP_NAME, "Enter the numeric account id.")
            return None
        directory = self.plot_dir.get().strip()
        if not bench and not Path(directory).is_dir():
            messagebox.showerror(APP_NAME, f"Plot directory does not exist:\n{directory or '(empty)'}")
            return None
        try:
            size_gb = float(self.plot_size.get().strip())
            nonces = int(size_gb * 4096)
            if nonces <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, "Size must be a positive number of GB.")
            return None
        cmd = [str(self.plotter_binary), "--id", account, "--path", directory or ".", "--nonces", str(min(nonces, 4096) if bench else nonces)]
        start = self.plot_start.get().strip()
        if start:
            if not start.isdigit():
                messagebox.showerror(APP_NAME, "Start nonce must be a whole number (or empty).")
                return None
            cmd += ["--start-nonce", start]
        device = self.plot_device.get()
        if device.startswith("GPU "):
            cmd += ["--gpu", device.split()[1]]
        threads = self.plot_threads.get().strip()
        if threads.isdigit() and not device.startswith("GPU "):
            cmd += ["--threads", threads]
        mem = self.plot_mem.get().strip()
        if mem:
            try:
                if float(mem) <= 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror(APP_NAME, "Memory must be a positive number of GB (or empty).")
                return None
            cmd += ["--mem", mem]
        if self.plot_low_priority.get():
            cmd.append("--low-priority")
        if bench:
            cmd.append("--bench")
        return cmd

    def start_plotter(self, bench: bool = False) -> None:
        if self.plot_process and self.plot_process.poll() is None:
            return
        cmd = self._plotter_command(bench)
        if not cmd:
            return
        try:
            self.plot_process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Failed to start plotter:\n{e}")
            self.plot_process = None
            return
        self.plot_stats = PlotterStats()
        self.plot_bar.set(0)
        self._set_text(self.plot_log, "$ " + " ".join(cmd) + "\n", readonly=True)
        self.plot_start_btn.configure(state="disabled")
        self.plot_stop_btn.configure(state="normal")
        self.plot_progress_label.configure(text="starting…", text_color=TEXT_MUTED)
        threading.Thread(target=self._pump_output, args=(self.plot_process, self.plot_queue), daemon=True).start()
        self.settings["plotter"] = {
            "account": self.plot_account.get(),
            "directory": self.plot_dir.get(),
            "size_gb": self.plot_size.get(),
            "start": self.plot_start.get(),
            "device": self.plot_device.get(),
            "threads": self.plot_threads.get(),
            "mem_gb": self.plot_mem.get(),
            "low_priority": self.plot_low_priority.get(),
        }

    def bench_plotter(self) -> None:
        self.start_plotter(bench=True)

    def stop_plotter(self) -> None:
        self._terminate(self.plot_process)
        self._plotter_exited()

    def _plotter_exited(self) -> None:
        code = self.plot_process.poll() if self.plot_process else None
        self.plot_process = None
        self.plot_start_btn.configure(state="normal")
        self.plot_stop_btn.configure(state="disabled")
        s = self.plot_stats
        if s.finished:
            self.plot_bar.set(1)
            self.plot_progress_label.configure(text=f"done: {s.done:,} nonces in {s.elapsed} ({s.rate:,} nonces/min, {s.mb_s:.1f} MB/s)" + (f" → {s.output_path}" if s.output_path else ""), text_color=SIGNUM_GREEN)
        elif s.error:
            self.plot_progress_label.configure(text=f"failed: {s.error}", text_color=ERROR)
        elif code not in (None, 0, -15):
            self.plot_progress_label.configure(text=f"plotter exited with status {code}", text_color=ERROR)
        else:
            self.plot_progress_label.configure(text="stopped (a partial plot file is removed by the plotter)", text_color=TEXT_MUTED)

    # -- periodic refresh ------------------------------------------------
    def _tick(self) -> None:
        drained = 0
        while drained < 500:
            try:
                line = self.log_queue.get_nowait()
            except queue.Empty:
                break
            if line is None:
                self.stats.flush()
                self._miner_exited()
                continue
            drained += 1
            self.stats.feed(line)
            level = LEVEL_RE.search(line)
            self.log_lines.append((level.group(1) if level else "INFO", line.rstrip("\n")))
        if len(self.log_lines) > 5000:
            del self.log_lines[: len(self.log_lines) - 5000]
        if drained:
            self._append_logs(self.log_lines[-drained:])

        plot_lines = []
        while True:
            try:
                line = self.plot_queue.get_nowait()
            except queue.Empty:
                break
            if line is None:
                self._plotter_exited()
                continue
            self.plot_stats.feed(line)
            plot_lines.append(line.rstrip("\n"))
        if plot_lines:
            self.plot_log.configure(state="normal")
            self.plot_log.insert("end", "\n".join(plot_lines) + "\n")
            self.plot_log.see("end")
            self.plot_log.configure(state="disabled")
            s = self.plot_stats
            if s.total and not s.finished:
                self.plot_bar.set(s.percent / 100)
                self.plot_progress_label.configure(text=f"{s.percent:.1f}%  {s.done:,}/{s.total:,} nonces · {s.rate:,} nonces/min ({s.mb_s:.1f} MB/s) · elapsed {s.elapsed} · eta {s.eta}", text_color=TEXT)

        self._refresh_dashboard()
        self.master.after(250, self._tick)

    def _refresh_dashboard(self) -> None:
        s = self.view_stats()
        poller = self.poller
        if self.remote_mode:
            host = poller.url.split("://", 1)[1].split("/")[0] if poller else ""
            running = bool(poller and poller.fresh())
            if running:
                self.set_status(f"Watching {host}", SIGNUM_GREEN)
            elif poller and poller.error:
                self.set_status(f"{host}: {poller.error}"[:60], ERROR)
        else:
            running = self.process is not None and self.process.poll() is None

        pool_down = s.pool_state == "unreachable"
        if running:
            if s.uptime_secs is not None:
                up = s.uptime_secs
            else:
                up = int(time.time() - (self.started_at or time.time()))
            sub = ("remote · " if self.remote_mode else "") + f"up {format_deadline(up)}" + (f" · {s.backend}" if s.backend and not self.remote_mode else "")
            if pool_down:
                self.tiles["status"].set("Pool down", sub, ERROR)
            else:
                self.tiles["status"].set("Mining", sub, SIGNUM_GREEN)
        elif self.remote_mode:
            self.tiles["status"].set("No data", poller.error if poller and poller.error else "waiting for the miner", WARN)
        else:
            self.tiles["status"].set("Idle", f"v{s.version}" if s.version else "", TEXT_MUTED)
        if s.capacity_tib:
            cap = f"{s.capacity_tib * 1.0995:.2f} TB" if s.capacity_tib >= 1 else f"{s.capacity_tib * 1024:.1f} GiB"
            sub = f"{s.drives} drive{'s' if s.drives != 1 else ''}"
            if s.unreadable:
                sub += f" · {s.unreadable} plot(s) unreadable"
            self.tiles["capacity"].set(cap, sub, WARN if s.unreadable else TEXT)
        else:
            self.tiles["capacity"].set("–", "no plots loaded", TEXT)
        if s.height:
            age = int(time.time() - s.block_started) if s.block_started else 0
            self.tiles["block"].set(f"{s.height:,}", f"scoop {s.scoop} · {age}s ago")
        else:
            self.tiles["block"].set("–", "waiting for pool")
        if s.rounds:
            rt = s.last_round_ms / 1000
            accent = ERROR if rt > 180 else WARN if rt > 120 else TEXT
            interrupted = f" · {s.interrupted} cut short" if s.interrupted else ""
            self.tiles["round"].set(f"{rt:.1f} s", f"{s.last_speed:.0f} MiB/s · {s.rounds} rounds{interrupted}", accent)
        else:
            self.tiles["round"].set("–", "")
        if s.best_deadline is not None and s.best_deadline_height == s.height:
            self.tiles["deadline"].set(format_deadline(s.best_deadline), f"block {s.height:,}")
        elif s.height:
            self.tiles["deadline"].set("–", "scanning…")
        else:
            self.tiles["deadline"].set("–", "this block")
        rej = f" · {s.rejected} rejected" if s.rejected else ""
        self.tiles["accepted"].set(str(s.accepted), (s.last_accepted or "submissions") + rej, ERROR if s.rejected else TEXT)
        value, sub, pct = effective_summary(s.accounts)
        if pct < 0 and not s.accounts and running and not (poller and poller.fresh()):
            sub = "in the 5-minute report"
        colour = TEXT if pct < 0 else SIGNUM_GREEN if pct >= 90 else WARN if pct >= 75 else ERROR
        self.tiles["effective"].set(value, sub, colour)
        health = "ok"
        colour = SIGNUM_GREEN if running else TEXT_MUTED
        if any(d.status != "HEALTHY" for d in s.drive_health.values()):
            health, colour = "check", WARN
        if s.dropped:
            health, colour = f"{len(s.dropped)} dropped", ERROR
        self.tiles["health"].set(health if s.drives else "–", f"{s.errors} errors · {s.warnings} warnings")
        self.tiles["health"].value.configure(text_color=colour)

        self.chart.update_history(s.round_history)

        lines = []
        if s.drive_health:
            lines.append(f"{'drive':<10} {'status':<9} {'last round':>10} {'speed':>11} {'slowest':>8} {'errors':>8}")
            for d in sorted(s.drive_health.values(), key=lambda d: -d.last_round_s):
                lines.append(f"{d.drive:<10} {d.status:<9} {d.last_round_s:>8.1f} s {d.speed:>7.0f} MiB/s {d.slowest_s:>6.1f} s {d.failed:>3}/{d.total:<4}")
            lines.append("")
        for d in s.dirs:
            lines.append(f"{d[1]:>4} files  {d[2]:7.3f} TiB  {d[0]}{('  ' + d[3]) if d[3] else ''}")
        self._set_text(self.dirs_box, "\n".join(lines) or "No plot directories reported yet.", readonly=True)
        report = s.metrics_report or "The miner prints a metrics summary every 5 minutes (live with status_listen)."
        self._set_text(self.metrics_box, report, readonly=True)
        if s.version:
            where = f" · {self.poller.url.split('://', 1)[1].split('/')[0]}" if self.remote_mode and self.poller else ""
            self.head_sub.configure(text=f"signum-miner v{s.version}" + (f" · {s.backend}" if s.backend else "") + (f" · {s.cpus} CPUs" if s.cpus else "") + where)

    # -- logs ------------------------------------------------------------
    def _visible(self, level: str, line: str = "") -> bool:
        f = self.log_filter.get()
        order = {"TRACE": 0, "DEBUG": 1, "INFO": 2, "WARN": 3, "ERROR": 4}
        threshold = {"all": 0, "info+": 2, "warn+": 3, "error": 4}[f]
        if order.get(level, 2) < threshold:
            return False
        needle = self.log_search.get().strip().lower()
        return not needle or needle in line.lower()

    def _append_logs(self, lines) -> None:
        inner = self.log_text._textbox
        self.log_text.configure(state="normal")
        for level, line in lines:
            if not self._visible(level, line):
                continue
            tag = "good" if "deadline accepted" in line or "round finished" in line else level
            inner.insert("end", compact_log_line(line) + "\n", tag)
        self.log_text.configure(state="disabled")
        if self.autoscroll.get():
            self.log_text.see("end")

    def _render_logs(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._append_logs(self.log_lines)

    def clear_logs(self) -> None:
        self.log_lines.clear()
        self._render_logs()

    def save_logs(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save miner log",
            defaultextension=".log",
            initialfile=time.strftime("signum-miner-%Y%m%d-%H%M%S.log"),
            filetypes=[("Log", "*.log *.txt"), ("All files", "*")],
        )
        if not path:
            return
        try:
            Path(path).write_text("\n".join(line for _lvl, line in self.log_lines) + "\n", encoding="utf-8")
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Could not save the log:\n{e}")

    # -- helpers ---------------------------------------------------------
    def set_status(self, text: str, colour: str = TEXT_MUTED) -> None:
        self.status_dot.configure(text=f"●  {text}", text_color=colour)

    @staticmethod
    def _set_text(box, text: str, readonly: bool = False) -> None:
        if readonly:
            current = box.get("1.0", "end").rstrip("\n")
            if current == text:
                return
            box.configure(state="normal")
        box.delete("1.0", "end")
        box.insert("1.0", text)
        if readonly:
            box.configure(state="disabled")

    def persist_settings(self) -> None:
        self.settings["config_path"] = self.config_path.get()
        self.settings["geometry"] = self.master.geometry()
        self.settings["page"] = getattr(self, "current_page", "dashboard")
        self.settings["remote_address"] = self.remote_address.get().strip()
        self.settings["plotter"] = {
            "account": self.plot_account.get(),
            "directory": self.plot_dir.get(),
            "size_gb": self.plot_size.get(),
            "start": self.plot_start.get(),
            "device": self.plot_device.get(),
            "threads": self.plot_threads.get(),
            "mem_gb": self.plot_mem.get(),
            "low_priority": self.plot_low_priority.get(),
        }
        save_settings(self.settings)

    def on_close(self) -> None:
        running = [p for p in (self.process, self.plot_process) if p and p.poll() is None]
        if running:
            what = "The miner" if self.process in running else "The plotter"
            if len(running) == 2:
                what = "The miner and the plotter"
            if not messagebox.askyesno(APP_NAME, f"{what} is running. Stop and quit?"):
                return
            self.stop_miner()
            self.stop_plotter()
        self._stop_poller()
        self.persist_settings()
        self.master.destroy()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Signum Miner UI")
    parser.add_argument("--config", help="config.yaml to open (default: last used, or next to miner_ui.py)")
    parser.add_argument("--screenshot", help=argparse.SUPPRESS)
    parser.add_argument("--screenshot-page", default="dashboard", help=argparse.SUPPRESS)
    parser.add_argument("--autostart", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--autoplot", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--remote", help="watch the miner at this status address (host:port) on start")
    args = parser.parse_args(argv)

    if ctk is None:
        print("The GUI needs tkinter, customtkinter and pillow: pip install -r requirements.txt", file=sys.stderr)
        return 1

    apply_signum_theme()
    root = ctk.CTk()
    app = MinerUI(root, Path(args.config) if args.config else None)
    root.protocol("WM_DELETE_WINDOW", app.on_close)

    if args.remote:
        app.remote_address.set(args.remote)
        root.after(300, app.toggle_remote)
    if args.autostart:
        root.after(300, app.start_miner)
    if args.autoplot:
        root.after(300, app.bench_plotter)
    if args.screenshot:
        def shoot():
            app.show_page(args.screenshot_page)
            root.update()
            subprocess.run(["scrot", "-o", args.screenshot], check=False)
            app.stop_miner()
            app.stop_plotter()
            root.destroy()

        root.after(9000 if (args.autostart or args.autoplot or args.remote) else 1500, shoot)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
