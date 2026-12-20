# pot.cbl -> cobasm (COBOL to x86-64 assembly) -> as + ld -> one static binary
# with no C library, run from an empty image
FROM ubuntu:26.04 AS build
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 binutils \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY cobasm.py pot.cbl ./
RUN python3 cobasm.py pot.cbl --epoll-spin 256 -o pot

FROM scratch
COPY --from=build /src/pot /pot
EXPOSE 8080
CMD ["/pot"]
