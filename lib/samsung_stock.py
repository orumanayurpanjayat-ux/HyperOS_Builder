#!/usr/bin/env python3
"""Extract what the port needs from Samsung stock firmware.
usage: samsung_stock.py <firmware.zip|AP.tar.md5|super.img[.lz4]|dir> <outdir>
Writes the super partitions (except the ones HyperOS replaces), super_head.bin,
super_info.json and, if present, vbmeta.img. Needs the lz4 command."""
import glob, json, os, shutil, struct, subprocess, sys, tarfile, zipfile

REPLACED = ("system", "system_ext", "product")   # taken from HyperOS, not stock
LZ4, SPARSE = b"\x04\x22\x4d\x18", b"\x3a\xff\x26\xed"
LP_GEO = struct.pack("<I", 0x616C4467)

def die(m): sys.exit("ERROR: " + m)

def magic(path, off=0):
    with open(path, "rb") as f:
        f.seek(off); return f.read(4)

def base(n): return n[:-2] if n.endswith(("_a", "_b")) else n

def from_tar(t, out):
    """Pull super and vbmeta out of an AP tar (also works on a stream)."""
    got = {}
    for m in t:
        name = os.path.basename(m.name)
        for kind in ("super", "vbmeta"):
            if name in (kind + ".img", kind + ".img.lz4"):
                got[kind] = os.path.join(out, "_%s.in" % kind)
                with t.extractfile(m) as a, open(got[kind], "wb") as b:
                    shutil.copyfileobj(a, b)
    if "super" not in got: die("no super.img(.lz4) in AP tar")
    return got

def open_input(src, out):
    """Returns (path to super in some encoding, vbmeta path or None)."""
    if os.path.isdir(src):
        for pat in ("*.zip", "AP_*.tar*", "super.img", "super.img.lz4"):
            hit = sorted(glob.glob(os.path.join(glob.escape(src), pat)))
            if hit: return open_input(hit[0], out)
        die("no firmware zip, AP tar or super.img in " + src)
    if magic(src, 4096) == LP_GEO or magic(src) in (LZ4, SPARSE):
        return src, None
    if magic(src, 257) == b"usta":
        with tarfile.open(src) as t: got = from_tar(t, out)
    elif magic(src) == b"PK\x03\x04":
        with zipfile.ZipFile(src) as z:
            ap = [n for n in z.namelist() if os.path.basename(n).startswith("AP_")]
            if not ap: die("no AP_*.tar.md5 in firmware zip")
            # streamed, so the AP tar is never written to disk
            with z.open(ap[0]) as a, tarfile.open(fileobj=a, mode="r|") as t:
                got = from_tar(t, out)
    else:
        die("unrecognised stock input: " + src)
    return got["super"], got.get("vbmeta")

def to_raw(src, out):
    """Undo lz4 and sparse. Deletes intermediates, never the caller's file."""
    n = 0
    while magic(src, 4096) != LP_GEO or magic(src) == SPARSE:
        dst = os.path.join(out, "_super.%d" % n); n += 1
        if magic(src) == LZ4: subprocess.run(["lz4", "-d", "-f", "-q", src, dst], check=True)
        elif magic(src) == SPARSE: unsparse(src, dst)
        else: die("not a super image")
        if os.path.dirname(os.path.abspath(src)) == os.path.abspath(out): os.remove(src)
        src = dst
    return src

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
        f.seek(12288)
        hdr = f.read(128)
        if struct.unpack_from("<I", hdr)[0] != 0x414C5030: die("bad LP metadata")
        hsize = struct.unpack_from("<I", hdr, 8)[0]
        d = [struct.unpack_from("<III", hdr, 80 + 12 * i) for i in range(2)]
        def table(i):
            off, n, sz = d[i]
            for k in range(n):
                f.seek(12288 + hsize + off + k * sz); yield f.read(sz)
        extents = [struct.unpack_from("<QIQI", e) for e in list(table(1))]
        f.seek(0)
        with open(os.path.join(out, "super_head.bin"), "wb") as h:
            h.write(f.read(1 << 20))
        parts = {}
        for p in list(table(0)):
            name = p[:36].rstrip(b"\0").decode()
            _a, first, num, _g = struct.unpack_from("<IIII", p, 36)
            ext = extents[first:first + num]
            size = sum(e[0] for e in ext) * 512
            if not size: continue
            if base(name) in parts.values(): die("both A/B slots are populated")
            parts[name] = base(name)
            if base(name) in REPLACED: continue
            with open(os.path.join(out, base(name) + ".img"), "wb") as o:
                for sectors, typ, start, _s in ext:
                    left = sectors * 512
                    if typ != 0: o.seek(left, 1); continue
                    f.seek(start * 512)
                    while left:
                        b = f.read(min(left, 1 << 20))
                        if not b: die("truncated super image")
                        o.write(b); left -= len(b)
                o.truncate(size)
    missing = [w for w in ("vendor", "odm") if w not in parts.values()]
    if missing: die("super has no " + ", ".join(missing))
    with open(os.path.join(out, "super_info.json"), "w") as j:
        json.dump({"parts": parts}, j)

def main(src, out):
    os.makedirs(out, exist_ok=True)
    sup, vb = open_input(src, out)
    raw = to_raw(sup, out)
    unpack(raw, out)
    if os.path.dirname(os.path.abspath(raw)) == os.path.abspath(out): os.remove(raw)
    if vb:
        dst = os.path.join(out, "vbmeta.img")
        if magic(vb) == LZ4:
            subprocess.run(["lz4", "-d", "-f", "-q", vb, dst], check=True); os.remove(vb)
        else: os.replace(vb, dst)

if __name__ == "__main__": main(*sys.argv[1:3])
