#!/usr/bin/env python3
"""Fixes and pre-flash checks for HyperOS on a Samsung vendor.
usage: samsung_fixups.py mounts|services|check <work>
mounts: create the mount points the stock vendor fstab expects.
services: switch off vendor services that need One UI.
check:  remove SELinux clashes, then compile the policy the way init will."""
import glob, os, re, shutil, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import erofs_config as ec

def die(m): sys.exit("ERROR: " + m)
def note(m): print("    " + m, flush=True)

def lines(path):
    if not os.path.isfile(path): return []
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        return f.read().split("\n")

def save(path, ls):
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write("\n".join(ls))

# ---- mount points ---------------------------------------------------------
# Only nested mount points that live inside a partition we build. Top-level
# paths such as /cache, /prism, /optics or /efs are separate partitions, not
# directories inside system.img.
MOUNT_PARTS = ("system", "system_ext", "product", "vendor", "odm")

def mounts(work):
    entries = []
    for f in sorted(glob.glob(work + "/vendor/etc/fstab*")):
        for l in lines(f):
            c = l.split()
            if len(c) >= 4 and not c[0].startswith("#"): entries.append(c)
    if not entries: die("no fstab in stock vendor/etc; cannot verify mount points")
    for p in ("system", "system_ext", "product"):
        types = {c[2] for c in entries if c[1] == "/" + p}
        if types and "erofs" not in types:
            die("stock fstab mounts /%s only as %s; EROFS images would not boot" % (p, "/".join(types)))
    for c in entries:
        mnt, fstype = c[1], c[2]
        if not mnt.startswith("/") or fstype in ("emmc", "swap"):
            continue
        parts = [x for x in mnt.split("/") if x]
        if len(parts) < 2 or parts[0] not in MOUNT_PARTS:
            continue
        part, rel = parts[0], "/".join(parts[1:])
        part_dir = os.path.join(work, part)
        if not os.path.isdir(part_dir):
            continue
        dst = os.path.join(part_dir, rel)
        if os.path.isdir(dst) and not os.path.islink(dst): continue
        if os.path.lexists(dst): os.remove(dst)
        os.makedirs(dst)
        # a replaced symlink keeps its old fs_config mode, so set it
        os.makedirs(os.path.join(work, "config"), exist_ok=True)
        fsc = os.path.join(work, "config", part + "_fs_config")
        ent, order = ec.load_fs_config(fsc)
        key = part + "/" + rel
        if key not in ent:
            order.append(key)
        ent[key] = ["0", "0", "0755"]
        save(fsc, [" ".join([k] + ent[k]) for k in order] + [""])
        note("mount point added: %s (in %s.img)" % (mnt, part))

# ---- vendor services ------------------------------------------------------
def services(work):
    # VaultKeeper expects One UI; LineageOS ships without it
    for part in ("vendor", "odm"):
        for rc in glob.glob("%s/%s/etc/init/**/*.rc" % (work, part), recursive=True):
            out, skip, hit = [], False, False
            for l in lines(rc):
                if l.split()[:1] in (["service"], ["on"], ["import"]):
                    skip = l.split()[0] == "service" and "vaultkeeper" in l.lower()
                    if skip:
                        hit = True
                        note("disabled service %s (%s)" % (l.split()[1], os.path.basename(rc)))
                if not skip: out.append(l)
            if hit: save(rc, out)

# ---- SELinux --------------------------------------------------------------
def system_root(work):
    """The donor system root: EROFS extracts as work/system/system, ext4 as work/system."""
    nested = os.path.join(work, "system", "system")
    flat = os.path.join(work, "system")
    if os.path.isfile(os.path.join(nested, "build.prop")): return nested
    if os.path.isfile(os.path.join(flat, "build.prop")): return flat
    if os.path.isdir(os.path.join(nested, "etc", "selinux")): return nested
    if os.path.isdir(os.path.join(flat, "etc", "selinux")): return flat
    return nested if os.path.isdir(nested) else flat

