
#include "u_db.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    /* Registered the way a compiled program would be, from resolved config. */
    u_db_register("main",    "postgres", "127.0.0.1", 5432, "postgres", "postgres", "utest");
    u_db_register("replica", "mysql",    "127.0.0.1", 3306, "utest",    "uuser",    "upass");

    U_TEST("registry: an unknown name is reported, not guessed") {
        UDbResult r;
        USqlStmt st = u_sql_build("SELECT 1", 0);
        U_ASSERT_EQ_INT(u_db_exec("nope", &st, &r), -1);
        U_ASSERT(strstr(u_db_error(), "nope") != NULL);
    }

    U_TEST("postgres: a compiler-built USqlStmt executes end to end") {
        UDbResult r;
        USqlStmt ddl = u_sql_build("DROP TABLE IF EXISTS runq CASCADE", 0);
        u_db_exec("main", &ddl, &r); u_db_result_free(&r);
        USqlStmt mk = u_sql_build("CREATE TABLE runq (id int, name text)", 0);
        U_ASSERT_EQ_INT(u_db_exec("main", &mk, &r), 0); u_db_result_free(&r);

        /* exactly the shape `SQL[main]`INSERT ... {{nm}}`` lowers to */
        USqlStmt ins = u_sql_build("INSERT INTO runq (id, name) VALUES ($1, $2)",
                                   2, "1", "greg");
        U_ASSERT_EQ_INT(u_db_exec("main", &ins, &r), 0); u_db_result_free(&r);

        /* the value that must never be parsed as SQL */
        USqlStmt evil = u_sql_build("INSERT INTO runq (id, name) VALUES ($1, $2)",
                                    2, "2", "x'); DROP TABLE runq; --");
        U_ASSERT_EQ_INT(u_db_exec("main", &evil, &r), 0); u_db_result_free(&r);

        USqlStmt sel = u_sql_build("SELECT name FROM runq WHERE id = $1", 1, "1");
        U_ASSERT_EQ_INT(u_db_exec("main", &sel, &r), 0);
        U_ASSERT_EQ_INT(r.nrows, 1);
        U_ASSERT_EQ_STR(u_db_value(&r, 0, 0), "greg");
        u_db_result_free(&r);

        /* the table survived the payload */
        USqlStmt cnt = u_sql_build("SELECT count(*) FROM runq", 0);
        U_ASSERT_EQ_INT(u_db_exec("main", &cnt, &r), 0);
        printf("        rows after injection attempt: %s\n", u_db_value(&r,0,0));
        U_ASSERT_EQ_STR(u_db_value(&r, 0, 0), "2");
        u_db_result_free(&r);
    }

    U_TEST("mysql: the SAME statement shape, ? placeholders") {
        UDbResult r;
        USqlStmt d = u_sql_build("DROP TABLE IF EXISTS runq", 0);
        u_db_exec("replica", &d, &r); u_db_result_free(&r);
        USqlStmt mk = u_sql_build("CREATE TABLE runq (id int, name varchar(64))", 0);
        U_ASSERT_EQ_INT(u_db_exec("replica", &mk, &r), 0); u_db_result_free(&r);
        USqlStmt ins = u_sql_build("INSERT INTO runq (id, name) VALUES (?, ?)",
                                   2, "1", "greg");
        U_ASSERT_EQ_INT(u_db_exec("replica", &ins, &r), 0); u_db_result_free(&r);
        USqlStmt evil = u_sql_build("INSERT INTO runq (id, name) VALUES (?, ?)",
                                    2, "2", "x'); DROP TABLE runq; --");
        U_ASSERT_EQ_INT(u_db_exec("replica", &evil, &r), 0); u_db_result_free(&r);
        USqlStmt sel = u_sql_build("SELECT name FROM runq WHERE id = ?", 1, "1");
        U_ASSERT_EQ_INT(u_db_exec("replica", &sel, &r), 0);
        U_ASSERT_EQ_INT(r.nrows, 1);
        U_ASSERT_EQ_STR(u_db_value(&r, 0, 0), "greg");
        u_db_result_free(&r);
        USqlStmt cnt = u_sql_build("SELECT count(*) FROM runq", 0);
        U_ASSERT_EQ_INT(u_db_exec("replica", &cnt, &r), 0);
        printf("        rows after injection attempt: %s\n", u_db_value(&r,0,0));
        U_ASSERT_EQ_STR(u_db_value(&r, 0, 0), "2");
        u_db_result_free(&r);
    }

    u_db_close_all();
    return u_test_summary();
}
