#!/usr/bin/env python3
"""Extract vendor/odm from Samsung stock firmware.
usage: samsung_stock.py <firmware.zip|AP.tar.md5|super.img[.lz4]> <outdir>
Needs the lz4 command for .lz4 input. Writes every super partition, super_head.bin (metadata) and super_info.json."""
import json, os, shutil, struct, subprocess, sys, tarfile, zipfile

WANTED = ("vendor", "odm")

def die(m): sys.exit("ERROR: " + m)

def magic(path, off=0):
    with open(path, "rb") as f:
        f.seek(off); return f.read(4)

def to_super(src, out):
    """Unwrap zip/tar/lz4/sparse by content (downloads get renamed). Deletes
    its own intermediates, never the caller's file."""
    made = False
    while True:
        dst = None
        if magic(src) == b"\x04\x22\x4d\x18":
            dst = os.path.join(out, "_unlz4.img")
            if src == dst: dst += ".2"
            subprocess.run(["lz4", "-d", "-f", "-q", src, dst], check=True)
        elif magic(src) == b"\x3a\xff\x26\xed":
            dst = os.path.join(out, "_super.raw.img")
            unsparse(src, dst)
        elif magic(src, 4096) == struct.pack("<I", 0x616C4467):
            return src, made
        elif zipfile.is_zipfile(src) and not magic(src, 257) == b"usta":
            with zipfile.ZipFile(src) as z:
                ap = [n for n in z.namelist() if os.path.basename(n).startswith("AP_")]
                if not ap: die("no AP_*.tar.md5 in firmware zip")
                dst = os.path.join(out, "_ap.tar")
                with z.open(ap[0]) as a, open(dst, "wb") as b: shutil.copyfileobj(a, b)
        elif tarfile.is_tarfile(src):
            with tarfile.open(src) as t:
                for m in t:
                    if os.path.basename(m.name) in ("super.img", "super.img.lz4"):
                        dst = os.path.join(out, "_super.in")
                        with t.extractfile(m) as a, open(dst, "wb") as b: shutil.copyfileobj(a, b)
                        break
            if not dst: die("no super.img(.lz4) in AP tar")
        else:
            die("unrecognised stock input: " + src)
        if made: os.remove(src)
        src, made = dst, True

def unsparse(src, dst):
    with open(src, "rb") as f, open(dst, "wb") as o:
        h = struct.unpack("<IHHHHIIII", f.read(28))
        fhdr, chdr, blk, total, chunks = h[3], h[4], h[5], h[6], h[7]
        f.seek(fhdr)
        for _ in range(chunks):
            typ, _r, n, tsz = struct.unpack("<HHII", f.read(12))
            f.read(chdr - 12)
            length = n * blk
            if typ == 0xCAC1:
                while length:
                    b = f.read(min(length, 1 << 20))
                    if not b: die("truncated sparse image")
                    o.write(b); length -= len(b)
            elif typ == 0xCAC2:
                fill = f.read(4)
                if fill == b"\0\0\0\0": o.seek(length, 1)
                else:
                    while length:
                        c = min(length, 1 << 20)
                        o.write(fill * (c // 4)); length -= c
            elif typ == 0xCAC3: o.seek(length, 1)
            elif typ == 0xCAC4: f.read(tsz - chdr)
            else: die("bad sparse chunk %#x" % typ)
        o.truncate(total * blk)

def unpack(sup, out):
    with open(sup, "rb") as f:
        f.seek(4096)
        if f.read(4) != struct.pack("<I", 0x616C4467): die("not a super image")
        f.seek(12288)
        hdr = f.read(128)
        if struct.unpack_from("<I", hdr)[0] != 0x414C5030: die("bad LP metadata")
        hsize = struct.unpack_from("<I", hdr, 8)[0]
        d = [struct.unpack_from("<III", hdr, 80 + 12 * i) for i in range(3)]
        def table(i):
            off, n, sz = d[i]
            for k in range(n):
                f.seek(12288 + hsize + off + k * sz); yield f.read(sz)
        extents = [struct.unpack_from("<QIQI", e) for e in table(1)]
        groups = [(g[:36].rstrip(b"\0").decode(), struct.unpack_from("<Q", g, 40)[0]) for g in table(2)]
        f.seek(0)
        with open(os.path.join(out, "super_head.bin"), "wb") as h:
            h.write(f.read(1 << 20))
        sizes, done, gmax = {}, set(), 0
        for p in list(table(0)):
            name = p[:36].rstrip(b"\0").decode()
            _a, first, num, grp = struct.unpack_from("<IIII", p, 36)
            ext = extents[first:first + num]
            size = sum(e[0] for e in ext) * 512
            if not size: continue
            base = name[:-2] if name.endswith(("_a", "_b")) else name
            sizes[base] = size
            gmax = groups[grp][1]
            # keep every partition: the rebuilt super needs the untouched ones
            if base:
                with open(os.path.join(out, base + ".img"), "wb") as o:
                    for sectors, typ, start, _s in ext:
                        left = sectors * 512
                        if typ != 0: o.seek(left, 1); continue
                        f.seek(start * 512)
                        while left:
                            b = f.read(min(left, 1 << 20))
                            if not b: die("truncated super image")
                            o.write(b); left -= len(b)
                    o.truncate(size)
                done.add(base)
    missing = [w for w in WANTED if w not in done]
    if missing: die("super has no " + ", ".join(missing))
    with open(os.path.join(out, "super_info.json"), "w") as j:
        json.dump({"group_max": gmax, "sizes": sizes}, j)

if __name__ == "__main__":
    os.makedirs(sys.argv[2], exist_ok=True)
    sup, made = to_super(sys.argv[1], sys.argv[2])
    unpack(sup, sys.argv[2])
    if made: os.remove(sup)
