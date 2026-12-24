
#include "u_pgsql.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    UPg pg;
    U_TEST("postgres: SCRAM-SHA-256 authentication against a real server") {
        int rc = u_pg_connect(&pg, "127.0.0.1", 5432, "postgres", "postgres", "utest");
        if (rc != 0) printf("        connect err: %s\n", pg.err);
        U_ASSERT_EQ_INT(rc, 0);
        U_ASSERT_EQ_INT(pg.ready, 1);
    }
    U_TEST("postgres: the test seeds its own table (idempotent)") {
        /* A test that depends on state left by a previous run is not a test.
           Rebuild the fixture every time. */
        UPgResult r;
        U_ASSERT_EQ_INT(u_pg_query(&pg, "DROP TABLE IF EXISTS people", &r), 0);
        u_pg_result_free(&r);
        U_ASSERT_EQ_INT(u_pg_query(&pg,
            "CREATE TABLE people(id serial primary key, name text, age int)", &r), 0);
        u_pg_result_free(&r);
        U_ASSERT_EQ_INT(u_pg_query(&pg,
            "INSERT INTO people(name,age) VALUES ('greg',44),('ada',36),('alan',41)", &r), 0);
        u_pg_result_free(&r);
    }
    U_TEST("postgres: SELECT returns typed columns and rows") {
        UPgResult r;
        int rc = u_pg_query(&pg, "SELECT id, name, age FROM people ORDER BY age", &r);
        if (rc != 0) printf("        query err: %s\n", pg.err);
        U_ASSERT_EQ_INT(rc, 0);
        U_ASSERT_EQ_INT(r.ncols, 3);
        U_ASSERT_EQ_INT(r.nrows, 3);
        U_ASSERT_EQ_STR(r.col[1], "name");
        int ci = u_pg_col_index(&r, "age");
        U_ASSERT_EQ_INT(ci, 2);
        U_ASSERT_EQ_STR(u_pg_value(&r, 0, 1), "ada");     /* youngest first */
        U_ASSERT_EQ_STR(u_pg_value(&r, 2, 1), "greg");
        printf("        rows: %s/%s, %s/%s, %s/%s | cmd=%s\n",
               u_pg_value(&r,0,1), u_pg_value(&r,0,2),
               u_pg_value(&r,1,1), u_pg_value(&r,1,2),
               u_pg_value(&r,2,1), u_pg_value(&r,2,2), r.cmd);
        u_pg_result_free(&r);
    }
    U_TEST("postgres: INSERT reports the command tag") {
        UPgResult r;
        U_ASSERT_EQ_INT(u_pg_query(&pg, "INSERT INTO people(name,age) VALUES ('grace',45)", &r), 0);
        U_ASSERT(strstr(r.cmd, "INSERT") != NULL);
        u_pg_result_free(&r);
        UPgResult r2;
        U_ASSERT_EQ_INT(u_pg_query(&pg, "SELECT count(*) FROM people", &r2), 0);
        U_ASSERT_EQ_STR(u_pg_value(&r2,0,0), "4");
        u_pg_result_free(&r2);
    }
    U_TEST("postgres: NULL is distinguished from empty string") {
        UPgResult r;
        U_ASSERT_EQ_INT(u_pg_query(&pg, "SELECT NULL::text, ''::text", &r), 0);
        U_ASSERT(u_pg_value(&r,0,0) == NULL);      /* SQL NULL */
        U_ASSERT_EQ_STR(u_pg_value(&r,0,1), "");   /* empty string */
        u_pg_result_free(&r);
    }
    U_TEST("postgres: a server error is reported, not swallowed") {
        UPgResult r;
        int rc = u_pg_query(&pg, "SELECT * FROM no_such_table_xyz", &r);
        U_ASSERT_EQ_INT(rc, -1);
        U_ASSERT(strlen(pg.err) > 0);
        printf("        server said: %.60s\n", pg.err);
        u_pg_result_free(&r);
        /* the connection must still be usable afterwards */
        UPgResult r2;
        U_ASSERT_EQ_INT(u_pg_query(&pg, "SELECT 1", &r2), 0);
        u_pg_result_free(&r2);
    }
    u_pg_close(&pg);
    return u_test_summary();
}
