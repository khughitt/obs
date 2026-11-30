# Pi index fixtures

The three native JSONL fixtures come from hq
`7a9ae573d8abf5385cac94acdb2ff3ca77c2a072:tools/fixtures/session-logs/pi/`.
`session.jsonl` and `fork.jsonl` are synthetic. The test replaces the fork's
example parent path with a temporary fixture path. `sanitized-observed.jsonl`
preserves native usage from a saved Pi session and contains synthetic identity,
timestamp and cwd. See hq's fixture catalogue at the same commit for provenance.

`responses.jsonl` contains selected normalized assistant and auxiliary usage
events from the pinned decoder's index stream over `session.jsonl`. The
consumer tests check these facts and also run the native files through the pin.
