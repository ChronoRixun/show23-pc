#include "show23_preview.h"

#include <openssl/evp.h>
#include <string.h>

bool show23_preview_patch(unsigned char *bytes, size_t size)
{
    static const size_t query_offset = 0x360a25;
    static const unsigned char base_sha256[32] = {
        0x4c, 0x1d, 0x3b, 0xb2, 0xcd, 0xcd, 0x87, 0x0a, 0xd3, 0xcf, 0xe2, 0x25, 0x9d, 0xf6, 0x06, 0x36,
        0x04, 0x0f, 0xa2, 0xf1, 0x6d, 0xa5, 0x33, 0xbb, 0xac, 0xa6, 0xbe, 0x79, 0xd6, 0x29, 0xa7, 0x54,
    };
    static const char original_query[] =
        "[ONLINE.DATA_P.rewards.reward[ONLINE.IDXStash.VALUE].item.item_exclusives]";
    /* The calls at 0x3578c0 and 0x3579d8 share this string. Their argument offsets
     * stay valid because the replacement includes the original span's padding. */
    static const char replacement[] = "[ONLINE.DATA_P_CURRENT_REWARD.item_exclusives]";
    _Static_assert(sizeof(replacement) <= sizeof(original_query), "preview query must fit");

    unsigned char digest[EVP_MAX_MD_SIZE];
    unsigned int digest_size;
    if (!bytes || size != SHOW23_FRONTEND_SIZE ||
        memcmp(bytes + query_offset, original_query, sizeof(original_query)) != 0 ||
        EVP_Digest(bytes, size, digest, &digest_size, EVP_sha256(), NULL) != 1 ||
        digest_size != sizeof(base_sha256) || memcmp(digest, base_sha256, digest_size) != 0) {
        return false;
    }
    memcpy(bytes + query_offset, replacement, sizeof(replacement));
    memset(bytes + query_offset + sizeof(replacement), 0,
           sizeof(original_query) - sizeof(replacement));
    return true;
}

static unsigned read_word(const unsigned char *p)
{
    return (unsigned)p[0] | (unsigned)p[1] << 8 | (unsigned)p[2] << 16 | (unsigned)p[3] << 24;
}

bool show23_storylines_patch(unsigned char *bytes, size_t size)
{
    /* The script of the Storylines_Video screen. Its statements are pairs of words: 0x37 calls a
     * block, 0x...2f opens a screen, 0x30 leaves this one. A block is {statements, count, size}. */
    enum { video_screen = 0x315ea0, leave = 0x30 };
    static const struct { unsigned offset, before, after; } words[] = {
        /* The block that starts an episode's game: only leave. It is reached after a video that
         * ended, after a skipped one, and at once for an episode without a video. */
        {0x1140, 5, 1},
        {0x1148, 0x22, leave},
        {0x114c, 0x20, 0},
        /* The outro, skipped and ended: leave instead of opening Storylines_PostGame. */
        {0x1118, 0x0101022f, leave},
        {0x1840, 0x0101022f, leave},
    };
    static const unsigned postgame[] = {0x1120, 0x1848};
    const size_t count = sizeof(words) / sizeof(words[0]);
    if (!bytes || size != SHOW23_FRONTEND_SIZE || memcmp(bytes + video_screen, "VOIDASS0", 8) != 0) return false;
    for (size_t i = 0; i < count; ++i)
        if (read_word(bytes + video_screen + words[i].offset) != words[i].before) return false;
    for (size_t i = 0; i < sizeof(postgame) / sizeof(postgame[0]); ++i)
        if (read_word(bytes + video_screen + postgame[i]) != 0xda4d7322) return false;
    for (size_t i = 0; i < count; ++i)
        for (unsigned k = 0; k < 4; ++k)
            bytes[video_screen + words[i].offset + k] = (unsigned char)(words[i].after >> (8 * k));
    return true;
}

/* Reads the string at *at (on its opening quote) and moves behind it. Escapes that the launcher
 * never writes are refused. out may be NULL to skip the string. */
static bool json_text(const char *json, size_t length, size_t *at, char *out, size_t size)
{
    size_t i = *at + 1, used = 0;
    for (; i < length && json[i] != '"'; ++i) {
        char c = json[i];
        if ((unsigned char)c < 32) return false;
        if (c == '\\') {
            if (++i >= length) return false;
            c = json[i];
            if (out && c != '"' && c != '\\' && c != '/') return false;
        }
        if (out) {
            if (used + 1 >= size) return false;
            out[used++] = c;
        }
    }
    if (i >= length) return false;
    if (out) out[used] = 0;
    *at = i + 1;
    return true;
}

static size_t json_space(const char *json, size_t length, size_t at)
{
    while (at < length && strchr(" \t\r\n", json[at]) && json[at]) ++at;
    return at;
}

bool show23_update_path(const char *json, size_t length, char *out, size_t size)
{
    unsigned depth = 0;
    bool in_update = false;
    if (!json || !out || !size) return false;
    for (size_t i = 0; i < length;) {
        const char c = json[i];
        if (c == '{' || c == '[') {
            ++depth;
            ++i;
        } else if (c == '}' || c == ']') {
            if (!depth) return false;
            if (--depth == 1) in_update = false;
            ++i;
        } else if (c == '"') {
            char key[16] = "";
            size_t end = i;
            if (!json_text(json, length, &end, NULL, 0)) return false;
            const size_t key_length = end - i - 2;
            if (key_length < sizeof(key)) {
                memcpy(key, json + i + 1, key_length);
                key[key_length] = 0;
            }
            i = json_space(json, length, end);
            if (i >= length || json[i] != ':') continue;    /* a value, not a key */
            i = json_space(json, length, i + 1);
            if (i >= length) return false;
            if (depth == 1 && !strcmp(key, "update") && json[i] == '{') in_update = true;
            if (depth == 2 && in_update && !strcmp(key, "path"))
                return json[i] == '"' && json_text(json, length, &i, out, size) && *out;
            if (json[i] == '"' && !json_text(json, length, &i, NULL, 0)) return false;
        } else {
            ++i;
        }
    }
    return false;
}
