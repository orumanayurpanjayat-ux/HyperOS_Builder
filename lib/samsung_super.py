#!/usr/bin/env python3
"""Small, self-contained Android liblp + sparse-image toolkit.

This is original code written for the Galaxy S24 Ultra (e3q) pipeline.  It
parses the exact AOSP liblp on-disk structures (metadata_format.h) and the
Android sparse image format, extracts logical partitions without first
unsparsing a 14 GB super image, and rebuilds checksummed metadata.  It only
supports the layout needed by e3q: one block device, A-only metadata slots.
"""
import bisect
import copy
import hashlib
import os
import struct

SECTOR_SIZE = 512
BLOCK_SIZE = 4096
GEOMETRY_OFFSET = 4096
BACKUP_GEOMETRY_OFFSET = 8192
GEOMETRY_SIZE = 4096
GEOMETRY_MAGIC = 0x616C4467
GEOMETRY_STRUCT_SIZE = 52
METADATA_OFFSET = 12288
HEADER_MAGIC = 0x414C5030
HEADER_V1_0_SIZE = 128
HEADER_V1_2_SIZE = 256
PARTITION_ENTRY_SIZE = 52
EXTENT_ENTRY_SIZE = 24
GROUP_ENTRY_SIZE = 48
BLOCK_DEVICE_ENTRY_SIZE = 64

SPARSE_MAGIC = 0xED26FF3A
SPARSE_HEADER_SIZE = 28
SPARSE_CHUNK_SIZE = 12
CHUNK_RAW = 0xCAC1
CHUNK_FILL = 0xCAC2
CHUNK_DONT_CARE = 0xCAC3
CHUNK_CRC32 = 0xCAC4

PARTITION_ATTR_READONLY = 1 << 0
PARTITION_ATTR_SLOT_SUFFIXED = 1 << 1
PARTITION_ATTR_UPDATED = 1 << 2
PARTITION_ATTR_DISABLED = 1 << 3
TARGET_LINEAR = 0
TARGET_ZERO = 1


class SuperError(Exception):
    pass


def align_up(value, alignment):
    if alignment <= 0:
        raise SuperError("invalid alignment: %r" % (alignment,))
    return (int(value) + alignment - 1) // alignment * alignment


def strip_slot_suffix(name):
    if len(name) > 2 and name[-2] == "_" and name[-1] in ("a", "b"):
        return name[:-2]
    return name


def _fixed_str(raw, what):
    s = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
    if not s:
        raise SuperError("empty %s" % what)
    return s


def _fixed_bytes(value, size, what):
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError:
        raise SuperError("%s is not ASCII: %r" % (what, value))
    if len(raw) > size:
        raise SuperError("%s is too long (%d > %d): %s" % (what, len(raw), size, value))
    return raw.ljust(size, b"\0")


def _sha256(data):
    return hashlib.sha256(data).digest()


# ---------------------------------------------------------------------------
# liblp geometry / metadata
# ---------------------------------------------------------------------------
class Geometry:
    def __init__(self, metadata_max_size, metadata_slot_count, logical_block_size, raw=None):
        self.metadata_max_size = int(metadata_max_size)
        self.metadata_slot_count = int(metadata_slot_count)
        self.logical_block_size = int(logical_block_size)
        self.raw = raw
        if self.metadata_max_size <= 0 or self.metadata_max_size % SECTOR_SIZE:
            raise SuperError("metadata_max_size is not sector aligned: %d" % self.metadata_max_size)
        if self.metadata_slot_count <= 0:
            raise SuperError("invalid metadata_slot_count: %d" % self.metadata_slot_count)
        if self.logical_block_size < SECTOR_SIZE or self.logical_block_size % SECTOR_SIZE:
            raise SuperError("invalid logical_block_size: %d" % self.logical_block_size)

    @property
    def metadata_region_size(self):
        return METADATA_OFFSET + 2 * self.metadata_slot_count * self.metadata_max_size

    def primary_metadata_offset(self, slot=0):
        if not 0 <= slot < self.metadata_slot_count:
            raise SuperError("invalid metadata slot %d" % slot)
        return METADATA_OFFSET + slot * self.metadata_max_size

    def backup_metadata_offset(self, slot=0):
        if not 0 <= slot < self.metadata_slot_count:
            raise SuperError("invalid metadata slot %d" % slot)
        return METADATA_OFFSET + self.metadata_slot_count * self.metadata_max_size + slot * self.metadata_max_size

    def copy_block(self):
        if self.raw is not None:
            return self.raw
        out = bytearray(GEOMETRY_SIZE)
        struct.pack_into("<II", out, 0, GEOMETRY_MAGIC, GEOMETRY_STRUCT_SIZE)
        struct.pack_into("<III", out, 40, self.metadata_max_size,
                         self.metadata_slot_count, self.logical_block_size)
        digest = _sha256(bytes(out[:GEOMETRY_STRUCT_SIZE]))
        out[8:40] = digest
        return bytes(out)


