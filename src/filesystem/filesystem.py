"""Vault file system: every path is relative to the vault root and can never leave it.

Results are compact plain text, not dicts, because they go straight into the model's
context: a listing or search result as text costs a fraction of the tokens its JSON
form would. Errors are raised as exceptions whose message says what to do next;
FilesystemTools turns them into failed tool reports.
"""

from __future__ import annotations

import difflib
import fnmatch
import os
import re
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

from logger import logger


class FileEditError(Exception):
    pass


# Hidden from listings and searches unless show_hidden is set.
HIDDEN_NAMES = {".git", ".obsidian", ".trash", ".DS_Store", "__pycache__", "node_modules", ".venv", "venv"}
# Never written to, moved or deleted by the agent.
PROTECTED_DIRS = {".git"}
TRASH_DIR = ".trash"  # Obsidian's own trash folder, so deletions show up (and restore) there

MAX_LIST_ENTRIES = 200
MAX_READ_LINES = 2000
MAX_LINE_CHARS = 2000
MAX_SEARCH_RESULTS = 200
MAX_SEARCH_FILE_BYTES = 2_000_000
MATCH_LINE_CHARS = 200


def _human_size(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def _date(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _atomic_write(path: Path, text: str) -> None:
    """Writes through a temp file in the same folder, so a crash never leaves half a file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _span(lines: list[str], first: int, last: int) -> str:
    """Lines first..last (1-based), as plain text. No line-number prefixes: they cost tokens
    on every line, and small models copy them into edit_file's old_text."""
    return "\n".join(lines[first - 1:last])


class FileSystem:
    def __init__(self, vault_path):
        self.root = Path(vault_path).resolve()

    # ---------- paths ----------

    def _resolve(self, path: str, *, write: bool = False) -> Path:
        """Vault-relative path -> absolute path. Rejects anything that resolves outside the
        vault (.., absolute paths, symlinks) and, for writes, the root and anything in .git."""
        raw = str(path or ".").strip() or "."
        target = (self.root / raw).resolve()
        if not target.is_relative_to(self.root):
            raise PermissionError(f"{raw} is outside the vault. Use a path relative to the vault root.")
        if write:
            if target == self.root:
                raise PermissionError("The vault root itself can't be changed.")
            top = target.relative_to(self.root).parts[0]
            if top in PROTECTED_DIRS:
                raise PermissionError(f"{raw} is inside {top}/, which the agent may not change.")
        return target

    def _rel(self, p: Path) -> str:
        return p.relative_to(self.root).as_posix()

    def _existing(self, path: str, *, want: str | None = None, write: bool = False) -> Path:
        target = self._resolve(path, write=write)
        if not target.exists():
            raise FileNotFoundError(self._not_found(path))
        if want == "file" and target.is_dir():
            raise IsADirectoryError(f"{path} is a folder, not a file. Use list_files to see what's in it.")
        if want == "dir" and not target.is_dir():
            raise NotADirectoryError(f"{path} is a file, not a folder. Use read_file to read it.")
        return target

    def _not_found(self, path: str) -> str:
        """'X not found', plus near-miss names from the same folder: saves a list_files call."""
        raw = str(path).strip()
        msg = f"{raw} not found."
        try:
            parent = (self.root / raw).parent.resolve()
            if not parent.is_relative_to(self.root):
                return msg
            if parent.is_dir():
                names = [c.name for c in parent.iterdir() if c.name not in HIDDEN_NAMES]
                close = difflib.get_close_matches(Path(raw).name, names, n=3, cutoff=0.5)
                if close:
                    base = self._rel(parent)
                    msg += " Did you mean: " + ", ".join(n if base == "." else f"{base}/{n}" for n in close) + "?"
            else:
                p = parent
                while not p.exists():
                    p = p.parent
                msg += f" Folder {self._rel(parent)} doesn't exist either (nearest existing: {self._rel(p)})."
        except OSError:
            pass
        return msg

    def _visible(self, name: str, show_hidden: bool) -> bool:
        return show_hidden or (name not in HIDDEN_NAMES and not name.startswith("."))

    def _inside(self, p: Path) -> bool:
        """False for symlinks that lead out of the vault: they are never listed, searched or read."""
        try:
            return p.resolve().is_relative_to(self.root)
        except OSError:
            return False

    def _walk_files(self, base: Path, show_hidden: bool, name_glob: str = ""):
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if self._visible(d, show_hidden))
            for name in sorted(filenames):
                f = Path(dirpath) / name
                if self._visible(name, show_hidden) and (not name_glob or fnmatch.fnmatch(name.lower(), name_glob.lower())) and self._inside(f):
                    yield f

    # ---------- reading ----------

    def list_files(self, path: str = ".", depth: int = 1, pattern: str = "", show_hidden: bool = False) -> str:
        """Tree listing: folders end in / with their item count, files show size and modified
        time. With `pattern`, a flat recursive list of matching files, newest first."""
        base = self._existing(path, want="dir")
        depth = max(1, min(int(depth or 1), 10))

        if pattern:
            hits = sorted(self._walk_files(base, show_hidden, pattern), key=lambda p: p.stat().st_mtime, reverse=True)
            where = "the vault" if base == self.root else f"{self._rel(base)}/"
            lines = [f"{len(hits)} file(s) matching {pattern!r} in {where} (newest first)"]
            for p in hits[:MAX_LIST_ENTRIES]:
                st = p.stat()
                lines.append(f"{self._rel(p)}  {_human_size(st.st_size)} {_date(st.st_mtime)}")
            if len(hits) > MAX_LIST_ENTRIES:
                lines.append(f"… {len(hits) - MAX_LIST_ENTRIES} more. Narrow the pattern or path.")
            return "\n".join(lines)

        lines: list[str] = []
        state = {"count": 0, "hidden": False}

        def walk(d: Path, level: int):
            try:
                children = list(d.iterdir())
            except PermissionError:
                lines.append("  " * level + "(not readable)")
                return
            shown = [c for c in children if self._visible(c.name, show_hidden) and self._inside(c)]
            state["hidden"] |= len(shown) < len(children)
            shown.sort(key=lambda c: (not c.is_dir(), c.name.lower()))  # folders first
            for c in shown:
                if state["count"] >= MAX_LIST_ENTRIES:
                    return
                state["count"] += 1
                pad = "  " * level
                if c.is_dir():
                    try:
                        n = sum(1 for x in c.iterdir() if self._visible(x.name, show_hidden))
                    except PermissionError:
                        n = "?"
                    lines.append(f"{pad}{c.name}/ ({n})")
                    if level + 1 < depth:
                        walk(c, level + 1)
                else:
                    st = c.stat()
                    lines.append(f"{pad}{c.name}  {_human_size(st.st_size)} {_date(st.st_mtime)}")

        walk(base, 0)
        if not lines:
            lines.append("(empty)")
        if state["count"] >= MAX_LIST_ENTRIES:
            lines.append(f"… stopped at {MAX_LIST_ENTRIES} entries. List a subfolder or lower the depth.")
        if state["hidden"] and not show_hidden:
            lines.append("(dotfiles, .obsidian and .trash hidden)")
        header = "vault root/" if base == self.root else f"{self._rel(base)}/"
        return header + " (folders: item count; files: size, modified)\n" + "\n".join(lines)

    def read_file(self, path: str, start_line: int = 1, max_lines: int = 400) -> str:
        """Numbered lines from `start_line`, at most `max_lines` of them. The header gives
        the total; when more remains, the footer says which start_line to continue from."""
        target = self._existing(path, want="file")
        data = target.read_bytes()
        if _is_binary(data):
            raise ValueError(f"{path} is a binary file ({_human_size(len(data))}); only text files can be read.")
        lines = data.decode("utf-8", errors="replace").splitlines()
        total = len(lines)
        if total == 0:
            return f"{self._rel(target)} (empty file)"

        start = max(1, int(start_line or 1))
        if start > total:
            raise ValueError(f"start_line {start} is past the end: {path} has {total} lines.")
        end = min(total, start + max(1, min(int(max_lines or 400), MAX_READ_LINES)) - 1)
        lines = [l if len(l) <= MAX_LINE_CHARS else l[:MAX_LINE_CHARS] + f"… [{len(l) - MAX_LINE_CHARS} more chars]" for l in lines]

        header = f"[{self._rel(target)}: {total} lines]" if (start, end) == (1, total) else f"[{self._rel(target)}: lines {start}-{end} of {total}]"
        out = header + "\n" + _span(lines, start, end)
        if end < total:
            out += f"\n[… {total - end} more lines. Continue with start_line={end + 1}.]"
        return out

    def search_files(self, query: str, path: str = ".", regex: bool = False, case_sensitive: bool = False,
                     file_pattern: str = "", max_results: int = 50, show_hidden: bool = False) -> str:
        """grep: matching lines as `line| text`, grouped by file, plus files whose name matches."""
        if not query:
            raise ValueError("query is required.")
        base = self._existing(path)
        try:
            rx = re.compile(query if regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
        except re.error as e:
            raise ValueError(f"Invalid regex {query!r}: {e}. Set regex=false to search for the literal text.")
        limit = max(1, min(int(max_results or 50), MAX_SEARCH_RESULTS))
        files = [base] if base.is_file() else self._walk_files(base, show_hidden, file_pattern)

        name_hits, groups, total, skipped = [], [], 0, 0
        for f in files:
            if rx.search(f.name):
                name_hits.append(self._rel(f))
            try:
                if f.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    skipped += 1
                    continue
                data = f.read_bytes()
            except OSError:
                continue
            if _is_binary(data):
                continue
            matches = [(n, l) for n, l in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1) if rx.search(l)]
            if matches:
                total += len(matches)
                groups.append((self._rel(f), matches))

        if not total and not name_hits:
            msg = f"No matches for {query!r} in {self._rel(base) if base != self.root else 'the vault'}."
            if not regex and len(query) > 4 and " " not in query:
                # Search matches substrings, so a stem catches every form of the word.
                msg += f" Try a shorter stem such as {query[:max(4, len(query) - 3)]!r}, which also matches other word forms."
            return msg

        out, shown = [], 0
        for rel, matches in groups:
            if shown >= limit:
                break
            out.append(rel)
            for n, line in matches:
                if shown >= limit:
                    out.append("  …")
                    break
                line = line.strip()
                if len(line) > MATCH_LINE_CHARS:  # center long lines on the match
                    m = rx.search(line)
                    s = max(0, m.start() - MATCH_LINE_CHARS // 2) if m else 0
                    line = ("…" if s else "") + line[s:s + MATCH_LINE_CHARS] + "…"
                out.append(f"  {n}| {line}")
                shown += 1

        head = f"{total} matching line(s) in {len(groups)} file(s)"
        if shown < total:
            head += f", showing {shown}. Narrow with path or file_pattern, or raise max_results"
        result = [head + "."]
        if name_hits:
            result.append("File names matching: " + ", ".join(name_hits[:20]) + (" …" if len(name_hits) > 20 else ""))
        result += out
        if skipped:
            result.append(f"({skipped} file(s) over {_human_size(MAX_SEARCH_FILE_BYTES)} not searched)")
        return "\n".join(result)

    # ---------- writing ----------

    def _make_parents(self, target: Path) -> list[str]:
        """Creates missing folders above target; returns the ones it created."""
        missing, p = [], target.parent
        while not p.exists():
            missing.append(p)
            p = p.parent
        if not p.is_dir():
            raise NotADirectoryError(f"{self._rel(p)} is a file, so it can't contain other files.")
        for d in reversed(missing):
            d.mkdir()
        return [self._rel(d) for d in reversed(missing)]

    def write_file(self, path: str, content: str, mode: str = "create") -> str:
        """mode: create (fails if it exists), overwrite, or append (creates it if missing).
        Missing parent folders are created."""
        mode = (mode or "create").lower()
        if mode not in ("create", "overwrite", "append"):
            raise ValueError("mode must be create, overwrite or append.")
        target = self._resolve(path, write=True)
        if target.is_dir():
            raise IsADirectoryError(f"{path} is a folder.")
        if mode == "create" and target.exists():
            raise FileExistsError(f"{path} already exists. Use edit_file to change part of it, or mode 'overwrite' or 'append'.")

        created = self._make_parents(target)
        existed = target.exists()
        if mode == "append" and existed:
            old = target.read_text(encoding="utf-8", errors="replace")
            sep = "\n" if old and not old.endswith("\n") and not content.startswith("\n") else ""  # own line
            new = old + sep + content
            verb = f"Appended {len(content)} chars to"
        else:
            new = content
            verb = "Overwrote" if existed else "Created"
        _atomic_write(target, new)
        logger.info("write_file %s mode=%s", self._rel(target), mode)

        out = f"{verb} {self._rel(target)} (now {len(new.splitlines())} lines)."
        if created:
            out += " Created folder(s): " + ", ".join(created) + "."
        return out

    def edit_file(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
        """Replaces old_text with new_text; old_text must match exactly once unless replace_all.
        A match that differs only in trailing spaces or line endings is accepted. When nothing
        matches, the error shows the closest lines so the model can retry without re-reading.
        On success, returns the edited lines with 2 lines of context."""
        if old_text == "":
            raise FileEditError("old_text is empty. To add text at the end, use write_file with mode 'append'.")
        if old_text == new_text:
            raise FileEditError("old_text and new_text are identical; nothing to change.")
        target = self._existing(path, want="file", write=True)
        content = target.read_text(encoding="utf-8", errors="replace")

        count = content.count(old_text)
        if count == 0:
            span = self._loose_match(content, old_text)
            if span is None:
                raise FileEditError(self._closest_hint(path, content, old_text))
            where, end = span
            updated, count = content[:where] + new_text + content[end:], 1
        elif count > 1 and not replace_all:
            at = [content.count("\n", 0, m.start()) + 1 for m in re.finditer(re.escape(old_text), content)]
            raise FileEditError(
                f"old_text appears {count} times in {path} (lines {', '.join(map(str, at[:10]))}). "
                "Include more surrounding text so it's unique, or set replace_all=true."
            )
        else:
            where = content.find(old_text)
            updated = content.replace(old_text, new_text, -1 if replace_all else 1)

        _atomic_write(target, updated)
        logger.info("edit_file %s: %d replacement(s)", self._rel(target), count)

        lines = updated.splitlines()
        if not lines:
            return f"Edited {self._rel(target)}: the file is now empty."
        first = updated.count("\n", 0, where) + 1
        last = first + new_text.count("\n")
        a, b = max(1, first - 2), min(len(lines), last + 2)
        return f"Edited {self._rel(target)}: {count} replacement(s). Lines {a}-{b} now:\n{_span(lines, a, b)}"

    @staticmethod
    def _loose_match(content: str, old_text: str) -> tuple[int, int] | None:
        """Span of the single block of lines equal to old_text once trailing whitespace and
        \\r\\n are ignored, or None if there isn't exactly one."""
        want = [l.rstrip() for l in old_text.replace("\r\n", "\n").strip("\n").split("\n")]
        lines = content.splitlines(keepends=True)
        stripped = [l.rstrip() for l in lines]
        n = len(want)
        hits = [i for i in range(len(lines) - n + 1) if stripped[i:i + n] == want]
        if len(hits) != 1:
            return None
        i = hits[0]
        start = sum(len(l) for l in lines[:i])
        end = start + sum(len(l) for l in lines[i:i + n])
        last = lines[i + n - 1]
        if not old_text.endswith("\n"):          # leave the block's final line break in place
            end -= len(last) - len(last.rstrip("\r\n"))
        return start, end

    @staticmethod
    def _closest_hint(path: str, content: str, old_text: str) -> str:
        lines = content.splitlines()
        want = "\n".join(old_text.strip("\n").splitlines())
        n = max(1, len(want.splitlines()))
        best, best_i = 0.0, None
        for i in range(max(1, len(lines) - n + 1)):
            sm = difflib.SequenceMatcher(None, "\n".join(lines[i:i + n]), want, autojunk=False)
            if sm.quick_ratio() > best and (r := sm.ratio()) > best:
                best, best_i = r, i
        msg = f"old_text not found in {path}."
        if best_i is not None and best >= 0.5:
            a, b = best_i + 1, min(len(lines), best_i + n)
            msg += f" Closest text (lines {a}-{b}, {best:.0%} similar), copy old_text exactly from it:\n{_span(lines, a, b)}"
        else:
            msg += " Read the file to get its exact current text."
        return msg

    def create_directory(self, path: str = "", parents: bool = True) -> str:
        if not str(path).strip() or Path(path) == Path("."):
            raise ValueError("A folder path is required.")
        target = self._resolve(path, write=True)
        if target.exists():
            raise FileExistsError(f"{path} already exists as a {'folder' if target.is_dir() else 'file'}.")
        if not parents and not target.parent.exists():
            raise FileNotFoundError(f"Parent folder {self._rel(target.parent)} doesn't exist. Pass parents=true.")
        created = self._make_parents(target)
        target.mkdir()
        return "Created folder(s): " + ", ".join(created + [self._rel(target)]) + "."

    def move_path(self, source: str, destination: str) -> str:
        """Moves or renames a file or folder. Never overwrites. If destination is an existing
        folder, the source goes inside it. Missing parent folders are created."""
        src = self._existing(source, write=True)
        dst = self._resolve(destination, write=True)
        if dst.is_dir():
            dst = dst / src.name
        if dst.exists():
            raise FileExistsError(f"{self._rel(dst)} already exists; move_path never overwrites.")
        if src.is_dir() and dst.is_relative_to(src):
            raise ValueError("A folder can't be moved into itself.")
        created = self._make_parents(dst)
        shutil.move(str(src), str(dst))
        out = f"Moved {self._rel(src)} → {self._rel(dst)}."
        if created:
            out += " Created folder(s): " + ", ".join(created) + "."
        return out

    def delete_path(self, path: str) -> str:
        """Moves a file or folder into the vault's .trash folder, so it can be restored."""
        target = self._existing(path, write=True)
        rel = self._rel(target)
        if rel.split("/")[0] == TRASH_DIR:
            raise PermissionError("Items already in .trash can't be deleted by the agent.")
        trash = self.root / TRASH_DIR
        trash.mkdir(exist_ok=True)
        dst = trash / target.name
        if dst.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            dst = trash / (f"{target.stem} {stamp}{target.suffix}" if target.is_file() else f"{target.name} {stamp}")
        shutil.move(str(target), str(dst))
        logger.info("delete_path %s -> %s", rel, self._rel(dst))
        return f"Moved {rel} to the trash ({self._rel(dst)}). Restore it with move_path."
