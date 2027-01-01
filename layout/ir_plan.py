"""Find IR binary-search pivots for the modules read during initialization."""
import array
import bisect
import json
import mmap
import struct
import sys
from pathlib import Path

from lab import BASE, LAB, MASK, TRAIN, events, file_sha256, save


def require(test, why):
    if not test:
        raise ValueError(why)


def pivots(lo, hi, depth):
    if depth and lo <= hi:
        mid = (lo+hi)//2
        yield mid
        yield from pivots(lo, mid-1, depth-1)
        yield from pivots(mid+1, hi, depth-1)


def generate(depth=6):
    meta = json.loads((BASE/"bundle.json").read_text())
    source = json.loads((LAB/"L0/config.json").read_text())
    require(meta["bundle_sha256"] == source["bundle"] and meta["incr_sha256"] == source["incr"],
            "stale baseline training traces")
    base = int(meta["bundle_base"], 0)
    sizes = list(map(int, (LAB/"sizes").read_text().splitlines()))
    starts = [0]
    for size in sizes:
        starts.append((starts[-1]+size+63) & -64)
    # This pinned priv build has all five parts per module in write_manifest order.
    require(len(sizes)==55625 and meta["included_regions"]==len(sizes)
            and meta["mode"]=="priv", "unexpected region order or build")
    addresses = {x & MASK for case in TRAIN for x in events(LAB/"L0", case) if x>>56 == 2}
    indices = {bisect.bisect_right(starts, x)-1 for x in addresses}
    modules = sorted(i for i in indices if i%5 == 4)
    require(sys.byteorder=="little" and array.array("I").itemsize==4, "unsupported word format")
    names, decls, arrays = set(), set(), set()
    with (BASE/"bundle.bin").open("rb") as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as data:
        def word(x):
            require(x%8==0 and 0<=x<=len(data)-8, "invalid field")
            return struct.unpack_from("<Q",data,x)[0]

        def pointer(x):
            p = word(x)-base
            require(0<=p<=len(data)-8 and not p%8, "invalid reference")
            return p

        def length(a):
            n = word(a+8)
            require(data[a+7]==246 and n<=word(a+16) and a+24+8*n<=len(data), "bad array")
            return n

        for i in modules:
            require(word(starts[i]+80)==base+starts[i], "wrong region base")
            root = pointer(starts[i]+88)
            entries = pointer(root+40)
            require(length(entries)==3, "unexpected IR extension count")
            first = pointer(entries+24)
            table = pointer(first+16)
            n = length(table)
            if 24+8*word(table+16)<=16384:
                arrays.add(table)
            for k in pivots(0,n-1,depth):
                decl = pointer(table+24+8*k)
                require(data[decl+7] in (0,1) and data[decl+6]>=1, "bad IR.Decl")
                decls.add(decl)
                name = pointer(decl+8)
                while name not in names:
                    require(data[name+7] in (1,2), "bad Name")
                    names.add(name)
                    if word(name+8)==1:
                        break
                    name = pointer(name+8)
    ids = array.array("I", (x//8 for x in sorted((names | decls | arrays)-{96})))
    path = LAB/"ir.ids"
    path.write_bytes(ids.tobytes())
    stats = dict(depth=depth, modules=len(modules), names=len(names), decls=len(decls),
                 arrays=len(arrays), words=len(ids), bytes=path.stat().st_size,
                 sha256=file_sha256(path), source=source["bundle"])
    save(LAB/"ir.json", stats)
    print(stats)


if __name__ == "__main__":
    generate()
