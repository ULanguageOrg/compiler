"""Lexical facts about C expression bodies emitted by this backend.

Keep source offsets intact while hiding comments and quoted literals. The
declaration scan covers the scalar/pointer/array and comma declarators emitted
inside those bodies; it is not a general C parser or a closure ABI protocol.
"""


def _name_start(char: str) -> bool:
    return len(char) == 1 and char in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_'


def _name_part(char: str) -> bool:
    return len(char) == 1 and (_name_start(char) or char in '0123456789')


def mask_c_literals(source: str) -> str:
    out: list[str] = []
    pos = 0
    size = len(source)
    while pos < size:
        start = pos
        quote = ''
        if source[pos] in '\"\'':
            quote = source[pos]
        elif pos == 0 or not _name_part(source[pos - 1]):
            for prefix in ('u8', 'L', 'u', 'U'):
                end = pos + len(prefix)
                if source[pos:end] == prefix and end < size and source[end] in '\"\'':
                    quote = source[end]
                    pos = end
                    break
        if quote:
            pos += 1
            while pos < size:
                char = source[pos]
                pos += 1
                if char == '\\' and pos < size:
                    pos += 1
                elif char == quote:
                    break
        elif source[pos:pos + 2] == '/*':
            pos += 2
            while pos < size and source[pos:pos + 2] != '*/':
                pos += 1
            pos = min(size, pos + 2)
        elif source[pos:pos + 2] == '//':
            pos += 2
            while pos < size:
                if source[pos] == '\\' and pos + 1 < size and source[pos + 1] == '\n':
                    pos += 2
                elif source[pos:pos + 3] == '\\\r\n':
                    pos += 3
                elif source[pos] == '\n':
                    break
                else:
                    pos += 1
        else:
            out.append(source[pos])
            pos += 1
            continue
        for index in range(start, pos):
            char = source[index]
            out.append(char if char in '\n\r' else ' ')
    return ''.join(out)


def _c_tokens(source: str) -> list[str]:
    tokens: list[str] = []
    pos = 0
    while pos < len(source):
        char = source[pos]
        if char in ' \t\n\r\v\f':
            pos += 1
        elif _name_start(char):
            end = pos + 1
            while end < len(source) and _name_part(source[end]):
                end += 1
            tokens.append(source[pos:end])
            pos = end
        else:
            tokens.append(char)
            pos += 1
    return tokens


def mask_c_members(source: str) -> str:
    """Mask member/designator names after . or ->, retaining all offsets.

    Call on literal/comment-masked text. A bare variable of the same spelling
    elsewhere remains visible; whitespace between selector and name is legal.
    """
    out = list(source)
    pos = 0
    while pos < len(source):
        if source[pos] == '.':
            pos += 1
        elif source[pos:pos + 2] == '->':
            pos += 2
        else:
            pos += 1
            continue
        while pos < len(source) and source[pos] in ' \t\n\r\v\f':
            pos += 1
        if pos < len(source) and _name_start(source[pos]):
            while pos < len(source) and _name_part(source[pos]):
                out[pos] = ' '
                pos += 1
    return ''.join(out)


def c_declaration_names(source: str, type_names: set[str]) -> set[str]:
    tokens = _c_tokens(mask_c_literals(source))
    names: set[str] = set()
    scalar = {'void', 'char', 'short', 'int', 'long', 'float', 'double',
              'signed', 'unsigned', 'bool', '_Bool', 'int8_t', 'uint8_t',
              'int16_t', 'uint16_t', 'int32_t', 'uint32_t', 'int64_t',
              'uint64_t', 'size_t', 'ssize_t', 'intptr_t', 'uintptr_t',
              'ptrdiff_t', '__auto_type', 'UPyCleanup', 'UQ', 'UTree',
              'UMapRc', 'UPyJson', 'UPyTextFile'}
    qualifiers = {'const', 'volatile', 'restrict', 'static', 'register', 'auto'}
    for start in range(len(tokens)):
        if start and tokens[start - 1] not in ('{', ';', '(', '}', ':'):
            continue
        if start and tokens[start - 1] == '(' and (start < 2 or tokens[start - 2] != 'for'):
            continue
        pos = start
        typed = False
        while pos < len(tokens):
            token = tokens[pos]
            if token in scalar or token in type_names or token.startswith('UList_'):
                typed = True
                pos += 1
            elif token in qualifiers:
                pos += 1
            elif token in ('struct', 'union', 'enum') and pos + 1 < len(tokens):
                typed = True
                pos += 2
            elif token in ('typeof', '__typeof__') and pos + 1 < len(tokens) and tokens[pos + 1] == '(':
                typed = True
                pos += 2
                depth = 1
                while pos < len(tokens) and depth:
                    if tokens[pos] == '(':
                        depth += 1
                    elif tokens[pos] == ')':
                        depth -= 1
                    pos += 1
            else:
                break
        if not typed:
            continue
        while pos < len(tokens):
            while pos < len(tokens) and (tokens[pos] == '*' or tokens[pos] in qualifiers):
                pos += 1
            if pos >= len(tokens) or not _name_start(tokens[pos][0]):
                break
            name = tokens[pos]
            pos += 1
            if pos < len(tokens) and tokens[pos] == '(':
                break  # function declarators need their own declarator model
            if pos >= len(tokens) or tokens[pos] not in ('=', ',', ';', '[', ')'):
                break
            names.add(name)
            depth = 0
            while pos < len(tokens):
                token = tokens[pos]
                if token in ('(', '[', '{'):
                    depth += 1
                elif token in (')', ']', '}'):
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and token in (',', ';'):
                    break
                pos += 1
            if pos >= len(tokens) or tokens[pos] != ',':
                break
            pos += 1
    return names


