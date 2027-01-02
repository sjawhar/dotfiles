# Writing to the ledger

- The ledger's three tables and their header columns:
  - Sessions: `session | harness | machine | title | last interview (UTC) | last line | notes`
  - Lessons: `id | kind | lesson | seen | evidence | verdict | home | status`
  - Leads: `received | source | issue | text | status`
- Edit in place with `dispatch artifact edit`. Never upload a replacement.
- Add a row with an `insert` op whose `after` is text quoted from a cell of the target table (for example a header cell), and one body row in `markdown` (`dispatch artifact edit --help` gives the op's keys).
- An anchor on `block:<table-id>` makes a paragraph, not a row.
- Remove a row with `delete_row` and the ids `dispatch read` lists for the table's blocks. Row 0 is the header and row 1 is the blank row each table starts with, so data rows start at row 2.
- Dispatch caps the size of a markdown document (`dispatch limit list` prints the cap). On each wake, before your first edit, read the ledger once into a file in a fresh `mktemp -d` directory and count its bytes with `wc -c`. A failed read or a count of 0 is unknown, not small: make no edit until a read succeeds. When it prints more than 900,000, move its settled rows to the INFRA document `librarian-ledger-archive-md`, so the next wake's rows still fit: append them there first, then remove them from the ledger. Lesson ids continue across both documents, so search both before you add or match a lesson; until you write a Lessons row, search that file for the ledger's rows instead of reading it again.
- A settled row is a Lessons row whose `status` starts with `dropped`, `written`, `fixed`, `landed`, `merged`, `recorded`, `withdrawn`, `closed`, `rejected`, `reverted`, `done`, `replied`, `acted on`, `nothing added` or `live`, or a Leads row whose `status` starts with neither `open` nor `held`. A new Leads row's `status` is `open`.
- In a cell, escape a lone `*` or a `_` that is not between two letters, and write no bold. Dispatch's round trip otherwise turns the text between two of them into emphasis.
