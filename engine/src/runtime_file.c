/* Guest file system: PS4 mount points mapped onto host directories.
 *   /app0, /hostapp  -> game package root (read-only by convention)
 *   /temp0, /download0, /data, and mounts added by SaveData -> user directory
 * Guest descriptors are small integers in our own table; stdio 0-2 pass through.
 * Paths containing ".." components are rejected rather than normalized. */
#define _GNU_SOURCE
#include "runtime.h"
#include "dir_list.h"
#include "host_path.h"
#include "save_replace.h"
#include "show23_preview.h"
#include <ctype.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <unistd.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <windows.h>
/* 64-bit sizes and times; directories are never opened as CRT descriptors. */
typedef struct _stat64 HostStat;
#define host_stat(path,s) _stat64(path,s)
#define host_fstat(fd,s) _fstat64(fd,s)
#define host_lseek _lseeki64
#define O_DIRECTORY 0x40000000 /* bbport marker, removed before _open */
#else
typedef struct stat HostStat;
#define host_stat(path,s) stat(path,s)
#define host_fstat(fd,s) fstat(fd,s)
#define host_lseek lseek
#endif
#define ERR(n) ((int32_t)(UINT32_C(0x80020000)|(n)))
#define MAX_FILES 1024
/* 6 fixed mounts (/app0, /hostapp, /temp0, /download0, /download1, /data) + one per save-data slot (16), with room to spare */
#define MAX_MOUNTS 32

typedef struct { int64_t sec, nsec; } GuestTimespec;
typedef struct {
    uint32_t dev, ino;
    uint16_t mode, nlink;
    uint32_t uid, gid, rdev;
    GuestTimespec atime, mtime, ctime;
    int64_t size, blocks;
    uint32_t blksize, flags, gen;
    int32_t lspare;
    GuestTimespec birthtime;
} GuestStat;
_Static_assert(sizeof(GuestStat)==120,"FreeBSD stat layout");

typedef struct {
    char *names;
    size_t count, *offsets, capacity, bytes, name_capacity;
    unsigned char *types;
    int synthetic;
} Listing;
typedef struct {
    int used, host;
    Listing *dir;
    size_t position;
    char path[512];
    _Atomic(unsigned char *) frontend;
    char *uniform_path;
    atomic_int uniform_written;
    int in_save; /* a file of a save, or a guarded plain file: decided once, when it is opened */
    int emptied; /* opened to be written anew: the old content is gone already */
    int not_read; /* a read of a plain file failed; for a save see gap */
    int writes; /* and it is open for writing */
    int failed; /* a part of it is missing */
    SaveReplace *replace; /* written beside the old file (save_replace.h) */
    int64_t seen; /* really read from its beginning up to here, without a gap */
    int64_t gap, gap_size; /* 1 + the place from where a failed read of it is still missing, and how long the file was then;
                            * 0: nothing is missing; -1: it was, and the game has left the save since */
} File;
typedef struct { char guest[64]; char host[512]; } Mount;
static File files[MAX_FILES];
static Mount mounts[MAX_MOUNTS];
static size_t mount_count, opens, reads, writes, missing;
static uint64_t bytes_read;
static pthread_mutex_t lock=PTHREAD_MUTEX_INITIALIZER;
static enum { PREVIEW_OFF, PREVIEW_BASE, PREVIEW_OTHER_VERSION } show23_preview;

/* Tells the local server whether a Storylines video leads back to its story ("back") or not yet
 * ("wait"): with a mod's own FRONTEND.PS4 it does not, and the server then keeps the mode closed. */
static void storylines_note(const char *text) {
    char path[600];
    snprintf(path, sizeof(path), "%s/storylines.txt", runtime_file_user_dir());
    FILE *file = fopen(path, "wb");
    if (!file) return;
    fputs(text, file);
    fclose(file);
}

void runtime_file_set_show23_preview(const char *serial, const char *version) {
    if (!strcmp(serial, "CUSA35521")) storylines_note("wait");
    show23_preview = PREVIEW_OFF;
    if (!strcmp(serial, "CUSA35521"))
        show23_preview = !strcmp(version, "01.00") ? PREVIEW_BASE : PREVIEW_OTHER_VERSION;
}

int runtime_file_mount(const char *guest,const char *host) {
    pthread_mutex_lock(&lock);
    for (size_t i=0;i<mount_count;++i) if (!strcmp(mounts[i].guest,guest)) {
        snprintf(mounts[i].host,sizeof(mounts[i].host),"%s",host);
        pthread_mutex_unlock(&lock); return 0;
    }
    if (mount_count==MAX_MOUNTS || strlen(guest)>=64 || strlen(host)>=512) { pthread_mutex_unlock(&lock); return -1; }
    snprintf(mounts[mount_count].guest,64,"%s",guest);
    snprintf(mounts[mount_count].host,512,"%s",host);
    ++mount_count;
    pthread_mutex_unlock(&lock);
    return 0;
}
/* The game leaves a save with files still open. One being written is not complete, and any other would stand in the way
 * of the next save: Windows replaces no file that somebody has open. */
static int drop_open(const char *guest) {
    int unfinished=0;
    const size_t n=strlen(guest);
    for (int fd=3;fd<MAX_FILES;++fd) {
        pthread_mutex_lock(&lock);
        File *f=&files[fd];
        const int h=f->used && !strncmp(f->path,guest,n) && f->path[n]=='/' ? f->host : -1;
        SaveReplace *replace=f->replace;
        if (h>=0) { f->replace=NULL; f->host=-1; } /* the number stays taken until the game closes it */
        pthread_mutex_unlock(&lock);
        if (h<0) continue;
        /* The game closes a file as soon as all of it is written: one still open is empty, half written or failed. */
        if (replace) { save_replace_end(replace,h,1); ++unfinished; } else close(h);
        printf("Runtime: a file in %s was still open when the game closed the save%s\n",guest,replace ? "; the old one stays" : "");
    }
    return unfinished;
}
void runtime_file_saves_finish(void) { save_waiting_finish(0); }
int runtime_file_save_waits(const char *path) { return save_waiting_new(path); }
int runtime_file_unmount(const char *guest) {
    const int unfinished=drop_open(guest);
    save_waiting_finish(0);
    pthread_mutex_lock(&lock);
    for (size_t i=0;i<mount_count;++i) if (!strcmp(mounts[i].guest,guest)) {
        mounts[i]=mounts[--mount_count]; break;
    }
    pthread_mutex_unlock(&lock);
    return unfinished;
}
#include "account_files.h"
static char user_root[512]="user";
const char *runtime_file_user_dir(void) { return user_root; }
static void configure_mods(const char *app0);
void runtime_file_configure(const char *app0,const char *user) {
    char path[600];
    snprintf(user_root,sizeof(user_root),"%s",user);
    runtime_file_mount("/app0",app0);
    runtime_file_mount("/hostapp",app0);
    configure_mods(app0);
    /* download1: MLB The Show 24 keeps its music archive there (SOTSMusicArchive). */
    const char *writable[]={"temp0","download0","download1","data"};
    mkdir(user,0755);
    for (int i=0;i<4;++i) {
        snprintf(path,sizeof(path),"%s/%s",user,writable[i]);
        mkdir(path,0755);
        char guest[32]; snprintf(guest,sizeof(guest),"/%s",writable[i]);
        runtime_file_mount(guest,path);
    }
    snprintf(path,sizeof(path),"%s/download0",user);
    account_files_configure(user,path);
}
#ifndef _WIN32
/* The caller has already terminated the component at its next slash. */
static int match_case_component(char *path,char *component) {
    char saved=component[-1];
    component[-1]=0;
    DIR *d=opendir(component-1==path ? "/" : path);
    component[-1]=saved;
    if (!d) return 0;
    size_t length=strlen(component);
    int found=0;
    struct dirent *entry;
    while ((entry=readdir(d))) {
        if (strlen(entry->d_name)!=length || strcasecmp(entry->d_name,component)) continue;
        memcpy(component,entry->d_name,length);
        found=1;
        break;
    }
    closedir(d);
    return found;
}
/* PS4 (and Windows) paths ignore case, Linux's do not: the game asks for
 * cubemap/train-wreck-a/Train_Wreck_a_07.dds, the dump has train_wreck_a_07.dds. Only when the
 * exact path is missing, each missing component below the mount (path+root) is matched without
 * case against its directory. ASCII case folding keeps the length, so the name is fixed in place. */
