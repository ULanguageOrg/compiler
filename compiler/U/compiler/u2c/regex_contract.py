"""Lexical admission for the bounded Python-compatible native regex subset.

This is not a regex engine. The lexical and structural passes validate the
bounded grammar, capture references, quantifier bounds and lookbehind widths;
separate scanners validate replacement and predicate wires. The Python
binder additionally compares the structural result with re.compile. Keep
these scanners independent of regex so the native compiler can check its
own regex operations without a circular dependency.
"""


def _quantifier_end(pattern: str, i: int, n: int) -> int:
    if i >= n:
        return i
    if pattern[i] == '?' or pattern[i] == '*' or pattern[i] == '+':
        i += 1
    elif pattern[i] == '{':
        i += 1
        start = i
        while i < n:
            digit = ord(pattern[i])
            if digit < 48 or digit > 57:
                break
            i += 1
        if i == start or i - start > 4:
            return -1
        if i < n and pattern[i] == ',':
            i += 1
            start = i
            while i < n:
                digit = ord(pattern[i])
                if digit < 48 or digit > 57:
                    break
                i += 1
            if i - start > 4:
                return -1
        if i >= n or pattern[i] != '}':
            return -1
        i += 1
    else:
        return i
    if i < n and pattern[i] == '?':
        i += 1
    return i


def regex_literal_syntax(pattern: str) -> bool:
    n = len(pattern)
    if n > 256:
        return False
    i = 0
    ignore_case = False
    if pattern.startswith('(?ims)'):
        i = 6
        ignore_case = True
    elif pattern.startswith('(?im)') or pattern.startswith('(?is)'):
        i = 5
        ignore_case = True
    elif pattern.startswith('(?i)'):
        i = 4
        ignore_case = True
    elif pattern.startswith('(?ms)'):
        i = 5
    elif pattern.startswith('(?m)') or pattern.startswith('(?s)'):
        i = 4
    while i < n:
        c = ord(pattern[i])
        i += 1
        if c == 91:  # character class
            if i < n and pattern[i] == '^':
                i += 1
            if i < n and pattern[i] == '-':
                i += 1
            start = i
            while i < n and pattern[i] != ']':
                if i + 2 < n and (pattern[i:i+3] == 'A-Z' or pattern[i:i+3] == 'a-z' or pattern[i:i+3] == '0-9'):
                    i += 3
                    continue
                c = ord(pattern[i])
                i += 1
                if c == 92:
                    if i >= n:
                        return False
                    c = ord(pattern[i])
                    i += 1
                    if not (c == 119 or c == 100 or c == 115 or c == 110 or c == 114 or c == 116 or c == 102 or c == 97 or c == 118 or c == 92 or c == 39 or c == 34 or c == 40 or c == 41 or c == 91 or c == 93 or c == 45):
                        return False
                elif c == 45 and i < n and pattern[i] == ']':
                    pass  # a trailing hyphen is a literal
                elif not ((48 <= c and c <= 57) or (65 <= c and c <= 90) or (97 <= c and c <= 122) or c == 95 or c == 32 or c == 40 or c == 41 or c == 123 or c == 125 or c == 42 or c == 43 or c == 63 or c == 46 or c == 44 or c == 58 or c == 59 or c == 61 or c == 60 or c == 62 or c == 47 or c == 33 or c == 37 or c == 96 or c == 34 or c == 39):
                    return False
            if i == start or i >= n:
                return False
            i += 1
        elif c == 92:  # escaped atom or zero-width boundary
            if i >= n:
                return False
            c = ord(pattern[i])
            i += 1
            if c == 98 or c == 66:
                continue
            # Single-digit numbered backreferences. Do not admit octal or
            # ambiguous multi-digit escapes. Python compilation separately
            # verifies that the referenced capture is already closed.
            if 49 <= c and c <= 57:
                # Case-insensitive backreferences need full Unicode folding.
                if ignore_case:
                    return False
                if i < n and 48 <= ord(pattern[i]) and ord(pattern[i]) <= 57:
                    return False
                i = _quantifier_end(pattern, i, n)
                if i < 0:
                    return False
                continue
            if not (c == 119 or c == 87 or c == 100 or c == 68 or c == 115 or c == 83 or c == 110 or c == 114 or c == 116 or c == 102 or c == 97 or c == 118 or c == 46 or c == 40 or c == 41 or c == 123 or c == 125 or c == 43 or c == 42 or c == 63 or c == 94 or c == 36 or c == 124 or c == 91 or c == 93 or c == 92 or c == 45 or c == 47 or c == 39 or c == 34 or c == 35 or c == 38 or c == 126 or c == 32):
                return False
        elif c == 40:  # group opener, possibly a checked assertion
            if i < n and pattern[i] == '?':
                i += 1
                if i >= n:
                    return False
                if pattern[i] == '<':
                    i += 1
                    if i >= n or (pattern[i] != '=' and pattern[i] != '!'):
                        return False
                elif pattern[i] != ':' and pattern[i] != '=' and pattern[i] != '!':
                    return False
                i += 1
            continue
        elif c == 124 or c == 94 or c == 36:
            continue
        elif not ((48 <= c and c <= 57) or (65 <= c and c <= 90) or (97 <= c and c <= 122) or c == 95 or c == 32 or c == 46 or c == 44 or c == 58 or c == 59 or c == 61 or c == 60 or c == 62 or c == 47 or c == 33 or c == 37 or c == 35 or c == 96 or c == 34 or c == 39 or c == 45 or c == 41 or c == 64):
            return False
        i = _quantifier_end(pattern, i, n)
        if i < 0:
            return False
    return True


