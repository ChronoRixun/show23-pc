#include "save_requests.h"

#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct { uint32_t offset; uint8_t size, before[7], after[7]; } Place;
typedef struct { const char *serial, *version; Place places[16]; } Game;

/* The constructor's `mov dword [reg+8],1`, and `lock inc dword [rax+8]` right after a caller has
 * stored its new request: the count becomes 2, the late one a nop. Every caller must be listed. A
 * missed one keeps its request in memory for good (about 1.5 KB each); it does not crash. */
#define START_1 {0xc7, 0x47, 0x08, 0x01, 0x00, 0x00, 0x00}
#define START_2 {0xc7, 0x47, 0x08, 0x02, 0x00, 0x00, 0x00}
#define COUNT {0xf0, 0xff, 0x40, 0x08}
#define NOP4 {0x0f, 0x1f, 0x40, 0x00}
static const Game games[] = {
    /* MLB The Show 23, 01.00 */
    {"CUSA35521", "01.00", {
        {0xff83a5, 7, START_1, START_2},
        {0xfad59a, 4, COUNT, NOP4},
        {0xfae13a, 4, COUNT, NOP4},
        {0xfaf5ea, 4, COUNT, NOP4},
        {0x1cdebe6, 4, COUNT, NOP4},
    }},
};

int save_requests_patch(unsigned char *image, uint64_t image_size, const char *serial, const char *version) {
    const char *setting = getenv("BB_SAVE_REQUESTS");
    const Game *game = NULL;
    if (!image || !serial || !version) return 0;
    for (size_t i = 0; i < sizeof(games) / sizeof(games[0]) && !game; ++i)
        if (!strcmp(games[i].serial, serial) && !strcmp(games[i].version, version)) game = &games[i];
    if (!game) return 0;
    if (setting && !strcmp(setting, "0")) {
        puts("Save requests: the game's early release is left as it is (BB_SAVE_REQUESTS=0)");
        return 0;
    }
    const size_t limit = sizeof(game->places) / sizeof(game->places[0]);
    int count = 0;
    for (size_t i = 0; i < limit && game->places[i].size; ++i) {
        const Place *place = &game->places[i];
        if (place->offset > image_size || place->size > image_size - place->offset ||
            memcmp(image + place->offset, place->before, place->size)) {
            printf("Save requests: other bytes at 0x%x, not patched\n", (unsigned)place->offset);
            return -1;
        }
        ++count;
    }
    for (int i = 0; i < count; ++i)
        memcpy(image + game->places[i].offset, game->places[i].after, game->places[i].size);
    printf("Save requests: counted for the caller before the worker starts (%d places)\n", count);
    return count;
}