static void fix_case(char *path,size_t root) {
    struct stat s;
    if (!stat(path,&s)) return;
    char *p=path+root;
    while (*p=='/') ++p;
    while (*p) {
        char *end=strchr(p,'/');
        if (end) *end=0;
        if (stat(path,&s) && !match_case_component(path,p)) {
            if (end) *end='/';
            return;
        }
        if (!end) return;
        *end='/'; p=end+1;
    }
}
#endif
/* Resolve a guest path to a host path; returns 0 or a host errno. */
static int translate(const char *guest,char *out,size_t size) {
    if (!guest || !*guest) return ENOENT;
    char buffer[1024];
    if (guest[0]!='/') snprintf(buffer,sizeof(buffer),"/app0/%s",guest);
    else snprintf(buffer,sizeof(buffer),"%s",guest);
    for (const char *p=buffer;(p=strstr(p,".."));p+=2)
        if ((p==buffer || p[-1]=='/') && (p[2]==0 || p[2]=='/')) return EACCES;
    account_redirect(buffer,sizeof(buffer));
    pthread_mutex_lock(&lock);
    size_t best=0; const Mount *m=NULL;
    for (size_t i=0;i<mount_count;++i) {
        size_t n=strlen(mounts[i].guest);
        if (!strncmp(buffer,mounts[i].guest,n) && (buffer[n]=='/' || !buffer[n]) && n>best) { best=n; m=&mounts[i]; }
    }
    int result=0;
    size_t root=0;
    if (!m) result=ENOENT;
    else if ((size_t)snprintf(out,size,"%s%s",m->host,buffer+best)>=size) result=ENAMETOOLONG;
    else root=strlen(m->host);
    pthread_mutex_unlock(&lock);
    if (result==ENOENT) fprintf(stderr,"Runtime: no mount for guest path %s\n",guest);
#ifndef _WIN32
    if (!result) fix_case(out,root);
#else
    (void)root;
#endif
    return result;
}
static int host_flags(int flags) {
    int r;
    switch (flags&3) { case 0: r=O_RDONLY; break; case 1: r=O_WRONLY; break; default: r=O_RDWR; }
    if (flags&0x4) r|=O_NONBLOCK;
    if (flags&0x8) r|=O_APPEND;
    if (flags&0x80) r|=O_SYNC;
    if (flags&0x200) r|=O_CREAT;
    if (flags&0x400) r|=O_TRUNC;
    if (flags&0x800) r|=O_EXCL;
    if (flags&0x20000) r|=O_DIRECTORY;
#ifdef _WIN32
    r|=O_BINARY;
#endif
    return r|O_CLOEXEC;
}
static void free_listing(Listing *l) { if (l) { free(l->names); free(l->offsets); free(l->types); free(l); } }
static void listing_add(Listing *l,const char *name,size_t length,unsigned char type) {
    if (l->count==l->capacity) {
        l->capacity=l->capacity ? l->capacity*2 : 64;
        l->offsets=realloc(l->offsets,l->capacity*sizeof(*l->offsets));
        l->types=realloc(l->types,l->capacity);
    }
    size_t needed=l->bytes+length+1;
    if (needed>l->name_capacity) {
        l->name_capacity=needed*2;
        l->names=realloc(l->names,l->name_capacity);
    }
    if (!l->offsets || !l->types || !l->names) { fputs("Out of memory listing directory\n",stderr); exit(1); }
    memcpy(l->names+l->bytes,name,length);
    l->names[l->bytes+length]=0;
    l->offsets[l->count]=l->bytes;
    l->types[l->count++]=type;
    l->bytes=needed;
}
static int mod_path_info(const char *path,int *directory);
typedef struct { Listing *listing; const char *path; int redirected; } ListContext;
static int list_entry(void *context,const char *name,unsigned char type) {
    const ListContext *c=context;
    if (c->redirected) {
        char child[1300]; int directory;
        snprintf(child,sizeof(child),"%s/%s",c->path,name);
        if (!strcmp(name,".") || !strcmp(name,"..")) directory=1;
        else if (mod_path_info(child,&directory)) return 0;
        listing_add(c->listing,name,strlen(name),directory ? 4 : 8);
        return 0;
    }
#ifdef _WIN32
    char child[1300]; HostStat entry;
    snprintf(child,sizeof(child),"%s/%s",c->path,name);
    type=host_stat(child,&entry) ? 0 : S_ISDIR(entry.st_mode) ? 4 : S_ISREG(entry.st_mode) ? 8 : 0;
#endif
    listing_add(c->listing,name,strlen(name),type);
    return 0;
}
/* NULL if the folder can't be read to its end: a shortened list would look complete to the game. */
static Listing *list_directory(const char *path,int redirected) {
    Listing *l=calloc(1,sizeof(*l));
    if (!l) return NULL;
    ListContext context={l,path,redirected};
    int error=dir_list(path,list_entry,&context);
    if (!error) return l;
    free_listing(l);
    errno=error;
    return NULL;
}
static void convert_stat(const HostStat *s,GuestStat *g) {
    memset(g,0,sizeof(*g));
    g->dev=(uint32_t)s->st_dev; g->ino=(uint32_t)s->st_ino;
    g->nlink=(uint16_t)s->st_nlink;
    g->size=s->st_size;
#ifdef _WIN32
    /* FreeBSD mode bits: directories rwxr-xr-x, files rw-r--r--. */
    g->mode=(uint16_t)(S_ISDIR(s->st_mode) ? 0040755 : 0100644);
    g->blocks=(s->st_size+511)/512; g->blksize=4096;
    g->atime=(GuestTimespec){s->st_atime,0};
    g->mtime=(GuestTimespec){s->st_mtime,0};
    g->ctime=(GuestTimespec){s->st_ctime,0};
#else
    g->mode=(uint16_t)s->st_mode;
    g->blocks=s->st_blocks; g->blksize=(uint32_t)s->st_blksize;
    g->atime=(GuestTimespec){s->st_atim.tv_sec,s->st_atim.tv_nsec};
    g->mtime=(GuestTimespec){s->st_mtim.tv_sec,s->st_mtim.tv_nsec};
    g->ctime=(GuestTimespec){s->st_ctim.tv_sec,s->st_ctim.tv_nsec};
#endif
    g->birthtime=g->ctime;
}
static File *get(int fd) {
    if (fd<3 || fd>=MAX_FILES || !files[fd].used) return NULL;
    return &files[fd];
}
/* BB_AUDIO_TRACE=1: sound file opens and failed reads (missing game sounds). */
static int audio_trace(void) { static int v=-1; if (v<0) { const char *e=getenv("BB_AUDIO_TRACE"); v=e && (e[0]=='1' || e[0]=='2') ? e[0]-'0' : 0; } return v; }
static File *get(int fd);
/* BB_AUDIO_TRACE=2: every read of a sound bank. */
static void trace_bank_read(int fd, uint64_t size, int64_t offset, int64_t n) {
    if (audio_trace()<2) return;
    File *f=get(fd);
    if (f && (strstr(f->path,".bnk") || strstr(f->path,"config/ps4")))
        printf("Audio trace: read %s fd %d: %llu bytes @%lld -> %lld\n",f->path,fd,(unsigned long long)size,(long long)offset,(long long)n);
}
/* Game mounts (including linked mod overlays) are read-only. Saves use other mounts. */
static int game_path(const char *p) {
    if (!p || !*p) return 0;
    if (*p!='/') return 1;
    return (!strncmp(p,"/app0",5) && (!p[5] || p[5]=='/')) ||
           (!strncmp(p,"/hostapp",8) && (!p[8] || p[8]=='/'));
}
/* Launcher manifests use slash-separated UTF-8 paths and one tab-delimited
 * record per entry. Both source roots are chosen by the host, not the pack. */
#define MOD_PATH_LIMIT 480
#define MOD_RULE_LIMIT 4096
typedef struct {
    char kind, directory;
    size_t length;
    char guest[MOD_PATH_LIMIT+1], source[MOD_PATH_LIMIT+1];
} ModRule;
typedef struct {
    size_t first;
    int active, synthetic, redirected;
    char relative[1024];
} ModView;
static ModRule *mod_rules;
static size_t mod_count;
static char mod_root[1024], mod_game_root[1024];
static int mod_trace_enabled;

static int mod_relative_valid(const char *path) {
    const size_t length=strlen(path);
    if (!length || length>1023) return 0;
    for (const char *p=path; ; ) {
        size_t n=strcspn(p,"/");
        if (!n || n>255 || p[n-1]=='.' || p[n-1]==' ') return 0;
        for (size_t i=0;i<n;++i)
            if ((unsigned char)p[i]<32 || p[i]==127 || strchr("\\:<>\"|?*",p[i])) return 0;
        size_t stem=0;
        while (stem<n && p[stem]!='.') ++stem;
        while (stem && p[stem-1]==' ') --stem;
        if (stem==3 && (!strncasecmp(p,"CON",3) || !strncasecmp(p,"AUX",3) ||
                        !strncasecmp(p,"PRN",3) || !strncasecmp(p,"NUL",3))) return 0;
        if (stem>=4 && (!strncasecmp(p,"COM",3) || !strncasecmp(p,"LPT",3)) &&
            ((stem==4 && p[3]>='0' && p[3]<='9') ||
             (stem==5 && (unsigned char)p[3]==0xc2 && strchr("\xb9\xb2\xb3",p[4])))) return 0;
        if (stem==6 && (!strncasecmp(p,"CONIN$",6))) return 0;
        if (stem==7 && (!strncasecmp(p,"CONOUT$",7))) return 0;
        if (!p[n]) return 1;
        p+=n+1;
    }
}

static int mod_path_info(const char *path,int *directory) {
#ifdef _WIN32
    DWORD attrs=GetFileAttributesA(path);
    if (attrs==INVALID_FILE_ATTRIBUTES) return compat_errno_from_win32(GetLastError());
    if (attrs&(FILE_ATTRIBUTE_REPARSE_POINT|FILE_ATTRIBUTE_DEVICE)) return EACCES;
    *directory=(attrs&FILE_ATTRIBUTE_DIRECTORY)!=0;
#else
    struct stat s;
    if (lstat(path,&s)) return errno;
    if (!S_ISDIR(s.st_mode) && !S_ISREG(s.st_mode)) return EACCES;
    *directory=S_ISDIR(s.st_mode);
#endif
    return 0;
}

/* Check each component below the chosen root, including any suffix read
 * through a folder redirect. Reparse points and symlinks cannot supply bytes. */
static int mod_source(const char *root,const char *relative,const char *suffix,
                      char *out,size_t size,int *directory) {
    size_t prefix=strlen(root);
    if ((size_t)snprintf(out,size,"%s/%s%s",root,relative,suffix)>=size) return ENAMETOOLONG;
    if (!mod_relative_valid(out+prefix+1)) return EACCES;
    int e=mod_path_info(root,directory);
    if (e || !*directory) return e ? e : ENOTDIR;
    for (char *component=out+prefix+1; ; ) {
        char *end=component+strcspn(component,"/");
        char saved=*end;
        *end=0;
        e=mod_path_info(out,directory);
#ifndef _WIN32
        if (e==ENOENT && match_case_component(out,component)) e=mod_path_info(out,directory);
#endif
        *end=saved;
        if (e || !saved) return e;
        if (!*directory) return ENOTDIR;
        component=end+1;
    }
}

/* Bounded line reader with explicit NUL refusal. EOF is legal after a record. */
static int mod_line(FILE *file,char *line,size_t capacity) {
    size_t n=0;
    int c;
    while ((c=fgetc(file))!=EOF && c!='\n') {
        if (!c || n+2==capacity) return -1;
        line[n++]=(char)c;
    }
    if (ferror(file)) return -1;
    if (c==EOF && !n) return 0;
    if (n && line[n-1]=='\r') --n;
    line[n]=0;
    return 1;
}