def _regex_space(char: str) -> bool:
    return _regex_space_cp(ord(char))


def _regex_space_cp(cp: int) -> bool:
    return ((9 <= cp and cp <= 13) or (28 <= cp and cp <= 32) or cp == 133 or cp == 160
            or cp == 5760 or (8192 <= cp and cp <= 8202) or cp == 8232 or cp == 8233
            or cp == 8239 or cp == 8287 or cp == 12288)


def c_has_local_declaration(source: str, name: str) -> bool:
    """Equivalent to the three historical local-declaration regex searches.

    Scan candidate literal occurrences and their preceding whitespace. This
    deliberately preserves the old heuristic, including Unicode boundaries.
    The __auto_type alternative is a subset of the word alternative.
    """
    size = len(source)
    width = len(name)
    pos = 0
    while pos <= size - width:
        start = pos
        pos += 1
        end = start + width
        if source[start:end] != name:
            continue
        left_word = end > 0 and (source[end - 1].isalnum() or source[end - 1] == '_')
        right_word = end < size and (source[end].isalnum() or source[end] == '_')
        if left_word != right_word and start > 0 and _regex_space_cp(ord(source[start - 1])):
            prefix = start - 1
            while prefix > 0 and _regex_space_cp(ord(source[prefix - 1])):
                prefix -= 1
            if prefix > 0:
                if source[prefix - 1] == ')':
                    return True
                word_end = prefix - 1
                if source[word_end] == '*':
                    word_end -= 1
                if word_end >= 0 and (source[word_end].isalnum() or source[word_end] == '_'):
                    return True
    return False


def c_identifier_use_positions(source: str, name: str, calls: bool, exclude_members: bool) -> list[int]:
    """Positions of whole-word uses with or without a following call paren.

    The backend supplies nonempty ASCII identifiers and masked C. Match the
    historical Unicode word-boundary and whitespace rules, not C's locale.
    """
    positions: list[int] = []
    width = len(name)
    size = len(source)
    pos = 0
    if width == 0:
        return positions
    while pos <= size - width:
        start = pos
        pos += 1
        end = start + width
        if source[start:end] != name:
            continue
        if start > 0 and (source[start - 1].isalnum() or source[start - 1] == '_'):
            continue
        if end < size and (source[end].isalnum() or source[end] == '_'):
            continue
        if exclude_members and ((start > 0 and source[start - 1] == '.') or (start > 1 and source[start - 2:start] == '->')):
            continue
        after = end
        while after < size and _regex_space_cp(ord(source[after])):
            after += 1
        is_call = after < size and source[after] == '('
        if is_call == calls:
            positions.append(start)
        pos = end
    return positions


