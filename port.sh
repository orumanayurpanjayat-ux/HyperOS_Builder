#!/usr/bin/env bash
# HyperOS (2-4) -> OnePlus / Galaxy S24 Ultra auto-porter (multi-device; see devices/).
#   ./port.sh --device <OnePlus13|OnePlus15|GalaxyS24Ultra> --stock <stock-rom> --hyperos <hyperos-rom>
# Inputs: URL, zip, payload.bin or an unpacked directory.
#   --vendor <vendor.img>  use this vendor image instead of the stock ROM's
#   --debug                USB debugging on from boot, no prompt (for logs)

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
EROFS_BIN="$HERE/bin/Linux/x86_64"
MKFS="$EROFS_BIN/mkfs.erofs"
EXTRACT="$EROFS_BIN/extract.erofs"
FIXES="$HERE/fixes"
PY="${PYTHON:-python3}"
SIG="palaziks"

PACK_PARTS=(system system_ext product vendor odm)

log() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
run() { log "+ $*"; "$@"; }
# run a noisy tool quietly: swallow its output, but dump it if it fails
quiet_run() {
    local lf; lf="$(mktemp)"
    if "$@" >"$lf" 2>&1; then
        rm -f "$lf"
    else
        local rc=$?; cat "$lf"; rm -f "$lf"; return $rc
    fi
}

# args
DEVICE=""; STOCK=""; HOS4=""; WORK="work"; OUT="out"; RES="$HERE/RES"
RES_OVERRIDDEN=0
NAME=""; KEEP_WORK=0; DEBUG=0; VENDOR_IMG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --device) DEVICE="$2"; shift 2;;
        --stock) STOCK="$2"; shift 2;;
        --hos4|--hyperos) HOS4="$2"; shift 2;;
        --work) WORK="$2"; shift 2;;
        --out) OUT="$2"; shift 2;;
        --res) RES="$2"; RES_OVERRIDDEN=1; shift 2;;
        --name) NAME="$2"; shift 2;;
        --keep-work) KEEP_WORK=1; shift;;
        --vendor) VENDOR_IMG="$2"; shift 2;;
        --debug) DEBUG=1; shift;;
        -h|--help) grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
        *) die "unknown arg: $1";;
    esac
done
[ -n "$DEVICE" ] || die "--device is required (a name under devices/, e.g. OnePlus13, OnePlus15 or GalaxyS24Ultra)"
[ -f "$HERE/devices/$DEVICE/device.conf" ] || die "unknown device: $DEVICE (see devices/)"
[ -n "$STOCK" ] || die "--stock is required (stock firmware/ROM matching the device)"
[ -n "$HOS4" ] || die "--hyperos is required (HyperOS 2-4 ROM)"
if [ -z "$NAME" ]; then
    NAME="HyperOS-$DEVICE-port"
    if [ "$DEBUG" -eq 1 ]; then NAME="$NAME-debug"; fi
fi
[ -z "$VENDOR_IMG" ] || [ -f "$VENDOR_IMG" ] || die "--vendor: no such file: $VENDOR_IMG"

# load devices/<DEVICE>/device.conf (key=value) into DEV_<key> vars
while IFS= read -r line; do
    line="${line%$'\r'}"
    case "$line" in ""|\#*) continue;; esac
    case "$line" in *=*) : ;; *) continue;; esac
    k="${line%%=*}"; v="${line#*=}"
    k="$(printf '%s' "$k" | tr -d '[:space:]')"
    v="$(printf '%s' "$v" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    [ -n "$k" ] && eval "DEV_${k}=\$v"
done < "$HERE/devices/$DEVICE/device.conf"
FAMILY="${DEV_family:-oneplus}"
# Samsung must never inherit OnePlus fixes or overlays. The S24U path keeps
# vendor_dlkm/system_dlkm raw, but applies device-local patches to vendor/odm.
if [ "$FAMILY" = samsung ]; then
    FIXES="$HERE/devices/$DEVICE/fixes"
    if [ "$RES_OVERRIDDEN" -eq 0 ]; then
        RES="$HERE/devices/$DEVICE/RES"
    fi