def parse_geometry_block(block):
    if len(block) < GEOMETRY_SIZE:
        raise SuperError("short geometry block")
    magic, struct_size = struct.unpack_from("<II", block, 0)
    if magic != GEOMETRY_MAGIC:
        raise SuperError("bad geometry magic 0x%08x" % magic)
    if struct_size != GEOMETRY_STRUCT_SIZE:
        raise SuperError("unsupported geometry struct size %d" % struct_size)
    tmp = bytearray(block[:struct_size])
    stored = bytes(tmp[8:40])
    tmp[8:40] = bytes(32)
    if _sha256(bytes(tmp)) != stored:
        raise SuperError("geometry checksum mismatch")
    max_size, slots, block_size = struct.unpack_from("<III", block, 40)
    return Geometry(max_size, slots, block_size, raw=bytes(block[:GEOMETRY_SIZE]))


def read_geometry(reader):
    errors = []
    for label, off in (("primary", GEOMETRY_OFFSET), ("backup", BACKUP_GEOMETRY_OFFSET)):
        try:
            block = reader.read_at(off, GEOMETRY_SIZE)
            return parse_geometry_block(block)
        except SuperError as exc:
            errors.append("%s geometry at %d: %s" % (label, off, exc))
    raise SuperError("no valid liblp geometry (%s)" % "; ".join(errors))


def _parse_table(tables, desc, entry_size, parser, label):
    off, count, esize = desc
    if esize != entry_size:
        raise SuperError("%s table entry size %d != %d" % (label, esize, entry_size))
    end = off + count * entry_size
    if off > len(tables) or end > len(tables):
        raise SuperError("%s table is out of bounds" % label)
    out = []
    for i in range(count):
        out.append(parser(tables[off + i * entry_size:off + (i + 1) * entry_size]))
    return out


def _parse_partition(raw):
    return {
        "name": _fixed_str(raw[0:36], "partition name"),
        "attributes": struct.unpack_from("<I", raw, 36)[0],
        "first_extent_index": struct.unpack_from("<I", raw, 40)[0],
        "num_extents": struct.unpack_from("<I", raw, 44)[0],
        "group_index": struct.unpack_from("<I", raw, 48)[0],
    }


def _parse_extent(raw):
    nsec, ttype, data, source = struct.unpack_from("<QIQI", raw, 0)
    return {"num_sectors": nsec, "target_type": ttype,
            "target_data": data, "target_source": source}


def _parse_group(raw):
    return {
        "name": _fixed_str(raw[0:36], "group name"),
        "flags": struct.unpack_from("<I", raw, 36)[0],
        "maximum_size": struct.unpack_from("<Q", raw, 40)[0],
    }


def _parse_block_device(raw):
    first, alignment, align_off, size = struct.unpack_from("<QIIQ", raw, 0)
    return {
        "first_logical_sector": first,
        "alignment": alignment,
        "alignment_offset": align_off,
        "size": size,
        "partition_name": _fixed_str(raw[24:60], "block device name"),
        "flags": struct.unpack_from("<I", raw, 60)[0],
    }