def _regex_fragment_boundary(fragment: str) -> bool:
    """A complete fragment, not a character class or unfinished group."""
    depth = 0
    in_class = False
    i = 0
    while i < len(fragment):
        c = ord(fragment[i])
        i += 1
        if c == 92:
            if i >= len(fragment):
                return False
            i += 1
        elif in_class:
            if c == 93:
                in_class = False
        elif c == 91:
            in_class = True
        elif c == 40:
            depth += 1
        elif c == 41:
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_class


def regex_escaped_template_syntax(prefix: str, suffix: str) -> bool:
    """One escaped literal hole between independent regex fragments.

    No syntax can cross the hole, even when it is empty. In particular,
    disallow a quantifier that could attach to the last interpolated atom.
    The caller separately checks Python syntax and capture references.
    """
    if len(prefix) + len(suffix) >= 256:
        return False
    if prefix.startswith('(?i') or suffix.startswith('(?i') or suffix.startswith('(?m') or suffix.startswith('(?s'):
        return False
    if len(suffix):
        first = ord(suffix[0])
        if first == 42 or first == 43 or first == 63 or first == 123:
            return False
    return (regex_literal_syntax(prefix) and regex_literal_syntax(suffix)
            and _regex_fragment_boundary(prefix) and _regex_fragment_boundary(suffix))


def _regex_outside_class(fragment: str) -> bool:
    """A hole cannot begin inside a bracket class or an escape."""
    in_class = False
    i = 0
    while i < len(fragment):
        c = ord(fragment[i])
        i += 1
        if c == 92:
            if i >= len(fragment):
                return False
            i += 1
        elif in_class:
            if c == 93:
                in_class = False
        elif c == 91:
            in_class = True
    return not in_class


def regex_match_template_syntax(prefix: str, suffix: str) -> bool:
    """A single escaped hole may occur inside a capturing group.

    No class, escape, quantifier or lookbehind can straddle the hole.
    The caller must check both assembled empty and nonempty patterns;
    this fragment check does not allocate a concatenated string.
    Case-insensitive dynamic literals need a separate Unicode fold proof.
    """
    if len(prefix) + len(suffix) >= 256:
        return False
    if prefix.startswith('(?i') or suffix.startswith('(?i') or suffix.startswith('(?m') or suffix.startswith('(?s'):
        return False
    if '(?<=' in prefix or '(?<!' in prefix or '(?<=' in suffix or '(?<!' in suffix:
        return False
    if len(suffix):
        first = ord(suffix[0])
        if first == 42 or first == 43 or first == 63 or first == 123:
            return False
    return (regex_literal_syntax(prefix) and regex_literal_syntax(suffix)
            and _regex_outside_class(prefix) and _regex_outside_class(suffix))


def _regex_width_add(a: int, b: int) -> int:
    if a < 0 or b < 0:
        return -1
    if a > 2147483647 - b:
        return -1
    return a + b


def _regex_width_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    if a < 0 or b < 0 or a > 2147483647 // b:
        return -1
    return a * b