fi
[ -x "$MKFS" ] || die "missing $MKFS"
[ -x "$EXTRACT" ] || die "missing $EXTRACT"

WORK="$(mkdir -p "$WORK" && cd "$WORK" && pwd)"
OUT="$(mkdir -p "$OUT" && cd "$OUT" && pwd)"
DL="$WORK/_inputs"; mkdir -p "$DL"

# input resolution
download() {   # url dstdir label -> echoes path
    local url="$1" dst="$2" label="$3" out
    out="$dst/${label}_download"
    case "${url%%\?*}" in
        *.zip) out="$out.zip";; *.bin) out="$out.bin";; *) out="$out.zip";;
    esac
    log "downloading $label ROM: $url" >&2
    if command -v aria2c >/dev/null; then
        run aria2c -x16 -s16 -o "$(basename "$out")" -d "$dst" "$url" >&2
    elif command -v curl >/dev/null; then
        run curl -L --fail -o "$out" "$url" >&2
    elif command -v wget >/dev/null; then
        run wget -O "$out" "$url" >&2
    else
        die "no downloader (need aria2c, curl or wget)"
    fi
    printf '%s\n' "$out"
}

unzip_find_payload() {   # zip dstdir label -> echoes path (payload.bin or dir)
    local zip="$1" dst="$2" label="$3" ex="$2/${3}_zip"
    mkdir -p "$ex"
    local payload
    payload="$(unzip -Z1 "$zip" 2>/dev/null | grep -m1 '\(^\|/\)payload\.bin$' || true)"
    if [ -n "$payload" ]; then
        log "found $payload in zip" >&2
        run unzip -o -j "$zip" "$payload" -d "$ex" >&2
        printf '%s\n' "$ex/$(basename "$payload")"
    else
        run unzip -o "$zip" '*.img' -d "$ex" >&2 || true
        ls "$ex"/*.img >/dev/null 2>&1 || die "$label zip: no payload.bin and no *.img"
        printf '%s\n' "$ex"
    fi
}

resolve_input() {   # src dstdir label -> echoes local path (zip/bin/dir, as-is)
    local src="$1" dst="$2" label="$3"
    mkdir -p "$dst"
    case "$src" in http://*|https://*) download "$src" "$dst" "$label";; *) printf '%s\n' "$src";; esac
}

find_dumper() {   # echoes payload-dumper-rust binary if available
    command -v payload_dumper >/dev/null && { echo payload_dumper; return; }
    [ -x "$EROFS_BIN/payload_dumper" ] && echo "$EROFS_BIN/payload_dumper"
}

# zip/payload.bin -> *.img (rust reads either directly); echoes dir of <part>.img
dump_payload() {   # input outdir label parts...
    local inp="$1" outdir="$2" label="$3"; shift 3
    local parts="$*"; parts="${parts// /,}"
    mkdir -p "$outdir"
    local tool; tool="$(find_dumper)"
    if [ -n "$tool" ]; then
        log "extracting $parts from $(basename "$inp") with payload-dumper-rust" >&2
        quiet_run "$tool" "$inp" -o "$outdir" -i "$parts" >&2
        printf '%s\n' "$outdir"; return
    fi
    local payload="$inp"
    case "$inp" in *.zip) payload="$(unzip_find_payload "$inp" "$outdir" "$label")";; esac
    [ -d "$payload" ] && { printf '%s\n' "$payload"; return; }  # zip carried raw *.img
    log "extracting $parts with built-in extractor" >&2
    quiet_run "$PY" "$HERE/lib/payload_extractor.py" -o "$outdir" -p "$parts" "$payload" >&2
    printf '%s\n' "$outdir"
}

get_images() {   # resolved outdir label parts... ; sets IMG_<part> vars
    local resolved="$1" outdir="$2" label="$3"; shift 3
    local p imgdir
    if [ -d "$resolved" ]; then
        imgdir="$resolved"
    else
        imgdir="$(dump_payload "$resolved" "$outdir" "$label" "$@")"
    fi
    for p in "$@"; do
        [ -f "$imgdir/$p.img" ] || die "$label: $p.img not produced"
        eval "IMG_$p=\"$imgdir/$p.img\""
    done
}

# Quiet probe for an optional donor partition (Samsung mi_ext is optional).
# Echoes the image path if present; returns nonzero if absent or unreadable.
try_image() {   # resolved outdir label part
    local resolved="$1" outdir="$2" label="$3" part="$4"
    mkdir -p "$outdir"
    if [ -d "$resolved" ]; then
        [ -f "$resolved/$part.img" ] || return 1
        printf '%s\n' "$resolved/$part.img"
        return 0
    fi
    if [ -f "$outdir/$part.img" ]; then
        printf '%s\n' "$outdir/$part.img"
        return 0
    fi
    local tool; tool="$(find_dumper)"
    if [ -n "$tool" ]; then
        if "$tool" "$resolved" -o "$outdir" -i "$part" >/dev/null 2>&1 \
            && [ -f "$outdir/$part.img" ]; then
            printf '%s\n' "$outdir/$part.img"
            return 0
        fi
        rm -f "$outdir/$part.img"
        return 1
    fi
    local ex="$outdir/${label}_zip" payload=""
    if [ -f "$ex/$part.img" ]; then
        printf '%s\n' "$ex/$part.img"
        return 0
    fi
    if [ -f "$ex/payload.bin" ]; then
        payload="$ex/payload.bin"
    else
        case "$resolved" in
            *.zip)
                local member
                member="$(unzip -Z1 "$resolved" 2>/dev/null | grep -m1 '\(^\|/\)payload\.bin$' || true)"
                mkdir -p "$ex"
                if [ -n "$member" ]; then
                    unzip -o -j "$resolved" "$member" -d "$ex" >/dev/null 2>&1 || true
                    payload="$ex/payload.bin"
                else
                    unzip -o "$resolved" '*.img' -d "$ex" >/dev/null 2>&1 || true
                    if [ -f "$ex/$part.img" ]; then
                        printf '%s\n' "$ex/$part.img"
                        return 0
                    fi
                    return 1
                fi
                ;;
            *) payload="$resolved";;
        esac
    fi
    [ -f "$payload" ] || return 1
    if "$PY" "$HERE/lib/payload_extractor.py" -o "$outdir" -p "$part" "$payload" >/dev/null 2>&1 \
        && [ -f "$outdir/$part.img" ]; then
        printf '%s\n' "$outdir/$part.img"
        return 0
    fi
    rm -f "$outdir/$part.img"
    return 1
}

get_optional_image() {   # resolved outdir label part ; sets IMG_<part> (empty if absent)
    local resolved="$1" outdir="$2" label="$3" part="$4" path=""
    if path="$(try_image "$resolved" "$outdir" "$label" "$part")"; then
        eval "IMG_$part=\"$path\""
        log "using optional $part image: $(basename "$path")"
    else
        eval "IMG_$part=\"\""
        log "optional $part not found in donor; continuing without it"
    fi
}

unpack_erofs() {
    [ "$(od -An -tx1 -j1024 -N4 "$1" | tr -d ' ')" = e2e1f5e0 ] || die "$1 is not EROFS (unsupported)"
    log "unpacking $(basename "$1")"; quiet_run "$EXTRACT" -i "$1" -x -s -f -o "$2"
}

# Samsung path: unpack EROFS, ext4 or Android-sparse images by content.
unpack_image() {   # image workdir part
    log "unpacking $(basename "$1")"
    quiet_run "$PY" "$HERE/lib/unpack_partition.py" "$1" "$2" "$3" --extract-erofs "$EXTRACT"
}

# build.prop helpers
prop_append() {   # file header line...
    local file="$1" header="$2"; shift 2
    [ -f "$file" ] || : > "$file"
    local added=0 l
    local tmp; tmp="$(mktemp)"; cp "$file" "$tmp"
    for l in "$@"; do
        grep -qxF "$l" "$tmp" || { added=1; }
    done
    if [ "$added" -eq 1 ]; then
        { printf '\n%s\n' "$header"; for l in "$@"; do grep -qxF "$l" "$file" || printf '%s\n' "$l"; done; } >> "$file"
    fi
    rm -f "$tmp"
}
prop_remove_prefix() {   # file prefix
    local file="$1" pfx="$2"
    [ -f "$file" ] || return 0
    grep -v "^[[:space:]]*${pfx}" "$file" > "$file.tmp" || true
    mv "$file.tmp" "$file"
}
tag_incremental() {   # file
    local file="$1"
    [ -f "$file" ] || return 0
    awk -v sig="$SIG" '
        /^ro\.mi\.os\.version\.incremental=/ && $0 !~ (" \\| " sig "$") { print $0 " | " sig; next }
        { print }' "$file" > "$file.tmp"
    mv "$file.tmp" "$file"
}
# append a fixes/ block (comments/blanks stripped) under a header, idempotently
apply_fix() {   # target header fixfile
    local target="$1" header="$2" fixfile="$FIXES/$3"
    [ -f "$fixfile" ] || return 0
    local lines=()
    # Fix files may have CRLF on Windows checkouts; strip CR so the target
    # partition's build.prop/property_contexts always stays valid LF.
    mapfile -t lines < <(tr -d '\r' < "$fixfile" | grep -v '^[[:space:]]*#' | grep -v '^[[:space:]]*$' || true)
    [ ${#lines[@]} -gt 0 ] && prop_append "$target" "$header" "${lines[@]}"
}
prop_set() {   # file key value ; replace key=... (append if absent)
    local file="$1" key="$2" val="$3"
    [ -f "$file" ] && [ -n "$val" ] || return 0
    local esc; esc="$(printf '%s' "$key" | sed 's/[.[\*^$/]/\\&/g')"
    if grep -q "^${esc}=" "$file"; then
        sed -i "s/^${esc}=.*/${key}=${val}/" "$file"
    else
        printf '%s=%s\n' "$key" "$val" >> "$file"
    fi
}