def parse_metadata_at(reader, geometry, offset, check_device_size=True):
    """Read and fully validate one metadata copy at |offset|."""
    base = reader.read_at(offset, HEADER_V1_0_SIZE)
    magic, major, minor, header_size = struct.unpack_from("<IHHI", base, 0)
    if magic != HEADER_MAGIC:
        raise SuperError("bad metadata header magic 0x%08x" % magic)
    if major != 10:
        raise SuperError("unsupported liblp major version %d" % major)
    if minor > 2:
        raise SuperError("unsupported liblp minor version %d" % minor)
    expected_size = HEADER_V1_0_SIZE if minor < 2 else HEADER_V1_2_SIZE
    if header_size != expected_size:
        raise SuperError("metadata header_size %d != %d" % (header_size, expected_size))
    header = reader.read_at(offset, header_size)
    stored_header_sha = bytes(header[12:44])
    htmp = bytearray(header)
    htmp[12:44] = bytes(32)
    if _sha256(bytes(htmp)) != stored_header_sha:
        raise SuperError("metadata header checksum mismatch")
    tables_size = struct.unpack_from("<I", header, 44)[0]
    stored_tables_sha = bytes(header[48:80])
    if tables_size > geometry.metadata_max_size:
        raise SuperError("metadata tables_size %d > metadata_max_size %d" %
                         (tables_size, geometry.metadata_max_size))
    tables = reader.read_at(offset + header_size, tables_size)
    if _sha256(tables) != stored_tables_sha:
        raise SuperError("metadata tables checksum mismatch")
    descs = [struct.unpack_from("<III", header, 80 + 12 * i) for i in range(4)]
    partitions = _parse_table(tables, descs[0], PARTITION_ENTRY_SIZE, _parse_partition, "partition")
    extents = _parse_table(tables, descs[1], EXTENT_ENTRY_SIZE, _parse_extent, "extent")
    groups = _parse_table(tables, descs[2], GROUP_ENTRY_SIZE, _parse_group, "group")
    block_devices = _parse_table(tables, descs[3], BLOCK_DEVICE_ENTRY_SIZE,
                                 _parse_block_device, "block_device")
    flags = struct.unpack_from("<I", header, 128)[0] if header_size >= 256 else 0

    if not block_devices:
        raise SuperError("metadata has no block devices")
    superdev = block_devices[0]
    if superdev["first_logical_sector"] * SECTOR_SIZE < geometry.metadata_region_size:
        raise SuperError("metadata region overlaps logical partitions")
    if (superdev["first_logical_sector"] + 1) * SECTOR_SIZE > superdev["size"]:
        raise SuperError("super block device is smaller than its first logical sector")
    if check_device_size and superdev["size"] > reader.size:
        raise SuperError("super image is truncated: metadata says %d bytes, file has %d" %
                         (superdev["size"], reader.size))

    valid_attrs = PARTITION_ATTR_READONLY | PARTITION_ATTR_SLOT_SUFFIXED
    if minor >= 1:
        valid_attrs |= PARTITION_ATTR_UPDATED | PARTITION_ATTR_DISABLED
    last_sector = superdev["size"] // SECTOR_SIZE
    for p in partitions:
        if p["attributes"] & ~valid_attrs:
            raise SuperError("partition %s has invalid attributes 0x%x" % (p["name"], p["attributes"]))
        if p["first_extent_index"] + p["num_extents"] > len(extents):
            raise SuperError("partition %s references out-of-range extents" % p["name"])
        if p["group_index"] >= len(groups):
            raise SuperError("partition %s references out-of-range group" % p["name"])
    for e in extents:
        if e["target_type"] not in (TARGET_LINEAR, TARGET_ZERO):
            raise SuperError("unsupported extent target type %d" % e["target_type"])
        if e["target_type"] == TARGET_LINEAR:
            if e["target_source"] >= len(block_devices):
                raise SuperError("extent references missing block device")
            start = e["target_data"]
            if start < superdev["first_logical_sector"] or start + e["num_sectors"] > last_sector:
                raise SuperError("extent [%d,+%d) is outside super device" %
                                 (start, e["num_sectors"]))
        elif e["target_source"] != 0 or e["target_data"] != 0:
            raise SuperError("zero extent has non-zero source/data")

    names = [p["name"] for p in partitions]
    if len(names) != len(set(names)):
        raise SuperError("duplicate partition names in metadata")

    return {
        "major_version": major,
        "minor_version": minor,
        "header_size": header_size,
        "flags": flags,
        "partitions": partitions,
        "extents": extents,
        "groups": groups,
        "block_devices": block_devices,
    }


