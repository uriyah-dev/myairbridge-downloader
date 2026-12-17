#!/usr/bin/env python3
"""
MyAirBridge Terminal UI (TUI) — Zero Dependencies (Python stdlib curses + curl)
Interactive folder/file picker and live progress monitor that streams directly
to an external drive without writing to the internal SSD.
"""

import argparse
import curses
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from mab_download import (
    file_crc32_hex,
    human_size,
    mab_api_post,
    parse_mab_url,
)


@dataclass
class FileEntry:
    fid: str
    name: str
    rel_path: Path
    size: int
    crc32: str
    selected: bool = True
    downloaded: int = 0
    status: str = "PENDING"  # PENDING, SKIP, DL, CHK, OK, ERR
    error: str = ""


@dataclass
class TreeNode:
    name: str
    rel_path: Path
    is_dir: bool
    depth: int = 0
    expanded: bool = True
    file_entry: FileEntry | None = None
    children: list["TreeNode"] = field(default_factory=list)

    def iter_files(self) -> list[FileEntry]:
        if not self.is_dir:
            return [self.file_entry] if self.file_entry else []
        out: list[FileEntry] = []
        for ch in self.children:
            out.extend(ch.iter_files())
        return out

    def total_size(self) -> int:
        return sum(f.size for f in self.iter_files())

    def selected_size(self) -> int:
        return sum(f.size for f in self.iter_files() if f.selected)

    def downloaded_size(self) -> int:
        return sum(min(f.downloaded, f.size) for f in self.iter_files() if f.selected)

    def selection_state(self) -> str:
        files = self.iter_files()
        if not files:
            return " "
        sel = sum(1 for f in files if f.selected)
        if sel == 0:
            return " "
        if sel == len(files):
            return "x"
        return "-"

    def set_selected(self, value: bool) -> None:
        for f in self.iter_files():
            f.selected = value


def build_rel_path(f: dict) -> Path:
    fname = f["name"]
    fpath = f.get("path")
    if isinstance(fpath, list):
        parts = [str(p).strip("/") for p in fpath if p and str(p).strip("/")]
        return Path(*parts) / fname if parts else Path(fname)
    if isinstance(fpath, str) and fpath.strip("/"):
        return Path(fpath.lstrip("/")) / fname
    return Path(fname)


def build_tree(entries: list[FileEntry]) -> TreeNode:
    root = TreeNode(name=".", rel_path=Path("."), is_dir=True, depth=-1, expanded=True)
    dir_map: dict[Path, TreeNode] = {Path("."): root}

    for entry in entries:
        parent_path = entry.rel_path.parent
        # Ensure all ancestor directory nodes exist
        parts = parent_path.parts if str(parent_path) != "." else ()
        cur_path = Path(".")
        parent_node = root
        for depth, part in enumerate(parts):
            cur_path = cur_path / part if str(cur_path) != "." else Path(part)
            if cur_path not in dir_map:
                node = TreeNode(
                    name=part,
                    rel_path=cur_path,
                    is_dir=True,
                    depth=depth,
                    expanded=True,
                )
                dir_map[cur_path] = node
                parent_node.children.append(node)
            parent_node = dir_map[cur_path]

        fnode = TreeNode(
            name=entry.name,
            rel_path=entry.rel_path,
            is_dir=False,
            depth=len(parts),
            expanded=False,
            file_entry=entry,
        )
        parent_node.children.append(fnode)

    def sort_children(node: TreeNode) -> None:
        node.children.sort(key=lambda n: (not n.is_dir, n.name.lower()))
        for ch in node.children:
            if ch.is_dir:
                sort_children(ch)

    sort_children(root)
    return root


def flatten_visible(root: TreeNode) -> list[TreeNode]:
    rows: list[TreeNode] = []

    def walk(node: TreeNode) -> None:
        for ch in node.children:
            rows.append(ch)
            if ch.is_dir and ch.expanded:
                walk(ch)

    walk(root)
    return rows


