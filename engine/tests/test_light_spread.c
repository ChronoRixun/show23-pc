// SPDX-License-Identifier: GPL-2.0-or-later
/* CLANG64: clang -std=c11 -O2 -Wall -Wextra -Werror -pthread tests/test_light_spread.c -o out/light-test.exe
 * Run with Show 23 01.00 boot-linked.bin. Use private copies of the linked
 * image. No game startup or services. */
#include "../src/runtime_light_spread.c"
#include <windows.h>
#include <assert.h>

enum { MANAGER_SIZE = 0x19d0 };
static size_t image_size;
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
static int match;
static int in_match(void) { return match; }
static int saved;

/* Enter the real end-of-play code at its clock update. Both private copies
 * retain the comparisons, branches and stores. Supply only a SysV prologue,
 * a return at the join, and a stationary clock in place of game services. */
typedef void (SYSV *Play)(unsigned char *);
static Play play_block(unsigned char *p) {
    const unsigned char enter[]={0x55,0x53,0x41,0x54,0x48,0x89,0xfb}; /* save rbp,rbx,r12 / rbx=rdi */
    const unsigned char leave[]={0x41,0x5c,0x5b,0x5d,0xc3};
    unsigned char *entry=p+0x126a789-sizeof(enter);
    memcpy(entry,enter,sizeof(enter));
    memcpy(p+AFTER,leave,sizeof(leave));
    p[UPDATE_CLOCK]=0xc3;
    return (Play)entry;
}
static unsigned char owner[0xda0], other[0xda0];
static void attach_owner(unsigned char *p) { memcpy(manager+8,&p,sizeof(p)); }