def read_metadata(reader, geometry, slot=0, check_device_size=True):
    errors = []
    for label, off in (("primary", geometry.primary_metadata_offset(slot)),
                       ("backup", geometry.backup_metadata_offset(slot))):
        try:
            meta = parse_metadata_at(reader, geometry, off,
                                     check_device_size=check_device_size)
            meta["_offset"] = off
            return meta
        except SuperError as exc:
            errors.append("%s metadata at %d: %s" % (label, off, exc))
    raise SuperError("no valid metadata (%s)" % "; ".join(errors))


def _pack_partition(p):
    out = bytearray(PARTITION_ENTRY_SIZE)
    out[0:36] = _fixed_bytes(p["name"], 36, "partition name")
    struct.pack_into("<IIII", out, 36, p["attributes"], p["first_extent_index"],
                     p["num_extents"], p["group_index"])
    return bytes(out)


def _pack_extent(e):
    return struct.pack("<QIQI", e["num_sectors"], e["target_type"],
                       e["target_data"], e["target_source"])


def _pack_group(g):
    out = bytearray(GROUP_ENTRY_SIZE)
    out[0:36] = _fixed_bytes(g["name"], 36, "group name")
    struct.pack_into("<IQ", out, 36, g["flags"], g["maximum_size"])
    return bytes(out)


def _pack_block_device(b):
    out = bytearray(BLOCK_DEVICE_ENTRY_SIZE)
    struct.pack_into("<QIIQ", out, 0, b["first_logical_sector"], b["alignment"],
                     b["alignment_offset"], b["size"])
    out[24:60] = _fixed_bytes(b["partition_name"], 36, "block device name")
    struct.pack_into("<I", out, 60, b["flags"])
    return bytes(out)


def serialize_metadata(meta):
    """Serialize a metadata dict using the exact liblp table layout."""
    minor = meta["minor_version"]
    header_size = meta["header_size"]
    if minor > 2 or header_size != (HEADER_V1_0_SIZE if minor < 2 else HEADER_V1_2_SIZE):
        raise SuperError("inconsistent metadata version/header size")
    parts = b"".join(_pack_partition(p) for p in meta["partitions"])
    exts = b"".join(_pack_extent(e) for e in meta["extents"])
    grps = b"".join(_pack_group(g) for g in meta["groups"])
    devs = b"".join(_pack_block_device(d) for d in meta["block_devices"])
    tables = parts + exts + grps + devs
    off_p = 0
    off_e = len(parts)
    off_g = off_e + len(exts)
    off_d = off_g + len(grps)
    if off_d + len(devs) != len(tables):
        raise SuperError("internal table size error")
    hdr = bytearray(header_size)
    struct.pack_into("<IHHI", hdr, 0, HEADER_MAGIC, 10, minor, header_size)
    struct.pack_into("<I", hdr, 44, len(tables))
    hdr[48:80] = _sha256(tables)
    struct.pack_into("<III", hdr, 80, off_p, len(meta["partitions"]), PARTITION_ENTRY_SIZE)
    struct.pack_into("<III", hdr, 92, off_e, len(meta["extents"]), EXTENT_ENTRY_SIZE)
    struct.pack_into("<III", hdr, 104, off_g, len(meta["groups"]), GROUP_ENTRY_SIZE)
    struct.pack_into("<III", hdr, 116, off_d, len(meta["block_devices"]), BLOCK_DEVICE_ENTRY_SIZE)
    if header_size >= HEADER_V1_2_SIZE:
        struct.pack_into("<I", hdr, 128, meta.get("flags", 0))
    hdr[12:44] = _sha256(bytes(hdr))
    return bytes(hdr) + tables