log "== resolving inputs =="
STOCK_SRC="$(resolve_input "$STOCK" "$DL" stock)"
HOS4_SRC="$(resolve_input "$HOS4" "$DL" hyperos)"

# linked as vendor.img: the EROFS extractor names its output after the file
VENDOR_OVERRIDE_IMG=""
if [ -n "$VENDOR_IMG" ]; then
    mkdir -p "$DL/vendor_override"
    VENDOR_OVERRIDE_IMG="$DL/vendor_override/vendor.img"
    ln -sf "$(cd "$(dirname "$VENDOR_IMG")" && pwd)/$(basename "$VENDOR_IMG")" "$VENDOR_OVERRIDE_IMG"
    log "using your vendor image: $VENDOR_IMG"
fi

log "== extracting images =="
if [ "$FAMILY" = samsung ]; then
    run "$PY" "$HERE/lib/samsung_stock.py" "$STOCK_SRC" "$DL/stock_img"
    # free disk: drop the firmware we downloaded (never a file you passed in)
    case "$STOCK_SRC" in "$DL"/*) rm -f "$STOCK_SRC";; esac
    STOCK_DIR="$DL/stock_img"
    for p in vendor odm vendor_dlkm system_dlkm; do
        [ -s "$STOCK_DIR/$p.img" ] || die "stock extraction did not produce $p.img"
    done
    VENDOR_SRC="$STOCK_DIR/vendor.img"
    if [ -n "$VENDOR_OVERRIDE_IMG" ]; then VENDOR_SRC="$VENDOR_OVERRIDE_IMG"; fi
    get_images "$HOS4_SRC" "$DL/hyperos_img" hyperos system system_ext product
    get_optional_image "$HOS4_SRC" "$DL/hyperos_img" hyperos mi_ext
else
    get_images "$STOCK_SRC" "$DL/stock_img" stock vendor odm
    if [ -n "$VENDOR_OVERRIDE_IMG" ]; then IMG_vendor="$VENDOR_OVERRIDE_IMG"; fi
    get_images "$HOS4_SRC" "$DL/hyperos_img" hyperos system system_ext product mi_ext
    STOCK_DIR="$DL/stock_img"
fi

log "== unpacking images =="
if [ "$FAMILY" = samsung ]; then
    for part in system system_ext product vendor odm mi_ext; do
        rm -rf "$WORK/$part"
        rm -f "$WORK/config/${part}_fs_config" "$WORK/config/${part}_file_contexts" \
              "$WORK/config/${part}_fs_options"
    done
    unpack_image "$IMG_system" "$WORK" system
    unpack_image "$IMG_system_ext" "$WORK" system_ext
    unpack_image "$IMG_product" "$WORK" product
    if [ -n "${IMG_mi_ext:-}" ]; then
        unpack_image "$IMG_mi_ext" "$WORK" mi_ext
    fi
    # Stock vendor/odm (or --vendor) are patched per S24U device fixes and
    # rebuilt; vendor_dlkm/system_dlkm are never unpacked and stay raw stock.
    unpack_image "$VENDOR_SRC" "$WORK" vendor
    unpack_image "$STOCK_DIR/odm.img" "$WORK" odm
    if [ "$KEEP_WORK" -eq 0 ]; then
        # free disk: drop downloaded donor images once unpacked
        for f in "$HOS4_SRC" "$IMG_system" "$IMG_system_ext" "$IMG_product" "${IMG_mi_ext:-}"; do
            [ -f "$f" ] || continue
            case "$f" in "$DL"/*) rm -f "$f";; esac
        done
    fi
else
    unpack_erofs "$IMG_vendor" "$WORK"
    unpack_erofs "$IMG_odm" "$WORK"
    unpack_erofs "$IMG_system" "$WORK"
    unpack_erofs "$IMG_system_ext" "$WORK"
    unpack_erofs "$IMG_product" "$WORK"
    unpack_erofs "$IMG_mi_ext" "$WORK"
fi
MIEXT="$WORK/mi_ext"

# 12-step assembly.  EROFS system images extracted by extract.erofs normally
# contain a system/ root directory (SYS=work/system/system), while an ext4
# system.img unpacks its root directly under work/system.  Detect which layout
# the donor produced instead of assuming the nested one.
if [ -f "$WORK/system/system/build.prop" ]; then
    SYS="$WORK/system/system"
elif [ -f "$WORK/system/build.prop" ]; then
    SYS="$WORK/system"
else
    # Some images may keep build.prop under etc/; keep the historical layout.
    [ -d "$WORK/system/system" ] && SYS="$WORK/system/system" || SYS="$WORK/system"
    [ -d "$SYS" ] || die "donor system image did not unpack a system root under $WORK/system"
fi
PRODUCT="$WORK/product"
SYSEXT="$WORK/system_ext"; VENDOR="$WORK/vendor"; ODM="$WORK/odm"
PROD_BP="$PRODUCT/etc/build.prop"
ODM_BP="$ODM/build.prop"
if [ -f "$ODM/etc/build.prop" ] && [ ! -f "$ODM_BP" ]; then ODM_BP="$ODM/etc/build.prop"; fi
if [ "$FAMILY" = samsung ]; then
    # init on a modern vendor reads only odm/etc/build.prop
    ODM_BP="$ODM/etc/build.prop"
    mkdir -p "$ODM/etc"
    # Keep legacy stock props if the image only shipped /odm/build.prop
    if [ ! -f "$ODM_BP" ] && [ -f "$ODM/build.prop" ]; then cp "$ODM/build.prop" "$ODM_BP"; fi
fi

# Overlay trees must replace existing symlinks (donor images contain dangling
# ones, e.g. Provision/lib/arm64/libnative-jni.so) instead of failing to write
# through them.
copy_overlay() { cp -a --remove-destination "$1/." "$2/"; }

log "[1] folding mi_ext into product + system"
[ -d "$MIEXT/product" ] && copy_overlay "$MIEXT/product" "$PRODUCT" && rm -rf "$MIEXT/product"
[ -d "$MIEXT/system" ] && copy_overlay "$MIEXT/system" "$SYS" && rm -rf "$MIEXT/system"

log "[2] merging mi_ext/etc/build.prop into product + system/system build.prop"
if [ -f "$MIEXT/etc/build.prop" ]; then
    # drop the huge ab_ota_partitions line once, so it reaches neither target
    prop_remove_prefix "$MIEXT/etc/build.prop" "ro.vendor.build.ab_ota_partitions="
    printf '\n' >> "$PROD_BP"; cat "$MIEXT/etc/build.prop" >> "$PROD_BP"
    printf '\n' >> "$SYS/build.prop"; cat "$MIEXT/etc/build.prop" >> "$SYS/build.prop"
fi

log "[3] system/system/build.prop: home + dexopt"
apply_fix "$SYS/build.prop" "# $SIG" system.build.prop

log "[4] tagging ro.mi.os.version.incremental with | $SIG"
tag_incremental "$PROD_BP"

log "[5] moving product/pangu/system -> system/system"
if [ -d "$PRODUCT/pangu/system" ]; then
    copy_overlay "$PRODUCT/pangu/system" "$SYS" && rm -rf "$PRODUCT/pangu/system"
fi

if [ "$FAMILY" = samsung ]; then
    log "[6] S24U vendor/odm patches applied from devices/$DEVICE/fixes (no OnePlus fixes)"
else
    log "[6] OP13 vendor props applied from fixes/vendor.build.prop (in [FIX])"
fi

log "[7] odm/build.prop: device attestation block"
apply_fix "$ODM_BP" "# $SIG" odm.build.prop

if [ "$FAMILY" != samsung ]; then
    log "[8] odm/build.prop: removing import lines"
    prop_remove_prefix "$ODM_BP" "import"
else
    log "[8] keeping stock odm/build.prop import lines on Samsung"
fi

if [ "$FAMILY" != samsung ]; then
    log "[9] removing ro.vendor.oplus.sensor.high_pwm_rgb"
    prop_remove_prefix "$VENDOR/build.prop" "ro.vendor.oplus.sensor.high_pwm_rgb"
    prop_remove_prefix "$ODM_BP" "ro.vendor.oplus.sensor.high_pwm_rgb"
else
    log "[9] skipping OnePlus oplus.sensor prop cleanup on Samsung"
fi

log "[10] product/etc/build.prop: density 600 + status bar tint"
apply_fix "$PROD_BP" "# $SIG" product.build.prop

if [ "$FAMILY" != samsung ]; then
    log "[11] removing system_ext/priv-app/qcrilmsgtunnel"
    rm -rf "$SYSEXT/priv-app/qcrilmsgtunnel"
else
    log "[11] skipping OnePlus qcrilmsgtunnel removal on Samsung"
fi

if [ -n "${DEV_camera_gdrive_id:-}" ]; then
log "[12] removing product/priv-app/MiuiCamera (replaced from RES)"
rm -rf "$PRODUCT/priv-app/MiuiCamera"

# fetch MiuiCamera into RES if missing (too big for git)
CAM="$RES/product/priv-app/MiuiCamera/MiuiCamera.apk"
if [ ! -f "$CAM" ]; then
    log "[RES] MiuiCamera not present; downloading from Google Drive"
    mkdir -p "$RES/product/priv-app"
    run "$PY" "$HERE/lib/gdrive.py" "${DEV_camera_gdrive_id:-}" "$RES/_MiuiCamera.zip"
    run unzip -o -q "$RES/_MiuiCamera.zip" -d "$RES/product/priv-app/"
    rm -f "$RES/_MiuiCamera.zip"
    [ -f "$CAM" ] || die "camera zip did not contain MiuiCamera/MiuiCamera.apk"
fi

fi

# RES overlay
log "[RES] overlaying RES files"
if [ -d "$RES" ]; then
    for part in "$RES"/*/; do
        [ -d "$part" ] || continue
        pname="$(basename "$part")"
        if [ "$FAMILY" = samsung ]; then
            case "$pname" in
                system|system_ext|product|vendor|odm) ;;
                *) die "Samsung RES overlay may only target system/system_ext/product/vendor/odm (got $pname)" ;;
            esac
        fi
        mkdir -p "$WORK/$pname"
        copy_overlay "$part" "$WORK/$pname"
    done
