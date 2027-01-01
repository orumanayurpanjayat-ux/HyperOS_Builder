#!/usr/bin/env python3
"""Rebuild super.img from the stock layout and make an Odin tar.
usage: samsung_pack.py <stock_dir> <built_dir> <out.tar>
Partitions found in <built_dir> replace stock ones; the rest are kept. Also adds
a vbmeta.img with verity and verification disabled."""
import hashlib, os, struct, subprocess, sys, tarfile

BUILT = ("system", "system_ext", "product", "vendor", "odm")
BLK = 4096

def die(m): sys.exit("ERROR: " + m)
def sha(b): return hashlib.sha256(b).digest()
def base(n): return n[:-2] if n.endswith(("_a", "_b")) else n

def build_meta(head, sizes):
    """Return (metadata blob, [(name, start_byte, size)], device size)."""
    gmax_meta, slots = struct.unpack_from("<II", head, 4096 + 40)
    meta = head[12288:12288 + gmax_meta]
    hsize = struct.unpack_from("<I", meta, 8)[0]
    d = [struct.unpack_from("<III", meta, 80 + 12 * i) for i in range(4)]
    rows = lambda i: [bytearray(meta[hsize + d[i][0] + k * d[i][2]:
                      hsize + d[i][0] + (k + 1) * d[i][2]]) for k in range(d[i][1])]
    parts, groups, devs = rows(0), rows(2), rows(3)
    if len(devs) != 1: die("multi-device super is unsupported")
    first, align = struct.unpack_from("<QI", devs[0], 0)
    devsize = struct.unpack_from("<Q", devs[0], 16)[0]
    align = max(align, BLK)
    cur, extents, layout, used = first * 512, [], [], {}
    for p in parts:
        name = p[:36].rstrip(b"\0").decode()
        size = sizes.get(name, 0)
        grp = struct.unpack_from("<I", p, 48)[0]
        if not size:
            struct.pack_into("<II", p, 40, 0, 0); continue
        size += -size % BLK
        cur += -cur % align
        struct.pack_into("<II", p, 40, len(extents), 1)
        extents.append(struct.pack("<QIQI", size // 512, 0, cur // 512, 0))
        layout.append((name, cur, size))
        used[grp] = used.get(grp, 0) + size
        cur += size
    for g, total in used.items():
        cap = struct.unpack_from("<Q", groups[g], 40)[0]
        if cap and total > cap:
            die("group over limit: %d > %d bytes; debloat product/system_ext" % (total, cap))
    if cur > devsize: die("images do not fit in super (%d > %d)" % (cur, devsize))
    tables, desc = b"", []
    for i, r in enumerate((parts, extents, groups, devs, None, None)):
        if r is None: break
        desc.append((len(tables), len(r), 24 if i == 1 else d[i][2]))
        tables += b"".join(bytes(x) for x in r)
    hdr = bytearray(meta[:hsize])
    struct.pack_into("<I", hdr, 44, len(tables))
    hdr[48:80] = sha(tables)
    for i, x in enumerate(desc): struct.pack_into("<III", hdr, 80 + 12 * i, *x)
    hdr[12:44] = bytes(32)
    hdr[12:44] = sha(bytes(hdr))
    blob = bytes(hdr) + tables
    if len(blob) > gmax_meta: die("metadata too large")
    return blob.ljust(gmax_meta, b"\0"), layout, devsize, slots

def write_sparse(out, head, blob, slots, layout, files, devsize):
    # reserved 4K, geometry x2, then primary and backup copies for every slot
    front = bytes(BLK) + head[BLK:12288] + blob * (slots * 2)
    front += bytes(-len(front) % BLK)
    if layout and layout[0][1] < len(front): die("metadata overlaps first partition")
    chunks = 0
    with open(out, "wb") as o:
        o.write(bytes(28))
        def chunk(typ, nblk, data=b""):
            nonlocal chunks
            o.write(struct.pack("<HHII", typ, 0, nblk, 12 + len(data)) + data)
            chunks += 1
        def raw(data): chunk(0xCAC1, len(data) // BLK, data)
        def skip(upto):
            nonlocal pos
            if upto > pos: chunk(0xCAC3, (upto - pos) // BLK)
            pos = upto
        raw(front); pos = len(front)
        for name, start, size in layout:
            skip(start)
            with open(files[name], "rb") as f:
                left = size
                while left:
                    n = min(left, 1 << 22)
                    b = f.read(n).ljust(n, b"\0")
                    if b.count(0) == n: chunk(0xCAC2, n // BLK, bytes(4))
                    else: raw(b)
                    left -= n
            pos += size
        skip(devsize)
        o.seek(0)
        o.write(struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, BLK,
                            devsize // BLK, chunks, 0))

def disabled_vbmeta():
    h = bytearray(256)
    h[0:4] = b"AVB0"
    struct.pack_into(">II", h, 4, 1, 0)      # required libavb version
    struct.pack_into(">I", h, 120, 3)        # hashtree + verification disabled
    h[128:135] = b"avbtool"
    return bytes(h).ljust(BLK, b"\0")

def main(stock, built, out):
    head = open(os.path.join(stock, "super_head.bin"), "rb").read()
    meta = head[12288:]
    hsize = struct.unpack_from("<I", meta, 8)[0]
    off, num, esz = struct.unpack_from("<III", meta, 80)
    files, sizes = {}, {}
    for k in range(num):
        name = meta[hsize + off + k * esz:][:36].rstrip(b"\0").decode()
        b = base(name)
        stockimg = os.path.join(stock, b + ".img")
        if not os.path.exists(stockimg): continue   # empty slot in stock
        new = os.path.join(built, b + ".img")
        files[name] = new if b in BUILT and os.path.exists(new) else stockimg
        sizes[name] = os.path.getsize(files[name])
    lost = [p for p in BUILT if p not in {base(n) for n in sizes}]
    if lost: die("stock super has no slot for: " + ", ".join(lost))
    if len({base(n) for n in sizes}) != len(sizes): die("both A/B slots populated")
    blob, layout, devsize, slots = build_meta(head, sizes)
    work = os.path.dirname(os.path.abspath(out))
    sup, vb = os.path.join(work, "super.img"), os.path.join(work, "vbmeta.img")
    write_sparse(sup, head, blob, slots, layout, files, devsize)
    open(vb, "wb").write(disabled_vbmeta())
    for f in (sup, vb):
        subprocess.run(["lz4", "-f", "-q", "-B6", "--content-size", f, f + ".lz4"], check=True)
        os.remove(f)
    with tarfile.open(out, "w", format=tarfile.USTAR_FORMAT) as t:
        for f in (sup, vb):
            t.add(f + ".lz4", os.path.basename(f) + ".lz4")
            os.remove(f + ".lz4")
    print("Odin package: " + out)

if __name__ == "__main__": main(*sys.argv[1:4])