def c_mangled_method_bounds(source: str) -> list[int]:
    """Exact capture bounds for the historical u_(word+)__(word+)__ search.

    The earliest prefix wins; both word groups are greedy, including embedded
    underscores. Return four Python codepoint offsets or an empty list.
    """
    size = len(source)
    pos = 0
    group_start = -1
    group_middle = -1
    group_final = -1
    while pos + 2 < size:
        start = pos + 2
        pos += 1
        if source[start - 2:start] != 'u_':
            continue
        end = start
        while end < size and (source[end].isalnum() or source[end] == '_'):
            end += 1
        final = end - 2
        while final >= start + 4 and source[final:final + 2] != '__':
            final -= 1
        if final < start + 4:
            continue
        middle = final - 3
        while middle > start and source[middle:middle + 2] != '__':
            middle -= 1
        if middle > start:
            group_start = start
            group_middle = middle
            group_final = final
            break
    bounds: list[int] = []
    if group_start >= 0:
        bounds.append(group_start)
        bounds.append(group_middle)
        bounds.append(group_middle + 2)
        bounds.append(group_final)
    return bounds


def c_list_get_bounds(source: str) -> list[int]:
    """Capture tag and argument text of the historical list-get matcher."""
    bounds: list[int] = []
    start = 0
    if source.startswith('u_list_getraw_'):
        start = 14
    elif source.startswith('u_list_get_'):
        start = 11
    else:
        return bounds
    size = len(source)
    end = size
    if end > 0 and source[end - 1] == '\n':
        end -= 1
    pos = start
    while pos < end and (source[pos].isalnum() or source[pos] == '_'):
        pos += 1
    if pos <= start or pos + 2 >= end or source[pos] != '(' or source[end - 1] != ')':
        return bounds
    scan = pos + 1
    while scan < end - 1 and source[scan] != '\n':
        scan += 1
    if scan < end - 1:
        return bounds
    bounds.append(start)
    bounds.append(pos)
    bounds.append(pos + 1)
    bounds.append(end - 1)
    return bounds


def c_list_type_tag_bounds(source: str) -> list[int]:
    """Capture the first ASCII UList class tag before an underscore-star."""
    bounds: list[int] = []
    size = len(source)
    pos = 0
    found = False
    while pos + 8 < size and not found:
        start = pos + 6
        pos += 1
        if source[start - 6:start] != 'UList_':
            continue
        first_cp = ord(source[start])
        if not ((65 <= first_cp and first_cp <= 90) or (97 <= first_cp and first_cp <= 122)):
            continue
        end = start + 1
        while end + 1 < size:
            if source[end:end + 2] == '_*':
                bounds.append(start)
                bounds.append(end)
                found = True
                break
            cp = ord(source[end])
            if not ((65 <= cp and cp <= 90) or (97 <= cp and cp <= 122) or (48 <= cp and cp <= 57) or cp == 95):
                break
            end += 1
    return bounds


def c_main_signature_bounds(source: str) -> list[int]:
    """Capture offsets for the historical static-main signature search.

    The original regex is not a C parser: it can start inside another token
    and uses Python Unicode word and whitespace classes. Preserve those
    semantics exactly, including the first matching occurrence.
    """
    bounds: list[int] = []
    size = len(source)
    pos = 0
    while pos + 6 <= size:
        start = pos
        pos += 1
        if source[start:start + 6] != 'static':
            continue
        at = start + 6
        if at >= size or not _regex_space_cp(ord(source[at])):
            continue
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        type_start = at
        while at < size and (source[at].isalnum() or source[at] == '_' or source[at] == '*'):
            at += 1
        type_end = at
        if type_end == type_start or at >= size or not _regex_space_cp(ord(source[at])):
            continue
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        name_start = at
        if source[at:at + 2] != 'u_':
            continue
        at += 2
        while at < size and (source[at].isalnum() or source[at] == '_'):
            at += 1
        name_end = at
        found = False
        index = name_start + 2
        while index + 4 <= name_end:
            if source[index:index + 4] == 'main':
                found = True
                break
            index += 1
        if not found:
            continue
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        if at < size and source[at] == '(':
            bounds.append(type_start)
            bounds.append(type_end)
            bounds.append(name_start)
            bounds.append(name_end)
            break
    return bounds


def legacy_temp_names(source: str) -> set[str]:
    """Names matched by the legacy postprocessor's whole-word temp regex."""
    names: set[str] = set()
    pos = 0
    size = len(source)
    while pos < size:
        start = pos
        pos += 1
        if source[start] != '_':
            continue
        if start > 0 and (source[start-1].isalnum() or source[start-1] == '_'):
            continue
        end = start + 5
        if source[start:end] == '_tern':
            pass
        elif source[start:start+6] == '_wstop':
            end = start + 6
        else:
            continue
        first = end
        while end < size and source[end].isdecimal():
            end += 1
        if end == first:
            continue
        if end < size and (source[end].isalnum() or source[end] == '_'):
            continue
        names.add(source[start:end])
        pos = end
    return names