def fetch_transfer(url: str, password: str = "") -> tuple[str, str, str, list[dict], list[FileEntry]]:
    transfer_id, location = parse_mab_url(url)
    api_host = f"https://api-{location}.myairbridge.com"
    sess_resp = mab_api_post(f"{api_host}/common/GetSession/", "GetSession", {})
    session_id = sess_resp.get("data", {}).get("id") or ""

    raw_files: list[dict] = []
    offset = 0
    page_size = 1000
    while True:
        resp = mab_api_post(
            f"{api_host}/common/GetTransfer/",
            "GetTransfer",
            {
                "count": page_size,
                "id": transfer_id,
                "id_email": None,
                "id_link": None,
                "offset": offset,
                "password": password or None,
            },
            session_id=session_id,
        )
        data = resp.get("data", {})
        if offset == 0:
            if not data.get("exists", False) or data.get("deleted", False):
                raise RuntimeError("Transfer does not exist or has been deleted.")
            if data.get("password_protected") and not password:
                raise PermissionError("PASSWORD_REQUIRED")
        batch = data.get("files") or []
        raw_files.extend(batch)
        total_count = int(data.get("files_count") or len(raw_files))
        if len(raw_files) >= total_count or not batch:
            break
        offset += len(batch)

    if not raw_files:
        raise RuntimeError("No files found in transfer.")

    entries = [
        FileEntry(
            fid=f["id"],
            name=f["name"],
            rel_path=build_rel_path(f),
            size=int(f.get("size", 0)),
            crc32=(f.get("crc32") or "").lower(),
        )
        for f in raw_files
    ]
    return transfer_id, location, session_id, raw_files, entries


def format_bar(ratio: float, width: int = 18) -> str:
    ratio = max(0.0, min(1.0, ratio))
    filled = int(round(ratio * width))
    return "[" + ("#" * filled) + ("-" * (width - filled)) + "]"


def format_eta(seconds: float) -> str:
    if seconds <= 0 or seconds > 360000:
        return "--:--"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m:02d}m {sec:02d}s"


