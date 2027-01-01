// Offline, priv mode only. Reuse the checked object walker for both passes.
// Relocate entire objects, including interior addresses (MPZ limbs).
#define COMPACT_LAYOUT
#define main bundler_main
#include "../src/bundler.c"
#undef main

typedef struct {
    // 32-bit word IDs cover the pinned bundle (up to 32 GiB).
    uint32_t word, size, rank, str_id;
} Move;

static uint64_t total, block, nbins, moved;
static uint32_t *ranks, **words;
static uint64_t *cursor;
static Move *moves;
static size_t count, capacity;
static uint8_t *hot;
static int writing, intern_strings;
// Sorted 32-bit source word offsets, consumed during the first linear scan.
static uint32_t *ir_ids;
static size_t ir_count, next_ir;
static uint8_t *strings;
static size_t string_bytes, string_cap;

static void require(int ok, const char *why) {
    if (!ok) {
        fprintf(stderr, "repack: %s\n", why);
        exit(2);
    }
}

static void *alloc_zero(size_t n, size_t width) {
    void *p = calloc(n, width);
    require(p != NULL, "allocation failed");
    return p;
}

static uint64_t layout_pointer(uint64_t p) {
    uint64_t x = p - DEFAULT_BUNDLE_BASE;
    if (!writing || x >= total) return p;
    uint32_t *row = words[x / block];
    if (!row) return p;
    uint32_t v = row[(x % block)/8];
    if (!v) return p;
    return DEFAULT_BUNDLE_BASE + total + 8ULL*(v-1) + (x & 7);
}

static void layout_object(uint8_t *buf, uint64_t p, uint64_t size) {
    uint64_t x = p - DEFAULT_BUNDLE_BASE;
    if (x >= total) return; // incremental snapshot is rewritten in place
    if (writing) {
        uint64_t q = layout_pointer(p);
        if (q != p) {
            uint64_t dest = q - DEFAULT_BUNDLE_BASE - total;
            require(size <= moved && dest <= moved-size, "bad destination");
            memcpy(hot + dest, buf, size);
            memset(buf, 0, size);
        }
        return;
    }
    // runner_helper uses the first object as a synthetic region root.
    if (x == 96 || size > 16384) return;
    uint32_t rank = ranks[x/block];
    if (!rank && x/block != (x+size-1)/block) {
        for (uint64_t k=x/block+1; k<=(x+size-1)/block && !rank; ++k)
            rank = ranks[k];
    }
    if (next_ir < ir_count && ir_ids[next_ir] <= x/8) {
        require(ir_ids[next_ir] == x/8, "IR word ID is not an eligible object start");
        ++next_ir;
        rank = 1;
    } else if (ir_count && rank) {
        ++rank;
    }
    if (!rank) return;
    if (capacity == count) {
        capacity = capacity ? 2*capacity : 65536;
        moves = realloc(moves, capacity*sizeof *moves);
        require(moves != NULL, "move table allocation failed");
    }
    uint32_t id = 0;
    if (intern_strings && buf[7] == 249) {
        require(string_bytes+size < UINT32_MAX, "string table overflow");
        if (string_bytes+size > string_cap) {
            string_cap = 2*(string_bytes+size);
            strings = realloc(strings, string_cap);
            require(strings != NULL, "string allocation failed");
        }
        id = (uint32_t)string_bytes + 1;
        memcpy(strings+string_bytes, buf, size);
        string_bytes += size;
    }
    moves[count++] = (Move){(uint32_t)(x/8), (uint32_t)size, rank, id};
    cursor[rank] += size;
}

static int rank_order(const void *pa, const void *pb) {
    const Move *a = pa, *b = pb;
    if (a->rank != b->rank) return a->rank < b->rank ? -1 : 1;
    return (a->word > b->word) - (a->word < b->word);
}

typedef struct {
    uint32_t id, size, dest;
} StringSlot;

// Only byte-identical LeanString objects. Include headers and padding.
// The first (hottest) occurrence owns the slot. Hashes only select probes.
static int duplicate(StringSlot *table, size_t mask, Move m, uint64_t *dest) {
    uint8_t *s = strings + (m.str_id-1);
    uint64_t h = 14695981039346656037ULL;
    for (uint32_t i=0; i<m.size; ++i) h = (h ^ s[i])*1099511628211ULL;
    for (size_t j=h & mask; ; j=(j+1) & mask) {
        StringSlot *e = &table[j];
        if (!e->id) {
            *e = (StringSlot){m.str_id, m.size, (uint32_t)*dest};
            return 0;
        }
        if (e->size == m.size && !memcmp(strings+(e->id-1), s, m.size)) {
            *dest = e->dest;
            return 1;
        }
    }
}

