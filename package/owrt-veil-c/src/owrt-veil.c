/*
 * OWRT Veil — device-side daemon (native C client).
 *
 * Reserve management transport for OpenWrt: keeps SSH and LuCI reachable
 * through the Veil gateway when the primary Xray transport is unavailable.
 *
 * Wire-compatible (byte-for-byte) with the Python reference implementation
 * (package/owrt-veil): same frame format, same X25519/Ed25519/ChaCha20-Poly1305
 * session handshake, same HKDF-SHA256 key derivation and same stream multiplexing.
 *
 * Only vetted libsodium primitives are used:
 *   - crypto_scalarmult_curve25519(_base)   X25519 key exchange
 *   - crypto_sign_seed_keypair / detached   Ed25519 device/gateway signatures
 *   - crypto_aead_chacha20poly1305_ietf_*   AEAD framing
 *   - crypto_hash_sha256                    transcript hash
 *   - crypto_auth_hmacsha256                HMAC-SHA256 (RFC 5869 HKDF)
 *   - randombytes_buf                       key/nonce/session-id entropy
 * There is no custom cryptography.
 *
 * Subcommands:
 *   gen-keys    generate /etc/owrt-veil/device.key (Ed25519 seed, 0600) if absent
 *   device-pub  print the device public key (hex) for gateway registration
 *   status      print a JSON status summary (no secrets)
 *   run         foreground daemon loop (managed by procd)
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <signal.h>
#include <sodium.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

/* ------------------------------------------------------------------ */
/* Constants (must match veil/frames.py, veil/crypto.py, veil/handshake.py) */

#define MAGIC0 0x56
#define MAGIC1 0x45
#define VERSION 1

#define F_HELLO 0x01
#define F_HELLO_ACK 0x02
#define F_OPEN 0x03
#define F_OPEN_ACK 0x04
#define F_DATA 0x05
#define F_PING 0x06
#define F_PONG 0x07
#define F_CLOSE 0x08
#define F_COMMAND 0x09
#define F_COMMAND_RESULT 0x0A

#define CONTROL_STREAM 0
#define TACHYON_STREAM 0xFFFF
#define SSH_STREAM_MIN 0x8000
#define SSH_STREAM_MAX 0xFEFF
#define SSCLASH_STREAM_MIN 0xFF00
#define SSCLASH_STREAM_MAX 0xFFFE
#define LUCI_STREAM_MIN 1
#define LUCI_STREAM_MAX 0x7FFF

#define KEY_LEN 32
#define AEAD_NONCE_LEN 12
#define TAG_LEN 16
#define ED25519_PUB_LEN 32
#define ED25519_SIG_LEN 64
#define SESSION_ID_LEN 16
#define HS_NONCE_LEN 16

#define HEADER_LEN 28 /* prefix(16) + nonce(12) */
#define MAX_PAYLOAD 65535
#define MAX_FRAME (HEADER_LEN + MAX_PAYLOAD)

#define PROTOCOL_NAME "OWRT-VEIL-v1"
#define HELLO_CTX "VEIL-HELLO\x01"
#define ACK_CTX "VEIL-ACK\x01"

#define MAX_STREAMS 64

/* ------------------------------------------------------------------ */
/* Defaults (match the Python daemon DEFAULTS) */

typedef struct {
    char enabled[8];
    char device_id[256];
    char hub_host[256];
    char hub_port[8];
    char ping_interval[8];
    char ping_timeout[8];
    char connect_timeout[8];
    char reconnect_min[8];
    char reconnect_max[8];
    char ssh_host[256];
    char ssh_port[8];
    char luci_host[256];
    char luci_port[8];
    char tachyon_port[8];
    char restart_xray_cmd[512];
    char max_frame_payload[8];
} cfg_t;

static const char *KEY_DIR = "/etc/owrt-veil";
static const char *STATE_DIR = "/tmp/owrt-veil";
static const char *STATE_FILE = "/tmp/owrt-veil/status.json";
static const char *PID_FILE = "/tmp/owrt-veil/pid";
static const char *CONFIG_NAME = "owrtveil";
static const char *CONFIG_SECTION = "main";

static volatile sig_atomic_t g_shutdown = 0;

/* ------------------------------------------------------------------ */
/* Forward declarations */

static void derive_device_id(const cfg_t *c, char *out);
static void g_sigterm(int sig);

/* ------------------------------------------------------------------ */
/* Helpers */

static void die(const char *msg) {
    fprintf(stderr, "owrt-veil: %s\n", msg);
    exit(1);
}

static uint64_t monotonic_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000 + (uint64_t)ts.tv_nsec / 1000000;
}

static void put_u16_le(uint8_t *out, uint16_t v) {
    out[0] = (uint8_t)(v & 0xff);
    out[1] = (uint8_t)((v >> 8) & 0xff);
}
static void put_u64_le(uint8_t *out, uint64_t v) {
    for (int i = 0; i < 8; i++) out[i] = (uint8_t)((v >> (8 * i)) & 0xff);
}
static uint16_t get_u16_le(const uint8_t *p) {
    return (uint16_t)(p[0] | (p[1] << 8));
}
static uint64_t get_u64_le(const uint8_t *p) {
    uint64_t v = 0;
    for (int i = 0; i < 8; i++) v |= ((uint64_t)p[i]) << (8 * i);
    return v;
}
static void put_u64_be(uint8_t *out, uint64_t v) {
    for (int i = 0; i < 8; i++) out[i] = (uint8_t)((v >> (8 * (7 - i))) & 0xff);
}
static uint64_t get_u64_be(const uint8_t *p) {
    uint64_t v = 0;
    for (int i = 0; i < 8; i++) v = (v << 8) | p[i];
    return v;
}

static int read_file(const char *path, uint8_t *out, size_t max) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    ssize_t n = read(fd, out, max);
    close(fd);
    return (int)n;
}

static int write_file_mode(const char *path, const void *data, size_t len, mode_t mode) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, mode);
    if (fd < 0) return -1;
    ssize_t n = write(fd, data, len);
    int rc = close(fd);
    (void)rc;
    return n == (ssize_t)len ? 0 : -1;
}

/* ------------------------------------------------------------------ */
/* Config via UCI (popen to `uci -q get owrtveil.main.<key>`) */