def safe_addstr(stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = stdscr.getmaxyx()
    if y < 0 or y >= max_y or x >= max_x:
        return
    avail = max_x - x - 1
    if avail <= 0:
        return
    try:
        stdscr.addnstr(y, x, text, avail, attr)
    except curses.error:
        pass


def prompt_line_in_curses(stdscr, prompt: str, initial: str = "", hidden: bool = False) -> str | None:
    max_y, max_x = stdscr.getmaxyx()
    buf = list(initial)
    curses.curs_set(1)
    try:
        while True:
            stdscr.move(max_y - 1, 0)
            stdscr.clrtoeol()
            shown = ("*" * len(buf)) if hidden else "".join(buf)
            line = f"{prompt}{shown}"
            safe_addstr(stdscr, max_y - 1, 0, line, curses.A_REVERSE)
            stdscr.refresh()
            ch = stdscr.get_wch()
            if ch in ("\n", "\r", curses.KEY_ENTER):
                return "".join(buf).strip()
            if ch == "\x1b":  # ESC
                return None
            if ch in ("\x7f", "\b", curses.KEY_BACKSPACE):
                if buf:
                    buf.pop()
            elif isinstance(ch, str) and ch.isprintable():
                buf.append(ch)
    finally:
        curses.curs_set(0)


def get_free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def scan_existing_files(entries: list[FileEntry], target_dir: Path) -> None:
    for e in entries:
        dest = target_dir / e.rel_path
        if dest.exists():
            sz = dest.stat().st_size
            if sz == e.size:
                e.downloaded = sz
                e.status = "SKIP"
            elif sz < e.size:
                e.downloaded = sz
                e.status = "PENDING"


class MabTuiApp:
    def __init__(
        self,
        url: str,
        output_dir: Path,
        password: str = "",
        no_subdir: bool = False,
    ) -> None:
        self.url = url
        self.base_dir = output_dir.resolve()
        self.password = password
        self.no_subdir = no_subdir

        self.transfer_id = ""
        self.location = ""
        self.session_id = ""
        self.raw_files: list[dict] = []
        self.entries: list[FileEntry] = []
        self.root: TreeNode = TreeNode(".", Path("."), True, -1, True)
        self.target_dir: Path = self.base_dir

        self.cursor = 0
        self.scroll = 0
        self.message = ""
        self.mode = "BROWSE"  # BROWSE | DOWNLOAD | DONE
        self.speed_bps = 0.0
        self.dl_start_time = 0.0
        self.dl_initial_bytes = 0
        self.cancelled = False

    def load(self) -> None:
        tid, loc, sid, raw_files, entries = fetch_transfer(self.url, self.password)
        self.transfer_id = tid
        self.location = loc
        self.session_id = sid
        self.raw_files = raw_files
        self.entries = entries
        self.target_dir = self.base_dir if self.no_subdir else (self.base_dir / tid)
        scan_existing_files(self.entries, self.target_dir)
        self.root = build_tree(self.entries)
        self.cursor = 0
        self.scroll = 0

    def init_colors(self) -> None:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)     # header / dirs
        curses.init_pair(2, curses.COLOR_GREEN, -1)    # ok / fits / selected
        curses.init_pair(3, curses.COLOR_YELLOW, -1)   # partial / downloading
        curses.init_pair(4, curses.COLOR_RED, -1)      # error / not enough space
        curses.init_pair(5, curses.COLOR_WHITE, curses.COLOR_BLUE)  # cursor row

    def draw(self, stdscr) -> None:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        rows = flatten_visible(self.root)

        if rows:
            self.cursor = max(0, min(self.cursor, len(rows) - 1))
        else:
            self.cursor = 0

        # Header (lines 0..3)
        sel_files = [e for e in self.entries if e.selected]
        sel_bytes = sum(e.size for e in sel_files)
        remaining_bytes = sum(max(0, e.size - e.downloaded) for e in sel_files)
        free_bytes = get_free_bytes(self.target_dir)
        fits = remaining_bytes <= free_bytes

        title = f" MyAirBridge Direct TUI | Transfer: {self.transfer_id} ({self.location}) | Mode: {self.mode} "
        safe_addstr(stdscr, 0, 0, title.ljust(max_x - 1), curses.color_pair(1) | curses.A_BOLD | curses.A_REVERSE)

        safe_addstr(stdscr, 1, 1, f"Dest: {self.target_dir}")

        space_str = (
            f"Selected: {len(sel_files)}/{len(self.entries)} files ({human_size(sel_bytes)})"
            f" | Need: {human_size(remaining_bytes)} | Free: {human_size(free_bytes)}"
        )
        space_attr = curses.color_pair(2) if fits else (curses.color_pair(4) | curses.A_BOLD)
        if not fits:
            space_str += " [NOT ENOUGH SPACE]"
        safe_addstr(stdscr, 2, 1, space_str, space_attr)

        # Overall progress bar line (line 3)
        dl_bytes = sum(min(e.downloaded, e.size) for e in sel_files)
        overall_ratio = (dl_bytes / sel_bytes) if sel_bytes > 0 else 0.0
        eta_str = ""
        if self.mode == "DOWNLOAD" and self.speed_bps > 0:
            eta_str = f" | {human_size(int(self.speed_bps))}/s | ETA {format_eta((sel_bytes - dl_bytes) / self.speed_bps)}"
        bar_line = (
            f"Overall: {format_bar(overall_ratio, 24)} {overall_ratio * 100:5.1f}%"
            f" ({human_size(dl_bytes)} / {human_size(sel_bytes)}){eta_str}"
        )
        safe_addstr(stdscr, 3, 1, bar_line, curses.color_pair(3) if self.mode == "DOWNLOAD" else curses.A_DIM)
        safe_addstr(stdscr, 4, 0, "-" * (max_x - 1), curses.A_DIM)

        # Tree list area (lines 5 .. max_y - 3)
        list_top = 5
        list_height = max(1, max_y - list_top - 2)

        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + list_height:
            self.scroll = self.cursor - list_height + 1

        visible_slice = rows[self.scroll : self.scroll + list_height]
        for i, node in enumerate(visible_slice):
            y = list_top + i
            abs_idx = self.scroll + i
            is_cur = abs_idx == self.cursor

            indent = "  " * node.depth
            mark = f"[{node.selection_state()}]"

            if node.is_dir:
                arrow = "v " if node.expanded else "> "
                n_total = node.total_size()
                n_sel = node.selected_size()
                n_dl = node.downloaded_size()
                pct = (n_dl / n_sel * 100.0) if n_sel > 0 else 0.0
                label = f"{indent}{mark} {arrow}{node.name}/"
                right = f"{pct:5.1f}%  {human_size(n_sel):>9} / {human_size(n_total):>9}"
                attr = curses.color_pair(1) | curses.A_BOLD
            else:
                e = node.file_entry
                assert e is not None
                pct = (min(e.downloaded, e.size) / e.size * 100.0) if e.size > 0 else 100.0
                st_tag = {
                    "PENDING": "    ",
                    "SKIP": "DONE",
                    "DL": " DL ",
                    "CHK": "CRC ",
                    "OK": " OK ",
                    "ERR": "ERR!",
                }.get(e.status, e.status[:4])
                label = f"{indent}{mark}   {node.name}"
                right = f"[{st_tag}] {pct:5.1f}%  {human_size(e.size):>9}"
                if e.status in ("OK", "SKIP"):
                    attr = curses.color_pair(2)
                elif e.status in ("DL", "CHK"):
                    attr = curses.color_pair(3) | curses.A_BOLD
                elif e.status == "ERR":
                    attr = curses.color_pair(4) | curses.A_BOLD
                else:
                    attr = curses.A_NORMAL

            if is_cur:
                attr = curses.color_pair(5) | curses.A_BOLD

            # Compose left + right aligned columns
            right_w = len(right) + 2
            left_max = max(10, max_x - right_w - 2)
            if len(label) > left_max:
                label = label[: left_max - 1] + "~"
            full_line = f" {label.ljust(left_max)} {right} "
            safe_addstr(stdscr, y, 0, full_line.ljust(max_x - 1), attr)

        # Status / message line (max_y - 2)
        safe_addstr(stdscr, max_y - 2, 0, "-" * (max_x - 1), curses.A_DIM)
        if self.message:
            safe_addstr(stdscr, max_y - 2, 1, f" {self.message} ", curses.color_pair(3) | curses.A_BOLD)

        # Footer hotkeys (max_y - 1)
        if self.mode == "DOWNLOAD":
            footer = " [Up/Down] Scroll  [Enter] Expand/Collapse  [q] Cancel download "
        else:
            footer = " [Up/Down] Move  [Space] Toggle  [Enter] Folder  [a] All  [n] None  [o] Dest  [d] Download  [q] Quit "
        safe_addstr(stdscr, max_y - 1, 0, footer.ljust(max_x - 1), curses.A_REVERSE)
        stdscr.refresh()

    def create_ticket(self) -> str:
        dl_host = f"https://download-{self.location}.myairbridge.com"
        files_map = [
            {"id": f["id"], "name": f["name"], "path": f.get("path")}
            for f in self.raw_files
        ]
        resp = mab_api_post(
            f"{dl_host}/api/CreateTicket2/",
            "CreateTicket2",
            {
                "files_map": files_map,
                "password": self.password,
                "src": 6,
                "srcId": self.transfer_id,
            },
            session_id=self.session_id,
        )
        ticket = resp.get("data", {}).get("ticket")
        if not ticket:
            raise RuntimeError("Failed to create download ticket.")
        return ticket

    def get_file_link(self, fid: str, ticket: str) -> tuple[str, str]:
        dl_host = f"https://download-{self.location}.myairbridge.com"
        api_host = f"https://api-{self.location}.myairbridge.com"
        resp = mab_api_post(
            f"{dl_host}/api/createDownload/",
            "createDownload",
            {
                "channel": "",
                "content_id": fid,
                "download_type": "file",
                "source": "html5_beta",
                "ticket": ticket,
            },
            session_id=self.session_id,
        )
        link = resp.get("data", {}).get("link")
        if not link:
            # Refresh session & ticket once
            sess = mab_api_post(f"{api_host}/common/GetSession/", "GetSession", {})
            self.session_id = sess.get("data", {}).get("id") or self.session_id
            ticket = self.create_ticket()
            resp = mab_api_post(
                f"{dl_host}/api/createDownload/",
                "createDownload",
                {
                    "channel": "",
                    "content_id": fid,
                    "download_type": "file",
                    "source": "html5_beta",
                    "ticket": ticket,
                },
                session_id=self.session_id,
            )
            link = resp.get("data", {}).get("link")
        if not link:
            raise RuntimeError(f"Failed to get download link for {fid}")
        return link, ticket

    def handle_nav_key(self, key: int, rows: list[TreeNode]) -> bool:
        if key in (curses.KEY_UP, ord("k")):
            self.cursor = max(0, self.cursor - 1)
            return True
        if key in (curses.KEY_DOWN, ord("j")):
            self.cursor = min(max(0, len(rows) - 1), self.cursor + 1)
            return True
        if key == curses.KEY_PPAGE:
            self.cursor = max(0, self.cursor - 15)
            return True
        if key == curses.KEY_NPAGE:
            self.cursor = min(max(0, len(rows) - 1), self.cursor + 15)
            return True
        if key in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT, ord("l")):
            if rows and rows[self.cursor].is_dir:
                rows[self.cursor].expanded = not rows[self.cursor].expanded if key in (curses.KEY_ENTER, 10, 13) else True
            return True
        if key in (curses.KEY_LEFT, ord("h")):
            if rows and rows[self.cursor].is_dir:
                rows[self.cursor].expanded = False
            return True
        return False

    def run_download(self, stdscr) -> None:
        selected = [e for e in self.entries if e.selected]
        if not selected:
            self.message = "Nothing selected. Press Space to select files/folders."
            return

        remaining = sum(max(0, e.size - e.downloaded) for e in selected)
        free = get_free_bytes(self.target_dir)
        if remaining > free:
            self.message = f"Not enough free space! Need {human_size(remaining)}, Free {human_size(free)}."
            return

        self.mode = "DOWNLOAD"
        self.cancelled = False
        self.message = "Creating download ticket..."
        self.draw(stdscr)

        try:
            ticket = self.create_ticket()
        except Exception as exc:
            self.mode = "BROWSE"
            self.message = f"Ticket error: {exc}"
            return

        self.target_dir.mkdir(parents=True, exist_ok=True)
        self.dl_start_time = time.monotonic()
        self.dl_initial_bytes = sum(min(e.downloaded, e.size) for e in selected)
        stdscr.nodelay(True)

        completed_count = 0
        error_count = 0

        try:
            for idx, entry in enumerate(selected, 1):
                if self.cancelled:
                    break

                dest = self.target_dir / entry.rel_path
                # Verify already-complete files
                if dest.exists() and dest.stat().st_size == entry.size:
                    entry.status = "CHK"
                    self.message = f"[{idx}/{len(selected)}] Verifying existing {entry.name}..."
                    self.draw(stdscr)
                    actual_crc = file_crc32_hex(dest)
                    if (not entry.crc32) or (actual_crc == entry.crc32):
                        entry.downloaded = entry.size
                        entry.status = "SKIP"
                        completed_count += 1
                        continue

                entry.status = "DL"
                self.message = f"[{idx}/{len(selected)}] Downloading {entry.rel_path}..."
                self.draw(stdscr)

                try:
                    link, ticket = self.get_file_link(entry.fid, ticket)
                except Exception as exc:
                    entry.status = "ERR"
                    entry.error = str(exc)
                    error_count += 1
                    continue

                dest.parent.mkdir(parents=True, exist_ok=True)
                cmd = [
                    "curl",
                    "-L",
                    "-C", "-",
                    "--fail",
                    "--retry", "3",
                    "--retry-delay", "2",
                    "-sS",
                    "-o", str(dest),
                    link,
                ]
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

                while proc.poll() is None:
                    if dest.exists():
                        try:
                            entry.downloaded = dest.stat().st_size
                        except OSError:
                            pass

                    elapsed = max(0.01, time.monotonic() - self.dl_start_time)
                    cur_total = sum(min(e.downloaded, e.size) for e in selected)
                    self.speed_bps = max(0.0, (cur_total - self.dl_initial_bytes) / elapsed)
                    self.draw(stdscr)

                    key = stdscr.getch()
                    if key != -1:
                        rows = flatten_visible(self.root)
                        if key in (ord("q"), ord("Q")):
                            self.cancelled = True
                            proc.terminate()
                            try:
                                proc.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                            break
                        self.handle_nav_key(key, rows)

                    time.sleep(0.12)

                if self.cancelled:
                    entry.status = "PENDING"
                    break

                rc = proc.returncode
                if rc != 0:
                    entry.status = "ERR"
                    error_count += 1
                    continue

                entry.downloaded = dest.stat().st_size if dest.exists() else 0
                entry.status = "CHK"
                self.message = f"[{idx}/{len(selected)}] Verifying CRC32 for {entry.name}..."
                self.draw(stdscr)

                actual_crc = file_crc32_hex(dest)
                if entry.downloaded == entry.size and ((not entry.crc32) or actual_crc == entry.crc32):
                    entry.status = "OK"
                    completed_count += 1
                else:
                    entry.status = "ERR"
                    error_count += 1
        finally:
            stdscr.nodelay(False)

        if self.cancelled:
            self.mode = "BROWSE"
            self.message = "Download cancelled. Partial files kept for resume (press 'd' to resume)."
        elif error_count > 0:
            self.mode = "DONE"
            self.message = f"Finished with {error_count} error(s). Completed: {completed_count}/{len(selected)}."
        else:
            self.mode = "DONE"
            self.message = f"All {completed_count} selected files downloaded & verified! Press 'q' to quit."

    def main_loop(self, stdscr) -> None:
        curses.curs_set(0)
        self.init_colors()
        stdscr.keypad(True)

        while True:
            self.draw(stdscr)
            key = stdscr.getch()
            rows = flatten_visible(self.root)

            if key in (ord("q"), ord("Q")):
                break
            if self.handle_nav_key(key, rows):
                continue
            if key == ord(" "):
                if rows:
                    node = rows[self.cursor]
                    new_state = node.selection_state() != "x"
                    node.set_selected(new_state)
                    self.message = ""
            elif key in (ord("a"), ord("A")):
                self.root.set_selected(True)
                self.message = "Selected all files."
            elif key in (ord("n"), ord("N")):
                self.root.set_selected(False)
                self.message = "Cleared selection."
            elif key in (ord("o"), ord("O")):
                new_dest = prompt_line_in_curses(stdscr, "Output dir: ", str(self.base_dir))
                if new_dest:
                    self.base_dir = Path(os.path.expanduser(new_dest)).resolve()
                    self.target_dir = self.base_dir if self.no_subdir else (self.base_dir / self.transfer_id)
                    for e in self.entries:
                        e.downloaded = 0
                        e.status = "PENDING"
                    scan_existing_files(self.entries, self.target_dir)
                    self.message = f"Destination updated -> {self.target_dir}"
            elif key in (ord("d"), ord("D")):
                self.run_download(stdscr)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Interactive Terminal UI (TUI) for MyAirBridge Direct Downloader (zero dependencies)."
    )
    parser.add_argument("url", nargs="?", default="", help="MyAirBridge URL (prompts if omitted)")
    parser.add_argument(
        "-o", "--output",
        default="",
        help="Destination directory on external drive (prompts if URL omitted, else '.')",
    )
    parser.add_argument("-p", "--password", default="", help="Transfer password, if required")
    parser.add_argument("--no-subdir", action="store_true", help="Do not create <transfer_id> subfolder")
    args = parser.parse_args()

    url = args.url.strip()
    if not url:
        try:
            url = input("Paste MyAirBridge URL: ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
    if not url:
        print("No URL provided.", file=sys.stderr)
        return 1

    out_str = args.output.strip()
    if not out_str and not args.url:
        default_dir = os.getcwd()
        try:
            entered = input(f"Destination folder [{default_dir}]: ").strip()
            out_str = entered or default_dir
        except (EOFError, KeyboardInterrupt):
            return 0
    output_dir = Path(os.path.expanduser(out_str or ".")).resolve()

    password = args.password
    app = MabTuiApp(url=url, output_dir=output_dir, password=password, no_subdir=args.no_subdir)

    print("Fetching transfer file list...")
    while True:
        try:
            app.load()
            break
        except PermissionError:
            try:
                app.password = input("Transfer is password-protected. Enter password: ").strip()
            except (EOFError, KeyboardInterrupt):
                return 0
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    curses.wrapper(app.main_loop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