fi
# the setup wizard replacement is not device specific, so Samsung needs it too
if [ "$FAMILY" = samsung ] && [ -d "$HERE/RES/system_ext" ]; then
    mkdir -p "$SYSEXT"
    copy_overlay "$HERE/RES/system_ext" "$SYSEXT"
    log "    shared system_ext overlay applied"
fi

# vendor line-based fixes (never shared OnePlus files on Samsung)
if [ "$FAMILY" = samsung ]; then
    log "[FIX] S24U vendor patches (device fixes only; no OnePlus fixes)"
    apply_fix "$VENDOR/build.prop" "# S24U vendor props ($SIG)" vendor.build.prop
    # a system app missing from the permission allowlist logs instead of boot looping
    prop_set "$VENDOR/build.prop" "ro.control_privapp_permissions" "log"
    PC="$VENDOR/etc/selinux/vendor_property_contexts"
    if [ -f "$FIXES/vendor.property_contexts" ]; then
        if [ -f "$PC" ]; then
            apply_fix "$PC" "# S24U prop contexts ($SIG)" vendor.property_contexts
        else
            log "    WARNING: vendor_property_contexts missing; S24U property contexts not applied"
        fi
    else
        log "    no S24U vendor.property_contexts additions"
    fi
else
    log "[FIX] vendor build.prop + property_contexts fixes"
    apply_fix "$VENDOR/build.prop" "# OP13 vendor props + FOD ($SIG)" vendor.build.prop
    PC="$VENDOR/etc/selinux/vendor_property_contexts"
    if [ -f "$PC" ]; then
        apply_fix "$PC" "# FOD / status-bar / face prop contexts ($SIG)" vendor.property_contexts
    else
        log "    WARNING: vendor_property_contexts missing; FOD props unreadable"
    fi
