# DATAU - Batch Statistical Data Utilities

Cross-platform batch runner for statistical and numerical files: Jupyter notebooks, R, Stata, Julia, GAMS, AMPL, and MATLAB/Octave. `autorun()` runs the matching files of a folder one after the other, each with the tool for its extension, and writes the output of each run to a dated log next to the file. It works the same way on Windows, macOS, and Linux.

## Installation

```bash
pip install pydatau
```

The package installs only [papermill](https://papermill.readthedocs.io), which runs the notebooks (they also need a Jupyter kernel, such as `ipykernel` for Python notebooks). R, Stata, Julia, GAMS, AMPL, MATLAB, and Octave are not installed: `autorun()` uses the ones it finds on the computer (see [How Tools Are Found](#how-tools-are-found)).

## Quick Start

Python:

```python
from datau import autorun

results = autorun("my_project/data", pattern="master", log_limit=1)
for r in results:
    print(r.file, "ok" if r.ok else f"failed ({r.returncode})", r.log)
```

Command line (`autorun`, `datau`, and `python -m datau` are the same command):

```bash
autorun "my_project/data" -p master -l 1
```

```text
ok           master.do  [log: master.do.20261204_190512.log]
failed (1)   master_figures.R  [log: master_figures.R.20261204_190514.log]
```

## Supported Files

| Extension | Tool             | Command run (in the file's folder)                                     |
|-----------|------------------|------------------------------------------------------------------------|
| `.ipynb`  | Jupyter notebook | papermill: `python -c <papermill> PATH TEMP --log-output --no-progress-bar [-f PARAMETERS.yaml]` |
| `.R`      | R                | `Rscript FILE`                                                         |
| `.do`     | Stata            | `stata-mp -b do "PATH"` (Windows: `StataMP-64.exe /e do "PATH"`)       |
| `.jl`     | Julia            | `julia FILE`                                                           |
| `.gms`    | GAMS             | `gams FILE`                                                            |
| `.run`    | AMPL             | `ampl FILE`                                                            |
| `.m`      | MATLAB or Octave | `matlab -batch "cd('FOLDER'); run('FILE')"`, else `octave-cli --quiet --eval "cd('FOLDER'); source('FILE')"` |

- Each file runs as a separate process, without a shell, with the file's folder as the working directory and an empty standard input (a file that waits for input does not hang). The working directory of the calling program is not changed.
- File names may contain spaces, quotes, dots, and other characters: each is passed as one argument, not through a shell (Stata for Windows, which reads its raw command line, gets the path in double quotes). A name that starts with `-` or `+` is passed to Rscript, Julia, GAMS, and AMPL as `./name`, so that it is not read as an option or (by the juliaup launcher of Julia) as a version channel; papermill and Stata get the full path. Some tools cannot run some names; see [Limitations](#limitations).
- Notebooks are executed in place: papermill writes the run to a new temporary notebook in the user's temporary folder (`datau_NAME_XXXXXXXX.ipynb`, readable only by the user), and when it is complete, datau writes it into the notebook itself. The notebook stays the same file (or the same target of a symbolic link), so its permissions, owner, group, access control lists, and hard links stay. If papermill writes nothing or an incomplete notebook, the notebook is left as it was and the temporary notebook is deleted. If the notebook is read-only (on Linux and macOS, also when it has no write permission for anyone, which `root` could otherwise write), was changed, moved, or deleted during the run (for example, saved in Jupyter), or cannot be written, the notebook is left as it was, and the run stays in the temporary notebook, which the result names. Before writing, datau saves a copy of the notebook in the temporary folder (`datau_NAME_before_XXXXXXXX.ipynb`, readable only by the user; if no copy can be saved, the notebook is not changed) and names the copy and the run in the log, written to the disk (if the log cannot be written, the notebook is not changed); it then checks again that the notebook was not changed meanwhile. datau then writes the run without a buffer and to the disk (`fsync`), so that an error such as a full disk or a quota on a network drive is noticed. If writing fails or is stopped (Ctrl+C), the content before the run is written back; if that fails too, the notebook may be left damaged (cut off, or part run and part old content). An error when the notebook is closed after the run was written is reported, but the notebook is not written back, as it may hold the run. Finally, datau reads the notebook back: if it does not hold exactly the run (or, after writing back, its old content), for example because an editor saved it at that moment, the result is an error that names the copy and the run. The copy is deleted only when the notebook holds the run or its content before the run again and is still the file that the path names; otherwise (also when the notebook was moved, replaced, or deleted while the run was written into it) the result, or after Ctrl+C the log, names the copy and the run. Every run writes to a new temporary notebook, so one left by an earlier run is never used.
- papermill is started with explicit arguments (`python -c <papermill>`, the papermill command line itself), because when it is started as a program, its command-line library expands `$NAME`, `%NAME%`, `~`, and `[...]` in every argument on Windows. Braces in notebook paths are doubled, because papermill fills in `{name}` from the parameters.
- Stata gets the full path of the do-file, and MATLAB and Octave change to the file's folder first, so a `profile.do`, `startup.m`, or `.octaverc` that changes the working directory does not break the run.
- `.m` files run with MATLAB if it is found, otherwise with Octave. To use Octave although MATLAB is installed, disable MATLAB: `tools={"matlab": None}` or `-t matlab=`.

## How Files Are Selected

- Only the files of the folder itself are run (subfolders are not searched).
- Extensions are matched in any case (`.R`, `.r`, `.DO`, `.M`, …). Hidden files, whose names start with a dot (including the `._*` files that macOS writes on some drives), are skipped.
- `pattern` is a regular expression matched, case-insensitively, at the start of the file name (Python's `re.match`): `pattern="master"` runs `master.do` and `Master_2.R` but not `run_master.do`. Use `".*master"` to match anywhere in the name. Names and the pattern are compared in Unicode normalization form C, so `výsledky` also matches a name that macOS stored with a decomposed `ý`.
- The files run in name order, case-insensitively (`a.do`, `B.R`, `c.jl`).
- A file that fails does not stop the batch: the next file runs, and the failure is reported in the result and in the exit status of the command line.

## How Tools Are Found

For each tool, the first of these that gives a command is used:

1. `tools={...}` in Python or `-t NAME=PATH` on the command line: a path, or in Python also a command list such as `["julia", "--threads=4"]`. `None` (Python) or an empty `PATH` (command line) disables the tool.
2. The environment variable `DATAU_<TOOL>` (`DATAU_RSCRIPT`, `DATAU_STATA`, `DATAU_JULIA`, `DATAU_GAMS`, `DATAU_AMPL`, `DATAU_MATLAB`, `DATAU_OCTAVE`, `DATAU_PAPERMILL`): the path of the program; double quotes around it are removed. An empty value disables the tool (in `cmd`, `set NAME=` removes the variable instead; use `tools` or `-t` there).
3. The `PATH`: `Rscript`; `stata-mp`, `stata-se`, `stata-be`, `stata`, `StataMP-64`, `StataSE-64`, `StataBE-64`, `Stata-64`; `julia`; `gams`; `ampl`; `matlab`; `octave-cli`, `octave`.
4. The standard install folders of the tool, in the order below (and in each folder pattern, the newest version first):

   | Tool   | Windows | macOS | Linux |
   |--------|---------|-------|-------|
   | R      | `Program Files\R\R-*\bin`, `%LOCALAPPDATA%\Programs\R\R-*\bin` | `/Library/Frameworks/R.framework/Resources/bin`, `/opt/homebrew/bin`, `/usr/local/bin` | `/usr/bin`, `/usr/local/bin`, `/opt/R/*/bin` |
   | Stata  | `Program Files\Stata*` (MP, SE, BE, IC, then Stata) | `/Applications/Stata*/Stata*.app/Contents/MacOS` | `/usr/local/stata*`, `/opt/stata*` |
   | Julia  | `%LOCALAPPDATA%\Programs\Julia*\bin` | `~/.juliaup/bin`, `/Applications/Julia-*.app` | `~/.juliaup/bin`, `/opt/julia*/bin` |
   | GAMS   | `C:\GAMS\*`, `Program Files\GAMS\*` | `/Library/Frameworks/GAMS.framework/Versions/*/Resources`, `/Applications/GAMS*/sysdir` | `/opt/gams/*`, `/opt/gams*`, `/usr/local/gams*` |
   | AMPL   | `C:\AMPL` | `/Applications/AMPL`, `/usr/local/bin` | `/opt/ampl*`, `/usr/local/bin` |
   | MATLAB | `Program Files\MATLAB\R*\bin` | `/Applications/MATLAB_R*.app/bin` | `/usr/local/MATLAB/R*/bin`, `/opt/MATLAB/R*/bin` |
   | Octave | `Program Files\GNU Octave\Octave*\mingw64\bin` (or `ucrt64`) | `/opt/homebrew/bin`, `/usr/local/bin`, `/Applications/Octave-*.app` | `/usr/bin`, `/usr/local/bin` |

   `Program Files` stands for `%ProgramFiles%`, `%ProgramW6432%`, and `%ProgramFiles(x86)%`.
5. For Stata, the `stata_path` of the [stata_kernel](https://kylebarron.dev/stata_kernel/) configuration, if `stata_kernel` is installed.

A path given in `tools`, `-t`, or `DATAU_<TOOL>` may start with `~`; a relative path with a folder (`bin/julia`) is taken from the current directory of the calling program, not from the folder of the files; a bare name (`julia`) is looked up in the `PATH` at the call. A bare name that is not there is an error for the files of that tool (they are not run, and `.m` files are not run with Octave instead of the MATLAB that was asked for); `--list-tools` shows it. On Windows, a name is looked up as a `.exe`, `.com`, `.bat`, or `.cmd` program (`PATHEXT` may also list scripts such as `.py`, which cannot be started), in the current directory of the calling program first (unless `NoDefaultCurrentDirectoryInExePath` is set), then in the `PATH`. Every program found is run by its absolute path, so a relative `PATH` entry (`bin`) also means a folder of the current directory of the calling program. Notebooks use papermill in the Python that runs datau. On macOS, a path to the Stata application (such as `StataMP.app/Contents/MacOS/StataMP`), found or given (also as the first element of a command list), is replaced by the console program next to it (`stata-mp`), which runs in batch mode without opening a window.

To see which command each tool uses:

```bash
autorun --list-tools
```

```text
papermill  /usr/bin/python3 -c <papermill>
rscript    /usr/bin/Rscript
stata      /usr/local/stata18/stata-mp
julia      /home/me/.juliaup/bin/julia
gams       -
ampl       -
matlab     -
octave     /usr/bin/octave-cli
```

A file whose tool is not found is not run: its log says so, and its result has `tool=None`.

## Logs

The output of each run, the standard output and the standard error, goes to `FILE.DATE.log` next to the file, for example `master.do.20261204_190512.log` (`DATE` follows `date_fmt`). A log is never overwritten: a second run in the same second writes `FILE.DATE.2.log`, a third `FILE.DATE.3.log`, and so on. For Stata, the log is Stata's own batch log, followed by any console output.

`log_limit=N` keeps the `N` newest logs of each file and deletes the older ones; `0` deletes them all, including the new one. The newest are the log of the run that just ended, then the others by modification time, and logs with the same time (two runs in one second on a drive that stores whole seconds, such as HFS+, FAT, or exFAT) by run number (which only grows for one date, also after older logs were deleted; names are compared in Unicode normalization form C). Only names that `date_fmt` can give count as logs, so other files in the folder are never deleted: a name counts if it ends in `.log` (in lower case) and some time, written with `date_fmt`, gives exactly its date part, followed by nothing or by a run number that datau writes (`.2` to `.999`); the date part is compared in Unicode normalization form C, as HFS+ stores names decomposed, and a log whose file name is spelled in the other form (such as `řeč.R` with a decomposed `ř`) counts only where that spelling names the same file (macOS), not another file (Linux, Windows). So `20261340_000000`, a second 60, day 366 of a common year, a Monday that is also a Sunday, or two different years in `%Y_%Y` do not count (when the fields that `date_fmt` writes without leading zeros can be split in more than one way, as `124` into 1/24 or 12/4, every way is tried, and a name that would take more than 100,000 steps to check, counting the ways tried and the days looked at, is kept; a format without a year is checked against the last 28 years). For this, `date_fmt` may only contain numeric fields (`%Y %y %m %d %H %I %M %S %f %j %U %W %V %G %u %w %s %e %k %l %F %T %R` and `%%`) and literal text; a month or day name, for example, raises `ValueError`. The fields other than `%f %F %T %R %%` may have the flag that drops leading zeros and spaces, `-` (Linux, macOS) or `#` (Windows), and the fields and flags must be ones that the platform's `strftime` supports. An old log that cannot be deleted is named in the new log. Use the same `date_fmt` in every run if you use `log_limit`.

If a log cannot be created (for example, because its name would be too long), the file is not run, and its result says why.

## How Failures Are Detected

A run fails when the tool exits with a nonzero status or, for Stata, when the log ends with an error code such as `r(199);` (Stata's batch mode exits with status 0 after an error; the code becomes the `returncode`). A Stata run that writes no batch log fails with Stata's exit status, or with `returncode` 1 if Stata exited with status 0. `Rscript`, `julia`, `gams`, `matlab -batch`, Octave, and papermill exit with a nonzero status when a file stops with an error. A file that a tool cannot run (see [Limitations](#limitations)) is not started; its result has `returncode=None` and the reason in `error`.

## Notebook Parameters

Keyword arguments of `autorun()` are passed to every notebook as [papermill parameters](https://papermill.readthedocs.io/en/latest/usage-parameterize.html):

```python
autorun("notebooks", pattern="report", year=2026, rate=1e-6, countries=["CZ", "SK"])
```

They must be JSON values: strings, integers, finite floats, `True`, `False`, `None`, and lists and dicts (with string keys) of them (a tuple, for example, raises `TypeError`). They are passed to papermill in a temporary YAML file (so their size is not limited by the command line), and they reach the notebook with the same types and text (`1e-6` stays a float, `"😀"` and `"$HOME"` stay the same strings). Other values raise `TypeError`, and `NaN`, infinities, circular references, and strings with unpaired surrogates raise `ValueError`, before anything runs. The other files do not receive the parameters.

## User Reference

```python
autorun(path_data=None, pattern="", date_fmt="%Y%m%d_%H%M%S",
        log_limit=None, use_powershell=False, *, tools=None, **parameters)
```

Runs the matching files of a folder in batch mode and logs their output.

**Parameters:**

`path_data` : *str or path-like*, default = *the current working directory at the time of the call*  
Folder with the files.

`pattern` : *str*, default = *""* (all files)  
Regular expression matched, case-insensitively, at the start of each file name.

`date_fmt` : *str*, default = *"%Y%m%d_%H%M%S"*  
[strftime](https://docs.python.org/3/library/datetime.html#format-codes) format of the date part of the log names. It may not produce characters that cannot appear in a file name (such as `/`, or `:` and control characters on Windows). With `log_limit`, only numeric fields are allowed (see [Logs](#logs)).

`log_limit` : *int*, optional  
Number of logs kept per file (any integer type, such as a NumPy integer); older ones are deleted. `0` deletes them all. Default: no limit.

`use_powershell` : *bool*, default = *False*  
Ignored, with a `DeprecationWarning`: no shell is used any more.

`tools` : *dict*, optional  
Commands of the tools by name (`"papermill"`, `"rscript"`, `"stata"`, `"julia"`, `"gams"`, `"ampl"`, `"matlab"`, `"octave"`): a path, a command as a list or tuple of strings, or `None` to disable the tool. See [How Tools Are Found](#how-tools-are-found).

`**parameters`  
Notebook parameters (JSON values; see [Notebook Parameters](#notebook-parameters)).

**Returns:** a list of `Result`, one per file in run order, with the fields

- `file`: the path of the file;
- `tool`: the tool used (`None` if none was found);
- `command`: the command run or tried, as a list (`None` if none was);
- `returncode`: the exit status (for Stata, the error code `r(#)`; `None` if the file was not started);
- `log`: the path of the log (`None` if `log_limit` deleted it or it could not be created);
- `error`: why the file was not run, or not run fully (for example, no tool, a name the tool cannot run, no Stata log, a notebook that could not be updated); `None` otherwise;
- `ok`: `True` if `returncode` is `0` and there is no `error`.

**Raises,** before any file runs: `NotADirectoryError` if the folder does not exist; `OSError` if the temporary parameters file cannot be written; `ValueError` for an unknown tool name, a `tools` value with a null character, a `date_fmt` that cannot be part of a file name or (with `log_limit`) has a non-numeric field or gives a name now that `log_limit` cannot recognize or would take too long to check (more than 100,000 steps, or more than 300 fields and texts), or a notebook parameter value that JSON does not allow; `TypeError` for a `tools` value that is not a path, a list or tuple of strings, or `None`, a `log_limit` that is not an integer, or a notebook parameter that is not a JSON value (such as a tuple); `re.error` for an invalid pattern.

`find_tool(tool, tools=None)` returns the command that runs a tool, as a list, or `None` if it is not found.

### Command Line

```text
autorun [PATH] [-p PATTERN] [-d DATE_FMT] [-l LOG_LIMIT]
        [-t NAME=PATH ...] [--list-tools] [-v]
```

`-t` can be repeated, for example `-t stata=/usr/local/stata18/stata-mp -t matlab=`. The command prints one line per file (`ok`, `failed (CODE)`, `no tool`, or `not started`), followed by the reason on the next line when there is one, and exits with status 0 if all files succeeded or none matched, 1 if a file failed, and 2 for invalid arguments.

## Limitations

- A tool that exits with status 0 after an error in a file counts as successful (Stata excepted, see above): check the logs if a result looks wrong.
- Names that some tools cannot run, which datau reports instead of running them: Stata reads `"` as a quote and `` ` `` and `$` as macros, so a do-file whose path contains them is not run; MATLAB runs only script names that start with a letter, contain only letters, digits, and underscores, and are not a keyword such as `for` or `end` (MATLAB before R2025a also stops with an error for a name longer than 63 characters), and it would run `NAME.p` instead of `NAME.m`, so such files are not run with MATLAB (Octave runs any name). GAMS rejects paths with `"`.
- Stata writes its batch log to the working directory under the name of the do-file up to the first dot (`my.data.do` writes `my.log`), replacing a file of that name; datau moves it into the dated log. A log that the do-file writes itself under another name (such as `my.data.log`) is left alone, also when Stata wrote no batch log.
- On macOS and Unix, Stata 16, and Stata 17 and 18 before their updates of May 2023, give the batch log a wrong name when the path of the do-file contains a space; datau then reports "Stata wrote no log". Update Stata.
- On Windows, a tool given as a `.bat` or `.cmd` launcher is started through `cmd.exe`, which may misread file names containing `%`, `^`, or `&`; point the tool at the `.exe` instead. A papermill program given in `tools`, `-t`, or `DATAU_PAPERMILL` expands `$NAME`, `%NAME%`, `~`, and `[...]` in the notebook paths on Windows (the default papermill does not).
- The run of a notebook is first written to the temporary folder of Python's `tempfile` (`TMPDIR`, `TEMP`, or `TMP`, else the system's), which must have room for it. A run that the result names there (for a read-only notebook, for example) may be deleted by the system (macOS: after 3 days; many Linux systems: at a restart), so move it if you need it. The copy of the notebook that datau saves before writing goes there too. These files are created readable only by the user (on Linux and macOS, mode `0600`), but on macOS an inheritable access control list of the folder, and on Windows the folder's DACL, applies to them as well (on Linux, a default ACL is limited by the mode): the default temporary folders of Windows and macOS are private to the user, so point `TMPDIR`, `TEMP`, or `TMP` only to a folder that gives no one else access to new files.
- On a drive whose file numbers (inodes) can change while a file is in use, such as FAT or exFAT on Linux or a network drive mounted without server inode numbers, a notebook may be reported as changed during the run; it is then not written, and the run is kept.
- datau does not lock a notebook. A save in an editor (Jupyter, VS Code) while the run is being written into the notebook is noticed, and the copy and the run are kept, but that save itself may be lost or cut off; do not save a notebook while datau runs it.
- If datau is killed, or the computer stops, while it writes a run into a notebook, the notebook may be left damaged (cut off, or part run and part old content); its content before the run is in the copy that the log names (`datau_NAME_before_XXXXXXXX.ipynb` in the temporary folder, which some Linux systems empty at a restart). With `log_limit`, the next run of that file may delete this log: look for the newest such copy in the temporary folder instead. A run or copy that datau cannot remove is named in the log.
- A notebook counts as changed during the run when its file, size, or modification time changed; a save that keeps the size within the time resolution of the drive (2 seconds on FAT) is not noticed.
- With Python 3.10 on Windows, `strftime` replaces letters of `date_fmt` that the Windows code page lacks (such as `ě`, which becomes `e`); with `log_limit`, such a `date_fmt` then raises `ValueError`. Use a newer Python (3.13 is tested) or ASCII text in `date_fmt`.
- `-batch` needs MATLAB R2019a or newer.
- The files of one call run one after the other, not in parallel.

## Changes in Version 1.2.0

The files are now run as command-line processes instead of through `rpy2`, `oct2py`, the MATLAB Engine, and shell commands; the batch goes on after a failure, and `autorun()` returns the results. See the [CHANGELOG](CHANGELOG.md) for the details and the changes in behavior.

## Running the Tests

```bash
python tests/test_datau.py
```

The tests replace the tools with small Python programs, so they run without R, Stata, or the other tools. Set `DATAU_REAL_TOOLS=1` to also run small files with the real tools found on the computer (MATLAB only with `DATAU_REAL_MATLAB=1`).

## License

MIT License — see the [LICENSE](LICENSE) file.