static void configure_mods(const char *app0) {
    free(mod_rules);
    mod_rules=NULL;
    mod_count=0;
    const char *manifest=getenv("BB_MODS_MANIFEST");
    if (!manifest || !*manifest) return;
    const char *trace=getenv("BB_MOD_TRACE");
    mod_trace_enabled=trace && *trace=='1';
    FILE *file=NULL;
    ModRule *rules=NULL;
    size_t count=0, capacity=0;
    size_t line_number=1;
    const char *reason="invalid header or unreadable manifest";
    const char *name=manifest;
    for (const char *p=manifest;*p;++p)
#ifdef _WIN32
        if (*p=='/' || *p=='\\') name=p+1;
#else
        if (*p=='/') name=p+1;
#endif
    size_t root_length=(size_t)(name-manifest);
    /* Preserve the trailing separator for a drive or filesystem root. */
    if (root_length>=sizeof(mod_root) || strlen(app0)>=sizeof(mod_game_root)) goto invalid;
    if (root_length) {
        memcpy(mod_root,manifest,root_length);
        mod_root[root_length]=0;
    } else strcpy(mod_root,".");
    strcpy(mod_game_root,app0);
    int directory;
    if (mod_path_info(manifest,&directory) || directory || !(file=fopen(manifest,"rb"))) goto invalid;
    char line[2*MOD_PATH_LIMIT+6], resolved[1024];
    if (mod_line(file,line,sizeof(line))!=1 || strcmp(line,"BBMODS1")) goto invalid;
    int status;
    reason="invalid overlay entry";
    while ((status=mod_line(file,line,sizeof(line)))==1) {
        ++line_number;
        if (count==MOD_RULE_LIMIT || (line[0]!='F' && line[0]!='R') || line[1]!='\t') goto invalid;
        char *guest=line+2, *source=strchr(guest,'\t');
        if (!source) goto invalid;
        *source++=0;
        if (strlen(guest)>MOD_PATH_LIMIT || strlen(source)>MOD_PATH_LIMIT ||
            !mod_relative_valid(guest) || !mod_relative_valid(source)) goto invalid;
        if (line[0]=='F' && (!strchr(source,'/') || *source=='.')) goto invalid;
        const int e=mod_source(line[0]=='F' ? mod_root : mod_game_root,source,"",
                               resolved,sizeof(resolved),&directory);
        /* One file a player has deleted must not switch off every other mod: the game reads its own file there. */
        if (e==ENOENT) { printf("Mods: %s is missing; %s stays as in the game\n",source,guest); continue; }
        if (e || (line[0]=='F' && directory)) {
            reason="unsafe or unreadable source";
            goto invalid;
        }
        if (count==capacity) {
            capacity=capacity ? capacity*2 : 16;
            ModRule *next=realloc(rules,capacity*sizeof(*rules));
            if (!next) {
                reason="could not allocate overlay";
                goto invalid;
            }
            rules=next;
        }
        ModRule *rule=&rules[count++];
        rule->kind=line[0];
        rule->directory=(char)directory;
        rule->length=strlen(guest);
        strcpy(rule->guest,guest);
        strcpy(rule->source,source);
    }
    if (status<0) {
        ++line_number;
        goto invalid;
    }
    fclose(file);
    mod_rules=rules;
    mod_count=count;
    if (count) printf("Mods: loaded %zu overlay entries\n",count);
    return;
invalid:
    if (file) fclose(file);
    free(rules);
    fprintf(stderr,"Mods: rejected overlay manifest at line %zu (%s); using original files\n",
            line_number,reason);
}

/* The disc of MLB The Show 23 holds working copies of the Storylines videos, with a time code in the
 * picture; the finished ones came with the 01.21 update. If the player has that update, its files are
 * read instead. Nothing else is taken from there, and a mod still comes first. */
static char show23_update_root[1024];
static const char show23_videos[]="PS4/UI/MOVIES/STORYLINE/";

static int mod_guest_relative(const char *guest,char *out,size_t size);
static int stock_path(const char *guest,char *out,size_t size) {
    char relative[512], update[1024+512];
    HostStat s;
    if (*show23_update_root && game_path(guest) && !mod_guest_relative(guest,relative,sizeof(relative)) &&
        !strncasecmp(relative,show23_videos,sizeof(show23_videos)-1) && mod_relative_valid(relative)) {
        const size_t root=strlen(show23_update_root);
        snprintf(update,sizeof(update),"%s/%s",show23_update_root,relative);
#ifndef _WIN32
        fix_case(update,root);
#else
        (void)root;
#endif
        if (!host_stat(update,&s) && S_ISREG(s.st_mode) && strlen(update)<size) {
            strcpy(out,update);
            return 0;
        }
    }
    return translate(guest,out,size);
}

/* BB_SHOW23_UPDATE_DIR, or the update folder that the launcher's Set up recorded in <install>/data/
 * games/CUSA35521/game.json. The user folder is <install>/data/profiles/default/engine/user for the
 * launcher and <install>/data/profiles/default/user for the manual commands. */
void runtime_file_set_show23_update(const char *serial,const char *version) {
    show23_update_root[0]=0;
    if (strcmp(serial,"CUSA35521") || strcmp(version,"01.00")) return;
    const char *folder=getenv("BB_SHOW23_UPDATE_DIR");
    if (folder && *folder) snprintf(show23_update_root,sizeof(show23_update_root),"%s",folder);
    else {
        static const char *const data_folder[]={"/../../../..","/../../.."};
        char path[1024], text[65536];
        FILE *file=NULL;
        for (size_t i=0;i<2 && !file;++i) {
            if ((size_t)snprintf(path,sizeof(path),"%s%s/games/CUSA35521/game.json",user_root,data_folder[i])>=sizeof(path)) return;
            file=fopen(path,"rb");
        }
        if (!file) return;
        const size_t length=fread(text,1,sizeof(text),file);
        fclose(file);
        if (length==sizeof(text) ||
            !show23_update_path(text,length,show23_update_root,sizeof(show23_update_root))) show23_update_root[0]=0;
    }
    if (*show23_update_root) puts("Show 23 Storylines: videos come from the player's 01.21 update where it has them");
}

/* Match on component boundaries and collapse guest separators/dot components.
 * The original guest path is still used for ordinary mount translation. */
static int mod_guest_relative(const char *guest,char *out,size_t size) {
    if (*guest=='/') {
        guest=strchr(guest+1,'/');
        if (!guest) guest="";
    }
    size_t used=0;
    while (*guest) {
#ifdef _WIN32
        size_t n=strcspn(guest,"/\\");
#else
        size_t n=strcspn(guest,"/");
#endif
        if (n && !(n==1 && *guest=='.')) {
            if (n==2 && guest[0]=='.' && guest[1]=='.') return EACCES;
            if (used+n+1>=size) return ENAMETOOLONG;
            if (used) out[used++]='/';
            memcpy(out+used,guest,n);
            used+=n;
        }
        guest+=n;
        if (*guest) ++guest;
    }
    out[used]=0;
    return 0;
}

static int mod_prefix(const char *path,const char *prefix,size_t n) {
    return !n || (!strncasecmp(path,prefix,n) && (!path[n] || path[n]=='/'));
}

/* BB_MOD_TRACE=1: print each mapped guest path once (a path is resolved many
   times; a plain line cap let a few busy files hide the rest), up to a limit. */
static void mod_trace_mapped(const char *guest,const char *source) {
    enum { SLOTS=4096, LIMIT=512 };
    static uint64_t seen[SLOTS];
    static pthread_mutex_t seen_lock=PTHREAD_MUTEX_INITIALIZER;
    static unsigned printed;
    uint64_t h=1469598103934665603ull;
    for (const unsigned char *c=(const unsigned char *)guest;*c;++c)
        h=(h^(unsigned char)(*c>='a' && *c<='z' ? *c-32 : *c))*1099511628211ull;
    if (!h) h=1;
    pthread_mutex_lock(&seen_lock);
    int fresh=1;
    for (size_t i=0,slot=(size_t)(h%SLOTS);i<SLOTS;++i,slot=(slot+1)%SLOTS) {
        if (seen[slot]==h) { fresh=0; break; }
        if (!seen[slot]) { seen[slot]=h; break; }
    }
    int show=fresh && printed<LIMIT, last=show && printed==LIMIT-1;
    if (show) ++printed;
    pthread_mutex_unlock(&seen_lock);
    if (show) printf("Mods: mapped %s -> %s\n",guest,source);
    if (last) printf("Mods: trace limit of %d distinct paths reached; further mapped paths are not listed\n",(int)LIMIT);
}

/* Highest priority ancestor supplies the backing subtree. A more recent
 * descendant can create a virtual directory over a missing path or file. */
static int lookup_read_path(const char *guest,char *out,size_t size,ModView *view) {
    view->first=0;
    view->active=view->synthetic=view->redirected=0;
    if (!mod_count || !game_path(guest)) return stock_path(guest,out,size);
    int e=mod_guest_relative(guest,view->relative,sizeof(view->relative));
    if (e) return e;
    const size_t n=strlen(view->relative);
    size_t child=0;
    const ModRule *selected=NULL;
    for (size_t i=mod_count;i>0;--i) {
        const ModRule *rule=&mod_rules[i-1];
        if (mod_prefix(view->relative,rule->guest,rule->length)) {
            selected=rule;
            view->first=i;
            break;
        }
        if (rule->length>n && mod_prefix(rule->guest,view->relative,n)) child=i;
    }
    view->active=selected || child;
    if (!view->active) return stock_path(guest,out,size);
    int directory=0, fallback=0;
    if (selected) {
        const char *suffix=view->relative+selected->length;
        if (*suffix && !selected->directory) {
            e=ENOTDIR;
            for (size_t i=view->first;i<mod_count;++i)
                if (mod_prefix(mod_rules[i].guest,selected->guest,selected->length)) {
                    e=ENOENT;
                    break;
                }
        }
        else {
            e=mod_source(selected->kind=='F' ? mod_root : mod_game_root,selected->source,suffix,out,size,&directory);
            fallback=e==ENOENT;
            if (!e && !*suffix && directory!=selected->directory) e=EACCES;
            view->redirected=!e && selected->kind=='R' && directory;
        }
    }
    if (!selected || fallback) {
        HostStat stat;
        e=translate(guest,out,size);
        if (!e) {
            if (host_stat(out,&stat)) e=errno;
            else directory=S_ISDIR(stat.st_mode);
        }
        if (fallback && (!e || !selected->directory)) {
            static unsigned reported;
            if (__atomic_fetch_add(&reported,1,__ATOMIC_RELAXED)<32)
                fprintf(stderr,"Mods: source missing for %s; trying original path\n",guest);
        }
    }
    if (child && ((!e && !directory) || e==ENOENT || e==ENOTDIR)) {
        view->synthetic=1;
        return 0;
    }
    if (!e && selected && !fallback && mod_trace_enabled) mod_trace_mapped(guest,selected->source);
    return e;
}
/* Truncating, deleting and renaming by name go past this on purpose: the games don't do that inside a save. */
static int read_path(const char *guest,char *out,size_t size,ModView *view) {
    const int e=lookup_read_path(guest,out,size,view);
    char ready[1060];
    if (e || strncmp(guest,"/savedata",9) || !save_waits(out,ready,sizeof(ready))) return e;
    return (size_t)snprintf(out,size,"%s",ready)<size ? 0 : ENAMETOOLONG; /* the newest content of a save's file */
}

static void synthetic_stat(GuestStat *out) {
    memset(out,0,sizeof(*out));
    out->mode=0040555;
    out->nlink=1;
    out->blksize=4096;
}

