#!/usr/bin/env python3
"""Validation helpers for the Galaxy S24 Ultra super/vbmeta output."""
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import samsung_super as ss  # noqa: E402

S24U_PARTITIONS = ("odm", "product", "system", "system_dlkm", "system_ext",
                   "vendor", "vendor_dlkm")
AVB_MAGIC = b"AVB0"
AVB_HEADER_SIZE = 256
AVB_FLAGS_HASHTREE_DISABLED = 1
AVB_FLAGS_VERIFICATION_DISABLED = 2


def make_disabled_vbmeta():
    """Minimal unsigned AVB image with hashtree + verification disabled."""
    h = bytearray(ss.BLOCK_SIZE)
    h[0:4] = AVB_MAGIC
    struct.pack_into(">II", h, 4, 1, 0)       # required libavb major/minor
    # auth/aux sizes, algorithm and all offsets/sizes stay zero.
    struct.pack_into(">I", h, 120, AVB_FLAGS_HASHTREE_DISABLED |
                     AVB_FLAGS_VERIFICATION_DISABLED)
    struct.pack_into(">I", h, 124, 0)         # rollback index location
    rel = b"avbtool 1.2.0"
    h[128:128 + len(rel)] = rel
    return bytes(h)


def verify_avb_bytes(data, flags_required=3):
    if len(data) < AVB_HEADER_SIZE:
        raise ValueError("vbmeta image is shorter than %d bytes" % AVB_HEADER_SIZE)
    if data[0:4] != AVB_MAGIC:
        raise ValueError("bad AVB magic %r" % (data[0:4],))
    major, minor = struct.unpack_from(">II", data, 4)
    if major != 1 or minor > 2:
        raise ValueError("unexpected libavb version %d.%d" % (major, minor))
    auth, aux = struct.unpack_from(">QQ", data, 12)
    alg = struct.unpack_from(">I", data, 28)[0]
    flags, rb_loc = struct.unpack_from(">II", data, 120)
    if flags & flags_required != flags_required:
        raise ValueError("vbmeta flags 0x%x do not disable AVB" % flags)
    if auth != 0 or aux != 0 or alg != 0:
        raise ValueError("expected unsigned minimal vbmeta (auth=%d aux=%d alg=%d)" %
                         (auth, aux, alg))
    release = data[128:176]
    if b"\0" not in release:
        raise ValueError("vbmeta release string is not NUL terminated")
    return {"major": major, "minor": minor, "flags": flags,
            "rollback_index_location": rb_loc,
            "release_string": release.split(b"\0", 1)[0].decode("ascii", "replace")}


def verify_avb_file(path):
    with open(path, "rb") as f:
        return verify_avb_bytes(f.read())


def _meta_equal(a, b):
    keys = ("major_version", "minor_version", "header_size", "flags",
            "partitions", "extents", "groups", "block_devices")
    return all(a[k] == b[k] for k in keys)