static int uci_get(const char *key, char *out, size_t outlen) {
    char cmd[512];
    snprintf(cmd, sizeof(cmd), "uci -q get %s.%s.%s 2>/dev/null", CONFIG_NAME, CONFIG_SECTION, key);
    FILE *p = popen(cmd, "r");
    if (!p) return -1;
    size_t n = fread(out, 1, outlen - 1, p);
    int rc = pclose(p);
    out[n] = '\0';
    while (n > 0 && (out[n - 1] == '\n' || out[n - 1] == '\r')) out[--n] = '\0';
    if (rc != 0 || n == 0) return -1;
    return 0;
}

static void cfg_set(cfg_t *c, const char *key, char *field, size_t fieldlen, const char *dflt) {
    if (uci_get(key, field, fieldlen) == 0) return;
    snprintf(field, fieldlen, "%s", dflt);
}

static void load_config(cfg_t *c) {
    cfg_set(c, "enabled", c->enabled, sizeof(c->enabled), "0");
    cfg_set(c, "device_id", c->device_id, sizeof(c->device_id), "");
    cfg_set(c, "hub_host", c->hub_host, sizeof(c->hub_host), "");
    cfg_set(c, "hub_port", c->hub_port, sizeof(c->hub_port), "8446");
    cfg_set(c, "ping_interval", c->ping_interval, sizeof(c->ping_interval), "30");
    cfg_set(c, "ping_timeout", c->ping_timeout, sizeof(c->ping_timeout), "10");
    cfg_set(c, "connect_timeout", c->connect_timeout, sizeof(c->connect_timeout), "15");
    cfg_set(c, "reconnect_min", c->reconnect_min, sizeof(c->reconnect_min), "2");
    cfg_set(c, "reconnect_max", c->reconnect_max, sizeof(c->reconnect_max), "60");
    cfg_set(c, "ssh_host", c->ssh_host, sizeof(c->ssh_host), "127.0.0.1");
    cfg_set(c, "ssh_port", c->ssh_port, sizeof(c->ssh_port), "22");
    cfg_set(c, "luci_host", c->luci_host, sizeof(c->luci_host), "127.0.0.1");
    cfg_set(c, "luci_port", c->luci_port, sizeof(c->luci_port), "80");
    cfg_set(c, "tachyon_port", c->tachyon_port, sizeof(c->tachyon_port), "1680");
    cfg_set(c, "restart_xray_cmd", c->restart_xray_cmd, sizeof(c->restart_xray_cmd),
            "/usr/sbin/owrt-remote xray-control-execute restart");
    cfg_set(c, "max_frame_payload", c->max_frame_payload, sizeof(c->max_frame_payload), "16384");
}

static int truthy(const char *v) {
    return v && (!strcmp(v, "1") || !strcmp(v, "yes") || !strcmp(v, "true") || !strcmp(v, "on") || !strcmp(v, "enabled"));
}

static int to_int(const char *v, int dflt) {
    if (!v || !*v) return dflt;
    char *end = NULL;
    long n = strtol(v, &end, 10);
    return (end && *end) ? dflt : (int)n;
}

/* ------------------------------------------------------------------ */
/* Crypto wrappers over libsodium */

static void sha256(uint8_t out[32], const uint8_t *in, size_t len) {
    crypto_hash_sha256(out, in, len);
}

static void hmac_sha256(uint8_t out[32], const uint8_t *key, size_t keylen, const uint8_t *in, size_t inlen) {
    crypto_auth_hmacsha256(out, in, inlen, key);
}

/* RFC 5869 HKDF-SHA256 (extract-and-expand). */
static void hkdf_derive(uint8_t *okm, size_t okm_len, const uint8_t *ikm, size_t ikm_len,
                        const uint8_t *salt, size_t salt_len, const uint8_t *info, size_t info_len) {
    uint8_t prk[32], t[32], buf[288];
    if (okm_len > 255 * 32) return;
    hmac_sha256(prk, salt, salt_len, ikm, ikm_len); /* extract */
    size_t off = 0, tlen = 0;
    uint8_t counter = 1;
    while (off < okm_len) {
        size_t blen = 0;
        if (tlen) { memcpy(buf, t, tlen); blen = tlen; }
        memcpy(buf + blen, info, info_len); blen += info_len;
        buf[blen++] = counter++;
        hmac_sha256(t, prk, sizeof(prk), buf, blen);
        size_t take = okm_len - off;
        if (take > 32) take = 32;
        memcpy(okm + off, t, take);
        off += take;
        tlen = 32;
    }
    sodium_memzero(prk, sizeof(prk));
    sodium_memzero(t, sizeof(t));
}

static void x25519_keypair(uint8_t pub[32], uint8_t priv[32]) {
    randombytes_buf(priv, 32);
    crypto_scalarmult_curve25519_base(pub, priv);
}

static void ed25519_keypair(uint8_t pub[32], uint8_t seed[32]) {
    uint8_t sk[64];
    randombytes_buf(seed, 32);
    crypto_sign_seed_keypair(pub, sk, seed);
    sodium_memzero(sk, sizeof(sk));
}

static void ed25519_pub(uint8_t pub[32], const uint8_t seed[32]) {
    uint8_t sk[64];
    crypto_sign_seed_keypair(pub, sk, seed);
    sodium_memzero(sk, sizeof(sk));
}

static void ed25519_sign(uint8_t sig[64], const uint8_t seed[32], const uint8_t *msg, size_t len) {
    /* libsodium crypto_sign_detached takes the 64-byte expanded secret key;
     * expand the 32-byte RFC 8032 seed first (same key material the Python
     * cryptography/pynacl SigningKey uses). */
    uint8_t pk[32], sk[64];
    crypto_sign_seed_keypair(pk, sk, seed);
    unsigned long long siglen = 0;
    crypto_sign_detached(sig, &siglen, msg, len, sk);
    sodium_memzero(pk, sizeof(pk));
    sodium_memzero(sk, sizeof(sk));
}

static int ed25519_verify(const uint8_t pub[32], const uint8_t *msg, size_t len, const uint8_t sig[64]) {
    return crypto_sign_verify_detached(sig, msg, len, pub) == 0;
}

/* ------------------------------------------------------------------ */
/* Session key derivation (matches veil/crypto.py derive_session_keys) */

typedef struct {
    uint8_t key_d2g[32], key_g2d[32], nonce_d2g[12], nonce_g2d[12];
} session_keys_t;

