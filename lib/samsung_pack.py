#!/usr/bin/env python3
"""Rebuild the Galaxy S24 Ultra (e3q) super image and a full Odin AP tar.

usage: samsung_pack.py <stock_dir> <built_dir> <out.tar> [--report PATH]

Expected inputs (written by samsung_stock.py and port.sh):
  <stock_dir>/super_head.bin      reserved + geometry + metadata area
  <stock_dir>/super_info.json     original layout and partition sizes
  <stock_dir>/ap_manifest.json    extracted stock AP members for the tar
  <stock_dir>/ap/<member>         stock non-super AP images (boot, dtbo, ...)
  <stock_dir>/<part>.img          raw stock vendor/odm/vendor_dlkm/system_dlkm
  <built_dir>/<part>.img          rebuilt system/system_ext/product/vendor/odm

The output super keeps vendor_dlkm and system_dlkm byte-identical to stock.
system, system_ext, product, vendor and odm are replaced by the built images.
vbmeta and vbmeta_system are generated as minimal unsigned AVB images with
verification and hashtree disabled (flags=3), and the Odin tar also carries
all stock non-super AP members unchanged.  Every output is re-parsed and
compared before the tar is written atomically.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import samsung_super as ss  # noqa: E402
import samsung_verify as sv  # noqa: E402

REPLACE_PARTS = ("system", "system_ext", "product", "vendor", "odm")
KEEP_RAW_PARTS = ("vendor_dlkm", "system_dlkm")
ALL_PARTS = ("odm", "product", "system", "system_dlkm", "system_ext",
             "vendor", "vendor_dlkm")
SKIP_STOCK_AP_NAMES = frozenset((
    "super.img", "super.img.lz4",
    "vbmeta.img", "vbmeta.img.lz4",
    "vbmeta_system.img", "vbmeta_system.img.lz4",
))
SPARSE_BLOCK = 4096


def log(msg):
    print(msg, flush=True)


def die(msg):
    raise SystemExit("ERROR: " + msg)


def _load_json(path, what):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        die("cannot read %s %s: %s" % (what, path, exc))


def _require(cond, msg):
    if not cond:
        die(msg)


def _lz4_compress(src, dst):
    if not shutil.which("lz4"):
        die("lz4 command is required to build compressed Samsung images")
    cmd = ["lz4", "-f", "-q", "-B6", "--content-size", src, dst]
    if subprocess.run(cmd).returncode != 0:
        log("lz4 --content-size not supported; retrying without it")
        subprocess.run(["lz4", "-f", "-q", "-B6", src, dst], check=True)
    subprocess.run(["lz4", "-t", dst], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _lz4_decompress_bytes(path):
    p = subprocess.run(["lz4", "-d", "-c", path],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        die("lz4 decompression check failed for %s: %s" %
            (path, p.stderr.decode("utf-8", "replace").strip()))
    return p.stdout


def _prepare_sources(stock, built, info):
    sizes = info.get("sizes") or {}
    partitions = info.get("partitions") or []
    if not isinstance(partitions, list) or not partitions:
        die("super_info.json has no partition table")
    for base in REPLACE_PARTS:
        if base not in sizes:
            die("stock super metadata has no %s partition" % base)
    for base in KEEP_RAW_PARTS:
        if base not in sizes or not sizes[base]:
            die("stock super metadata has no non-empty %s partition" % base)

    entries = []
    by_base = {}
    for p in partitions:
        base = p.get("base")
        name = p.get("name")
        if not base or not name:
            die("malformed partition entry in super_info.json")
        if base in by_base:
            die("both slot variants of %s are populated; e3q is A-only" % base)
        expected_size = int(p.get("size") or sizes.get(base) or 0)
        if expected_size != int(sizes.get(base) or 0):
            die("inconsistent recorded size for %s" % base)
        if base in REPLACE_PARTS:
            src = os.path.join(built, base + ".img")
            _require(os.path.isfile(src),
                     "missing built image for %s: %s" % (base, src))
            raw_size = os.path.getsize(src)
            _require(raw_size > 0, "built image is empty: " + src)
            source = "built"
        else:
            src = os.path.join(stock, base + ".img")
            _require(os.path.isfile(src),
                     "missing raw stock partition %s: %s" % (base, src))
            raw_size = os.path.getsize(src)
            _require(raw_size == expected_size,
                     "stock %s image size %d != super metadata size %d" %
                     (base, raw_size, expected_size))
            if base in KEEP_RAW_PARTS:
                _require(raw_size > 0, "stock %s image is empty" % base)
            source = "stock-raw"
        entry = {
            "name": name,
            "base": base,
            "attributes": int(p.get("attributes") or 0),
            "group_index": int(p.get("group_index") or 0),
            "stock_size": expected_size,
            "raw_size": raw_size,
            "file": src,
            "source": source,
            "replaced": base in REPLACE_PARTS,
        }
        by_base[base] = entry
        entries.append(entry)

    for base in REPLACE_PARTS + KEEP_RAW_PARTS:
        if base not in by_base:
            die("stock super metadata has no %s partition" % base)
    return entries, by_base


def _rebuild_metadata(geometry, orig_meta, entries):
    meta = copy.deepcopy(orig_meta)
    meta.pop("_offset", None)
    meta["partitions"] = copy.deepcopy(orig_meta["partitions"])
    block_devices = meta.get("block_devices") or []
    _require(len(block_devices) == 1,
             "expected exactly one super block device, found %d" %
             len(block_devices))
    superdev = block_devices[0]
    if len(meta["partitions"]) != len(entries):
        die("metadata has %d partitions but super_info.json lists %d" %
            (len(meta["partitions"]), len(entries)))
    for p, entry in zip(meta["partitions"], entries):
        _require(ss.strip_slot_suffix(p["name"]) == entry["base"],
                 "partition order mismatch between super_head.bin and super_info.json")
        _require(p["attributes"] == entry["attributes"] and
                 p["group_index"] == entry["group_index"],
                 "partition attributes/group mismatch for %s" % entry["base"])

    logical_block = geometry.logical_block_size
    sparse_block = max(logical_block, SPARSE_BLOCK)
    if sparse_block % logical_block or logical_block % ss.SECTOR_SIZE:
        die("unsupported logical block size %d" % logical_block)
    first_byte = superdev["first_logical_sector"] * ss.SECTOR_SIZE
    devsize = superdev["size"]
    if first_byte < geometry.metadata_region_size:
        die("first logical sector overlaps liblp metadata")
    if first_byte % sparse_block or devsize % sparse_block:
        die("super geometry is not aligned to %d bytes (first=%d size=%d)" %
            (sparse_block, first_byte, devsize))

    req_align = superdev.get("alignment") or 0
    if (req_align >= sparse_block and req_align <= 64 * 1024 * 1024 and
            req_align % sparse_block == 0 and (req_align & (req_align - 1)) == 0):
        align = req_align
    else:
        align = sparse_block
    align_off = superdev.get("alignment_offset") or 0
    if align_off >= align or align_off % sparse_block:
        align_off = 0

    def align_pos(cur):
        if align_off:
            base = max(0, cur - align_off)
            pos = ss.align_up(base, align) + align_off
            if pos < cur:
                pos += align
            if pos < first_byte:
                pos += ss.align_up(first_byte - pos, align)
            return pos
        return ss.align_up(max(cur, first_byte), align)

    extents = []
    layout = []
    group_used = [0] * len(meta["groups"])
    cur = first_byte
    for p, entry in zip(meta["partitions"], entries):
        raw_size = entry["raw_size"]
        psize = ss.align_up(raw_size, sparse_block) if raw_size else 0
        p["first_extent_index"] = len(extents)
        if psize == 0:
            p["num_extents"] = 0
            entry["partition_size"] = 0
            entry["extent_start"] = None
            layout.append(entry)
            continue
        if p["group_index"] >= len(meta["groups"]):
            die("partition %s references invalid group index %d" %
                (entry["name"], p["group_index"]))
        start = align_pos(cur)
        if start < first_byte or start % sparse_block:
            die("internal layout alignment error for %s" % entry["name"])
        end = start + psize
        if end > devsize:
            need = end - first_byte
            usable = devsize - first_byte
            die("built images do not fit in super: %s ends at %d, device size %d "
                "(need %d bytes, usable %d); debloat or shrink system/product/"
                "system_ext/vendor/odm" %
                (entry["name"], end, devsize, need, usable))
        extents.append({
            "num_sectors": psize // ss.SECTOR_SIZE,
            "target_type": ss.TARGET_LINEAR,
            "target_data": start // ss.SECTOR_SIZE,
            "target_source": 0,
        })
        p["num_extents"] = 1
        entry["partition_size"] = psize
        entry["extent_start"] = start
        layout.append(entry)
        group_used[p["group_index"]] += psize
        cur = end
    meta["extents"] = extents

    usable = devsize - first_byte
    adjustments = []
    for idx, group in enumerate(meta["groups"]):
        used = group_used[idx]
        cap = int(group.get("maximum_size") or 0)
        if cap and used > cap:
            if used > usable:
                die("group %s needs %d bytes but only %d bytes are usable in super" %
                    (group["name"], used, usable))
            log("group %s maximum_size raised from %d to %d bytes to fit images" %
                (group["name"], cap, used))
            adjustments.append({"group": group["name"], "old_maximum_size": cap,
                                "new_maximum_size": used})
            group["maximum_size"] = used

    blob = ss.serialize_metadata(meta)
    if len(blob) > geometry.metadata_max_size:
        die("rebuilt metadata is %d bytes; metadata_max_size is %d" %
            (len(blob), geometry.metadata_max_size))
    return meta, layout, adjustments, sparse_block


def _build_vbmeta_files(tmp, manifest):
    raw = sv.make_disabled_vbmeta()
    avb_info = sv.verify_avb_bytes(raw)

    def wants_lz4(member_key):
        member = manifest.get(member_key)
        if member:
            return str(member).endswith(".lz4")
        return bool(manifest.get("super_was_lz4"))

    vb_lz4 = wants_lz4("vbmeta_member")
    vbs_lz4 = (wants_lz4("vbmeta_system_member")
               if manifest.get("vbmeta_system_member") else vb_lz4)

    results = []
    for base, lz4_flag, entry_name, member_key in (
        ("vbmeta", vb_lz4, "vbmeta.img", "vbmeta_member"),
        ("vbmeta_system", vbs_lz4, "vbmeta_system.img", "vbmeta_system_member"),
    ):
        raw_path = os.path.join(tmp, base + ".img")
        with open(raw_path, "wb") as f:
            f.write(raw)
        out_name = entry_name + ".lz4" if lz4_flag else entry_name
        if lz4_flag:
            out_path = os.path.join(tmp, out_name)
            _lz4_compress(raw_path, out_path)
            if _lz4_decompress_bytes(out_path) != raw:
                die("lz4 round-trip mismatch for " + out_name)
        else:
            out_path = raw_path
        results.append({
            "base": base,
            "entry_name": out_name,
            "path": out_path,
            "size": os.path.getsize(out_path),
            "avb": avb_info,
            "compressed": lz4_flag,
            "stock_member": manifest.get(member_key),
        })
    return results


def _plan_tar(stock, manifest, super_entry, vb_entries):
    stock_members = []
    for m in manifest.get("members") or []:
        name = m.get("name") or ""
        if not name or name != os.path.basename(name):
            die("invalid stock AP member name in manifest: %r" % name)
        if name in SKIP_STOCK_AP_NAMES:
            continue
        path = os.path.join(stock, "ap", name)
        _require(os.path.isfile(path),
                 "missing extracted stock AP member: " + path)
        expected = m.get("size")
        if expected is not None and os.path.getsize(path) != int(expected):
            die("stock AP member %s size %d != recorded %s" %
                (name, os.path.getsize(path), expected))
        stock_members.append({"name": name, "path": path, "size": os.path.getsize(path),
                              "source": "stock-ap"})

    planned = [{"name": super_entry["entry_name"], "path": super_entry["path"],
                "size": super_entry["size"], "source": "rebuilt-super"}]
    for vb in vb_entries:
        planned.append({"name": vb["entry_name"], "path": vb["path"],
                        "size": vb["size"], "source": "generated-avb"})
    # Keep the stock AP member order (boot, dtbo, ..., vendor_boot).
    planned.extend(stock_members)
    names = [e["name"] for e in planned]
    if len(names) != len(set(names)):
        die("duplicate member names in output AP tar: %s" %
            ", ".join(sorted({n for n in names if names.count(n) > 1})))
    return planned


def _write_tar(tmp, out, planned):
    tmp_tar = os.path.join(tmp, "output.tar")
    with tarfile.open(tmp_tar, "w", format=tarfile.GNU_FORMAT) as tar:
        for e in planned:
            _require(os.path.isfile(e["path"]), "missing tar input: " + e["path"])
            tar.add(e["path"], arcname=e["name"], recursive=False)
    # Re-open and check names/order/sizes before publishing the tar.
    with tarfile.open(tmp_tar, "r:") as tar:
        members = tar.getmembers()
        got = []
        for m in members:
            if not m.isfile():
                die("output tar contains non-regular member: " + m.name)
            got.append((m.name, m.size))
    want = [(e["name"], e["size"]) for e in planned]
    if got != want:
        die("output tar verification failed: expected %r, got %r" % (want, got))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    os.replace(tmp_tar, out)


def pack(stock, built, out, report_path=None):
    stock = os.path.abspath(stock)
    built = os.path.abspath(built)
    out = os.path.abspath(out)
    if report_path is None:
        report_path = os.path.splitext(out)[0] + ".report.json"
    report_path = os.path.abspath(report_path)

    info = _load_json(os.path.join(stock, "super_info.json"), "super info")
    manifest = _load_json(os.path.join(stock, "ap_manifest.json"), "AP manifest")
    head_path = os.path.join(stock, "super_head.bin")
    _require(os.path.isfile(head_path), "missing " + head_path)

    # --all stock extractions leave stock system/system_ext/product files in
    # place; they are never used because built images replace them.
    entries, by_base = _prepare_sources(stock, built, info)
    stock_head, geometry, orig_meta = ss.parse_head(head_path)

    # Cross-check the JSON layout against the original liblp metadata.
    if len(orig_meta["partitions"]) != len(entries):
        die("super_head.bin partition count does not match super_info.json")
    for p, entry in zip(orig_meta["partitions"], entries):
        _require(p["name"] == entry["name"],
                 "partition name mismatch: %s vs %s" % (p["name"], entry["name"]))
        first = p["first_extent_index"]
        orig_size = sum(e["num_sectors"] for e in
                        orig_meta["extents"][first:first + p["num_extents"]]) * ss.SECTOR_SIZE
        _require(orig_size == entry["stock_size"],
                 "stock size mismatch for %s: metadata %d, json %d" %
                 (entry["name"], orig_size, entry["stock_size"]))

    meta, layout, adjustments, sparse_block = _rebuild_metadata(
        geometry, orig_meta, entries)
    front = ss.build_front_image(stock_head, geometry, meta)

    tmp_parent = os.path.dirname(out)
    os.makedirs(tmp_parent, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".s24u_pack_", dir=tmp_parent)
    try:
        raw_super_path = os.path.join(tmp, "super.img")
        super_size = meta["block_devices"][0]["size"]
        regions = [(0, front, len(front))]
        for entry in layout:
            if entry["partition_size"]:
                regions.append((entry["extent_start"], entry["file"],
                                entry["partition_size"]))
        # Match the stock super packing format.  Samsung firmware normally
        # ships super.img.lz4 as an lz4-compressed RAW super image for Odin;
        # writing an Android sparse image into an Odin AP tar would make Odin
        # write the sparse header as if it were liblp metadata.  Only emit a
        # sparse super when the stock image itself was sparse.
        output_sparse = bool(info.get("source_sparse"))
        if output_sparse:
            log("writing sparse super (%d bytes logical, %d partitions)" %
                (super_size, len(layout)))
            ss.write_sparse_image(raw_super_path, super_size, regions,
                                  block_size=sparse_block, chunk_bytes=8 << 20)
        else:
            log("writing raw super (%d bytes, %d partitions)" %
                (super_size, len(layout)))
            ss.write_raw_image(raw_super_path, super_size, regions)

        compare_files = {e["base"]: e["file"] for e in entries}
        verify_report = sv.verify_super(raw_super_path,
                                        required_partitions=ALL_PARTS,
                                        compare_files=compare_files)
        log("super validated: metadata checksums, %d partitions byte-compared" %
            len(compare_files))

        super_entry_name = manifest.get("super_output_name") or "super.img"
        if manifest.get("super_was_lz4"):
            super_path = os.path.join(tmp, "super.img.lz4")
            log("compressing super.img -> super.img.lz4")
            _lz4_compress(raw_super_path, super_path)
            super_entry = {"entry_name": super_entry_name, "path": super_path,
                           "size": os.path.getsize(super_path)}
        else:
            super_entry = {"entry_name": super_entry_name, "path": raw_super_path,
                           "size": os.path.getsize(raw_super_path)}

        vb_entries = _build_vbmeta_files(tmp, manifest)
        planned = _plan_tar(stock, manifest, super_entry, vb_entries)
        _write_tar(tmp, out, planned)

        if not manifest.get("members"):
            log("WARNING: stock input had no non-super AP members; the tar "
                "won't contain boot/dtbo/init_boot/misc/vendor_boot")

        replaced = [e for e in entries if e["replaced"]]
        untouched = [e for e in entries if not e["replaced"]]
        report = {
            "device": "Galaxy S24 Ultra (e3q)",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "stock_source": {
                "kind": info.get("source_kind"),
                "source_sparse": info.get("source_sparse"),
                "super_size": info.get("super_size"),
                "metadata_max_size": info.get("metadata_max_size"),
                "metadata_slot_count": info.get("metadata_slot_count"),
                "logical_block_size": info.get("logical_block_size"),
                "first_logical_sector": info.get("first_logical_sector"),
            },
            "replaced_partitions": [{
                "partition": e["name"], "base": e["base"],
                "raw_image_size": e["raw_size"],
                "partition_size": e["partition_size"],
                "extent_start": e["extent_start"],
                "source": e["source"],
            } for e in replaced],
            "untouched_stock_partitions": [{
                "partition": e["name"], "base": e["base"],
                "size": e["partition_size"],
                "byte_identical_to_stock": True,
            } for e in untouched],
            "group_limit_adjustments": adjustments,
            "super": dict(verify_report, output_sparse=output_sparse),
            "vbmeta": {
                "entry": vb_entries[0]["entry_name"],
                "compressed": vb_entries[0]["compressed"],
                "avb": vb_entries[0]["avb"],
            },
            "vbmeta_system": {
                "entry": vb_entries[1]["entry_name"],
                "compressed": vb_entries[1]["compressed"],
                "avb": vb_entries[1]["avb"],
            },
            "tar": {
                "path": out,
                "size": os.path.getsize(out),
                "members": [{"name": e["name"], "size": e["size"],
                             "source": e["source"]} for e in planned],
            },
            "validation": {
                "super_geometry_and_metadata_checksums": "passed",
                "all_metadata_slots_and_backups": "passed",
                "partition_bytes_vs_source": "passed",
                "untouched_stock_partitions_byte_identical": "passed",
                "vbmeta_and_vbmeta_system_disabled_flags": "passed",
                "tar_members_and_sizes": "passed",
            },
            "limitations": [
                "No hardware boot test was performed by this pipeline.",
                "vbmeta/vbmeta_system are unsigned with flags=3; bootloader "
                "must accept disabled verification (unlocked bootloader).",
                "vendor/odm are rebuilt from stock with S24U patches; "
                "vendor_dlkm and system_dlkm remain raw stock.",
                "S24U vendor/odm patch contents remain unverified until "
                "firmware/device testing.",
                "Stock super packing format matches the input "
                "(sparse=%s); raw Odin super output is expected for retail "
                "Samsung firmware." % output_sparse,
            ],
        }
        os.makedirs(os.path.dirname(report_path), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, sort_keys=True)
            f.write("\n")
        log("Odin package: " + out)
        log("report: " + report_path)
        for e in planned:
            log("  tar member %-26s %12d  [%s]" % (e["name"], e["size"], e["source"]))
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv):
    report = None
    args = []
    i = 0
    while i < len(argv):
        if argv[i] == "--report" and i + 1 < len(argv):
            report = argv[i + 1]
            i += 2
        else:
            args.append(argv[i])
            i += 1
    if len(args) != 3:
        die("usage: samsung_pack.py <stock_dir> <built_dir> <out.tar> [--report PATH]")
    pack(args[0], args[1], args[2], report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
