"""
Cross-platform batch runner for statistical and numerical files.

autorun() runs the matching files of one folder in name order, each with
the tool for its extension, as a separate process without a shell, so it
works the same way on Windows, macOS and Linux. The console output of each
run goes to a dated log next to the file (for Stata, Stata's own log), and
the batch goes on after a failed file. See README.md.
"""

import json
import math
import operator
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import warnings
from   dataclasses import dataclass
from   datetime    import date, datetime, timedelta
from   glob        import escape, glob
from   importlib   import util

# file extension (lower case) -> tools tried in this order
EXTENSIONS = {
    ".ipynb": ("papermill",),
    ".r":     ("rscript",),
    ".do":    ("stata",),
    ".jl":    ("julia",),
    ".gms":   ("gams",),
    ".run":   ("ampl",),
    ".m":     ("matlab", "octave"),
}

# executable names looked up in PATH, in order of preference
PATH_NAMES = {
    "rscript": ("Rscript",),
    "stata":   ("stata-mp", "stata-se", "stata-be", "stata",
                "StataMP-64", "StataSE-64", "StataBE-64", "Stata-64"),
    "julia":   ("julia",),
    "gams":    ("gams",),
    "ampl":    ("ampl",),
    "matlab":  ("matlab",),
    "octave":  ("octave-cli", "octave"),
}

TOOL_NAMES = ("papermill",) + tuple(PATH_NAMES)

# papermill's command line with explicit arguments: started as a program,
# its command-line library (Click) expands $VAR, %VAR%, ~ and [...] in
# every argument on Windows; the folder of the files is not imported from
PAPERMILL = ("import sys; sys.path[:1] == [''] and sys.path.pop(0); "
             "from papermill.cli import papermill; "
             "papermill.main(args=sys.argv[1:], prog_name='papermill')")

# characters that cannot appear in a file name (the date part of a log)
if os.name == "nt":
    _BAD_NAME = '<>:"/\\|?*' + "".join(map(chr, range(32)))
else:
    _BAD_NAME = "/\0"

# Stata reads " as a quote and ` and $ as macros, also inside quotes
_STATA_BAD = '"`$'

# MATLAB keywords (iskeyword), which cannot be script names
_MATLAB_KEYWORDS = {
    "break", "case", "catch", "classdef", "continue", "else", "elseif",
    "end", "for", "function", "global", "if", "otherwise", "parfor",
    "persistent", "return", "spmd", "switch", "try", "while",
}

# what strftime writes for the numeric fields of date_fmt (for log_limit,
# to split a log name into fields; _owned checks the values): field ->
# (padded, without padding: the flag - or #), in ASCII digits
_FIELDS = {
    "Y": ("[1-9][0-9]{3}",) * 2,
    "G": ("[1-9][0-9]{3}",) * 2,
    "y": ("[0-9]{2}", "[0-9]{1,2}"),         # macOS: %-y keeps the zero
    "m": ("0[1-9]|1[0-2]", "[1-9]|1[0-2]"),
    "d": ("0[1-9]|[12][0-9]|3[01]", "[1-9]|[12][0-9]|3[01]"),
    "e": (" [1-9]|[12][0-9]|3[01]", "[1-9]|[12][0-9]|3[01]"),
    "H": ("[01][0-9]|2[0-3]", "1?[0-9]|2[0-3]"),
    "k": (" [0-9]|1[0-9]|2[0-3]", "1?[0-9]|2[0-3]"),
    "I": ("0[1-9]|1[0-2]", "[1-9]|1[0-2]"),
    "l": (" [1-9]|1[0-2]", "[1-9]|1[0-2]"),
    "M": ("[0-5][0-9]", "[1-5]?[0-9]"),
    "S": ("[0-5][0-9]|6[01]", "[1-5]?[0-9]|6[01]"),
    "j": ("00[1-9]|0[1-9][0-9]|[12][0-9]{2}|3[0-5][0-9]|36[0-6]",
          "[1-9][0-9]?|[12][0-9]{2}|3[0-5][0-9]|36[0-6]"),
    "U": ("[0-4][0-9]|5[0-3]", "[1-4]?[0-9]|5[0-3]"),
    "W": ("[0-4][0-9]|5[0-3]", "[1-4]?[0-9]|5[0-3]"),
    "V": ("0[1-9]|[1-4][0-9]|5[0-3]", "[1-9]|[1-4][0-9]|5[0-3]"),
    "u": ("[1-7]",) * 2,
    "w": ("[0-6]",) * 2,
    "s": ("0|[1-9][0-9]*",) * 2,
    "f": ("[0-9]{6}", None),
}
_COMPOSITE = {"F": "%Y-%m-%d", "T": "%H:%M:%S", "R": "%H:%M"}
_SAME = {"e": "d", "k": "H", "l": "I"}         # one field, other padding
_DATED = set("YGymdjUWVuw")                    # fields that need a date


@dataclass
class Result:
    """
    The run of one file: `file` (its path), `tool` (None if no tool was
    found), `command` (the command run or tried; None if none was),
    `returncode` (None if the file was not started; for Stata, the code
    r(#) of the error that stopped the do-file), `log` (its path; None if
    log_limit removed it or it could not be created) and `error` (why
    the file was not run, or not run fully; else None).
    """
    file:       str
    tool:       str | None
    command:    list | None
    returncode: int | None
    log:        str | None
    error:      str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.error is None


def _natural(s):
    """Sort key: numbers by value (R-4.10.0 after R-4.9.3)."""
    return [int(t) if t.isdigit() else t.casefold()
            for t in re.split(r"(\d+)", s)]


