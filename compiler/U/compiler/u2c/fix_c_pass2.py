import re, sys

with open(sys.argv[1]) as f: lines = f.readlines()

for i, line in enumerate(lines):
    # Remove stray \1 \2 bytes
    lines[i] = re.sub(r'[\x01\x02]', '', lines[i])
    
    # UMap->length/len → u_map_size()
    if '->length' in line or '->len' in line:
        # Only for UMap variables (not UList which has ->length)
        lines[i] = re.sub(r'(members|headers|state|routes|top_paths|active)->length', 
                          lambda m: 'u_map_size(' + m.group(1) + ')', lines[i])
        lines[i] = re.sub(r'(members|headers|routes)->len\b', 
                          lambda m: 'u_map_size(' + m.group(1) + ')', lines[i])
    
    # Tree->get_s() → u_tree_get_str()
    lines[i] = re.sub(r'(\w+)->get_s\(([^)]*)\)', r'(const char*)u_tree_get(\1, \2)', lines[i])
    lines[i] = re.sub(r'(\w+)->get_int\(([^)]*)\)', r'u_tree_get_int(\1, \2)', lines[i])
    
    # Fix void* function-result method calls
    lines[i] = re.sub(r'(u_list_get_\w+\([^)]*\))->__int__\(\)', r'((int32_t)(intptr_t)\1)', lines[i])
    
    # Fix TODO comments that became code:
    if '/* TODO:' in line and 'NULL' in line:
        # Replace the whole __typeof__ expression with NULL
        lines[i] = re.sub(r'\(\{\s*__typeof__\(/\* TODO:.*?\*/\s*NULL\).*?\}\)', 'NULL', lines[i])

with open(sys.argv[1], 'w') as f: f.writelines(lines)
