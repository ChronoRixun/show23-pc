/* The early release of save data requests: every place or none, only in the known game. */
#include "save_requests.h"

#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { image_size = 0x1d00000 };
static const unsigned callers[] = {0xfad59a, 0xfae13a, 0xfaf5ea, 0x1cdebe6};
static const unsigned constructor = 0xff83a5;
static const unsigned char count_up[] = {0xf0, 0xff, 0x40, 0x08}, nop[] = {0x0f, 0x1f, 0x40, 0x00};
static const unsigned char start_one[] = {0xc7, 0x47, 0x08, 1, 0, 0, 0}, start_two[] = {0xc7, 0x47, 0x08, 2, 0, 0, 0};

static void setting(const char *value) {
#ifdef _WIN32
    assert(!_putenv_s("BB_SAVE_REQUESTS", value));
#else
    assert(!setenv("BB_SAVE_REQUESTS", value, 1));
#endif
}

static void fill(unsigned char *image) {
    for (size_t i = 0; i < image_size; ++i) image[i] = (unsigned char)(i * 31 + 7);
    memcpy(image + constructor, start_one, sizeof(start_one));
    for (size_t i = 0; i < 4; ++i) memcpy(image + callers[i], count_up, sizeof(count_up));
}

int main(void) {
    unsigned char *image = malloc(image_size), *original = malloc(image_size);
    assert(image && original);
    setting("");
    fill(original);
    memcpy(image, original, image_size);

    /* Other games and versions, and the switch: untouched. */
    assert(!save_requests_patch(image, image_size, "CUSA00000", "01.00"));
    assert(!save_requests_patch(image, image_size, "CUSA35521", "01.21"));
    assert(!save_requests_patch(image, image_size, NULL, NULL));
    setting("0");
    assert(!save_requests_patch(image, image_size, "CUSA35521", "01.00"));
    setting("");
    assert(!memcmp(image, original, image_size));

    /* One different byte at any place, or an image that ends inside one: nothing is changed. */
    for (size_t i = 0; i < 5; ++i) {
        const unsigned at = i < 4 ? callers[i] + 3 : constructor + 3;
        image[at] ^= 1;
        assert(save_requests_patch(image, image_size, "CUSA35521", "01.00") == -1);
        image[at] ^= 1;
        assert(!memcmp(image, original, image_size));
    }
    assert(save_requests_patch(image, callers[3] + 3, "CUSA35521", "01.00") == -1);
    assert(!memcmp(image, original, image_size));

    /* All five places, and only those. A second call finds other bytes and leaves them. */
    assert(save_requests_patch(image, image_size, "CUSA35521", "01.00") == 5);
    assert(!memcmp(image + constructor, start_two, sizeof(start_two)));
    for (size_t i = 0; i < 4; ++i) assert(!memcmp(image + callers[i], nop, sizeof(nop)));
    assert(save_requests_patch(image, image_size, "CUSA35521", "01.00") == -1);
    memcpy(image + constructor, start_one, sizeof(start_one));
    for (size_t i = 0; i < 4; ++i) memcpy(image + callers[i], count_up, sizeof(count_up));
    assert(!memcmp(image, original, image_size));

    free(image);
    free(original);
    puts("Save request test: every place or none, the known game only");
    return 0;
}