static size_t listing_find(const Listing *listing,const char *name,size_t length) {
    size_t i=0;
    for (;i<listing->count;++i) {
        const char *entry=listing->names+listing->offsets[i];
        if (strlen(entry)==length && !strncasecmp(entry,name,length)) break;
    }
    return i;
}

static void unlisted(const char *guest,const char *result) {
    static atomic_uint lines;
    if (atomic_fetch_add(&lines,1)<100) printf("Runtime: the folder %s could NOT be listed (%s)%s\n",guest,strerror(errno),result);
}
/* A folder a mod puts in place of the game's: if it can't be read, the game's own files are still listed. */
static Listing *list_view(const char *guest,const char *path,const ModView *view) {
    Listing *l=list_directory(path,view->redirected);
    if (l) return l;
    int error=errno;
    unlisted(guest,view->redirected ? ": the mod's files are missing in it" : "");
    if (view->redirected && (l=calloc(1,sizeof(*l)))) { listing_add(l,".",1,4); listing_add(l,"..",2,4); }
    errno=error;
    return l;
}
/* An error if the game's own folder is there and can't be read. */
static int merge_stock_listing(Listing *listing,const char *guest,const ModView *view) {
    char host[1024];
    if (translate(guest,host,sizeof(host))) return 0;
    Listing *stock=list_directory(host,0);
    if (!stock) {
        if (errno==ENOENT || errno==ENOTDIR) return 0; /* the mod adds this folder */
        unlisted(guest,"");
        return EACCES;
    }
    for (size_t i=0;i<stock->count;++i) {
        const char *name=stock->names+stock->offsets[i];
        const size_t length=strlen(name);
        if (listing_find(listing,name,length)!=listing->count) continue;
        char child[1024];
        const size_t prefix=strlen(view->relative);
        const int written=snprintf(child,sizeof(child),"/app0/%s%s%s",view->relative,prefix ? "/" : "",name);
        if (written<0 || (size_t)written>=sizeof(child)) continue;
        ModView next;
        if (!read_path(child,host,sizeof(host),&next)) listing_add(listing,name,length,stock->types[i]);
    }
    free_listing(stock);
    return 0;
}

static int merge_mod_listing(Listing *listing,const char *guest,const ModView *view) {
    if (!view->active) return 0;
    int error=view->redirected ? merge_stock_listing(listing,guest,view) : 0;
    if (error) return error;
    size_t n=strlen(view->relative);
    for (size_t i=view->first;i<mod_count;++i) {
        const ModRule *rule=&mod_rules[i];
        if (rule->length<=n || !mod_prefix(rule->guest,view->relative,n)) continue;
        const char *child=rule->guest+n+(n!=0);
        size_t length=strcspn(child,"/");
        char child_guest[1024], host[1024];
        snprintf(child_guest,sizeof(child_guest),"/app0/%.*s",(int)(child+length-rule->guest),rule->guest);
        ModView next;
        HostStat info;
        if (read_path(child_guest,host,sizeof(host),&next) || (!next.synthetic && host_stat(host,&info))) continue;
        unsigned char type=next.synthetic || S_ISDIR(info.st_mode) ? 4 : 8;
        const size_t j=listing_find(listing,child,length);
        if (j==listing->count) listing_add(listing,child,length,type);
        else listing->types[j]=type;
    }
    return 0;
}

/* Verify the actual descriptor selected by mount translation, then serve that
 * same private snapshot to the guest. Other files keep the normal read path. */
static unsigned char *load_show23_frontend(const char *guest, int host, const HostStat *info) {
    if (show23_preview == PREVIEW_OFF || !game_path(guest)) return NULL;
    const char *relative = guest;
    if (*relative == '/') {
        relative = strchr(relative + 1, '/');
        if (!relative) return NULL;
        while (*relative == '/') ++relative;
    }
    while (!strncmp(relative, "./", 2)) relative += 2;
    const char asset[] = "PS4/UI/FRONTEND/FRONTEND.PS4";
    char path[sizeof(asset)];
    if (strlen(relative) != sizeof(path) - 1) return NULL;
    memcpy(path, relative, sizeof(path));
#ifdef _WIN32
    for (char *p = path; *p; ++p) if (*p == '\\') *p = '/';
#endif
    if (strcasecmp(path, asset)) return NULL;

    if (show23_preview == PREVIEW_OTHER_VERSION || host < 0 ||
        !S_ISREG(info->st_mode) || info->st_size != SHOW23_FRONTEND_SIZE) {
        puts("Show 23 preview: skipped FRONTEND.PS4 (expected CUSA35521 01.00 and 9260384 bytes)");
        return NULL;
    }

    const size_t capacity = SHOW23_FRONTEND_SIZE + 1;
    unsigned char *bytes = malloc(capacity);
    if (bytes) {
        size_t size = 0;
        while (size < capacity) {
            ssize_t n = pread(host, bytes + size, capacity - size, (int64_t)size);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) break;
            if (n == 0) {
                if (show23_preview_patch(bytes, size)) {
                    puts("Show 23 preview: applied selected-reward lookup to CUSA35521 01.00 FRONTEND.PS4");
                    const char *playable = getenv("BB_STORYLINES_PLAYABLE");
                    if (playable && playable[0] == '1')
                        puts("Show 23 Storylines: episodes start their game (BB_STORYLINES_PLAYABLE=1)");
                    else if (show23_storylines_patch(bytes, size)) {
                        storylines_note("back");
                        puts("Show 23 Storylines: a video leads back to its story");
                    }
                    else
                        puts("Show 23 Storylines: skipped, the video screen is not the expected one");
                    return bytes;
                }
                break;
            }
            size += (size_t)n;
        }
        free(bytes);
    }
    puts("Show 23 preview: skipped FRONTEND.PS4 (could not verify CUSA35521 01.00 size and SHA-256)");
    return NULL;
}

static __thread int read_broke; /* the last read stopped at an error, not at the end of the file */
static _Atomic(RuntimeSaveWatch) save_watch;
void runtime_file_watch_saves(RuntimeSaveWatch watch) { atomic_store(&save_watch,watch); }
/* The game's own files outside its saves: created ballplayers, settings, lists of what the player has seen. The game
 * reads most of them once, takes default values if that fails, and writes them again later, over the good ones. So the
 * rule of the saves counts here, too: what could not be read stays closed until the next start. What the game makes
 * again by itself is left out: there is nothing of the player's in it. */
static const char *const plain_remade[]={"ARENAUNIFORMS/"};
static int plain_file(const char *guest) {
    if (!guest || strncmp(guest,"/download0/",11)) return 0;
    for (size_t i=0;i<sizeof(plain_remade)/sizeof(*plain_remade);++i)
        if (!strncasecmp(guest+11,plain_remade[i],strlen(plain_remade[i]))) return 0;
    return 1;
}
/* GOOD: the game has read it or made it itself in this session, so what it writes is the player's, not a default.
 * LATE: good, but its last change was refused, because another program held it at that moment.
 * GONE: the game has deleted it. What another program may still hold of it is nothing to protect. */
enum { PLAIN_NEW, PLAIN_GOOD, PLAIN_LATE, PLAIN_GONE, PLAIN_CLOSED };
typedef struct Plain { struct Plain *next; atomic_int state; char path[]; } Plain;
static _Atomic(Plain *) plain_files;
static atomic_int plain_closed;
/* The state of a file; sets it if one is given. Closed stays closed. */
static int plain_state(const char *path,int set) {
    static pthread_mutex_t plain_lock=PTHREAD_MUTEX_INITIALIZER;
    if (set<0 && !atomic_load(&plain_files)) return PLAIN_NEW;
    pthread_mutex_lock(&plain_lock);
    Plain *p=atomic_load(&plain_files);
#ifdef _WIN32
    while (p && strcasecmp(p->path,path)) p=p->next;
#else
    while (p && strcmp(p->path,path)) p=p->next;
#endif
    if (!p && set>=0 && (p=calloc(1,sizeof(*p)+strlen(path)+1))) {
        strcpy(p->path,path);
        p->next=atomic_load(&plain_files);
        atomic_store(&plain_files,p);
    }
    int state=p ? atomic_load(&p->state) : PLAIN_NEW;
    if (p && set>=0 && state!=PLAIN_CLOSED) {
        atomic_store(&p->state,set);
        if (set==PLAIN_CLOSED) atomic_fetch_add(&plain_closed,1);
        state=set;
    }
    pthread_mutex_unlock(&plain_lock);
    return state;
}
static void plain_close(const char *guest,const char *path) {
    if (plain_state(path,-1)>=PLAIN_GONE) return;
    plain_state(path,PLAIN_CLOSED);
    printf("Runtime: %s is there but could NOT be read; it stays closed until the next start\n",guest);
}
/* 1 if there is something at this path whose content can't be had right now. */
static int plain_unreadable(const char *path) {
    HostStat s;
    if (host_stat(path,&s)) return errno==ENOENT ? host_presence(path)<0 : errno!=ENOTDIR;
    if (!S_ISREG(s.st_mode)) return 0;
#ifdef _WIN32
    int h=open(path,O_RDONLY|O_BINARY);
#else
    int h=open(path,O_RDONLY);
#endif
    if (h<0) return errno!=ENOENT;
    char byte;
    int failed=s.st_size>0 && (read(h,&byte,1)!=1 || host_lseek(h,-1,SEEK_END)<0 || read(h,&byte,1)!=1);
    close(h);
    return failed;
}
/* The game keeps some files twice, NAME_<account>_0 and NAME_<account>_1, one save apart. It knows the content if it has seen one of them;
 * only if it could read neither, it would write default values over both. The state of the other one, NEW if there is none. */
static int plain_other(const char *guest) {
    char twin[1024],path[1024];
    const size_t n=strlen(guest);
    if (n<5 || n>=sizeof(twin) || guest[n-2]!='_' || (guest[n-1]!='0' && guest[n-1]!='1')) return PLAIN_NEW;
    size_t account=n-2;
    while (account && isxdigit((unsigned char)guest[account-1])) --account;
    if (account==n-2 || !account || guest[account-1]!='_') return PLAIN_NEW;
    memcpy(twin,guest,n+1);
    twin[n-1]=guest[n-1]=='0' ? '1' : '0';
    return translate(twin,path,sizeof(path)) ? PLAIN_NEW : plain_state(path,-1);
}
static int plain_seen(int state) { return state==PLAIN_GOOD || state==PLAIN_LATE; }
static int save_event(const char *guest,int what) {
    if (plain_file(guest)) {
        char path[1024];
        if (what==SAVE_FILE_ASK && !atomic_load(&plain_closed)) return 0;
        if (translate(guest,path,sizeof(path))) return 0;
        if (what==SAVE_FILE_NOT_READ) plain_close(guest,path);
        return plain_state(path,-1)==PLAIN_CLOSED && !plain_seen(plain_other(guest));
    }
    if (strncmp(guest,"/savedata",9)) return 0;
    RuntimeSaveWatch watch=atomic_load(&save_watch);
    return watch ? watch(guest,what) : 0;
}
/* Asked before a file is emptied, written, deleted or replaced. For a plain file this has to come before it is opened:
 * opening for writing empties it at once, and the game may never have tried to read it. */