fi

# device folder: displayconfig + device_features overlay, then scalar overrides
DDIR="$HERE/devices/$DEVICE"
log "[DEVICE] ${DEV_name:-$DEVICE} ($DEVICE)"
if [ -d "$DDIR/displayconfig" ]; then
    mkdir -p "$WORK/product/etc/displayconfig"
    copy_overlay "$DDIR/displayconfig" "$WORK/product/etc/displayconfig"
fi
DEVNAME="$(grep -m1 -E '^ro\.product\.(vendor\.)?device=' "$VENDOR/build.prop" 2>/dev/null | cut -d= -f2 | tr -d '[:space:]' || true)"
# Keep OnePlus behavior unchanged. On Samsung, never rename donor houji.xml
# to an unverified e3q device_features file; only copy a device-supplied one.
if [ -f "$DDIR/device_features.xml" ] && [ -n "$DEVNAME" ]; then
    mkdir -p "$WORK/product/etc/device_features"
    cp "$DDIR/device_features.xml" "$WORK/product/etc/device_features/$DEVNAME.xml"
    log "    device_features -> $DEVNAME.xml"
fi
prop_set "$VENDOR/build.prop" "persist.vendor.sys.fp.fod.location.X_Y" "${DEV_fod_location:-}"
prop_set "$VENDOR/build.prop" "persist.vendor.sys.fp.fod.size.width_height" "${DEV_fod_size:-}"
prop_set "$VENDOR/build.prop" "persist.vendor.sys.fp.fod.us.target" "${DEV_fod_target:-}"
# vendor_init may not set persist.sys.*, so Samsung gets it from product
RES_BP="$VENDOR/build.prop"
if [ "$FAMILY" = samsung ]; then RES_BP="$PROD_BP"; fi
prop_set "$RES_BP" "persist.sys.miui_resolution" "${DEV_miui_resolution:-}"
prop_set "$PROD_BP" "persist.miui.density_v2" "${DEV_density:-}"
prop_set "$PROD_BP" "ro.sf.lcd_density" "${DEV_density:-}"
prop_set "$ODM_BP" "ro.product.odm.marketname" "${DEV_marketname:-}"