def policy_files(work):
    s = os.path.join(system_root(work), "etc", "selinux")
    se = os.path.join(work, "system_ext", "etc", "selinux")
    pr = os.path.join(work, "product", "etc", "selinux")
    ve = os.path.join(work, "vendor", "etc", "selinux")
    od = os.path.join(work, "odm", "etc", "selinux")
    v = "".join(lines(os.path.join(ve, "plat_sepolicy_vers.txt"))).strip()
    if not v: die("stock vendor has no plat_sepolicy_vers.txt")
    for need in (os.path.join(s, "plat_sepolicy.cil"),
                 os.path.join(s, "mapping", "%s.cil" % v),
                 os.path.join(ve, "vendor_sepolicy.cil"),
                 os.path.join(ve, "plat_pub_versioned.cil")):
        if not os.path.isfile(need):
            die("missing %s: this HyperOS cannot run vendor policy %s" %
                (os.path.relpath(need, work), v))
    g = "".join(lines(os.path.join(ve, "genfs_labels_version.txt"))).strip()
    # same order as init/selinux.cpp
    order = [os.path.join(s, "mapping", "%s.compat.cil" % v),
             os.path.join(se, "system_ext_sepolicy.cil"),
             os.path.join(se, "mapping", "%s.cil" % v),
             os.path.join(se, "mapping", "%s.compat.cil" % v),
             os.path.join(pr, "product_sepolicy.cil"),
             os.path.join(pr, "mapping", "%s.cil" % v),
             os.path.join(ve, "plat_pub_versioned.cil"),
             os.path.join(ve, "vendor_sepolicy.cil"),
             os.path.join(od, "odm_sepolicy.cil"),
             os.path.join(s, "plat_sepolicy_genfs_%s.cil" % g)]
    head = [os.path.join(s, "plat_sepolicy.cil"),
            os.path.join(s, "mapping", "%s.cil" % v)]
    donor = [head[0], os.path.join(se, "system_ext_sepolicy.cil"),
             os.path.join(pr, "product_sepolicy.cil")]
    stock = [os.path.join(ve, "vendor_sepolicy.cil"),
             os.path.join(od, "odm_sepolicy.cil")]
    return head, [f for f in order if os.path.isfile(f)], \
        [f for f in donor if os.path.isfile(f)], [f for f in stock if os.path.isfile(f)]

GENFS = re.compile(r'^\s*\(genfscon\s+("[^"]*"|\S+)\s+("[^"]*"|\S+)\s+.*?\(\s*\S+\s+\S+\s+(\S+)')

def genfs_key(l):
    m = GENFS.match(l)
    return ((m.group(1).strip('"'), m.group(2).strip('"')), m.group(3)) if m else (None, None)

def fix_genfs(donor, stock):
    keep = {}
    for f in stock:
        for l in lines(f):
            k, t = genfs_key(l)
            if k: keep[k] = t
    for f in donor:
        ls = lines(f); out = []
        for l in ls:
            k, t = genfs_key(l)
            if k and k in keep and keep[k] != t:
                note("removed clashing genfscon %s %s (%s)" % (k[0], k[1], os.path.basename(f)))
            else: out.append(l)
        if len(out) != len(ls): save(f, out)