static int must_not_change(const char *guest) {
    if (save_event(guest,SAVE_FILE_ASK)) return 1;
    char path[1024];
    if (!plain_file(guest) || translate(guest,path,sizeof(path))) return 0;
    const long long began=host_clock_ms();
    const int state=plain_state(path,-1), other=plain_other(guest);
    if (state==PLAIN_NEW && other==PLAIN_CLOSED) return 1; /* neither seen yet: it may read this one, not write it */
    for (int tries=1;plain_unreadable(path);++tries) {
        /* Refused just before: the game does not wait a second at every change while a backup runs. */
        if (!host_give_up(began,tries,state>=PLAIN_LATE ? 1 : HOST_TRIES)) continue;
        if (state==PLAIN_NEW && !plain_seen(other)) plain_close(guest,path);
        else if (state<PLAIN_LATE) {
            plain_state(path,PLAIN_LATE);
            printf("Runtime: %s can NOT be read right now; this change is not saved\n",guest);
        } else if (state==PLAIN_CLOSED) {
            static atomic_uint lines; /* its other copy was read, so it is open again as soon as it can be read */
            if (atomic_fetch_add(&lines,1)<20) printf("Runtime: %s still can NOT be read; this change is not saved\n",guest);
        }
        return 1;
    }
    if (state==PLAIN_LATE) plain_state(path,PLAIN_GOOD);
    return 0;
}

/* Closing the window waits for what the game is changing in its saves and plain files. Every such change is counted while
 * it runs; a save folder that is open for writing is one change until the game closes it. No lock is involved: closing
 * must not get stuck on a drive that does not answer. */
static atomic_int changes_running,changes_held;
static atomic_llong changes_last;
void runtime_change_begin(void) {
    for (;;) {
        atomic_fetch_add(&changes_running,1);
        if (!atomic_load(&changes_held)) return;
        atomic_fetch_sub(&changes_running,1); /* the process is about to end: nothing new begins */
        usleep(1000);
    }
}
void runtime_change_end(void) {
    atomic_store(&changes_last,host_clock_ms());
    atomic_fetch_sub(&changes_running,1);
}
/* Before the process ends, however it was asked to. Between the steps of one save nothing runs for a moment, so half a
 * second has to pass without a change. 0: nothing was being written, 1: it finished, -1: it did not within the time.
 * Unless it is -1, no change begins any more. meanwhile() keeps the window answering. */
int runtime_finish_writing(unsigned timeout_ms,void (*meanwhile)(void)) {
    const long long began=host_clock_ms();
    for (int waited=0;;waited=1) {
        atomic_store(&changes_held,1);
        /* In this order: a change notes its time before it stops counting. */
        const int running=atomic_load(&changes_running);
        const long long last=atomic_load(&changes_last);
        if (!running && (!last || host_clock_ms()-last>=500)) { save_waiting_finish(1000); return waited; }
        atomic_store(&changes_held,0);
        if (host_clock_ms()-began>=timeout_ms) return -1;
        if (meanwhile) meanwhile();
        usleep(10000);
    }
}
static int guarded(const char *guest) { return guest && (!strncmp(guest,"/savedata",9) || plain_file(guest)); }

/* All operations return >=0 or -(host errno); wrappers adapt the convention. */
static int64_t open_file(const char *guest,int flags,int mode) {
    if (game_path(guest) && (flags & (3|0x8|0x400|0x800))) return -EROFS;
    char path[1024];
    ModView view;
    int e=read_path(guest,path,sizeof(path),&view);
    if (e) return -e;
    /* O_CREAT on a read-only mount opens an existing file for reading, as FreeBSD does (U1
       reads its sound configuration this way); only creating a new file fails. */
    if (game_path(guest) && (flags & 0x200)) {
        HostStat existing;
        if (!view.synthetic && host_stat(path,&existing)) return -EROFS;
        flags&=~0x200;
    }
    HostStat s={0};
    Listing *dir=NULL;
    int host=-1;
    if (view.synthetic) {
        dir=calloc(1,sizeof(*dir));
        if (!dir) return -ENOMEM;
        dir->synthetic=1;
        listing_add(dir,".",1,4);
        listing_add(dir,"..",2,4);
    } else {
#ifdef _WIN32
    /* Windows cannot open a directory as a CRT descriptor: directories are listings only. */
    (void)mode;
    if (!host_stat(path,&s) && S_ISDIR(s.st_mode)) {
        if (flags&3) return -EISDIR;
        if (!(dir=list_view(guest,path,&view))) return -EACCES;
    } else if (flags&0x20000) {
        e=errno==ENOENT ? host_presence(path)<0 ? EACCES : ENOENT : ENOTDIR;
        if (e==ENOENT) { ++missing; printf("Runtime: open(%s) -> not found\n",guest); }
        return -e;
    } else {
        host=open(path,host_flags(flags)&~O_DIRECTORY,_S_IREAD|_S_IWRITE);
        if (host<0) {
            e=errno;
            if (e==ENOENT) { ++missing; printf("Runtime: open(%s) -> not found\n",guest); }
            return -e;
        }
        if (host_fstat(host,&s)) memset(&s,0,sizeof(s));
    }
#else
    host=open(path,host_flags(flags),mode ? mode : 0644);
    if (host<0) {
        e=errno;
        if (e==ENOENT) { ++missing; printf("Runtime: open(%s) -> not found\n",guest); }
        return -e;
    }
    if (!fstat(host,&s) && S_ISDIR(s.st_mode)) dir=list_view(guest,path,&view);
#endif
    }
    if (dir && merge_mod_listing(dir,guest,&view)) { free_listing(dir); if (host>=0) close(host); return -EACCES; }
    unsigned char *frontend = load_show23_frontend(guest, host, &s);
    pthread_mutex_lock(&lock);
    int fd=-1;
    for (int i=3;i<MAX_FILES;++i) if (!files[i].used) { fd=i; break; }
    if (fd<0) {
        pthread_mutex_unlock(&lock);
        if (host>=0) close(host);
        free_listing(dir);
        free(frontend);
        return -EMFILE;
    }
    File *f = &files[fd];
    f->used = 1;
    f->host = host;
    f->dir = dir;
    f->position = 0;
    snprintf(f->path,sizeof(f->path),"%s",guest);
    atomic_store(&f->frontend, frontend);
    f->uniform_path = host >= 0 && (flags & 3) && runtime_show23_is_uniform_cache(guest)
        ? strdup(path) : NULL;
    atomic_store(&f->uniform_written, 0);
    f->in_save = !strncmp(guest,"/savedata",9) || plain_file(guest);
    f->emptied = (flags&0x400)!=0;
    f->not_read = 0;
    f->writes = f->in_save && (flags&3);
    f->failed = 0;
    f->replace = NULL;
    f->seen = 0;
    f->gap = 0;
    ++opens;
    pthread_mutex_unlock(&lock);
    if (audio_trace() && strstr(guest,"sound")) printf("Audio trace: open(%s) -> fd %d, %lld bytes\n",guest,fd,(long long)s.st_size);
    const char *mod_trace=getenv("BB_MOD_TRACE"), *mod_root=getenv("BB_MODS_DIR");
    if (!view.synthetic && mod_trace && mod_trace[0]=='1' && mod_root) {
        char actual[PATH_MAX],root[PATH_MAX];
        static unsigned traced;
        if (realpath(path,actual) && realpath(mod_root,root)) {
            size_t n=strlen(root);
            if (!strncmp(actual,root,n) && (actual[n]=='/' || actual[n]=='\\') &&
                __atomic_fetch_add(&traced,1,__ATOMIC_RELAXED)<32)
                printf("Mods: open %s -> %s\n",guest,actual);
        }
    }
    return fd;
}
static int changes(int fd) { return fd>=3 && fd<MAX_FILES && files[fd].used && files[fd].writes; }
static int64_t close_now(int fd) {
    if (fd>=0 && fd<3) return 0;
    if (fd>=3 && fd<MAX_FILES && files[fd].used && files[fd].in_save && files[fd].gap>0) save_event(files[fd].path,SAVE_FILE_NOT_READ);
    pthread_mutex_lock(&lock);
    File *f=get(fd);
    if (!f) { pthread_mutex_unlock(&lock); return -EBADF; }
    char plain[sizeof(f->path)],guest[sizeof(f->path)],path[1024];
    SaveReplace *replace=f->replace;
    const int h=f->host, failed=f->failed;
    HostStat about;
    const int whole=h>=0 && f->seen>0 && !f->writes && !f->gap && !host_fstat(h,&about) && about.st_size<=f->seen;
    strcpy(guest,f->path);
    HostStat s; /* an empty one says nothing about what was in it */
    snprintf(plain,sizeof(plain),"%s",f->host>=0 && f->in_save && !f->not_read && !host_fstat(f->host,&s) && s.st_size ? f->path : "");
    if (f->host>=0 && !replace && !close(f->host) && f->uniform_path && atomic_load(&f->uniform_written))
        runtime_show23_stamp_uniform_cache(f->uniform_path);
    free(f->uniform_path);
    free_listing(f->dir);
    free(atomic_exchange(&f->frontend, NULL));
    f->used = 0;
    pthread_mutex_unlock(&lock);
    const int end=replace ? save_replace_end(replace,h,failed) : 0; /* can wait: no other file waits with it */
    if (end) printf(end>0 ? "Runtime: another program holds %s; the new one is complete and is put in place later\n"
                          : "Runtime: %s could NOT be saved; the old one stays\n",guest);
    if (replace) save_event(guest,end<0 ? SAVE_FILE_FAILED : SAVE_FILE_SAVED);
    if (whole && !plain_file(guest)) save_event(guest,SAVE_FILE_READ);
    /* Read or made by the game without an error. */
    if (plain_file(plain) && !translate(plain,path,sizeof(path)) && (plain_state(path,-1)==PLAIN_NEW || plain_state(path,-1)==PLAIN_GONE)) plain_state(path,PLAIN_GOOD);
    return 0;
}
static int64_t do_close(int fd) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=close_now(fd);
    if (counted) runtime_change_end();
    return result;
}
static int host_fd(int fd) {
    if (fd>=0 && fd<3) return fd;
    File *f=get(fd);
    return f ? f->host : -1;
}
#ifdef _WIN32
/* The CRT reads and writes at most INT_MAX bytes per call. */
static ssize_t host_read(int h,void *buffer,uint64_t size) { return read(h,buffer,(unsigned)(size>0x7ffff000 ? 0x7ffff000 : size)); }
static ssize_t host_write(int h,const void *buffer,uint64_t size) { return write(h,buffer,(unsigned)(size>0x7ffff000 ? 0x7ffff000 : size)); }
#else
#define host_read read
#define host_write write
#endif
/* Pages of the destination may be write-protected for GPU tracking: the kernel's copy then
 * fails with EFAULT instead of faulting to our handler. A user-mode write to each page first
 * goes through the handler, which unprotects it (and records the upcoming write). */
