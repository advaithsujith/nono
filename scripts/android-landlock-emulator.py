#!/usr/bin/env python3
"""Prepare an Android emulator boot setup with a Landlock-enabled kernel.

Early Android 16 GKI kernels (for example 6.12.38-android16-5, shipped in the
Android 16.1 / Automotive 16.1 emulator images) are built without
CONFIG_SECURITY_LANDLOCK. Later android16-6.12 GKI builds enable it. This
script downloads Google's prebuilt virtual-device kernel and modules from
ci.android.com for a given build, verifies Landlock is enabled, and repacks
the system image's ramdisk with the matching kernel modules so the emulator
can boot it.

Usage:
  scripts/android-landlock-emulator.py \\
      --system-image ~/Library/Android/sdk/system-images/android-36.1/android-automotive/arm64-v8a \\
      --out /path/to/output

Then boot with the command the script prints:
  emulator -avd <avd> -no-snapshot -kernel <out>/Image -ramdisk <out>/ramdisk-landlock.img

Requirements: python3, curl, and the `lz4` CLI (brew install lz4 / apt install lz4).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys

CI = "https://ci.android.com/builds"
BRANCH = "aosp_kernel-common-android16-6.12"
TARGET = "kernel_virt_aarch64"
# Build verified to boot Android Automotive 16.1 with Landlock (6.12.97-android16-7).
DEFAULT_BUILD = "17152927"
LZ4_LEGACY_MAGIC = b"\x02\x21\x4c\x18"


def fetch(url: str, dest: str) -> None:
    # curl rather than urllib: python.org builds on macOS ship without a CA
    # bundle unless "Install Certificates.command" has been run.
    print(f"  downloading {url.rsplit('/', 1)[-1]}")
    subprocess.run(["curl", "-fsSL", "-o", dest, url], check=True)


def latest_build() -> str:
    url = f"{CI}/latest/branches/{BRANCH}/targets/{TARGET}/raw/BUILD_INFO"
    out = subprocess.run(["curl", "-fsSL", url], capture_output=True, check=True).stdout
    return str(json.loads(out)["bid"])


def split_lz4_legacy(data: bytes) -> list[bytes]:
    """Split concatenated lz4 legacy-format streams.

    Legacy format: 4-byte magic, then blocks each prefixed with a 4-byte
    little-endian compressed size. A new stream starts when the next 4 bytes
    are the magic again.
    """
    streams, start, pos = [], 0, 0
    if data[:4] != LZ4_LEGACY_MAGIC:
        raise ValueError("ramdisk is not lz4 legacy format")
    pos = 4
    while pos < len(data):
        if data[pos:pos + 4] == LZ4_LEGACY_MAGIC:
            streams.append(data[start:pos])
            start, pos = pos, pos + 4
            continue
        if len(data) - pos < 4:
            break
        size = int.from_bytes(data[pos:pos + 4], "little")
        if size == 0:
            # Zero padding between concatenated streams; the kernel skips it.
            end = pos
            while pos < len(data) and data[pos] == 0:
                pos += 1
            if data[pos:pos + 4] == LZ4_LEGACY_MAGIC:
                streams.append(data[start:end])
                start, pos = pos, pos + 4
                continue
            data = data[:end]
            break
        pos += 4 + size
    streams.append(data[start:])
    return streams


def lz4(args: list[str], data: bytes) -> bytes:
    return subprocess.run(["lz4", *args], input=data, capture_output=True, check=True).stdout


def read_newc(data: bytes) -> list[tuple[str, int, int, bytes]]:
    """Parse a newc cpio archive into (name, mode, mtime, payload) entries."""
    entries, pos = [], 0
    while True:
        if data[pos:pos + 6] != b"070701":
            raise ValueError(f"bad cpio header at offset {pos}")
        fields = [int(data[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]
        mode, mtime, filesize, namesize = fields[1], fields[5], fields[6], fields[11]
        name_start = pos + 110
        name = data[name_start:name_start + namesize - 1].decode()
        data_start = (name_start + namesize + 3) & ~3
        payload = data[data_start:data_start + filesize]
        pos = (data_start + filesize + 3) & ~3
        if name == "TRAILER!!!":
            return entries
        entries.append((name, mode, mtime, payload))


def write_newc(entries: list[tuple[str, int, int, bytes]]) -> bytes:
    """Write entries as a newc cpio archive owned by root (uid/gid 0)."""
    out = bytearray()

    def add(ino: int, name: str, mode: int, mtime: int, payload: bytes) -> None:
        is_dir = (mode & 0o170000) == 0o040000
        fields = [ino, mode, 0, 0, 2 if is_dir else 1, mtime, len(payload), 0, 0, 0, 0,
                  len(name) + 1, 0]
        out.extend(b"070701" + b"".join(b"%08X" % f for f in fields))
        out.extend(name.encode() + b"\0")
        out.extend(b"\0" * (-len(out) % 4))
        out.extend(payload)
        out.extend(b"\0" * (-len(out) % 4))

    for ino, (name, mode, mtime, payload) in enumerate(entries, start=1):
        add(ino, name, mode, mtime, payload)
    add(0, "TRAILER!!!", 0, 0, b"")
    return bytes(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--system-image", required=True,
                        help="emulator system image directory (contains ramdisk.img)")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--build-id", default=DEFAULT_BUILD,
                        help=f"ci.android.com build id for {BRANCH} (default {DEFAULT_BUILD}; "
                             "'latest' for the newest)")
    args = parser.parse_args()

    for tool, hint in (("lz4", "brew install lz4 / apt install lz4"), ("curl", "install curl")):
        if shutil.which(tool) is None:
            print(f"error: the {tool} CLI is required ({hint})", file=sys.stderr)
            return 2

    system_ramdisk = os.path.join(args.system_image, "ramdisk.img")
    if not os.path.isfile(system_ramdisk):
        print(f"error: {system_ramdisk} not found; pass the emulator system image directory",
              file=sys.stderr)
        return 2

    os.makedirs(args.out, exist_ok=True)
    try:
        bid = latest_build() if args.build_id == "latest" else args.build_id
        base = f"{CI}/submitted/{bid}/{TARGET}/latest/raw"
        print(f"Kernel build {bid} ({BRANCH} / {TARGET})")
        for name in ("Image", "initramfs.img", "kernel_aarch64_dot_config", "gki-info.txt"):
            fetch(f"{base}/{name}", os.path.join(args.out, name))
    except (subprocess.CalledProcessError, ValueError, KeyError) as err:
        print(f"error: download from ci.android.com failed: {err}", file=sys.stderr)
        return 1

    with open(os.path.join(args.out, "kernel_aarch64_dot_config")) as f:
        config = f.read()
    if "CONFIG_SECURITY_LANDLOCK=y" not in config:
        print(f"error: build {bid} does not enable CONFIG_SECURITY_LANDLOCK", file=sys.stderr)
        return 1
    with open(os.path.join(args.out, "gki-info.txt")) as f:
        release = next(
            (line.split("=", 1)[1].strip() for line in f if line.startswith("kernel_release=")),
            "?",
        )
    print(f"  kernel {release}: CONFIG_SECURITY_LANDLOCK=y")

    try:
        with open(system_ramdisk, "rb") as f:
            streams = split_lz4_legacy(f.read())
        if len(streams) != 2:
            print(f"error: expected generic + vendor ramdisk, found {len(streams)} stream(s)",
                  file=sys.stderr)
            return 1
        generic, vendor = streams

        # Keep the vendor ramdisk (first-stage fstab etc.) but replace its
        # kernel modules with the ones built for the new kernel.
        vendor_entries = [e for e in read_newc(lz4(["-dc"], vendor))
                          if e[0] != "lib/modules" and not e[0].startswith("lib/modules/")]
        with open(os.path.join(args.out, "initramfs.img"), "rb") as f:
            module_entries = read_newc(lz4(["-dc"], f.read()))
        names = {e[0] for e in vendor_entries}
        merged = vendor_entries + [e for e in module_entries if e[0] not in names]
        modules = sum(1 for e in merged if e[0].endswith(".ko"))

        new_vendor = lz4(["-l", "-12", "-c"], write_newc(merged))
        ramdisk = os.path.join(args.out, "ramdisk-landlock.img")
        with open(ramdisk, "wb") as f:
            f.write(generic + new_vendor)
    except (OSError, ValueError, subprocess.CalledProcessError) as err:
        print(f"error: repacking the ramdisk failed: {err}", file=sys.stderr)
        return 1
    print(f"  wrote {ramdisk} ({modules} kernel modules)")

    print("\nBoot an AVD that uses this system image with:")
    print(f"  emulator -avd <avd-name> -no-snapshot -kernel {os.path.join(args.out, 'Image')} "
          f"-ramdisk {ramdisk}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
