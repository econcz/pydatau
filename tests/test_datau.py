"""
Tests of pydatau. The tools are replaced by a fake tool written in Python
(it runs the given file as Python code and imitates Stata's batch log), so
the tests run on Windows, macOS and Linux without R, Stata, Julia, GAMS,
AMPL, MATLAB or Octave. Run: python tests/test_datau.py

Set DATAU_REAL_TOOLS=1 to also run small files with the real tools found
on this machine (R, Julia, Octave, Stata; MATLAB with DATAU_REAL_MATLAB=1).
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from   importlib import util

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(
    __file__))))

import datau                                               # noqa: E402
from   datau            import autorun, find_tool          # noqa: E402
from   datau.__main__   import main                        # noqa: E402

FAKE = r'''
import contextlib, io, json, os, re, sys
args   = sys.argv[1:]
print("ARGS " + json.dumps(args), flush=True)
target = args[-1]
m = re.fullmatch(r"cd\('((?:[^']|'')*)'\); (?:run|source)\('((?:[^']|'')*)'\)",
                 target)
if m:                                       # MATLAB / Octave
    os.chdir(m.group(1).replace("''", "'"))
    target = m.group(2).replace("''", "'")
print("CWD " + os.getcwd(), flush=True)
code = lambda p: compile(open(p, encoding="utf-8").read(), p, "exec")
if len(args) >= 2 and args[-2] == "do":     # Stata: log in the cwd
    target, out, rc = target.strip('"'), io.StringIO(), 0
    with contextlib.redirect_stdout(out):
        try:
            exec(code(target), {"__name__": "__main__"})
        except Exception as e:
            print(e)
            rc = 198
    log = os.path.basename(target).split(".")[0] + ".log"
    with open(log, "w", encoding="utf-8") as f:
        f.write("STATA LOG\n" + out.getvalue() +
                ("r(%d);\n" % rc if rc else "end of do-file\n"))
    if os.environ.get("FAKE_OLD_MTIME"):    # a clock behind, a copy
        os.utime(log, (100, 100))
    sys.exit(0)                             # as Stata: 0 after an error
exec(code(target), {"__name__": "__main__"})
'''

FAKE_NB = r'''
import json, os, sys
src, dst = sys.argv[1].format(), sys.argv[2].format()   # as papermill
print("NBARGS " + json.dumps(sys.argv[1:]), flush=True)
print("DSTMODE %o" % (os.stat(dst).st_mode & 0o777), flush=True)
mode = json.load(open(src, encoding="utf-8"))["metadata"]["mode"]
if mode == "partial":
    open(dst, "w").write('{"cells": [')
    sys.exit(1)
if mode == "none":
    sys.exit(1)
if mode == "edit":                          # the user saves it meanwhile
    nb = json.load(open(src, encoding="utf-8"))
    nb["metadata"]["edited"] = True
    json.dump(nb, open(src, "w"))
nb = json.load(open(src, encoding="utf-8"))
nb["metadata"]["ran"] = True
json.dump(nb, open(dst, "w"))
'''

TOOLS = ("rscript", "stata", "julia", "gams", "ampl", "matlab", "octave")


class Base(unittest.TestCase):

    def setUp(self):
        self.tmp  = os.path.realpath(tempfile.mkdtemp())  # macOS /private
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.temps = os.path.join(self.tmp, "temp")       # tempfile's
        os.makedirs(self.temps)
        self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
        tempfile.tempdir = self.temps
        self.d    = os.path.join(self.tmp, "data dir.v1")
        os.makedirs(self.d)
        fake      = os.path.join(self.tmp, "fake_tool.py")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(FAKE)
        self.fake  = [sys.executable, fake]
        fake_nb   = os.path.join(self.tmp, "fake_papermill.py")
        with open(fake_nb, "w", encoding="utf-8") as f:
            f.write(FAKE_NB)
        self.fake_nb = [sys.executable, fake_nb]
        self.tools = {t: self.fake for t in TOOLS}
        self.tools["papermill"] = None

    def write(self, name, text=""):
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, path):
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()

    def logs(self, name):
        return sorted(f for f in os.listdir(self.d)
                      if f.startswith(name + ".") and f.endswith(".log"))

    def run_all(self, **kw):
        kw.setdefault("tools", self.tools)
        return autorun(self.d, **kw)


class TestAutorun(Base):

    def test_order_output_and_log_names(self):
        self.write("b.jl", "print('OUT_B')")
        self.write("A.R", "print('OUT_A')")
        self.write("c d.gms", "print('OUT_C')")
        self.write("e.run", "print('OUT_E')")
        res = self.run_all()
        self.assertEqual([os.path.basename(r.file) for r in res],
                         ["A.R", "b.jl", "c d.gms", "e.run"])
        self.assertTrue(all(r.ok for r in res))
        for r, out in zip(res, ("OUT_A", "OUT_B", "OUT_C", "OUT_E")):
            self.assertIn(out, self.read(r.log))
            self.assertTrue(os.path.basename(r.log).startswith(
                os.path.basename(r.file) + "."))
        self.assertEqual([r.tool for r in res],
                         ["rscript", "julia", "gams", "ampl"])

    def test_failure_does_not_stop_the_batch(self):
        self.write("a.jl", "import sys; print('BOOM'); sys.exit(3)")
        self.write("b.jl", "print('AFTER')")
        a, b = self.run_all()
        self.assertEqual(a.returncode, 3)
        self.assertFalse(a.ok)
        self.assertIn("BOOM", self.read(a.log))
        self.assertTrue(b.ok)
        self.assertIn("AFTER", self.read(b.log))

    def test_missing_tool_is_reported_and_skipped(self):
        self.write("a.jl", "print('X')")
        self.write("b.R", "print('Y')")
        tools = dict(self.tools, julia=None)
        a, b = self.run_all(tools=tools)
        self.assertIsNone(a.command)
        self.assertIsNone(a.returncode)
        self.assertIn("no julia found", self.read(a.log))
        self.assertTrue(b.ok)

    def test_tool_that_cannot_start(self):
        self.write("a.jl", "print('X')")
        missing = os.path.join(self.tmp, "no", "such", "julia")
        (a,) = self.run_all(tools=dict(self.tools, julia=missing))
        self.assertIsNone(a.returncode)
        self.assertIn("could not run", self.read(a.log))

    def test_working_directory_is_not_changed(self):
        self.write("a.jl", "import os; os.chdir('..'); print('MOVED')")
        self.write("b.jl", "import os; print('CWD2 ' + os.getcwd())")
        here = os.getcwd()
        res  = self.run_all()
        self.assertEqual(os.getcwd(), here)
        self.assertIn("CWD2 " + self.d, self.read(res[1].log))

    def test_default_folder_is_read_at_call_time(self):
        self.write("a.jl", "print('DEFAULT')")
        here = os.getcwd()
        os.chdir(self.d)
        try:
            (a,) = autorun(tools=self.tools)
        finally:
            os.chdir(here)
        self.assertEqual(a.file, os.path.join(self.d, "a.jl"))
        self.assertTrue(a.ok)

    def test_extensions_any_case_hidden_files_skipped(self):
        for n in ("X.JL", "y.Jl", ".h.jl", "._z.jl", "notes.txt"):
            self.write(n, "print('RAN')")
        os.makedirs(os.path.join(self.d, "folder.jl"))
        res = self.run_all()
        self.assertEqual([os.path.basename(r.file) for r in res],
                         ["X.JL", "y.Jl"])

    def test_pattern_matches_at_start_case_insensitive(self):
        for n in ("Master.jl", "run_master.jl", "master2.R"):
            self.write(n, "print('RAN')")
        res = self.run_all(pattern="master")
        self.assertEqual([os.path.basename(r.file) for r in res],
                         ["Master.jl", "master2.R"])

    def test_dotted_names(self):
        self.write("my.data.v2.jl", "print('DOTS')")
        (a,) = self.run_all()
        self.assertTrue(a.ok)
        self.assertIn("DOTS", self.read(a.log))

    def test_log_limit_keeps_newest_by_time(self):
        fmt = "%d-%m-%Y_%H%M%S"                 # not sortable by name
        self.write("a.jl", "print('NEW')")
        old = {"a.jl.31-12-2025_000000.log": 100, "a.jl.01-01-2026_000000"
               ".log": 200, "a.jl.backup.log": 50}
        for n, t in old.items():
            self.write(n, "old")
            os.utime(os.path.join(self.d, n), (t, t))
        (a,) = self.run_all(date_fmt=fmt, log_limit=2)
        left = self.logs("a.jl")
        self.assertEqual(len(left), 3)
        self.assertIn(os.path.basename(a.log), left)
        self.assertIn("a.jl.01-01-2026_000000.log", left)   # newer
        self.assertIn("a.jl.backup.log", left)              # not ours
        self.assertNotIn("a.jl.31-12-2025_000000.log", left)

    def test_log_limit_zero_removes_logs(self):
        self.write("a.jl", "print('X')")
        (a,) = self.run_all(log_limit=0)
        self.assertTrue(a.ok)
        self.assertIsNone(a.log)
        self.assertEqual(self.logs("a.jl"), [])

    def test_log_limit_with_glob_characters(self):
        self.write("a[1].jl", "print('X')")
        self.write("a1.jl", "print('Y')")
        for n in ("a[1].jl.20200101_000000.log",
                  "a1.jl.20200101_000000.log"):
            self.write(n, "old")
            os.utime(os.path.join(self.d, n), (100, 100))
        (a,) = self.run_all(pattern=r"a\[", log_limit=1)
        self.assertEqual(self.logs("a[1].jl"), [os.path.basename(a.log)])
        self.assertEqual(self.logs("a1.jl"),           # not touched
                         ["a1.jl.20200101_000000.log"])

    def test_bad_arguments(self):
        with self.assertRaises(ValueError):
            self.run_all(date_fmt="%Y/%m")
        with self.assertRaises(ValueError):
            self.run_all(tools={"stat": "x"})
        with self.assertRaises(TypeError):
            self.run_all(x=object())            # notebook parameter
        with self.assertRaises(NotADirectoryError):
            autorun(os.path.join(self.d, "missing"))

    def test_use_powershell_is_ignored_with_a_warning(self):
        self.write("a.jl", "print('X')")
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            (a,) = autorun(self.d, use_powershell=True, tools=self.tools)
        self.assertTrue(a.ok)
        self.assertTrue(any(issubclass(x.category, DeprecationWarning)
                            for x in w))

    def test_import_does_not_silence_warnings(self):
        self.assertFalse(any(f[0] == "ignore" and f[2] is UserWarning
                             for f in warnings.filters))


class TestRobustness(Base):

    def test_leading_dash_is_not_an_option(self):
        self.write("-dash.jl", "print('DASH_RAN')")
        (a,) = self.run_all()
        self.assertTrue(a.ok)
        self.assertEqual(a.command[-1], os.path.join(os.curdir, "-dash.jl"))
        self.assertIn("DASH_RAN", self.read(a.log))

    def test_leading_plus_is_not_a_julia_channel(self):
        self.write("+setup.jl", "print('PLUS_RAN')")
        (a,) = self.run_all()
        self.assertEqual(a.command[-1],
                         os.path.join(os.curdir, "+setup.jl"))
        self.assertIn("PLUS_RAN", self.read(a.log))

    def test_decomposed_pattern_matches_composed_names(self):
        self.write("v\u00fdsledky.jl", "print('NFC_RAN')")
        (a,) = self.run_all(pattern="vy\u0301sledky")
        self.assertIn("NFC_RAN", self.read(a.log))

    def test_old_log_that_cannot_be_deleted_is_named(self):
        self.write("a.jl", "print('X')")
        self.write("a.jl.20200101_000000.log", "old")
        real = os.remove

        def remove(path, *args, **kw):
            if path.endswith("20200101_000000.log"):
                raise PermissionError(1, "Operation not permitted")
            real(path, *args, **kw)

        self.addCleanup(setattr, os, "remove", real)
        os.remove = remove
        (a,) = self.run_all(log_limit=1)
        os.remove = real
        self.assertTrue(a.ok, a.error)
        self.assertIn("could not delete the old log", self.read(a.log))
        self.assertIn("a.jl.20200101_000000.log", self.read(a.log))

    def test_log_limit_with_unpadded_fields(self):
        flag = "#" if os.name == "nt" else "-"
        self.write("a.jl", "print('X')")
        self.write("a.jl.5x.log", "old")
        self.run_all(date_fmt="%" + flag + "mx", log_limit=0)
        self.assertEqual(self.logs("a.jl"), [])

    def test_pattern_matches_decomposed_names(self):
        nfd = "vy\u0301sledky.jl"                   # as Finder writes it
        self.write(nfd, "print('NFD_RAN')")
        self.write("vysledky.R", "print('PLAIN')")
        res = self.run_all(pattern="v\u00fdsledky")
        self.assertEqual(len(res), 1)
        self.assertIn("NFD_RAN", self.read(res[0].log))

    def test_runs_in_the_same_second_keep_both_logs(self):
        self.write("a.jl", "print('RUN')")
        (a,) = self.run_all(date_fmt="fixed")
        (b,) = self.run_all(date_fmt="fixed")
        self.assertEqual(os.path.basename(a.log), "a.jl.fixed.log")
        self.assertEqual(os.path.basename(b.log), "a.jl.fixed.2.log")
        self.assertIn("RUN", self.read(a.log))
        (c,) = self.run_all(date_fmt="fixed", log_limit=1)
        self.assertEqual(self.logs("a.jl"), [os.path.basename(c.log)])

    def test_log_that_cannot_be_created_does_not_stop_the_batch(self):
        long = "a" * 180 + ".jl"
        self.write(long, "print('X')")
        self.write("b.jl", "print('B_RAN')")
        fmt  = "%Y" + "x" * 80                  # log name > 255 chars
        a, b = self.run_all(date_fmt=fmt)
        self.assertIsNone(a.log)
        self.assertIsNone(a.returncode)
        self.assertIn("could not create the log", a.error)
        self.assertTrue(b.ok)

    def test_tool_values_are_checked_before_running(self):
        self.write("a.jl", "print('X')")
        self.write("b.R", "print('X')")
        with self.assertRaises(TypeError):
            self.run_all(tools=dict(self.tools, rscript=5))
        with self.assertRaises(ValueError):
            self.run_all(tools=dict(self.tools,
                                    rscript=self.fake + ["a\0b"]))
        self.assertEqual(self.logs("a.jl"), [])

    def test_log_limit_needs_numeric_date_fmt(self):
        self.write("a.jl", "print('X')")
        with self.assertRaises(ValueError):
            self.run_all(date_fmt="%b%d", log_limit=1)
        with self.assertRaises(TypeError):
            self.run_all(log_limit="1")
        (a,) = self.run_all(date_fmt="%b%d")    # fine without log_limit
        self.assertTrue(a.ok)

    def test_log_limit_only_deletes_its_own_logs(self):
        self.write("a.jl", "print('X')")
        kept = ["a.jl.202011_000000.log",          # 6 digits
                "a.jl.20201340_999999.log",        # no such date
                "a.jl.20201204_120060.log",        # second 60
                "a.jl.20200230_000000.log",        # 30 February
                "a.jl.\uff12\uff10\uff12\uff10" "1101_000000.log",  # wide
                "a.jl.20201101_000000.0.log",      # no such run number
                "a.jl.20201101_000000.01.log",
                "a.jl.20201101_000000.1.log",
                "a.jl.20201101_000000.1000.log"]
        old  = ["a.jl.20201101_000000.log", "a.jl.20201101_000000.3.log",
                "a.jl.20200229_235959.999.log"]
        for n in kept + old:
            self.write(n, "old")
            os.utime(os.path.join(self.d, n), (100, 100))
        (a,) = self.run_all(log_limit=1)
        self.assertEqual(self.logs("a.jl"),
                         sorted(kept + [os.path.basename(a.log)]))

    def test_log_limit_with_other_numeric_formats(self):
        self.write("a.jl", "print('X')")
        for fmt, old in (("%F_%H%M%S", "a.jl.2020-11-01_000000.log"),
                         ("%Y_%Y", "a.jl.2020_2020.log"),
                         ("%m%d", "a.jl.0229.log")):
            self.write(old, "old")
            os.utime(os.path.join(self.d, old), (100, 100))
            self.run_all(date_fmt=fmt, log_limit=0)
            self.assertEqual(self.logs("a.jl"), [], fmt)
        for fmt, other in (("%Y_%Y", "a.jl.2024_2025.log"),  # two years
                           ("%Y%y", "a.jl.202425.log"),
                           ("%H_%I", "a.jl.13_02.log"),
                           ("%m%d", "a.jl.0230.log")):
            self.write(other, "other")
            self.run_all(date_fmt=fmt, log_limit=0)
            self.assertEqual(self.logs("a.jl"), [other], fmt)
            os.remove(os.path.join(self.d, other))

    def test_same_time_keeps_the_current_and_the_last_run(self):
        self.write("a.jl", "print('X')")
        for n in ("a.jl.fixed.log", "a.jl.fixed.2.log"):
            self.write(n, "old")
            os.utime(os.path.join(self.d, n), (100, 100))   # a tie
        (a,) = self.run_all(date_fmt="fixed", log_limit=2)
        self.assertEqual(self.logs("a.jl"),
                         ["a.jl.fixed.2.log", "a.jl.fixed.3.log"])
        future = time.time() + 3600            # an older log, newer time
        os.utime(os.path.join(self.d, "a.jl.fixed.2.log"),
                 (future, future))
        (b,) = self.run_all(date_fmt="fixed", log_limit=1)
        self.assertEqual(self.logs("a.jl"), [os.path.basename(b.log)])

    def test_decomposed_log_names_are_trimmed(self):
        from datetime import datetime
        if datetime.now().strftime("\u011b") != "\u011b":
            self.skipTest("strftime changes non-ASCII text (Windows, 3.10)")
        self.write("a.jl", "print('X')")
        self.write("a.jl.2020_be\u030ch.log", "old")       # as HFS+ keeps
        self.run_all(date_fmt="%Y_b\u011bh", log_limit=0)
        self.assertEqual(self.logs("a.jl"), [])

    def test_upper_case_log_extension_is_kept(self):
        self.write("a.jl", "print('X')")
        self.write("a.jl.20200101_000000.LOG", "not ours")
        self.run_all(log_limit=0)
        self.assertIn("a.jl.20200101_000000.LOG", os.listdir(self.d))

    def test_folder_spelled_in_another_case(self):
        folder = os.path.join(self.tmp, "Data [1]")
        os.makedirs(folder)
        other  = os.path.join(self.tmp, "data [1]")
        if not os.path.exists(other):
            self.skipTest("a case-sensitive file system")
        with open(os.path.join(folder, "a.jl"), "w") as f:
            f.write("print('X')")
        with open(os.path.join(folder, "a.jl.20200101_000000.log"), "w") as f:
            f.write("old")
        datau.autorun(other, tools=self.tools, log_limit=0)
        self.assertEqual([n for n in os.listdir(folder)
                          if n.endswith(".log")], [])

    def nfd_is_nfc(self):
        """Whether NFD and NFC spellings name the same file (macOS)."""
        self.write("\u010d.probe", "")
        same = os.path.exists(os.path.join(self.d, "c\u030c.probe"))
        os.remove(os.path.join(self.d, "\u010d.probe"))
        return same

    def test_current_log_is_kept_when_names_are_decomposed(self):
        import unicodedata
        real = os.listdir

        def listdir(path="."):                 # as HFS+ lists names
            return [unicodedata.normalize("NFD", n) for n in real(path)]

        if not self.nfd_is_nfc():
            self.skipTest("NFD and NFC names are different files here")
        self.write("a.jl", "print('X')")
        self.addCleanup(setattr, os, "listdir", real)
        self.addCleanup(setattr, os.path, "getmtime", os.path.getmtime)
        os.listdir       = listdir
        os.path.getmtime = lambda path: 1700000000.0   # whole seconds
        try:
            for run in range(3):
                (a,) = self.run_all(date_fmt="\u010d_%Y%m%d", log_limit=1)
                self.assertTrue(a.ok, a.error)
                self.assertTrue(os.path.exists(a.log), run)
        finally:
            os.listdir = real
        self.assertEqual(len(self.logs("a.jl")), 1)

    def test_run_numbers_grow_after_deletes(self):
        for n in ("a.jl.S.2.log", "a.jl.S.3.log", "a.jl.S.x.log"):
            self.write(n, "old")               # a.jl.S.log was deleted
        log, error = datau.datau._new_log(self.d, "a.jl", "S")
        self.assertIsNone(error)
        self.assertEqual(os.path.basename(log), "a.jl.S.4.log")
        log, error = datau.datau._new_log(self.d, "b.jl", "S")
        self.assertEqual(os.path.basename(log), "b.jl.S.log")
        self.write("c.jl.c\u030c_S.7.log", "old")   # decomposed, as HFS+
        log, error = datau.datau._new_log(self.d, "c.jl", "\u010d_S")
        self.assertEqual(os.path.basename(log), "c.jl.\u010d_S.8.log")

    def test_old_log_with_the_stem_in_another_form(self):
        self.write("\u0159e\u010d.jl", "print('X')")
        old = "r\u030ce\u0063\u030c.jl.20200101_000000.log"    # NFD stem
        self.write(old, "old")
        same = self.nfd_is_nfc()
        (a,) = self.run_all(log_limit=1)
        self.assertTrue(a.ok, a.error)
        # macOS: the same file, so its old log goes; Linux, Windows:
        # another file's log, which stays
        self.assertEqual(os.path.exists(os.path.join(self.d, old)),
                         not same)
        self.assertTrue(os.path.exists(a.log))

    def test_log_limit_may_be_any_integer_type(self):
        class Index:                           # as numpy.int64
            def __index__(self):
                return 0

        self.write("a.jl", "print('X')")
        self.write("a.jl.20200101_000000.log", "old")
        self.run_all(log_limit=Index())
        self.assertEqual(self.logs("a.jl"), [])
        with self.assertRaises(TypeError):
            self.run_all(log_limit=True)
        with self.assertRaises(TypeError):
            self.run_all(log_limit=1.0)

    def test_impossible_and_ambiguous_dates(self):
        from datetime import datetime
        owned = datau.datau._owned
        now   = datetime(2026, 12, 4, 20, 50)
        flag  = "#" if os.name == "nt" else "-"
        cases = [("%Y%m%d_%H%M%S", "20261204_120059", True),
                 ("%Y%m%d_%H%M%S", "20261204_120060", False),
                 ("%Y%j", "2023366", False), ("%Y%j", "2024366", True),
                 ("%y%m%d", "230229", False), ("%y%m%d", "240229", True),
                 ("%Y%m%d_%j", "20260101_002", False),
                 ("%u_%w", "1_0", False), ("%u_%w", "7_0", True),
                 ("%G_%V_%u", "2021_53_1", False),
                 ("%G_%V_%u", "2020_53_1", True),
                 ("%Y_%Y", "2024_2025", False),
                 ("%H_%I", "13_02", False), ("%H_%I", "13_01", True),
                 ("%%%Y%%", "%2026%", True),
                 (f"%{flag}m%{flag}d_%m_%d", "124_12_04", True),
                 (f"%{flag}m%{flag}d_%m_%d", "124_01_24", True),
                 (f"%{flag}m%{flag}d_%m_%d", "124_02_04", False)]
        for fmt, stamp, want in cases:
            parts = datau.datau._fields(fmt)
            self.assertEqual(owned(parts, fmt, stamp, now), want,
                             (fmt, stamp))

    def test_many_ambiguous_fields(self):
        from datetime import datetime
        import time
        owned = datau.datau._owned
        now   = datetime(2026, 12, 4, 20, 50)
        f     = "#" if os.name == "nt" else "-"
        pair  = f"%{f}m%{f}d"
        for fmt, stamp, want in ((pair * 10 + "_%m_%d", "124" * 10 + "_12_04",
                                  True),
                                 (pair * 10 + "_%m_%d", "124" * 10 + "_02_04",
                                  False),
                                 (pair * 60 + "x", "124" * 60 + "x", True),
                                 (pair * 60 + "x", "124" * 60 + "y", False)):
            start = time.perf_counter()
            parts = datau.datau._fields(fmt)
            self.assertEqual(owned(parts, fmt, stamp, now), want, fmt)
            self.assertLess(time.perf_counter() - start, 2)

    def test_equal_splits_are_checked_once(self):
        from datetime import datetime
        import time
        flag  = "#" if os.name == "nt" else "-"
        fmt   = "%s_" + f"%{flag}y" * 20       # 0 and 00 are both zero
        parts = datau.datau._fields(fmt)
        start = time.perf_counter()
        self.assertEqual(len(datau.datau._parses(parts, "0_" + "0" * 30)), 1)
        datau.datau._owned(parts, fmt, "0_" + "0" * 30, datetime(2026, 12, 4))
        self.assertLess(time.perf_counter() - start, 2)

    def test_unpadded_two_digit_year(self):
        from datetime import datetime
        flag = "#" if os.name == "nt" else "-"
        fmt  = f"%{flag}y_%m"                  # macOS writes 05, glibc 5
        for year in (2005, 1905, 2026):
            stamp = datetime(year, 3, 1).strftime(fmt)
            self.assertTrue(datau.datau._owned(
                datau.datau._fields(fmt), fmt, stamp,
                datetime(2026, 12, 4)), stamp)

    def test_very_long_date_fmt_is_a_value_error(self):
        self.write("a.jl", "print('X')")
        with self.assertRaises(ValueError):
            self.run_all(date_fmt="%Y_" * 400, log_limit=1)

    def test_contradictory_weekdays_are_rejected_quickly(self):
        from datetime import datetime
        import time
        f     = "#" if os.name == "nt" else "-"
        fmt   = "".join(f"%{f}{c}" for c in "mHIMSUWV") + "_%u_%w"
        start = time.perf_counter()
        self.assertFalse(datau.datau._owned(
            datau.datau._fields(fmt), fmt, "111111111111_7_1",
            datetime(2026, 12, 4, 20, 50)))
        self.assertLess(time.perf_counter() - start, 0.5)  # was 1.4 s

    def test_contradictory_weekdays_take_one_step(self):
        from datetime import datetime
        steps = datau.datau._Steps(1)          # no day is looked at
        self.assertEqual(list(datau.datau._times(
            {"u": 7, "w": 1, "U": 3}, datetime(2026, 12, 4), steps)), [])

    def test_day_fields_agree_with_strftime(self):
        from datetime import date, timedelta
        for n in range(0, 3000, 1):
            day = date(2016, 12, 20) + timedelta(n)
            v   = {c: int(day.strftime("%" + c)) for c in "mdjuwUWVG"}
            self.assertTrue(datau.datau._day_fits(day, v), (day, v))
            for c in "juwUWVG":
                self.assertFalse(datau.datau._day_fits(
                    day, dict(v, **{c: v[c] + 1})), (day, c))

    def test_calendar_days_count_as_steps(self):
        from datetime import datetime
        now, fmt = datetime(2026, 12, 4, 20, 50), "%U_%u"
        parts    = datau.datau._fields(fmt)
        self.assertTrue(datau.datau._owned(parts, fmt, "48_5", now))
        self.assertFalse(datau.datau._owned(parts, fmt, "48_5", now,
                                            budget=50))

    def test_too_ambiguous_names_are_kept(self):
        from datetime import datetime
        parts = datau.datau._fields("%Y%m%d")
        with self.assertRaises(datau.datau._Ambiguous):
            datau.datau._parses(parts, "20261204", budget=3)
        now = datetime(2026, 12, 4, 20, 50)
        self.assertTrue(datau.datau._owned(parts, "%Y%m%d", "20261204", now))
        self.assertFalse(datau.datau._owned(parts, "%Y%m%d", "20261204",
                                            now, budget=3))  # kept
        self.assertEqual(datau.datau._parses(parts, "20261204"),
                         [{"Y": 2026, "m": 12, "d": 4}])

    def test_ambiguous_log_names_are_trimmed(self):
        flag = "#" if os.name == "nt" else "-"
        fmt  = f"%{flag}m%{flag}d_%m_%d"
        self.write("a.jl", "print('X')")
        old  = ["a.jl.124_12_04.log", "a.jl.124_01_24.log"]
        for n in old + ["a.jl.124_02_04.log"]:
            self.write(n, "old")
        self.run_all(date_fmt=fmt, log_limit=0)
        self.assertEqual(self.logs("a.jl"), ["a.jl.124_02_04.log"])

    @unittest.skipIf(os.name == "nt", "the - flag of glibc and macOS")
    def test_log_limit_with_flags_on_other_fields(self):
        self.write("a.jl", "print('X')")
        for fmt, old in (("%-Y_%-e", "a.jl.2020_1.log"),
                         ("%-k%-M", "a.jl.05.log"),
                         ("%e", "a.jl. 1.log")):
            self.write(old, "old")
            self.run_all(date_fmt=fmt, log_limit=0)
            self.assertEqual(self.logs("a.jl"), [], fmt)

    @unittest.skipUnless(os.name == "nt", "Windows file names")
    def test_control_characters_in_date_fmt(self):
        with self.assertRaises(ValueError):
            self.run_all(date_fmt="%Y\t")


class TestFindToolPaths(Base):

    def test_relative_and_home_paths(self):
        here = os.getcwd()
        os.chdir(self.tmp)
        try:
            self.assertEqual(find_tool("julia", {"julia": "bin/julia"}),
                             [os.path.join(self.tmp, "bin", "julia")])
            self.assertEqual(find_tool("julia", {"julia": ["bin/j", "-q"]}),
                             [os.path.join(self.tmp, "bin", "j"), "-q"])
            self.assertIsNone(find_tool("julia", {"julia": "no-such-j"}))
        finally:
            os.chdir(here)
        self.assertEqual(find_tool("julia", {"julia": "~/x"}),
                         [os.path.join(os.path.expanduser("~"), "x")])

    @unittest.skipIf(os.name == "nt", "executable scripts")
    def test_relative_path_entry_means_the_callers_folder(self):
        for folder, text in ((self.tmp, "CALLER_TOOL"), (self.d, "DATA_TOOL")):
            os.makedirs(os.path.join(folder, "bin"))
            exe = os.path.join(folder, "bin", "julia")
            with open(exe, "w") as f:
                f.write("#!/bin/sh\necho %s\n" % text)
            os.chmod(exe, 0o755)
        exe = os.path.join(self.tmp, "bin", "julia")
        self.write("a.jl")
        tools = {t: v for t, v in self.tools.items() if t != "julia"}
        here, env = os.getcwd(), dict(os.environ)
        os.chdir(self.tmp)
        os.environ.pop("DATAU_JULIA", None)
        os.environ["PATH"] = "bin"
        try:
            self.assertEqual(find_tool("julia"), [exe])
            self.assertEqual(find_tool("julia", {"julia": "julia"}), [exe])
            (a,) = autorun(self.d, tools=tools)
        finally:
            os.chdir(here)
            os.environ.clear()
            os.environ.update(env)
        self.assertEqual(a.command[0], exe)
        self.assertIn("CALLER_TOOL", self.read(a.log))

    @unittest.skipIf(os.name == "nt", "executable scripts")
    def test_bare_name_not_in_path_is_not_run_from_the_data_folder(self):
        os.makedirs(os.path.join(self.d, "bin"))
        exe = os.path.join(self.d, "bin", "project_runner")
        with open(exe, "w") as f:
            f.write("#!/bin/sh\necho WRONG_FOLDER\n")
        os.chmod(exe, 0o755)
        self.write("a.jl")
        here, env = os.getcwd(), dict(os.environ)
        os.chdir(self.tmp)
        os.environ["PATH"] = "bin"
        try:
            (a,) = autorun(self.d, tools=dict(self.tools,
                                              julia="project_runner"))
        finally:
            os.chdir(here)
            os.environ.clear()
            os.environ.update(env)
        self.assertIsNone(a.tool)
        self.assertIsNone(a.command)
        self.assertNotIn("WRONG_FOLDER", self.read(a.log))

    def test_named_tool_not_in_path_is_an_error(self):
        self.write("model.m", "print('OCTAVE_RAN')")
        tools = dict(self.tools, matlab="no-such-matlab-x")
        (a,) = self.run_all(tools=tools)
        self.assertIsNone(a.tool)
        self.assertIsNone(a.command)
        self.assertIn("'no-such-matlab-x', which is not in the PATH",
                      a.error)
        self.assertNotIn("OCTAVE_RAN", self.read(a.log))
        old = os.environ.get("DATAU_MATLAB")
        try:
            os.environ["DATAU_MATLAB"] = "no-such-matlab-x"
            tools = {k: v for k, v in self.tools.items() if k != "matlab"}
            (b,) = self.run_all(tools=tools)
        finally:
            if old is None:
                os.environ.pop("DATAU_MATLAB", None)
            else:
                os.environ["DATAU_MATLAB"] = old
        self.assertIn("DATAU_MATLAB is 'no-such-matlab-x'", b.error)
        self.assertIsNone(find_tool("matlab", {"matlab": "no-such-x"}))

    def test_windows_lookup_takes_only_programs(self):
        which = datau.datau._which
        here  = os.path.join(self.tmp, "here")
        bin_  = os.path.join(self.tmp, "bin")
        for folder, names in ((here, ["julia.py"]),
                              (bin_, ["julia.py", "julia.exe", "R.cmd"])):
            os.makedirs(folder)
            for n in names:
                open(os.path.join(folder, n), "w").close()
        old_cwd, env = os.getcwd(), dict(os.environ)
        os.chdir(here)
        os.environ["PATH"] = bin_
        os.environ["PATHEXT"] = ".py;.com;.exe;.bat;.cmd"  # any case
        os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
        try:
            self.assertEqual(which("julia", windows=True),
                             os.path.join(bin_, "julia.exe"))
            self.assertEqual(which("R", windows=True),
                             os.path.join(bin_, "R.cmd"))
            self.assertIsNone(which("julia.py", windows=True))
            open(os.path.join(here, "julia.exe"), "w").close()
            self.assertEqual(which("julia", windows=True),
                             os.path.join(here, "julia.exe"))  # cwd first
            os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
            self.assertEqual(which("julia", windows=True),
                             os.path.join(bin_, "julia.exe"))
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(env)

    def test_values(self):
        self.assertIsNone(find_tool("julia", {"julia": []}))
        self.assertIsNone(find_tool("julia", {"julia": ""}))
        with self.assertRaises(TypeError):
            find_tool("julia", {"julia": 5})
        with self.assertRaises(TypeError):
            find_tool("julia", {"julia": [b"julia"]})
        with self.assertRaises(ValueError):
            find_tool("julia", {"julia": "ju\0lia"})
        old = os.environ.get("DATAU_JULIA")
        try:
            os.environ["DATAU_JULIA"] = '"%s"' % os.path.join(self.tmp, "j")
            self.assertEqual(find_tool("julia"),
                             [os.path.join(self.tmp, "j")])
        finally:
            if old is None:
                os.environ.pop("DATAU_JULIA", None)
            else:
                os.environ["DATAU_JULIA"] = old

    @unittest.skipUnless(sys.platform == "darwin", "macOS Stata app")
    def test_stata_app_binary_becomes_console(self):
        macos = os.path.join(self.tmp, "StataMP.app", "Contents", "MacOS")
        os.makedirs(macos)
        for n in ("StataMP", "stata-mp"):
            open(os.path.join(macos, n), "w").close()
        gui = os.path.join(macos, "StataMP")
        self.assertEqual(find_tool("stata", {"stata": gui}),
                         [os.path.join(macos, "stata-mp")])

    @unittest.skipUnless(sys.platform == "darwin", "macOS Stata app")
    def test_stata_app_binary_in_a_list_becomes_console(self):
        macos = os.path.join(self.tmp, "StataSE.app", "Contents", "MacOS")
        os.makedirs(macos)
        for n in ("StataSE", "stata-se"):
            open(os.path.join(macos, n), "w").close()
        gui, cli = (os.path.join(macos, n) for n in ("StataSE", "stata-se"))
        self.assertEqual(find_tool("stata", {"stata": [gui]}), [cli])
        self.assertEqual(find_tool("stata", {"stata": [gui, "-q"]}),
                         [cli, "-q"])

    @unittest.skipUnless(os.name == "nt", "Windows install folders")
    def test_install_patterns_escape_program_files(self):
        old = os.environ.get("ProgramFiles")
        try:
            os.environ["ProgramFiles"] = r"C:\Prog[1]"
            pats = datau.datau._install_patterns("rscript")
        finally:
            os.environ["ProgramFiles"] = old
        self.assertIn(r"C:\Prog[[]1]", pats[0])

    @unittest.skipIf(os.name == "nt", "HOME is not used on Windows")
    def test_install_patterns_escape_the_home_folder(self):
        old = os.environ.get("HOME")
        try:
            os.environ["HOME"] = os.path.join(self.tmp, "home[1]")
            pats = datau.datau._install_patterns("julia")
        finally:
            os.environ["HOME"] = old
        self.assertIn(os.path.join(self.tmp, "home[[]1]"), pats[0])


class TestParameters(unittest.TestCase):

    def test_types_and_text_survive_yaml(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML (installed with papermill) is needed")
        value = {"small": 1e-06, "large": 1e20, "neg": -2.5e-300,
                 "ints": [0, -7, 10 ** 30], "flags": [True, False, None],
                 "text": "\U0001F600 \u0159e\u010d \"q\" \\ \x7f\x85"
                         "\t\n\x00 2026-12-04", "empty": {}, "list": [],
                 "nested": {"a": [1.5, {"b": "1e3"}]}}
        text = datau.datau._yaml(value)
        self.assertTrue(text.isascii())
        back = yaml.safe_load(text)
        self.assertEqual(back, value)
        self.assertIsInstance(back["small"], float)
        self.assertIsInstance(back["large"], float)
        self.assertIsInstance(back["nested"]["a"][1]["b"], str)

    def test_long_keys(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML (installed with papermill) is needed")
        value = {"m": {"k" * 2000: 1.0, "\u5bb6" * 300: [1]}}
        self.assertEqual(yaml.safe_load(datau.datau._yaml(value)), value)

    def test_non_json_values_are_refused(self):
        y = datau.datau._yaml
        for bad in (float("nan"), float("inf"), "\ud800"):
            with self.assertRaises(ValueError):
                y({"x": bad})
        loop = []
        loop.append(loop)
        with self.assertRaises(ValueError):
            y({"x": loop})
        for bad in ({1: 2}, object(), {"a": {1, 2}}, (1, 2), [(1,)]):
            with self.assertRaises(TypeError):
                y({"x": bad})


class TestParametersFile(Base):

    def test_file_is_removed_when_writing_fails(self):
        with open(os.path.join(self.d, "a.ipynb"), "w") as f:
            f.write("{}")
        real = os.fdopen

        def failing(fd, *args, **kw):
            f = real(fd, *args, **kw)
            f.write('{? "x')
            f.close()
            raise OSError(28, "No space left on device")

        os.fdopen = failing
        try:
            with self.assertRaises(OSError):
                self.run_all(x="PRIVATE")
        finally:
            os.fdopen = real
        self.assertEqual(os.listdir(self.temps), [])


class TestNotebookFake(Base):
    """The notebook is replaced only by a complete run."""

    def notebook(self, name, mode):
        nb = {"cells": [], "metadata": {"mode": mode}, "nbformat": 4,
              "nbformat_minor": 4}
        self.write(name, json.dumps(nb))

    def test_complete_partial_and_missing_output(self):
        self.notebook("a {x}.ipynb", "good")
        self.notebook("b.ipynb", "partial")
        self.notebook("c.ipynb", "none")
        a, b, c = self.run_all(tools=dict(self.tools, papermill=self.fake_nb),
                               x="z")
        self.assertTrue(a.ok, self.read(a.log))
        self.assertTrue(json.loads(self.read(a.file))["metadata"]["ran"])
        self.assertIn("a {{x}}.ipynb", a.command[-6])
        self.assertEqual(os.path.dirname(a.command[-5]), self.temps)
        self.assertIn("{{x}}", a.command[-5])
        self.assertEqual(a.command[-2], "-f")
        self.assertFalse(os.path.exists(a.command[-1]))  # params removed
        self.assertEqual(os.listdir(self.temps), [])     # all removed
        for r in (b, c):
            self.assertFalse(r.ok)
            self.assertIn("was not changed", r.error)
            self.assertNotIn("ran", json.loads(self.read(r.file))["metadata"])
        self.assertEqual([n for n in os.listdir(self.d)
                          if n.startswith(".")], [])


    def fake_tools(self):
        return dict(self.tools, papermill=self.fake_nb)

    def test_an_older_temp_is_never_used(self):
        self.notebook("a.ipynb", "none")
        stale = [os.path.join(self.temps, n) for n in
                 ("datau_a.ipynb", "datau_a_x1y2z3q4.ipynb")]
        for path in stale:                     # e.g. a killed earlier run
            with open(path, "w") as f:
                json.dump({"cells": [], "metadata": {"stale": True}}, f)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertFalse(a.ok)
        self.assertIn("papermill wrote no notebook", a.error)
        self.assertNotIn(a.command[-3], stale)  # [.., NB, TEMP, 2 options]
        self.assertNotIn("stale", json.loads(self.read(a.file))["metadata"])
        self.assertEqual(sorted(os.listdir(self.temps)),
                         sorted(os.path.basename(p) for p in stale))

    @unittest.skipIf(not hasattr(os, "getgroups") or
                     len(set(os.getgroups())) < 2, "a second group")
    def test_group_is_kept(self):
        self.notebook("a.ipynb", "good")
        path = os.path.join(self.d, "a.ipynb")
        gid  = [g for g in os.getgroups() if g != os.stat(path).st_gid][0]
        try:
            os.chown(path, -1, gid)
        except OSError:
            self.skipTest("cannot change the group")
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertTrue(a.ok, a.error)
        self.assertEqual(os.stat(path).st_gid, gid)

    @unittest.skipUnless(sys.platform == "darwin", "macOS access lists")
    def test_access_control_list_is_kept(self):
        self.notebook("a.ipynb", "good")
        path = os.path.join(self.d, "a.ipynb")
        subprocess.run(["chmod", "+a", "user:nobody deny read", path],
                       check=True)
        acl = lambda: subprocess.run(["ls", "-le", path], text=True,
                                     capture_output=True).stdout
        self.assertIn("deny read", acl())
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertTrue(a.ok, a.error)
        self.assertIn("deny read", acl())
        self.assertTrue(json.loads(self.read(path))["metadata"]["ran"])

    real_write_all = staticmethod(datau.datau._write_all)

    def patched(self, name, function):
        """Replace datau.datau.<name> for one test."""
        self.addCleanup(setattr, datau.datau, name,
                        getattr(datau.datau, name))
        setattr(datau.datau, name, function)

    def test_failed_write_restores_the_notebook(self):
        self.notebook("a.ipynb", "good")
        path   = os.path.join(self.d, "a.ipynb")
        before = self.read(path)
        real   = datau.datau._write_all

        def failing(fd, data):                 # the run fails half-way
            if b'"ran"' in bytes(data):
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, bytes(data[:10]))
                raise OSError(28, "No space left on device")
            real(fd, data)

        self.patched("_write_all", failing)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertFalse(a.ok)
        self.assertIn("it was restored", a.error)
        self.assertEqual(self.read(path), before)
        self.assertTrue(json.loads(self.read(a.command[-3]))["metadata"]
                        ["ran"])
        self.assertEqual([n for n in os.listdir(self.d)
                          if n.startswith(".")], [])
        self.assertEqual(os.listdir(self.temps),       # copy removed
                         [os.path.basename(a.command[-3])])

    def test_failed_restore_keeps_the_copy(self):
        self.notebook("a.ipynb", "good")
        before = self.read(os.path.join(self.d, "a.ipynb"))
        real, calls = datau.datau._write_all, []

        def failing(fd, data):                 # the copy, then failures
            calls.append(data)
            if len(calls) == 1:
                return real(fd, data)
            raise OSError(5, "Input/output error")

        self.patched("_write_all", failing)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("or restore it", a.error)
        copy = re.search(r"before the run is in (.+?), the run", a.error)
        self.assertEqual(os.path.dirname(copy.group(1)), self.temps)
        self.assertTrue(os.path.basename(copy.group(1)).startswith(
            "datau_a_before_"))
        self.assertEqual(self.read(copy.group(1)), before)
        self.assertTrue(os.path.exists(a.command[-3]))

    def test_no_copy_means_no_change(self):
        self.notebook("a.ipynb", "good")
        before = self.read(os.path.join(self.d, "a.ipynb"))
        def failing(data, name, log=None):
            raise OSError(28, "No space left on device")

        self.patched("_save", failing)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("could not save a copy", a.error)
        self.assertEqual(self.read(a.file), before)
        self.assertTrue(os.path.exists(a.command[-3]))

    def edit_while_saving(self, replace, real):
        """Save the notebook (in place, or by a new file) after the copy."""
        path = os.path.join(self.d, "a.ipynb")
        edit = json.dumps({"cells": [], "metadata": {"saved": True}})

        def save(data, name, log=None):
            copy = real(data, name, log)
            if replace:
                with open(path + ".new", "w") as f:
                    f.write(edit)
                os.replace(path + ".new", path)
            else:
                with open(path, "w") as f:
                    f.write(edit)
            return copy

        self.patched("_save", save)

    def test_edit_while_the_copy_is_saved(self):
        # Windows refuses to replace a file that datau holds open
        real = datau.datau._save
        for replace in (False,) if os.name == "nt" else (False, True):
            self.notebook("a.ipynb", "good")
            inode = os.stat(os.path.join(self.d, "a.ipynb")).st_ino
            self.edit_while_saving(replace, real)
            (a,) = self.run_all(tools=self.fake_tools())
            self.assertFalse(a.ok, replace)
            self.assertIn("changed, moved or deleted", a.error)
            meta = json.loads(self.read(a.file))["metadata"]
            self.assertEqual(meta, {"saved": True}, replace)
            self.assertEqual(os.stat(a.file).st_ino != inode, replace)
            self.assertEqual(os.listdir(self.temps),   # the run only
                             [os.path.basename(a.command[-3])])
            os.remove(a.command[-3])

    @unittest.skipIf(os.name == "nt", "a file open here is not replaced")
    def test_notebook_replaced_while_the_run_is_written(self):
        self.notebook("a.ipynb", "good")
        path, real = os.path.join(self.d, "a.ipynb"), datau.datau._write_all

        def write(fd, data):
            real(fd, data)
            if b'"ran"' in bytes(data):
                with open(path + ".new", "w") as f:
                    json.dump({"cells": [], "metadata": {"saved": 1}}, f)
                os.replace(path + ".new", path)

        self.patched("_write_all", write)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertFalse(a.ok)
        self.assertIn("was written into a.ipynb, but it was moved, "
                      "replaced or deleted meanwhile", a.error)
        self.assertEqual(json.loads(self.read(path))["metadata"],
                         {"saved": 1})
        copy = re.search(r"before the run is in (.+?), the run", a.error)
        self.assertEqual(json.loads(self.read(copy.group(1)))["metadata"],
                         {"mode": "good"})
        self.assertTrue(json.loads(self.read(a.command[-3]))["metadata"]
                        ["ran"])

    def kept_copy(self, error):
        copy = re.search(r"before the run is in (.+?)(, the run|$)", error)
        self.assertIsNotNone(copy, error)
        return copy.group(1)

    @unittest.skipIf(os.name == "nt", "a file open here is not replaced")
    def test_failed_write_into_a_replaced_notebook_keeps_the_copy(self):
        real = datau.datau._write_all
        for remove in (False, True):
            self.notebook("a.ipynb", "good")
            path   = os.path.join(self.d, "a.ipynb")
            before = self.read(path)

            def failing(fd, data):             # saved, then a full disk
                if b'"ran"' in bytes(data):
                    os.write(fd, bytes(data[:10]))
                    if remove:
                        os.remove(path)
                    else:
                        with open(path + ".new", "w") as f:
                            f.write("USER_EDIT")
                        os.replace(path + ".new", path)
                    raise OSError(28, "No space left on device")
                real(fd, data)

            self.patched("_write_all", failing)
            (a,) = self.run_all(tools=self.fake_tools())
            self.assertFalse(a.ok)
            self.assertIn("moved, replaced or deleted meanwhile", a.error)
            self.assertEqual(self.read(self.kept_copy(a.error)), before)
            self.assertTrue(json.loads(self.read(a.command[-3]))
                            ["metadata"]["ran"])
            if remove:
                self.assertFalse(os.path.exists(path))
            else:
                self.assertEqual(self.read(path), "USER_EDIT")
            for n in os.listdir(self.temps):
                os.remove(os.path.join(self.temps, n))

    def test_ctrl_c_after_a_failed_restore_keeps_the_copy(self):
        self.notebook("a.ipynb", "good")
        path   = os.path.join(self.d, "a.ipynb")
        before = self.read(path)
        fds    = self.watch_notebook_fd(path)
        real, real_close = datau.datau._write_all, os.close

        def failing(fd, data):
            if fd in fds:                      # the run, then the restore
                os.write(fd, bytes(data[:10]))
                raise OSError(5, "Input/output error")
            real(fd, data)

        def close(fd):
            real_close(fd)
            if fd in fds:
                raise KeyboardInterrupt

        self.patched("_write_all", failing)
        self.addCleanup(setattr, os, "close", real_close)
        os.close = close
        with self.assertRaises(KeyboardInterrupt):
            self.run_all(tools=self.fake_tools())
        os.close = real_close
        copies = [n for n in os.listdir(self.temps) if "_before_" in n]
        self.assertEqual(len(copies), 1)
        self.assertEqual(self.read(os.path.join(self.temps, copies[0])),
                         before)
        (log,) = [n for n in os.listdir(self.d) if n.endswith(".log")]
        self.assertIn(copies[0], self.read(os.path.join(self.d, log)))

    def test_ctrl_c_while_restoring_stops_the_batch(self):
        self.notebook("a.ipynb", "good")
        self.notebook("b.ipynb", "good")
        inode = os.stat(os.path.join(self.d, "a.ipynb")).st_ino
        real  = datau.datau._write_all
        calls = []

        def failing(fd, data):                 # (b may reuse a's number)
            if os.fstat(fd).st_ino == inode:   # the run fails, Ctrl+C
                calls.append(fd)               # while restoring
                if len(calls) == 1:
                    raise OSError(28, "No space left on device")
                raise KeyboardInterrupt
            real(fd, data)

        self.patched("_write_all", failing)
        with self.assertRaises(KeyboardInterrupt):
            self.run_all(tools=self.fake_tools())
        self.assertNotIn("ran", json.loads(self.read(
            os.path.join(self.d, "b.ipynb")))["metadata"])  # not run
        (log,) = [n for n in os.listdir(self.d) if n.startswith("a.")
                  and n.endswith(".log")]
        text   = self.read(os.path.join(self.d, log))
        self.assertIn("or restore it", text)
        self.assertNotIn("()", text)           # the reason is not empty
        (copy,) = [n for n in os.listdir(self.temps) if "_before_" in n]
        self.assertIn(copy, text.split("or restore it")[1])
        self.assertEqual(json.loads(self.read(os.path.join(
            self.temps, copy)))["metadata"], {"mode": "good"})

    def test_log_names_the_copy_before_writing(self):
        self.notebook("a.ipynb", "good")
        real, seen = datau.datau._write_all, []

        def write(fd, data):                   # the log when the run starts
            if b'"ran"' in bytes(data):
                (log,) = [n for n in os.listdir(self.d)
                          if n.endswith(".log")]
                seen.append(self.read(os.path.join(self.d, log)))
            real(fd, data)

        self.patched("_write_all", write)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("writing the run into a.ipynb", seen[0])
        self.assertTrue(a.ok, a.error)
        self.assertIn("writing the run into a.ipynb", self.read(a.log))
        self.assertIn(os.path.join(self.temps, "datau_a_before_"),
                      self.read(a.log))

    def test_ctrl_c_while_writing_restores_and_says_so(self):
        self.notebook("a.ipynb", "good")
        before = self.read(os.path.join(self.d, "a.ipynb"))
        real   = datau.datau._write_all

        def write(fd, data):
            if b'"ran"' in bytes(data):
                os.write(fd, bytes(data[:10]))
                raise KeyboardInterrupt
            real(fd, data)

        self.patched("_write_all", write)
        with self.assertRaises(KeyboardInterrupt):
            self.run_all(tools=self.fake_tools())
        self.assertEqual(self.read(os.path.join(self.d, "a.ipynb")), before)
        (log,) = [n for n in os.listdir(self.d) if n.endswith(".log")]
        self.assertIn("could not update a.ipynb (KeyboardInterrupt); it was "
                      "restored", self.read(os.path.join(self.d, log)))
        self.assertEqual([n for n in os.listdir(self.temps)
                          if "_before_" in n], [])

    def test_ctrl_c_after_writing_names_the_copy(self):
        self.notebook("a.ipynb", "good")
        inode = os.stat(os.path.join(self.d, "a.ipynb")).st_ino
        real  = os.close

        def close(fd):                         # the notebook, written
            ours = os.fstat(fd).st_ino == inode
            real(fd)
            if ours:
                raise KeyboardInterrupt

        self.addCleanup(setattr, os, "close", real)
        os.close = close
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.run_all(tools=self.fake_tools())
        finally:
            os.close = real
        (copy,) = [n for n in os.listdir(self.temps) if "_before_" in n]
        (log,)  = [n for n in os.listdir(self.d) if n.endswith(".log")]
        text    = self.read(os.path.join(self.d, log))
        self.assertIn("stopped while a.ipynb was written", text)
        self.assertIn(copy, text.split("stopped while")[1])

    def test_copy_that_cannot_be_removed_is_named(self):
        self.notebook("a.ipynb", "good")
        real = os.remove

        def remove(path, *args, **kw):
            if "_before_" in os.path.basename(path):
                raise PermissionError(13, "Permission denied")
            real(path, *args, **kw)

        self.addCleanup(setattr, os, "remove", real)
        os.remove = remove
        (a,) = self.run_all(tools=self.fake_tools())
        os.remove = real
        self.assertTrue(a.ok, a.error)
        (copy,) = [n for n in os.listdir(self.temps) if "_before_" in n]
        self.assertIn(f"could not remove {os.path.join(self.temps, copy)}",
                      self.read(a.log))

    def test_run_that_cannot_be_removed_is_named(self):
        self.notebook("a.ipynb", "good")
        real = os.remove

        def remove(path, *args, **kw):
            if os.path.dirname(path) == self.temps and "_before_" not in path:
                raise PermissionError(13, "Permission denied")
            real(path, *args, **kw)

        self.addCleanup(setattr, os, "remove", real)
        os.remove = remove
        (a,) = self.run_all(tools=self.fake_tools())
        os.remove = real
        self.assertTrue(a.ok, a.error)
        self.assertIn(f"could not remove {a.command[-3]}", self.read(a.log))

    def test_edit_while_the_log_is_written(self):
        self.notebook("a.ipynb", "good")
        path, real = os.path.join(self.d, "a.ipynb"), datau.datau._record

        def record(log, text):                 # saved in Jupyter meanwhile
            real(log, text)
            with open(path, "w") as f:
                json.dump({"cells": [], "metadata": {"saved": "by user"}}, f)

        self.patched("_record", record)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertFalse(a.ok)
        self.assertIn("changed, moved or deleted", a.error)
        self.assertEqual(json.loads(self.read(path))["metadata"],
                         {"saved": "by user"})
        self.assertTrue(os.path.exists(a.command[-3]))

    def test_no_change_if_the_log_cannot_name_the_copy(self):
        self.notebook("a.ipynb", "good")
        before = self.read(os.path.join(self.d, "a.ipynb"))

        def record(log, text):
            raise PermissionError(13, "Permission denied")

        self.patched("_record", record)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("could not write to the log", a.error)
        self.assertEqual(self.read(a.file), before)
        self.assertEqual(os.listdir(self.temps),       # the run only
                         [os.path.basename(a.command[-3])])

    def test_ctrl_c_is_kept_when_closing_the_copy_fails(self):
        self.notebook("a.ipynb", "good")
        self.notebook("b.ipynb", "good")
        real_open, real_close = os.open, os.close
        real_write, copies    = datau.datau._write_all, []

        def watching(file, *args, **kw):
            fd = real_open(file, *args, **kw)
            if "_before_" in os.path.basename(str(file)):
                copies.append(fd)
            return fd

        def write(fd, data):
            if fd in copies:
                os.write(fd, bytes(data[:5]))
                raise KeyboardInterrupt
            real_write(fd, data)

        def close(fd):
            real_close(fd)
            if fd in copies:
                copies.remove(fd)
                raise OSError(5, "Input/output error")

        self.patched("_write_all", write)
        self.addCleanup(setattr, os, "open", real_open)
        self.addCleanup(setattr, os, "close", real_close)
        os.open, os.close = watching, close
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.run_all(tools=self.fake_tools())
        finally:
            os.open, os.close = real_open, real_close
        self.assertNotIn("ran", json.loads(self.read(
            os.path.join(self.d, "b.ipynb")))["metadata"])  # not run
        self.assertEqual([n for n in os.listdir(self.temps)
                          if "_before_" in n], [])

    def test_temp_left_after_ctrl_c_is_named(self):
        self.notebook("a.ipynb", "good")
        real = os.remove

        def remove(path, *args, **kw):
            if os.path.dirname(path) == self.temps:
                raise PermissionError(13, "Permission denied")
            real(path, *args, **kw)

        def run(*args, **kw):
            raise KeyboardInterrupt

        self.addCleanup(setattr, os, "remove", real)
        self.addCleanup(setattr, subprocess, "run", subprocess.run)
        os.remove, subprocess.run = remove, run
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.run_all(tools=self.fake_tools())
        finally:
            os.remove = real
        (temp,) = os.listdir(self.temps)
        (log,)  = [n for n in os.listdir(self.d) if n.endswith(".log")]
        self.assertIn(f"could not remove {os.path.join(self.temps, temp)}",
                      self.read(os.path.join(self.d, log)))

    def test_failed_path_check_is_reported(self):
        self.notebook("a.ipynb", "good")
        real = datau.datau._version

        def version(path, strict=False):       # after the copy: an error
            if strict and any("_before_" in n for n in
                              os.listdir(self.temps)):
                raise OSError(5, "Input/output error")
            return real(path, strict)

        self.patched("_version", version)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("could not check a.ipynb again", a.error)
        self.assertIn("Input/output error", a.error)
        self.assertNotIn("ran", json.loads(self.read(a.file))["metadata"])

    def test_save_while_the_run_is_written_is_noticed(self):
        for stage in ("write", "restore"):
            self.notebook("a.ipynb", "good")
            path   = os.path.join(self.d, "a.ipynb")
            before = self.read(path)
            inode  = os.stat(path).st_ino
            real   = self.real_write_all

            def write(fd, data, stage=stage):  # an editor saves in place
                ours = os.fstat(fd).st_ino == inode
                if ours and stage == "restore" and b'"ran"' in bytes(data):
                    raise OSError(28, "No space left on device")
                real(fd, data)
                if ours and (stage == "write") == (b'"ran"' in bytes(data)):
                    with open(path, "w") as f:
                        f.write('{"cells": [], "metadata": {"saved": 1}}' +
                                " " * 100)

            self.patched("_write_all", write)
            (a,) = self.run_all(tools=self.fake_tools())
            self.assertFalse(a.ok, stage)
            self.assertIn("it was changed meanwhile", a.error)
            copy = self.kept_copy(a.error)
            self.assertEqual(self.read(copy), before)
            self.assertTrue(json.loads(self.read(a.command[-3]))
                            ["metadata"]["ran"])
            for n in os.listdir(self.temps):
                os.remove(os.path.join(self.temps, n))

    def test_failed_first_check_is_reported(self):
        self.notebook("a.ipynb", "good")
        real = datau.datau._version

        def version(path, strict=False):       # before the run
            if strict and not os.listdir(self.temps):
                raise OSError(5, "Input/output error")
            return real(path, strict)

        self.patched("_version", version)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("could not check a.ipynb", a.error)
        self.assertIn("Input/output error", a.error)
        self.assertIsNone(a.command)           # not run
        self.assertEqual(os.listdir(self.temps), [])

    def test_temp_left_when_the_log_cannot_be_opened_is_named(self):
        self.notebook("a.ipynb", "good")
        real = os.remove

        def remove(path, *args, **kw):
            if os.path.dirname(path) == self.temps:
                raise PermissionError(13, "Permission denied")
            real(path, *args, **kw)

        self.addCleanup(setattr, os, "remove", real)
        os.remove = remove
        try:
            command, code, error = datau.datau._run(
                "papermill", self.fake_nb, self.d, "a.ipynb",
                os.path.join(self.d, "missing", "a.log"), None)
        finally:
            os.remove = real
        (temp,) = os.listdir(self.temps)
        self.assertIn("could not open the log", error)
        self.assertIn(f"could not remove {os.path.join(self.temps, temp)}",
                      error)

    def test_failed_second_check_is_reported(self):
        self.notebook("a.ipynb", "good")
        real, calls = datau.datau._same, []

        def same(fd, version):
            calls.append(fd)
            if len(calls) > 1:
                raise OSError(5, "Input/output error")
            return real(fd, version)

        self.patched("_same", same)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("could not check a.ipynb again", a.error)
        self.assertIn("Input/output error", a.error)
        self.assertNotIn("ran", json.loads(self.read(a.file))["metadata"])
        self.assertEqual(os.listdir(self.temps),       # the run only
                         [os.path.basename(a.command[-3])])

    def watch_notebook_fd(self, path):
        """The descriptors that os.open gives for `path`."""
        real, fds = os.open, []

        def watching(file, *args, **kw):
            fd = real(file, *args, **kw)
            if file == path:
                fds.append(fd)
            return fd

        self.addCleanup(setattr, os, "open", real)
        os.open = watching
        return fds

    def test_close_error_after_a_failed_copy_continues(self):
        self.notebook("a.ipynb", "good")
        self.notebook("b.ipynb", "good")
        fds, real = self.watch_notebook_fd(os.path.join(self.d, "a.ipynb")), \
            os.close

        def failing(data, name, log=None):
            raise OSError(28, "No space left on device")

        def close(fd):
            real(fd)
            if fd in fds:
                fds.remove(fd)
                raise OSError(5, "Input/output error")

        real_save = datau.datau._save
        self.patched("_save", lambda data, name, log=None:
                     failing(data, name) if name == "a.ipynb" else
                     real_save(data, name, log))
        self.addCleanup(setattr, os, "close", real)
        os.close = close
        a, b = self.run_all(tools=self.fake_tools())
        os.close = real
        self.assertIn("could not save a copy", a.error)
        self.assertNotIn("ran", json.loads(self.read(a.file))["metadata"])
        self.assertTrue(b.ok, b.error)

    def test_ctrl_c_while_saving_the_copy(self):
        self.notebook("a.ipynb", "good")
        path   = os.path.join(self.d, "a.ipynb")
        before = self.read(path)
        fds    = self.watch_notebook_fd(path)
        real   = datau.datau._write_all

        def write(fd, data):                   # the copy, part-written
            if bytes(data) == before.encode():
                os.write(fd, bytes(data[:9]))
                raise KeyboardInterrupt
            real(fd, data)

        self.patched("_write_all", write)
        with self.assertRaises(KeyboardInterrupt):
            self.run_all(tools=self.fake_tools())
        self.assertEqual(self.read(path), before)
        self.assertEqual(len(fds), 1)
        with self.assertRaises(OSError):       # closed
            os.fstat(fds[0])
        self.assertEqual([n for n in os.listdir(self.temps)
                          if "_before_" in n], [])

    def test_temp_close_error_leaves_no_file(self):
        real = os.close

        def close(fd):
            real(fd)
            raise OSError(5, "Input/output error")

        self.addCleanup(setattr, os, "close", real)
        os.close = close
        with self.assertRaises(OSError):
            datau.datau._temp_notebook("a.ipynb")
        os.close = real
        self.assertEqual(os.listdir(self.temps), [])

    def test_error_when_closing_is_not_ignored(self):
        self.notebook("a.ipynb", "good")
        real_write, real_close, fds = datau.datau._write_all, os.close, []

        def write(fd, data):
            real_write(fd, data)
            if b'"ran"' in bytes(data):
                fds.append(fd)

        def close(fd):                         # NFS: the quota error
            real_close(fd)
            if fd in fds:
                fds.remove(fd)
                raise OSError(122, "Disk quota exceeded")

        self.patched("_write_all", write)
        self.addCleanup(setattr, os, "close", real_close)
        os.close = close
        (a,) = self.run_all(tools=self.fake_tools())
        os.close = real_close
        self.assertFalse(a.ok)
        self.assertIn("Disk quota exceeded", a.error)
        copy = re.search(r"before the run is in (.+?), the run", a.error)
        self.assertTrue(os.path.exists(copy.group(1)))
        self.assertTrue(os.path.exists(a.command[-3]))

    @unittest.skipIf(os.name == "nt" or util.find_spec("resource") is None,
                     "RLIMIT_FSIZE")
    def test_real_write_failure_restores_the_notebook(self):
        """A real failed write (a file size limit) in a child process."""
        nb  = os.path.join(self.d, "a.ipynb")
        run = os.path.join(self.temps, "run.ipynb")
        log = os.path.join(self.d, "a.ipynb.log")  # not os.devnull: Linux
        with open(nb, "w") as f:                   # cannot fsync it
            json.dump({"cells": [], "metadata": {"v": "old"}}, f)
        with open(run, "w") as f:
            json.dump({"cells": [], "metadata": {"v": "x" * 100000}}, f)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import os, resource, signal, sys\n"
            "sys.path.insert(0, %r)\n"
            "from datau import datau\n"
            "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
            "resource.setrlimit(resource.RLIMIT_FSIZE, (50000, "
            "resource.RLIM_INFINITY))\n"
            "print(datau._notebook(%r, %r, 'a.ipynb', "
            "datau._version(%r), %r))\n" % (root, run, nb, nb, log))
        env = dict(os.environ, TMPDIR=self.temps, TEMP=self.temps,
                   TMP=self.temps)
        out = subprocess.run([sys.executable, "-c", code], text=True,
                             capture_output=True, env=env)
        self.assertIn("it was restored", out.stdout, out.stderr)
        self.assertEqual(json.loads(self.read(nb))["metadata"]["v"], "old")
        self.assertEqual(os.listdir(self.temps), ["run.ipynb"])

    def test_notebook_changed_during_the_run_is_not_overwritten(self):
        self.notebook("a.ipynb", "edit")
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertFalse(a.ok)
        self.assertIn("changed, moved or deleted during the run", a.error)
        meta = json.loads(self.read(a.file))["metadata"]
        self.assertTrue(meta["edited"])
        self.assertNotIn("ran", meta)
        self.assertTrue(os.path.exists(a.command[-3]))

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_read_only_notebook_is_not_changed_by_root(self):
        self.notebook("a.ipynb", "good")
        path = os.path.join(self.d, "a.ipynb")
        os.chmod(path, 0o444)
        self.addCleanup(os.chmod, path, 0o644)
        self.addCleanup(setattr, os, "access", os.access)
        os.access = lambda *args, **kw: True   # as for root
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("read-only", a.error)
        self.assertNotIn("ran", json.loads(self.read(path))["metadata"])

    def test_unreadable_run_is_kept(self):
        self.notebook("a.ipynb", "good")

        def failing(path):
            if path.startswith(self.temps):
                raise PermissionError(13, "Permission denied")
            with open(path, "rb") as f:
                return f.read()

        self.patched("_read", failing)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertIn("could not read the run", a.error)
        self.assertTrue(os.path.exists(a.command[-3]))
        self.assertNotIn("ran", json.loads(self.read(a.file))["metadata"])

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_temp_is_owner_only_and_the_mode_is_kept(self):
        self.notebook("a.ipynb", "good")
        os.chmod(os.path.join(self.d, "a.ipynb"), 0o640)
        (a,) = self.run_all(tools=self.fake_tools())
        self.assertTrue(a.ok, a.error)
        self.assertIn("DSTMODE 600", self.read(a.log))
        self.assertEqual(stat.S_IMODE(os.stat(a.file).st_mode), 0o640)

    @unittest.skipIf(os.name == "nt", "symbolic links and modes")
    def test_links_and_permissions_are_kept(self):
        real = os.path.join(self.tmp, "real.ipynb")
        with open(real, "w") as f:
            json.dump({"cells": [], "metadata": {"mode": "good"}}, f)
        os.chmod(real, 0o600)
        os.symlink(real, os.path.join(self.d, "link.ipynb"))
        self.notebook("hard.ipynb", "good")
        os.link(os.path.join(self.d, "hard.ipynb"),
                os.path.join(self.tmp, "other.ipynb"))
        hard, link = self.run_all(tools=self.fake_tools())  # name order
        self.assertTrue(link.ok and hard.ok, (link.error, hard.error))
        self.assertTrue(os.path.islink(link.file))
        self.assertTrue(json.loads(self.read(real))["metadata"]["ran"])
        self.assertEqual(stat.S_IMODE(os.stat(real).st_mode), 0o600)
        other = json.loads(self.read(os.path.join(self.tmp, "other.ipynb")))
        self.assertTrue(other["metadata"]["ran"])

    def test_read_only_notebook_is_not_changed(self):
        self.notebook("a.ipynb", "good")
        os.chmod(os.path.join(self.d, "a.ipynb"), stat.S_IREAD)
        try:
            (a,) = self.run_all(tools=self.fake_tools())
        finally:
            os.chmod(os.path.join(self.d, "a.ipynb"),
                     stat.S_IREAD | stat.S_IWRITE)
        self.assertFalse(a.ok)
        self.assertIn("read-only", a.error)
        self.assertNotIn("ran", json.loads(self.read(a.file))["metadata"])


class TestStata(Base):

    def test_log_moved_and_command(self):
        self.write("m.v2.do", "print('STATA_RAN')")
        (a,) = self.run_all()
        self.assertTrue(a.ok)
        text = self.read(a.log)
        self.assertIn("STATA LOG", text)
        self.assertIn("STATA_RAN", text)
        self.assertIn("ARGS", text)             # console output kept
        self.assertFalse(os.path.exists(os.path.join(self.d, "m.log")))
        flag = "/e" if os.name == "nt" else "-b"
        path = os.path.join(self.d, "m.v2.do")
        self.assertEqual(a.command[-3:], [flag, "do", '"%s"' % path])
        args = json.loads(text.split("ARGS ", 1)[1].splitlines()[0])
        # Windows: the raw command line, parsed by the C runtime, gives
        # the bare path (Stata itself reads the quotes); Unix: as passed
        self.assertEqual(args[-1], path if os.name == "nt" else
                         '"%s"' % path)

    def test_windows_command_line_keeps_quotes(self):
        exe = r"C:\Program Files\Stata18\StataMP-64.exe"
        cmd = [exe, "/e", "do", r'"C:\a,b\m.do"']
        self.assertEqual(datau.datau._args("stata", cmd, windows=True),
                         r'"C:\Program Files\Stata18\StataMP-64.exe" '
                         r'/e do "C:\a,b\m.do"')
        self.assertEqual(datau.datau._args("stata", cmd, windows=False),
                         cmd)

    def test_stale_log_is_not_taken(self):
        self.write("a.do", "")
        self.write("a.log", "OLD LOG")
        silent = [sys.executable, "-c", "pass"]
        (a,) = self.run_all(tools=dict(self.tools, stata=silent))
        self.assertFalse(a.ok)
        self.assertEqual(a.returncode, 1)
        self.assertIn("Stata wrote no log", a.error)
        self.assertEqual(self.read(os.path.join(self.d, "a.log")),
                         "OLD LOG")

    def test_rewritten_log_with_an_old_time_is_taken(self):
        self.write("a.do", "print('NEW RUN')")
        self.write("a.log", "OLD LOG")
        os.utime(os.path.join(self.d, "a.log"), (100, 100))
        os.environ["FAKE_OLD_MTIME"] = "1"
        try:
            (a,) = self.run_all()
        finally:
            del os.environ["FAKE_OLD_MTIME"]
        self.assertTrue(a.ok, a.error)
        self.assertIn("NEW RUN", self.read(a.log))
        self.assertFalse(os.path.exists(os.path.join(self.d, "a.log")))

    def test_batch_log_preferred_to_a_log_of_the_do_file(self):
        self.write("a.v2.do", "open('a.v2.log', 'w').write('USER LOG')\n"
                              "raise RuntimeError('fails')")
        (a,) = self.run_all()
        self.assertEqual(a.returncode, 198)
        self.assertEqual(self.read(os.path.join(self.d, "a.v2.log")),
                         "USER LOG")
        self.assertIn("STATA LOG", self.read(a.log))

    def test_log_of_the_do_file_is_not_taken_for_a_missing_batch_log(self):
        self.write("a.v2.do", "")
        self.write("a.log", "OLD LOG")
        own = [sys.executable, "-c",
               "open('a.v2.log', 'w').write('USER LOG')"]
        (a,) = self.run_all(tools=dict(self.tools, stata=own))
        self.assertFalse(a.ok)
        self.assertIn("Stata wrote no log", a.error)
        self.assertEqual(self.read(os.path.join(self.d, "a.v2.log")),
                         "USER LOG")
        self.assertNotIn("USER LOG", self.read(a.log))

    def test_no_log_keeps_a_nonzero_exit_status(self):
        self.write("a.do", "")
        (a,) = self.run_all(tools=dict(self.tools, stata=[
            sys.executable, "-c", "raise SystemExit(7)"]))
        self.assertEqual(a.returncode, 7)
        self.assertIn("Stata wrote no log", a.error)

    def test_macro_characters_in_the_folder_are_refused(self):
        sub = os.path.join(self.d, "x$y")
        os.makedirs(sub)
        with open(os.path.join(sub, "a.do"), "w") as f:
            f.write("print('RAN')")
        (a,) = autorun(sub, tools=self.tools)
        self.assertIsNone(a.command)
        self.assertIn("Stata cannot run", a.error)

    @unittest.skipIf(os.name == "nt", "Windows names cannot contain '\"'")
    def test_double_quote_is_refused(self):
        self.write('q"q.do', "print('RAN')")
        (a,) = self.run_all()
        self.assertIn("Stata cannot run", a.error)

    def test_macro_characters_are_refused(self):
        for n in ("a$b.do", "c`d.do"):
            self.write(n, "print('RAN')")
        self.write("e.do", "print('E_RAN')")
        a, c, e = self.run_all()
        for r in (a, c):
            self.assertIsNone(r.command)
            self.assertIsNone(r.returncode)
            self.assertIn("Stata cannot run", r.error)
            self.assertIn("Stata cannot run", self.read(r.log))
        self.assertTrue(e.ok)

    def test_error_code_from_log(self):
        self.write("bad.do", "raise RuntimeError('no such command')")
        self.write("next.do", "print('NEXT')")
        bad, nxt = self.run_all()
        self.assertEqual(bad.returncode, 198)
        self.assertTrue(nxt.ok)

    def test_no_log_written(self):
        self.write("a.do", "")
        silent = [sys.executable, "-c", "pass"]
        (a,) = self.run_all(tools=dict(self.tools, stata=silent))
        self.assertFalse(a.ok)
        self.assertIn("Stata wrote no log", self.read(a.log))


class TestMatlabOctave(Base):

    def test_matlab_first(self):
        self.write("model_1.m", "import os; print('CWD3 ' + os.getcwd())")
        (a,) = self.run_all()
        self.assertEqual(a.tool, "matlab")
        self.assertIn("-batch", a.command)
        self.assertTrue(a.ok)
        self.assertIn("CWD3 " + self.d, self.read(a.log))

    def test_matlab_names_and_p_files_are_checked(self):
        self.write("my model.m", "print('RAN')")
        self.write("shadow.m", "print('RAN')")
        self.write("shadow.p", "")
        a, b = self.run_all()
        self.assertIn("MATLAB cannot run my model.m", a.error)
        self.assertIn("would run shadow.p", b.error)
        self.assertIsNone(a.returncode)
        self.assertIsNone(b.command)

    def test_matlab_name_rule(self):
        for n in ("1model.m", "for.m", "end.m", "a" * 64 + ".m", "ends.m"):
            self.write(n, "print('RAN')")
        res = {os.path.basename(r.file): r for r in self.run_all()}
        for n in ("1model.m", "for.m", "end.m"):
            self.assertIn("MATLAB cannot run", res[n].error)
            self.assertIsNone(res[n].command)
        self.assertTrue(res["a" * 64 + ".m"].ok)   # R2025a: 2048
        self.assertTrue(res["ends.m"].ok)

    def test_octave_runs_any_name(self):
        self.write("o'k my.model.m", "print('OCTAVE_ANY')")
        (a,) = self.run_all(tools=dict(self.tools, matlab=None))
        self.assertTrue(a.ok)
        self.assertIn("OCTAVE_ANY", self.read(a.log))

    def test_octave_when_matlab_disabled(self):
        self.write("my-model.v2.m", "print('OCTAVE_RAN')")
        (a,) = self.run_all(tools=dict(self.tools, matlab=None))
        self.assertEqual(a.tool, "octave")
        self.assertIn("--eval", a.command)
        self.assertIn("OCTAVE_RAN", self.read(a.log))


class TestFindTool(Base):

    def test_override_env_and_unknown(self):
        self.assertEqual(find_tool("julia", {"julia": "/x/julia"}),
                         [os.path.abspath("/x/julia")])
        self.assertIsNone(find_tool("julia", {"julia": None}))
        self.assertIsNone(find_tool("julia", {"julia": ["no-such-a", "b"]}))
        self.assertEqual(find_tool("julia", {"julia": [sys.executable, "b"]}),
                         [os.path.abspath(sys.executable), "b"])
        old = os.environ.get("DATAU_JULIA")
        try:
            os.environ["DATAU_JULIA"] = ""
            self.assertIsNone(find_tool("julia"))
            os.environ["DATAU_JULIA"] = "/y/julia"
            self.assertEqual(find_tool("julia"),
                             [os.path.abspath("/y/julia")])
        finally:
            if old is None:
                os.environ.pop("DATAU_JULIA", None)
            else:
                os.environ["DATAU_JULIA"] = old
        with self.assertRaises(ValueError):
            find_tool("stat")

    def test_install_patterns_are_lists(self):
        for t in TOOLS:
            pats = datau.datau._install_patterns(t)
            self.assertIsInstance(pats, list)
            self.assertTrue(all(isinstance(p, str) for p in pats))


class TestCommandLine(Base):

    def launcher(self):
        """An executable that runs the fake tool (a .bat on Windows)."""
        if os.name == "nt":
            path = os.path.join(self.tmp, "fake.bat")
            text = '@"%s" "%s" %%*\r\n' % tuple(self.fake)
        else:
            path = os.path.join(self.tmp, "fake")
            text = '#!/bin/sh\nexec "%s" "%s" "$@"\n' % tuple(self.fake)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(path, 0o755)
        return path

    def test_exit_codes(self):
        fake = self.launcher()
        self.write("a.jl", "print('X')")
        self.assertEqual(main([self.d, "-t", "julia=" + fake]), 0)
        self.write("b.jl", "import sys; sys.exit(2)")
        self.assertEqual(main([self.d, "-t", "julia=" + fake]), 1)
        self.assertEqual(main([self.d, "-p", "zzz"]), 0)
        self.assertEqual(main(["--list-tools", "-t", "matlab="]), 0)
        with self.assertRaises(SystemExit):
            main([self.d, "-t", "nonsense"])
        with self.assertRaises(SystemExit):
            main([self.d, "-d", "%Y/%m"])

    def test_error_is_printed(self):
        import contextlib
        import io
        self.write("my model.m", "print('X')")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main([self.d, "-t", "matlab=" + self.launcher()])
        self.assertEqual(code, 1)
        self.assertIn("not started", out.getvalue())
        self.assertIn("MATLAB cannot run my model.m", out.getvalue())

    def test_list_tools_says_why_a_named_tool_is_missing(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--list-tools", "-t", "matlab=no-such-matlab-x"])
        self.assertIn("'no-such-matlab-x', which is not in the PATH",
                      out.getvalue())

    def test_removed_log_is_labelled_removed(self):
        import contextlib
        import io
        with open(os.path.join(self.d, "a.ipynb"), "w") as f:
            f.write("{}")
        tempfile.tempdir = os.path.join(self.tmp, "no such folder")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main([self.d, "-l", "0", "-t", "papermill=" + self.launcher()])
        self.assertIn("could not create a temporary notebook",
                      out.getvalue())
        self.assertIn("[log: removed]", out.getvalue())

    def test_output_that_the_encoding_cannot_show(self):
        self.write("\u0159.jl", "print('X')")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = ("import sys; sys.path.insert(0, %r); "
                "from datau.__main__ import main; "
                "sys.exit(main(sys.argv[1:]))" % root)
        env  = dict(os.environ, PYTHONIOENCODING="ascii",
                    PYTHONDONTWRITEBYTECODE="1")
        out  = subprocess.run([sys.executable, "-c", code, self.d, "-t",
                               "julia=" + self.launcher()],
                              capture_output=True, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(b"\\u0159.jl", out.stdout)

    def test_version(self):
        self.assertTrue(datau.__version__)


@unittest.skipUnless(util.find_spec("papermill") and
                     util.find_spec("ipykernel"),
                     "papermill and ipykernel are needed")
class TestNotebook(Base):

    def test_parameters_output_and_log(self):
        cells = [
            {"cell_type": "code", "metadata": {"tags": ["parameters"]},
             "source": "x = 1", "outputs": [], "execution_count": None},
            {"cell_type": "code", "metadata": {},
             "source": "print('NB', x * 2, type(y).__name__, y == 1e-06,"
                       " z == '\\U0001F600')", "outputs": [],
             "execution_count": None},
        ]
        nb = {"cells": cells, "nbformat": 4, "nbformat_minor": 4,
              "metadata": {"kernelspec": {"name": "python3",
                                          "display_name": "Python 3",
                                          "language": "python"}}}
        self.write("-n {b}.ipynb", json.dumps(nb))
        tools = dict(self.tools)
        tools.pop("papermill")
        (a,) = self.run_all(tools=tools, x=21, y=1e-06, z="\U0001F600")
        self.assertTrue(a.ok, self.read(a.log))
        self.assertIn("NB 42 float True True", self.read(a.log))
        self.assertIn("NB 42 float True True", self.read(a.file))  # in place

    def test_names_and_text_are_not_expanded(self):
        g = "Hello $HOME %PATH% $$ %% ~ [1]"
        for name, me in (("r[1].ipynb", "r[1]"), ("r1.ipynb", "r1")):
            cells = [
                {"cell_type": "code", "metadata": {"tags": ["parameters"]},
                 "source": "g = ''", "outputs": [], "execution_count": None},
                {"cell_type": "code", "metadata": {}, "outputs": [],
                 "execution_count": None,
                 "source": "print('I AM %s', 'G_OK' if g == %r else g)"
                           % (me, g)}]
            nb = {"cells": cells, "nbformat": 4, "nbformat_minor": 4,
                  "metadata": {"kernelspec": {"name": "python3",
                                              "display_name": "Python 3",
                                              "language": "python"}}}
            self.write(name, json.dumps(nb))
        tools = dict(self.tools)
        tools.pop("papermill")
        (a,) = self.run_all(tools=tools, pattern=r"r\[", g=g)
        self.assertTrue(a.ok, self.read(a.log))
        self.assertIn("I AM r[1] G_OK", self.read(a.log))
        r1 = json.loads(self.read(os.path.join(self.d, "r1.ipynb")))
        self.assertNotIn("papermill", r1["metadata"])    # not run


@unittest.skipUnless(os.environ.get("DATAU_REAL_TOOLS") == "1",
                     "set DATAU_REAL_TOOLS=1 to run the real tools")
class TestRealTools(Base):
    """Small files with the real tools found on this machine."""

    FILES = {
        "rscript": ("r.R", "cat('REAL_OK\\n')", "stop('REAL_FAIL')"),
        "julia":   ("j.jl", "println(\"REAL_OK\")", "error(\"REAL_FAIL\")"),
        "octave":  ("o.m", "disp('REAL_OK')", "error('REAL_FAIL')"),
        "stata":   ("s.do", "display \"REAL_OK\"", "not_a_command"),
        "matlab":  ("m.m", "disp('REAL_OK')", "error('REAL_FAIL')"),
    }

    def test_real_tools(self):
        self.write("profile.do", "")            # not the user's profile
        for tool, (name, good, bad) in self.FILES.items():
            if tool == "matlab" and \
               os.environ.get("DATAU_REAL_MATLAB") != "1":
                continue
            if not find_tool(tool):
                continue
            with self.subTest(tool=tool):
                tools = {} if tool != "octave" else {"matlab": None}
                if tool == "matlab":
                    tools = {"octave": None}
                stem, ext = os.path.splitext(name)
                self.write(name, good)
                self.write(stem + "_bad" + ext, bad)
                res = autorun(self.d, pattern=stem + r"(_bad)?\.",
                              tools=tools)
                ok, fail = sorted(res, key=lambda r: r.file)
                self.assertTrue(ok.ok, self.read(ok.log))
                self.assertIn("REAL_OK", self.read(ok.log))
                self.assertFalse(fail.ok, self.read(fail.log))

    def test_leading_dash_and_odd_names(self):
        files = {"rscript": ("-r x.R", "cat('ODD_OK\\n')"),
                 "julia":   ("-j x.jl", "println(\"ODD_OK\")"),
                 "octave":  ("-o'k x.v2.m", "disp('ODD_OK')")}
        for tool, (name, code) in files.items():
            if not find_tool(tool):
                continue
            with self.subTest(tool=tool):
                self.write(name, code)
                tools = {"matlab": None} if tool == "octave" else {}
                (r,) = autorun(self.d, pattern=re.escape(name) + "$",
                               tools=tools)
                self.assertTrue(r.ok, self.read(r.log))
                self.assertIn("ODD_OK", self.read(r.log))


if __name__ == "__main__":
    unittest.main(verbosity=2)