def regex_pattern_groups(pattern: str) -> int:
    """Validate the admitted grammar, returning capture count or -1.

    The lexical scanner rejects syntax outside the bounded contract. This
    structural pass checks balanced groups, quantifier order, closed capture
    references and fixed-width lookbehind, without compiling another regex.
    Widths exceeding signed I are conservatively treated as unbounded; a
    lookbehind with such a width is rejected.
    """
    if not regex_literal_syntax(pattern):
        return -1
    n = len(pattern)
    i = 0
    if pattern.startswith('(?ims)'):
        i = 6
    elif pattern.startswith('(?im)') or pattern.startswith('(?is)') or pattern.startswith('(?ms)'):
        i = 5
    elif pattern.startswith('(?i)') or pattern.startswith('(?m)') or pattern.startswith('(?s)'):
        i = 4
    # Each group saves the enclosing branch/alternative widths, group kind,
    # capture number and enclosing lookbehind's first prohibited reference.
    stack: list[int] = []
    group_min: list[int] = []
    group_max: list[int] = []
    for j in range(64):
        group_min.append(-2)
        group_max.append(-2)
    groups = 0
    lo = 0
    hi = 0
    alt_lo = -2
    alt_hi = -2
    lookbehind = 64
    while i < n:
        c = ord(pattern[i])
        i += 1
        atom_lo = 1
        atom_hi = 1
        if c == 40:
            kind = 0  # capturing group
            if i < n and pattern[i] == '?':
                i += 1
                k = ord(pattern[i])
                i += 1
                if k == 58:
                    kind = 1
                elif k == 60:
                    kind = 3
                    i += 1
                else:
                    kind = 2
            group = 0
            if kind == 0:
                groups += 1
                if groups >= 64:
                    return -1
                group = groups
            stack.append(lo)
            stack.append(hi)
            stack.append(alt_lo)
            stack.append(alt_hi)
            stack.append(kind)
            stack.append(group)
            stack.append(lookbehind)
            if kind == 3 and lookbehind == 64:
                lookbehind = groups + 1
            lo = 0
            hi = 0
            alt_lo = -2
            alt_hi = -2
            continue
        if c == 124:
            if alt_lo == -2 or lo < alt_lo:
                alt_lo = lo
            if alt_hi == -2:
                alt_hi = hi
            elif alt_hi < 0 or hi < 0:
                alt_hi = -1
            elif hi > alt_hi:
                alt_hi = hi
            lo = 0
            hi = 0
            continue
        if c == 41:
            if len(stack) == 0:
                return -1
            if alt_lo != -2 and (lo < 0 or alt_lo < lo):
                lo = alt_lo
            if alt_hi == -1 or hi == -1:
                hi = -1
            elif alt_hi > hi:
                hi = alt_hi
            lookbehind = stack[len(stack)-1]
            stack.pop()
            group = stack[len(stack)-1]
            stack.pop()
            kind = stack[len(stack)-1]
            stack.pop()
            alt_hi = stack[len(stack)-1]
            stack.pop()
            alt_lo = stack[len(stack)-1]
            stack.pop()
            atom_lo = lo
            atom_hi = hi
            hi = stack[len(stack)-1]
            stack.pop()
            lo = stack[len(stack)-1]
            stack.pop()
            if kind == 0:
                group_min[group] = atom_lo
                group_max[group] = atom_hi
            if kind == 3 and (atom_lo < 0 or atom_lo != atom_hi):
                return -1
            if kind == 2 or kind == 3:
                atom_lo = 0
                atom_hi = 0
        elif c == 91:
            while i < n:
                k = ord(pattern[i])
                i += 1
                if k == 92:
                    i += 1
                elif k == 93:
                    break
        elif c == 92:
            k = ord(pattern[i])
            i += 1
            if k == 98 or k == 66:
                continue
            if 49 <= k and k <= 57:
                group = k - 48
                if group > groups or group >= lookbehind or group_min[group] == -2:
                    return -1
                atom_lo = group_min[group]
                atom_hi = group_max[group]
        elif c == 94 or c == 36:
            continue
        # Lexical validation already checked quantifier spelling. Decode its
        # bounds here, including the lazy suffix and reversed ranges.
        qlo = 1
        qhi = 1
        if i < n:
            k = ord(pattern[i])
            if k == 63 or k == 42 or k == 43:
                i += 1
                if k != 43:
                    qlo = 0
                if k != 63:
                    qhi = -1
            elif k == 123:
                i += 1
                qlo = 0
                while i < n and 48 <= ord(pattern[i]) and ord(pattern[i]) <= 57:
                    qlo = qlo * 10 + ord(pattern[i]) - 48
                    i += 1
                qhi = qlo
                if pattern[i] == ',':
                    i += 1
                    qhi = -1
                    if pattern[i] != '}':
                        qhi = 0
                        while i < n and 48 <= ord(pattern[i]) and ord(pattern[i]) <= 57:
                            qhi = qhi * 10 + ord(pattern[i]) - 48
                            i += 1
                i += 1
                if qhi >= 0 and qlo > qhi:
                    return -1
            if k == 63 or k == 42 or k == 43 or k == 123:
                if i < n and pattern[i] == '?':
                    i += 1
        lo = _regex_width_add(lo, _regex_width_mul(atom_lo, qlo))
        hi = _regex_width_add(hi, _regex_width_mul(atom_hi, qhi))
    if len(stack) != 0:
        return -1
    return groups


