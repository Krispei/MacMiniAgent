"""Filesystem tools the model calls. Each wraps a FileSystem method in a tool report.

The docstrings become the tool descriptions sent with every request, so they are
kept as short as they can be while still saying when to use which tool: together
the 8 tools cost about what the old 5 did. Rarely needed options (hidden files,
case-sensitive search, result limits) are left out of the signatures on purpose.
"""

from tools.tool_reporter import create_report
from filesystem.filesystem import FileEditError

# Everything FileSystem raises on purpose. OSError covers not found, exists,
# permission and is/not-a-directory; ValueError covers bad arguments and binary files.
_EXPECTED = (OSError, ValueError, FileEditError, UnicodeError)


class FilesystemTools:
    def __init__(self, FileSystem):
        self.FileSystem = FileSystem

    def _run(self, name: str, fn, **kwargs) -> dict:
        try:
            return create_report(tool_call=name, success=True, error=None, output=fn(**kwargs))
        except _EXPECTED as e:
            return create_report(tool_call=name, success=False, error=str(e) or type(e).__name__, output=None)

    def list_files(self, path: str = ".", depth: int = 1, pattern: str = "") -> dict:
        """
        List a vault folder: subfolders with item counts, files with size and date.

        Args:
            path (str): Folder, relative to the vault root. Default: the root.
            depth (int): Folder levels to show. Default 1.
            pattern (str): Glob like "*.md"; finds matching files in all subfolders, newest first.
        """
        return self._run("list_files", self.FileSystem.list_files, path=path, depth=depth, pattern=pattern)

    def read_file(self, path: str, start_line: int = 1, max_lines: int = 400) -> dict:
        """
        Read a text file. Long files are cut off with the start_line to continue from.

        Args:
            path (str): File, relative to the vault root.
            start_line (int): Default 1.
            max_lines (int): Default 400.
        """
        return self._run("read_file", self.FileSystem.read_file, path=path, start_line=start_line, max_lines=max_lines)

    def search_files(self, query: str, path: str = ".", regex: bool = False, file_pattern: str = "") -> dict:
        """
        Find text in files: returns matching lines with line numbers, by file. Case-insensitive.
        Use this instead of reading files one by one.

        Args:
            query (str): Text to find.
            path (str): Folder or file to search. Default: whole vault.
            regex (bool): query is a regular expression.
            file_pattern (str): Only files matching this glob, like "*.md".
        """
        return self._run("search_files", self.FileSystem.search_files, query=query, path=path, regex=regex,
                         file_pattern=file_pattern)

    def write_file(self, path: str, content: str, mode: str = "create") -> dict:
        """
        Write a file; missing folders are created. To change part of a file, use edit_file.

        Args:
            path (str): File, relative to the vault root.
            content (str): Text to write.
            mode (str): "create" (fails if it exists), "overwrite", or "append" (adds to the end).
        """
        return self._run("write_file", self.FileSystem.write_file, path=path, content=content, mode=mode)

    def edit_file(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> dict:
        """
        Replace old_text with new_text in a file. old_text must match exactly once.
        Returns the edited lines, so there's no need to re-read the file.

        Args:
            path (str): File, relative to the vault root.
            old_text (str): Exact current text, with enough context to be unique.
            new_text (str): Replacement; empty deletes old_text.
            replace_all (bool): Replace every occurrence.
        """
        return self._run("edit_file", self.FileSystem.edit_file, path=path, old_text=old_text,
                         new_text=new_text, replace_all=replace_all)

    def create_directory(self, path: str) -> dict:
        """
        Create an empty folder, with any missing parents. write_file creates folders itself.

        Args:
            path (str): Folder, relative to the vault root.
        """
        return self._run("create_directory", self.FileSystem.create_directory, path=path)

    def move_path(self, source: str, destination: str) -> dict:
        """
        Move or rename a file or folder. Never overwrites; an existing folder as destination
        receives the source.

        Args:
            source (str): Path to move.
            destination (str): New path, or a folder to move it into.
        """
        return self._run("move_path", self.FileSystem.move_path, source=source, destination=destination)

    def delete_path(self, path: str) -> dict:
        """
        Delete a file or folder by moving it to the vault's .trash, where it can be restored.

        Args:
            path (str): Path to delete.
        """
        return self._run("delete_path", self.FileSystem.delete_path, path=path)
