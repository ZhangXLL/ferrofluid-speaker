#include "ir_library.h"
#include <string.h>
#include <stdlib.h>
static uint32_t get32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}
static void put32(uint8_t *p, uint32_t v)
{
    for (unsigned i = 0; i < 4; ++i)
        p[i] = (uint8_t)(v >> (8 * i));
}
uint32_t il_crc32(const uint8_t *p, size_t n)
{
    uint32_t c = ~0u;
    for (size_t i = 0; i < n; ++i)
    {
        c ^= p[i];
        for (unsigned j = 0; j < 8; ++j)
            c = (c >> 1) ^ (0xedb88320u & (~(c & 1u) + 1u));
    }
    return ~c;
}
bool il_name_valid(const char *s)
{
    if (!s)
        return false;
    size_t n = 0;
    while (n < IR_LIB_NAME && s[n])
        ++n;
    if (!n || n >= IR_LIB_NAME || s[0] == ' ' || s[n - 1] == ' ')
        return false;
    for (size_t i = 0; i < n;)
    {
        uint8_t a = (uint8_t)s[i++];
        if (a < 0x20 || a == 0x7f)
            return false;
        if (a < 0x80)
            continue;
        unsigned k;
        uint32_t cp;
        if (a >= 0xc2 && a <= 0xdf)
        {
            k = 1;
            cp = a & 31;
        }
        else if (a >= 0xe0 && a <= 0xef)
        {
            k = 2;
            cp = a & 15;
        }
        else if (a >= 0xf0 && a <= 0xf4)
        {
            k = 3;
            cp = a & 7;
        }
        else
            return false;
        if (i + k > n)
            return false;
        unsigned len = k;
        while (k--)
        {
            uint8_t b = (uint8_t)s[i++];
            if ((b & 0xc0) != 0x80)
                return false;
            cp = (cp << 6) | (b & 63);
        }
        if ((len == 1 && cp < 0x80) || (len == 2 && cp < 0x800) || (len == 3 && cp < 0x10000) || cp > 0x10ffff ||
            (cp >= 0xd800 && cp <= 0xdfff))
            return false;
    }
    return true;
}
static uint32_t wave_crc(const il_record_t *r)
{
    uint8_t p[8 + IR_LIB_PULSES * 2] = {0};
    p[0] = IR_LIB_FORMAT;
    p[1] = 33;
    put32(p + 2, 38000);
    p[6] = (uint8_t)r->count;
    p[7] = (uint8_t)(r->count >> 8);
    for (unsigned i = 0; i < r->count; ++i)
    {
        p[8 + 2 * i] = (uint8_t)r->pulses[i];
        p[9 + 2 * i] = (uint8_t)((uint16_t)r->pulses[i] >> 8);
    }
    return il_crc32(p, 8 + 2 * r->count);
}
static bool frame_of(const il_record_t *r, ir_frame_t *f)
{
    if (!r->count || r->count > IR_LIB_PULSES)
        return false;
    ir_frame_reset(f);
    for (unsigned i = 0; i < r->count; ++i)
    {
        int v = r->pulses[i];
        if (!v || !ir_frame_append(f, v < 0, (unsigned)(v < 0 ? -v : v)))
            return false;
    }
    return ir_frame_finish(f) && f->total_us == r->total_us && wave_crc(r) == r->crc;
}
static void encode(const ir_library_t *l, uint8_t *b)
{
    memset(b, 0, IR_LIB_BYTES);
    memcpy(b, "IRL1", 4);
    put32(b + 4, IR_LIB_FORMAT);
    put32(b + 8, l->generation);
    put32(b + 12, l->high_tx);
    put32(b + 16, l->pending_tx);
    put32(b + 20, l->next_id);
    put32(b + 24, l->last_tx);
    put32(b + 28, l->last_fingerprint);
    b[32] = l->last_op;
    b[33] = l->last_id;
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
    {
        const il_record_t *r = &l->records[i];
        uint8_t *p = b + 48 + i * IR_LIB_RECORD_BYTES;
        p[0] = r->id;
        p[1] = r->state;
        p[2] = (uint8_t)r->count;
        p[3] = (uint8_t)(r->count >> 8);
        put32(p + 4, r->revision);
        put32(p + 8, r->tx);
        put32(p + 12, r->crc);
        put32(p + 16, r->total_us);
        memcpy(p + 20, r->name, IR_LIB_NAME);
        for (unsigned j = 0; j < IR_LIB_PULSES; ++j)
        {
            p[48 + j * 2] = (uint8_t)r->pulses[j];
            p[49 + j * 2] = (uint8_t)((uint16_t)r->pulses[j] >> 8);
        }
    }
    put32(b + 44, il_crc32(b, 44)); /* header CRC, plus full payload CRC in reserved header */
    put32(b + 36, il_crc32(b + 48, IR_LIB_BYTES - 48));
    put32(b + 44, il_crc32(b, 44));
}
static bool decode(ir_library_t *l, const uint8_t *b, size_t bytes)
{
    if ((bytes != IR_LIB_BYTES && bytes != IR_LIB_LEGACY_BYTES) || memcmp(b, "IRL1", 4) || get32(b + 4) != IR_LIB_FORMAT || get32(b + 44) != il_crc32(b, 44) ||
        get32(b + 36) != il_crc32(b + 48, bytes - 48))
        return false;
    l->generation = get32(b + 8);
    l->high_tx = get32(b + 12);
    l->pending_tx = get32(b + 16);
    l->next_id = (uint16_t)get32(b + 20);
    l->last_tx = get32(b + 24);
    l->last_fingerprint = get32(b + 28);
    l->last_op = b[32];
    l->last_id = b[33];
    if (!l->generation || get32(b + 20) < IR_LIB_FIRST || get32(b + 20) > IR_LIB_LAST + 1 ||
        l->pending_tx > l->high_tx || l->last_tx > l->high_tx)
        return false;
    ir_frame_t f;
    for (unsigned i = 0; i < (bytes - 48) / IR_LIB_RECORD_BYTES; ++i)
    {
        il_record_t *r = &l->records[i];
        const uint8_t *p = b + 48 + i * IR_LIB_RECORD_BYTES;
        memset(r, 0, sizeof(*r));
        r->id = p[0];
        r->state = p[1];
        r->count = (uint16_t)(p[2] | p[3] << 8);
        r->revision = get32(p + 4);
        r->tx = get32(p + 8);
        r->crc = get32(p + 12);
        r->total_us = get32(p + 16);
        memcpy(r->name, p + 20, IR_LIB_NAME);
        for (unsigned j = 0; j < IR_LIB_PULSES; ++j)
            r->pulses[j] = (int16_t)(p[48 + j * 2] | p[49 + j * 2] << 8);
        if (!r->id)
        {
            if (r->state)
                return false;
            continue;
        }
        if (r->id < IR_LIB_FIRST || r->id >= l->next_id || !r->tx || r->tx > l->high_tx || !r->revision ||
            (r->state != IL_STAGED && r->state != IL_ACTIVE) || !il_name_valid(r->name) || !frame_of(r, &f))
            return false;
        for (unsigned j = 0; j < i; ++j)
            if (l->records[j].id &&
                (l->records[j].id == r->id || l->records[j].tx == r->tx || !strcmp(l->records[j].name, r->name)))
                return false;
    }
    return true;
}
il_error_t il_init(ir_library_t *l, il_read_t read, il_write_t write, void *ctx)
{
    memset(l, 0, sizeof(*l));
    l->read = read;
    l->write = write;
    l->context = ctx;
    l->next_id = IR_LIB_FIRST;
    l->bank = 1;
    if (!read || !write)
        return IL_INVALID;
    uint8_t (*b)[IR_LIB_BYTES] = malloc(2 * IR_LIB_BYTES);
    ir_library_t *a = calloc(2, sizeof(*a));
    il_error_t result = IL_OK;
    if (!b || !a) { free(b); free(a); return IL_IO; }
    size_t n[2] = {IR_LIB_BYTES, IR_LIB_BYTES};
    int e[2];
    for (unsigned i = 0; i < 2; ++i) {
        e[i] = read(ctx, i, b[i], &n[i]);
        if (e[i] < 0) { result = IL_IO; goto done; }
        if (!e[i] && !decode(&a[i], b[i], n[i])) { result = IL_CORRUPT; goto done; }
    }
    if (e[0] == 1 && e[1] == 1) { l->ready = true; goto done; }
    unsigned pick = e[0] == 1 ? 1 : e[1] == 1 ? 0 : a[1].generation > a[0].generation ? 1 : 0;
    /* Never revive a deleted action from a missing or corrupt newer bank.
       Mixed 4/16-slot banks are valid during the first normal committed write. */
    if (((e[0] == 1 || e[1] == 1) && (pick != 0 || a[pick].generation != 1)) ||
        (!e[0] && !e[1] && (a[0].generation == a[1].generation ||
        ((uint64_t)a[0].generation + 1 != a[1].generation && (uint64_t)a[1].generation + 1 != a[0].generation)))) {
        result = IL_CORRUPT; goto done;
    }
    *l = a[pick]; l->bank = pick; l->read = read; l->write = write; l->context = ctx; l->ready = true;
done:
    free(a); free(b); return result;
}

