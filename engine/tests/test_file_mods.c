/* Exercise the manifest through actual guest file operations. */
#include "../src/runtime_file.c"
#include <assert.h>
static int32_t guest_errno;
int32_t *runtime_errno(void) { return &guest_errno; }
int32_t runtime_guest_errno(int e) { return e; }
uintptr_t runtime_lookup(const RuntimeExport *table,size_t n,const char *name) {
    for (size_t i=0;i<n;++i) if (!strcmp(table[i].name,name)) return (uintptr_t)table[i].function;
    return 0;
}
static void write_file(const char *path,const char *data) {
    FILE *f=fopen(path,"wb");
    assert(f && fputs(data,f)>=0 && !fclose(f));
}
static void manifest(const char *records) {
    write_file("mods/.manifest",records);
#ifdef _WIN32
    assert(!_putenv("BB_MODS_MANIFEST=mods/.manifest"));
#else
    assert(!setenv("BB_MODS_MANIFEST","mods/.manifest",1));
#endif
    runtime_file_configure("game","user");
}
static void expect_file(const char *guest,const char *expected) {
    GuestStat stat;
    assert(!do_stat(guest,&stat) && stat.size==(int64_t)strlen(expected));
    int fd=(int)do_open(guest,0,0);
    assert(fd>=3);
    char bytes[64]={0};
    assert(do_read(fd,bytes,sizeof(bytes)-1)==(int64_t)strlen(expected));
    assert(!strcmp(bytes,expected) && !do_close(fd));
}
static void expect_directory(const char *guest,const char **names,const unsigned char *types,size_t count) {
    int fd=(int)do_open(guest,0x20000,0);
    GuestStat stat;
    assert(fd>=3 && !do_fstat(fd,&stat) && (stat.mode&0170000)==0040000);
    char entries[1024];
    int64_t bytes=do_getdents(fd,entries,sizeof(entries),NULL);
    assert(bytes>0);
    unsigned found=0;
    for (int64_t offset=0;offset<bytes;) {
        uint16_t length;
        memcpy(&length,entries+offset+4,2);
        assert(length>8 && offset+length<=bytes);
        const char *name=entries+offset+8;
        if (strcmp(name,".") && strcmp(name,"..")) {
            size_t i=0;
            while (i<count && strcasecmp(name,names[i])) ++i;
            assert(i<count && !(found&(1u<<i)) && (unsigned char)entries[offset+6]==types[i]);
            found|=1u<<i;
        }
        offset+=length;
    }
    assert(found==(1u<<count)-1 && !do_close(fd));
}
static void clear_manifest(void) {
#ifdef _WIN32
    assert(!_putenv("BB_MODS_MANIFEST="));
#else
    assert(!unsetenv("BB_MODS_MANIFEST"));
#endif
    runtime_file_configure("game","user");
}

static void update_path(const char *json,const char *expected) {
    char out[64]="";
    const bool found=show23_update_path(json,strlen(json),out,sizeof(out));
    assert(found==(expected!=NULL) && (!expected || !strcmp(out,expected)));
}

