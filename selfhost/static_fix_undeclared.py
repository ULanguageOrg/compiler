#!/usr/bin/env python3
"""Statically analyze generated C to find and fix undeclared variables.

This does NOT run gcc. It parses the C text to find identifiers used
in a function that were not declared as parameters or local variables,
and adds void* declarations for them.
"""
import re, sys

# C language keywords and common standard library names
C_KEYWORDS = {
    'auto','break','case','char','const','continue','default','do','double',
    'else','enum','extern','float','for','goto','if','inline','int','long',
    'register','restrict','return','short','signed','sizeof','static','struct',
    'switch','typedef','typeof','__typeof__','union','unsigned','void','volatile',
    'while','_Bool','_Complex','_Imaginary','_Alignof','_Atomic','_Generic',
    '_Noreturn','_Static_assert','_Thread_local',
    'true','false','NULL','bool',
    # Standard types
    'int8_t','int16_t','int32_t','int64_t','uint8_t','uint16_t','uint32_t','uint64_t',
    'size_t','intptr_t','uintptr_t','ptrdiff_t','ssize_t','wchar_t',
    # Standard library functions
    'printf','fprintf','sprintf','snprintf','vsnprintf','puts','fputs','putchar',
    'scanf','sscanf','fscanf',
    'malloc','calloc','realloc','free',
    'memcpy','memmove','memset','memcmp',
    'strlen','strcmp','strncmp','strcpy','strncpy','strcat','strncat','strstr',
    'strchr','strrchr','strdup','strtol','strtod','strtoul','strtoll',
    'atoi','atol','atof',
    'isdigit','isalpha','isalnum','isupper','islower','isspace','isgraph','isprint',
    'toupper','tolower',
    'fabs','floor','ceil','round','pow','sqrt','log','log2','log10','exp',
    'sin','cos','tan','asin','acos','atan','atan2','hypot','fmod','fmin','fmax',
    'copysign','abs','labs','llabs',
    'fopen','fclose','fread','fwrite','fseek','ftell','fflush','feof','ferror',
    'stderr','stdout','stdin',
    'abort','exit','_exit','atexit',
    'getenv','system','pread',
    'assert','offsetof',
    '__builtin_expect','__attribute__',
}

