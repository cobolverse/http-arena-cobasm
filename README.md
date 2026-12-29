# http-arena-cobasm

An entry for the [HTTP Arena](https://http-arena.com) December Hackathon, built with
**cobasm**, a COBOL compiler that writes x86-64 assembly. Private until the hackathon's
results are out.

The server is an HTCPCP ([RFC 2324](https://www.rfc-editor.org/rfc/rfc2324)) coffee pot on
port 8080, written in COBOL: [`pot.cbl`](pot.cbl), the cobolverse pot. It accepts one
connection per listener event (the others take up to four), as pot-cobol does.

## Server settings (departures from the defaults)

- **One process per allowed CPU, pinned.** The first process reads its affinity mask
  (`sched_getaffinity`), forks one worker per further CPU, and each worker pins itself to one
  CPU of that mask (`sched_setaffinity`), so workers don't move between cores.
- **Per-worker listener.** Each worker binds its own `0.0.0.0:8080` socket with
  `SO_REUSEADDR`, `SO_REUSEPORT`, `TCP_NODELAY` and `TCP_DEFER_ACCEPT` (1 second), backlog
  65535, so the kernel spreads connections over the workers and wakes a listener once a
  request has arrived.
- **First read before epoll.** A new connection is read and answered at once, then added to
  the worker's level-triggered epoll set. A socket epoll reports as errored or hung up is
  closed without a read.
- **Every answer computed per request.** Status line, headers, `Content-Length` and body are
  built for each request from its own bytes; the 406 menu is joined for each answer.

## Status

Builds and passes every hackathon check (437 of 437 locally). Its answers match the GnuCOBOL
3.2 build byte for byte: 2,010 in CI, and 22,060 over six seeds when tested by hand.

## How it is built

`pot.cbl` → `cobasm.py` → x86-64 assembly → `as` and `ld` → one 33 KB static binary with no
C library, copied into an empty (`scratch`) image of about 55 KB. Every `CALL` of a C library
function in `pot.cbl` (`socket`, `recv`, `epoll_wait`, `fork`, ...) is compiled straight to
the Linux system call.

`cobasm.py` is a copy of the compiler from `cobolverse/cobasm` (commit `d914d29`), kept here
so the image builds on its own, with one addition: `sched_setaffinity` in its table of system
calls. It is built without `--epoll-spin`: on the bench host every
CPU is busy, and polling epoll before sleeping only spent CPU there.

## Checks

`.github/workflows/ci.yml` runs on every push:

1. builds the GnuCOBOL 3.2 reference (`reference/Dockerfile`) and runs the hackathon's own
   validator (`tests/htcpcp.py`, vendored from HttpArena) against it;
2. builds this entry (`Dockerfile`) and runs the same validator;
3. sends both pots the same 2,010 requests (`tests/record.py`, some pipelined) and 110 odd
   connections (`tests/edge.py`: split, pipelined and broken requests), and diffs the answers
   byte for byte;
4. times both with wrk for 10 seconds (`tests/bench.sh`), a rough comparison on a shared
   4-CPU runner, shown in the run's summary.

Locally: `tests/check.sh Dockerfile pot-entry entry.txt` (needs Docker and Python 3).

## Speed

Measured on one 4-CPU VM with wrk on Dec 20, 2026 (details and caveats in cobasm's README),
requests per second:

| setup | this entry | cobol2rust | GnuCOBOL 3.2 |
|---|---:|---:|---:|
| server on 1 CPU, wrk on 3 | 198,000 | 168,000 | 150,000 |
| same, a new connection every 25 requests | 106,000 | 92,000 | 84,000 |
| same, 16 requests per write | 1,981,000 | 862,000 | 790,000 |
| server on 2 CPUs, wrk on the other 2 | 361,000 | 321,000 | 328,000 |

## Submitting

Not submitted. The hackathon takes a folder `frameworks/<name>/` in a pull request to
[http-arena/HttpArena](https://github.com/http-arena/HttpArena) with this `Dockerfile`,
`pot.cbl` and [`meta.json`](meta.json), before 2026-12-31 18:00 UTC. A pull request is
public; to keep the code private until the results, the rules allow a Dockerfile that is one
`FROM` line naming a public image pinned by digest, with the source made public by
2027-01-01.

## Submitting to HTTP Arena

`arena/pot-cobasm/` is the folder that goes into a fork of HttpArena as
`frameworks/pot-cobasm/`: `meta.json` and a one-line `Dockerfile` that starts `FROM` the
published image pinned by digest, so the source stays private until the results.

1. Run this workflow by hand (Actions, ci, Run workflow) with **publish** ticked. It pushes
   `ghcr.io/cobolverse/pot-cobasm:hackathon` and prints its digest in the run's summary.
2. Make the package public (it starts private, like this repository), so the bench host can pull it.
3. Put the digest in `arena/pot-cobasm/Dockerfile`, copy the folder to the fork as
   `frameworks/pot-cobasm/`, push a branch, open the pull request with *Allow edits from
   maintainers* ticked, and comment `/benchmark -f pot-cobasm`.
4. Make this repository and `cobolverse/cobasm` public, and link them in the pull request,
   before the results on Jan 1, or the entry isn't ranked.