if [ "$FAMILY" = samsung ]; then
    log "== Samsung mount points and services =="
    run "$PY" "$HERE/lib/samsung_fixups.py" mounts "$WORK"
    run "$PY" "$HERE/lib/samsung_fixups.py" services "$WORK"
fi
if [ "$DEBUG" -eq 1 ]; then
    log "[DEBUG] anyone with a USB cable gets a shell on this build: for boot logs only"
    prop_set "$PROD_BP" "ro.adb.secure" "0"
    prop_set "$PROD_BP" "persist.sys.usb.config" "adb"
fi

# SELinux config synthesis (delegated to Python helper)
log "== syncing SELinux config =="
for part in "${PACK_PARTS[@]}"; do
    run "$PY" "$HERE/lib/erofs_config.py" sync "$WORK" "$part"
done
# OnePlus only: pin vendor permission xmls to vendor_configs_file (FOD label fix)
if [ "$FAMILY" != samsung ] && [ -d "$VENDOR/etc/permissions" ]; then
    for f in "$VENDOR/etc/permissions"/*.xml; do
        [ -e "$f" ] || continue
        run "$PY" "$HERE/lib/erofs_config.py" set "$WORK" vendor \
            "etc/permissions/$(basename "$f")" vendor_configs_file 0644
    done
fi
if [ "$FAMILY" = samsung ]; then
    log "== pre-flash checks =="
    run "$PY" "$HERE/lib/samsung_fixups.py" check "$WORK"
fi

# pack
log "== packing images =="
TS="$(date +%s)"
IMGS=()
for part in "${PACK_PARTS[@]}"; do
    img="$OUT/$part.img"
    log "packing $part.img"
    quiet_run "$MKFS" -zlz4hc,0 -T "$TS" \
        "--mount-point=/$part" \
        "--product-out=$WORK" \
        "--fs-config-file=$WORK/config/${part}_fs_config" \
        "--file-contexts=$WORK/config/${part}_file_contexts" \
        "$img" "$WORK/$part"
    log "  -> $(du -h "$img" | cut -f1)"
    IMGS+=("$img")
    if [ "$FAMILY" = samsung ] && [ "$KEEP_WORK" -eq 0 ]; then
        rm -rf "${WORK:?}/$part"
    fi
done

if [ "$FAMILY" = samsung ]; then
    log "== building Odin package =="
    ZIP="$OUT/$NAME.tar"
    run "$PY" "$HERE/lib/samsung_pack.py" "$DL/stock_img" "$OUT" "$ZIP"
else
# uncompressed zip
ZIP="$OUT/$NAME.zip"
log "packing uncompressed zip: $ZIP"
rm -f "$ZIP"
( cd "$OUT" && zip -0 -X -j "$ZIP" "${IMGS[@]##*/}" >/dev/null )
fi
log "done: $ZIP"

[ "$KEEP_WORK" -eq 1 ] || rm -rf "$DL"