static void derive_session_keys(session_keys_t *sk, const uint8_t shared[32], const uint8_t transcript[32]) {
    uint8_t material[88];
    const uint8_t info[] = PROTOCOL_NAME ":session-keys";
    hkdf_derive(material, sizeof(material), shared, 32, transcript, 32, info, sizeof(info) - 1);
    memcpy(sk->key_d2g, material, 32);
    memcpy(sk->key_g2d, material + 32, 32);
    memcpy(sk->nonce_d2g, material + 64, 12);
    memcpy(sk->nonce_g2d, material + 76, 12);
    sodium_memzero(material, sizeof(material));
}

/* nonce = base XOR (0x00000000 || seq_be64) */
static void make_nonce(uint8_t out[12], const uint8_t base[12], uint64_t seq) {
    memcpy(out, base, 12);
    for (int i = 0; i < 8; i++) out[4 + i] ^= (uint8_t)((seq >> (8 * (7 - i))) & 0xff);
}

static void aead_encrypt(uint8_t *c, size_t *clen, const uint8_t key[32], const uint8_t nonce[12],
                         const uint8_t *m, size_t mlen, const uint8_t *aad, size_t aadlen) {
    unsigned long long outlen = 0;
    crypto_aead_chacha20poly1305_ietf_encrypt(c, &outlen, m, mlen, aad, aadlen, NULL, nonce, key);
    *clen = (size_t)outlen;
}

static int aead_decrypt(uint8_t *m, size_t *mlen, const uint8_t key[32], const uint8_t nonce[12],
                        const uint8_t *c, size_t clen, const uint8_t *aad, size_t aadlen) {
    unsigned long long outlen = 0;
    if (crypto_aead_chacha20poly1305_ietf_decrypt(m, &outlen, NULL, c, clen, aad, aadlen, nonce, key) != 0)
        return -1;
    *mlen = (size_t)outlen;
    return 0;
}

/* ------------------------------------------------------------------ */
/* Frame encode (matches veil/frames.py) */

static void encode_header(uint8_t out[16], uint8_t ftype, uint16_t stream_id, uint64_t seq, uint16_t length) {
    out[0] = MAGIC0;
    out[1] = MAGIC1;
    out[2] = VERSION;
    out[3] = ftype;
    put_u16_le(out + 4, stream_id);
    put_u64_le(out + 6, seq);
    put_u16_le(out + 14, length);
}

/* Blob: u16 BE length + bytes */
static size_t put_blob(uint8_t *out, const uint8_t *data, size_t len) {
    out[0] = (uint8_t)((len >> 8) & 0xff);
    out[1] = (uint8_t)(len & 0xff);
    memcpy(out + 2, data, len);
    return 2 + len;
}

/* ------------------------------------------------------------------ */
/* Frame buffer (inbound reassembly) */

typedef struct {
    uint8_t buf[MAX_FRAME];
    size_t len;
} fbuf_t;

static int fbuf_next(fbuf_t *fb, uint8_t *out, size_t *outlen) {
    if (fb->len < HEADER_LEN) return 0;
    uint16_t plen = get_u16_le(fb->buf + 14);
    size_t total = HEADER_LEN + plen;
    if (total > MAX_FRAME) return -1;
    if (fb->len < total) return 0;
    memcpy(out, fb->buf, total);
    *outlen = total;
    memmove(fb->buf, fb->buf + total, fb->len - total);
    fb->len -= total;
    return 1;
}

/* ------------------------------------------------------------------ */
/* Replay window (matches veil/session.py AntiReplay) */

typedef struct {
    uint64_t highest;
    uint64_t bitmap;
} replay_t;

static int replay_check(replay_t *r, uint64_t seq) {
    if (seq <= 0) return 0;
    if (seq > r->highest) {
        uint64_t shift = seq - r->highest;
        r->bitmap = (shift >= 64) ? 1 : ((r->bitmap << shift) | 1);
        r->highest = seq;
        return 1;
    }
    uint64_t diff = r->highest - seq;
    if (diff >= 64) return 0;
    uint64_t bit = (uint64_t)1 << diff;
    if (r->bitmap & bit) return 0;
    r->bitmap |= bit;
    return 1;
}

/* ------------------------------------------------------------------ */
/* Keys / state */

static void ensure_key_dir(void) { mkdir(KEY_DIR, 0700); }

static int load_or_gen_device_key(uint8_t seed[32]) {
    ensure_key_dir();
    char kpath[512], tkey[512], ppub[512], tpub[512];
    snprintf(kpath, sizeof(kpath), "%s/device.key", KEY_DIR);
    snprintf(ppub, sizeof(ppub), "%s/device.pub", KEY_DIR);
    snprintf(tkey, sizeof(tkey), "%s/device.key.tmp", KEY_DIR);
    snprintf(tpub, sizeof(tpub), "%s/device.pub.tmp", KEY_DIR);
    if (read_file(kpath, seed, 32) == 32) {
        uint8_t pub[32];
        ed25519_pub(pub, seed);
        if (read_file(ppub, NULL, 0) < 0) write_file_mode(ppub, pub, 32, 0644);
        sodium_memzero(pub, sizeof(pub));
        return 0;
    }
    uint8_t pub[32];
    ed25519_keypair(pub, seed);
    write_file_mode(tkey, seed, 32, 0600);
    rename(tkey, kpath);
    write_file_mode(tpub, pub, 32, 0644);
    rename(tpub, ppub);
    chmod(kpath, 0600);
    sodium_memzero(pub, sizeof(pub));
    return 0;
}

static int load_hub_pub(uint8_t hub_pub[32]) {
    char path[512];
    snprintf(path, sizeof(path), "%s/hub.pub", KEY_DIR);
    return read_file(path, hub_pub, 32) == 32 ? 0 : -1;
}

static void write_state(const char *state, const char *device_id, const char *extra) {
    mkdir(STATE_DIR, 0700);
    char json[1024], tmp[512];
    long long now = (long long)time(NULL);
    snprintf(json, sizeof(json), "{\"state\":\"%s\",\"device_id\":\"%s\",\"ts\":%lld%s}",
             state, device_id, now, extra ? extra : "");
    snprintf(tmp, sizeof(tmp), "%s.tmp", STATE_FILE);
    write_file_mode(tmp, json, strlen(json), 0644);
    rename(tmp, STATE_FILE);
}

static void write_pid(void) {
    mkdir(STATE_DIR, 0700);
    char buf[32];
    int n = snprintf(buf, sizeof(buf), "%d", (int)getpid());
    write_file_mode(PID_FILE, buf, (size_t)n, 0644);
}