def build_front_image(stock_head, geometry, metadata):
    """Return the bytes occupying [0, first_logical_sector*512)."""
    if len(stock_head) < GEOMETRY_SIZE * 2:
        raise SuperError("stock super_head.bin is too small")
    superdev = metadata["block_devices"][0]
    front_size = superdev["first_logical_sector"] * SECTOR_SIZE
    if front_size < geometry.metadata_region_size:
        raise SuperError("first logical sector overlaps metadata")
    if front_size > 64 * 1024 * 1024:
        raise SuperError("refusing unexpectedly large metadata front (%d bytes)" % front_size)
    front = bytearray(front_size)
    # Keep the reserved first 4 KiB (zeroes in practice) and both geometry copies verbatim.
    keep = min(len(stock_head), METADATA_OFFSET, front_size)
    front[:keep] = stock_head[:keep]
    geom = geometry.copy_block()
    front[GEOMETRY_OFFSET:GEOMETRY_OFFSET + GEOMETRY_SIZE] = geom
    front[BACKUP_GEOMETRY_OFFSET:BACKUP_GEOMETRY_OFFSET + GEOMETRY_SIZE] = geom
    blob = serialize_metadata(metadata)
    if len(blob) > geometry.metadata_max_size:
        raise SuperError("new metadata is %d bytes; metadata_max_size is only %d" %
                         (len(blob), geometry.metadata_max_size))
    padded = blob.ljust(geometry.metadata_max_size, b"\0")
    for slot in range(geometry.metadata_slot_count):
        poff = geometry.primary_metadata_offset(slot)
        boff = geometry.backup_metadata_offset(slot)
        front[poff:poff + len(padded)] = padded
        front[boff:boff + len(padded)] = padded
    # Any remaining bytes in the metadata area stay zero.
    return bytes(front)


# ---------------------------------------------------------------------------
# Android sparse images
# ---------------------------------------------------------------------------
class RawReader:
    def __init__(self, path):
        self.path = path
        self._f = open(path, "rb")
        self._f.seek(0, os.SEEK_END)
        self.size = self._f.tell()

    def read_at(self, offset, size):
        if offset < 0 or size < 0:
            raise SuperError("negative read")
        if offset + size > self.size:
            raise SuperError("read [%d,+%d) past end of %s (%d)" %
                             (offset, size, self.path, self.size))
        self._f.seek(offset)
        data = self._f.read(size)
        if len(data) != size:
            raise SuperError("short read from %s" % self.path)
        return data

    def close(self):
        self._f.close()