static void assign_slots(uint32_t n) {
    uint64_t selected=0;
    for (uint32_t k=1; k<=n; ++k) selected += cursor[k];
    require(selected && selected < (1ULL<<32), "unsupported hot set");
    qsort(moves, count, sizeof *moves, rank_order);
    size_t slots=1, aliases=0;
    while (slots < string_bytes/16) slots *= 2;
    StringSlot *table = alloc_zero(slots, sizeof *table);
    words = alloc_zero(nbins, sizeof *words);
    for (size_t i=0; i<count; ++i) {
        Move m = moves[i];
        uint64_t dest = moved;
        if (m.str_id && duplicate(table, slots-1, m, &dest)) ++aliases;
        else moved += m.size;
        for (uint64_t j=0; j<m.size; j+=8) {
            uint64_t x = 8ULL*m.word+j, k=x/block;
            if (!words[k]) words[k] = alloc_zero(block/8, sizeof(uint32_t));
            words[k][(x%block)/8] = (uint32_t)((dest+j)/8+1);
        }
    }
    fprintf(stderr, "String aliases %zu, saved %" PRIu64 " bytes\n", aliases, selected-moved);
    hot = alloc_zero(moved, 1);
    free(table);
    free(strings);
    free(moves);
    free(cursor);
    free(ranks);
    writing = 1;
}

static FILE *open_input(const char *path) {
    FILE *f = fopen(path, "rb");
    require(f != NULL, path);
    return f;
}

static int output_fd(const char *path) {
    int fd = open(path, O_WRONLY | O_CREAT | O_EXCL, 0600);
    require(fd >= 0, path);
    return fd;
}

static uint64_t file_len(FILE *f) {
    struct stat s;
    require(fstat(fileno(f), &s) == 0 && s.st_size >= 104, "bad input");
    return (uint64_t)s.st_size;
}

static void transform(uint8_t *buf, uint64_t size, uint64_t addr, int ver) {
    RegionRec r = {0};
    parse_region_header(buf, size, "layout", &r);
    require(r.orig_base == addr && r.ver == ver, "unexpected region address/version");
    relocate_buffer(buf, &r, addr, 0, "layout");
    uint64_t root = layout_pointer(r.orig_root);
    memcpy(buf+r.hdr_sz-8, &root, 8);
}

static void scan(FILE *source, FILE *sizes, int out) {
    rewind(source);
    rewind(sizes);
    uint64_t off=0, size, cap=0;
    uint8_t *buf=NULL;
    while (fscanf(sizes, "%" SCNu64, &size) == 1) {
        uint64_t end = align_up(off+size, CHUNK_ALIGN);
        require(size >= 96 && size <= total-off && end <= total, "bad region size");
        if (end-off > cap) {
            cap = end-off;
            buf = realloc(buf, cap);
            require(buf != NULL, "region buffer allocation failed");
        }
        require(fread(buf, 1, end-off, source) == end-off, "short read");
        transform(buf, size, DEFAULT_BUNDLE_BASE+off, 2);
        if (writing) write_all(out, buf, end-off);
        off = end;
    }
    free(buf);
    require(feof(sizes) && align_up(off, DEFAULT_PAGE_ALIGN)==total, "bad sizes file");
    if (writing) {
        require(lseek(out, total, SEEK_SET) == (off_t)total, "seek to appendix");
        write_all(out, hot, moved);
        require(ftruncate(out, align_up(total+moved, DEFAULT_PAGE_ALIGN)) == 0, "pad output");
    }
}

int main(int argc, char **argv) {
    require(argc==7 || ((argc==8 || argc==9) && !strcmp(argv[7],"--strings")),
            "expected bundle incr sizes plan out_bundle out_incr [--strings [ir.ids]]");
    intern_strings = argc>=8;
    FILE *src=open_input(argv[1]), *inc=open_input(argv[2]);
    FILE *sizes=open_input(argv[3]), *plan=open_input(argv[4]);
    total = file_len(src);
    require(total/8 <= UINT32_MAX, "bundle too large");
    require(fscanf(plan, "%" SCNu64, &block)==1 && block>=256 && block<=4096 &&
            !(block & (block-1)) && !(total%block), "invalid block");
    nbins = total/block;
    ranks = alloc_zero(nbins, sizeof *ranks);
    uint32_t n=0;
    uint64_t k;
    while (fscanf(plan, "%" SCNu64, &k)==1) {
        require(k<nbins && !ranks[k], "bad plan index");
        ranks[k] = ++n;
    }
    require(feof(plan) && n, "invalid plan");
    if (argc==9) {
        FILE *ids = open_input(argv[8]);
        struct stat st;
        require(!fstat(fileno(ids), &st) && st.st_size>0 &&
                !(st.st_size%4) && (uint64_t)st.st_size <= total/2, "invalid IR plan size");
        ir_count = (size_t)st.st_size/4;
        ir_ids = alloc_zero(ir_count, sizeof *ir_ids);
        require(fread(ir_ids,4,ir_count,ids)==ir_count, "short IR plan");
        fclose(ids);
    }
    n += ir_count != 0;
    cursor = alloc_zero(n+1, sizeof *cursor);
    scan(src, sizes, -1);
    require(next_ir == ir_count, "unresolved IR word ID");
    free(ir_ids);
    assign_slots(n);
    fprintf(stderr, "Moving %zu objects, %" PRIu64 " bytes\n", count, moved);
    int out = output_fd(argv[5]);
    scan(src, sizes, out);
    require(close(out)==0, "bundle close");
    uint64_t len = file_len(inc);
    uint8_t *buf = alloc_zero(len, 1);
    require(fread(buf, 1, len, inc)==len, "short incr read");
    transform(buf, len, DEFAULT_INCR_BASE, 3);
    out = output_fd(argv[6]);
    write_all(out, buf, len);
    require(close(out)==0, "incr close");
    return 0;
}