/* ------------------------------------------------------------------ */
/* Device handshake (matches veil/handshake.py DeviceHandshake) */

typedef struct {
    uint8_t eph_priv[32], eph_pub[32];
    uint8_t nonce[HS_NONCE_LEN];
    uint64_t timestamp;
    uint8_t hello_frame[2048];
    size_t hello_len;
} handshake_t;

static int hs_init(handshake_t *hs, const uint8_t device_priv[32], const char *device_id) {
    x25519_keypair(hs->eph_pub, hs->eph_priv);
    randombytes_buf(hs->nonce, HS_NONCE_LEN);
    hs->timestamp = (uint64_t)time(NULL);

    size_t idlen = strlen(device_id);
    uint8_t body[1024];
    size_t boff = 0;
    boff += put_blob(body + boff, (const uint8_t *)device_id, idlen);
    memcpy(body + boff, hs->eph_pub, 32); boff += 32;
    memcpy(body + boff, hs->nonce, HS_NONCE_LEN); boff += HS_NONCE_LEN;
    put_u64_be(body + boff, hs->timestamp); boff += 8;

    uint8_t msg[1040];
    size_t moff = 0;
    memcpy(msg + moff, HELLO_CTX, sizeof(HELLO_CTX) - 1); moff += sizeof(HELLO_CTX) - 1;
    moff += put_blob(msg + moff, (const uint8_t *)device_id, idlen);
    memcpy(msg + moff, hs->eph_pub, 32); moff += 32;
    memcpy(msg + moff, hs->nonce, HS_NONCE_LEN); moff += HS_NONCE_LEN;
    put_u64_be(msg + moff, hs->timestamp); moff += 8;

    uint8_t sig[ED25519_SIG_LEN];
    ed25519_sign(sig, device_priv, msg, moff);
    memcpy(body + boff, sig, ED25519_SIG_LEN); boff += ED25519_SIG_LEN;

    uint8_t hdr[16];
    encode_header(hdr, F_HELLO, CONTROL_STREAM, 0, (uint16_t)boff);
    memcpy(hs->hello_frame, hdr, 16);
    memset(hs->hello_frame + 16, 0, AEAD_NONCE_LEN);
    memcpy(hs->hello_frame + HEADER_LEN, body, boff);
    hs->hello_len = HEADER_LEN + boff;
    sodium_memzero(msg, sizeof(msg));
    sodium_memzero(sig, sizeof(sig));
    return 0;
}

static int hs_finish(const handshake_t *hs, const uint8_t *ack_frame, size_t ack_len,
                     const uint8_t hub_pub[32], uint8_t session_id[16], session_keys_t *sk) {
    if (ack_len < HEADER_LEN) return -1;
    if (ack_frame[0] != MAGIC0 || ack_frame[1] != MAGIC1 || ack_frame[3] != F_HELLO_ACK) return -1;
    uint16_t plen = get_u16_le(ack_frame + 14);
    if (ack_len != HEADER_LEN + plen) return -1;
    const uint8_t *body = ack_frame + HEADER_LEN;
    if (plen < SESSION_ID_LEN + 32 + HS_NONCE_LEN + 8 + ED25519_SIG_LEN) return -1;
    const uint8_t *gw_session_id = body;
    const uint8_t *gw_epub = body + SESSION_ID_LEN;
    const uint8_t *gw_nonce = body + SESSION_ID_LEN + 32;
    uint64_t gw_ts = get_u64_be(body + SESSION_ID_LEN + 32 + HS_NONCE_LEN);
    const uint8_t *gw_sig = body + SESSION_ID_LEN + 32 + HS_NONCE_LEN + 8;

    uint8_t msg[200];
    size_t moff = 0;
    memcpy(msg + moff, ACK_CTX, sizeof(ACK_CTX) - 1); moff += sizeof(ACK_CTX) - 1;
    memcpy(msg + moff, hs->eph_pub, 32); moff += 32;
    memcpy(msg + moff, gw_epub, 32); moff += 32;
    memcpy(msg + moff, gw_session_id, SESSION_ID_LEN); moff += SESSION_ID_LEN;
    memcpy(msg + moff, gw_nonce, HS_NONCE_LEN); moff += HS_NONCE_LEN;
    put_u64_be(msg + moff, gw_ts); moff += 8;
    if (!ed25519_verify(hub_pub, msg, moff, gw_sig)) return -1;

    uint8_t shared[32];
    if (crypto_scalarmult_curve25519(shared, hs->eph_priv, gw_epub) != 0) return -1;
    uint8_t transcript[32];
    uint8_t joined[4096];
    if (hs->hello_len + ack_len > sizeof(joined)) return -1;
    memcpy(joined, hs->hello_frame, hs->hello_len);
    memcpy(joined + hs->hello_len, ack_frame, ack_len);
    sha256(transcript, joined, hs->hello_len + ack_len);
    derive_session_keys(sk, shared, transcript);
    memcpy(session_id, gw_session_id, SESSION_ID_LEN);
    sodium_memzero(shared, sizeof(shared));
    sodium_memzero(msg, sizeof(msg));
    sodium_memzero(joined, sizeof(joined));
    return 0;
}

/* ------------------------------------------------------------------ */
/* Session seal/open (device role: send=d2g, recv=g2d) */

typedef struct {
    session_keys_t keys;
    uint64_t send_seq;
    replay_t recv;
} session_t;

static size_t session_seal(session_t *s, uint8_t *frame, uint8_t ftype, uint16_t stream_id,
                           const uint8_t *payload, size_t plen) {
    uint64_t seq = ++s->send_seq;
    uint8_t nonce[12];
    make_nonce(nonce, s->keys.nonce_d2g, seq);
    uint8_t hdr[16];
    encode_header(hdr, ftype, stream_id, seq, (uint16_t)(plen + TAG_LEN));
    memcpy(frame, hdr, 16);
    memcpy(frame + 16, nonce, AEAD_NONCE_LEN);
    size_t clen = 0;
    aead_encrypt(frame + HEADER_LEN, &clen, s->keys.key_d2g, nonce, payload, plen, hdr, 16);
    return HEADER_LEN + clen;
}

