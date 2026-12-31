// SPDX-License-Identifier: GPL-2.0-or-later
/* Show 23 01.00. Count work on the game's rendering path. A kick is one step,
 * even when the stage number stays the same. DrawSync can be skipped. */
#define _POSIX_C_SOURCE 200809L
#include "runtime_light_spread.h"
#include <inttypes.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define SYSV __attribute__((sysv_abi))
typedef uint64_t (SYSV *Request)(unsigned char *, uint32_t);
typedef uint64_t (SYSV *Command)(uint32_t);
enum {
    PLAY = 0x126a7cd, AFTER = 0x126a7fa, UPDATE_CLOCK = 0xf7e240, SELECT_LIGHT = 0x146d590,
    BATTER = 0x12514a4, ASK = 0x146d480, KICK = 0x14859e0, SUBMIT = 0x7068f0,
    BEGIN = 0x14853d9, SET_MODE = 0x144fda0,
    SYNC = 0x1485a21, WAIT = 0x7051c0, MANAGER = 0x2d54b38, CLOCK = 0x2f87320,
    STAGE = 0x10, PART = 0x14, SHOWN = 0xb4c, FLAGS = 0xb50, HOURS = 0x1010,
    FIXED_HOUR = 0xa59, PARK = 0x18e0, RUNNING = 1, READY = 2, RUSH = 0x200,
};
static unsigned char *base;
static uint32_t word(const unsigned char *p) { uint32_t x; memcpy(&x,p,4); return x; }
static float real(const unsigned char *p) { float x; memcpy(&x,p,4); return x; }
static int fixed(const unsigned char *m) {
    const unsigned char *owner;
    memcpy(&owner,m+8,sizeof(owner));
    return m[FIXED_HOUR] || (owner && word(owner+0x60)==0x5b) || word(m+PARK)-0x5au < 0x18;
}
static double seconds(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC,&t);
    return (double)t.tv_sec + t.tv_nsec * 1e-9;
}

typedef struct {
    unsigned batter, steps, submits, waits, stage, part, pending;
    const char *action;
    float shown, spare, asked;
    double first, last;
} Sample;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static Sample frame;
static double origin, previous;
static void snapshot(Sample *s, const unsigned char *m) {
    const unsigned i=word(m+SHOWN)&1;
    s->shown=real(m+HOURS+i*4);
    s->spare=real(m+HOURS+(1-i)*4);
    s->stage=word(m+STAGE);
    s->part=word(m+PART);
}

/* Only the game-state calls own this record. A renderer swap, another hour,
 * another park or a reload invalidates it. No pointer in the record is followed. */
static int spread, logging;
static int (*online)(void);
static const char *problem;
const char *light_spread_problem(void) {
    if (online && online()) return "Off in online games.";
    return problem;
}
static struct {
    unsigned char *manager;
    uintptr_t owner;
    uint32_t park, shown;
    float target;
} pass;
static uintptr_t owner_of(const unsigned char *m) {
    uintptr_t p;
    memcpy(&p,m+8,sizeof(p));
    return p;
}
static int normal(const unsigned char *m) {
    return online && !online() && word(m+0x288) && !m[0x1531] && !fixed(m);
}
static int recent(float now, float then) {
    return now<24 && then>=0 && then<=now && now-then<=0.25f;
}
static int ours(unsigned char *m, float now) {
    const uint32_t shown=word(m+SHOWN);
    return pass.manager==m && pass.owner==owner_of(m) && pass.park==word(m+PARK) &&
           pass.shown==shown && pass.target==real(m+HOURS+4*(1-shown)) &&
           recent(now,pass.target);
}
static void store32(unsigned char *p, uint32_t value) { memcpy(p,&value,4); }
/* Exactly the four writes after the game's two hour comparisons. Leave
 * the substep alone, as the renderer resets it when stage zero starts. */
static void start_slow(unsigned char *m, float now, int remember) {
    const uint32_t shown=word(m+SHOWN), offset=4*(1-shown);
    memcpy(m+HOURS+offset,&now,4);
    store32(m+0x604+offset,word(m+0x600));
    store32(m+STAGE,0);
    store32(m+FLAGS,0xec01);
    pass.manager=remember ? m : NULL;
    pass.owner=owner_of(m);
    pass.park=word(m+PARK);
    pass.shown=shown;
    pass.target=now;
}
static void SYSV end_play(unsigned char *m, float now) {
    const uint32_t flags=word(m+FLAGS);
    const int eligible=normal(m);
    if (eligible && (flags==READY || flags==0xec01 || flags==0xec05) && ours(m,now)) return;
    start_slow(m,now,eligible);
}

