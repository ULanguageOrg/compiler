
#include "u_pgsql.h"
#include "u_websocket.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    UPg pg;
    U_TEST("postgres: connect for prepared-statement tests") {
        int rc = u_pg_connect(&pg, "127.0.0.1", 5432, "postgres", "postgres", "utest");
        if (rc) printf("        err: %s\n", pg.err);
        U_ASSERT_EQ_INT(rc, 0);
        UPgResult r;
        u_pg_query(&pg, "DROP TABLE IF EXISTS pp", &r); u_pg_result_free(&r);
        U_ASSERT_EQ_INT(u_pg_query(&pg, "CREATE TABLE pp(id serial primary key, name text, age int)", &r), 0);
        u_pg_result_free(&r);
    }
    U_TEST("postgres: prepared INSERT binds parameters, not text") {
        UPgStmt ins;
        int rc = u_pg_prepare(&pg, &ins, "ins", "INSERT INTO pp(name,age) VALUES($1,$2)", 2);
        if (rc) printf("        prepare err: %s\n", pg.err);
        U_ASSERT_EQ_INT(rc, 0);
        const char* a1[2] = {"greg","44"};
        const char* a2[2] = {"ada","36"};
        UPgResult r;
        U_ASSERT_EQ_INT(u_pg_execute(&pg, &ins, a1, &r), 0); u_pg_result_free(&r);
        U_ASSERT_EQ_INT(u_pg_execute(&pg, &ins, a2, &r), 0); u_pg_result_free(&r);
    }
    U_TEST("postgres: prepared SELECT returns bound rows") {
        UPgStmt sel;
        U_ASSERT_EQ_INT(u_pg_prepare(&pg, &sel, "sel", "SELECT name,age FROM pp WHERE age > $1 ORDER BY age", 1), 0);
        const char* p[1] = {"30"};
        UPgResult r;
        U_ASSERT_EQ_INT(u_pg_execute(&pg, &sel, p, &r), 0);
        U_ASSERT_EQ_INT(r.ncols, 2);
        U_ASSERT_EQ_INT(r.nrows, 2);
        U_ASSERT_EQ_STR(u_pg_value(&r,0,0), "ada");
        U_ASSERT_EQ_STR(u_pg_value(&r,1,0), "greg");
        printf("        %s/%s %s/%s\n", u_pg_value(&r,0,0),u_pg_value(&r,0,1),
                                        u_pg_value(&r,1,0),u_pg_value(&r,1,1));
        u_pg_result_free(&r);
    }
    U_TEST("postgres: a NULL parameter is SQL NULL, not the string 'NULL'") {
        UPgStmt ins;
        U_ASSERT_EQ_INT(u_pg_prepare(&pg, &ins, "insn", "INSERT INTO pp(name,age) VALUES($1,$2)", 2), 0);
        const char* p[2] = {NULL, "1"};
        UPgResult r;
        U_ASSERT_EQ_INT(u_pg_execute(&pg, &ins, p, &r), 0); u_pg_result_free(&r);
        UPgResult q;
        U_ASSERT_EQ_INT(u_pg_query(&pg, "SELECT count(*) FROM pp WHERE name IS NULL", &q), 0);
        U_ASSERT_EQ_STR(u_pg_value(&q,0,0), "1");
        u_pg_result_free(&q);
    }
    U_TEST("postgres: THE POINT — an injection payload stays a value") {
        UPgStmt sel;
        U_ASSERT_EQ_INT(u_pg_prepare(&pg, &sel, "inj", "SELECT count(*) FROM pp WHERE name = $1", 1), 0);
        /* If this were interpolated into SQL text it would drop the table. */
        const char* evil[1] = {"greg'; DROP TABLE pp; --"};
        UPgResult r;
        U_ASSERT_EQ_INT(u_pg_execute(&pg, &sel, evil, &r), 0);
        U_ASSERT_EQ_STR(u_pg_value(&r,0,0), "0");     /* matched nothing */
        u_pg_result_free(&r);
        /* the table must still exist */
        UPgResult q;
        U_ASSERT_EQ_INT(u_pg_query(&pg, "SELECT count(*) FROM pp", &q), 0);
        U_ASSERT_EQ_STR(u_pg_value(&q,0,0), "3");
        printf("        table survived: %s rows\n", u_pg_value(&q,0,0));
        u_pg_result_free(&q);
    }
    u_pg_close(&pg);

    U_TEST("unix sockets: connect over the filesystem, no TCP port") {
        /* Postgres also listens on a unix socket by default. */
        int fd = u_unix_connect("/var/run/postgresql/.s.PGSQL.5432");
        if (fd < 0) { printf("        (no unix socket at the default path)\n"); }
        else { U_ASSERT(fd >= 0); u_tcp_close(fd); }
    }
    return u_test_summary();
}
