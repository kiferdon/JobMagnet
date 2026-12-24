"""Synthetic authoritative DNS for the isolated renderer harness (UDP, A only).

Usage: dns.py BIND PUBLIC BADCERT PRIVATE GATEWAY. Names model public, private,
mixed and rebinding answers; every query is logged as one JSON line.
"""

import json
import socket
import struct
import sys

BIND, PUBLIC, BADCERT, PRIVATE, GATEWAY = sys.argv[1:6]
TABLE = {
    "jobs.example": [PUBLIC],
    "cdn.example": [PUBLIC],
    "attack.example": [PUBLIC],
    "slow.example": [PUBLIC],
    "badcert.example": [BADCERT],
    "private.example": [PRIVATE],
    "mixed.example": [PUBLIC, PRIVATE],
    "loopback.example": ["127.0.0.1"],
    "meta.example": ["169.254.169.254"],
    "proxyself.example": [GATEWAY],
}
COUNTS = {}


def log(**fields):
    print(json.dumps({"svc": "dns", **fields}), flush=True)


def name_at(data, offset):
    labels = []
    while data[offset]:
        length = data[offset]
        labels.append(data[offset + 1 : offset + 1 + length].decode("ascii", "replace"))
        offset += 1 + length
    return ".".join(labels).lower(), offset + 1


def answer(name, qtype):
    if name == "rebind.example":
        COUNTS[name] = COUNTS.get(name, 0) + (qtype == 1)
        return [PUBLIC if COUNTS[name] % 2 else PRIVATE] if qtype == 1 else []
    if name not in TABLE:
        return None
    return TABLE[name] if qtype == 1 else []


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((BIND, 53))
    log(event="listening")
    while True:
        data, peer = sock.recvfrom(2048)
        try:
            ident = struct.unpack("!H", data[:2])[0]
            name, offset = name_at(data, 12)
            qtype = struct.unpack("!H", data[offset : offset + 2])[0]
            addresses = answer(name, qtype)
            rcode = 3 if addresses is None else 0
            addresses = addresses or []
            header = struct.pack("!HHHHHH", ident, 0x8400 | rcode, 1, len(addresses), 0, 0)
            body = b"".join(
                b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 0, 4) + socket.inet_aton(a)
                for a in addresses
            )
            sock.sendto(header + data[12 : offset + 4] + body, peer)
            log(event="query", peer=peer[0], name=name, qtype=qtype, answers=addresses)
        except Exception as error:  # malformed probes are logged, never fatal
            log(event="error", peer=peer[0], error=type(error).__name__)


if __name__ == "__main__":
    main()
