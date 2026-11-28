# Changelog

Versions are the version of dateparser that flashdate is built from, followed by
the number of the flashdate release on top of it.

## 1.5.1.2

Built from the same dateparser commit, `ce8c4390`. Results are unchanged.

- The first calls of a process are faster. The patterns of a language are now
  compiled when that language first reads a date string, not for every
  language at once. The first string that no language reads takes about a
  quarter of the time it took in 1.5.1.1, and about a third of the time it
  takes in dateparser.
  See "First calls" in the README.
- Two first calls are still slower than in dateparser: `search_dates` without
  `languages` (about 1.3 times as long) and the first English string outside
  the fast paths (about 1.3 times).
- Less memory. A process that has read a string that no language reads keeps
  about 23 MB, where dateparser and 1.5.1.1 keep about 42 MB. When dates in
  every language go through one process, flashdate keeps about 9 MB more than
  dateparser, down from 13 MB.
- `bench/start.py` measures the first calls, and the Benchmark workflow runs it.

## 1.5.1.1

First release. Built from dateparser at `ce8c4390`: version
1.5.1 and the fixes merged after it.

- ISO 8601 dates and timestamps, numeric dates with a four-digit year, dates with
  English month names, and dates with month names in French, Spanish, German,
  Italian, Portuguese and Russian are read without language detection, more
  than 100 times faster: in a few microseconds instead of several hundred.
- English relative dates such as "3 days ago" and "in 2 weeks" are read 8 to
  10 times faster.
- Everything else is 2 to 5 times faster, and text that is not a date about
  17 times: time zones are searched once per string, locales are skipped by the
  letters and words of the string, and known words are matched with a prefix
  tree.
- Memory is that of dateparser to within 1 MB, or less, except when dates in
  every language go through one process: then flashdate keeps about 13 MB more
  (68 MB against 55). Reducing this is planned for the next release. See "How
  much memory" in the README.
- Results are those of dateparser. See `verification/README.md`.