#ifdef _WIN32
static void touch_for_write(void *buffer,uint64_t size) {
    if (!size) return;
    uintptr_t p=(uintptr_t)buffer & ~(uintptr_t)4095, end=(uintptr_t)buffer+size;
    for (; p<end; p+=4096) {
        volatile unsigned char *b=(volatile unsigned char *)(p<(uintptr_t)buffer ? (uintptr_t)buffer : p);
        *b=*b;
    }
}
#endif
/* The GPU side can write-protect a destination page again between touch_for_write and the read;
 * the host then stops short (Windows: no error, fewer bytes) and a short read the guest takes as
 * complete loses data (U2's script module: 16384 of 392775 bytes, issue #101; streamed level
 * data). Files are read until the request is done or the file ends, touching the rest again.
 * offset -1: at the file position. */
#ifndef _WIN32
/* Linux: the kernel never raises the guest-page fault for a read() into a protected page, it
 * returns EFAULT or stops short, so the retries below could still end with part of the data
 * (iSubMesh < m_numSubMeshInstances on the train-wreck level). The file is read into a
 * per-thread host buffer and copied in user space: a protected guest page faults in memcpy like
 * any guest write and the handler unprotects it. */
#define BOUNCE_SIZE (4u<<20)
static ssize_t read_full(int h,void *buffer,uint64_t size,int64_t offset) {
    static __thread unsigned char *bounce;
    if (!bounce && !(bounce=malloc(BOUNCE_SIZE))) return -1;
    unsigned char *at=buffer;
    uint64_t done=0;
    while (done<size) {
        size_t want=size-done>BOUNCE_SIZE ? BOUNCE_SIZE : (size_t)(size-done);
        ssize_t n=offset<0 ? read(h,bounce,want) : pread(h,bounce,want,offset+(int64_t)done);
        if (n<0 && errno==EINTR) continue;
        if (n<0) { read_broke=1; if (done) break; return -1; }
        if (n==0) break;
        memcpy(at+done,bounce,(size_t)n);
        done+=(uint64_t)n;
        if (h<3) break;
    }
    return (ssize_t)done;
}
#else
static ssize_t read_full(int h,void *buffer,uint64_t size,int64_t offset) {
    unsigned char *at=buffer;
    uint64_t done=0;
    int retries=0;
    while (done<size) {
        touch_for_write(at+done,size-done);
        ssize_t n=offset<0 ? host_read(h,at+done,size-done) : pread(h,at+done,size-done,offset+(int64_t)done);
        if (n>0) { done+=(uint64_t)n; retries=0; if (h<3) break; continue; }
        if (n==0) break;
        if (++retries>8) { read_broke=1; if (done) break; return -1; }
    }
    return (ssize_t)done;
}
#endif
/* Only the patched asset takes the file table lock. It serializes sequential
 * reads with seeks and keeps the snapshot alive while copying into guest memory. */
/* A read that fails, or that breaks off although the file goes on, leaves the game without the content. A read that ends
 * where the file ends is no miss, even if the file has grown since. A plain file is closed at once. A save: the game tries the
 * same read again without a pause and goes on when the lock is gone (seen 2026-12-26): then it has everything. So this
 * only remembers the gap, and what counts is whether it is still there when the file is closed. A game that got its
 * default values instead writes them later, never through this file. */
static void save_check(File *f, int h, ssize_t n, int64_t offset) {
    const int broke = n < 0 || read_broke, error = errno;
    HostStat s;
    if (n > 0) {
        const int64_t upto = offset >= 0 ? offset + n : host_lseek(h, 0, SEEK_CUR);
        if (upto - n <= f->seen && upto > f->seen) f->seen = upto;
    }
    if (f->gap < 0 || (!f->gap && !broke)) return;
    if (plain_file(f->path)) {
        f->not_read = 1;
        save_event(f->path, SAVE_FILE_NOT_READ);
        errno = error;
        return;
    }
    const int64_t end = offset >= 0 ? offset + (n > 0 ? n : 0) : host_lseek(h, 0, SEEK_CUR), start = end - (n > 0 ? n : 0);
    const int known = end >= 0 && !host_fstat(h, &s);
    if (f->gap && start < f->gap && end >= f->gap) f->gap = end + 1;
    if (broke) {
        if (!f->gap) {
            printf("Runtime: %s can NOT be read right now\n", f->path);
            f->gap_size = known ? s.st_size : INT64_MAX;
        }
        if (!f->gap || end + 1 < f->gap) f->gap = end < 0 ? 1 : end + 1;
    } else if (f->gap && known && f->gap > s.st_size && f->gap > f->gap_size) { /* not one somebody has emptied meanwhile */
        f->gap = 0;
        printf("Runtime: %s was read after all\n", f->path);
    }
    errno = error;
}
/* Is something missing of a file that is open in this save? mark: the game leaves it, and the next save can get its place. */
static int save_gap(const char *guest, int mark) {
    if (strncmp(guest, "/savedata", 9)) return 0; /* a plain file has nothing to do with the others in its folder */
    const char *slash = strchr(guest + 1, '/');
    const size_t n = slash ? (size_t)(slash - guest) : strlen(guest);
    int gap = 0;
    pthread_mutex_lock(&lock);
    for (int fd = 3; fd < MAX_FILES; ++fd) {
        File *f = &files[fd];
        if (!f->used || !f->in_save || f->gap <= 0 || strncmp(f->path, guest, n) || f->path[n] != '/') continue;
        gap = 1;
        if (mark) f->gap = -1;
    }
    pthread_mutex_unlock(&lock);
    return gap;
}
int runtime_file_gap(const char *guest) { return save_gap(guest, 1); }
/* May this save be changed? Not while it is closed, and not until everything of it that failed was read after all. */
static int save_refuses(const char *guest) { return save_gap(guest,0) || save_event(guest,SAVE_FILE_ASK); }
static ssize_t read_file(int fd, void *buffer, uint64_t size, int64_t offset) {
    if (fd >= 3 && fd < MAX_FILES && atomic_load(&files[fd].frontend)) {
        pthread_mutex_lock(&lock);
        File *f = get(fd);
        unsigned char *bytes = f ? atomic_load(&f->frontend) : NULL;
        if (bytes) {
            int sequential = offset < 0;
            if (sequential) offset = host_lseek(f->host, 0, SEEK_CUR);
            ssize_t count = 0;
            if (offset < 0) {
                count = -1;
            } else if (size && offset < SHOW23_FRONTEND_SIZE) {
                uint64_t remaining = SHOW23_FRONTEND_SIZE - (uint64_t)offset;
                count = (ssize_t)(size < remaining ? size : remaining);
                if (sequential && host_lseek(f->host, count, SEEK_CUR) < 0)
                    count = -1;
                else
                    memcpy(buffer, bytes + offset, (size_t)count);
            }
            pthread_mutex_unlock(&lock);
            return count;
        }
        pthread_mutex_unlock(&lock);
    }
    int h = host_fd(fd);
    if (h < 0) { errno = EBADF; return -1; }
    read_broke = 0;
    const ssize_t n = read_full(h, buffer, size, offset);
    if (fd >= 3 && fd < MAX_FILES && files[fd].in_save) save_check(&files[fd], h, n, offset);
    return n;
}
static int save_replaces(const char *guest,int flags) {
    return (flags&3) && (flags&0x400) && !strncmp(guest,"/savedata",9) && save_replace_on();
}
/* The game empties a file of a save to write it anew. It gets a new one beside it; closing puts that in place. */
static int64_t open_beside(const char *guest,int flags,int mode) {
    char path[1024],beside[1100];
    SaveReplace *replace=NULL;
    int e=translate(guest,path,sizeof(path));
    if (!e) e=save_replace_begin(path,flags,&replace);
    if (e) return -e;
    snprintf(beside,sizeof(beside),"%s%s",guest,replace->temp+strlen(path));
    int64_t fd=open_file(beside,(flags|0x200)&~0x800,mode);
    if (fd<0) { free(replace); return fd; }
    pthread_mutex_lock(&lock);
    files[fd].replace=replace;
    snprintf(files[fd].path,sizeof(files[fd].path),"%s",guest);
    pthread_mutex_unlock(&lock);
    return fd;
}
/* Windows calls a file without access "not found"; the game would take it for a new one. */
static int64_t open_seen(const char *guest,int flags,int mode) {
    int64_t fd=save_replaces(guest,flags) ? open_beside(guest,flags,mode) : open_file(guest,flags,mode);
    char path[1024];
    return fd==-ENOENT && plain_file(guest) && !translate(guest,path,sizeof(path)) && host_presence(path)<0 ? -EACCES : fd;
}
static int64_t open_guarded(const char *guest,int flags,int mode) {
    /* With a gap only emptying is refused here. A refused reading would leave no trace: the gap closes, and the game goes on
     * without this file. Writing is refused where it happens. */
    if ((flags&0x400) && save_gap(guest,0)) return -EACCES;
    if (flags&(3|0x400) ? must_not_change(guest) : save_event(guest,SAVE_FILE_ASK)) return -EACCES;
    int64_t fd=open_seen(guest,flags,mode);
    /* Not there is an answer, too. Anything else means that the game does not get to see the content, unless it only
     * wants to write. Another program often holds a file for a moment only, against reading or only against writing. */
    const long long began=host_clock_ms();
    for (int tries=1;fd<0 && fd!=-ENOENT;++tries) {
        int64_t readable=(flags&3)!=1 && flags&(3|0x200|0x400) ? open_seen(guest,0,0) : fd;
        if (readable>=0) { files[readable].not_read=1; do_close((int)readable); }
        const int missed=readable<0 && (flags&3)!=1; /* otherwise it can be read, only not written */
        if (!missed && (fd!=-EACCES || plain_file(guest))) break; /* the game may write a plain file while it draws: no wait */
        if (host_give_up(began,tries,HOST_TRIES)) { save_event(guest,missed ? SAVE_FILE_NOT_READ : SAVE_FILE_HELD); break; }
        fd=open_seen(guest,flags,mode);
    }
    return fd;
}
static int64_t do_open(const char *guest,int flags,int mode) {
    if (!guarded(guest) || (plain_file(guest) && flags&0x20000)) return open_file(guest,flags,mode);
    if (!(flags&(3|0x200|0x400))) return open_guarded(guest,flags,mode);
    runtime_change_begin(); /* before it is opened: that empties it already */
    const int64_t fd=open_guarded(guest,flags,mode);
    if (fd<0 && save_replaces(guest,flags)) { save_event(guest,SAVE_FILE_NOT_WRITTEN); save_event(guest,SAVE_FILE_FAILED); }
    runtime_change_end();
    return fd;
}
/* A file that was open for writing before a read of its save failed. One the game has emptied is finished all the same. */
static int save_closed(int fd) {
    return fd>=3 && fd<MAX_FILES && files[fd].in_save && files[fd].used && !files[fd].emptied && (files[fd].gap || save_refuses(files[fd].path));
}
static int64_t do_read(int fd,void *buffer,uint64_t size) {
    ssize_t n=read_file(fd,buffer,size,-1);
    if (n<0) { if (audio_trace()) printf("Audio trace: read(fd %d, %llu) failed, errno %d\n",fd,(unsigned long long)size,errno); return -errno; }
    trace_bank_read(fd,size,-1,n);
    __atomic_add_fetch(&reads,1,__ATOMIC_RELAXED); __atomic_add_fetch(&bytes_read,(uint64_t)n,__ATOMIC_RELAXED);
    return n;
}
static int64_t do_pread(int fd,void *buffer,uint64_t size,int64_t offset) {
    ssize_t n=read_file(fd,buffer,size,offset);
    if (n<0) { if (audio_trace()) printf("Audio trace: pread(fd %d, %llu @%lld) failed, errno %d\n",fd,(unsigned long long)size,(long long)offset,errno); return -errno; }
    trace_bank_read(fd,size,offset,n);
    __atomic_add_fetch(&reads,1,__ATOMIC_RELAXED); __atomic_add_fetch(&bytes_read,(uint64_t)n,__ATOMIC_RELAXED);
    return n;
}
/* While it saves, the game gives up only when the disk is full. After any other error at the first write it tries the
 * same write again without end, and that save stays open. So we try for as long as a player may wait, and only then
 * tell it that the disk is full. */