typedef uint64_t (SYSV *Start)(unsigned char *, uint32_t, float, float);
static uint64_t request_light(unsigned char *m, uint32_t force) {
    const Request original=(Request)(base+ASK);
    if (!spread) return original(m,force);
    const uint32_t flags=word(m+FLAGS);
    if (force || !m[0xa4d] || !normal(m) ||
        (flags && flags!=READY && flags!=0xec01 && flags!=0xec05)) {
        pass.manager=NULL;
        return original(m,force);
    }
    /* Same clock update and request acknowledgement as 0x146d480.
     * Use the game's own selector for a swap or a synchronous fallback,
     * so the related buffers and both generation counters stay in sync. */
    ((Command)(base+UPDATE_CLOCK))(1);
    m[0xa4d]=0;
    const float now=real(base+CLOCK)/3600.f, second=real(m+0x600);
    const uint32_t i=word(m+SHOWN);
    const float shown=real(m+HOURS+i*4), spare=real(m+HOURS+(1-i)*4);
    const Start select_light=(Start)(base+SELECT_LIGHT);
    if ((flags && (!ours(m,now) || spare<shown)) ||
        !recent(now,flags==READY ? spare : shown) || !(shown>=0 && shown<=now)) {
        pass.manager=NULL;
        return select_light(m,0,now,second);
    }
    if (flags&RUNNING) return 0;
    pass.manager=NULL;
    if (flags==READY) select_light(m,0,spare,second);
    else if (now==spare) return select_light(m,0,now,second);
    if (now!=real(m+HOURS+4*word(m+SHOWN))) start_slow(m,now,1);
    return 0; /* BatterUp discards RAX. */
}

static uint64_t SYSV batter(unsigned char *m, uint32_t force) {
    if (!logging) return request_light(m,force);
    Sample s={.batter=1};
    snapshot(&s,m);
    const uint64_t result=request_light(m,force);
    s.asked=fixed(m) ? real(m+0x1018) : real(base+CLOCK)/3600.f;
    s.action=word(m+STAGE)==0 ? "restart" : "finish";
    pthread_mutex_lock(&lock);
    frame=s;
    pthread_mutex_unlock(&lock);
    return result;
}
/* Read the first stage before the renderer advances it, including repeated
 * substeps. A new pass starts at 1. Only the kick path counts rush steps. */
static uint64_t SYSV begin_step(uint32_t mode) {
    const unsigned char *m;
    memcpy(&m,base+MANAGER,sizeof(m));
    pthread_mutex_lock(&lock);
    if (!frame.steps && !frame.batter && (word(m+FLAGS)&RUSH)) {
        snapshot(&frame,m);
        frame.asked=frame.spare;
        frame.action=frame.stage==1 ? "restart" : "finish";
    }
    pthread_mutex_unlock(&lock);
    return ((Command)(base+SET_MODE))(mode);
}
static uint64_t SYSV kick(uint32_t mode) {
    pthread_mutex_lock(&lock);
    /* The very first light can acquire the rush bit inside step 1. */
    if (!frame.steps && !frame.action) {
        const unsigned char *m;
        memcpy(&m,base+MANAGER,sizeof(m));
        snapshot(&frame,m);
        frame.stage=1;
        frame.part=0;
        frame.asked=frame.spare;
        frame.action="restart";
    }
    ++frame.steps;
    frame.pending=1;
    pthread_mutex_unlock(&lock);
    return ((Command)(base+SUBMIT))(mode);
}
static uint64_t SYSV wait_draw(uint32_t ticket) {
    const uint64_t result=((Command)(base+WAIT))(ticket);
    const double end=seconds();
    pthread_mutex_lock(&lock);
    ++frame.waits;
    frame.pending=0;
    frame.last=end;
    pthread_mutex_unlock(&lock);
    return result;
}

/* Called at the guest's actual graphics submits and nonblank flip requests.
 * Never print in a game wrapper or while holding the counter lock. */
void light_spread_event(int flip) {
    const double now=seconds();
    pthread_mutex_lock(&lock);
    if (!flip) {
        if (frame.pending) {
            if (!frame.submits) frame.first=now;
            ++frame.submits;
        }
        pthread_mutex_unlock(&lock);
        return;
    }
    const Sample s=frame;
    frame=(Sample){0};
    const double ms=previous ? (now-previous)*1000 : 0;
    previous=now;
    pthread_mutex_unlock(&lock);
    if (s.steps || s.batter)
        printf("Light23 t=%.6f batter=%u action=%s start=%u.%u steps=%u submits=%u waits=%u "
               "rush_ms=%.3f frame_ms=%.3f shown=%.7f spare=%.7f asked=%.7f\n",
               now-origin,s.batter,s.steps ? s.action : "none",s.stage,s.part,s.steps,s.submits,s.waits,
               s.first && s.last>=s.first ? (s.last-s.first)*1000 : 0,ms,s.shown,s.spare,s.asked);
}

/* Hash whole functions including padding at the install point. link_modules.py
 * already changed FS loads to GS in boot-linked.bin. Windows adjusts the
 * displacement later, in patch_tcb_loads. Do not accept the raw ELF form. */