class SparseReader:
    def __init__(self, path):
        self.path = path
        self._f = open(path, "rb")
        self._f.seek(0, os.SEEK_END)
        self.file_size = self._f.tell()
        self._f.seek(0)
        hdr = self._f.read(SPARSE_HEADER_SIZE)
        if len(hdr) != SPARSE_HEADER_SIZE:
            raise SuperError("truncated sparse header")
        (magic, major, minor, fhdr, chdr, blk, total_blks,
         total_chunks, checksum) = struct.unpack("<IHHHHIIII", hdr)
        if magic != SPARSE_MAGIC:
            raise SuperError("bad sparse magic 0x%08x" % magic)
        if major != 1:
            raise SuperError("unsupported sparse major version %d" % major)
        if fhdr < SPARSE_HEADER_SIZE or chdr < SPARSE_CHUNK_SIZE:
            raise SuperError("invalid sparse header sizes")
        if blk < 512 or blk % 4 or (blk & (blk - 1)):
            raise SuperError("invalid sparse block size %d" % blk)
        self.fhdr = fhdr
        self.chdr = chdr
        self.block_size = blk
        self.total_blocks = total_blks
        self.total_chunks = total_chunks
        self.image_checksum = checksum
        self.size = total_blks * blk
        self._chunks = []
        self._starts = []
        pos = fhdr
        logical = 0
        for idx in range(total_chunks):
            if pos + chdr > self.file_size:
                raise SuperError("sparse chunk %d header is truncated" % idx)
            self._f.seek(pos)
            h = self._f.read(chdr)
            typ, reserved, nblk, total_sz = struct.unpack_from("<HHII", h, 0)
            if total_sz < chdr or pos + total_sz > self.file_size:
                raise SuperError("sparse chunk %d has invalid size %d" % (idx, total_sz))
            data_off = pos + chdr
            if typ == CHUNK_RAW:
                need = nblk * blk
                if total_sz < chdr + need:
                    raise SuperError("sparse RAW chunk %d is truncated" % idx)
                if nblk:
                    self._chunks.append((logical, nblk, "raw", data_off, 0))
                    self._starts.append(logical * blk)
                logical += nblk
            elif typ == CHUNK_FILL:
                if total_sz < chdr + 4:
                    raise SuperError("sparse FILL chunk %d is truncated" % idx)
                self._f.seek(data_off)
                fill = self._f.read(4)
                if len(fill) != 4:
                    raise SuperError("short sparse FILL value")
                if nblk:
                    self._chunks.append((logical, nblk, "fill",
                                         int.from_bytes(fill, "little"), 0))
                    self._starts.append(logical * blk)
                logical += nblk
            elif typ == CHUNK_DONT_CARE:
                if nblk:
                    self._chunks.append((logical, nblk, "zero", 0, 0))
                    self._starts.append(logical * blk)
                logical += nblk
            elif typ == CHUNK_CRC32:
                if total_sz < chdr + 4:
                    raise SuperError("sparse CRC32 chunk %d is truncated" % idx)
                # CRC chunks cover no logical blocks.
            else:
                raise SuperError("unknown sparse chunk type 0x%04x" % typ)
            if logical > total_blks:
                raise SuperError("sparse chunks exceed total block count")
            pos += total_sz
        if logical != total_blks:
            raise SuperError("sparse chunks cover %d blocks, expected %d" %
                             (logical, total_blks))

    def _find_chunk(self, block):
        i = bisect.bisect_right(self._starts, block * self.block_size) - 1
        if i < 0:
            raise SuperError("sparse block %d is not mapped" % block)
        return self._chunks[i]

    def read_at(self, offset, size):
        if offset < 0 or size < 0:
            raise SuperError("negative sparse read")
        if offset + size > self.size:
            raise SuperError("sparse read [%d,+%d) past end (%d)" %
                             (offset, size, self.size))
        out = bytearray()
        pos = offset
        end = offset + size
        blk = self.block_size
        while pos < end:
            blk_idx = pos // blk
            cstart, cblocks, kind, extra, _ = self._find_chunk(blk_idx)
            cbyte_start = cstart * blk
            cbyte_end = (cstart + cblocks) * blk
            take = min(end, cbyte_end) - pos
            rel = pos - cbyte_start
            if kind == "raw":
                self._f.seek(extra + rel)
                data = self._f.read(take)
                if len(data) != take:
                    raise SuperError("short read from sparse RAW chunk")
                out += data
            elif kind == "fill":
                pattern = extra.to_bytes(4, "little")
                phase = rel % 4
                reps = (phase + take + 3) // 4
                out += (pattern * reps)[phase:phase + take]
            else:
                out += bytes(take)
            pos += take
        return bytes(out)

    def close(self):
        self._f.close()


def open_image(path):
    with open(path, "rb") as f:
        head = f.read(4)
    if len(head) == 4 and struct.unpack("<I", head)[0] == SPARSE_MAGIC:
        return SparseReader(path)
    return RawReader(path)


class BytesReader:
    def __init__(self, data):
        self._data = bytes(data)
        self.size = len(self._data)

    def read_at(self, offset, size):
        if offset < 0 or size < 0:
            raise SuperError("negative read")
        if offset + size > self.size:
            raise SuperError("read [%d,+%d) past end of metadata head (%d)" %
                             (offset, size, self.size))
        return self._data[offset:offset + size]


def parse_head(path):
    """Parse super_head.bin (reserved + geometry + metadata region)."""
    with open(path, "rb") as f:
        data = f.read()
    reader = BytesReader(data)
    geometry = read_geometry(reader)
    metadata = read_metadata(reader, geometry, check_device_size=False)
    return data, geometry, metadata


