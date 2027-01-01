"""Measure the real OLP2 word transform on the appended hot region only."""
import ctypes as c
from compression import zstd
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import time

from lab import LAB, BASE, file_sha256, save

BLOCK = 256 * 1024


def compile_codec(source):
    library = LAB / "words.so"
    subprocess.run(["cc", "-O3", "-shared", "-fPIC", source, "-o", library], check=True)
    lib = c.CDLL(str(library.resolve()))
    signature = [c.c_void_p, c.c_size_t, c.c_void_p, c.c_uint, c.c_void_p]
    lib.encode_words.argtypes = signature
    lib.decode_words.argtypes = signature+[c.c_size_t]
    lib.encode_words.restype = lib.decode_words.restype = c.c_size_t
    return lib


def probe(lib, name):
    offset = (BASE/"bundle.bin").stat().st_size
    directory = LAB/("bundle-"+name)
    if directory.exists():
        info = json.loads((directory/"bundle.json").read_text())
        data = directory/"bundle.bin"
        skip = offset
    else:
        info = json.loads((LAB/(name+"-meta.json")).read_text())
        data = LAB/(name+".hot")
        skip = 0
    size = info["bundle_size"]
    base = int(info["bundle_base"], 0)
    if size != data.stat().st_size-skip+offset or size%8 or not offset<size<=2**35:
        raise ValueError("unexpected hot area")
    # OLP2 reserves 3 bits for the range and 29 for the word offset.
    # Split the mapping into windows of at most 4 GiB to avoid truncation.
    bounds = []
    for pos in range(0, size, 1<<32):
        bounds.extend((base+pos, min(1<<32, size-pos)))
    count = len(bounds)//2
    ranges = (c.c_uint64*len(bounds))(*bounds)
    stats = dict(raw_bytes=0, encoded_bytes=0, words32=0, direct_zstd=0, olp_zstd=0, frames=0)
    raw_hash = sha256()
    decode_ns = 0
    with data.open("rb") as fh:
        fh.seek(skip)
        while chunk := fh.read(BLOCK):
            raw_hash.update(chunk)
            n = len(chunk)//8
            scratch = c.create_string_buffer(len(chunk)+(n+7)//8)
            used = lib.encode_words(chunk, n, ranges, count, scratch)
            if not 0 < used <= len(scratch):
                raise ValueError("invalid encoded size")
            frame = zstd.compress(scratch.raw[:used], level=3)
            control = zstd.compress(chunk, level=3)
            output = c.create_string_buffer(len(chunk))
            start = time.perf_counter_ns()
            encoded = zstd.decompress(frame)
            decoded = lib.decode_words(encoded, len(encoded), ranges, count, output, n)
            decode_ns += time.perf_counter_ns()-start
            if len(encoded)!=used or decoded!=used or output.raw!=chunk:
                raise ValueError("OLP2 round trip mismatch")
            stats["frames"] += 1
            stats["raw_bytes"] += len(chunk)
            stats["encoded_bytes"] += used
            stats["words32"] += (len(scratch)-used)//4
            stats["direct_zstd"] += len(control)
            stats["olp_zstd"] += len(frame)
    stats.update(sha256=raw_hash.hexdigest(), decode_ms=round(decode_ns/1e6, 3))
    return stats


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python3 layout/olp_probe.py /path/to/words.c")
    source = Path(sys.argv[1])
    codec = compile_codec(source)
    result = {"codec_sha256": file_sha256(source), "frame_bytes": BLOCK}
    for variant in ["L3r","D1","D2","D3"]:
        result[variant] = probe(codec, variant)
        print(variant, result[variant])
    save(LAB/"olp.json", result)