def parse_c_file(c_text):
    """Parse C file and find undeclared variables in each function."""
    lines = c_text.split('\n')

    # Phase 1: Collect all globally-declared names
    global_names = set(C_KEYWORDS)

    # Function names (forward declarations and definitions)
    for line in lines:
        m = re.match(r'static\s+(?:inline\s+)?\S+\*?\s+(\w+)\s*\(', line)
        if m:
            global_names.add(m.group(1))

    # Struct/typedef names
    for line in lines:
        if line.startswith('typedef '):
            # typedef struct X { ... } Y;  or  typedef type Y;
            m = re.match(r'typedef\s+(?:struct\s+)?(\w+)', line)
            if m:
                global_names.add(m.group(1))
            # The name at end before ;
            m2 = re.search(r'(\w+)\s*;', line)
            if m2:
                global_names.add(m2.group(1))
            # Also pick up all identifiers in typedef lines
            for w in re.findall(r'\b(\w+)\b', line):
                global_names.add(w)
        if line.startswith('struct '):
            m = re.match(r'struct\s+(\w+)', line)
            if m:
                global_names.add(m.group(1))

    # #define names
    for line in lines:
        if line.startswith('#define '):
            m = re.match(r'#define\s+(\w+)', line)
            if m:
                global_names.add(m.group(1))

    # Global variables
    for line in lines:
        m = re.match(r'static\s+(?:__thread\s+)?(?:const\s+)?(?:UTree\*|void\*|char\*\*?|int32_t|int64_t|bool|double|float|UList_\w+\*|UMapRc\*|USet_\w+\*|UBox_\w+\*)\s+(\w+)\s*[=;]', line)
        if m:
            global_names.add(m.group(1))

    # Enum values - add all identifiers inside enum blocks
    in_enum = False
    for line in lines:
        if 'enum' in line and '{' in line:
            in_enum = True
        if in_enum:
            for w in re.findall(r'\b(\w+)\b', line):
                global_names.add(w)
            if '}' in line:
                in_enum = False

    # Also add common U runtime names
    global_names.update({
        'UTree','UTree_','UMapRc','UList_UTree_','UList_char_ptr','UList_int32_t',
        'UList_double','UList_uint8_t','USet_UTree_','USet_char_ptr','UBox_UTree_',
        'self','__env','__closure','__c',
        '_u_len','_u_contains','_u_as_str','u_alloc','u_alloc_typed',
        'u_map_new','u_map_get','u_map_set','u_map_has','u_map_delete',
        'u_map_entries','u_map_size','u_map_keys',
        'u_set_new_char_ptr','u_set_new_UTree_','u_set_has_char_ptr','u_set_has_UTree_',
        'u_set_add_char_ptr','u_set_add_UTree_',
        'u_tree_get','u_tree_set','u_tree_as_str','u_tree_none','u_tree_is_none',
        'u_str_concat','u_str_has','u_str_startswith','u_str_endswith',
        'u_str_replace','u_str_replace_all','u_str_lower','u_str_upper',
        'u_str_trim','u_str_split','u_str_index_of','u_str_slice',
        'u_int_to_str','u_str_to_int','u_bool__Tree','u_eq_s','u_add_i32',
        'u_range','u_rx_emit','u_rx_merge',
        '_u_poly_map_get','_u_poly_list_len',
        'u_py_text_join__S__S_',
        'u_list_push_UTree_','u_list_push_char_ptr','u_list_from_UTree_',
        'u_list_from_char_ptr','u_list_push_PyTupleRecord1_',
        'u_list_push_PyTupleRecord2_','u_list_push_PyTupleRecord3_',
    })

    # Phase 2: Parse functions and find undeclared variables
    # Strategy: for each function, collect declared variables and used identifiers

    functions = []  # list of (start_line_idx, end_line_idx, name, params, body_lines)

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith('static ') and '{' in line and '(' in line:
            # Function definition
            m = re.match(r'static\s+(?:inline\s+)?\S+\*?\s+(\w+)\s*\(([^)]*)\)', line)
            if m:
                func_name = m.group(1)
                params_str = m.group(2)
                func_start = i
                # Find function end by brace counting
                depth = line.count('{') - line.count('}')
                j = i + 1
                while j < len(lines) and depth > 0:
                    depth += lines[j].count('{') - lines[j].count('}')
                    j += 1
                func_end = j
                functions.append((func_start, func_end, func_name, params_str, lines[func_start:func_end]))
                i = j
                continue
        i += 1

    # Phase 3: For each function, find undeclared variables
    fixes = {}  # func_start_line → set of undeclared varnames

    for func_start, func_end, func_name, params_str, body_lines in functions:
        declared = set()

        # Parse parameters
        for param in params_str.split(','):
            param = param.strip()
            if not param or param == 'void':
                continue
            # Last word (stripped of *) is param name
            words = param.split()
            if words:
                pname = words[-1].strip('*')
                if pname and pname.isidentifier():
                    declared.add(pname)

        # Parse local declarations in function body
        for bline in body_lines[1:]:  # skip first line (function header)
            # Local variable declarations: type name [= ...];
            dm = re.match(r'\s+(?:UTree\*|void\*|char\*\*?|int32_t|int64_t|uint32_t|bool|double|float|__auto_type|UList_\w+\*|UMapRc\*|USet_\w+\*|UBox_\w+\*|size_t|int|long|unsigned|short|const\s+\w+)\s+(\w+)', bline)
            if dm:
                declared.add(dm.group(1))
            # For loop variable declarations
            for fm in re.finditer(r'for\s*\(\s*(?:int32_t|int|size_t|uint32_t)\s+(\w+)', bline):
                declared.add(fm.group(1))
            # Also catch: type* name = ...
            dm2 = re.match(r'\s+(\w+)\*\s+(\w+)\s*=', bline)
            if dm2:
                declared.add(dm2.group(2))
            # Catch auto-decl lines
            dm3 = re.match(r'\s+void\*\s+(\w+)\s*=\s*NULL;\s*/\*\s*auto-decl', bline)
            if dm3:
                declared.add(dm3.group(1))
            # struct X* y = ...
            dm4 = re.match(r'\s+struct\s+\w+\*?\s+(\w+)', bline)
            if dm4:
                declared.add(dm4.group(1))
            # Closure struct access: struct __u_...* __c = ...
            dm5 = re.match(r'\s+struct\s+__\w+\*\s+(\w+)\s*=', bline)
            if dm5:
                declared.add(dm5.group(1))

        # Find all identifier uses in the function body
        used = set()
        for bline in body_lines[1:]:
            # Strip string literals to avoid false positives
            stripped = re.sub(r'"(?:[^"\\]|\\.)*"', '""', bline)
            stripped = re.sub(r"'(?:[^'\\]|\\.)*'", "''", stripped)
            # Find all word-boundary identifiers
            for ident in re.findall(r'\b([a-zA-Z_]\w*)\b', stripped):
                used.add(ident)

        # Undeclared = used - declared - globals
        undeclared = used - declared - global_names

        # Filter out identifiers that look like they are:
        # - struct/type names (start with uppercase, except known vars)
        # - function calls (preceded by nothing special)
        # - Labels
        undeclared_filtered = set()
        for ident in undeclared:
            # Skip identifiers starting with 'u_' that are likely functions
            # (they'd be in global_names if declared, but might be called before forward decl)
            if ident.startswith('u_') and ident not in ('u_ExprCodegen__emit__Node',):
                # Check if it's actually used as a variable (assigned to, member access, etc.)
                is_var = False
                for bline in body_lines[1:]:
                    stripped = re.sub(r'"(?:[^"\\]|\\.)*"', '""', bline)
                    # Assignment: ident = something (but not ident == something or ident != something)
                    if re.search(rf'\b{re.escape(ident)}\s*=[^=]', stripped):
                        is_var = True
                        break
                    # Member access: ident-> or ident.
                    if re.search(rf'\b{re.escape(ident)}\s*[-.]>', stripped):
                        is_var = True
                        break
                if not is_var:
                    continue
            # Skip identifiers that only appear as function calls: ident(
            only_as_call = True
            for bline in body_lines[1:]:
                stripped = re.sub(r'"(?:[^"\\]|\\.)*"', '""', bline)
                # Check if ident appears NOT followed by (
                for m in re.finditer(rf'\b{re.escape(ident)}\b', stripped):
                    after = stripped[m.end():]
                    after_stripped = after.lstrip()
                    if not after_stripped.startswith('('):
                        only_as_call = False
                        break
                if not only_as_call:
                    break
            if only_as_call:
                continue
            # Skip struct/enum/union tag names
            if ident[0].isupper() and '_' not in ident:
                # Likely a type name
                continue
            undeclared_filtered.add(ident)

        if undeclared_filtered:
            fixes[func_start] = undeclared_filtered

    return fixes

def apply_fixes(c_path, fixes):
    """Apply void* declarations for undeclared variables."""
    with open(c_path) as f:
        lines = f.readlines()

    total = 0
    for func_start in sorted(fixes.keys(), reverse=True):
        varnames = sorted(fixes[func_start])
        decls = [f'  void* {vn} = NULL; /* auto-decl */\n' for vn in varnames]
        lines[func_start + 1:func_start + 1] = decls
        total += len(decls)

    with open(c_path, 'w') as f:
        f.writelines(lines)

    return total

if __name__ == '__main__':
    c_path = sys.argv[1] if len(sys.argv) > 1 else '/tmp/compiler_v2.c'

    with open(c_path) as f:
        c_text = f.read()

    fixes = parse_c_file(c_text)

    total_vars = sum(len(v) for v in fixes.values())
    print(f'Found {total_vars} undeclared variables in {len(fixes)} functions')

    if fixes:
        for func_start, varnames in sorted(fixes.items()):
            print(f'  Line {func_start}: {sorted(varnames)}')

        total = apply_fixes(c_path, fixes)
        print(f'Added {total} declarations')
