// SPDX-License-Identifier: GPL-2.0-or-later
/* Show 23 01.00. Count work on the game's rendering path. A kick is one step,
 * even when the stage number stays the same. DrawSync can be skipped. */
#define _POSIX_C_SOURCE 200809L
#include "runtime_light_spread.h"
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define SYSV __attribute__((sysv_abi))
typedef uint64_t (SYSV *Request)(unsigned char *, uint32_t);
typedef uint64_t (SYSV *Command)(uint32_t);
enum {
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

static uint64_t SYSV batter(unsigned char *m, uint32_t force) {
    Sample s={.batter=1};
    snapshot(&s,m);
    const uint64_t result=((Request)(base+ASK))(m,force);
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

/* Entire functions through alignment padding. Compare before any code edits. */
static const struct { uint32_t at, size; uint64_t hash; } known[]={
    {0x1250b00,0x1290,0x4939dcb4ec48a6b8ULL}, {ASK,0x110,0x535349d94506a57aULL},
    {0x146d590,0x190,0x7650295e6c2acd31ULL}, {0x1484ca0,0xd130,0x061fb6aebb7aec7fULL},
    {SUBMIT,0x15e0,0xeb94a21fa41504d1ULL}, {WAIT,0x280,0x60b147cca93788a3ULL},
    {0xf7e240,0x670,0xd41f6038ab5e9734ULL},
    {0x1244b60,0x30,0x5ff1bfc83f9a4619ULL}, {0x1244b90,0x30,0x323928efa4761cd3ULL},
    {0x1244bc0,0x30,0x80506b4f9d60a88cULL}, {0x1244bf0,0x30,0x2d05fdc32c11321fULL},
    {SET_MODE,0x180,0x0cfd5a99d0d5f40eULL},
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
int light_spread_install(unsigned char *image, uint64_t size, const char *serial, const char *version) {
    const char *env=getenv("BB_LIGHT_SPREAD_LOG");
    if (!env || strcmp(env,"1")) return 0;
    if (!image || size<CLOCK+4 || !serial || strcmp(serial,"CUSA35521") || !version || strcmp(version,"01.00")) {
        puts("Light23 OFF, expected Show 23 01.00");
        return 0;
    }
    for (size_t i=0;i<sizeof(known)/sizeof(*known);++i) {
        if (hash(image+known[i].at,known[i].size)!=known[i].hash) {
            printf("Light23 OFF, unexpected function at 0x%x\n",known[i].at);
            return 0;
        }
    }
    base=image;
    origin=seconds();
    redirect(BATTER,0x1244b81,(uintptr_t)batter);
    redirect(BEGIN,0x1244c11,(uintptr_t)begin_step);
    redirect(KICK,0x1244bb1,(uintptr_t)kick);
    redirect(SYNC,0x1244be1,(uintptr_t)wait_draw);
    puts("Light23 log on");
    return 1;
}