static int session_open(session_t *s, uint8_t *plain, size_t *plainlen, const uint8_t *frame, size_t flen) {
    if (flen < HEADER_LEN) return -1;
    uint8_t ftype = frame[3];
    if (ftype == F_HELLO || ftype == F_HELLO_ACK) return -1;
    uint64_t seq = get_u64_le(frame + 6);
    uint16_t plen = get_u16_le(frame + 14);
    if (flen != HEADER_LEN + plen) return -1;
    if (!replay_check(&s->recv, seq)) return -1;
    uint8_t nonce[12];
    make_nonce(nonce, s->keys.nonce_g2d, seq);
    size_t mlen = 0;
    if (aead_decrypt(plain, &mlen, s->keys.key_g2d, nonce, frame + HEADER_LEN, plen, frame, 16) != 0) return -1;
    *plainlen = mlen;
    return (int)ftype;
}

/* ------------------------------------------------------------------ */
/* Command codec (matches veil/session.py encode_command_result) */

static size_t encode_command_result(uint8_t *out, const uint8_t cmd_id[16], uint8_t status,
                                    const uint8_t *result, size_t rlen) {
    memcpy(out, cmd_id, 16);
    out[16] = status;
    return 17 + put_blob(out + 17, result, rlen);
}

/* ------------------------------------------------------------------ */
/* Streams (device side) */

typedef struct {
    int fd;
    uint16_t stream_id;
    uint8_t *out;
    size_t out_len, out_cap;
} stream_t;

static stream_t g_streams[MAX_STREAMS];

static stream_t *find_stream(uint16_t sid) {
    for (int i = 0; i < MAX_STREAMS; i++)
        if (g_streams[i].fd >= 0 && g_streams[i].stream_id == sid) return &g_streams[i];
    return NULL;
}

static stream_t *alloc_stream(uint16_t sid, int fd) {
    for (int i = 0; i < MAX_STREAMS; i++) {
        if (g_streams[i].fd < 0) {
            memset(&g_streams[i], 0, sizeof(stream_t));
            g_streams[i].fd = fd;
            g_streams[i].stream_id = sid;
            return &g_streams[i];
        }
    }
    return NULL;
}

static void free_stream(stream_t *st) {
    if (st->fd >= 0) close(st->fd);
    free(st->out);
    st->fd = -1;
    st->out = NULL;
    st->out_len = st->out_cap = 0;
}

/* ------------------------------------------------------------------ */
/* Daemon state */

typedef struct {
    cfg_t cfg;
    uint8_t device_priv[32];
    uint8_t hub_pub[32];
    char device_id[256];
    int gw_fd;
    fbuf_t gw_in;
    uint8_t *gw_out;
    size_t gw_out_len, gw_out_cap;
    session_t session;
    uint8_t session_id[SESSION_ID_LEN];
    int established;
    uint64_t last_activity_ms;
    uint64_t ping_sent_at_ms;
    uint32_t ping_seq;
    uint64_t started_ms;
} daemon_t;

static void gw_queue(daemon_t *d, const uint8_t *data, size_t len) {
    if (d->gw_out_len + len > d->gw_out_cap) {
        size_t nc = d->gw_out_cap ? d->gw_out_cap * 2 : 4096;
        while (nc < d->gw_out_len + len) nc *= 2;
        d->gw_out = realloc(d->gw_out, nc);
        d->gw_out_cap = nc;
    }
    memcpy(d->gw_out + d->gw_out_len, data, len);
    d->gw_out_len += len;
    d->last_activity_ms = monotonic_ms();
}

static void send_control(daemon_t *d, uint8_t ftype, const uint8_t *payload, size_t plen) {
    uint8_t frame[MAX_FRAME];
    size_t n = session_seal(&d->session, frame, ftype, CONTROL_STREAM, payload, plen);
    gw_queue(d, frame, n);
}

static void send_pong(daemon_t *d, uint32_t ping_id) {
    uint8_t p[4];
    for (int i = 0; i < 4; i++) p[i] = (uint8_t)((ping_id >> (8 * (3 - i))) & 0xff);
    send_control(d, F_PONG, p, 4);
}

static void send_data(daemon_t *d, uint16_t sid, const uint8_t *payload, size_t plen) {
    uint8_t frame[MAX_FRAME];
    size_t n = session_seal(&d->session, frame, F_DATA, sid, payload, plen);
    gw_queue(d, frame, n);
}

static void send_close(daemon_t *d, uint16_t sid) {
    uint8_t frame[MAX_FRAME];
    size_t n = session_seal(&d->session, frame, F_CLOSE, sid, NULL, 0);
    gw_queue(d, frame, n);
}

static void send_open_ack(daemon_t *d, uint16_t sid) {
    uint8_t frame[MAX_FRAME];
    size_t n = session_seal(&d->session, frame, F_OPEN_ACK, sid, NULL, 0);
    gw_queue(d, frame, n);
}

static void send_command_result(daemon_t *d, const uint8_t cmd_id[16], uint8_t status,
                                const uint8_t *result, size_t rlen) {
    uint8_t body[1500];
    size_t n = encode_command_result(body, cmd_id, status, result, rlen);
    send_control(d, F_COMMAND_RESULT, body, n);
}

static int stream_target(char *host, size_t hostlen, char *port, size_t portlen, const cfg_t *c, uint16_t sid) {
    if (sid >= SSCLASH_STREAM_MIN && sid <= SSCLASH_STREAM_MAX) {
        snprintf(host, hostlen, "127.0.0.1");
        snprintf(port, portlen, "9091");
        return 0;
    }
    if (sid == TACHYON_STREAM) {
        snprintf(host, hostlen, "127.0.0.1");
        snprintf(port, portlen, "%s", c->tachyon_port);
        return 0;
    }
    if (sid >= SSH_STREAM_MIN && sid <= SSH_STREAM_MAX) {
        snprintf(host, hostlen, "%s", c->ssh_host);
        snprintf(port, portlen, "%s", c->ssh_port);
        return 0;
    }
    if (sid >= LUCI_STREAM_MIN && sid <= LUCI_STREAM_MAX) {
        snprintf(host, hostlen, "%s", c->luci_host);
        snprintf(port, portlen, "%s", c->luci_port);
        return 0;
    }
    return -1;
}

