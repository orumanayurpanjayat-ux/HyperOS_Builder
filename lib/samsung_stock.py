#!/usr/bin/env python3
"""Unpack a Samsung firmware AP / super image for the e3q pipeline.

usage: samsung_stock.py [--all] <firmware.zip|AP.tar.md5|super.img[.lz4]> <outdir>

The firmware zip wrapper, AP tar(.md5), lz4 compression, Android sparse
images and raw super images are all detected by content.  Logical partitions
needed by the S24U pipeline are written as raw <name>.img files: stock vendor
and odm (patched and rebuilt by the port) plus stock vendor_dlkm and
system_dlkm (kept byte-identical in the output super).  Stock system,
system_ext and product are replaced by donor images and only their sizes are
recorded.  Pass --all to write every logical partition; the extraction is
still read-only with respect to the input firmware.

Non-super AP members (boot, dtbo, init_boot, misc, vendor_boot, vbmeta, ...)
are preserved under ap/ for the final Odin tar.

Outputs:
  <outdir>/<partition>.img        raw logical partition images
  <outdir>/super_head.bin         reserved + geometry + metadata area
  <outdir>/super_info.json        geometry/layout facts for validation
  <outdir>/ap_manifest.json       stock AP entries and output names
  <outdir>/ap/<entry>             untouched non-super AP images
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import samsung_super as ss  # noqa: E402

S24U_PARTITIONS = ("odm", "product", "system", "system_dlkm", "system_ext",
                   "vendor", "vendor_dlkm")
S24U_KEEP_PARTS = ("odm", "vendor", "vendor_dlkm", "system_dlkm")
S24U_DONOR_PARTS = ("system", "system_ext", "product")
LZ4_MAGIC = b"\x04\x22\x4d\x18"


def log(msg):
    print(msg, flush=True)


def die(msg):
    sys.exit("ERROR: " + msg)


def _lz4_magic(path):
    with open(path, "rb") as f:
        return f.read(4) == LZ4_MAGIC


def _is_ap_tar(path):
    # tarfile.is_tarfile() also accepts an all-zero block, which raw super
    # images (zeroed reserved area) would otherwise be mistaken for.
    if not tarfile.is_tarfile(path):
        return False
    try:
        with tarfile.open(path, "r:*") as tf:
            return next(iter(tf), None) is not None
    except (OSError, tarfile.TarError):
        return False


def _decompress_lz4(src, dst):
    if not shutil.which("lz4"):
        die("lz4 command is required for .lz4 firmware inputs")
    subprocess.run(["lz4", "-d", "-f", "-q", src, dst], check=True)


def _extract_member(member, tar, dst):
    src = tar.extractfile(member)
    if src is None:
        die("cannot read AP tar member: " + member.name)
    try:
        with src, open(dst, "wb") as out:
            shutil.copyfileobj(src, out, 4 << 20)
    finally:
        pass


def _process_super(path, outdir, info, input_sparse=None, extract_all=False):
    with ss.SuperImage(path) as sup:
        meta = sup.metadata
        geom = sup.geometry
        superdev = meta["block_devices"][0]
        front_size = superdev["first_logical_sector"] * ss.SECTOR_SIZE
        if front_size > 64 * 1024 * 1024:
            die("unexpectedly large super metadata area (%d bytes)" % front_size)
        head = sup.reader.read_at(0, front_size)
        with open(os.path.join(outdir, "super_head.bin"), "wb") as f:
            f.write(head)

        partitions = []
        sizes = {}
        for p in meta["partitions"]:
            name = p["name"]
            base = ss.strip_slot_suffix(name)
            size = sup.partition_size(name)
            if base in sizes:
                die("both slot variants of %s are populated; e3q is A-only" % base)
            sizes[base] = size
            entry = {
                "name": name,
                "base": base,
                "attributes": p["attributes"],
                "group_index": p["group_index"],
                "size": size,
                "file": None,
            }
            if size and (extract_all or base not in S24U_DONOR_PARTS):
                out_img = os.path.join(outdir, base + ".img")
                log("extracting logical partition %s (%d bytes)" % (name, size))
                sup.extract_partition(name, out_img)
                entry["file"] = base + ".img"
            elif size:
                log("recording stock %s size (%d bytes); replaced by donor image" %
                    (name, size))
            partitions.append(entry)

        missing = [p for p in S24U_PARTITIONS if p not in sizes]
        if missing:
            die("super image is missing S24U logical partitions: " +
                ", ".join(missing))
        for p in S24U_KEEP_PARTS:
            if not sizes.get(p):
                die("super image has empty/missing %s partition (required stock)" % p)

        info.update({
            "super_size": superdev["size"],
            "source_sparse": isinstance(sup.reader, ss.SparseReader)
            if input_sparse is None else bool(input_sparse),
            "metadata_max_size": geom.metadata_max_size,
            "metadata_slot_count": geom.metadata_slot_count,
            "logical_block_size": geom.logical_block_size,
            "first_logical_sector": superdev["first_logical_sector"],
            "group_max": meta["groups"][0]["maximum_size"] if meta["groups"] else 0,
            "extract_all": bool(extract_all),
            "extracted": [p["base"] for p in partitions if p["file"]],
            "sizes": sizes,
            "partitions": partitions,
            "groups": [{"name": g["name"], "maximum_size": g["maximum_size"],
                        "flags": g["flags"]} for g in meta["groups"]],
        })


def _extract_ap_tar(tar_path, outdir, tmpdir):
    ap_dir = os.path.join(outdir, "ap")
    os.makedirs(ap_dir, exist_ok=True)
    manifest = {
        "ap": True,
        "members": [],
        "super_member": None,
        "super_output_name": None,
        "super_was_lz4": False,
        "vbmeta_member": None,
        "vbmeta_system_member": None,
    }
    super_entry = None
    seen = set()
    with tarfile.open(tar_path, "r:*") as tar:
        for member in tar:
            if not member.isfile():
                continue
            base = os.path.basename(member.name)
            if not base:
                continue
            if base in seen:
                die("duplicate AP tar member basename: " + base)
            seen.add(base)
            if base in ("super.img", "super.img.lz4"):
                if super_entry is not None:
                    die("AP tar contains more than one super image")
                super_entry = os.path.join(tmpdir, "_super_entry_" + base)
                log("extracting %s from AP tar" % member.name)
                _extract_member(member, tar, super_entry)
                manifest["super_member"] = base
                manifest["super_was_lz4"] = base.endswith(".lz4")
                manifest["super_output_name"] = "super.img.lz4" if base.endswith(".lz4") else "super.img"
                continue
            dst = os.path.join(ap_dir, base)
            log("extracting AP member %s" % base)
            _extract_member(member, tar, dst)
            manifest["members"].append({
                "name": base,
                "source_name": member.name,
                "file": "ap/" + base,
                "size": os.path.getsize(dst),
            })
            if base in ("vbmeta.img", "vbmeta.img.lz4"):
                manifest["vbmeta_member"] = base
            if base in ("vbmeta_system.img", "vbmeta_system.img.lz4"):
                manifest["vbmeta_system_member"] = base
    if super_entry is None:
        die("AP tar has no super.img or super.img.lz4")
    return manifest, super_entry


def main(argv):
    extract_all = "--all" in argv
    args = [a for a in argv if a != "--all"]
    if len(args) != 2:
        die("usage: samsung_stock.py [--all] <firmware.zip|AP.tar.md5|super.img[.lz4]> <outdir>")
    src, outdir = os.path.abspath(args[0]), os.path.abspath(args[1])
    os.makedirs(outdir, exist_ok=True)
    # A rerun must not mix stale extracted images with the new firmware.
    for name in ("ap", "super_head.bin", "super_info.json", "ap_manifest.json"):
        p = os.path.join(outdir, name)
        if os.path.isdir(p):
            shutil.rmtree(p)
        elif os.path.exists(p):
            os.remove(p)
    for name in os.listdir(outdir):
        if name.endswith(".img") and name != "super.img":
            os.remove(os.path.join(outdir, name))

    tmpdir = os.path.join(outdir, "_tmp_stock")
    os.makedirs(tmpdir, exist_ok=True)
    manifest = {
        "ap": False,
        "members": [],
        "super_member": None,
        "super_output_name": "super.img",
        "super_was_lz4": False,
        "vbmeta_member": None,
        "vbmeta_system_member": None,
    }
    info = {"format_version": 2, "extract_all": extract_all}
    super_raw = None
    owned = []
    try:
        work_src = src
        if os.path.isdir(src):
            for cand in ("super.img.lz4", "super.img"):
                p = os.path.join(src, cand)
                if os.path.isfile(p):
                    work_src = p
                    manifest["super_member"] = cand
                    manifest["super_output_name"] = "super.img.lz4" if cand.endswith(".lz4") else "super.img"
                    manifest["super_was_lz4"] = cand.endswith(".lz4")
                    break
            else:
                die("directory has no super.img or super.img.lz4: " + src)
            # Copy physical AP images that sit next to super for repackaging.
            # Ignore unrelated files (logs, json, checksums) in the directory.
            ap_suffixes = (".img", ".img.lz4", ".bin", ".bin.lz4", ".mbn")
            for entry in sorted(os.listdir(src)):
                p = os.path.join(src, entry)
                if entry in ("super.img", "super.img.lz4") or not os.path.isfile(p):
                    continue
                if not entry.lower().endswith(ap_suffixes):
                    log("ignoring non-AP file in stock directory: " + entry)
                    continue
                os.makedirs(os.path.join(outdir, "ap"), exist_ok=True)
                shutil.copyfile(p, os.path.join(outdir, "ap", entry))
                manifest["ap"] = True
                manifest["members"].append({"name": entry, "source_name": entry,
                                            "file": "ap/" + entry,
                                            "size": os.path.getsize(p)})
                if entry in ("vbmeta.img", "vbmeta.img.lz4"):
                    manifest["vbmeta_member"] = entry
                if entry in ("vbmeta_system.img", "vbmeta_system.img.lz4"):
                    manifest["vbmeta_system_member"] = entry
        elif zipfile.is_zipfile(src):
            log("opening firmware zip " + os.path.basename(src))
            with zipfile.ZipFile(src) as z:
                names = [n for n in z.namelist()
                         if os.path.basename(n).upper().startswith("AP_")
                         and os.path.basename(n).lower().endswith((".tar.md5", ".tar"))]
                if not names:
                    # Some repacked firmware zips directly contain super + AP images.
                    direct = []
                    direct_seen = set()
                    for n in z.namelist():
                        if n.endswith("/"):
                            continue
                        base = os.path.basename(n)
                        if not base.lower().endswith((".img", ".img.lz4")):
                            continue
                        if base in direct_seen:
                            die("firmware zip has duplicate image basename: " + base)
                        direct_seen.add(base)
                        direct.append((n, base))
                    if not direct:
                        die("no AP_*.tar.md5 or AP_*.tar in firmware zip")
                    ap_dir = os.path.join(outdir, "ap")
                    os.makedirs(ap_dir, exist_ok=True)
                    if any(base not in ("super.img", "super.img.lz4")
                           for _n, base in direct):
                        manifest["ap"] = True
                    super_extracted = None
                    for n, base in direct:
                        dst = os.path.join(tmpdir, "_super_entry_" + base) if base.startswith("super.img") else os.path.join(ap_dir, base)
                        with z.open(n) as a, open(dst, "wb") as b:
                            shutil.copyfileobj(a, b, 4 << 20)
                        if base.startswith("super.img"):
                            if super_extracted is not None:
                                die("firmware zip contains more than one super image")
                            super_extracted = dst
                            manifest["super_member"] = base
                            manifest["super_output_name"] = "super.img.lz4" if base.endswith(".lz4") else "super.img"
                            manifest["super_was_lz4"] = base.endswith(".lz4")
                        else:
                            manifest["members"].append({"name": base, "source_name": n,
                                                        "file": "ap/" + base,
                                                        "size": os.path.getsize(dst)})
                            if base in ("vbmeta.img", "vbmeta.img.lz4"):
                                manifest["vbmeta_member"] = base
                            if base in ("vbmeta_system.img", "vbmeta_system.img.lz4"):
                                manifest["vbmeta_system_member"] = base
                    if super_extracted is None:
                        die("firmware zip has no super.img(.lz4)")
                    work_src = super_extracted
                else:
                    ap_member = sorted(names, key=lambda x: (len(x), x))[0]
                    ap_tar = os.path.join(tmpdir, "_AP.tar")
                    log("extracting %s from firmware zip" % ap_member)
                    with z.open(ap_member) as a, open(ap_tar, "wb") as b:
                        shutil.copyfileobj(a, b, 4 << 20)
                    manifest, super_entry = _extract_ap_tar(ap_tar, outdir, tmpdir)
                    work_src = super_entry
        elif _lz4_magic(src):
            # Direct super.img.lz4; decompress first.
            super_raw = os.path.join(tmpdir, "_direct_super.img")
            log("decompressing lz4 image " + os.path.basename(src))
            _decompress_lz4(src, super_raw)
            manifest["super_member"] = os.path.basename(src)
            manifest["super_output_name"] = "super.img.lz4"
            manifest["super_was_lz4"] = True
            work_src = super_raw
        elif _is_ap_tar(src):
            manifest, super_entry = _extract_ap_tar(src, outdir, tmpdir)
            work_src = super_entry
        else:
            # Raw/sparse super supplied directly.
            manifest["super_member"] = os.path.basename(src)
            manifest["super_output_name"] = "super.img.lz4" if os.path.basename(src).endswith(".lz4") else "super.img"
            manifest["super_was_lz4"] = os.path.basename(src).endswith(".lz4")
            work_src = src

        # Decompress the super image if the selected AP entry was .lz4.
        if manifest["super_was_lz4"] and _lz4_magic(work_src):
            super_raw = os.path.join(tmpdir, "_super_decompressed.img")
            log("decompressing super image")
            _decompress_lz4(work_src, super_raw)
            work_src = super_raw

        log("parsing super image")
        source_sparse = None
        try:
            reader = ss.open_image(work_src)
            try:
                source_sparse = isinstance(reader, ss.SparseReader)
            finally:
                reader.close()
        except ss.SuperError:
            pass
        _process_super(work_src, outdir, info, input_sparse=source_sparse,
                       extract_all=extract_all)

        # Store source facts after geometry parsing.
        info["source_kind"] = "ap_tar" if manifest["ap"] else "super_image"
        with open(os.path.join(outdir, "super_info.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2, sort_keys=True)
            f.write("\n")
        with open(os.path.join(outdir, "ap_manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2, sort_keys=True)
            f.write("\n")
        log("stock super: %d logical partitions, source_sparse=%s" %
            (len(info["partitions"]), source_sparse))
        return 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
