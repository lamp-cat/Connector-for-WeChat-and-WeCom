/*
 * qq-decrypt: Read-only QQNT (SQLCipher 4 + 1024-byte header + WAL) verifier and decryptor.
 * Uses macOS CommonCrypto (zero external crypto dependencies).
 * Keys are read from stdin only (never argv/env/logs).
 */
#include <CommonCrypto/CommonCrypto.h>
#include <CommonCrypto/CommonHMAC.h>
#include <CommonCrypto/CommonKeyDerivation.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#define PAGE_SIZE_DEFAULT 4096
#define SALT_SIZE 16
#define IV_SIZE 16
#define MAX_PAGE_SIZE 65536
#define WAL_HEADER_SIZE 32
#define WAL_FRAME_HEADER_SIZE 24
#define WAL_MAGIC_LE 0x377f0682U
#define WAL_MAGIC_BE 0x377f0683U
#define WAL_VERSION 3007000U

static const char SQLITE_MAGIC[16] = "SQLite format 3\0";

typedef enum { ALG_SHA1 = 1, ALG_SHA256 = 2, ALG_SHA512 = 3, ALG_NONE = 0 } Alg;

typedef struct {
    int header_offset;
    int page_size;
    int iter;
    Alg kdf_alg;
    Alg hmac_alg;
    int reserve;
    int raw_key_mode; /* 0 = passphrase PBKDF2, 1 = 32-byte raw derived key */
} CipherParams;

static int hmac_len(Alg a) {
    switch (a) {
        case ALG_SHA1: return CC_SHA1_DIGEST_LENGTH;
        case ALG_SHA256: return CC_SHA256_DIGEST_LENGTH;
        case ALG_SHA512: return CC_SHA512_DIGEST_LENGTH;
        default: return 0;
    }
}

static int calc_reserve(Alg hmac_alg) {
    int h = hmac_len(hmac_alg);
    int total = IV_SIZE + h;
    return (total + 15) & ~15;
}

static CCPseudoRandomAlgorithm cc_prf(Alg a) {
    switch (a) {
        case ALG_SHA1: return kCCPRFHmacAlgSHA1;
        case ALG_SHA256: return kCCPRFHmacAlgSHA256;
        case ALG_SHA512: return kCCPRFHmacAlgSHA512;
        default: return kCCPRFHmacAlgSHA512;
    }
}

static CCHmacAlgorithm cc_hmac(Alg a) {
    switch (a) {
        case ALG_SHA1: return kCCHmacAlgSHA1;
        case ALG_SHA256: return kCCHmacAlgSHA256;
        case ALG_SHA512: return kCCHmacAlgSHA512;
        default: return kCCHmacAlgSHA512;
    }
}

static const char *alg_name(Alg a) {
    switch (a) {
        case ALG_SHA1: return "sha1";
        case ALG_SHA256: return "sha256";
        case ALG_SHA512: return "sha512";
        default: return "none";
    }
}

static Alg parse_alg(const char *s) {
    if (!s || !*s || strcmp(s, "auto") == 0) return (Alg)-1;
    if (strcmp(s, "sha1") == 0) return ALG_SHA1;
    if (strcmp(s, "sha256") == 0) return ALG_SHA256;
    if (strcmp(s, "sha512") == 0) return ALG_SHA512;
    if (strcmp(s, "none") == 0) return ALG_NONE;
    return (Alg)-1;
}

static uint32_t read_be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static uint32_t read_le32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void write_le32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xff);
    p[1] = (uint8_t)((v >> 8) & 0xff);
    p[2] = (uint8_t)((v >> 16) & 0xff);
    p[3] = (uint8_t)((v >> 24) & 0xff);
}

static int hex_decode(const char *hex, uint8_t *out, size_t max_len) {
    size_t len = strlen(hex);
    if (len % 2 != 0 || len / 2 > max_len) return -1;
    for (size_t i = 0; i < len / 2; i++) {
        unsigned int v = 0;
        if (sscanf(hex + 2 * i, "%2x", &v) != 1) return -1;
        out[i] = (uint8_t)v;
    }
    return (int)(len / 2);
}

