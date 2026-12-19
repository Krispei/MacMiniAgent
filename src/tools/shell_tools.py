"""run_command: Unix shell commands for the agent, sandboxed to the vault.

Commands run under macOS's Seatbelt sandbox (sandbox-exec) with the same rules as the
filesystem tools, so the two can be mixed freely:
- the working directory is a vault folder, and paths mean the same thing in both;
- writes are allowed only inside the vault (plus a private temp dir), never in .git,
  .trash or anywhere else in your home folder;
- nothing outside the vault in your home folder can even be read (no ~/.ssh, keychain
  files, tokens, browser data), and there is no network;
- programs that reach outside the sandbox through other processes are blocked:
  security (keychain), osascript, open, pbcopy/pbpaste, screencapture, sudo;
- a file a command deletes is not lost: every vault file is hard-linked (no data is
  copied) into a snapshot folder outside the vault before the command runs, and
  deleted ones are restored into .trash, just like delete_path.

After each command the tool reports which vault files were created, modified, moved
or deleted, so the model knows what changed without listing folders again.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import time
from pathlib import Path

from filesystem.filesystem import HIDDEN_NAMES, TRASH_DIR, FileSystem
from logger import logger
from tools.tool_reporter import create_report

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SHELL = "/bin/bash"
WORK_DIR = Path("/private/tmp/agent-shell")      # $HOME and $TMPDIR inside the sandbox
SNAPSHOT_DIR = WORK_DIR / "snapshots"     # outside the vault, so vault backups never pick it up
MAX_TIMEOUT = 300
MAX_STDOUT_CHARS = 3000       # with stderr, keeps one call well inside the 8k context
MAX_STDERR_CHARS = 1500
MAX_SNAPSHOT_FILES = 20000    # above this, deletions aren't backed up (and the report says so)
MAX_CHANGES_SHOWN = 15
BLOCKED_PROGRAMS = [
    "/usr/bin/security", "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/pbcopy",
    "/usr/bin/pbpaste", "/usr/sbin/screencapture", "/usr/bin/sudo", "/bin/launchctl",
]


def _sb(path: Path | str) -> str:
    """A path as a Seatbelt string literal."""
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ancestors(vault: Path, home: Path) -> str:
    """Lets the shell stat the folders above the vault inside home (needed to resolve its cwd)."""
    above = [p for p in vault.parents if p == home or p.is_relative_to(home)]
    return f"(allow file-read-metadata {' '.join(f'(literal {_sb(p)})' for p in above)})\n" if above else ""


def _profile(vault: Path, snapshot: Path) -> str:
    home = Path.home().resolve()
    return f"""(version 1)
