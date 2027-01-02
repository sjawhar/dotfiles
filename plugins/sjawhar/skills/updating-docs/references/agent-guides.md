# An agent guide (AGENTS.md, CLAUDE.md)

- Root guide: at most 150 lines and 10 KB (10,240 bytes). Package guide (`<dir>/AGENTS.md`): at most 80 lines and 6 KB (6,144 bytes). Check with `wc -l -c`. Shorter is better: a package with nothing non-obvious gets a five-line guide or none.
- Shape: one to three lines on what the package is and who uses it; the exact commands to build, test (one test too), lint and run, each checked; the non-obvious conventions and traps; links to docs pages for depth. Plain lists and short lines; no table of every file, no API reference, no release history.
- The root guide holds repository-wide facts and links each package guide; it does not restate a package's details.
- Before you rename a heading or a guide, `git grep` for it: code comments cite guide headings and paths by name.