static int read_entire_file(const char *path, uint8_t **buf_out, size_t *len_out) {
    FILE *f = fopen(path, "rb");
    if (!f) return -1;
    struct stat st;
    if (fstat(fileno(f), &st) != 0 || st.st_size < 0) {
        fclose(f);
        return -1;
    }
    size_t sz = (size_t)st.st_size;
    uint8_t *buf = malloc(sz > 0 ? sz : 1);
    if (!buf) {
        fclose(f);
        return -1;
    }
    size_t got = 0;
    while (got < sz) {
        size_t n = fread(buf + got, 1, sz - got, f);
        if (n == 0) break;
        got += n;
    }
    fclose(f);
    if (got != sz) {
        free(buf);
        return -1;
    }
    *buf_out = buf;
    *len_out = sz;
    return 0;
}

static int detect_header_offset(const uint8_t *buf, size_t len, int page_size) {
    if (len >= 16 && memcmp(buf, SQLITE_MAGIC, 16) == 0) return 0;
    if (len >= 8 && memcmp(buf, "QQ_NT DB", 8) == 0) return 1024;
    if (len >= (size_t)(1024 + page_size) && ((len - 1024) % (size_t)page_size == 0) && (len % (size_t)page_size != 0)) {
        return 1024;
    }
    if (len >= (size_t)(1024 + page_size) && memcmp(buf + 1024, SQLITE_MAGIC, 16) == 0) return 1024;
    return (len >= (size_t)(1024 + page_size)) ? 1024 : 0;
}

static int derive_keys(const uint8_t *key, size_t key_len, const uint8_t *salt, const CipherParams *p,
                       uint8_t enc_key[32], uint8_t mac_key[32]) {
    if (p->raw_key_mode) {
        if (key_len != 32) return -1;
        memcpy(enc_key, key, 32);
    } else {
        if (CCKeyDerivationPBKDF(kCCPBKDF2, (const char *)key, key_len, salt, SALT_SIZE,
                                 cc_prf(p->kdf_alg), (unsigned)p->iter, enc_key, 32) != kCCSuccess) {
            return -1;
        }
    }
    if (p->hmac_alg != ALG_NONE) {
        uint8_t mac_salt[SALT_SIZE];
        for (int i = 0; i < SALT_SIZE; i++) mac_salt[i] = salt[i] ^ 0x3a;
        if (CCKeyDerivationPBKDF(kCCPBKDF2, (const char *)enc_key, 32, mac_salt, SALT_SIZE,
                                 cc_prf(p->kdf_alg), 2, mac_key, 32) != kCCSuccess) {
            return -1;
        }
    }
    return 0;
}

static int verify_page_hmac(const uint8_t *page, uint32_t pgno, const CipherParams *p, const uint8_t mac_key[32]) {
    if (p->hmac_alg == ALG_NONE) return 0;
    int start = (pgno == 1) ? SALT_SIZE : 0;
    int end = p->page_size - p->reserve + IV_SIZE;
    int hlen = hmac_len(p->hmac_alg);
    if (end <= start || end + hlen > p->page_size) return -1;
    uint8_t pgno_le[4];
    write_le32(pgno_le, pgno);

    CCHmacContext ctx;
    CCHmacInit(&ctx, cc_hmac(p->hmac_alg), mac_key, 32);
    CCHmacUpdate(&ctx, page + start, (size_t)(end - start));
    CCHmacUpdate(&ctx, pgno_le, 4);
    uint8_t digest[CC_SHA512_DIGEST_LENGTH];
    CCHmacFinal(&ctx, digest);

    uint8_t diff = 0;
    for (int i = 0; i < hlen; i++) diff |= (uint8_t)(digest[i] ^ page[end + i]);
    return diff == 0 ? 0 : -1;
}

static int is_all_zero(const uint8_t *buf, size_t len) {
    for (size_t i = 0; i < len; i++) {
        if (buf[i] != 0) return 0;
    }
    return 1;
}