def regex_replacement_valid(text: str, groups: int) -> bool:
    """Validate the exact bounded numbered replacement-template contract."""
    n = len(text)
    if n > 4096 or groups < 0 or groups >= 64:
        return False
    i = 0
    while i < n:
        c = ord(text[i])
        i += 1
        if c == 0 or 55296 <= c and c <= 57343:
            return False
        if c != 92:
            continue
        if i >= n:
            return False
        c = ord(text[i])
        i += 1
        if 49 <= c and c <= 57:
            if c - 48 > groups or i < n and 48 <= ord(text[i]) and ord(text[i]) <= 57:
                return False
        elif c == 103:
            if i >= n or text[i] != '<':
                return False
            i += 1
            start = i
            g = 0
            while i < n and 48 <= ord(text[i]) and ord(text[i]) <= 57:
                g = g * 10 + ord(text[i]) - 48
                i += 1
                if i - start > 2:
                    return False
            if i == start or i >= n or text[i] != '>' or g > groups:
                return False
            i += 1
        elif c != 92 and c != 110 and c != 114 and c != 116 and c != 102 and c != 97 and c != 118 and c != 98:
            return False
    return True


def regex_predicate_valid(text: str, groups: int) -> bool:
    """Validate the postfix capture-predicate wire without regex or split."""
    n = len(text)
    if n == 0 or n > 4096 or groups < 0 or groups >= 64:
        return False
    i = 0
    depth = 0
    tokens = 0
    while i < n:
        tokens += 1
        if tokens > 32:
            return False
        c = ord(text[i])
        if c == 33 or c == 38 or c == 124:
            i += 1
            if c == 33:
                if depth < 1:
                    return False
            else:
                if depth < 2:
                    return False
                depth -= 1
        else:
            start = i
            g = 0
            while i < n and 48 <= ord(text[i]) and ord(text[i]) <= 57:
                g = g * 10 + ord(text[i]) - 48
                i += 1
                if i - start > 2:
                    return False
            if i == start or i >= n or text[i] != ':' or g > groups:
                return False
            i += 1
            depth += 1
            if i < n and text[i] == 'd' and (i + 1 == n or text[i+1] == ';'):
                i += 1
            else:
                digits = 0
                choices = 1
                while i < n and text[i] != ';':
                    c = ord(text[i])
                    i += 1
                    if c == 44:
                        if digits % 2 != 0:
                            return False
                        digits = 0
                        choices += 1
                        if choices > 64:
                            return False
                    elif 48 <= c and c <= 57 or 97 <= c and c <= 102:
                        digits += 1
                    else:
                        return False
                if digits % 2 != 0:
                    return False
        if i < n:
            if text[i] != ';' or i + 1 == n:
                return False
            i += 1
    return depth == 1


def regex_search_truth_syntax(pattern: str) -> bool:
    """Original narrow search-truth grammar, without a meta-regex."""
    n = len(pattern)
    if n > 256:
        return False
    i = 0
    while i < n:
        c = ord(pattern[i])
        i += 1
        if c == 91:
            start = i
            while i < n and pattern[i] != ']':
                if i + 2 < n and (pattern[i:i+3] == 'A-Z' or pattern[i:i+3] == 'a-z' or pattern[i:i+3] == '0-9'):
                    i += 3
                    continue
                k = ord(pattern[i])
                i += 1
                if not (48 <= k and k <= 57 or 65 <= k and k <= 90 or 97 <= k and k <= 122 or k == 95):
                    return False
            if i == start or i >= n:
                return False
            i += 1
        elif c == 92:
            if i >= n:
                return False
            c = ord(pattern[i])
            i += 1
            if c == 98 or c == 66:
                continue
            if not (c == 119 or c == 87 or c == 100 or c == 68 or c == 115 or c == 83 or c == 46 or c == 40 or c == 41 or c == 123 or c == 125 or c == 43 or c == 42 or c == 63 or c == 94 or c == 36 or c == 124 or c == 91 or c == 93 or c == 92):
                return False
        elif c == 40 or c == 41 or c == 124 or c == 94 or c == 36:
            continue
        elif not (48 <= c and c <= 57 or 65 <= c and c <= 90 or 97 <= c and c <= 122 or c == 95 or c == 32 or c == 46):
            return False
        if i < n:
            k = ord(pattern[i])
            if k == 63 or k == 42 or k == 43:
                i += 1
    return True
