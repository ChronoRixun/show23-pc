// SPDX-License-Identifier: GPL-2.0-or-later
/* CLANG64: clang -std=c11 -O2 -Wall -Wextra -Werror -pthread tests/test_light_spread.c -o out/light-test.exe
 * Run with the prepared Show 23 01.00 eboot.elf. Read only the code segment
 * into private memory. No game startup, files or services. */
#include "../src/runtime_light_spread.c"
#include <windows.h>
#include <assert.h>

enum { IMAGE_SIZE = CLOCK+4, TEXT = 0x228eac4, MANAGER_SIZE = 0x19d0 };
static unsigned char *image, *original, manager[MANAGER_SIZE];
static void put(unsigned char *p, uint32_t x) { memcpy(p,&x,4); }
static void hour(unsigned char *p, float x) { memcpy(p,&x,4); }
static void setup(float shown, float spare, float now, uint32_t flags) {
    memset(manager,0,sizeof(manager));
    put(manager+0x288,1);
    manager[0xa4d]=1;
    hour(manager+HOURS,shown);
    hour(manager+HOURS+4,spare);
    hour(image+CLOCK,now*3600);
    put(manager+FLAGS,flags);
    if (flags&RUNNING) put(manager+STAGE,16);
    unsigned char *p=manager;
    memcpy(image+MANAGER,&p,sizeof(p));
}
static void *target(unsigned call) {
    assert(image[call]==0xe8);
    return image+call+5+(int32_t)word(image+call+1);
}
static int install(void) {
    return light_spread_install(image,IMAGE_SIZE,"CUSA35521","01.00");
}
static void check_log(void) {
    Request request=(Request)target(BATTER);
    Command start=(Command)target(BEGIN), submit=(Command)target(KICK), sync=(Command)target(SYNC);
    /* Replace graphics callees in the private fixture with "return argument".
     * The original clock updater also needs game state, so let time stand still. */
    const unsigned char echo[]={0x89,0xf8,0xc3};
    memcpy(image+SUBMIT,echo,sizeof(echo));
    memcpy(image+SET_MODE,echo,sizeof(echo));
    memcpy(image+WAIT,echo,sizeof(echo));
    image[0xf7e240]=0xc3;
    light_spread_event(1);
    for (int running=0;running<=1;++running) {
        setup(13,13.125f,running ? 13.125f : 13.25f,0xec01);
        unsigned char expected[MANAGER_SIZE];
        memcpy(expected,manager,sizeof(manager));
        ((Request)(image+ASK))(expected,0);
        request(manager,0);
        assert(!memcmp(manager,expected,sizeof(manager)));
        assert(frame.batter && !strcmp(frame.action,running ? "finish" : "restart"));
        assert(frame.asked==(running ? 13.125f : 13.25f));
        for (unsigned i=0;i<6;++i) {
            assert(start(21)==21 && submit(2)==2);
            light_spread_event(0);
            if (i!=2) assert(sync(97)==97);
        }
        light_spread_event(0); /* main scene submit after the last wait */
        assert(frame.steps==6 && frame.submits==6 && frame.waits==5 && frame.last>=frame.first);
        light_spread_event(1);
    }
    setup(13,13.125f,13,0);
    request(manager,0);
    assert(frame.batter && !frame.steps);
    light_spread_event(1);
    setup(13,13.125f,13.125f,0xef01);
    start(21); submit(2); light_spread_event(0); sync(3);
    assert(!frame.batter && frame.steps==1 && frame.asked==13.125f);
    light_spread_event(1);
    assert(!frame.batter && !frame.steps);
}
int main(int argc, char **argv) {
    assert(argc==2);
    FILE *f=fopen(argv[1],"rb");
    image=VirtualAlloc(NULL,IMAGE_SIZE,MEM_COMMIT|MEM_RESERVE,PAGE_EXECUTE_READWRITE);
    original=calloc(1,IMAGE_SIZE);
    assert(f && image && original && !fseek(f,0x4000,SEEK_SET));
    assert(fread(original,1,TEXT,f)==TEXT);
    fclose(f);
    memcpy(image,original,IMAGE_SIZE);
    assert(!_putenv_s("BB_LIGHT_SPREAD_LOG",""));
    assert(!install() && !memcmp(image,original,IMAGE_SIZE));
    assert(!_putenv_s("BB_LIGHT_SPREAD_LOG","1"));
    assert(!light_spread_install(image,IMAGE_SIZE,"CUSA35521","01.21"));
    assert(!light_spread_install(image,TEXT,"CUSA35521","01.00"));
    for (size_t i=0;i<sizeof(known)/sizeof(*known);++i) {
        const unsigned last=known[i].at+known[i].size-1;
        image[last]^=1;
        assert(!install());
        image[last]^=1;
        assert(!memcmp(image,original,IMAGE_SIZE));
    }
    assert(install());
    check_log();
    puts("PASS lighting log");
    return 0;
}