static int decrypt_page(uint8_t *dst, const uint8_t *src, uint32_t pgno, const CipherParams *p,
                        const uint8_t enc_key[32], const uint8_t mac_key[32]) {
    if (pgno > 1 && is_all_zero(src, (size_t)p->page_size)) {
        memset(dst, 0, (size_t)p->page_size);
        return 0;
    }
    if (verify_page_hmac(src, pgno, p, mac_key) != 0) return -1;
    int start = (pgno == 1) ? SALT_SIZE : 0;
    int end = p->page_size - p->reserve;
    if (end <= start || ((end - start) % 16 != 0)) return -1;
    const uint8_t *iv = src + end;
    size_t out_len = 0;
    CCCryptorStatus st = CCCrypt(kCCDecrypt, kCCAlgorithmAES, 0,
                                 enc_key, 32, iv,
                                 src + start, (size_t)(end - start),
                                 dst + start, (size_t)(end - start), &out_len);
    if (st != kCCSuccess || out_len != (size_t)(end - start)) return -1;
    memcpy(dst + end, src + end, (size_t)p->reserve);
    if (pgno == 1) {
        memcpy(dst, SQLITE_MAGIC, 16);
        dst[18] = 1;
        dst[19] = 1;
    }
    return 0;
}

static int valid_sqlite_page1(const uint8_t *plain, int expected_page_size) {
    uint16_t ps = (uint16_t)((plain[16] << 8) | plain[17]);
    uint32_t real_ps = (ps == 1) ? 65536U : (uint32_t)ps;
    if (real_ps != (uint32_t)expected_page_size) return 0;
    if (plain[18] != 1 && plain[18] != 2) return 0;
    if (plain[19] != 1 && plain[19] != 2) return 0;
    if (plain[21] != 64 || plain[22] != 32 || plain[23] != 32) return 0;
    return 1;
}

static void wal_checksum(int big_endian, const uint8_t *buf, size_t len, uint32_t *s1, uint32_t *s2) {
    uint32_t x1 = *s1, x2 = *s2;
    for (size_t i = 0; i + 8 <= len; i += 8) {
        uint32_t a = big_endian ? read_be32(buf + i) : read_le32(buf + i);
        uint32_t b = big_endian ? read_be32(buf + i + 4) : read_le32(buf + i + 4);
        x1 += a + x2;
        x2 += b + x1;
    }
    *s1 = x1;
    *s2 = x2;
}

static int apply_wal(uint8_t **db_buf, size_t *db_len, const uint8_t *wal, size_t wal_len, int page_size) {
    if (wal_len < WAL_HEADER_SIZE) return 0;
    uint32_t magic = read_be32(wal);
    int be = 0;
    if (magic == WAL_MAGIC_LE) be = 0;
    else if (magic == WAL_MAGIC_BE) be = 1;
    else return -1;

    if (read_be32(wal + 4) != WAL_VERSION) return -1;
    if ((int)read_be32(wal + 8) != page_size) return -1;
    uint32_t salt1 = read_be32(wal + 16);
    uint32_t salt2 = read_be32(wal + 20);
    uint32_t s1 = 0, s2 = 0;
    wal_checksum(be, wal, 24, &s1, &s2);
    if (s1 != read_be32(wal + 24) || s2 != read_be32(wal + 28)) return -1;

    size_t frame_sz = (size_t)(WAL_FRAME_HEADER_SIZE + page_size);
    size_t max_frames = (wal_len - WAL_HEADER_SIZE) / frame_sz;
    if (max_frames == 0) return 0;

    uint32_t *pend_pg = calloc(max_frames, sizeof(uint32_t));
    size_t *pend_off = calloc(max_frames, sizeof(size_t));
    if (!pend_pg || !pend_off) {
        free(pend_pg);
        free(pend_off);
        return -1;
    }
    size_t pend_cnt = 0;

    size_t cap_pages = (*db_len / (size_t)page_size) + max_frames + 1;
    size_t *committed_off = malloc(cap_pages * sizeof(size_t));
    if (!committed_off) {
        free(pend_pg);
        free(pend_off);
        return -1;
    }
    for (size_t i = 0; i < cap_pages; i++) committed_off[i] = (size_t)-1;
    uint32_t committed_db_pages = (uint32_t)(*db_len / (size_t)page_size);

    for (size_t off = WAL_HEADER_SIZE; off + frame_sz <= wal_len; off += frame_sz) {
        const uint8_t *fh = wal + off;
        uint32_t pgno = read_be32(fh);
        uint32_t commit = read_be32(fh + 4);
        if (pgno == 0 || read_be32(fh + 8) != salt1 || read_be32(fh + 12) != salt2) break;
        wal_checksum(be, fh, 8, &s1, &s2);
        wal_checksum(be, wal + off + WAL_FRAME_HEADER_SIZE, (size_t)page_size, &s1, &s2);
        if (s1 != read_be32(fh + 16) || s2 != read_be32(fh + 20)) break;
        pend_pg[pend_cnt] = pgno;
        pend_off[pend_cnt] = off + WAL_FRAME_HEADER_SIZE;
        pend_cnt++;
        if (commit != 0) {
            for (size_t i = 0; i < pend_cnt; i++) {
                if (pend_pg[i] < cap_pages) {
                    committed_off[pend_pg[i]] = pend_off[i];
                }
            }
            pend_cnt = 0;
            committed_db_pages = commit;
        }
    }

    size_t target_len = (size_t)committed_db_pages * (size_t)page_size;
    if (target_len > *db_len) {
        uint8_t *grown = realloc(*db_buf, target_len);
        if (!grown) {
            free(pend_pg);
            free(pend_off);
            free(committed_off);
            return -1;
        }
        memset(grown + *db_len, 0, target_len - *db_len);
        *db_buf = grown;
    }
    *db_len = target_len;
    for (uint32_t p = 1; p <= committed_db_pages && p < cap_pages; p++) {
        if (committed_off[p] != (size_t)-1) {
            memcpy(*db_buf + (size_t)(p - 1) * (size_t)page_size, wal + committed_off[p], (size_t)page_size);
        }
    }
    free(pend_pg);
    free(pend_off);
    free(committed_off);
    return 0;
}

