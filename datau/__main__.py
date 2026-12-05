import argparse
import os
import re
import sys
from   datau       import autorun, __version__
from   datau.datau import PAPERMILL, TOOL_NAMES, _Missing, _lookup


def main(argv=None):
    """Command line: run the files of a folder; exit 1 if any failed."""
    prog   = os.path.splitext(os.path.basename(sys.argv[0]))[0]
    parser = argparse.ArgumentParser(
        prog=prog if prog in ("autorun", "datau") else "autorun",
        description="Run statistical and numerical files in batch mode."
    )
    parser.add_argument(
        "-v", "--version", action="version",
        version=f"%(prog)s {__version__}",
        help="Show version and exit."
    )
    parser.add_argument(
        "path", nargs="?", default=None,
        help="Folder with the files (default: current directory)."
    )
    parser.add_argument(
        "-p", "--pattern", default="",
        help="Regex matched at the start of file names (case-insensitive)."
    )
    parser.add_argument(
        "-d", "--date-fmt", default="%Y%m%d_%H%M%S",
        help="Date format of the log names (default: %%Y%%m%%d_%%H%%M%%S)."
    )
    parser.add_argument(
        "-l", "--log-limit", type=int, default=None,
        help="Number of logs kept per file; older ones are deleted."
    )
    parser.add_argument(
        "-t", "--tool", action="append", default=[], metavar="NAME=PATH",
        help="Command of a tool, e.g. stata=/usr/local/bin/stata-mp or "
             "matlab= to disable MATLAB (repeatable). Tools: " +
             ", ".join(TOOL_NAMES) + "."
    )
    parser.add_argument(
        "--list-tools", action="store_true",
        help="Show which command runs each tool and exit."
    )
    parser.add_argument(
        "--powershell", action="store_true",
        help="Ignored (no shell is used); kept for compatibility."
    )

    for stream in (sys.stdout, sys.stderr):        # any file name prints
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args  = parser.parse_args(argv)
    tools = {}
    for item in args.tool:
        name, sep, path = item.partition("=")
        if not sep or name not in TOOL_NAMES:
            parser.error(f"--tool {item!r}: expected NAME=PATH with NAME "
                         f"one of {', '.join(TOOL_NAMES)}")
        tools[name] = path or None

    if args.list_tools:
        for name in TOOL_NAMES:
            try:
                command = _lookup(name, tools)
            except _Missing as e:              # asked for, not in PATH
                print(f"{name:10} - ({e})")
                continue
            if command and command[1:] == ["-c", PAPERMILL]:
                command = [command[0], "-c", "<papermill>"]
            print(f"{name:10} {' '.join(command) if command else '-'}")
        return 0

    try:
        results = autorun(
            path_data=args.path,
            pattern=args.pattern,
            date_fmt=args.date_fmt,
            log_limit=args.log_limit,
            tools=tools
        )
    except (OSError, ValueError, re.error) as e:
        parser.error(str(e))

    if not results:
        print("No matching files.")
    for r in results:
        name = os.path.basename(r.file)
        if r.log:
            log = os.path.basename(r.log)
        elif (r.error or "").startswith(("could not create the log",
                                         "could not create a log")):
            log = "none"
        else:
            log = "removed"
        if r.ok:
            state = "ok"
        elif r.tool is None:
            state = "no tool"
        elif r.returncode is None:
            state = "not started"
        else:
            state = f"failed ({r.returncode})"
        print(f"{state:12} {name}  [log: {log}]")
        if r.error:
            print(f"{'':12} {r.error}")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
