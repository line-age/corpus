# Fixtures

Identifier lists for real runs against Internet Archive. Identifiers only: nothing here is
copied from the scans or OCR (L-0009 keeps fixtures public and synthetic).

- `pgj-sample-15.txt`: a 15-issue Pipeline & Gas Journal sample for human review, inside the
  1920-1961 window: three or four issues per decade, both ends of the window, and both license
  lanes (1920-1928 confirmed, 1929 onwards to verify). It keeps two annual indexes, one
  *American Gas Merchandising* issue and an issue with few printed page numbers.

- `ogj-1929-1931.txt`: every *Oil & Gas Journal* item dated 1929-1931 (157 issues and 7
  annual indexes, about 25,000 leaves), the window cite's first tests need (issue #31). It
  includes `sim_oil-gas-journal_1929-10-03_28_20`, the source cite matched by hand to
  section 876.

Run them with `corpus-ingest run -c <collection> --ids fixtures/<file>`, for example
`corpus-ingest run -c pub_oil-gas-journal --ids fixtures/ogj-1929-1931.txt`.