static int find_params(const uint8_t *page1, const uint8_t *key, size_t key_len, CipherParams *p,
                       Alg want_kdf, Alg want_hmac, int want_iter) {
    Alg kdfs[3] = {ALG_SHA512, ALG_SHA1, ALG_SHA256};
    Alg hmacs[4] = {ALG_SHA1, ALG_SHA512, ALG_SHA256, ALG_NONE};
    int iters[3] = {4000, 256000, 64000};
    uint8_t plain[MAX_PAGE_SIZE];

    for (int rm = 0; rm < 2; rm++) {
        if (rm == 1 && key_len != 32) continue;
        for (int ii = 0; ii < 3; ii++) {
            int it = iters[ii];
            if (want_iter > 0 && it != want_iter) continue;
            if (rm == 1 && ii > 0) continue; /* raw key does not iterate PBKDF2 for enc_key */
            for (int ki = 0; ki < 3; ki++) {
                Alg k = kdfs[ki];
                if ((int)want_kdf != -1 && k != want_kdf) continue;
                for (int hi = 0; hi < 4; hi++) {
                    Alg h = hmacs[hi];
                    if ((int)want_hmac != -1 && h != want_hmac) continue;
                    CipherParams cand = *p;
                    cand.raw_key_mode = rm;
                    cand.iter = it;
                    cand.kdf_alg = k;
                    cand.hmac_alg = h;
                    cand.reserve = calc_reserve(h);
                    uint8_t enc_key[32], mac_key[32];
                    if (derive_keys(key, key_len, page1, &cand, enc_key, mac_key) != 0) continue;
                    if (decrypt_page(plain, page1, 1, &cand, enc_key, mac_key) == 0 &&
                        valid_sqlite_page1(plain, cand.page_size)) {
                        *p = cand;
                        return 0;
                    }
                }
            }
        }
    }
    return -1;
}