def _install_patterns(tool):
    """Glob patterns of the standard install locations, in order."""
    home = escape(os.path.expanduser("~"))
    if os.name == "nt":
        roots = [os.environ.get(v) for v in
                 ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")]
        roots = [escape(r) for r in dict.fromkeys(roots) if r]
        roots = roots or [r"C:\Program Files"]
        local = escape(os.environ.get("LOCALAPPDATA") or
                       os.path.join(os.path.expanduser("~"), "AppData",
                                    "Local"))
        p     = os.path.join
        return {
            "rscript": [p(r, "R", "R-*", "bin", "Rscript.exe")
                        for r in roots] +
                       [p(local, "Programs", "R", "R-*", "bin",
                          "Rscript.exe")],
            "stata":   [p(r, "Stata*", e + "-64.exe")
                        for e in ("StataMP", "StataSE", "StataBE",
                                  "StataIC", "Stata")
                        for r in roots],
            "julia":   [p(local, "Programs", "Julia*", "bin",
                          "julia.exe")],
            "gams":    [r"C:\GAMS\*\gams.exe"] +
                       [p(r, "GAMS", "*", "gams.exe") for r in roots],
            "ampl":    [r"C:\AMPL\ampl.exe"],
            "matlab":  [p(r, "MATLAB", "R*", "bin", "matlab.exe")
                        for r in roots],
            "octave":  [p(r, "GNU Octave", "Octave*", s, "bin",
                          "octave-cli.exe")
                        for r in roots for s in ("mingw64", "ucrt64")],
        }.get(tool, [])
    if sys.platform == "darwin":
        return {
            "rscript": ["/Library/Frameworks/R.framework/Resources/bin/"
                        "Rscript", "/opt/homebrew/bin/Rscript",
                        "/usr/local/bin/Rscript"],
            "stata":   ["/Applications/Stata*/Stata*.app/Contents/MacOS/"
                        + c for c in ("stata-mp", "stata-se", "stata-be",
                                      "stata")],
            "julia":   [os.path.join(home, ".juliaup", "bin", "julia"),
                        "/Applications/Julia-*.app/Contents/Resources/"
                        "julia/bin/julia"],
            "gams":    ["/Library/Frameworks/GAMS.framework/Versions/*/"
                        "Resources/gams", "/Applications/GAMS*/sysdir/gams"],
            "ampl":    ["/Applications/AMPL/ampl", "/usr/local/bin/ampl"],
            "matlab":  ["/Applications/MATLAB_R*.app/bin/matlab"],
            "octave":  ["/opt/homebrew/bin/octave-cli",
                        "/usr/local/bin/octave-cli",
                        "/Applications/Octave-*.app/Contents/Resources/"
                        "usr/bin/octave-cli"],
        }.get(tool, [])
    return {
        "rscript": ["/usr/bin/Rscript", "/usr/local/bin/Rscript",
                    "/opt/R/*/bin/Rscript"],
        "stata":   [r + "/stata*/" + c for c in ("stata-mp", "stata-se",
                                                 "stata-be", "stata")
                    for r in ("/usr/local", "/opt")],
        "julia":   [os.path.join(home, ".juliaup", "bin", "julia"),
                    "/opt/julia*/bin/julia"],
        "gams":    ["/opt/gams/*/gams", "/opt/gams*/gams",
                    "/usr/local/gams*/gams"],
        "ampl":    ["/opt/ampl*/ampl", "/usr/local/bin/ampl"],
        "matlab":  ["/usr/local/MATLAB/R*/bin/matlab",
                    "/opt/MATLAB/R*/bin/matlab"],
        "octave":  ["/usr/bin/octave-cli", "/usr/local/bin/octave-cli"],
    }.get(tool, [])


def _console(tool, path):
    """For Stata on macOS, the console binary next to a GUI binary."""
    if tool == "stata" and sys.platform == "darwin":
        folder, base = os.path.split(path)
        if base.startswith("Stata"):                   # e.g. StataMP
            for name in ("stata-mp", "stata-se", "stata-be", "stata"):
                alt = os.path.join(folder, name)
                if os.path.isfile(alt) and alt != path:
                    return alt
    return path


class _Missing(Exception):
    """A tool given by a bare program name that is not in PATH."""


# what Windows can start (CreateProcess; .bat and .cmd through cmd.exe)
_RUNNABLE = (".exe", ".com", ".bat", ".cmd")


def _which(name, windows=os.name == "nt"):
    """
    The absolute path of the program `name` in PATH, or None. On Windows,
    only .exe, .com, .bat and .cmd programs count (PATHEXT may also list
    scripts such as .py or .js, which cannot be started), searched in the
    current folder first (unless NoDefaultCurrentDirectoryInExePath is
    set), then in PATH, as Windows does.
    """
    if not windows:
        found = shutil.which(name)
        return os.path.abspath(found) if found else None
    exts  = [e for e in os.environ.get("PATHEXT", "").split(";")
             if e.lower() in _RUNNABLE] or [e.upper() for e in _RUNNABLE]
    names = ([name] if os.path.splitext(name)[1].lower() in _RUNNABLE
             else [name + e for e in exts])
    dirs  = [d.strip().strip('"') for d in
             os.environ.get("PATH", "").split(os.pathsep)]
    if "NoDefaultCurrentDirectoryInExePath" not in os.environ:
        dirs.insert(0, os.curdir)
    for folder in filter(None, dirs):
        for n in names:
            path = os.path.join(folder, n)
            if os.path.isfile(path):
                return os.path.abspath(path)
    return None


def _path(value):
    """
    An explicit program path, absolute: ~ expanded, a relative path with
    a folder taken from the current directory, and a bare name looked up
    in PATH now; None if a bare name is not in PATH. (The tools run in
    the folder of the files, where a relative path, PATH entry or bare
    name could mean another program.)
    """
    value = os.fspath(value)
    if not isinstance(value, str):
        raise TypeError(f"a tool path must be a string, not {value!r}")
    seps = os.sep + (os.altsep or "")
    if value.startswith("~") or any(s in value for s in seps):
        return os.path.abspath(os.path.expanduser(value))
    return _which(value)


def _override(tool, value, source=None):
    """
    The command of a tools[...] or DATAU_<TOOL> value (`source` names
    it): a path or a command list; None, "" or [] disable the tool
    (return None). A bare program name that is not in PATH raises
    _Missing, so that the files of the tool are not run with another
    one (.m files with Octave instead of the MATLAB that was asked for).
    """
    source = source or f"tools[{tool!r}]"
    if value is None or (isinstance(value, (str, list, tuple))
                         and not value):
        return None
    if isinstance(value, (str, os.PathLike)):
        value = [value]
    if not (isinstance(value, (list, tuple)) and all(
            isinstance(v, (str, os.PathLike)) for v in value)):
        raise TypeError(f"{source} must be a path, a list of strings or "
                        f"None, not {value!r}")
    command = [os.fspath(v) for v in value]
    if not all(isinstance(v, str) for v in command):
        raise TypeError(f"{source} must be text, not {value!r}")
    if any("\0" in v for v in command):
        raise ValueError(f"{source} has a null character: {value!r}")
    exe = _path(command[0])
    if exe is None:
        raise _Missing(f"{source} is {command[0]!r}, which is not in the "
                       f"PATH")
    command[0] = _console(tool, exe)
    return command


def find_tool(tool, tools=None):
    """
    Return the command (a list) that runs `tool`, or None if not found.

    Looked up in this order: `tools[tool]` (a path, a command as a list
    or tuple, or None/"" to disable the tool), the environment variable
    DATAU_<TOOL> (a path; empty to disable), PATH, the standard install
    folders and, for Stata, the stata_kernel configuration (if
    installed). A path with a folder is taken from the current directory
    and a bare name from PATH (the result is absolute; a bare name in
    `tools` or DATAU_<TOOL> that is not in PATH is not found, and the
    lookup stops there); on macOS, a Stata application binary becomes
    the console binary next to it. Notebooks use papermill in the Python
    that runs datau (started so that nothing in its arguments is expanded
    on Windows).
    """
    try:
        return _lookup(tool, tools)
    except _Missing:
        return None


def _lookup(tool, tools=None):
    """find_tool(), but a bare name that is not in PATH raises _Missing."""
    if tool not in TOOL_NAMES:
        raise ValueError(f"unknown tool {tool!r}; one of {TOOL_NAMES}")
    tools = tools or {}
    if tool in tools:
        return _override(tool, tools[tool])
    env = os.environ.get("DATAU_" + tool.upper())
    if env is not None:
        env = env.strip()
        if len(env) > 1 and env[0] == env[-1] == '"':   # "C:\...\x.exe"
            env = env[1:-1]
        return _override(tool, env, "DATAU_" + tool.upper())
    if tool == "papermill":
        return ([sys.executable, "-c", PAPERMILL]
                if util.find_spec("papermill") else None)
    for name in PATH_NAMES[tool]:
        path = _which(name)                    # absolute
        if path:
            return [_console(tool, path)]
    for pattern in _install_patterns(tool):
        hits = sorted(glob(pattern), key=_natural, reverse=True)
        hits = [h for h in hits if os.path.isfile(h)]
        if hits:
            return [_console(tool, hits[0])]
    if tool == "stata":
        try:                                           # optional
            from stata_kernel.config import config
            path = config.get("stata_path")
            if path and os.path.isfile(path):
                return [_console(tool, path)]
        except Exception:
            pass
    return None


def _yaml(value, _open=None):
    """
    Notebook parameters as YAML for papermill's -f option. Only JSON
    values are accepted (str, int, finite float, bool, None, lists, and
    dicts with str keys); they are written so that papermill's YAML 1.1
    loader reads back the same types and text (a float always has a
    dot, text is ASCII with escapes, keys are explicit "? key" keys of
    any length). Raises TypeError or ValueError.
    """
    _open = set() if _open is None else _open
    if value is None:
        return "null"
    if value is True or value is False:
        return "true" if value else "false"
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"notebook parameter {value!r}: only finite "
                             f"numbers are JSON values")
        text = repr(float(value))
        mantissa, e, exponent = text.partition("e")
        if e and "." not in mantissa:                  # 1e-06 -> 1.0e-06
            text = mantissa + ".0e" + exponent
        return text
    if isinstance(value, str):
        value.encode("utf-8")                # lone surrogates: ValueError
        out = []
        for c in value:
            o = ord(c)
            if c in '"\\':
                out.append("\\" + c)
            elif 0x20 <= o < 0x7F:
                out.append(c)
            elif o < 0x10000:
                out.append(f"\\u{o:04x}")
            else:
                out.append(f"\\U{o:08x}")
        return '"' + "".join(out) + '"'
    if isinstance(value, (list, dict)):
        if id(value) in _open:
            raise ValueError("notebook parameters contain a circular "
                             "reference")
        _open.add(id(value))
        if isinstance(value, dict):
            for key in value:
                if not isinstance(key, str):
                    raise TypeError(f"notebook parameter key {key!r}: "
                                    f"keys must be strings")
            text = "{" + ", ".join(f"? {_yaml(k)} : {_yaml(v, _open)}"
                                   for k, v in value.items()) + "}"
        else:
            text = "[" + ", ".join(_yaml(v, _open) for v in value) + "]"
        _open.discard(id(value))
        return text
    raise TypeError(f"notebook parameter of type {type(value).__name__} "
                    f"is not a JSON value")


