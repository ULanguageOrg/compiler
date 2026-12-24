
#include "u_time.h"
#include "u_env.h"
#include "u_fs.h"
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
int main(int argc, char** argv){
    int ok = 1;
    int64_t t0 = u_time_mono_ms();
    u_time_sleep_ms(40);
    int64_t dt = u_time_mono_ms() - t0;
    printf("monotonic elapsed: %lldms (want 35..250)\n", (long long)dt);
    if(dt < 35 || dt > 250) ok = 0;

    int64_t known = 1753195020LL;
    char iso[40]; u_time_iso8601(known, iso, sizeof(iso));
    printf("iso8601: %s\n", iso);
    int64_t back = u_time_parse_iso8601(iso);
    printf("roundtrip: %d\n", back == known);
    if(back != known) ok = 0;

    UDateTime d = u_time_utc(known);
    printf("components: %04d-%02d-%02d %02d:%02d weekday=%d yearday=%d\n",
           d.year,d.month,d.day,d.hour,d.minute,d.weekday,d.yearday);
    if(d.year != 2025) ok = 0;

    char hum[32];
    u_time_humanize(1500, hum, sizeof(hum)); printf("humanize 1500ms -> %s\n", hum);
    if(strcmp(hum,"1.50s")!=0) ok=0;
    u_time_humanize(125000, hum, sizeof(hum)); printf("humanize 125000ms -> %s\n", hum);
    if(strcmp(hum,"2m 5s")!=0) ok=0;

    u_env_set_args(argc, argv);
    printf("argc=%d\n", u_env_arg_count());
    if(u_env_arg_count() < 1) ok = 0;
    u_env_set("U_TEST_VAR", "hello");
    printf("env: %s | fallback: %s\n", u_env_get("U_TEST_VAR"), u_env_or("U_NOPE","default"));
    if(strcmp(u_env_get("U_TEST_VAR"),"hello")!=0) ok=0;
    if(strcmp(u_env_or("U_NOPE","default"),"default")!=0) ok=0;
    u_env_set("U_TEST_NUM","42");
    if(u_env_get_int("U_TEST_NUM",0)!=42) ok=0;
    if(u_env_get_int("U_NOPE",7)!=7) ok=0;
    char cwd[512]; u_env_cwd(cwd,sizeof(cwd));
    printf("cwd set: %d | pid>0: %d\n", cwd[0]!=0, (int)(u_env_pid()>0));

    u_fs_mkdirs("/tmp/utest/deep/nested");
    printf("mkdirs nested: %d\n", u_fs_exists("/tmp/utest/deep/nested"));
    if(!u_fs_exists("/tmp/utest/deep/nested")) ok=0;

    const char* msg = "hello from U\n";
    if(u_fs_write_all("/tmp/utest/a.txt", msg, strlen(msg))!=0) ok=0;
    u_fs_append("/tmp/utest/a.txt", "second line\n", 12);
    size_t len=0; UFsStatus st;
    char* rb = u_fs_read_all("/tmp/utest/a.txt", &len, &st);
    printf("read back %d bytes status=%d\n", (int)len, (int)st);
    if(!rb || len != strlen(msg)+12) ok=0;
    if(rb) free(rb);

    UFsInfo info;
    if(u_fs_stat("/tmp/utest/a.txt",&info)==0)
        printf("stat size=%d is_file=%d\n",(int)info.size,info.is_file);
    else ok=0;

    u_fs_write_all("/tmp/utest/b.log","x",1);
    char* names[16]; int n = u_fs_list("/tmp/utest", names, 16);
    printf("list entries: %d\n", n);
    if(n < 3) ok=0;
    for(int i=0;i<n;i++) free(names[i]);

    printf("basename=%s ext=%s\n", u_fs_basename("/tmp/utest/a.txt"), u_fs_extension("/tmp/utest/a.txt"));
    if(strcmp(u_fs_extension("/tmp/utest/a.txt"),"txt")!=0) ok=0;
    char joined[256]; u_fs_join(joined,sizeof(joined),"/tmp/utest","c.dat");
    printf("join=%s\n", joined);
    if(strcmp(joined,"/tmp/utest/c.dat")!=0) ok=0;

    u_fs_remove("/tmp/utest/b.log");
    if(u_fs_exists("/tmp/utest/b.log")) ok=0;
    printf("CORRECT: %d\n", ok);
    return ok?0:1;
}