def fix_s24u_battery_typealias(work, platform_cil):
    """Drop the API-34 e3q alias when a newer donor owns the public type name.

    The DZG1 S24 Ultra vendor policy aliases the Android-14 public
    |sysfs_battery_supply| type to its private |vendor_sysfs_battery_supply|.
    Newer donor policies declare |sysfs_battery_supply| themselves, so keeping
    that compatibility alias makes secilc reject the merged policy. Vendor
    rules and genfs labels already use the private vendor type; remove only
    the obsolete alias pair and retain that type and its rules.
    """
    vendor = os.path.join(work, "vendor", "etc", "selinux", "vendor_sepolicy.cil")
    if not os.path.isfile(vendor):
        return
    platform_types = set()
    type_decl = re.compile(r"^\s*\(type\s+([A-Za-z0-9_.]+)(?:\s|\))")
    for path in platform_cil:
        for line in lines(path):
            match = type_decl.match(line)
            if match:
                platform_types.add(match.group(1))
    if "sysfs_battery_supply" not in platform_types:
        return

    vendor_lines = lines(vendor)
    alias = re.compile(r"^\s*\(typealias\s+sysfs_battery_supply\)\s*$")
    actual = re.compile(
        r"^\s*\(typealiasactual\s+sysfs_battery_supply\s+vendor_sysfs_battery_supply\)\s*$"
    )
    alias_count = sum(bool(alias.match(line)) for line in vendor_lines)
    actual_count = sum(bool(actual.match(line)) for line in vendor_lines)
    exact_refs = sum(
        len(re.findall(r"(?<![A-Za-z0-9_])sysfs_battery_supply(?![A-Za-z0-9_])", line))
        for line in vendor_lines
    )
    if alias_count != 1 or actual_count != 1 or exact_refs != 2:
        note("kept S24U sysfs_battery_supply alias: vendor policy has an unexpected layout")
        return

    save(vendor, [line for line in vendor_lines if not alias.match(line) and not actual.match(line)])
    note("removed obsolete API-34 sysfs_battery_supply alias; retained vendor_sysfs_battery_supply")

def fix_property_contexts(work, cil):
    types = set()
    for f in cil:
        for l in lines(f):
            types.update(re.findall(r"\((?:type|typealias)\s+([A-Za-z0-9_.]+)\)", l))
    # stock first: on a clash the donor line is the one dropped
    files = [os.path.join(work, "vendor", "etc", "selinux", "vendor_property_contexts"),
             os.path.join(work, "odm", "etc", "selinux", "odm_property_contexts"),
             os.path.join(system_root(work), "etc", "selinux", "plat_property_contexts"),
             os.path.join(work, "system_ext", "etc", "selinux", "system_ext_property_contexts"),
             os.path.join(work, "product", "etc", "selinux", "product_property_contexts")]
    seen = set()
    for path in files:
        rel = os.path.relpath(path, work)
        ls = lines(path); out = []
        for l in ls:
            c = l.split("#", 1)[0].split()
            if len(c) >= 2:
                key = (c[0], "exact" if c[2:3] == ["exact"] else "prefix")
                bits = c[1].split(":")
                t = bits[2] if len(bits) > 2 else ""
                if key in seen:
                    note("removed duplicate property %s (%s)" % (c[0], rel)); continue
                if t not in types:
                    note("removed property %s, unknown type %s (%s)" % (c[0], t, rel)); continue
                seen.add(key)
            out.append(l)
        if len(out) != len(ls): save(path, out)

def secilc(head, rest):
    with tempfile.NamedTemporaryFile() as out:
        cmd = ["secilc", head[0], "-m", "-M", "true", "-G", "-N", "-c", "30"] + head[1:] + \
              ["-o", out.name, "-f", os.devnull] + rest
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace")

def check(work):
    head, rest, donor, stock = policy_files(work)
    fix_genfs(donor, stock)
    fix_s24u_battery_typealias(work, head + donor[1:])
    fix_property_contexts(work, head + rest)
    if not shutil.which("secilc"):
        note("WARNING: secilc not installed, SELinux policy NOT verified"); return
    # donor alone first, to tell an old secilc apart from a real clash
    b = secilc(donor[:1], donor[1:])
    if b.returncode:
        note("WARNING: this secilc cannot read the HyperOS policy, NOT verified:\n"
             + b.stderr.strip()[-600:]); return
    r = secilc(head, rest)
    if r.returncode:
        msg = (r.stderr or r.stdout).strip()[-3000:]
        if os.environ.get("SKIP_CHECKS") == "1": note("WARNING: policy failed:\n" + msg)
        else: die("SELinux policy does not compile, the phone would not boot:\n" + msg)
    else:
        note("SELinux policy compiles")

if __name__ == "__main__":
    {"mounts": mounts, "services": services, "check": check}[sys.argv[1]](sys.argv[2])