def _fields(date_fmt):
    """
    The parts of date_fmt for log_limit: (field, regex) for a numeric
    field, (None, text) for literal text; %F, %T and %R are expanded.
    Only numeric fields are allowed: names (%b, %A, ...) could match any
    text. Raises ValueError.
    """
    def text(t):
        if parts and parts[-1][0] is None:
            parts[-1] = (None, parts[-1][1] + t)
        else:
            parts.append((None, t))

    parts, fmt, i = [], unicodedata.normalize("NFC", date_fmt), 0
    while i < len(fmt):
        if fmt[i] != "%":
            text(fmt[i])
            i += 1
            continue
        flag  = fmt[i + 1] if fmt[i + 1:i + 2] in ("-", "#") else ""
        field = fmt[i + 1 + len(flag):i + 2 + len(flag)]
        end   = i + 2 + len(flag)
        if field in _COMPOSITE and not flag:          # %F = %Y-%m-%d
            fmt = fmt[:i] + _COMPOSITE[field] + fmt[end:]
            continue
        if field == "%" and not flag:
            text("%")
            i = end
            continue
        if not (field in _FIELDS and _FIELDS[field][bool(flag)]):
            raise ValueError(
                f"log_limit needs a date_fmt made of numeric fields "
                f"(such as %Y %m %d %H %M %S); {date_fmt!r} has "
                f"{fmt[i:end]!r}")
        parts.append((field, re.compile(_FIELDS[field][bool(flag)])))
        i = end
    return parts