static int tcp_connect(const char *host, const char *port, int timeout_s) {
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(host, port, &hints, &res) != 0) return -1;
    int fd = -1;
    for (struct addrinfo *ai = res; ai; ai = ai->ai_next) {
        fd = socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (fd < 0) continue;
        int fl = fcntl(fd, F_GETFL, 0);
        fcntl(fd, F_SETFL, fl | O_NONBLOCK);
        if (connect(fd, ai->ai_addr, ai->ai_addrlen) == 0) break;
        if (errno == EINPROGRESS) {
            fd_set wfds;
            struct timeval tv = {timeout_s, 0};
            FD_ZERO(&wfds);
            FD_SET(fd, &wfds);
            if (select(fd + 1, NULL, &wfds, NULL, &tv) > 0) {
                int err = 0;
                socklen_t elen = sizeof(err);
                getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &elen);
                if (err == 0) break;
            }
        }
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    return fd;
}

static void run_command(daemon_t *d, const char *command, uint8_t *result, size_t *rlen, int *status) {
    if (!strcmp(command, "ping")) {
        *status = 0;
        memcpy(result, "pong", 4);
        *rlen = 4;
        return;
    }
    if (!strcmp(command, "status")) {
        char sidhex[33];
        for (int i = 0; i < 16; i++) sprintf(sidhex + 2 * i, "%02x", d->session_id[i]);
        int n = snprintf((char *)result, 1400, "{\"command\":\"status\",\"connected\":true,\"session_id\":\"%s\"}", sidhex);
        *status = 0;
        *rlen = (size_t)n;
        return;
    }
    if (!strcmp(command, "restart-xray")) {
        FILE *p = popen(d->cfg.restart_xray_cmd, "r");
        if (!p) { *status = 1; memcpy(result, "restart-xray error", 18); *rlen = 18; return; }
        size_t n = fread(result, 1, 1200, p);
        int rc = pclose(p);
        if (rc == 0) {
            *status = 0;
            if (n == 0) { memcpy(result, "Xray restarted", 14); *rlen = 14; }
            else *rlen = n;
        } else {
            *status = 1;
            if (n == 0) {
                int m = snprintf((char *)result, 64, "restart-xray failed rc=%d", rc);
                *rlen = (size_t)m;
            } else *rlen = n;
        }
        return;
    }
    *status = 1;
    int n = snprintf((char *)result, 1400, "unknown command: %s", command);
    *rlen = (size_t)n;
}

static void handle_command(daemon_t *d, const uint8_t *body, size_t blen) {
    if (blen < 18) return;
    const uint8_t *cmd_id = body;
    uint16_t clen = (uint16_t)((body[16] << 8) | body[17]);
    if (blen < 18 + (size_t)clen + 2) return;
    const uint8_t *cmd = body + 18;
    char command[64];
    size_t ccopy = clen;
    if (ccopy >= sizeof(command)) ccopy = sizeof(command) - 1;
    memcpy(command, cmd, ccopy);
    command[ccopy] = '\0';

    if (strcmp(command, "restart-xray") && strcmp(command, "status") && strcmp(command, "ping")) {
        char msg[128];
        int mn = snprintf(msg, sizeof(msg), "command not allowed: %s", command);
        send_command_result(d, cmd_id, 1, (const uint8_t *)msg, (size_t)mn);
        return;
    }
    uint8_t result[1400];
    size_t rlen = 0;
    int st = 0;
    run_command(d, command, result, &rlen, &st);
    send_command_result(d, cmd_id, (uint8_t)st, result, rlen);
}

static void open_stream(daemon_t *d, uint16_t sid) {
    if (find_stream(sid)) { send_open_ack(d, sid); return; }
    char host[256], port[8];
    if (stream_target(host, sizeof(host), port, sizeof(port), &d->cfg, sid) != 0) return;
    int fd = tcp_connect(host, port, 5);
    if (fd < 0) { send_close(d, sid); return; }
    if (!alloc_stream(sid, fd)) { close(fd); send_close(d, sid); return; }
    send_open_ack(d, sid);
}

static void close_stream(daemon_t *d, uint16_t sid, int send_close_flag) {
    stream_t *st = find_stream(sid);
    if (!st) return;
    free_stream(st);
    if (send_close_flag) send_close(d, sid);
}

static void read_stream(daemon_t *d, stream_t *st) {
    uint8_t buf[16384];
    int maxp = to_int(d->cfg.max_frame_payload, 16384);
    if (maxp <= 0 || maxp > (int)sizeof(buf)) maxp = (int)sizeof(buf);
    ssize_t n = recv(st->fd, buf, (size_t)maxp, 0);
    if (n > 0) {
        send_data(d, st->stream_id, buf, (size_t)n);
    } else {
        close_stream(d, st->stream_id, 1);
    }
}

static void write_stream(daemon_t *d, stream_t *st) {
    if (st->out_len == 0) return;
    ssize_t n = send(st->fd, st->out, st->out_len, 0);
    if (n < 0) { close_stream(d, st->stream_id, 1); return; }
    memmove(st->out, st->out + n, st->out_len - (size_t)n);
    st->out_len -= (size_t)n;
}

static void stream_queue(stream_t *st, const uint8_t *data, size_t len) {
    if (st->out_len + len > st->out_cap) {
        size_t nc = st->out_cap ? st->out_cap * 2 : 4096;
        while (nc < st->out_len + len) nc *= 2;
        st->out = realloc(st->out, nc);
        st->out_cap = nc;
    }
    memcpy(st->out + st->out_len, data, len);
    st->out_len += len;
}

/* ------------------------------------------------------------------ */
/* Dispatch a decrypted frame */

static void dispatch(daemon_t *d, uint8_t ftype, uint16_t sid, uint8_t *payload, size_t plen) {
    d->last_activity_ms = monotonic_ms();
    switch (ftype) {
    case F_DATA: {
        stream_t *st = find_stream(sid);
        if (st) stream_queue(st, payload, plen);
        break;
    }
    case F_PING: {
        uint32_t pid = 0;
        if (plen >= 4)
            for (int i = 0; i < 4; i++) pid = (pid << 8) | payload[i];
        send_pong(d, pid);
        break;
    }
    case F_PONG:
        d->ping_sent_at_ms = 0;
        break;
    case F_OPEN:
        open_stream(d, sid);
        break;
    case F_CLOSE:
        close_stream(d, sid, 0);
        break;
    case F_COMMAND:
        handle_command(d, payload, plen);
        break;
    case F_COMMAND_RESULT:
        break;
    default:
        break;
    }
}

/* ------------------------------------------------------------------ */
/* Gateway write */