class SuperImage:
    """Random-access view of a raw or Android-sparse super image."""

    def __init__(self, path, slot=0):
        self.path = path
        self.reader = open_image(path)
        try:
            self.geometry = read_geometry(self.reader)
            self.metadata = read_metadata(self.reader, self.geometry, slot)
            self.size = self.metadata["block_devices"][0]["size"]
            if self.size > self.reader.size:
                raise SuperError("super metadata size %d exceeds image size %d" %
                                 (self.size, self.reader.size))
        except Exception:
            self.reader.close()
            raise

    def close(self):
        self.reader.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def partition(self, name):
        for p in self.metadata["partitions"]:
            if p["name"] == name:
                return p
        raise SuperError("partition not found: %s" % name)

    def partition_size(self, name):
        p = self.partition(name)
        return self._partition_size(p)

    def _partition_size(self, p):
        first = p["first_extent_index"]
        return sum(e["num_sectors"] for e in
                   self.metadata["extents"][first:first + p["num_extents"]]) * SECTOR_SIZE

    def iter_partition(self, name, chunk_size=4 << 20):
        p = self.partition(name)
        first = p["first_extent_index"]
        for e in self.metadata["extents"][first:first + p["num_extents"]]:
            left = e["num_sectors"] * SECTOR_SIZE
            if e["target_type"] == TARGET_ZERO:
                zeros = bytes(min(chunk_size, left))
                while left:
                    n = min(len(zeros), left)
                    yield zeros[:n]
                    left -= n
                continue
            if e["target_source"] != 0:
                raise SuperError("extent on secondary block device is unsupported")
            off = e["target_data"] * SECTOR_SIZE
            while left:
                n = min(chunk_size, left)
                yield self.reader.read_at(off, n)
                off += n
                left -= n

    def extract_partition(self, name, out_path, chunk_size=4 << 20):
        size = self.partition_size(name)
        with open(out_path, "wb") as out:
            for chunk in self.iter_partition(name, chunk_size):
                out.write(chunk)
            out.truncate(size)
        return size


def unsparse(src, dst, chunk_size=4 << 20):
    reader = open_image(src)
    try:
        with open(dst, "wb") as out:
            pos = 0
            while pos < reader.size:
                n = min(chunk_size, reader.size - pos)
                out.write(reader.read_at(pos, n))
                pos += n
            out.truncate(reader.size)
    finally:
        reader.close()


def _emit_chunk(f, typ, blocks, data=b""):
    if blocks <= 0:
        return
    if typ in (CHUNK_RAW, CHUNK_FILL):
        total_sz = SPARSE_CHUNK_SIZE + len(data)
    else:
        total_sz = SPARSE_CHUNK_SIZE
    f.write(struct.pack("<HHII", typ, 0, blocks, total_sz))
    if data:
        f.write(data)