class _Ambiguous(Exception):
    """A date part that takes too long to check (see _Steps)."""


class _Steps:
    """The work allowed to check one log name: steps beyond raise."""

    def __init__(self, budget=100000):
        self.left = budget

    def take(self, n=1):
        self.left -= n
        if self.left < 0:
            raise _Ambiguous


def _parses(parts, text, budget=100000):
    """
    Every split of `text` into the parts of date_fmt in which a field
    that appears twice (also as %e and %d, %k and %H, %l and %I) has one
    value, as dicts field -> value: unpadded fields next to each other
    can be split in more than one way (124 is 1/24 or 12/4). Inconsistent
    and too short or too long splits are dropped as they appear, and
    every state is tried once, so the work grows with the length of
    `text`; each state takes a step of `budget` (a number or _Steps), and
    one too many raises _Ambiguous. Every split found once more takes a
    step too, and equal splits are returned once.
    """
    steps     = budget if isinstance(budget, _Steps) else _Steps(budget)
    n         = len(parts)
    if n > 300:                                # one call level per part
        raise _Ambiguous
    low, high = [0] * (n + 1), [0] * (n + 1)   # length of parts[k:]
    for k in range(n - 1, -1, -1):
        field, pattern = parts[k]
        lo, hi = (len(pattern),) * 2 if field is None else (1, 20)
        low[k], high[k] = low[k + 1] + lo, high[k + 1] + hi
    memo = {}

    def walk(k, pos, values):                  # values: sorted pairs
        key = (k, pos, values)
        if key in memo:
            return memo[key]
        steps.take()
        found = frozenset()
        if low[k] <= len(text) - pos <= high[k]:
            if k == n:
                found = frozenset([values])
            elif parts[k][0] is None:
                if text.startswith(parts[k][1], pos):
                    found = walk(k + 1, pos + len(parts[k][1]), values)
            else:
                field = _SAME.get(parts[k][0], parts[k][0])
                have  = dict(values)
                for end in range(pos + 1, min(len(text), pos + 20) + 1):
                    if not parts[k][1].fullmatch(text, pos, end):
                        continue
                    value = int(text[pos:end])
                    if have.get(field, value) != value:
                        continue               # a field with two values
                    more = walk(k + 1, end, values if field in have else
                                tuple(sorted(values + ((field, value),))))
                    steps.take(len(more))
                    found = found | more
        memo[key] = found
        return found

    return [dict(values) for values in sorted(walk(0, 0, ()))]


