"""Dump the byte counters of netwho's nft sets straight from the kernel (netlink), keyed by cgroup id. STANDALONE: stdlib only, run as root
(`sudo -n python3 netwho_dump.py <table> <set> ...`), prints {"set": {"<cgroup id>": bytes}} as JSON.

Why not `nft -j list table`: nft turns every element's cgroup id into a path by walking /sys/fs/cgroup again for each element, 1.2 s of system
time for 100 elements on the server (475 000 stat calls, 19-11 / 20-11 measured by strace -c). This reads the ids and counters and leaves the path
to the caller (a cgroup's id is its directory's inode number), 15 ms.

The message: NFT_MSG_GETSETELEM (subsystem 10, type 13) with NLM_F_DUMP, family inet, attributes TABLE and SET; the answer is NEWSETELEM messages
whose ELEMENTS list holds, per element, KEY (a nested DATA_VALUE, the 8-byte id in host order) and a counter expression (EXPR, or a list of them in
EXPRESSIONS) with BYTES and PACKETS as big-endian u64."""
import json
import socket
import struct
import sys

NETLINK_NETFILTER = 12
NFNL_SUBSYS_NFTABLES = 10
NFT_MSG_NEWSETELEM, NFT_MSG_GETSETELEM = 12, 13
NLM_F_REQUEST, NLM_F_DUMP = 1, 0x300
NLMSG_ERROR, NLMSG_DONE = 2, 3
NFPROTO_INET = 1
NFTA_SET_ELEM_LIST_TABLE, NFTA_SET_ELEM_LIST_SET, NFTA_SET_ELEM_LIST_ELEMENTS = 1, 2, 3
NFTA_LIST_ELEM = 1
NFTA_SET_ELEM_KEY, NFTA_SET_ELEM_EXPR, NFTA_SET_ELEM_EXPRESSIONS = 1, 7, 11
NFTA_DATA_VALUE = 1
NFTA_EXPR_NAME, NFTA_EXPR_DATA = 1, 2
NFTA_COUNTER_BYTES = 1
NLA_TYPE_MASK = 0x3FFF


def attr(t, payload):
    n = 4 + len(payload)
    return struct.pack("=HH", n, t) + payload + b"\0" * (-n % 4)


def attrs(buf):
    """(type, payload) of each attribute in buf."""
    i, out = 0, []
    while i + 4 <= len(buf):
        n, t = struct.unpack_from("=HH", buf, i)
        if n < 4:
            break
        out.append((t & NLA_TYPE_MASK, buf[i + 4:i + n]))
        i += (n + 3) & ~3
    return out


def counter_bytes(expr):
    """The byte count of a counter expression (name + data), or None."""
    name, data = None, b""
    for t, p in attrs(expr):
        if t == NFTA_EXPR_NAME:
            name = p.rstrip(b"\0")
        elif t == NFTA_EXPR_DATA:
            data = p
    if name != b"counter":
        return None
    for t, p in attrs(data):
        if t == NFTA_COUNTER_BYTES and len(p) == 8:
            return struct.unpack(">Q", p)[0]
    return None


def element(buf):
    key = b = None
    for t, p in attrs(buf):
        if t == NFTA_SET_ELEM_KEY:
            for tt, pp in attrs(p):
                if tt == NFTA_DATA_VALUE and len(pp) == 8:
                    key = struct.unpack("=Q", pp)[0]
        elif t == NFTA_SET_ELEM_EXPR:
            b = counter_bytes(p)
        elif t == NFTA_SET_ELEM_EXPRESSIONS and b is None:
            for tt, pp in attrs(p):
                b = counter_bytes(pp) if b is None else b
    return key, b


def dump(table, name, sock):
    """{cgroup id: bytes} for one set."""
    body = struct.pack("=BBH", NFPROTO_INET, 0, 0) + attr(NFTA_SET_ELEM_LIST_TABLE, table.encode() + b"\0") + attr(NFTA_SET_ELEM_LIST_SET, name.encode() + b"\0")
    mtype = (NFNL_SUBSYS_NFTABLES << 8) | NFT_MSG_GETSETELEM
    sock.send(struct.pack("=IHHII", 16 + len(body), mtype, NLM_F_REQUEST | NLM_F_DUMP, 1, 0) + body)
    out, done = {}, False
    while not done:
        data = sock.recv(1 << 20)
        i = 0
        while i + 16 <= len(data):
            n, t, _, _, _ = struct.unpack_from("=IHHII", data, i)
            if n < 16:
                return out
            if t == NLMSG_DONE:
                done = True
                break
            if t == NLMSG_ERROR:
                err = struct.unpack_from("=i", data, i + 16)[0]
                if err:
                    raise OSError(-err, "netlink error")
                done = True
                break
            if t & 0xFF == NFT_MSG_NEWSETELEM:
                for at, ap in attrs(data[i + 20:i + n]):
                    if at == NFTA_SET_ELEM_LIST_ELEMENTS:
                        for et, ep in attrs(ap):
                            if et == NFTA_LIST_ELEM:
                                k, b = element(ep)
                                if k is not None and b is not None:
                                    out[k] = b
            i += (n + 3) & ~3
    return out


def main(argv):
    if len(argv) < 2:
        print("usage: netwho_dump.py <table> <set>...", file=sys.stderr)
        return 2
    s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_NETFILTER)
    try:
        s.bind((0, 0))
        res = {n: {str(k): v for k, v in dump(argv[0], n, s).items()} for n in argv[1:]}
    except OSError as e:
        print(json.dumps({"error": str(e), "errno": e.errno}))
        return 1
    finally:
        s.close()
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
