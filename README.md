# http-arena-cobasm

An entry for the [HTTP Arena](https://http-arena.com) December Hackathon, built with
**cobasm**, a COBOL compiler that writes x86-64 assembly. Private until the hackathon's
results are out.

The server is an HTCPCP ([RFC 2324](https://www.rfc-editor.org/rfc/rfc2324)) coffee pot on
port 8080, written in COBOL: [`pot.cbl`](pot.cbl), adapted from the portable cobolverse server for the native cobasm target. It accepts one
connection per listener event and keeps the deferred-accept path.

The deferred-accept experiment sets Linux `TCP_DEFER_ACCEPT` to one second on the
listener. Each newly accepted socket is registered with epoll before a nonblocking
read attempt, letting each request follow the same parser and response builder without
waiting for another event when incoming data is already available. The option is a
socket scheduling policy, not a request-specific fast path; a failed option call
falls back to ordinary listener behavior. No answer or request parse is cached.

## Status

Builds and passes every hackathon check (437 of 437 locally). Its answers match the GnuCOBOL
3.2 build byte for byte: 2,010 in CI, and 22,060 over six seeds when tested by hand.

## How it is built

`pot.cbl` → `cobasm.py` → x86-64 assembly → `as` and `ld` → one 33 KB static binary with no
C library, copied into an empty (`scratch`) image of about 55 KB. Every `CALL` of a C library
function in `pot.cbl` (`socket`, `recv`, `epoll_wait`, `fork`, ...) is compiled straight to
the Linux system call.

`cobasm.py` is a copy of the compiler from `cobolverse/cobasm` (commit `d914d29`), kept here
so the image builds on its own. It is built with `--dense-evaluate --inline-leaves --inline-single-use` and without `--epoll-spin`: on the bench host every
CPU is busy, and polling epoll before sleeping only spent CPU there.

## Compiler and response-path experiment

- `--dense-evaluate` lowers dense, disjoint integer literal WHEN cases to a bounded jump table. Other EVALUATE statements retain ordered checks.
- `--inline-leaves` expands small leaf PERFORM-once paragraphs at AST level, without external calls, paragraph exits, or recursion; it enables more register allocation around the inlined code.
- `--inline-single-use` expands bounded nonrecursive PERFORM-once paragraphs at a single source call site. A dedicated inline scope preserves EXIT PARAGRAPH and EXIT PERFORM; register allocation may keep counters live across the inlined code. It leaves external CALLs and STOP RUN out of line and retains the original paragraph for fall-through.
- The per-descriptor retained-input lengths are in a compact binary table separate from the larger partial-data buffer table, avoiding wide-stride address arithmetic on every receive. No per-request state is cached between unrelated connections.
- The protocol parser uses exact length-dispatched comparisons for every RFC menu name and all 23 URI schemes. It uses native binary multiply/add for content length and q-value arithmetic instead of repeated addition. Neither parsing nor responses are cached.
- While parsing each request, positive additions contribute to that request's output length; the existing stable sort is retained. Every 200/406/418/400 is serialized directly into the send buffer from protocol constants and parsed fields. The 406 length is summed anew and each separate name and separator is written anew.
- The Dockerfile first compares the compiler's default and optimized builds of a generic EVALUATE/PERFORM regression against the expected output. The full protocol and differential suites then validate the published server in CI.
- Local experiments (not official HttpArena results) found substantially lower parser CPU time and higher 16-request-pipeline throughput. These are different loads on a shared host and do not predict official RPS.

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
