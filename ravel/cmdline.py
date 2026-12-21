"""Command lines and folder paths, the way this operating system writes them.

Everything that splits typed text into arguments, or writes arguments back as
text, goes through here, so ``split(join(args)) == args`` on every system and a
rerun gets the command the first run had.

Linux and macOS follow the shell's rules (shlex). On Windows a backslash
separates folders, so it's always an ordinary character there: it never
escapes anything, inside quotes or out. Both ' and " can quote; to put one kind
of quote inside an argument, wrap the argument in the other kind.
"""
import os
import re
import shlex
from typing import Iterable, List

IS_WINDOWS = os.name == "nt"

EXAMPLE_PROJECT = r"C:\data\project" if IS_WINDOWS else "/data/project"
EXAMPLE_RESULTS = r"C:\data\results" if IS_WINDOWS else "/data/results"
EXAMPLE_DATA = r"C:\data" if IS_WINDOWS else "/data"


def split(text: str) -> List[str]:
    """Split text into arguments. Raises ValueError if a quote isn't closed."""
    return _split_windows(text) if IS_WINDOWS else shlex.split(text)


def quote(arg: str) -> str:
    """One argument, quoted if it needs to be."""
    return _quote_windows(arg) if IS_WINDOWS else shlex.quote(arg)


def join(args: Iterable[str]) -> str:
    """Arguments as one line that split() turns back into the same arguments."""
    return " ".join(quote(arg) for arg in args)


def _split_windows(text: str) -> List[str]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    return list(lexer)


def _quote_windows(arg: str) -> str:
    if arg and not re.search(r"[\s'\"]", arg):
        return arg
    if '"' not in arg:
        return f'"{arg}"'
    # shlex.quote uses only quotes, never backslashes, so it's safe here too.
    return shlex.quote(arg)


def is_full_path(path: str) -> bool:
    r"""True if the path means the same folder whatever the current folder is.

    On Windows that takes a drive (``C:\data``) or a network share
    (``\\server\share``). ``\data`` depends on the current drive, and Python
    versions disagree on whether os.path.isabs() accepts it.
    """
    if not IS_WINDOWS:
        return os.path.isabs(path)
    drive, rest = os.path.splitdrive(path)
    return drive.startswith(("\\\\", "//")) or bool(drive and rest.startswith(("\\", "/")))