static const struct { uint32_t at, size; uint64_t hash; } known[]={
    {0x1250b00,0x1290,0xf860fd4e654a80caULL}, {ASK,0x110,0x535349d94506a57aULL},
    {0x146d590,0x190,0x7650295e6c2acd31ULL}, {0x1484ca0,0xd130,0x0b25b96ba62f7b24ULL},
    {SUBMIT,0x15e0,0x3da23f7973251e36ULL}, {WAIT,0x280,0x49b257fe505dc3a2ULL},
    {0xf7e240,0x670,0xd41f6038ab5e9734ULL},
    {0x1244b60,0x30,0x5ff1bfc83f9a4619ULL}, {0x1244b90,0x30,0x323928efa4761cd3ULL},
    {0x1244bc0,0x30,0x80506b4f9d60a88cULL}, {0x1244bf0,0x30,0x2d05fdc32c11321fULL},
    {0x126a5d0,0x6b0,0x0568b7fe9a14a36cULL}, {0x1244c20,0x30,0x5cd67f5cf768d8baULL},
    {SET_MODE,0x180,0x590e6f9a1340b811ULL},
};
static uint64_t hash(const unsigned char *p, size_t n) {
    uint64_t h=0xcbf29ce484222325ULL;
    while (n--) h=(h^*p++)*0x100000001b3ULL;
    return h;
}
static void redirect(unsigned at, unsigned pad, uintptr_t target) {
    /* movabs rax, target / jmp rax in verified unused padding after ret. */
    unsigned char jump[12]={0x48,0xb8,0,0,0,0,0,0,0,0,0xff,0xe0};
    memcpy(jump+2,&target,8);
    memcpy(base+pad,jump,sizeof(jump));
    const int32_t delta=(int32_t)pad-(int32_t)at-5;
    memcpy(base+at+1,&delta,4);
}
int light_spread_install(unsigned char *image, uint64_t size, const char *serial, const char *version,
                         int saved, int (*in_match)(void)) {
    const char *env=getenv("BB_LIGHT_SPREAD_LOG");
    const int log_on=env && !strcmp(env,"1");
    env=getenv("BB_LIGHT_SPREAD");
    const int override=env && (!strcmp(env,"1") || !strcmp(env,"0"));
    const int enabled=override ? *env=='1' : saved==1;
    const char *source=override ? "BB_LIGHT_SPREAD" : enabled ? "default or bbport.ini" : "bbport.ini";
    online=in_match;
    problem=NULL;
    if (!image || size<CLOCK+4 || !serial || strcmp(serial,"CUSA35521") || !version || strcmp(version,"01.00")) {
        problem="Off. This needs MLB The Show 23 version 1.00.";
        puts("Light23 OFF, expected Show 23 01.00");
        return 0;
    }
    if (!in_match || in_match()) {
        problem=in_match ? "Off in online games." : "Off. The game mode could not be checked.";
        puts(in_match ? "Light23 OFF, online game" : "Light23 OFF, no match check");
        return 0;
    }
    if (override) problem=enabled ? "On for this start (BB_LIGHT_SPREAD=1)." :
                                   "Off for this start (BB_LIGHT_SPREAD=0).";
    if (!log_on && !enabled) {
        printf("Light23 OFF, %s\n",source);
        return 0;
    }
    int mismatch=0;
    for (size_t i=0;i<sizeof(known)/sizeof(*known);++i) {
        const uint64_t found=hash(image+known[i].at,known[i].size);
        if (found==known[i].hash) continue;
        printf("%s 0x%x expected %016" PRIx64 " found %016" PRIx64,
               mismatch ? "," : "Light23 OFF, unexpected function",known[i].at,known[i].hash,found);
        mismatch=1;
    }
    if (mismatch) {
        problem="Off. The game's lighting code didn't match.";
        putchar('\n');
        return 0;
    }
    base=image;
    spread=enabled;
    logging=log_on;
    pass.manager=NULL;
    redirect(BATTER,0x1244b81,(uintptr_t)batter);
    if (log_on) {
        origin=seconds();
        redirect(BEGIN,0x1244c11,(uintptr_t)begin_step);
        redirect(KICK,0x1244bb1,(uintptr_t)kick);
        redirect(SYNC,0x1244be1,(uintptr_t)wait_draw);
    }
    if (enabled) {
        /* EndOfPlay already has aligned RSP, manager in RBX and hour in
         * XMM0. mov rdi,rbx / call. No volatile register or flag is live
         * into AFTER. Both comparison branches still skip these stores. */
        const unsigned char call[]={0x48,0x89,0xdf,0xe8};
        memset(base+PLAY,0x90,AFTER-PLAY);
        memcpy(base+PLAY,call,sizeof(call));
        redirect(PLAY+3,0x1244c41,(uintptr_t)end_play);
    }
    if (log_on) printf("Light23 log=1 spread=%d\n",enabled);
    else printf("Light23 ON, %s\n",source);
    return log_on ? 1 : 2;
}
