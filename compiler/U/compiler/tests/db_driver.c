#include "u_sqlite.h"
#include <stdio.h>
int main(void){
    UDb db = u_db_open(":memory:");
    if(db.rc){ printf("open failed: %s\n", db.err); return 1; }
    printf("sqlite version: %s\n", u_db_version());
    if(u_db_exec(&db, "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, score REAL)")){ printf("create failed\n"); return 1; }

    /* parameterized insert — values BOUND, never concatenated */
    UStmt ins = u_db_prepare(&db, "INSERT INTO t(name,score) VALUES(?,?)");
    const char* names[3] = {"alice","bob","carol"};
    double scores[3] = {9.5, 8.25, 7.0};
    for(int i=0;i<3;i++){
        u_db_reset(&ins);
        u_db_bind_text(&ins, 1, names[i]);
        u_db_bind_real(&ins, 2, scores[i]);
        if(u_db_step(&ins) < 0){ printf("insert failed\n"); return 1; }
    }
    u_db_finalize(&ins);
    printf("last insert id: %lld | changes: %d\n", (long long)u_db_last_insert_id(&db), u_db_changes(&db));

    /* query with a bound parameter */
    UStmt q = u_db_prepare(&db, "SELECT name,score FROM t WHERE score > ? ORDER BY score DESC");
    u_db_bind_real(&q, 1, 7.5);
    int rows=0; char first[32]={0};
    while(u_db_step(&q) == 1){
        if(rows==0) snprintf(first,sizeof(first),"%s", u_db_col_text(&q,0));
        rows++;
    }
    u_db_finalize(&q);
    printf("query rows: %d | top: %s | cols named ok\n", rows, first);

    /* transaction + rollback */
    u_db_begin(&db);
    u_db_exec(&db, "DELETE FROM t");
    u_db_rollback(&db);
    UStmt c = u_db_prepare(&db, "SELECT COUNT(*) FROM t");
    u_db_step(&c);
    int after = (int)u_db_col_int(&c, 0);
    u_db_finalize(&c);
    printf("rows after rollback: %d (want 3)\n", after);

    int ok = (rows==2) && (strcmp(first,"alice")==0) && (after==3);
    printf("CORRECT: %d\n", ok);
    u_db_close(&db);
    return ok?0:1;
}
