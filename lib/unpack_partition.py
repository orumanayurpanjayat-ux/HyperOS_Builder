#!/usr/bin/env python3
"""Unpack an EROFS or ext4 partition image for the Samsung donor path.

usage: unpack_partition.py <image> <workdir> <part> [--extract-erofs PATH]

Sparse images are unsparsed first by content.  EROFS is unpacked with the
bundled extract.erofs.  ext4 is unpacked with debugfs, and its uid/gid/mode/
SELinux xattrs are converted into the same fs_config/file_contexts format
that extract.erofs writes so the repack step does not need e2fsdroid.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import samsung_super as ss  # noqa: E402

EROFS_MAGIC = b"\xe2\xe1\xf5\xe0"
EXT4_MAGIC = b"\x53\xef"
TYPE_MASK = 0o170000
TYPE_DIR = 0o040000
FC_ESCAPE = ".+[](){}^$?*|\\"
DEFAULT_LABELS = {
    "system": "u:object_r:system_file:s0",
    "system_ext": "u:object_r:system_file:s0",
    "product": "u:object_r:system_file:s0",
    "vendor": "u:object_r:vendor_file:s0",
    "odm": "u:object_r:vendor_file:s0",
}
DEBUGFS_CMD_RE = re.compile(r"^debugfs: (.*)$")
DEBUGFS_EA_GET_RE = re.compile(r"^ea_get -x <(\d+)>")
DEBUGFS_LS_RE = re.compile(r"^ls -p <(\d+)>")
SELINUX_HEX_RE = re.compile(
    r"security\.selinux\s+\(\d+\)\s+=\s+([0-9a-fA-F ]+)")


def die(msg):
    sys.exit("ERROR: " + msg)


def log(msg):
    print(msg, flush=True)


def fc_escape(path):
    return "".join("\\" + c if c in FC_ESCAPE else c for c in path)


def _magic_at(path, off, n):
    with open(path, "rb") as f:
        f.seek(off)
        return f.read(n)


def detect_fs(path):
    if _magic_at(path, 1024, 4) == EROFS_MAGIC:
        return "erofs"
    if _magic_at(path, 1024 + 56, 2) == EXT4_MAGIC:
        return "ext4"
    return None


def _parse_ls_p(output):
    entries = []
    for line in output.splitlines():
        if not line.startswith("/"):
            continue
        fields = line.split("/")
        # /inode/mode/uid/gid/name/size/  (directories have an empty size)
        if len(fields) < 6:
            continue
        try:
            inode = int(fields[1])
            mode = int(fields[2], 8)
            uid = int(fields[3])
            gid = int(fields[4])
        except ValueError:
            continue
        name = fields[5]
        entries.append((inode, mode, uid, gid, name))
    return entries


def _debugfs_batch(image, commands):
    """Run a list of debugfs requests in one process and return the output.

    debugfs echoes every command from -f scripts as "debugfs: <cmd>" (stderr),
    which lets us associate ea_get/ls output with its inode even when an
    xattr is absent.  Keep stderr merged into stdout so the ordering holds.
    """
    fd, script = tempfile.mkstemp(prefix=".debugfs_", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for c in commands:
                f.write(c + "\n")
        p = subprocess.run(["debugfs", "-f", script, image],
                           stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT,
                           text=True, errors="replace")
        return p.stdout
    finally:
        try:
            os.remove(script)
        except OSError:
            pass


def _parse_debugfs_batch(output):
    """Return ({inode: label}, {inode: [(child_ino, mode, uid, gid, name)]})."""
    labels = {}
    listings = {}
    kind = None
    cur_ino = None
    for line in output.splitlines():
        m = DEBUGFS_CMD_RE.match(line)
        if m:
            cmd = m.group(1).strip()
            me = DEBUGFS_EA_GET_RE.match(cmd)
            ml = DEBUGFS_LS_RE.match(cmd)
            if me:
                kind, cur_ino = "ea", int(me.group(1))
            elif ml:
                kind, cur_ino = "ls", int(ml.group(1))
            else:
                kind, cur_ino = None, None
            continue
        if kind == "ea":
            mm = SELINUX_HEX_RE.search(line)
            if mm:
                try:
                    raw = bytes.fromhex(mm.group(1).strip())
                    label = raw.rstrip(b"\0").decode("utf-8", "replace")
                except ValueError:
                    label = ""
                if label:
                    labels[cur_ino] = label
        elif kind == "ls" and line.startswith("/"):
            listings.setdefault(cur_ino, []).extend(_parse_ls_p(line))
    return labels, listings


def _query_children(image, parent_entries):
    """Batch-query labels for all child inodes and listings for child dirs."""
    child_inodes = set()
    dir_inodes = set()
    for _ino, mode, _uid, _gid, name in parent_entries:
        if name in (".", "..") or not name:
            continue
        ino = _ino
        child_inodes.add(ino)
        if (mode & TYPE_MASK) == TYPE_DIR:
            dir_inodes.add(ino)
    cmds = []
    for ino in sorted(child_inodes):
        cmds.append("ea_get -x <%d> security.selinux" % ino)
    for ino in sorted(dir_inodes):
        cmds.append("ls -p <%d>" % ino)
    if not cmds:
        return {}, {}
    return _parse_debugfs_batch(_debugfs_batch(image, cmds))


def unpack_ext4(image, work, part):
    if not shutil.which("debugfs"):
        die("debugfs (e2fsprogs) is required to unpack ext4 images")
    part_dir = os.path.join(work, part)
    if os.path.exists(part_dir):
        shutil.rmtree(part_dir)
    os.makedirs(part_dir)
    config_dir = os.path.join(work, "config")
    os.makedirs(config_dir, exist_ok=True)
    for fname in (part + "_fs_config", part + "_file_contexts", part + "_fs_options"):
        p = os.path.join(config_dir, fname)
        if os.path.exists(p):
            os.remove(p)
    quoted_dir = part_dir.replace("\\", "\\\\").replace('"', '\\"')
    p = subprocess.run(["debugfs", image, "-R", 'rdump / "%s"' % quoted_dir],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, errors="replace")
    if p.returncode != 0 or not os.listdir(part_dir):
        die("debugfs rdump failed for %s: %s" %
            (image, (p.stderr or p.stdout).strip()))
    lost = os.path.join(part_dir, "lost+found")
    if os.path.isdir(lost):
        shutil.rmtree(lost)

    default_label = DEFAULT_LABELS.get(part, "u:object_r:system_file:s0")

    # Root inode is 2 on ext2/3/4.  One debugfs invocation gets the root
    # SELinux label (if any) and the root directory listing.
    labels, listings = _parse_debugfs_batch(
        _debugfs_batch(image, ["ea_get -x <2> security.selinux", "ls -p <2>"]))
    root_entries = listings.get(2, [])
    root_meta = None
    for ino, mode, uid, gid, name in root_entries:
        if name == ".":
            root_meta = (ino, mode, uid, gid)
            break
    if root_meta is None:
        root_meta = (2, TYPE_DIR | 0o755, 0, 0)
    root_label = labels.get(2) or default_label

    fsc_lines = [
        "/ 0 0 0755",
        "%s/ %d %d %04o" % (part, root_meta[2], root_meta[3],
                            root_meta[1] & 0o7777),
    ]
    fc_lines = [
        "/ %s" % root_label,
        "/%s %s" % (part, root_label),
        "/%s/ %s" % (fc_escape(part), root_label),
    ]
    seen = set()

    # Breadth-first by directory level so all inode lookups at a level are
    # batched into a single debugfs process (ext4 system images can contain
    # tens of thousands of files).
    current_dirs = [(2, "", root_label, root_entries)]
    while current_dirs:
        level_entries = []
        for _ino, _rel, _label, entries in current_dirs:
            for ino, mode, uid, gid, name in entries:
                if name in (".", "..") or not name or "/" in name:
                    continue
                level_entries.append((ino, mode, uid, gid, name))
        labels, listings = _query_children(image, level_entries)
        next_dirs = []
        for ino, rel, label, entries in current_dirs:
            for child_ino, mode, uid, gid, name in entries:
                if name in (".", "..") or not name or "/" in name:
                    continue
                child_rel = (rel + "/" + name) if rel else name
                if child_rel in seen:
                    continue
                seen.add(child_rel)
                child_label = labels.get(child_ino) or label
                key = "%s/%s" % (part, child_rel)
                fsc_lines.append("%s %d %d %04o" %
                                 (key, uid, gid, mode & 0o7777))
                fc_lines.append("/%s %s" %
                                (fc_escape(part + "/" + child_rel), child_label))
                if (mode & TYPE_MASK) == TYPE_DIR:
                    next_dirs.append((child_ino, child_rel, child_label,
                                      listings.get(child_ino, [])))
        current_dirs = next_dirs

    with open(os.path.join(config_dir, part + "_fs_config"), "w", encoding="utf-8") as f:
        f.write("\n".join(fsc_lines) + "\n")
    with open(os.path.join(config_dir, part + "_file_contexts"), "w", encoding="utf-8") as f:
        f.write("\n".join(fc_lines) + "\n")
    log("  ext4: %d entries, fs_config/file_contexts generated" % len(seen))


def unpack_erofs(image, work, part, extract_tool):
    if not os.path.isfile(extract_tool) or not os.access(extract_tool, os.X_OK):
        die("extract.erofs not executable: " + extract_tool)
    part_dir = os.path.join(work, part)
    if os.path.exists(part_dir):
        shutil.rmtree(part_dir)
    cfg = os.path.join(work, "config")
    if os.path.isdir(cfg):
        for f in os.listdir(cfg):
            if f.startswith(part + "_"):
                os.remove(os.path.join(cfg, f))
    p = subprocess.run([extract_tool, "-i", image, "-x", "-s", "-f", "-o", work],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, errors="replace")
    if p.returncode != 0 or not os.path.isdir(part_dir):
        die("extract.erofs failed: %s" % ((p.stderr or p.stdout).strip()))
    if not os.path.isfile(os.path.join(cfg, part + "_fs_config")):
        die("extract.erofs did not produce config/%s_fs_config" % part)
    log("  erofs: unpacked with bundled extract.erofs")


def main(argv):
    if len(argv) < 3:
        die("usage: unpack_partition.py <image> <workdir> <part> [--extract-erofs PATH]")
    image, work, part = os.path.abspath(argv[0]), os.path.abspath(argv[1]), argv[2]
    tool = os.path.join(HERE, "..", "bin", "Linux", "x86_64", "extract.erofs")
    if "--extract-erofs" in argv:
        tool = argv[argv.index("--extract-erofs") + 1]
    if not os.path.isfile(image):
        die("image not found: " + image)
    os.makedirs(work, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=".unpack_%s_" % part, dir=work)
    try:
        # extract.erofs names its output directory from the image basename,
        # so it must see an input file called <part>.img.
        raw = os.path.join(tmp, part + ".img")
        try:
            reader = ss.open_image(image)
            sparse = isinstance(reader, ss.SparseReader)
            reader.close()
        except ss.SuperError as exc:
            die("cannot read donor image %s: %s" % (image, exc))
        if sparse:
            log("  unsparsing %s" % os.path.basename(image))
            try:
                ss.unsparse(image, raw)
            except ss.SuperError as exc:
                die("cannot unsparse %s: %s" % (image, exc))
        elif os.path.basename(image) == part + ".img":
            raw = image
        else:
            try:
                os.link(image, raw)
            except OSError:
                try:
                    os.symlink(image, raw)
                except OSError:
                    shutil.copyfile(image, raw)
        fs = detect_fs(raw)
        if fs == "erofs":
            unpack_erofs(raw, work, part, tool)
        elif fs == "ext4":
            log("  %s is ext4" % os.path.basename(image))
            unpack_ext4(raw, work, part)
        else:
            magic = _magic_at(raw, 0, 8).hex()
            die("unsupported donor filesystem for %s (head=%s, expected EROFS or ext4)" %
                (part, magic))
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