def _day_fits(day, v):
    """
    Whether `day` has the values in `v` of the fields that a day decides:
    %m %d %j %u %w %U %W %V %G (as C's strftime counts them).
    """
    if v.get("m", day.month) != day.month or v.get("d", day.day) != day.day:
        return False
    wday = day.isoweekday()                    # Monday 1 ... Sunday 7
    yday = day.toordinal() - date(day.year, 1, 1).toordinal() + 1
    for field, value in (("u", wday), ("w", wday % 7), ("j", yday),
                         ("U", (yday + 6 - wday % 7) // 7),
                         ("W", (yday + 7 - wday) // 7)):
        if v.get(field, value) != value:
            return False
    if "V" in v or "G" in v:
        year, week = day.isocalendar()[:2]
        if v.get("V", week) != week or v.get("G", year) != year:
            return False
    return True


def _times(v, now, steps=None):
    """
    The times that may have given the field values `v` of one split of a
    log name: the date from %Y %m %d (%j), or the days of the years that
    the fields allow (28 years back if none: every calendar) that fit the
    other fields, the time from %H (or %I, morning or afternoon), %M, %S
    and %f, or %s. Every day looked at takes a step of `steps` (_Steps).
    """
    steps = steps or _Steps(float("inf"))
    steps.take()                               # also for %s
    if "s" in v:
        try:
            yield datetime.fromtimestamp(v["s"]).replace(
                microsecond=v.get("f", 0))
        except (OverflowError, OSError, ValueError):
            pass
        return
    if "u" in v and "w" in v and v["u"] % 7 != v["w"]:
        return                                 # two days of the week
    hours = ([v["H"]] if "H" in v else
             [v["I"] % 12, v["I"] % 12 + 12] if "I" in v else [0])
    if "Y" in v:
        years = [v["Y"]]
    elif "y" in v:
        years = [2000 + v["y"], 1900 + v["y"]]
    elif "G" in v:                             # the ISO year: +/- 1
        years = [v["G"] - 1, v["G"], v["G"] + 1]
    elif _DATED & set(v):
        years = range(now.year, now.year - 28, -1)
    else:
        years = [now.year]
    for year in years:
        try:
            if "m" in v and "d" in v:
                days = [date(year, v["m"], v["d"])]
            elif "j" in v:
                days = [date(year, 1, 1) + timedelta(v["j"] - 1)]
            elif _DATED & set(v):
                first = date(year, 1, 1)
                days  = (first + timedelta(n) for n in
                         range((date(year, 12, 31) - first).days + 1))
            else:
                days  = [now.date()]
        except (OverflowError, ValueError):
            continue
        for day in days:
            steps.take()
            if not _day_fits(day, v):
                continue
            for hour in hours:
                try:
                    yield datetime(day.year, day.month, day.day, hour,
                                   v.get("M", 0), v.get("S", 0),
                                   v.get("f", 0))
                except ValueError:             # such as second 60
                    pass


def _owned(parts, date_fmt, stamp, now, budget=100000):
    """
    Whether date_fmt gives `stamp` at some time, so that a log with that
    date is one of this program's: some split of `stamp` into the fields
    of date_fmt gives a time that strftime writes exactly as `stamp`.
    A stamp that takes more than `budget` steps (splits tried and days
    looked at) is not recognized, so its log is kept.
    """
    nfc   = lambda t: unicodedata.normalize("NFC", t)  # HFS+ keeps NFD
    stamp = nfc(stamp)
    steps = _Steps(budget)
    try:
        for values in _parses(parts, stamp, steps):
            for time in _times(values, now, steps):
                try:
                    if nfc(time.strftime(date_fmt)) == stamp:
                        return True
                except ValueError:             # not supported here
                    return False
    except _Ambiguous:                         # too long to check: keep it
        return False
    return False


def _command(tool, exe, folder, name, params, temp=None):
    """
    The arguments that run the file `name` of `folder` (also the working
    directory). Stata gets the full path and MATLAB/Octave change to the
    folder first, in case a profile.do, startup.m or .octaverc changes it.
    Notebooks are written to `temp`, then into the notebook; their
    parameters are in the YAML file `params`.
    """
    q    = lambda s: s.replace("'", "''")              # MATLAB string
    path = os.path.join(folder, name)
    if tool == "stata":
        flag = "/e" if os.name == "nt" else "-b"
        return exe + [flag, "do", f'"{path}"']
    if tool == "matlab":
        return exe + ["-batch", f"cd('{q(folder)}'); run('{q(name)}')"]
    if tool == "octave":
        cli = os.path.basename(exe[-1]).lower().startswith("octave-cli")
        return (exe + ([] if cli else ["--no-gui"]) +
                ["--quiet", "--eval",
                 f"cd('{q(folder)}'); source('{q(name)}')"])
    if tool == "papermill":
        b = lambda s: s.replace("{", "{{").replace("}", "}}")  # str.format
        return (exe + [b(path), b(temp), "--log-output",
                       "--no-progress-bar"] + (["-f", params] if params
                                               else []))
    if name.startswith(("-", "+")):        # not an option or +channel
        name = os.path.join(os.curdir, name)
    return exe + [name]


def _args(tool, command, windows=os.name == "nt"):
    """
    What subprocess gets. Stata for Windows reads its raw command line,
    so the quoted path is appended as it is (subprocess would escape the
    quotes); a Windows path cannot contain '"' or end the quotes early.
    """
    if tool == "stata" and windows:
        return subprocess.list2cmdline(command[:-1]) + " " + command[-1]
    return command


def _refuse(tool, folder, name):
    """Why the tool cannot run the file, or None."""
    path = os.path.join(folder, name)
    if tool == "stata" and any(c in path for c in _STATA_BAD):
        return (f"Stata cannot run {path}: Stata reads \", ` and $ as "
                f"quotes or macros; rename the file or folder")
    if tool == "matlab":
        stem = os.path.splitext(name)[0]
        if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", stem)
                or stem in _MATLAB_KEYWORDS):
            return (f"MATLAB cannot run {name}: a script name must start "
                    f"with a letter, have only letters, digits and "
                    f"underscores, and not be a keyword; rename it, or run "
                    f"it with Octave (tools={{'matlab': None}})")
        if os.path.exists(os.path.join(folder, stem + ".p")):
            return f"MATLAB would run {stem}.p instead of {name}"
    return None


def _new_log(folder, name, stamp):
    """
    Create a new log (never one of an earlier run): (path, error). Its
    run number is one more than the highest one of this stamp, so that a
    later run has a higher number, also after older logs were deleted.
    """
    base = os.path.join(folder, f"{name}.{stamp}")
    nfc  = lambda t: unicodedata.normalize("NFC", t)  # HFS+ keeps NFD
    head = re.escape(nfc(f"{name}.{stamp}"))
    try:
        names = [nfc(n) for n in os.listdir(folder)]
    except OSError:
        names = []
    used = [1 if m.group(1) is None else int(m.group(1)) for m in
            (re.fullmatch(head + r"(?:\.([2-9]|[1-9][0-9]{1,2}))?\.log", n)
             for n in names) if m]
    for i in range(max(used, default=0) + 1, 1000):
        log = base + (f".{i}" if i > 1 else "") + ".log"
        try:
            with open(log, "xb"):
                return log, None
        except FileExistsError:
            continue
        except OSError as e:
            return None, f"could not create the log {log}: {e}"
    return None, f"could not create a log: {base}.999.log is used"


def _append(log, text):
    """Add a line to a log, if it can be written."""
    try:
        with open(log, "ab") as f:
            f.write(f"datau: {text}\n".encode("utf-8", "replace"))
    except OSError:
        pass


def _signature(path):
    """What changes when a file is written; None if it does not exist."""
    try:
        s = os.stat(path)
    except OSError:
        return None
    return s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _stata_logs(folder, name):
    """
    Where Stata writes its batch log: the file name up to the first dot
    (my.data.do writes my.log; a log the do-file writes, such as
    my.data.log, is not Stata's and is left alone).
    """
    return [os.path.join(folder, name.split(".")[0] + ".log")]


def _stata_log(name, log, before, code):
    """
    Put Stata's batch log (if this run created or changed it) into
    `log`, followed by any console output, and return (code, error): the
    code r(#) of the error that stopped the do-file (Stata's batch mode
    exits with 0 after an error), or Stata's exit status (1 if it is 0)
    if no log was written or it could not be read.
    """
    own = [p for p, sig in before.items() if _signature(p) not in (None, sig)]
    if not own:
        return code or 1, f"Stata wrote no log for {name}"
    try:
        with open(own[0], "rb") as f:
            stata = f.read()
        with open(log, "rb") as f:
            console = f.read()
        with open(log, "wb") as f:
            f.write(stata + (b"\n" + console if console.strip() else b""))
    except OSError as e:
        return code or 1, f"could not copy Stata's log {own[0]}: {e}"
    try:
        os.remove(own[0])
    except OSError as e:
        _append(log, f"could not remove Stata's log {own[0]}: {e}")
    tail  = stata[-4096:].decode("utf-8", "replace").splitlines()
    lines = [s.strip() for s in tail if s.strip()]
    error = re.fullmatch(r"r\((\d+)\);", lines[-1]) if lines else None
    if code == 0 and error:
        return int(error.group(1)), None
    return code, None


def _discard(path, log=None):
    """
    Remove a file of this run, if there is one; if that fails, say so in
    `log`, if given, and return the error (else None).
    """
    if path:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            if log:
                _append(log, f"could not remove {path}: {e}")
            return e
    return None


def _close(fd):
    """Close `fd`: the error, or None."""
    try:
        os.close(fd)
    except OSError as e:
        return e
    return None


def _temp_notebook(name, log=None):
    """
    A new, empty file in the temporary folder of the user, readable only
    by its owner, which papermill fills with the run of this call only.
    """
    stem     = os.path.splitext(name)[0][:50]
    fd, temp = tempfile.mkstemp(prefix=f"datau_{stem}_", suffix=".ipynb")
    try:
        os.close(fd)
    except BaseException:
        _discard(temp, log)
        raise
    return temp


def _read(path):
    """The bytes of a file (a function, so that tests can make it fail)."""
    with open(path, "rb") as f:
        return f.read()


def _read_fd(fd):
    """The bytes of the file open as `fd`, from its start."""
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _write_all(fd, data):
    """
    Write `data` over the file open as `fd`, without a buffer and to the
    disk, so that an error (a full disk, a quota on a network drive)
    shows here and nothing is left to write later.
    """
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]
    os.ftruncate(fd, len(data))
    os.fsync(fd)


def _version(path, strict=False):
    """
    What changes when a notebook is saved; None if it is not there (or,
    unless `strict`, cannot be checked: with `strict`, that raises).
    """
    try:
        s = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        if strict:
            raise
        return None
    return s.st_ino, s.st_size, s.st_mtime_ns


def _same(fd, version):
    """
    Whether the file open as `fd` still has the size and modification
    time of `version` and, on POSIX, is the same file (on Windows, where
    a file open here cannot be replaced, _version of the path tells).
    """
    s = os.fstat(fd)
    return ((s.st_size, s.st_mtime_ns) == version[1:] and
            (os.name == "nt" or s.st_ino == version[0]))


def _save(data, name, log=None):
    """
    Save `data`, the notebook before the run, to a new file in the
    temporary folder of the user (readable only by its owner; never in
    the folder of the notebook, which others may read or sync): its path.
    A copy that is not complete is removed, also on Ctrl+C (which an
    error from closing it does not replace).
    """
    stem     = os.path.splitext(name)[0][:50]
    fd, copy = tempfile.mkstemp(prefix=f"datau_{stem}_before_",
                                suffix=".ipynb")
    try:
        try:
            _write_all(fd, data)
        except BaseException:
            _close(fd)
            raise
        error = _close(fd)
        if error:
            raise error
    except BaseException:
        _discard(copy, log)
        raise
    return copy


def _record(log, text):
    """Add a line to a log, to the disk; OSError if that fails."""
    with open(log, "ab") as f:
        f.write(f"datau: {text}\n".encode("utf-8", "replace"))
        f.flush()
        os.fsync(f.fileno())


def _notebook(temp, path, name, version, log):
    """
    Write the run that papermill wrote to `temp` into the notebook `path`
    (`version` before the run) if it is complete, and return an error
    message or None. The notebook stays the same file, so its
    permissions, owner, group, access control lists and hard links stay.
    A copy of it is saved first, in the temporary folder, and named in
    the log; if writing fails, its content before the run is written
    back (not after an error from closing the file, when it may hold the
    run). The copy is kept until the run or the content before it is in
    the file that `path` still names; a kept copy is named by the result
    or, after Ctrl+C, in the log. A read-only notebook, or one changed,
    moved or deleted during the run or while the copy was saved, is not
    changed; the run is kept in `temp` whenever the notebook does not
    hold it.
    """
    try:
        data = _read(temp)
    except OSError as e:
        return (f"could not read the run in {temp} ({e}); {name} was not "
                f"changed")
    try:
        complete = isinstance(json.loads(data.decode("utf-8")).get("cells"),
                              list)
    except (ValueError, AttributeError):       # also UnicodeDecodeError
        complete = False
    if not complete:
        _discard(temp, log)
        return (f"papermill wrote {'an incomplete' if data else 'no'} "
                f"notebook; {name} was not changed")
    kept    = f"{name} was not changed; the run is in {temp}"
    changed = f"{name} was changed, moved or deleted during the run: {kept}"
    try:
        if _version(path, strict=True) != version:
            return changed
    except OSError as e:
        return f"could not check {name} ({e}), so {kept}"
    fd, copy, keep, named = None, None, False, False   # keep: copy needed
    try:
        try:
            mode = os.stat(path).st_mode
            if not os.access(path, os.W_OK) or (os.name != "nt" and
                                                not mode & 0o222):  # root
                return f"{name} is read-only and was not changed; the " \
                       f"run is in {temp}"
            fd   = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
            same = _same(fd, version)
            old  = _read_fd(fd) if same else None
        except OSError as e:
            return f"could not update {name} ({e}); the run is in {temp}"
        if not same:
            return changed
        try:
            copy = _save(old, name, log)
        except OSError as e:
            return f"could not save a copy of {name} ({e}), so {kept}"
        both = f"the notebook before the run is in {copy}, the run in {temp}"
        try:                                   # also if datau is killed
            _record(log, f"writing the run into {name} (until that is "
                         f"done, {both})")
        except OSError as e:
            return f"could not write to the log {log} ({e}), so {kept}"
        try:                                   # saved meanwhile?
            same = (_version(path, strict=True) == version and
                    _same(fd, version))
        except OSError as e:
            return f"could not check {name} again ({e}), so {kept}"
        if not same:
            return changed

        def differs(expected):                 # does path hold expected?
            try:
                now = _version(path, strict=True)
                if (now or (None,))[0] != version[0]:
                    return "it was moved, replaced or deleted meanwhile"
                if _read(path) != expected:    # saved in place meanwhile
                    return "it was changed meanwhile"
            except OSError as e:
                return f"it could not be checked again ({e})"
            return None

        keep = True                            # until written or restored
        try:
            _write_all(fd, data)
        except BaseException as e:             # also Ctrl+C
            stop = None if isinstance(e, Exception) else e
            e    = str(e) or type(e).__name__  # KeyboardInterrupt: ""
            try:
                _write_all(fd, old)
                restored = True
            except BaseException as again:     # also Ctrl+C
                restored = False
                if stop is None and not isinstance(again, Exception):
                    stop = again
            closing, fd = fd, None
            if _close(closing):
                restored = False
            why = restored and differs(old)    # restored, and still so?
            if why:
                error = f"could not update {name} ({e}), and {why}: {both}"
            elif restored:
                keep  = False
                error = (f"could not update {name} ({e}); it was restored, "
                         f"and the run is in {temp}")
            else:
                error = f"could not update {name} ({e}) or restore it: {both}"
            if stop is not None:               # Ctrl+C: stop the batch
                _append(log, error)
                named = True
                raise stop
            return error
        closing, fd = fd, None
        e = _close(closing)
        if e:
            return f"could not update {name} ({e}): {both}"
        why = differs(data)
        if why:
            return f"the run was written into {name}, but {why}: {both}"
        keep = False
        _discard(temp, log)
        return None
    except BaseException:                      # Ctrl+C: name what is kept
        if copy and keep and not named:
            _append(log, f"stopped while {name} was written: the notebook "
                         f"before the run is in {copy}")
        raise
    finally:
        if fd is not None:
            _close(fd)
        if copy and not keep:
            _discard(copy, log)


def _run(tool, exe, folder, name, log, params):
    """Run one file with its output in `log`: (command, code, error)."""
    temp, version = None, None
    path = os.path.join(folder, name)
    if tool == "papermill":                    # the run of this call only
        try:
            version = _version(path, strict=True)
        except OSError as e:
            error = f"could not check {name} ({e}), so it was not run"
            _append(log, error)
            return None, None, error
        try:
            temp = _temp_notebook(name, log)
        except OSError as e:
            error = f"could not create a temporary notebook: {e}"
            _append(log, error)
            return None, None, error
    command = _command(tool, exe, folder, name, params, temp)
    env     = (dict(os.environ, PYTHONIOENCODING="utf-8")
               if tool == "papermill" else None)       # UTF-8 log
    before  = ({p: _signature(p) for p in _stata_logs(folder, name)}
               if tool == "stata" else None)
    try:
        f = open(log, "ab")
    except OSError as e:
        error = f"could not open the log {log}: {e}"
        left  = _discard(temp)
        if left:
            error += f"; could not remove {temp}: {left}"
        return None, None, error
    try:
        with f:
            code = subprocess.run(_args(tool, command), cwd=folder,
                                  stdin=subprocess.DEVNULL, stdout=f,
                                  stderr=subprocess.STDOUT, env=env
                                  ).returncode
    except (OSError, ValueError) as e:
        _discard(temp, log)
        error = f"could not run {command[0]}: {e}"
        _append(log, error)
        return command, None, error
    except BaseException:                      # Ctrl+C: leave no temp
        _discard(temp, log)
        raise
    error = None
    if tool == "stata":
        code, error = _stata_log(name, log, before, code)
    elif tool == "papermill":
        try:
            error = _notebook(temp, path, name, version, log)
        except BaseException:                  # Ctrl+C
            if os.path.exists(temp):
                _append(log, f"stopped; the run is in {temp}")
            raise
    if error:
        _append(log, error)
    return command, code, error


def _trim_logs(folder, name, date_fmt, parts, log_limit, log=None):
    """
    Keep the `log_limit` newest logs of the file `name` and delete the
    older ones. Only names that date_fmt (and a run number .2 to .999 of
    _new_log) can give, ending in .log in lower case, count, so other
    files are never deleted. The newest are the log of this run (`log`),
    then by modification time, then by run number (logs written in the
    same second can have the same time on HFS+, FAT and exFAT). A log
    whose file name is in another Unicode form counts only if that name
    names the same file (macOS), not another file (Linux, Windows).
    """
    now, logs = datetime.now(), []
    prefix    = name + "."
    nfc       = lambda t: unicodedata.normalize("NFC", t)  # HFS+: NFD
    current   = nfc(log) if log else None
    try:                                       # not glob: it ignores case
        names = os.listdir(folder)             # on Windows, and the folder
    except OSError as e:                       # can be spelled differently
        if log:
            _append(log, f"could not list the old logs in {folder}: {e}")
        return
    for base in names:
        if not base.endswith(".log"):
            continue
        if base.startswith(prefix):
            cut = len(prefix)
        elif not nfc(base).startswith(nfc(prefix)):
            continue
        else:                                  # the stem in another form:
            cut = next((k for k in range(1, len(base))   # only if it names
                        if base[k - 1] == "."            # the same file
                        and nfc(base[:k]) == nfc(prefix)), None)
            try:
                if cut is None or not os.path.samefile(
                        os.path.join(folder, base[:cut - 1]),
                        os.path.join(folder, name)):
                    continue
            except OSError:
                continue
        path  = os.path.join(folder, base)
        stamp = base[cut:-len(".log")]
        run   = re.fullmatch(r"(.+)\.([2-9]|[1-9][0-9]{1,2})", stamp)
        if _owned(parts, date_fmt, stamp, now):
            number = 1
        elif run and _owned(parts, date_fmt, run.group(1), now):
            number = int(run.group(2))
        else:
            continue
        try:
            logs.append((nfc(path) == current, os.path.getmtime(path),
                         number, path))
        except OSError:
            pass
    for *_, path in sorted(logs, reverse=True)[log_limit:]:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:                   # log_limit not reached
            if log and nfc(path) != current:
                _append(log, f"could not delete the old log {path}: {e}")


def autorun(
    path_data:      str | None  = None, pattern:   str        = "",
    date_fmt:       str = "%Y%m%d_%H%M%S", log_limit: int | None = None,
    use_powershell: bool        = False, *,
    tools:          dict | None = None, **parameters
) -> list[Result]:
    """
    Run the matching files of a folder in batch mode and log their output.

    Parameters
    ----------
    path_data : str, optional
        Folder with the files (not searched recursively). Default: the
        current working directory at the time of the call.
    pattern : str, optional
        Regular expression matched (case-insensitively) at the start of
        each file name, e.g. 'master' runs master.do but not
        run_master.do. Default: all files.
    date_fmt : str, optional
        strftime format of the date part of the log names,
        <file>.<date>.log. Default '%Y%m%d_%H%M%S'. With log_limit, only
        numeric fields (%Y %m %d %H %M %S %f %j ...) are allowed.
    log_limit : int, optional
        Number of logs kept per file (any integer type): the log of this
        run, then the newest by modification time; 0 deletes them all.
        Only names that date_fmt can give count. Default: no limit.
    use_powershell : bool, optional
        Ignored: no shell is used any more (kept for compatibility).
    tools : dict, optional
        Commands of the tools, by name ('papermill', 'rscript', 'stata',
        'julia', 'gams', 'ampl', 'matlab', 'octave'): a path, a command
        (a list or tuple of strings), or None to disable a tool (e.g.
        {'matlab': None} runs .m files with Octave). See find_tool() for
        the default lookup.
    **parameters
        Parameters injected into notebooks by papermill (JSON values).

    Returns
    -------
    list of Result
        One per matching file, in run order, including files that were
        not run (see Result.error); Result.ok is True if it succeeded.
    """
    folder = os.path.abspath(os.getcwd() if path_data is None
                             else os.fspath(path_data))
    if not os.path.isdir(folder):
        raise NotADirectoryError(f"not a folder: {folder}")
    if use_powershell:
        warnings.warn("use_powershell is ignored: no shell is used",
                      DeprecationWarning, stacklevel=2)
    if log_limit is not None:                  # also a NumPy integer
        try:
            if isinstance(log_limit, bool):
                raise TypeError
            log_limit = operator.index(log_limit)
        except TypeError:
            raise TypeError(f"log_limit must be an integer or None, not "
                            f"{log_limit!r}") from None
    stamp = datetime.now().strftime(date_fmt)
    if not stamp or any(c in _BAD_NAME for c in stamp):
        raise ValueError(f"date_fmt {date_fmt!r} gives {stamp!r}, which "
                         f"cannot be part of a file name")
    parts = None
    if log_limit is not None and log_limit >= 0:
        parts = _fields(date_fmt)
        if not _owned(parts, date_fmt, stamp, datetime.now()):
            raise ValueError(f"date_fmt {date_fmt!r} gives {stamp!r} here, "
                             f"which log_limit cannot recognize (or would "
                             f"take too long to check)")
    yaml  = _yaml(parameters) if parameters else None  # JSON values only
    tools = dict(tools or {})
    for key, value in tools.items():
        if key not in TOOL_NAMES:
            raise ValueError(f"unknown tool {key!r}; one of {TOOL_NAMES}")
        try:
            _override(key, value)                      # TypeError
        except _Missing:                               # reported per file
            pass
    nfc   = lambda s: unicodedata.normalize("NFC", s)  # macOS keeps NFD
    match = re.compile(nfc(pattern), re.I).match
    names = sorted((n for n in os.listdir(folder)
                    if not n.startswith(".")           # hidden, ._x
                    and match(nfc(n))
                    and os.path.splitext(n)[1].lower() in EXTENSIONS
                    and os.path.isfile(os.path.join(folder, n))),
                   key=lambda n: (nfc(n).casefold(), n))
    params = None                          # YAML file (no length limit)
    try:
        if yaml and any(n.lower().endswith(".ipynb") for n in names):
            fd, params = tempfile.mkstemp(prefix="datau_", suffix=".yaml")
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(yaml)
        return _batch(folder, names, tools, date_fmt, parts, log_limit,
                      params)
    finally:
        _discard(params)


def _batch(folder, names, tools, date_fmt, parts, log_limit, params):
    """Run the files `names` of `folder`; see autorun()."""
    found   = {}
    results = []
    for name in names:
        wanted    = EXTENSIONS[os.path.splitext(name)[1].lower()]
        tool, exe = None, None
        missing   = None
        for candidate in wanted:
            if candidate not in found:
                try:
                    found[candidate] = _lookup(candidate, tools)
                except _Missing as e:          # asked for, not found:
                    found[candidate] = e       # no other tool instead
            if isinstance(found[candidate], _Missing):
                missing = found[candidate]
                break
            if found[candidate]:
                tool, exe = candidate, found[candidate]
                break
        stamp      = datetime.now().strftime(date_fmt)
        log, error = _new_log(folder, name, stamp)
        command    = code = None
        if log is None:
            pass
        elif missing is not None:
            error = f"{missing}; {name} was not run"
            _append(log, error)
        elif exe is None:
            error = (f"no {' or '.join(wanted)} found to run {name}; pass "
                     f"tools={{...}} or set DATAU_<TOOL>")
            _append(log, error)
        else:
            error = _refuse(tool, folder, name)
            if error:
                _append(log, error)
            else:
                command, code, error = _run(tool, exe, folder, name, log,
                                            params)
        if parts is not None:
            _trim_logs(folder, name, date_fmt, parts, log_limit, log)
        results.append(Result(os.path.join(folder, name), tool, command,
                              code, log if log and os.path.exists(log)
                              else None, error))
    return results