/* The finished Storylines videos of the player's update stand in for the disc's, and nothing else does. */
static void storylines_videos(void) {
    update_path("{\"base\":{\"path\":\"B\"},\"update\":{\"version\":\"1.21\",\"path\":\"D:\\\\My \\\"Games\\\"\\\\u\"}}","D:\\My \"Games\"\\u");
    update_path("{ \"update\" : { \"executable\" : { \"path\" : \"no\" } , \"path\" : \"yes\" } }","yes");
    update_path("{\"base\":{\"path\":\"B\"}}",NULL);
    update_path("{\"note\":\"update\",\"x\":{\"path\":\"no\"}}",NULL);
    update_path("{\"update\":null,\"base\":{\"path\":\"no\"}}",NULL);
    update_path("{\"update\":{\"path\":\"\"}}",NULL);
    update_path("{\"update\":{\"path\":\"\\u0041\"}}",NULL);
    update_path("{\"update\":{\"path\":\"cut",NULL);
    update_path("",NULL);

    static const char *const folders[]={"game/PS4","game/PS4/UI","game/PS4/UI/MOVIES","game/PS4/UI/MOVIES/STORYLINE",
        "update","update/PS4","update/PS4/UI","update/PS4/UI/MOVIES","update/PS4/UI/MOVIES/STORYLINE",
        "install","install/data","install/data/games","install/data/games/CUSA35521","install/data/profiles",
        "install/data/profiles/default","install/data/profiles/default/engine"};
    for (size_t i=0;i<sizeof(folders)/sizeof(*folders);++i) assert(!mkdir(folders[i],0755) || errno==EEXIST);
    write_file("game/PS4/UI/MOVIES/STORYLINE/A.BIK","working copy");
    write_file("game/PS4/UI/MOVIES/STORYLINE/B.BIK","only on the disc");
    write_file("game/PS4/UI/MOVIES/X.BIK","other");
    write_file("update/PS4/UI/MOVIES/STORYLINE/A.BIK","finished");
    write_file("update/PS4/UI/MOVIES/X.BIK","other, 01.21");
    write_file("install/data/games/CUSA35521/game.json","{\"base\":{\"path\":\"game\"},\"update\":{\"path\":\"update\"}}");
    clear_manifest();
    runtime_file_configure("game","install/data/profiles/default/user");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK","working copy");
    runtime_file_set_show23_update("CUSA35521","01.00");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK","finished");
    expect_file("ps4/ui/movies/storyline/a.bik","finished");
    runtime_file_set_show23_update("","");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK","working copy");
    runtime_file_configure("game","install/data/profiles/default/engine/user");    /* the launcher's folder */
    runtime_file_set_show23_update("CUSA35521","01.00");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK","finished");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/B.BIK","only on the disc");
    expect_file("/app0/PS4/UI/MOVIES/X.BIK","other");
    GuestStat stat;
    assert(!do_stat("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK",&stat) && stat.size==8);
    assert(do_open("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK",2,0)==-EROFS);
    manifest("BBMODS1\nF\tPS4/UI/MOVIES/STORYLINE/A.BIK\tPack/art\n");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK","new");      /* a mod comes first */
    expect_file("/app0/PS4/UI/MOVIES/X.BIK","other");
    clear_manifest();
    runtime_file_set_show23_update("CUSA43942","01.00");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK","working copy");
    runtime_file_set_show23_update("CUSA35521","01.21");
    expect_file("/app0/PS4/UI/MOVIES/STORYLINE/A.BIK","working copy");
}

