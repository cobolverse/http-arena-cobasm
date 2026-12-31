# pot.cbl -> cobasm (COBOL to x86-64 assembly) -> as + ld -> one static binary
# with no C library, run from an empty image
FROM ubuntu:26.04 AS build
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 binutils \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY cobasm.py pot.cbl ./
COPY tests/compiler-opt.cbl tests/compiler-opt.expected ./
RUN python3 cobasm.py compiler-opt.cbl -o opt-default \
 && python3 cobasm.py --dense-evaluate --inline-leaves --inline-single-use compiler-opt.cbl -o opt-tuned \
 && ./opt-default > default.actual && ./opt-tuned > tuned.actual \
 && cmp compiler-opt.expected default.actual && cmp compiler-opt.expected tuned.actual \
 && python3 cobasm.py --dense-evaluate --inline-leaves --inline-single-use pot.cbl -o pot

FROM scratch
COPY --from=build /src/pot /pot
EXPOSE 8080
CMD ["/pot"]