#ifndef SAVE_WRITE_MS
#define SAVE_WRITE_MS 10000
#endif
static int of_save(int fd) { return fd>=3 && fd<MAX_FILES && files[fd].in_save && !strncmp(files[fd].path,"/savedata",9); }
/* A new file with a part missing must not take the place of the old one. */
static int64_t save_written(int fd,int64_t n,uint64_t size) {
    if (files[fd].replace && (n<0 || (uint64_t)n<size)) { files[fd].failed=1; save_event(files[fd].path,SAVE_FILE_FAILED); }
    return n;
}
static int64_t write_all(int fd,int h,const void *buffer,uint64_t size,int64_t offset) {
    ssize_t n=offset<0 ? host_write(h,buffer,size) : pwrite(h,buffer,size,offset);
    if (n>=0) return save_written(fd,n,size);
    int error=errno;
    if (!of_save(fd)) return -error;
    for (const long long began=host_clock_ms();error!=ENOSPC && host_clock_ms()-began<SAVE_WRITE_MS;) {
        usleep(50000);
        if (host_fd(fd)!=h) return -ENOSPC; /* closed meanwhile: the number may belong to another file */
        n=offset<0 ? host_write(h,buffer,size) : pwrite(h,buffer,size,offset);
        if (n>=0) return save_written(fd,n,size);
        error=errno;
    }
    if (error!=ENOSPC) printf("Runtime: a save can NOT be written (error %d); the game is told that the disk is full\n",error);
    save_event(files[fd].path,SAVE_FILE_NOT_WRITTEN);
    return save_written(fd,-ENOSPC,size);
}
static int64_t write_now(int fd,const void *buffer,uint64_t size) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    if (save_closed(fd)) return of_save(fd) ? -ENOSPC : -EACCES;
    int64_t n=write_all(fd,h,buffer,size,-1);
    if (n<0) return n;
    File *f=get(fd);
    if (n>0 && f && f->uniform_path) atomic_store(&f->uniform_written, 1);
    __atomic_add_fetch(&writes,1,__ATOMIC_RELAXED);
    return n;
}
static int64_t do_write(int fd,const void *buffer,uint64_t size) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=write_now(fd,buffer,size);
    if (counted) runtime_change_end();
    return result;
}
static int64_t pwrite_now(int fd,const void *buffer,uint64_t size,int64_t offset) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    if (save_closed(fd)) return of_save(fd) ? -ENOSPC : -EACCES;
    if (offset<0) return -EINVAL;
    int64_t n=write_all(fd,h,buffer,size,offset);
    File *f=get(fd);
    if (n>0 && f && f->uniform_path) atomic_store(&f->uniform_written, 1);
    return n;
}
static int64_t do_pwrite(int fd,const void *buffer,uint64_t size,int64_t offset) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=pwrite_now(fd,buffer,size,offset);
    if (counted) runtime_change_end();
    return result;
}
static int64_t do_lseek(int fd,int64_t offset,int whence) {
    File *f=get(fd);
    if (!f) return -EBADF;
    if (whence<0 || whence>2) return -EINVAL;
    if (atomic_load(&f->frontend)) {
        pthread_mutex_lock(&lock);
        f = get(fd);
        int64_t result = f ? host_lseek(f->host, offset, whence) : -1;
        int error = f ? errno : EBADF;
        pthread_mutex_unlock(&lock);
        return result < 0 ? -error : result;
    }
    if (f->dir) {
        /* Directory offsets are entry indices for getdirentries. */
        if (whence==0 && offset>=0) { f->position=(size_t)offset; return offset; }
        return -EINVAL;
    }
    if (f->host<0) return -EBADF;
    int64_t r=host_lseek(f->host,offset,whence);
    return r<0 ? -errno : r;
}
static int64_t do_fstat(int fd,GuestStat *out) {
    File *file=get(fd);
    if (file && file->dir && file->dir->synthetic) {
        if (!out) return -EFAULT;
        synthetic_stat(out);
        return 0;
    }
    int h=host_fd(fd);
    HostStat s;
#ifdef _WIN32
    if (h<0) { /* directory: a listing only, stat the path it was opened with */
        File *f=get(fd); char path[1024];
        if (!f || !f->dir) return -EBADF;
        if (!out) return -EFAULT;
        ModView view;
        if (read_path(f->path,path,sizeof(path),&view) || host_stat(path,&s)) return -EBADF;
        convert_stat(&s,out); return 0;
    }
#else
    if (h<0) return -EBADF;
#endif
    if (!out) return -EFAULT;
    if (host_fstat(h,&s)) return -errno;
    convert_stat(&s,out); return 0;
}
static int64_t do_stat(const char *guest,GuestStat *out) {
    char path[1024]; HostStat s;
    ModView view;
    int e=read_path(guest,path,sizeof(path),&view);
    if (e) return -e;
    if (!out) return -EFAULT;
    if (view.synthetic) { synthetic_stat(out); return 0; }
    if (host_stat(path,&s)) {
        /* Windows calls a file without access "not found"; the game would take it for a new one. */
        e=errno;
        return e==ENOENT && host_presence(path)<0 ? -EACCES : -e;
    }
    convert_stat(&s,out); return 0;
}
static int64_t do_getdents(int fd,char *buffer,uint64_t size,int64_t *basep) {
    pthread_mutex_lock(&lock);
    File *f=get(fd);
    int64_t result=0;
    if (!f) result=-EBADF;
    else if (!f->dir) result=-EINVAL;
    else if (!buffer) result=-EFAULT;
    else if (size<512) result=-EINVAL;
    else {
        if (basep) *basep=(int64_t)f->position;
        uint64_t written=0;
        while (f->position<f->dir->count) {
            const char *name=f->dir->names+f->dir->offsets[f->position];
            size_t n=strlen(name); if (n>255) n=255;
            uint16_t reclen=(uint16_t)((8+n+1+7)&~(size_t)7);
            if (written+reclen>size) break;
            char *p=buffer+written;
            memset(p,0,reclen);
            uint32_t ino=(uint32_t)f->position+1;
            memcpy(p,&ino,4); memcpy(p+4,&reclen,2);
            p[6]=(char)f->dir->types[f->position]; p[7]=(char)n;
            memcpy(p+8,name,n);
            written+=reclen; ++f->position;
        }
        result=(int64_t)written;
    }
    pthread_mutex_unlock(&lock);
    return result;
}
static int64_t path_op_now(const char *guest,int op,int mode) {
    if (game_path(guest)) return -EROFS;
    char path[1024];
    int e=translate(guest,path,sizeof(path));
    if (e) return -e;
    if (op && (save_gap(guest,0) || must_not_change(guest))) return -EACCES;
    int r= op==0 ? mkdir(path,mode ? mode : 0755) : op==1 ? rmdir(path) : unlink(path);
    int error=r ? errno : 0;
    if (op==2 && !error && plain_file(guest)) plain_state(path,PLAIN_GONE);
    if (op && !strncmp(guest,"/savedata",9)) {
        static atomic_uint lines;
        if (atomic_fetch_add(&lines,1)<100)
            printf("Runtime: the game deletes %s in a save: %s\n",guest,error ? strerror(error) : "done");
    }
    return -error;
}
static int64_t path_op(const char *guest,int op,int mode) {
    if (!guarded(guest)) return path_op_now(guest,op,mode);
    runtime_change_begin();
    const int64_t result=path_op_now(guest,op,mode);
    runtime_change_end();
    return result;
}
static int64_t rename_now(const char *from,const char *to) {
    if (game_path(from) || game_path(to)) return -EROFS;
    if (save_gap(from,0) || save_gap(to,0) || must_not_change(from) || must_not_change(to)) return -EACCES;
    char a[1024],b[1024];
    int e=translate(from,a,sizeof(a));
    if (!e) e=translate(to,b,sizeof(b));
    if (e) return -e;
#ifdef _WIN32
    /* POSIX rename replaces an existing target; the CRT's fails. */
    const int error=MoveFileExA(a,b,MOVEFILE_REPLACE_EXISTING) ? 0 : compat_errno_from_win32(GetLastError());
#else
    const int error=rename(a,b) ? errno : 0;
#endif
    if (!error && plain_file(from)) plain_state(a,PLAIN_GONE);
    if (!error && plain_file(to)) plain_state(b,PLAIN_GOOD);
    return -error;
}
static int64_t do_rename(const char *from,const char *to) {
    if (!(guarded(from) || guarded(to))) return rename_now(from,to);
    runtime_change_begin();
    const int64_t result=rename_now(from,to);
    runtime_change_end();
    return result;
}
static int64_t ftruncate_now(int fd,int64_t length) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    if (save_closed(fd)) return -EACCES;
#ifdef _WIN32
    return _chsize_s(h,length) ? -errno : 0;
