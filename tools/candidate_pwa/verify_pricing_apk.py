"""Verify the packaged pricing engine for every ABI supported by the candidate."""
import argparse
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import zipfile


ABI_ELF = {
    "arm64-v8a": (2, 183),
    "armeabi-v7a": (1, 40),
    "x86": (1, 3),
    "x86_64": (2, 62),
}
LIBRARY = "libmr_bnf_pricing.so"
EXPORTS = {"mr_bnf_grid", "mr_bnf_net"}


def readelf_tool():
    readelf = shutil.which("readelf") or shutil.which("llvm-readelf")
    if readelf:
        return readelf
    sdk = Path(os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT", ""))
    filename = "llvm-readelf.exe" if os.name == "nt" else "llvm-readelf"
    return next(sdk.glob("ndk/*/toolchains/llvm/prebuilt/*/bin/" + filename), None)


def verify(apk):
    readelf = readelf_tool()
    if not readelf:
        raise ValueError("Install GNU readelf or set ANDROID_HOME to the SDK with its NDK")
    expected = {f"lib/{abi}/{LIBRARY}" for abi in ABI_ELF}
    with zipfile.ZipFile(apk) as archive, apk.open("rb") as raw, tempfile.TemporaryDirectory() as tmp:
        actual = [i.filename for i in archive.infolist() if i.filename.endswith("/" + LIBRARY)]
        if sorted(actual) != sorted(expected):
            raise ValueError(f"Expected {sorted(expected)}, found {sorted(actual)}")
        for abi, (elfclass, machine) in ABI_ELF.items():
            info = archive.getinfo(f"lib/{abi}/{LIBRARY}")
            raw.seek(info.header_offset + 26)
            name_len, extra_len = struct.unpack("<HH", raw.read(4))
            offset = info.header_offset + 30 + name_len + extra_len
            if info.compress_type != zipfile.ZIP_STORED or offset % 16384:
                raise ValueError(f"{abi}: library must be stored uncompressed on a 16 KiB boundary")
            data = archive.read(info)
            if (data[:4] != b"\x7fELF" or data[4:6] != bytes((elfclass, 1))
                    or struct.unpack_from("<HH", data, 16) != (3, machine)):
                raise ValueError(f"{abi}: unexpected ELF shared-object header")
            so = Path(tmp) / LIBRARY
            so.write_bytes(data)
            rows = subprocess.check_output([readelf, "-W", "-l", "--dyn-syms", so], text=True).splitlines()
            loads = [line.split() for line in rows if line.lstrip().startswith("LOAD ")]
            symbols = {fields[-1] for line in rows if len(fields := line.split()) == 8
                       and fields[3:6] == ["FUNC", "GLOBAL", "DEFAULT"] and fields[6] != "UND"}
            if not loads or any(int(fields[-1], 0) < 16384 for fields in loads):
                raise ValueError(f"{abi}: expected 16 KiB compatible ELF LOAD segments")
            if not EXPORTS.issubset(symbols):
                raise ValueError(f"{abi}: missing exports {sorted(EXPORTS - symbols)}")
            print(f"PRICING_APK_VERIFIED {abi} {len(data)} bytes offset={offset}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    verify(parser.parse_args().apk)
