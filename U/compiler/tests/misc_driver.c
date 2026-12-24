
#include "u_log.h"
#include "u_proc.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    /* ---------- structured logging ---------- */
    U_TEST("logging: level filtering, text and JSON sinks") {
        ULogger l = u_log_new(U_LOG_INFO, U_LOG_JSON, "utest");
        FILE* f = fopen("/tmp/ulog.jsonl","w");
        l.sink = f;
        ULogField fs[3];
        fs[0]=u_log_str("user","greg"); fs[1]=u_log_int("count",42); fs[2]=u_log_bool("ok",1);
        u_log_emit(&l, U_LOG_DEBUG, "must be filtered out", fs, 3);
        u_log_emit(&l, U_LOG_INFO,  "request handled", fs, 3);
        u_log_emit(&l, U_LOG_ERROR, "with \"quotes\" and\nnewline", NULL, 0);
        fclose(f);
        char buf[4096]; FILE* rd=fopen("/tmp/ulog.jsonl","r");
        size_t n=fread(buf,1,sizeof(buf)-1,rd); buf[n]=0; fclose(rd);
        U_ASSERT(strstr(buf,"must be filtered out")==NULL);   /* below min level */
        U_ASSERT(strstr(buf,"\"user\":\"greg\"")!=NULL);        /* string quoted */
        U_ASSERT(strstr(buf,"\"count\":42")!=NULL);            /* number NOT quoted */
        U_ASSERT(strstr(buf,"\"ok\":true")!=NULL);
        U_ASSERT(strstr(buf,"\\\"quotes\\\"")!=NULL);          /* escaped */
        U_ASSERT(strstr(buf,"\\n")!=NULL);
        U_ASSERT(strstr(buf,"\"service\":\"utest\"")!=NULL);
    }
    U_TEST("logging: text format is human-readable") {
        ULogger l = u_log_new(U_LOG_DEBUG, U_LOG_TEXT, "svc");
        FILE* f=fopen("/tmp/ulog.txt","w"); l.sink=f;
        ULogField fs[1]; fs[0]=u_log_num("ms",12.5);
        u_log_emit(&l,U_LOG_WARN,"slow",fs,1);
        fclose(f);
        char buf[1024]; FILE* rd=fopen("/tmp/ulog.txt","r");
        size_t n=fread(buf,1,sizeof(buf)-1,rd); buf[n]=0; fclose(rd);
        U_ASSERT(strstr(buf,"warn")!=NULL);
        U_ASSERT(strstr(buf,"[svc]")!=NULL);
        U_ASSERT(strstr(buf,"ms=12.5")!=NULL);
    }

    /* ---------- subprocess ---------- */
    U_TEST("subprocess: captures stdout, exit code, and stderr") {
        char* argv[] = {"echo","hello from subprocess",NULL};
        UProcResult r = u_proc_run(argv);
        U_ASSERT_EQ_INT(r.failed, 0);
        U_ASSERT_EQ_INT(r.exit_code, 0);
        U_ASSERT(r.out && strstr(r.out,"hello from subprocess")!=NULL);
        u_proc_free(&r);
    }
    U_TEST("subprocess: non-zero exit is reported, not swallowed") {
        char* argv[] = {"sh","-c","echo oops 1>&2; exit 3",NULL};
        UProcResult r = u_proc_run(argv);
        U_ASSERT_EQ_INT(r.exit_code, 3);
        U_ASSERT(r.err && strstr(r.err,"oops")!=NULL);
        u_proc_free(&r);
    }
    U_TEST("subprocess: a missing program fails cleanly") {
        char* argv[] = {"definitely_not_a_real_program_xyz",NULL};
        UProcResult r = u_proc_run(argv);
        U_ASSERT_EQ_INT(r.exit_code, 127);      /* exec failed */
        u_proc_free(&r);
    }
    U_TEST("subprocess: which() finds a program on PATH") {
        char path[4096];
        U_ASSERT_EQ_INT(u_proc_which("sh", path, sizeof(path)), 0);
        U_ASSERT(strstr(path,"sh")!=NULL);
        U_ASSERT_EQ_INT(u_proc_which("nope_xyz_123", path, sizeof(path)), -1);
    }

    /* ---------- the test framework's own assertions ---------- */
    U_TEST("framework: assertions compare and report") {
        U_ASSERT_EQ_INT(2+2, 4);
        U_ASSERT_EQ_STR("ab" "c", "abc");
        U_ASSERT_NEAR(0.1+0.2, 0.3, 1e-9);
        U_ASSERT(1 == 1);
    }
    u_test_skip("framework: skip is reported separately", "demonstrating skip");

    return u_test_summary();
}