def verify_super(path, required_partitions=(), compare_files=None,
                 check_all_copies=True):
    """Fully validate an output super image and return a summary dict."""
    compare_files = compare_files or {}
    errors = []
    with ss.SuperImage(path) as sup:
        geom = sup.geometry
        meta = sup.metadata
        superdev = meta["block_devices"][0]
        if len(meta["block_devices"]) != 1:
            errors.append("expected exactly one super block device")
        if superdev["size"] > sup.reader.size:
            errors.append("super image is smaller than device size")

        # Validate every primary/backup metadata copy (A-only slot 0+).
        if check_all_copies:
            for slot in range(geom.metadata_slot_count):
                for label, off in (
                    ("primary", geom.primary_metadata_offset(slot)),
                    ("backup", geom.backup_metadata_offset(slot)),
                ):
                    try:
                        m = ss.parse_metadata_at(sup.reader, geom, off)
                    except ss.SuperError as exc:
                        errors.append("slot %d %s metadata: %s" % (slot, label, exc))
                        continue
                    if not _meta_equal(m, meta):
                        errors.append("slot %d %s metadata differs from active metadata" %
                                      (slot, label))
                if slot == 0:
                    # verify_metadata checksums are already validated in parse_metadata_at
                    pass

        by_name = {p["name"]: p for p in meta["partitions"]}
        sizes = {}
        linear_ranges = []
        group_used = [0] * len(meta["groups"])
        for p in meta["partitions"]:
            name = p["name"]
            first = p["first_extent_index"]
            exts = meta["extents"][first:first + p["num_extents"]]
            psize = 0
            for e in exts:
                nbytes = e["num_sectors"] * ss.SECTOR_SIZE
                psize += nbytes
                if e["target_type"] == ss.TARGET_LINEAR:
                    start = e["target_data"]
                    end = start + e["num_sectors"]
                    if start < superdev["first_logical_sector"] or end > superdev["size"] // ss.SECTOR_SIZE:
                        errors.append("partition %s extent out of bounds" % name)
                    linear_ranges.append((start, end, name))
                elif e["target_type"] == ss.TARGET_ZERO:
                    pass
                else:
                    errors.append("partition %s has invalid extent type" % name)
            sizes[name] = psize
            if len(meta["groups"]):
                group_used[p["group_index"]] += ss.align_up(
                    psize, geom.logical_block_size) if psize else 0

        linear_ranges.sort()
        for (s1, e1, n1), (s2, e2, n2) in zip(linear_ranges, linear_ranges[1:]):
            if s2 < e1:
                errors.append("extents of %s and %s overlap" % (n1, n2))

        for i, g in enumerate(meta["groups"]):
            if g["maximum_size"] and group_used[i] > g["maximum_size"]:
                errors.append("group %s uses %d > maximum %d" %
                              (g["name"], group_used[i], g["maximum_size"]))

        for req in required_partitions:
            if req not in by_name:
                errors.append("missing required partition: " + req)
            elif required_partitions and sizes.get(req, 0) <= 0:
                errors.append("required partition is empty: " + req)

        for name, file_path in sorted(compare_files.items()):
            if name not in by_name:
                errors.append("cannot compare missing partition " + name)
                continue
            if sizes.get(name, 0) == 0:
                continue
            if not os.path.isfile(file_path):
                errors.append("source image missing for %s: %s" % (name, file_path))
                continue
            diff = ss.compare_partition(sup, name, file_path)
            if diff:
                errors.append(diff)

        report = {
            "super_size": superdev["size"],
            "first_logical_sector": superdev["first_logical_sector"],
            "logical_block_size": geom.logical_block_size,
            "metadata_max_size": geom.metadata_max_size,
            "metadata_slot_count": geom.metadata_slot_count,
            "metadata_checksum_ok": True,
            "partitions": sizes,
            "groups": [{"name": g["name"], "maximum_size": g["maximum_size"],
                        "used": group_used[i]}
                       for i, g in enumerate(meta["groups"])],
            "compared_partitions": sorted(compare_files),
        }
    if errors:
        raise ss.SuperError("super validation failed:\n  - " + "\n  - ".join(errors))
    return report


def main(argv):
    if len(argv) < 2:
        print("usage: samsung_verify.py super <image> [--require a,b] "
              "[--compare name=path ...]\n"
              "       samsung_verify.py avb <vbmeta.img>", file=sys.stderr)
        return 2
    cmd, target = argv[0], argv[1]
    if cmd == "avb":
        info = verify_avb_file(target)
        print("AVB OK: flags=0x%x release=%s" % (info["flags"], info["release_string"]))
        return 0
    if cmd == "super":
        required, compare = [], {}
        i = 2
        while i < len(argv):
            if argv[i] == "--require":
                required = [x for x in argv[i + 1].split(",") if x]
                i += 2
            elif argv[i] == "--compare":
                k, v = argv[i + 1].split("=", 1)
                compare[k] = v
                i += 2
            else:
                print("unknown arg: " + argv[i], file=sys.stderr)
                return 2
        report = verify_super(target, required, compare)
        import json
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print("unknown command: " + cmd, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