#else
    return ftruncate(h,length) ? -errno : 0;
#endif
}
static int64_t do_ftruncate(int fd,int64_t length) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=ftruncate_now(fd,length);
    if (counted) runtime_change_end();
    return result;
}
static int64_t truncate_now(const char *guest,int64_t length) {
    if (game_path(guest)) return -EROFS;
    if (save_gap(guest,0) || must_not_change(guest)) return -EACCES;
    char path[1024];
    int e=translate(guest,path,sizeof(path));
    if (e) return -e;
#ifdef _WIN32
    int h=open(path,O_RDWR|O_BINARY);
    if (h<0) return -errno;
    int r=_chsize_s(h,length) ? -errno : 0;
    close(h);
    return r;
#else
    return truncate(path,length) ? -errno : 0;
#endif
}
static int64_t do_truncate(const char *guest,int64_t length) {
    if (!guarded(guest)) return truncate_now(guest,length);
    runtime_change_begin();
    const int64_t result=truncate_now(guest,length);
    runtime_change_end();
    return result;
}
static int64_t do_fsync(int fd) { int h=host_fd(fd); if (h<0) return -EBADF; return fsync(h) ? -errno : 0; }
static int64_t do_access(const char *guest,int mode) {
    char path[1024];
    ModView view;
    int e=read_path(guest,path,sizeof(path),&view);
    if (e) return -e;
    if (view.active && (mode&2)) return -EROFS;
    if (view.synthetic) return 0;
#ifdef _WIN32
    return access(path,mode&6) ? -errno : 0; /* X_OK is invalid for the CRT */
#else
    return access(path,mode&7) ? -errno : 0;
#endif
}

/* Convention adapters: sceKernel* -> Orbis error codes, POSIX -> -1 + errno. */
static int64_t sce(int64_t r) { return r<0 ? ERR(runtime_guest_errno((int)-r)) : r; }
static int64_t posix(int64_t r) { if (r<0) { *runtime_errno()=runtime_guest_errno((int)-r); return -1; } return r; }
#define PAIR(name,params,args) \
    static ABI int64_t sce_##name params { return sce(do_##name args); } \
    static ABI int64_t posix_##name params { return posix(do_##name args); }
PAIR(open,(const char *p,int f,int m),(p,f,m))
PAIR(close,(int fd),(fd))
PAIR(read,(int fd,void *b,uint64_t n),(fd,b,n))
PAIR(pread,(int fd,void *b,uint64_t n,int64_t o),(fd,b,n,o))
PAIR(write,(int fd,const void *b,uint64_t n),(fd,b,n))
PAIR(pwrite,(int fd,const void *b,uint64_t n,int64_t o),(fd,b,n,o))
PAIR(lseek,(int fd,int64_t o,int w),(fd,o,w))
PAIR(fstat,(int fd,GuestStat *s),(fd,s))
PAIR(stat,(const char *p,GuestStat *s),(p,s))
PAIR(getdents,(int fd,char *b,uint64_t n,int64_t *base),(fd,b,n,base))
PAIR(rename,(const char *a,const char *b),(a,b))
PAIR(ftruncate,(int fd,int64_t l),(fd,l))
PAIR(truncate,(const char *p,int64_t l),(p,l))
PAIR(fsync,(int fd),(fd))
static ABI int64_t posix_access(const char *p,int m) { return posix(do_access(p,m)); }
static ABI int64_t sce_mkdir(const char *p,int m) { return sce(path_op(p,0,m)); }
static ABI int64_t posix_mkdir(const char *p,int m) { return posix(path_op(p,0,m)); }
static ABI int64_t sce_rmdir(const char *p) { return sce(path_op(p,1,0)); }
static ABI int64_t posix_rmdir(const char *p) { return posix(path_op(p,1,0)); }
static ABI int64_t sce_unlink(const char *p) { return sce(path_op(p,2,0)); }
static ABI int64_t posix_unlink(const char *p) { return posix(path_op(p,2,0)); }
static ABI int32_t sce_check_reachability(const char *p) {
    GuestStat s; return (int32_t)sce(do_stat(p,&s));
}
/* Access/modification times are left to the host file system; the path must exist. */
static ABI int32_t sce_utimes(const char *p,const void *times) {
    (void)times; GuestStat s; return (int32_t)sce(do_stat(p,&s));
}

/* MLB The Show 24. fcntl: descriptor and status flags are not kept per file (the host file
 * carries its own); F_GETFD/F_GETFL report none, the setters succeed. */
static int64_t do_fcntl(int fd,int command,int64_t argument) {
    (void)argument;
    if (host_fd(fd)<0) return -EBADF;
    switch (command) {
    case 1: case 3: return 0;         /* F_GETFD, F_GETFL */
    case 2: case 4: return 0;         /* F_SETFD, F_SETFL */
    default: return -EINVAL;
    }
}
static ABI int64_t sce_fcntl(int fd,int command,int64_t argument) { return sce(do_fcntl(fd,command,argument)); }
static ABI int64_t posix_fcntl(int fd,int command,int64_t argument) { return posix(do_fcntl(fd,command,argument)); }
typedef struct { void *base; uint64_t length; } GuestIovec;
static ABI int64_t sce_pwritev(int fd,const GuestIovec *iov,int count,int64_t offset) {
    if (!iov || count<0) return ERR(22);
    int64_t total=0;
    for (int i=0;i<count;++i) {
        int64_t r=do_pwrite(fd,iov[i].base,iov[i].length,offset+total);
        if (r<0) return total ? total : sce(r);
        total+=r;
        if ((uint64_t)r<iov[i].length) break;
    }
    return total;
}
static ABI int64_t sce_getdents_plain(int fd,char *buffer,uint64_t size) { return sce(do_getdents(fd,buffer,size,NULL)); }
/* Host files have no POSIX permission bits that matter here; the path must exist. */
static ABI int32_t sce_chmod(const char *p,int mode) { (void)mode; GuestStat s; return (int32_t)sce(do_stat(p,&s)); }
/* Lightweight file system (preallocated block files): plain files on the host. Allocation, trimming
 * and attributes need nothing; writes and seeks are the ordinary ones. */
static ABI int64_t lwfs_ok(int fd) { return host_fd(fd)<0 ? ERR(9) : 0; }
static ABI int64_t lwfs_write(int fd,const void *b,uint64_t n) { return sce(do_write(fd,b,n)); }
static ABI int64_t lwfs_lseek(int fd,int64_t o,int w) { return sce(do_lseek(fd,o,w)); }

static const RuntimeExport exports[]={
    {"sceKernelFcntl",sce_fcntl}, {"fcntl",posix_fcntl}, {"sceKernelPwritev",sce_pwritev},
    {"sceKernelGetdents",sce_getdents_plain}, {"sceKernelChmod",sce_chmod},
    {"sceKernelLwfsAllocateBlock",lwfs_ok}, {"sceKernelLwfsTrimBlock",lwfs_ok},
    {"sceKernelLwfsSetAttribute",lwfs_ok}, {"sceKernelLwfsWrite",lwfs_write},
    {"sceKernelLwfsLseek",lwfs_lseek},
    {"sceKernelOpen",sce_open}, {"open",posix_open}, {"_open",posix_open},
    {"sceKernelClose",sce_close}, {"close",posix_close}, {"_close",posix_close},
    {"sceKernelRead",sce_read}, {"read",posix_read}, {"_read",posix_read},
    {"sceKernelPread",sce_pread}, {"pread",posix_pread},
    {"sceKernelWrite",sce_write}, {"write",posix_write}, {"_write",posix_write},
    {"sceKernelPwrite",sce_pwrite}, {"pwrite",posix_pwrite},
    {"sceKernelLseek",sce_lseek}, {"lseek",posix_lseek},
    {"sceKernelFstat",sce_fstat}, {"fstat",posix_fstat},
    {"sceKernelStat",sce_stat}, {"stat",posix_stat},
    {"sceKernelGetdirentries",sce_getdents}, {"getdirentries",posix_getdents},
    {"sceKernelRename",sce_rename}, {"rename",posix_rename},
    {"sceKernelFtruncate",sce_ftruncate}, {"ftruncate",posix_ftruncate},
    {"sceKernelTruncate",sce_truncate}, {"truncate",posix_truncate},
    {"sceKernelFsync",sce_fsync}, {"fsync",posix_fsync},
    {"access",posix_access}, {"sceKernelCheckReachability",sce_check_reachability},
    {"sceKernelMkdir",sce_mkdir}, {"mkdir",posix_mkdir},
    {"sceKernelRmdir",sce_rmdir}, {"rmdir",posix_rmdir},
    {"sceKernelUnlink",sce_unlink}, {"unlink",posix_unlink}, {"sceKernelUtimes",sce_utimes},
};
uintptr_t runtime_file_resolve(const char *name) { return RUNTIME_LOOKUP(exports,name); }
/* Host-side helpers for other modules (e.g. SaveData, Fios). */
int64_t runtime_file_open(const char *p,int f,int m) { return do_open(p,f,m); }
int64_t runtime_file_close(int fd) { return do_close(fd); }
int64_t runtime_file_read(int fd,void *b,uint64_t n) { return do_read(fd,b,n); }
int64_t runtime_file_pread(int fd,void *b,uint64_t n,int64_t o) { return do_pread(fd,b,n,o); }
int64_t runtime_file_write(int fd,const void *b,uint64_t n) { return do_write(fd,b,n); }
int64_t runtime_file_lseek(int fd,int64_t o,int w) { return do_lseek(fd,o,w); }
int64_t runtime_file_stat(const char *p,void *s) { return do_stat(p,s); }
int64_t runtime_file_fstat(int fd,void *s) { return do_fstat(fd,s); }
int64_t runtime_file_getdents(int fd,char *b,uint64_t n,int64_t *base) { return do_getdents(fd,b,n,base); }
int runtime_file_translate(const char *guest,char *out,size_t size) { return translate(guest,out,size); }
void runtime_file_report(void) {
    printf("Runtime: files opened=%zu, reads=%zu (%llu bytes), writes=%zu, not found=%zu\n",
           opens,reads,(unsigned long long)bytes_read,writes,missing);
}

