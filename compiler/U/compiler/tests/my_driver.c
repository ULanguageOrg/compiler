
#include "u_mysql.h"
#include "u_test.h"
#include <stdio.h>
#include <string.h>
int main(void){
    UMy my;
    U_TEST("mysql: mysql_native_password auth against a real server") {
        int rc = u_my_connect(&my, "127.0.0.1", 3306, "uuser", "upass", "utest");
        if (rc != 0) printf("        connect err: %s\n", my.err);
        U_ASSERT_EQ_INT(rc, 0);
        U_ASSERT_EQ_INT(my.connected, 1);
    }
    U_TEST("mysql: the test seeds its own fixture (idempotent)") {
        UMyResult r;
        U_ASSERT_EQ_INT(u_my_query(&my, "DROP TABLE IF EXISTS people", &r), 0);
        u_my_result_free(&r);
        U_ASSERT_EQ_INT(u_my_query(&my,
            "CREATE TABLE people(id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(64), age INT)", &r), 0);
        u_my_result_free(&r);
        U_ASSERT_EQ_INT(u_my_query(&my,
            "INSERT INTO people(name,age) VALUES ('greg',44),('ada',36),('alan',41)", &r), 0);
        u_my_result_free(&r);
    }
    U_TEST("mysql: SELECT returns named columns and ordered rows") {
        UMyResult r;
        int rc = u_my_query(&my, "SELECT id, name, age FROM people ORDER BY age", &r);
        if (rc != 0) printf("        query err: %s\n", my.err);
        U_ASSERT_EQ_INT(rc, 0);
        U_ASSERT_EQ_INT(r.ncols, 3);
        U_ASSERT_EQ_INT(r.nrows, 3);
        U_ASSERT_EQ_STR(r.col[1], "name");
        U_ASSERT_EQ_INT(u_my_col_index(&r, "age"), 2);
        U_ASSERT_EQ_STR(u_my_value(&r, 0, 1), "ada");
        U_ASSERT_EQ_STR(u_my_value(&r, 2, 1), "greg");
        printf("        rows: %s/%s, %s/%s, %s/%s\n",
               u_my_value(&r,0,1), u_my_value(&r,0,2),
               u_my_value(&r,1,1), u_my_value(&r,1,2),
               u_my_value(&r,2,1), u_my_value(&r,2,2));
        u_my_result_free(&r);
    }
    U_TEST("mysql: INSERT reports affected rows") {
        UMyResult r;
        U_ASSERT_EQ_INT(u_my_query(&my, "INSERT INTO people(name,age) VALUES ('grace',45)", &r), 0);
        U_ASSERT_EQ_INT((int)r.affected, 1);
        u_my_result_free(&r);
        UMyResult r2;
        U_ASSERT_EQ_INT(u_my_query(&my, "SELECT COUNT(*) FROM people", &r2), 0);
        U_ASSERT_EQ_STR(u_my_value(&r2,0,0), "4");
        u_my_result_free(&r2);
    }
    U_TEST("mysql: NULL is distinguished from empty string") {
        UMyResult r;
        U_ASSERT_EQ_INT(u_my_query(&my, "SELECT NULL, ''", &r), 0);
        U_ASSERT(u_my_value(&r,0,0) == NULL);
        U_ASSERT_EQ_STR(u_my_value(&r,0,1), "");
        u_my_result_free(&r);
    }
    U_TEST("mysql: a server error is reported and the connection survives") {
        UMyResult r;
        U_ASSERT_EQ_INT(u_my_query(&my, "SELECT * FROM no_such_table_xyz", &r), -1);
        U_ASSERT(strlen(my.err) > 0);
        printf("        server said: %.60s\n", my.err);
        u_my_result_free(&r);
        UMyResult r2;
        U_ASSERT_EQ_INT(u_my_query(&my, "SELECT 1", &r2), 0);
        u_my_result_free(&r2);
    }
    u_my_close(&my);
    return u_test_summary();
}