static int write_gateway(daemon_t *d) {
    if (d->gw_out_len == 0) return 0;
    ssize_t n = send(d->gw_fd, d->gw_out, d->gw_out_len, 0);
    if (n < 0) return -1;
    memmove(d->gw_out, d->gw_out + n, d->gw_out_len - (size_t)n);
    d->gw_out_len -= (size_t)n;
    return 0;
}

/* ------------------------------------------------------------------ */
/* Connect + run loop */

static int daemon_connect(daemon_t *d, handshake_t *hs) {
    int port = to_int(d->cfg.hub_port, 8446);
    char portstr[8];
    snprintf(portstr, sizeof(portstr), "%d", port);
    d->gw_fd = tcp_connect(d->cfg.hub_host, portstr, to_int(d->cfg.connect_timeout, 15));
    if (d->gw_fd < 0) return -1;
    hs_init(hs, d->device_priv, d->device_id);
    gw_queue(d, hs->hello_frame, hs->hello_len);
    return 0;
}

static void write_online_state(daemon_t *d) {
    char sidhex[33];
    for (int i = 0; i < 16; i++) sprintf(sidhex + 2 * i, "%02x", d->session_id[i]);
    char st[600];
    snprintf(st, sizeof(st),
             "{\"state\":\"online\",\"device_id\":\"%s\",\"session_id\":\"%s\",\"hub\":\"%s:%s\",\"uptime\":%lld}",
             d->device_id, sidhex, d->cfg.hub_host, d->cfg.hub_port,
             (long long)((monotonic_ms() - d->started_ms) / 1000));
    char tmp[512];
    snprintf(tmp, sizeof(tmp), "%s.tmp", STATE_FILE);
    write_file_mode(tmp, st, strlen(st), 0644);
    rename(tmp, STATE_FILE);
}

