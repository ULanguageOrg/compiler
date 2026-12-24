/* Direct adapter boundary tests; compile against the shipped U runtime. */
#include "u_runtime.h"
#include <assert.h>
int main(void){
    UBootText b={0};
    assert(u_boot_text_decode("",&b)&&b.len==0);u_boot_text_free(&b);
    assert(u_boot_text_decode("a\001zb\001s",&b)&&b.len==4&&b.data[0]=='a'&&b.data[1]==0&&b.data[2]=='b'&&b.data[3]==1);u_boot_text_free(&b);
    assert(!u_boot_text_decode("\001",&b));assert(!u_boot_text_decode("\001x",&b));
    char *wire=u_py_boot_text_fragment("a\001b");assert(u_boot_text_decode(wire,&b)&&b.len==3&&!memcmp(b.data,"a\001b",3));u_boot_text_free(&b);free(wire);
    char *v=u_py_boot_decimal("0x10000000000000000",16);assert(!strcmp(v,"18446744073709551616"));free(v);
    v=u_py_boot_decimal("-0000",10);assert(!strcmp(v,"0"));free(v);
    v=u_py_boot_decimal("１２３",10);assert(!strcmp(v,"123"));free(v);
    char *large=malloc(U_BOOT_DECIMAL_LIMIT+2);memset(large,'9',U_BOOT_DECIMAL_LIMIT+1);large[U_BOOT_DECIMAL_LIMIT]=0;
    v=u_py_boot_decimal(large,10);assert(strlen(v)==U_BOOT_DECIMAL_LIMIT&&!strcmp(v,large));free(v);
    large[U_BOOT_DECIMAL_LIMIT]='9';large[U_BOOT_DECIMAL_LIMIT+1]=0;
    UExcHandler *h=calloc(1,sizeof(*h));h->prev=u_current_handler;u_current_handler=h;
    if(setjmp(h->env)==0){u_py_boot_decimal(large,10);assert(!"expected digit limit error");}
    else {assert(h->code==U_ERR_USER&&!strcmp(h->message,"bootstrap integer digit limit exceeded"));}
    u_pop_handler(h);free(h);free(large);puts("PASS direct token payload boundaries");return 0;
}