static il_error_t persist(ir_library_t *l, ir_library_t *next)
{
    if (!l->ready || l->generation == UINT32_MAX)
        return IL_IO;
    next->generation = l->generation + 1;
    uint8_t *b = malloc(2 * IR_LIB_BYTES);
    if (!b) return IL_IO;
    uint8_t *check = b + IR_LIB_BYTES;
    encode(next, b);
    size_t n = IR_LIB_BYTES;
    unsigned bank = 1 - l->bank;
    if (l->write(l->context, bank, b, IR_LIB_BYTES) || l->read(l->context, bank, check, &n) || n != IR_LIB_BYTES ||
        memcmp(b, check, n))
    {
        free(b);
        l->ready = false;
        return IL_IO;
    }
    free(b);
    next->bank = bank;
    *l = *next;
    return IL_OK;
}
static int find(const ir_library_t *l, uint8_t id)
{
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
        if (l->records[i].id == id)
            return (int)i;
    return -1;
}
static bool name_free(const ir_library_t *l, const char *name, uint8_t id)
{
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
        if (l->records[i].id && l->records[i].id != id && !strcmp(l->records[i].name, name))
            return false;
    return true;
}
il_error_t il_begin(ir_library_t *l, uint32_t tx)
{
    if (!l->ready)
        return IL_IO;
    if (!tx)
        return IL_INVALID;
    if (tx == l->pending_tx)
        return l->learning || l->temp_valid ? IL_OK : IL_ABORTED;
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
        if (l->records[i].id && l->records[i].tx == tx)
            return IL_OK;
    if (tx <= l->high_tx)
        return IL_STALE;
    if (l->learning || l->temp_valid)
        return IL_BUSY;
    unsigned count = 0;
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
        count += l->records[i].id != 0;
    if (count == IR_LIB_MAX || l->next_id > IR_LIB_LAST)
        return IL_FULL;
    ir_library_t next = *l;
    next.high_tx = tx;
    next.pending_tx = tx;
    next.learning = true;
    next.temp_valid = false;
    memset(&next.temp, 0, sizeof(next.temp));
    return persist(l, &next);
}
il_error_t il_capture(ir_library_t *l, uint32_t tx, const ir_frame_t *f)
{
    if (!l->ready || !l->learning || tx != l->pending_tx)
        return IL_STALE;
    l->learning = false;
    if (!f || !f->count || f->count > IR_LIB_PULSES)
        return IL_INVALID;
    il_record_t r = {0};
    r.tx = tx;
    r.state = IL_TEMP;
    r.count = (uint16_t)f->count;
    r.total_us = f->total_us;
    for (unsigned i = 0; i < r.count; ++i)
    {
        if (f->pulses[i].duration_us > 30000 || f->pulses[i].mark != (i % 2 == 0))
            return IL_INVALID;
        r.pulses[i] = (int16_t)(f->pulses[i].mark ? f->pulses[i].duration_us : -(int)f->pulses[i].duration_us);
    }
    r.crc = wave_crc(&r);
    ir_frame_t check;
    if (!frame_of(&r, &check))
        return IL_INVALID;
    l->temp = r;
    l->temp_valid = true;
    return IL_OK;
}
il_error_t il_cancel(ir_library_t *l, uint32_t tx)
{
    if (!l->ready)
        return IL_IO;
    if (!tx || tx > l->high_tx)
        return IL_INVALID;
    if (tx != l->pending_tx)
        return IL_OK;
    ir_library_t next = *l;
    next.pending_tx = 0;
    next.learning = false;
    next.temp_valid = false;
    memset(&next.temp, 0, sizeof(next.temp));
    return persist(l, &next);
}
il_error_t il_save(ir_library_t *l, uint32_t tx, const char *name, il_record_t *out)
{
    if (!l->ready)
        return IL_IO;
    if (!il_name_valid(name))
        return IL_INVALID;
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
        if (l->records[i].id && l->records[i].tx == tx)
        {
            if (strcmp(l->records[i].name, name))
                return IL_CONFLICT;
            if (out)
                *out = l->records[i];
            return IL_OK;
        }
    if (!l->temp_valid || l->pending_tx != tx)
        return IL_ABORTED;
    if (!name_free(l, name, 0))
        return IL_CONFLICT;
    int slot = -1;
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
        if (!l->records[i].id)
        {
            slot = (int)i;
            break;
        }
    if (slot < 0 || l->next_id > IR_LIB_LAST)
        return IL_FULL;
    ir_library_t next = *l;
    il_record_t *r = &next.records[slot];
    *r = l->temp;
    r->id = (uint8_t)next.next_id++;
    r->state = IL_STAGED;
    r->revision = 1;
    memcpy(r->name, name, strlen(name) + 1);
    next.pending_tx = 0;
    next.temp_valid = false;
    next.learning = false;
    il_error_t e = persist(l, &next);
    if (e == IL_OK && out)
        *out = l->records[slot];
    return e;
}
il_error_t il_bind(ir_library_t *l, uint32_t tx, uint8_t id, uint32_t rev, il_record_t *out)
{
    if (!l->ready)
        return IL_IO;
    int i = find(l, id);
    if (i < 0)
        return IL_NOT_FOUND;
    il_record_t *r = &l->records[i];
    if (r->tx != tx || !rev || rev == UINT32_MAX)
        return IL_STALE;
    if (r->state == IL_ACTIVE && r->revision == rev + 1)
    {
        if (out)
            *out = *r;
        return IL_OK;
    }
    if (r->state != IL_STAGED || r->revision != rev)
        return IL_STALE;
    ir_library_t next = *l;
    next.records[i].state = IL_ACTIVE;
    next.records[i].revision = rev + 1;
    il_error_t e = persist(l, &next);
    if (e == IL_OK && out)
        *out = l->records[i];
    return e;
}
static uint32_t fingerprint(unsigned op, uint8_t id, uint32_t rev, const char *name)
{
    uint8_t p[32] = {0};
    p[0] = (uint8_t)op;
    p[1] = id;
    put32(p + 2, rev);
    if (name)
        memcpy(p + 6, name, strlen(name));
    return il_crc32(p, sizeof(p));
}
static il_error_t mutate(ir_library_t *l, unsigned op, uint32_t tx, uint8_t id, uint32_t rev, const char *name,
                         il_record_t *out)
{
    if (!l->ready)
        return IL_IO;
    if (!tx || id < IR_LIB_FIRST || !rev || (op == 1 && !il_name_valid(name)))
        return IL_INVALID;
    uint32_t fp = fingerprint(op, id, rev, name);
    if (tx == l->last_tx)
    {
        if (l->last_op != op || l->last_fingerprint != fp)
            return IL_CONFLICT;
        int i = find(l, id);
        if (out && i >= 0)
            *out = l->records[i];
        return IL_OK;
    }
    if (tx <= l->high_tx)
        return IL_STALE;
    if (l->learning || l->temp_valid)
        return IL_BUSY;
    int i = find(l, id);
    if (i < 0)
        return IL_NOT_FOUND;
    if (l->records[i].revision != rev || rev == UINT32_MAX)
        return IL_STALE;
    if (name && !name_free(l, name, id))
        return IL_CONFLICT;
    ir_library_t next = *l;
    next.high_tx = tx;
    next.last_tx = tx;
    next.last_op = (uint8_t)op;
    next.last_id = id;
    next.last_fingerprint = fp;
    if (op == 1)
    {
        memset(next.records[i].name, 0, IR_LIB_NAME);
        memcpy(next.records[i].name, name, strlen(name));
        ++next.records[i].revision;
    }
    else
        memset(&next.records[i], 0, sizeof(next.records[i]));
    il_error_t e = persist(l, &next);
    if (e == IL_OK && out)
        *out = l->records[i];
    return e;
}
il_error_t il_rename(ir_library_t *l, uint32_t tx, uint8_t id, uint32_t rev, const char *name, il_record_t *out)
{
    return mutate(l, 1, tx, id, rev, name, out);
}
il_error_t il_delete(ir_library_t *l, uint32_t tx, uint8_t id, uint32_t rev)
{
    return mutate(l, 2, tx, id, rev, NULL, NULL);
}
il_error_t il_status(const ir_library_t *l, uint32_t tx, il_record_t *out)
{
    if (!l->ready)
        return IL_IO;
    if (!tx || !out)
        return IL_INVALID;
    memset(out, 0, sizeof(*out));
    out->tx = tx;
    if (tx == l->last_tx)
    {
        int slot = find(l, l->last_id);
        if (slot >= 0)
            *out = l->records[slot];
        else
        {
            out->id = l->last_id;
            out->state = IL_DELETED;
        }
        return IL_OK;
    }
    for (unsigned i = 0; i < IR_LIB_MAX; ++i)
        if (l->records[i].id && l->records[i].tx == tx)
        {
            *out = l->records[i];
            return IL_OK;
        }
    if (tx == l->pending_tx)
    {
        if (l->temp_valid)
            *out = l->temp;
        else
            out->state = l->learning ? IL_LEARNING : IL_LOST;
        return IL_OK;
    }
    out->state = tx && tx <= l->high_tx ? IL_CANCELLED : IL_NONE;
    return IL_NOT_FOUND;
}
bool il_load(const ir_library_t *l, uint8_t id, uint32_t rev, uint32_t crc, ir_frame_t *f)
{
    int i = find(l, id);
    return l->ready && i >= 0 && l->records[i].state == IL_ACTIVE && l->records[i].revision == rev &&
           l->records[i].crc == crc && frame_of(&l->records[i], f);
}