def legacy_declared_temp_names(source: str) -> set[str]:
    """Match the legacy declaration regex, including its unanchored prefix."""
    names: set[str] = set()
    size = len(source)
    pos = 0
    while pos < size:
        start = pos
        pos += 1
        at = start
        pointer = False
        if source[start:start+5] == 'UTree':
            at += 5
            pointer = True
        elif source[start:start+4] == 'void' or source[start:start+4] == 'char':
            at += 4
            pointer = True
        elif source[start:start+11] == '__auto_type':
            at += 11
        elif source[start:start+7] == 'int32_t':
            at += 7
        elif source[start:start+4] == 'bool':
            at += 4
        else:
            continue
        if pointer:
            while at < size and _regex_space_cp(ord(source[at])):
                at += 1
            if at >= size or source[at] != '*':
                continue
            at += 1
        if at >= size or not _regex_space_cp(ord(source[at])):
            continue
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        end = at + 5
        if source[at:end] == '_tern':
            pass
        elif source[at:at+6] == '_wstop':
            end = at + 6
        else:
            continue
        first = end
        while end < size and source[end].isdecimal():
            end += 1
        if end == first:
            continue
        if end < size and (source[end].isalnum() or source[end] == '_'):
            continue
        names.add(source[at:end])
        pos = end
    return names


def legacy_has_declaration(source: str, name: str) -> bool:
    """Legacy auto-decl check for a nonempty literal word name."""
    size = len(source)
    width = len(name)
    pos = 0
    while pos + width <= size:
        start = pos
        pos += 1
        if source[start:start+width] != name:
            continue
        end = start + width
        if end < size and (source[end].isalnum() or source[end] == '_'):
            continue
        at = start
        while at > 0 and _regex_space_cp(ord(source[at-1])):
            at -= 1
        if at >= 11 and source[at-11:at] == '__auto_type':
            return True
        if at >= 7 and source[at-7:at] == 'int32_t':
            return True
        if at < start:
            if at >= 3 and source[at-3:at] == 'int':
                return True
            if at >= 4 and source[at-4:at] == 'bool':
                return True
            if at >= 6 and source[at-6:at] == 'double':
                return True
        if at > 0 and source[at-1] == '*':
            at -= 1
            while at > 0 and _regex_space_cp(ord(source[at-1])):
                at -= 1
            if at > 0 and (source[at-1].isalnum() or source[at-1] == '_'):
                return True
    return False


def legacy_walk_parameter_bounds(source: str, name: str, terminator: str) -> list[int]:
    """Offsets of legacy static walk parameter lists, in regex match order."""
    bounds: list[int] = []
    size = len(source)
    pos = 0
    while pos < size:
        start = pos
        pos += 1
        if source[start:start+6] != 'static':
            continue
        at = start + 6
        if at >= size or not _regex_space_cp(ord(source[at])):
            continue
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        first = at
        while at < size and not _regex_space_cp(ord(source[at])):
            at += 1
        if at == first or at == size:
            continue
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        end = at + len(name)
        if source[at:end] != name or end >= size or source[end] != '(':
            continue
        first = end + 1
        end = first
        while end < size and source[end] != ')':
            end += 1
        if end == size:
            continue
        at = end + 1
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        if at < size and source[at] == terminator:
            bounds.append(first)
            bounds.append(end)
            pos = at + 1
    return bounds


def legacy_auto_self_bounds(source: str, name: str) -> list[int]:
    """Ranges of auto-self lines in the legacy walk definition rewrite."""
    bounds: list[int] = []
    size = len(source)
    pos = 0
    prefix = name + '('
    width = len(prefix)
    while pos + width <= size:
        start = pos
        pos += 1
        if source[start:start+width] != prefix:
            continue
        at = start + width
        end = at
        while end < size and source[end] != ')':
            end += 1
        if end == size or 'UTree* self' not in source[at:end]:
            continue
        at = end + 1
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        if source[at:at+2] != '{\n':
            continue
        first = at + 2
        at = first
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        if source[at:at+14] != 'UTree* self = ':
            continue
        at += 14
        end = at
        while end < size and (source[end].isalnum() or source[end] == '_'):
            end += 1
        if end == at or end >= size or source[end] != ';':
            continue
        at = end + 1
        while at < size and _regex_space_cp(ord(source[at])):
            at += 1
        if source[at:at+16] != '/* auto-self */\n':
            continue
        bounds.append(first)
        bounds.append(at + 16)
        pos = at + 16
    return bounds
