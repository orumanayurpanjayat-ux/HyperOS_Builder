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
NOT_OURS = {"mnt", "data", "storage", "vendor", "odm", "metadata"}
PARTITIONS = {"system", "system_ext", "product", "system_dlkm", "vendor_dlkm", "odm_dlkm"}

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
        parts = mnt.strip("/").split("/")
        if not mnt.startswith("/") or fstype in ("emmc", "swap") or parts[0] in NOT_OURS:
            continue
        if len(parts) == 1 and parts[0] in PARTITIONS: continue
        if parts[0] in ("product", "system_ext"): part, rel = parts[0], "/".join(parts[1:])
        else: part, rel = "system", "/".join(parts)
        dst = os.path.join(work, part, rel)
        if os.path.isdir(dst) and not os.path.islink(dst): continue
        if os.path.lexists(dst): os.remove(dst)
        os.makedirs(dst)
        # a replaced symlink keeps its old fs_config mode, so set it
        fsc = os.path.join(work, "config", part + "_fs_config")
        ent, order = ec.load_fs_config(fsc)
        key = part + "/" + rel
        if key in ent:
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
def policy_files(work):
    s = work + "/system/system/etc/selinux"
    se = work + "/system_ext/etc/selinux"
    pr = work + "/product/etc/selinux"
    ve = work + "/vendor/etc/selinux"
    od = work + "/odm/etc/selinux"
    v = "".join(lines(ve + "/plat_sepolicy_vers.txt")).strip()
    if not v: die("stock vendor has no plat_sepolicy_vers.txt")
    for need in (s + "/plat_sepolicy.cil", s + "/mapping/%s.cil" % v,
                 ve + "/vendor_sepolicy.cil", ve + "/plat_pub_versioned.cil"):
        if not os.path.isfile(need):
            die("missing %s: this HyperOS cannot run vendor policy %s" % (need[len(work)+1:], v))
    g = "".join(lines(ve + "/genfs_labels_version.txt")).strip()
    # same order as init/selinux.cpp
    order = [s + "/mapping/%s.compat.cil" % v, se + "/system_ext_sepolicy.cil",
             se + "/mapping/%s.cil" % v, se + "/mapping/%s.compat.cil" % v,
             pr + "/product_sepolicy.cil", pr + "/mapping/%s.cil" % v,
             ve + "/plat_pub_versioned.cil", ve + "/vendor_sepolicy.cil",
             od + "/odm_sepolicy.cil", s + "/plat_sepolicy_genfs_%s.cil" % g]
    head = [s + "/plat_sepolicy.cil", s + "/mapping/%s.cil" % v]
    donor = [head[0], se + "/system_ext_sepolicy.cil", pr + "/product_sepolicy.cil"]
    stock = [ve + "/vendor_sepolicy.cil", od + "/odm_sepolicy.cil"]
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

def fix_property_contexts(work, cil):
    types = set()
    for f in cil:
        for l in lines(f):
            types.update(re.findall(r"\((?:type|typealias)\s+([A-Za-z0-9_.]+)\)", l))
    # stock first: on a clash the donor line is the one dropped
    files = ["vendor/etc/selinux/vendor_property_contexts",
             "odm/etc/selinux/odm_property_contexts",
             "system/system/etc/selinux/plat_property_contexts",
             "system_ext/etc/selinux/system_ext_property_contexts",
             "product/etc/selinux/product_property_contexts"]
    seen = set()
    for rel in files:
        ls = lines(work + "/" + rel); out = []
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
        if len(out) != len(ls): save(work + "/" + rel, out)

def secilc(head, rest):
    with tempfile.NamedTemporaryFile() as out:
        cmd = ["secilc", head[0], "-m", "-M", "true", "-G", "-N", "-c", "30"] + head[1:] + \
              ["-o", out.name, "-f", os.devnull] + rest
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace")

def check(work):
    head, rest, donor, stock = policy_files(work)
    fix_genfs(donor, stock)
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