(allow default)
(deny network*)
(deny file-write*)
(allow file-write*
  (subpath {_sb(vault)})
  (subpath {_sb(WORK_DIR)})
  (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper") (regex #"^/dev/fd/"))
(deny file-write* (subpath {_sb(vault / '.git')}) (subpath {_sb(vault / TRASH_DIR)}) (subpath {_sb(SNAPSHOT_DIR)}))
(deny file-read* (subpath {_sb(home)}))
(allow file-read* (subpath {_sb(vault)}) (subpath {_sb(WORK_DIR)}))
{_ancestors(vault, home)}(deny process-exec {" ".join(f"(literal {_sb(p)})" for p in BLOCKED_PROGRAMS)})
(deny appleevent-send)
"""


def _env() -> dict:
    """A clean environment: no API keys or tokens from the agent's own environment."""
    return {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(WORK_DIR / "home"),
        "TMPDIR": str(WORK_DIR / "tmp"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "PAGER": "cat",
        "GIT_PAGER": "cat",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",       # read-only git commands don't try to write .git/index
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _clip(text: str, limit: int) -> str:
    """Head and tail of long output, with a pointer to the file tools for the rest."""
    text = text.replace("\r\n", "\n")
    if len(text) <= limit:
        return text
    half = limit // 2
    head, tail = text[:half], text[-half:]
    omitted = text[half:-half].count("\n")
    return (f"{head}\n[… {omitted} lines omitted. For long output, write it to a file "
            f"(e.g. > agent-scratch/out.txt) and use read_file or search_files on it.]\n{tail}")


class ShellTools:
    def __init__(self, FileSystem: FileSystem):
        self.fs = FileSystem
        self.root = FileSystem.root
        for d in (WORK_DIR / "home", WORK_DIR / "tmp", SNAPSHOT_DIR):
            d.mkdir(parents=True, exist_ok=True)
        # Snapshots left behind by a crash: they only hold extra links, so drop them.
        for stale in SNAPSHOT_DIR.iterdir():
            shutil.rmtree(stale, ignore_errors=True)

    @staticmethod
    def available() -> bool:
        return Path(SANDBOX_EXEC).exists()

    # ---------- vault snapshot: change report + recoverable deletes ----------

    def _scan(self) -> tuple[dict, set]:
        """{relpath: (inode, size, mtime_ns)} for vault files, and the set of folders.
        Skips .git, .trash and snapshots; never follows symlinks."""
        files, dirs = {}, set()
        for dirpath, dirnames, filenames in os.walk(self.root):
            rel_dir = Path(dirpath).relative_to(self.root)
            if rel_dir == Path("."):
                dirnames[:] = [d for d in dirnames if d not in (".git", TRASH_DIR)]
            for d in dirnames:
                dirs.add((rel_dir / d).as_posix())
            for name in filenames:
                p = Path(dirpath) / name
                try:
                    st = p.lstat()
                except OSError:
                    continue
                files[(rel_dir / name).as_posix()] = (st.st_ino, st.st_size, st.st_mtime_ns)
                if len(files) > MAX_SNAPSHOT_FILES:
                    return files, dirs
        return files, dirs

    def _link_snapshot(self, files: dict, snapshot: Path) -> dict:
        """Hard-links every file into the snapshot folder (no data is copied)."""
        snapshot.mkdir()
        links = {}
        for i, rel in enumerate(files):
            try:
                os.link(self.root / rel, snapshot / str(i), follow_symlinks=False)
                links[rel] = snapshot / str(i)
            except OSError:
                pass        # e.g. the vault is on another disk: that file just isn't backed up
        return links

    def _restore_to_trash(self, rel: str, link: Path) -> str:
        trash = self.root / TRASH_DIR
        trash.mkdir(exist_ok=True)
        name = Path(rel).name
        dst = trash / name
        if dst.exists():
            stem, suffix = Path(name).stem, Path(name).suffix
            dst = trash / f"{stem} {time.strftime('%Y%m%d-%H%M%S')}{suffix}"
            n = 2
            while dst.exists():
                dst = trash / f"{stem} {time.strftime('%Y%m%d-%H%M%S')}-{n}{suffix}"
                n += 1
        try:
            os.replace(link, dst)
        except OSError:      # snapshot on another disk than the vault
            shutil.move(str(link), str(dst))
        return dst.relative_to(self.root).as_posix()

    def _changes(self, before: dict, before_dirs: set, links: dict | None) -> list[str]:
        after, after_dirs = self._scan()
        by_inode_after = {v[0]: k for k, v in after.items()}
        created, modified, moved, deleted = [], [], [], []
        moved_to = set()
        for rel, (ino, size, mtime) in before.items():
            if rel in after:
                if after[rel][0] != ino or after[rel][1:] != (size, mtime):
                    modified.append(rel)
                continue
            new = by_inode_after.get(ino)
            if new and new not in before:
                moved.append(f"{rel} → {new}")
                moved_to.add(new)
            elif links and rel in links:
                deleted.append(f"{rel} (restorable: {self._restore_to_trash(rel, links[rel])})")
            else:
                deleted.append(f"{rel} (not backed up)")
        created = [rel for rel in after if rel not in before and rel not in moved_to]
        gone_dirs = sorted(d for d in before_dirs - after_dirs if not any(d.startswith(x + "/") for x in before_dirs - after_dirs if x != d))
        new_dirs = sorted(d for d in after_dirs - before_dirs if not any(d.startswith(x + "/") for x in after_dirs - before_dirs if x != d))

        def section(label, items):
            if not items:
                return []
            shown = items[:MAX_CHANGES_SHOWN]
            extra = f" (+{len(items) - len(shown)} more)" if len(items) > len(shown) else ""
            return [f"{label}: " + ", ".join(shown) + extra]

        out = (section("created", created) + section("modified", modified) + section("moved", moved)
               + section("deleted → .trash", deleted) + section("new folders", new_dirs)
               + section("removed folders", gone_dirs))
        return out

    # ---------- the tool ----------

    async def run_command(self, command: str, cwd: str = ".", timeout: int = 30) -> dict:
        """
        Run a bash command in the vault (sandboxed: no network; writes only inside the vault,
        .git is read-only). Existing files it deletes are kept in .trash; the result lists
        every file it created, modified, moved or deleted.
        Use it for pipelines, bulk renames, counting, sorting, scripts (grep, find, sed, awk,
        python3, jq, read-only git). Prefer read_file/edit_file/search_files for single files.

        Args:
            command (str): Shell command.
            cwd (str): Folder to run in, relative to the vault root. Default: the root.
            timeout (int): Seconds before it's stopped, up to 300. Default 30.
        """
        try:
            return await self._run(command, cwd, timeout)
        except (OSError, ValueError) as e:
            return create_report(tool_call="run_command", success=False, error=str(e) or type(e).__name__, output=None)

    async def _run(self, command: str, cwd: str, timeout: int) -> dict:
        if not command or not command.strip():
            raise ValueError("command is empty.")
        if not self.available():
            raise OSError("sandbox-exec is not available on this system, so commands can't run safely.")
        workdir = self.fs._existing(cwd or ".", want="dir")
        limit = max(1, min(int(timeout or 30), MAX_TIMEOUT))

        snapshot = SNAPSHOT_DIR / f"{os.getpid()}-{time.monotonic_ns()}"
        before, before_dirs = self._scan()
        notes = []
        links = None
        if len(before) <= MAX_SNAPSHOT_FILES:
            links = self._link_snapshot(before, snapshot)
        else:
            notes.append(f"(vault has over {MAX_SNAPSHOT_FILES} files: deletions by this command are not backed up)")

        start = time.perf_counter()
        timed_out = False
        try:
            proc = await asyncio.create_subprocess_exec(
                SANDBOX_EXEC, "-p", _profile(self.root, snapshot), SHELL, "-c", command,
                cwd=workdir, env=_env(), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,      # its own process group, so a timeout kills children too
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=limit)
            except asyncio.TimeoutError:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                out, err = await proc.communicate()
            elapsed = time.perf_counter() - start
            changes = self._changes(before, before_dirs, links)
        finally:
            shutil.rmtree(snapshot, ignore_errors=True)

        stdout = _clip(out.decode("utf-8", errors="replace"), MAX_STDOUT_CHARS).rstrip()
        stderr = _clip(err.decode("utf-8", errors="replace"), MAX_STDERR_CHARS).rstrip()
        code = proc.returncode
        rel_cwd = "vault root" if workdir == self.root else workdir.relative_to(self.root).as_posix()
        status = (f"timed out after {limit}s and was stopped; it may have made partial changes" if timed_out
                  else f"exit {code}")
        parts = [f"{status} · {elapsed:.1f}s · cwd: {rel_cwd}"]
        if stdout:
            parts.append(stdout)
        if stderr:
            parts.append("[stderr]\n" + stderr)
        if not stdout and not stderr:
            parts.append("(no output)")
        if "Operation not permitted" in stderr:
            parts.append("(The sandbox blocked an action: only the vault is writable, .git and .trash are "
                         "read-only, there is no network, and files outside the vault can't be read.)")
        parts += [("Vault changes: " + "; ".join(changes)) if changes else "Vault changes: none"] + notes
        text = "\n".join(parts)
        logger.info("run_command %r in %s: %s, %.1fs, %d change line(s)", command[:200], rel_cwd, status, elapsed, len(changes))

        ok = code == 0 and not timed_out
        return create_report(tool_call="run_command", success=ok, error=None if ok else text, output=text if ok else None)