static int daemon_run_loop(daemon_t *d, handshake_t *hs) {
    d->started_ms = monotonic_ms();
    d->last_activity_ms = d->started_ms;
    /* Сбрасываем ping-состояние перед каждой новой сессией: иначе после
     * таймаута ping (ping_sent_at_ms != 0) следующая сессия немедленно
     * завершалась с "ping timeout" и роутер зацикливался в reconnect. */
    d->ping_sent_at_ms = 0;
    d->ping_seq = 0;
    int ping_interval = to_int(d->cfg.ping_interval, 30);
    int ping_timeout = to_int(d->cfg.ping_timeout, 10);

    while (!g_shutdown) {
        uint64_t now = monotonic_ms();

        if (d->established) {
            if (d->ping_sent_at_ms && now - d->ping_sent_at_ms >= (uint64_t)ping_timeout * 1000) return -1;
            if (!d->ping_sent_at_ms && now - d->last_activity_ms >= (uint64_t)ping_interval * 1000) {
                d->ping_seq++;
                uint8_t p[4];
                for (int i = 0; i < 4; i++) p[i] = (uint8_t)((d->ping_seq >> (8 * (3 - i))) & 0xff);
                send_control(d, F_PING, p, 4);
                d->ping_sent_at_ms = now;
            }
        }

        fd_set rfds, wfds;
        FD_ZERO(&rfds);
        FD_ZERO(&wfds);
        FD_SET(d->gw_fd, &rfds);
        if (d->gw_out_len) FD_SET(d->gw_fd, &wfds);
        int maxfd = d->gw_fd;
        for (int i = 0; i < MAX_STREAMS; i++) {
            if (g_streams[i].fd < 0) continue;
            FD_SET(g_streams[i].fd, &rfds);
            if (g_streams[i].out_len) FD_SET(g_streams[i].fd, &wfds);
            if (g_streams[i].fd > maxfd) maxfd = g_streams[i].fd;
        }
        struct timeval tv = {0, 500000};
        int rc = select(maxfd + 1, &rfds, &wfds, NULL, &tv);
        if (rc < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (FD_ISSET(d->gw_fd, &rfds)) {
            uint8_t buf[65536];
            ssize_t n = recv(d->gw_fd, buf, sizeof(buf), 0);
            if (n <= 0) return -1;
            if (d->gw_in.len + (size_t)n > MAX_FRAME) return -1;
            memcpy(d->gw_in.buf + d->gw_in.len, buf, (size_t)n);
            d->gw_in.len += (size_t)n;
            for (;;) {
                uint8_t frame[MAX_FRAME];
                size_t flen = 0;
                int r2 = fbuf_next(&d->gw_in, frame, &flen);
                if (r2 == 0) break;
                if (r2 < 0) return -1;
                if (!d->established) {
                    if (frame[3] != F_HELLO_ACK) return -1;
                    if (hs_finish(hs, frame, flen, d->hub_pub, d->session_id, &d->session.keys) != 0) return -1;
                    d->session.send_seq = 0;
                    d->session.recv.highest = 0;
                    d->session.recv.bitmap = 0;
                    d->established = 1;
                    d->last_activity_ms = monotonic_ms();
                    write_online_state(d);
                    continue;
                }
                uint8_t plain[MAX_PAYLOAD];
                size_t plen = 0;
                int ftype = session_open(&d->session, plain, &plen, frame, flen);
                if (ftype < 0) return -1;
                dispatch(d, (uint8_t)ftype, get_u16_le(frame + 4), plain, plen);
            }
        }
        if (FD_ISSET(d->gw_fd, &wfds)) {
            if (write_gateway(d) != 0) return -1;
        }
        for (int i = 0; i < MAX_STREAMS; i++) {
            if (g_streams[i].fd < 0) continue;
            if (FD_ISSET(g_streams[i].fd, &rfds)) read_stream(d, &g_streams[i]);
            if (g_streams[i].fd >= 0 && FD_ISSET(g_streams[i].fd, &wfds)) write_stream(d, &g_streams[i]);
        }
    }
    return 0;
}

static void daemon_close(daemon_t *d) {
    if (d->gw_fd >= 0) { close(d->gw_fd); d->gw_fd = -1; }
    free(d->gw_out);
    d->gw_out = NULL;
    d->gw_out_len = d->gw_out_cap = 0;
    d->gw_in.len = 0;
    for (int i = 0; i < MAX_STREAMS; i++) free_stream(&g_streams[i]);
    d->established = 0;
}

/* ------------------------------------------------------------------ */
/* Subcommands */

static int cmd_gen_keys(void) {
    uint8_t seed[32];
    load_or_gen_device_key(seed);
    char path[512];
    snprintf(path, sizeof(path), "%s/device.key", KEY_DIR);
    printf("device.key ready at %s\n", path);
    sodium_memzero(seed, sizeof(seed));
    return 0;
}

static int cmd_device_pub(void) {
    uint8_t seed[32], pub[32];
    char path[512];
    snprintf(path, sizeof(path), "%s/device.key", KEY_DIR);
    if (read_file(path, seed, 32) != 32) {
        fprintf(stderr, "device.key missing; run gen-keys first\n");
        return 1;
    }
    ed25519_pub(pub, seed);
    for (int i = 0; i < 32; i++) printf("%02x", pub[i]);
    printf("\n");
    sodium_memzero(seed, sizeof(seed));
    return 0;
}

static int cmd_status(const cfg_t *c) {
    int running = 0;
    uint8_t pidbuf[32];
    int n = read_file(PID_FILE, pidbuf, sizeof(pidbuf) - 1);
    if (n > 0) {
        pidbuf[n] = 0;
        int pid = atoi((char *)pidbuf);
        if (pid > 0 && kill(pid, 0) == 0) running = 1;
    }
    char hub[520];
    snprintf(hub, sizeof(hub), "%s:%s", c->hub_host, c->hub_port);
    char raw[1024];
    int rn = read_file(STATE_FILE, (uint8_t *)raw, sizeof(raw) - 1);
    if (rn < 0) { strcpy(raw, "{\"state\":\"unknown\"}"); }
    else raw[rn] = 0;
    char key_path[512], hub_path[512];
    snprintf(key_path, sizeof(key_path), "%s/device.key", KEY_DIR);
    snprintf(hub_path, sizeof(hub_path), "%s/hub.pub", KEY_DIR);
    int has_key = access(key_path, F_OK) == 0;
    uint8_t hub_key[32];
    int has_hub = read_file(hub_path, hub_key, 32) == 32;
    printf("{\"running\":%s,\"enabled\":%s,\"device_id\":\"%s\",\"hub\":\"%s\","
           "\"keys\":{\"device_key\":%s,\"hub_pub\":%s},\"state\":%s}\n",
           running ? "true" : "false", truthy(c->enabled) ? "true" : "false",
           c->device_id, hub, has_key ? "true" : "false", has_hub ? "true" : "false", raw);
    return 0;
}

static int cmd_run(void) {
    struct sigaction term;
    memset(&term, 0, sizeof(term));
    term.sa_handler = g_sigterm;
    sigemptyset(&term.sa_mask);
    sigaction(SIGTERM, &term, NULL);
    sigaction(SIGINT, &term, NULL);
    signal(SIGPIPE, SIG_IGN);

    daemon_t d;
    memset(&d, 0, sizeof(d));
    d.gw_fd = -1;
    for (int i = 0; i < MAX_STREAMS; i++) g_streams[i].fd = -1;

    load_config(&d.cfg);
    derive_device_id(&d.cfg, d.device_id);
    load_or_gen_device_key(d.device_priv);
    if (load_hub_pub(d.hub_pub) != 0) die("hub.pub missing; install the trusted gateway key");
    write_pid();

    if (!truthy(d.cfg.enabled)) {
        write_state("disabled", d.device_id, NULL);
        return 0;
    }

    int backoff = to_int(d.cfg.reconnect_min, 2);
    int backoff_max = to_int(d.cfg.reconnect_max, 60);

    for (;;) {
        load_config(&d.cfg);
        derive_device_id(&d.cfg, d.device_id);
        if (!truthy(d.cfg.enabled)) {
            write_state("disabled", d.device_id, NULL);
            sleep(5);
            continue;
        }
        write_state("connecting", d.device_id, NULL);
        handshake_t hs;
        memset(&hs, 0, sizeof(hs));
        if (daemon_connect(&d, &hs) == 0) {
            daemon_run_loop(&d, &hs);
        }
        /* Успешное подключение (сессия успела установиться) сбрасывает backoff
         * до минимума ДО записи статуса и sleep: иначе после успешной сессии
         * клиент один раз ждал бы старый reconnect_max (до 60 с). */
        int was_online = d.established;
        daemon_close(&d);
        if (was_online) {
            backoff = to_int(d.cfg.reconnect_min, 2);
        } else {
            backoff = backoff * 2 > backoff_max ? backoff_max : backoff * 2;
        }
        char extra[128];
        snprintf(extra, sizeof(extra), ",\"backoff\":%d", backoff);
        write_state("connecting", d.device_id, extra);
        if (g_shutdown) break;
        sleep((unsigned)backoff);
    }
    write_state("offline", d.device_id, NULL);
    return 0;
}

/* ------------------------------------------------------------------ */
/* device_id derivation (matches Python derive_device_id) */

static void derive_device_id(const cfg_t *c, char *out) {
    if (c->device_id[0]) { snprintf(out, 256, "%s", c->device_id); return; }
    uint8_t buf[256];
    int n = read_file("/etc/machine-info", buf, sizeof(buf) - 1);
    if (n > 0) {
        buf[n] = 0;
        char *nl = strchr((char *)buf, '\n');
        if (nl) *nl = 0;
        if (buf[0]) { snprintf(out, 256, "%s", (char *)buf); return; }
    }
    n = read_file("/proc/sys/kernel/hostname", buf, sizeof(buf) - 1);
    if (n > 0) {
        buf[n] = 0;
        char *nl = strchr((char *)buf, '\n');
        if (nl) *nl = 0;
        if (buf[0]) { snprintf(out, 256, "%s", (char *)buf); return; }
    }
    snprintf(out, 256, "owrt-device");
}

static void g_sigterm(int sig) {
    (void)sig;
    g_shutdown = 1;
}

/* ------------------------------------------------------------------ */
/* main */

int main(int argc, char **argv) {
    if (sodium_init() < 0) die("libsodium init failed");
    if (argc < 2) {
        fprintf(stderr, "usage: owrt-veil {gen-keys|device-pub|status|run}\n");
        return 2;
    }
    if (!strcmp(argv[1], "gen-keys")) return cmd_gen_keys();
    if (!strcmp(argv[1], "device-pub")) return cmd_device_pub();
    if (!strcmp(argv[1], "status")) {
        cfg_t c;
        load_config(&c);
        derive_device_id(&c, c.device_id);
        return cmd_status(&c);
    }
    if (!strcmp(argv[1], "run")) return cmd_run();
    fprintf(stderr, "unknown command: %s\n", argv[1]);
    return 2;
}