static void compare_play(Play stock, Play patched, unsigned flags, int scenario) {
    unsigned char expected[MANAGER_SIZE];
    setup(13,12,13.125f,0);
    attach_owner(owner);
    put(manager+0x600,0x3f800000);
    patched(manager);
    assert(word(manager+FLAGS)==0xec01);
    put(manager+FLAGS,flags);
    put(manager+STAGE,flags&1 ? 16 : 0);
    put(manager+PART,7);
    put(manager+0x600,0x40000000);
    float now=13.25f;
    switch (scenario) {
    case 1: match=1; break;
    case 2: manager[FIXED_HOUR]=1; break;
    case 3: put(manager+PARK,0x5a); break;
    case 4: put(owner+0x60,0x5b); break;
    case 5: put(manager+0x288,0); break;
    case 6: manager[0x1531]=1; break;
    case 7: put(manager+PARK,3); break;
    case 8: now=13.5f; break;
    case 9: now=0.01f; break;
    case 10: attach_owner(other); break;
    case 11: now=13.125f; break;
    case 12: now=13; break;
    case 13: now=13.375f; break;
    }
    hour(original+CLOCK,now*3600);
    hour(image+CLOCK,now*3600);
    memcpy(expected,manager,sizeof(manager));
    if ((scenario!=0 && scenario!=13) || (flags!=2 && flags!=0xec01 && flags!=0xec05)) stock(expected);
    patched(manager);
    assert(!memcmp(manager,expected,sizeof(manager)));
    match=0;
    put(owner+0x60,0);
}
static void check_spread(void) {
    Play stock=play_block(original), patched=play_block(image);
    Request request=(Request)target(BATTER);
    setup(13,12,13.125f,0);
    request(manager,0);
    if (word(manager+FLAGS)!=0xec01) {
        fprintf(stderr,"FAIL expected slow pass 0xec01, got 0x%x\n",word(manager+FLAGS));
        exit(3);
    }
    assert(!manager[0xa4d] && word(manager+SHOWN)==0 && real(manager+HOURS+4)==13.125f);
    put(manager+STAGE,16);
    hour(image+CLOCK,13.1875f*3600);
    patched(manager);
    manager[0xa4d]=1;
    request(manager,0);
    assert(word(manager+FLAGS)==0xec01 && word(manager+STAGE)==16 && word(manager+SHOWN)==0);
    put(manager+FLAGS,READY);
    put(manager+STAGE,0);
    patched(manager);
    assert(word(manager+FLAGS)==READY);
    manager[0xa4d]=1;
    request(manager,0);
    assert(word(manager+SHOWN)==1 && word(manager+FLAGS)==0xec01);
    assert(word(image+0x2d56624)==1 && real(manager+HOURS)==13.1875f);
    /* Next cut while the kept work is stale must use the original. */
    put(manager+FLAGS,READY);
    manager[0xa4d]=1;
    hour(image+CLOCK,14.f*3600);
    request(manager,0);
    assert(word(manager+FLAGS)==0xef01);
    for (unsigned i=0;i<65536;++i) compare_play(stock,patched,i,0);
    const unsigned states[]={0,2,0xec01,0xec05,0xef01,0xffffffffu};
    for (unsigned j=0;j<sizeof(states)/sizeof(*states);++j)
        for (int scenario=1;scenario<=13;++scenario) compare_play(stock,patched,states[j],scenario);
    puts("PASS end of play 65536 flag values and 78 boundary comparisons");
    const Request ask=(Request)(image+ASK);
    for (unsigned j=0;j<sizeof(states)/sizeof(*states);++j) {
        for (int k=0;k<10;++k) {
            setup(13,13.125f,13.1875f,states[j]);
            attach_owner(owner);
            hour(manager+0x1018,21);
            switch (k) {
            case 0: match=1; break;
            case 1: manager[FIXED_HOUR]=1; break;
            case 2: put(manager+PARK,0x71); break;
            case 3: put(owner+0x60,0x5b); break;
            case 4: put(manager+0x288,0); break;
            case 5: manager[0x1531]=1; break;
            case 6: hour(image+CLOCK,14*3600); break;
            case 7: hour(image+CLOCK,0); break;
            case 8: put(manager+HOURS,0x7fc00000); break;
            case 9: manager[0xa4d]=0; break;
            }
            unsigned char expected[MANAGER_SIZE];
            memcpy(expected,manager,sizeof(manager));
            ask(expected,0);
            request(manager,0);
            assert(!memcmp(manager,expected,sizeof(manager)));
            match=0;
            put(owner+0x60,0);
        }
    }
    setup(13,12,13.25f,0);
    put(manager+PARK,0x72);
    request(manager,0);
    assert(word(manager+FLAGS)==0xec01);
    /* READY can replace an old display at the limit, but never after it. */
    for (int late=0;late<=1;++late) {
        setup(13,12,13.125f,0);
        patched(manager);
        put(manager+FLAGS,READY);
        hour(image+CLOCK,(late ? 13.376f : 13.375f)*3600);
        request(manager,0);
        assert(word(manager+FLAGS)==(late ? 0xef01 : 0xec01));
    }
    puts("PASS batter boundaries and stock bypasses");
}
static int install(void) {
    return light_spread_install(image,image_size,"CUSA35521","01.00",saved,in_match);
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
    _set_error_mode(_OUT_TO_STDERR);
    setvbuf(stdout,NULL,_IONBF,0);
    assert(argc==2 || argc==3);
    FILE *f=fopen(argv[1],"rb");
    /* BBPROBE5 ends in the relocation array and the prepared image.
     * No resolver address can matter to a hash unless its write overlaps. */
    uint64_t header[7];
    assert(f && fread(header,1,sizeof(header),f)==sizeof(header) && !memcmp(header,"BBPROBE5",8));
    image_size=header[1];
    const uint64_t count=header[4];
    assert(image_size>=CLOCK+4 && image_size<=512*1024*1024 && count<=1000000);
    assert(!fseek(f,-(long)(image_size+count*32),SEEK_END));
    for (uint64_t i=0;i<count;++i) {
        uint64_t reloc[4];
        assert(fread(reloc,1,sizeof(reloc),f)==sizeof(reloc) && reloc[0]<=image_size-8);
        for (size_t j=0;j<sizeof(known)/sizeof(*known);++j)
            assert(reloc[0]+8<=known[j].at || reloc[0]>=known[j].at+known[j].size);
    }
    image=VirtualAlloc(NULL,image_size,MEM_COMMIT|MEM_RESERVE,PAGE_EXECUTE_READWRITE);
    original=VirtualAlloc(NULL,image_size,MEM_COMMIT|MEM_RESERVE,PAGE_EXECUTE_READWRITE);
    assert(image && original && fread(original,1,image_size,f)==image_size && fgetc(f)==EOF);
    fclose(f);
    memcpy(image,original,image_size);
    assert(!_putenv_s("BB_LIGHT_SPREAD",""));
    assert(!_putenv_s("BB_LIGHT_SPREAD_LOG",""));
    assert(!install() && !memcmp(image,original,image_size));
    assert(!_putenv_s("BB_LIGHT_SPREAD","yes"));
    assert(!install() && !memcmp(image,original,image_size));
    saved=1;
    assert(!_putenv_s("BB_LIGHT_SPREAD","0"));
    assert(!install() && !memcmp(image,original,image_size));
    assert(strstr(light_spread_problem(),"BB_LIGHT_SPREAD=0"));
    assert(!_putenv_s("BB_LIGHT_SPREAD",""));
    assert(!light_spread_install(image,image_size,"CUSA00000","01.00",saved,in_match));
    assert(strstr(light_spread_problem(),"1.00"));
    assert(!light_spread_install(image,image_size,"CUSA35521","01.21",saved,in_match));
    assert(strstr(light_spread_problem(),"1.00"));
    match=1;
    assert(!install() && strstr(light_spread_problem(),"online"));
    match=0;
    assert(!memcmp(image,original,image_size));
    assert(!_putenv_s("BB_LIGHT_SPREAD_LOG","1"));
    assert(!light_spread_install(image,image_size,"CUSA35521","01.21",saved,in_match));
    assert(!light_spread_install(image,CLOCK,"CUSA35521","01.00",saved,in_match));
    for (size_t i=0;i<sizeof(known)/sizeof(*known);++i) {
        const unsigned last=known[i].at+known[i].size-1;
        image[last]^=1;
        assert(!install());
        assert(strstr(light_spread_problem(),"didn't match"));
        image[last]^=1;
        assert(!memcmp(image,original,image_size));
    }
    /* Regression: accept the real GS loads, reject the pre-link FS form.
     * Change all six affected functions together to exercise the full diagnostic. */
    if (install()!=1) {
        fputs("FAIL prepared boot-linked.bin rejected before game startup\n",stderr);
        return 4;
    }
    const unsigned loads[]={0x1251424,0x12514c7,0x1484e1b,0x706957,0x7051ea,0x126a723,0x144fdbf};
    memcpy(image,original,image_size);
    for (size_t i=0;i<sizeof(loads)/sizeof(*loads);++i) {
        assert(image[loads[i]]==0x65);
        image[loads[i]]=0x64;
    }
    assert(!install());
    for (size_t i=0;i<sizeof(loads)/sizeof(*loads);++i) image[loads[i]]=0x65;
    assert(!memcmp(image,original,image_size));
    saved=0;
    assert(install()==1);
    assert(!memcmp(image+PLAY,original+PLAY,AFTER-PLAY));
    check_log();
    puts("PASS lighting log");
    memcpy(image,original,image_size);
    saved=0;
    assert(!_putenv_s("BB_LIGHT_SPREAD","1"));
    assert(!_putenv_s("BB_LIGHT_SPREAD_LOG","1"));
    assert(install()==1 && spread);
    assert(strstr(light_spread_problem(),"BB_LIGHT_SPREAD=1"));
    image[UPDATE_CLOCK]=0xc3;
    setup(13,12,13.125f,0);
    ((Request)target(BATTER))(manager,0);
    assert(frame.batter && !frame.steps && word(manager+FLAGS)==0xec01);
    light_spread_event(1);
    puts("PASS lighting log with spread");
    assert(!_putenv_s("BB_LIGHT_SPREAD",""));
    memcpy(image,original,image_size);
    assert(!_putenv_s("BB_LIGHT_SPREAD_LOG","0"));
    saved=1;
    if (argc==3) {
        assert(!strcmp(argv[2],"--baseline"));
        assert(!_putenv_s("BB_LIGHT_SPREAD","0"));
        assert(!install());
    } else {
        assert(install()==2);
        assert(!light_spread_problem());
        match=1;
        assert(strstr(light_spread_problem(),"online"));
        match=0;
        assert(!light_spread_problem());
        assert(!memcmp(image+0x1484ca0,original+0x1484ca0,0xd130));
    }
    check_spread();
    return 0;
}
