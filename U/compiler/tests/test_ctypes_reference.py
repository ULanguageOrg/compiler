"""Compare real type/name helpers with their prior regex contracts."""
import pathlib
import random
import re
import sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from u2c.codegen.ctypes_map import list_elem_type,map_kv_types,set_elem_type,c_safe_name
LIST=re.compile(r'^\[(.+)\]$');SET=re.compile(r'^\{(.+)\}$')
PASTE={'char*':'char_ptr','void*':'void_ptr'}
STDIO={'stdout':'_stdout_','stderr':'_stderr_','stdin':'_stdin_'}
def old_list(text):
    match=LIST.match(text);return match.group(1) if match else None
def old_set(text):
    if map_kv_types(text) is not None:return None
    match=SET.match(text);return match.group(1) if match else None
def old_name(text):
    if text in STDIO:return STDIO[text]
    if text in PASTE:return PASTE[text]
    if text.endswith('*') and text.startswith('UList_'):
        return re.sub(r'[^A-Za-z0-9_]','_',text[:-1].rstrip())+'_ptr'
    return re.sub(r'[^A-Za-z0-9_]','_',text)
rng=random.Random(2904)
rows=['','[I]','[I]\n','[I]\n\n','[a\nb]','{}','{:}','{S:I}','{S:I}\n',
      '[[I]+N]','{S:{S:I}}','{[I]}','UList_char*','UList_char \u3000*','char*','void*','stdout','stderr','stdin',
      '\x00','\ud800','é😀','{a\r}','[a\r]']
rows += [''.join(rng.choices('[]{}():_abSI09+ -*\n\r\x00é😀\udfff',k=rng.randrange(0,80))) for _ in range(6000)]
for text in rows:
    assert list_elem_type(text)==old_list(text),repr(text)
    assert set_elem_type(text)==old_set(text),repr(text)
    assert c_safe_name(text)==old_name(text),repr(text)
print('PASS',len(rows)*3,'exact regex-contract comparisons; Python helper checks only')

