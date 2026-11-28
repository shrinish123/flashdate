"""Time the first calls of flashdate against dateparser.

What a library does once, such as loading a language and compiling its
patterns, is paid by the first calls of a process. Each sample here is a new
process that imports the library and makes the calls of one case, and the
libraries take turns, so that a busy moment of the machine does not fall on
one of them. The median of the samples is reported with the fastest and the
slowest, in milliseconds.

Usage, in an environment with flashdate and dateparser::

    python bench/start.py

``--tree before=DIRECTORY`` also times the flashdate package found in that
directory, e.g. an earlier release, under that label. ``--strings FILE`` gives
the strings of the last case, as a JSON list or an object with one under
"strings". With ``--markdown`` it prints a table.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import random
import statistics
import subprocess
import sys
import time
from datetime import date, datetime
from datetime import time as time_of_day
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

SAMPLES = 15
SENTENCE = "The meeting is on March 5, 2024 at noon."
# Strings as a scraper of web pages sends them: a few languages, no language
# given, and some that are not dates.
STRINGS = [
    "Publicat, 20 septembrie 2020 16:20",
    "Rio Branco, 22 de novembro de 2020. 18:20",
    "Miércoles, 15 de Abril de 2020",
    "/ jueves 2 de abril de 2020",
    "21. lipnja, 2020",
    "20. lipnja, 2020",
    "All rights reserved 2020. Powered by",
    "الأربعاء، 07 أكتوبر 2020 - 12:09 م",
    "8.Dezember 2010 um 09:43 · Rezepte · 6",
    "Musterstraße 20b 80335",
    "15 avril, 2 et 6 Mai 19",
    "4. 2. 2022.",
    "22 Sep,2021 1632hrs IST",
    "26 | 01 | 2022",
    "Jan 04 09:34 2021",
    "Presseinfo 46/2023",
]
# The settings of htmldate, a library that sends such strings.
SETTINGS = {
    "NORMALIZE": True,
    "PARSERS": ["custom-formats", "absolute-time"],
    "PREFER_DATES_FROM": "past",
    "PREFER_LOCALE_DATE_ORDER": True,
    "RELATIVE_BASE": datetime.combine(date(2026, 1, 1), time_of_day.max),
    "RETURN_AS_TIMEZONE_AWARE": False,
    "STRICT_PARSING": True,
}


def parse(string: str, **arguments: Any) -> Callable[[Any, list[str]], Any]:
    return lambda library, _: library.parse(string, **arguments)


def search(**arguments: Any) -> Callable[[Any, list[str]], Any]:
    def call(library: Any, _: list[str]) -> Any:
        module = importlib.import_module(f"{library.__name__}.search")
        return module.search_dates(SENTENCE, **arguments)

    return call


def sequence(library: Any, strings: list[str]) -> Any:
    parser = library.DateDataParser(settings=SETTINGS)
    return [str(parser.get_date_data(string)["date_obj"]) for string in strings]


# The label of each case and its calls, given the library.
CASES: list[tuple[str, Callable[[Any, list[str]], Any] | None]] = [
    ("Only the import", None),
    ("`2024-03-05`", parse("2024-03-05")),
    ("`March 5, 2024`", parse("March 5, 2024")),
    ("`March 5, 2024`, English given", parse("March 5, 2024", languages=["en"])),
    ("`Tuesday 5 March 24 at 10:15`", parse("Tuesday 5 March 24 at 10:15")),
    (
        "`Tuesday 5 March 24 at 10:15`, English given",
        parse("Tuesday 5 March 24 at 10:15", languages=["en"]),
    ),
    ("`3 days ago`", parse("3 days ago")),
    ("`le 5 mars 2024`", parse("le 5 mars 2024")),
    ("`Miércoles, 15 de Abril de 2020`", parse("Miércoles, 15 de Abril de 2020")),
    ("`20 septembrie 2020 16:20`", parse("20 septembrie 2020 16:20")),
    ("Text that is not a date", parse("hello world, nothing here")),
    ("`search_dates` on a sentence, English given", search(languages=["en"])),
    ("`search_dates` on a sentence", search()),
    ("Strings of web pages, one after the other", sequence),
]


def measure_here(name: str, case: int, strings: list[str]) -> None:
    """Import the library and make the calls of the case, and print the
    milliseconds of the import and of the calls, with what they returned."""
    start = time.perf_counter()
    library = importlib.import_module(name)
    imported = time.perf_counter()
    calls = CASES[case][1]
    result = None if calls is None else calls(library, strings)
    end = time.perf_counter()
    print(
        json.dumps(
            {
                "import": (imported - start) * 1e3,
                "calls": (end - imported) * 1e3,
                "result": repr(result),
                "file": library.__file__,
            }
        )
    )


def sample(name: str, tree: str | None, case: int, strings: str | None) -> Any:
    """Return what a new process measures for that library and case."""
    command = [sys.executable, __file__, "--measure", name, "--case", str(case)]
    if strings:
        command += ["--strings", strings]
    environment = dict(os.environ)
    if tree:
        paths = [tree, environment.get("PYTHONPATH", "")]
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, paths))
    out = subprocess.run(
        command, env=environment, capture_output=True, text=True, check=True
    )
    measured = json.loads(out.stdout)
    if tree and not Path(measured["file"]).resolve().is_relative_to(
        Path(tree).resolve()
    ):
        raise SystemExit(f"{name} was not imported from {tree}.")
    return measured


def shown(values: list[float]) -> str:
    return f"{statistics.median(values):.1f} ({min(values):.1f}-{max(values):.1f})"


def main() -> None:
    parser = argparse.ArgumentParser(description="First calls of flashdate.")
    parser.add_argument("--samples", type=int, default=SAMPLES)
    parser.add_argument("--tree", action="append", default=[], metavar="LABEL=DIR")
    parser.add_argument("--strings", help="a JSON file with the strings to parse")
    parser.add_argument("--markdown", action="store_true", help="print a table")
    parser.add_argument("--measure", help=argparse.SUPPRESS)
    parser.add_argument("--case", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.measure:
        strings = STRINGS
        if args.strings:
            loaded = json.loads(Path(args.strings).read_text(encoding="utf-8"))
            strings = loaded["strings"] if isinstance(loaded, dict) else loaded
        measure_here(args.measure, args.case, strings)
        return
    libraries: list[tuple[str, str, str | None]] = [
        ("dateparser", "dateparser", None),
        ("flashdate", "flashdate", None),
    ]
    for item in args.tree:
        label, _, directory = item.partition("=")
        libraries.insert(-1, (label, "flashdate", directory))
    order = random.Random(5)
    rows = []
    for case, (label, _) in enumerate(CASES):
        measured: dict[str, list[Any]] = {name: [] for name, _, _ in libraries}
        # Once before the samples, for the byte code to be on disk.
        for round_ in range(args.samples + 1):
            turn = list(libraries)
            order.shuffle(turn)
            for name, module, tree in turn:
                one = sample(module, tree, case, args.strings)
                if round_:
                    measured[name].append(one)
        key = "import" if not case else "calls"
        cells = [
            shown([one[key] for one in measured[name]]) for name, _, _ in libraries
        ]
        # A date relative to the moment of the call differs between processes.
        same = len({one["result"] for ones in measured.values() for one in ones}) == 1
        rows.append((label, cells, same))
        if not args.markdown:
            print(f"{label[:44]:44}" + "".join(f"{cell:>26}" for cell in cells))
    names = [name for name, _, _ in libraries]
    where = (
        f"{platform.python_implementation()} {platform.python_version()} on "
        f"{platform.system()} {platform.machine()}"
    )
    note = (
        f"milliseconds of the first call or calls in a new process, after the "
        f"import: median (fastest-slowest) of {args.samples} processes"
    )
    if not args.markdown:
        print(f"columns: {', '.join(names)}; {where}; {note}")
    else:
        print(f"{where}, {note}.\n")
        print("| First in a new process | " + " | ".join(names) + " |")
        print("| --- |" + " ---: |" * len(names))
        for label, cells, _ in rows:
            print(f"| {label} | " + " | ".join(cells) + " |")
    differing = [label for label, _, same in rows if not same and "ago" not in label]
    if differing:
        raise SystemExit(f"The libraries returned different results: {differing}")


if __name__ == "__main__":
    main()