static int read_stdin_key(uint8_t *out, size_t max_len, int *is_hex_raw) {
    char buf[4096];
    if (!fgets(buf, sizeof(buf), stdin)) return -1;
    size_t len = strlen(buf);
    while (len > 0 && (buf[len - 1] == '\n' || buf[len - 1] == '\r')) buf[--len] = '\0';
    *is_hex_raw = 0;
    if (strncmp(buf, "hex:", 4) == 0) {
        int n = hex_decode(buf + 4, out, max_len);
        if (n <= 0) return -1;
        *is_hex_raw = (n == 32);
        return n;
    }
    if (len > max_len) return -1;
    memcpy(out, buf, len);
    return (int)len;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: qq-decrypt <verify|decrypt> ...\n");
        return 2;
    }
    const char *cmd = argv[1];
    const char *db_path = NULL, *wal_path = NULL, *out_path = NULL;
    int page_size = PAGE_SIZE_DEFAULT;
    int want_iter = 0;
    int header_override = -1;
    Alg want_kdf = (Alg)-1, want_hmac = (Alg)-1;

    for (int i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--db") == 0 && i + 1 < argc) db_path = argv[++i];
        else if (strcmp(argv[i], "--wal") == 0 && i + 1 < argc) wal_path = argv[++i];
        else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) out_path = argv[++i];
        else if (strcmp(argv[i], "--page-size") == 0 && i + 1 < argc) page_size = atoi(argv[++i]);
        else if (strcmp(argv[i], "--iter") == 0 && i + 1 < argc) want_iter = atoi(argv[++i]);
        else if (strcmp(argv[i], "--header-offset") == 0 && i + 1 < argc) header_override = atoi(argv[++i]);
        else if (strcmp(argv[i], "--kdf") == 0 && i + 1 < argc) want_kdf = parse_alg(argv[++i]);
        else if (strcmp(argv[i], "--hmac") == 0 && i + 1 < argc) want_hmac = parse_alg(argv[++i]);
    }
    if (!db_path || page_size < 512 || page_size > MAX_PAGE_SIZE) {
        fprintf(stderr, "invalid arguments\n");
        return 2;
    }

    uint8_t *raw = NULL;
    size_t raw_len = 0;
    if (read_entire_file(db_path, &raw, &raw_len) != 0) {
        printf("{\"ok\":false,\"error\":\"cannot_read_db\"}\n");
        return 1;
    }
    int hoff = (header_override >= 0) ? header_override : detect_header_offset(raw, raw_len, page_size);
    if (raw_len < (size_t)(hoff + page_size)) {
        free(raw);
        printf("{\"ok\":false,\"error\":\"db_too_short\"}\n");
        return 1;
    }

    size_t db_len = raw_len - (size_t)hoff;
    uint8_t *db_buf = malloc(db_len);
    if (!db_buf) {
        free(raw);
        return 1;
    }
    memcpy(db_buf, raw + hoff, db_len);
    free(raw);

    if (memcmp(db_buf, SQLITE_MAGIC, 16) == 0) {
        if (strcmp(cmd, "verify") == 0) {
            printf("{\"ok\":true,\"encrypted\":false,\"header_offset\":%d,\"page_size\":%d}\n", hoff, page_size);
            free(db_buf);
            return 0;
        }
        if (wal_path && *wal_path) {
            uint8_t *wal = NULL;
            size_t wal_len = 0;
            if (read_entire_file(wal_path, &wal, &wal_len) == 0) {
                int wrc = apply_wal(&db_buf, &db_len, wal, wal_len, page_size);
                free(wal);
                if (wrc != 0) {
                    free(db_buf);
                    printf("{\"ok\":false,\"error\":\"wal_invalid\"}\n");
                    return 1;
                }
            }
        }
        if (db_len >= (size_t)page_size) {
            db_buf[18] = 1;
            db_buf[19] = 1;
        }
        if (!out_path) {
            free(db_buf);
            return 2;
        }
        FILE *out = fopen(out_path, "wb");
        if (!out) {
            free(db_buf);
            return 1;
        }
        size_t w = fwrite(db_buf, 1, db_len, out);
        fclose(out);
        chmod(out_path, 0600);
        free(db_buf);
        if (w != db_len) return 1;
        printf("{\"ok\":true,\"encrypted\":false,\"pages\":%zu}\n", db_len / (size_t)page_size);
        return 0;
    }

    uint8_t key[256];
    int is_hex_raw = 0;
    int key_len = read_stdin_key(key, sizeof(key), &is_hex_raw);
    if (key_len <= 0) {
        free(db_buf);
        printf("{\"ok\":false,\"error\":\"empty_key\"}\n");
        return 1;
    }

    CipherParams params = {
        .header_offset = hoff,
        .page_size = page_size,
        .iter = want_iter > 0 ? want_iter : 4000,
        .kdf_alg = want_kdf,
        .hmac_alg = want_hmac,
        .reserve = 0,
        .raw_key_mode = 0,
    };
    if (find_params(db_buf, key, (size_t)key_len, &params, want_kdf, want_hmac, want_iter) != 0) {
        memset(key, 0, sizeof(key));
        free(db_buf);
        printf("{\"ok\":false,\"error\":\"key_mismatch\"}\n");
        return 1;
    }

    if (strcmp(cmd, "verify") == 0) {
        memset(key, 0, sizeof(key));
        free(db_buf);
        printf("{\"ok\":true,\"encrypted\":true,\"header_offset\":%d,\"page_size\":%d,\"iter\":%d,"
               "\"kdf\":\"%s\",\"hmac\":\"%s\",\"raw_key\":%s}\n",
               params.header_offset, params.page_size, params.iter,
               alg_name(params.kdf_alg), alg_name(params.hmac_alg),
               params.raw_key_mode ? "true" : "false");
        return 0;
    }

    if (strcmp(cmd, "decrypt") != 0 || !out_path) {
        memset(key, 0, sizeof(key));
        free(db_buf);
        return 2;
    }

    if (wal_path && *wal_path) {
        uint8_t *wal = NULL;
        size_t wal_len = 0;
        if (read_entire_file(wal_path, &wal, &wal_len) == 0) {
            int wrc = apply_wal(&db_buf, &db_len, wal, wal_len, page_size);
            free(wal);
            if (wrc != 0) {
                memset(key, 0, sizeof(key));
                free(db_buf);
                printf("{\"ok\":false,\"error\":\"wal_invalid\"}\n");
                return 1;
            }
        }
    }

    if (db_len % (size_t)page_size != 0) {
        memset(key, 0, sizeof(key));
        free(db_buf);
        printf("{\"ok\":false,\"error\":\"unaligned_db\"}\n");
        return 1;
    }

    uint8_t enc_key[32], mac_key[32];
    if (derive_keys(key, (size_t)key_len, db_buf, &params, enc_key, mac_key) != 0) {
        memset(key, 0, sizeof(key));
        free(db_buf);
        return 1;
    }
    memset(key, 0, sizeof(key));

    size_t pages = db_len / (size_t)page_size;
    uint8_t *plain = malloc(db_len);
    if (!plain) {
        memset(enc_key, 0, sizeof(enc_key));
        memset(mac_key, 0, sizeof(mac_key));
        free(db_buf);
        return 1;
    }
    for (size_t pg = 0; pg < pages; pg++) {
        if (decrypt_page(plain + pg * (size_t)page_size, db_buf + pg * (size_t)page_size,
                         (uint32_t)(pg + 1), &params, enc_key, mac_key) != 0) {
            memset(enc_key, 0, sizeof(enc_key));
            memset(mac_key, 0, sizeof(mac_key));
            free(plain);
            free(db_buf);
            printf("{\"ok\":false,\"error\":\"decrypt_page_failed\",\"page\":%zu}\n", pg + 1);
            return 1;
        }
    }
    memset(enc_key, 0, sizeof(enc_key));
    memset(mac_key, 0, sizeof(mac_key));
    free(db_buf);

    uint32_t header_db_pages = read_be32(plain + 28);
    size_t write_len = db_len;
    if (header_db_pages > 0 && (size_t)header_db_pages < pages) {
        size_t tail_off = (size_t)header_db_pages * (size_t)page_size;
        if (is_all_zero(plain + tail_off, db_len - tail_off)) {
            write_len = tail_off;
        }
    }

    FILE *out = fopen(out_path, "wb");
    if (!out) {
        free(plain);
        return 1;
    }
    size_t written = fwrite(plain, 1, write_len, out);
    fclose(out);
    chmod(out_path, 0600);
    free(plain);
    if (written != write_len) return 1;
    printf("{\"ok\":true,\"encrypted\":true,\"pages\":%zu,\"kdf\":\"%s\",\"hmac\":\"%s\",\"iter\":%d}\n",
           write_len / (size_t)page_size, alg_name(params.kdf_alg), alg_name(params.hmac_alg), params.iter);
    return 0;
}