def write_sparse_image(path, total_size, regions, block_size=BLOCK_SIZE,
                       chunk_bytes=4 << 20):
    """Write an Android sparse image.

    regions: iterable of (offset, data_or_path, size).  offset and size must be
    block aligned; bytes/data files shorter than |size| are zero padded.
    """
    if total_size <= 0 or total_size % block_size:
        raise SuperError("sparse image size %d is not aligned to %d" % (total_size, block_size))
    if chunk_bytes % block_size:
        chunk_bytes -= chunk_bytes % block_size
    chunk_bytes = max(block_size, chunk_bytes)
    max_blocks = chunk_bytes // block_size
    regions = sorted([(int(o), d, int(s)) for o, d, s in regions], key=lambda x: x[0])
    cur = 0
    for off, _data, size in regions:
        if off % block_size or size % block_size:
            raise SuperError("region [%d,+%d) is not block aligned" % (off, size))
        if off < cur or off + size > total_size:
            raise SuperError("regions overlap or exceed sparse image")
        cur = off + size

    chunks = 0
    pos = 0
    with open(path, "wb") as f:
        f.write(bytes(SPARSE_HEADER_SIZE))

        def dontcare(nbytes):
            nonlocal chunks, pos
            left = nbytes
            while left:
                n = min(left, chunk_bytes)
                blocks = n // block_size
                _emit_chunk(f, CHUNK_DONT_CARE, blocks)
                chunks += 1
                left -= n
            pos += nbytes

        def zeros(nbytes):
            nonlocal chunks, pos
            left = nbytes
            while left:
                n = min(left, chunk_bytes)
                blocks = n // block_size
                _emit_chunk(f, CHUNK_FILL, blocks, bytes(4))
                chunks += 1
                left -= n
            pos += nbytes

        def data_chunk(buf):
            nonlocal chunks, pos
            blocks = len(buf) // block_size
            if buf.count(0) == len(buf):
                _emit_chunk(f, CHUNK_FILL, blocks, bytes(4))
            else:
                _emit_chunk(f, CHUNK_RAW, blocks, buf)
            chunks += 1
            pos += len(buf)

        def emit_bytes(data, size):
            # data may be shorter than size
            if len(data) > size:
                raise SuperError("region data is larger than its extent")
            mv = memoryview(data)
            done = 0
            while done < size:
                n = min(chunk_bytes, size - done)
                if done < len(mv):
                    part = bytes(mv[done:min(done + n, len(mv))])
                    if len(part) < n:
                        part += bytes(n - len(part))
                else:
                    part = bytes(n)
                data_chunk(part)
                done += n

        for off, data, size in regions:
            if off > pos:
                dontcare(off - pos)
            elif off < pos:
                raise SuperError("internal region ordering error")
            if isinstance(data, (bytes, bytearray, memoryview)):
                emit_bytes(bytes(data), size)
            else:
                with open(data, "rb") as src:
                    # A partition image can be shorter than its aligned extent.
                    left = size
                    while left:
                        n = min(chunk_bytes, left)
                        buf = bytearray(src.read(n))
                        if len(buf) < n:
                            buf += bytes(n - len(buf))
                        data_chunk(bytes(buf))
                        left -= n
        if total_size > pos:
            dontcare(total_size - pos)
        f.seek(0)
        f.write(struct.pack("<IHHHHIIII", SPARSE_MAGIC, 1, 0,
                            SPARSE_HEADER_SIZE, SPARSE_CHUNK_SIZE, block_size,
                            total_size // block_size, chunks, 0))


def write_raw_image(path, total_size, regions):
    """Write a raw image with holes for gaps (host-sparse)."""
    regions = sorted([(int(o), d, int(s)) for o, d, s in regions], key=lambda x: x[0])
    cur = 0
    with open(path, "wb") as out:
        out.truncate(total_size)
        for off, data, size in regions:
            if off < cur or off + size > total_size:
                raise SuperError("raw regions overlap or exceed image size")
            out.seek(off)
            if isinstance(data, (bytes, bytearray, memoryview)):
                if len(data) < size:
                    out.write(data)
                    out.write(bytes(size - len(data)))
                else:
                    out.write(memoryview(data)[:size])
            else:
                left = size
                with open(data, "rb") as src:
                    while left:
                        buf = src.read(min(left, 4 << 20))
                        if not buf:
                            break
                        out.write(buf)
                        left -= len(buf)
            cur = off + size
        out.truncate(total_size)


def compare_partition(super_img, name, file_path, chunk_size=4 << 20):
    """Return None if partition bytes equal file padded with zeroes, else an error."""
    psize = super_img.partition_size(name)
    fsize = os.path.getsize(file_path)
    if fsize > psize:
        return "source image %s (%d) is larger than partition %s (%d)" % (
            file_path, fsize, name, psize)
    pos = 0
    with open(file_path, "rb") as src:
        for chunk in super_img.iter_partition(name, chunk_size):
            off = 0
            while off < len(chunk):
                n = min(len(chunk) - off, chunk_size)
                fd = src.read(n)
                if len(fd) < n:
                    fd += bytes(n - len(fd))
                a = chunk[off:off + n]
                if a != fd:
                    return "partition %s differs from %s at partition offset %d" % (
                        name, file_path, pos + off)
                off += n
            pos += len(chunk)
    return None