int main(int argc,char **argv) {
    assert(argc==2 && !chdir(argv[1]));
    assert(!mkdir("game",0755) && !mkdir("game/OLD",0755) && !mkdir("game/Cuba",0755));
    assert(!mkdir("mods",0755) || errno==EEXIST);
    assert(!mkdir("mods/Pack",0755) || errno==EEXIST);
    write_file("game/base","original");
    write_file("game/OLD/home","old");
    write_file("game/OLD/stock","stock only");
    write_file("game/Cuba/Home","cuba");
    write_file("game/Cuba/away","cuba away");
    write_file("mods/Pack/text","translated");
    write_file("mods/Pack/art","new");
    write_file("outside","private");
#ifndef _WIN32
    assert(!symlink("../outside","game/stock-link"));
#endif
    clear_manifest();
    expect_file("base","original");
#ifndef _WIN32
    expect_file("stock-link","private");
#endif
    manifest("BBMODS1\n");
    expect_file("base","original");
    manifest("BBMODS1\n"
             "F\tbase\tPack/text\n"
             "R\tbase\tCuba/away\n"
             "R\tOLD\tCuba\n"
             "F\told/HOME\tPack/art\n"
             "R\tvirtual/file\tCuba/Home\n"
             "R\talias\tbase\n");
    expect_file("/app0/base","cuba away");
    expect_file("/hostapp/Old/home","new");
    expect_file("./old//away","cuba away");
    expect_file("old/stock","stock only");
    expect_file("virtual/FILE","cuba");
    expect_file("/app0/alias","original");
    expect_directory("/app0/OLD",(const char *[]){"home","away","stock"},(const unsigned char[]){8,8,8},3);
    expect_directory("virtual",(const char *[]){"file"},(const unsigned char[]){8},1);
    expect_directory("/app0",(const char *[]){"base","OLD","Cuba","virtual","alias"},
                     (const unsigned char[]){8,4,4,4,8},5);
    assert(do_open("old/home",2,0)==-EROFS);
    assert(do_open("virtual/file",0x400,0)==-EROFS);
    assert(do_truncate("base",0)==-EROFS);
    assert(path_op("old/home",2,0)==-EROFS);
    assert(do_rename("alias","/data/moved")==-EROFS);
    assert(do_access("alias",2)==-EROFS);
    int save=(int)do_open("/data/alias",0x202,0644);
    assert(save>=3 && do_write(save,"save",4)==4 && !do_close(save));
    expect_file("/data/alias","save");
    manifest("BBMODS1\nF\told/home\tPack/art\nR\tOLD\tCuba\n");
    expect_file("/app0/old/home","cuba");
    expect_directory("old",(const char *[]){"home","away","stock"},(const unsigned char[]){8,8,8},3);
    manifest("BBMODS1\nF\tbase\tPack/text\nR\tOLD\tCuba\n");
    expect_file("base","translated");
    assert(!unlink("mods/Pack/text"));
    expect_file("base","original");
    assert(!do_access("base",4));
    expect_file("old/home","cuba");
    write_file("mods/Pack/text","translated");

    /* A mod file that is gone when the game starts: only that one is left out, whatever its place in the list. */
    manifest("BBMODS1\nF\tOLD/home\tPack/gone\nF\tbase\tPack/text\nR\tnew\tNowhere\n");
    expect_file("base","translated");
    expect_file("OLD/home","old");
    assert(do_open("new/file",0,0)==-ENOENT);

    const char *bad[]={
        "R\talias\t../outside\n", "R\talias\t/data/alias\n", "F\talias\tPack/../../outside\n",
        "F\t../alias\tPack/art\n", "R\talias\tCuba\\..\\outside\n", "R\talias\tC:outside\n",
        "R\talias\tCuba/NUL.txt\n", "R\talias\tCuba/.. /outside\n"
    };
    for (size_t i=0;i<sizeof(bad)/sizeof(*bad);++i) {
        char buf[256];
        snprintf(buf,sizeof(buf),"BBMODS1\nF\tbase\tPack/text\n%s",bad[i]);
        manifest(buf);
        expect_file("base","original");
        assert(do_open("alias",0,0)==-ENOENT);
    }
#ifdef _WIN32
    /* The Windows fixture runner can supply an NTFS junction without elevated privileges. */
    if (GetFileAttributesA("mods/Pack/linked") != INVALID_FILE_ATTRIBUTES) {
        manifest("BBMODS1\nF\tbase\tPack/linked/secret\n");
        expect_file("base","original");
        puts("Guest mod files: Windows junction refused");
    }
#else
    assert(!symlink("../../outside","mods/Pack/escape"));
    manifest("BBMODS1\nF\tbase\tPack/escape\n");
    expect_file("base","original");
    assert(!symlink("../../outside","game/Cuba/escape"));
    manifest("BBMODS1\nR\told\tCuba\n");
    assert(do_open("old/escape",0,0)==-EACCES);
#endif
    manifest("BBMODS1\nF\told\tPack/art\nF\tOLD/home\tPack/text\n");
    expect_file("old/home","translated");
    expect_directory("old",(const char *[]){"home"},(const unsigned char[]){8},1);
    assert(do_open("old/away",0,0)==-ENOENT);
    storylines_videos();
    puts("Guest mod files: replacement, file and folder redirects, order, case, merged and virtual directories, read-only assets, writable saves, escape refusal PASS");
}
