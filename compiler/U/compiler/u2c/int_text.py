"""Exact private constant arithmetic on canonical signed hexadecimal text.

Inputs and outputs have Python hex(int)'s form: 0x0, 0xabc, or -0xabc.
Only bounded digit/carry/index arithmetic is used, so native compilation never
narrows the represented integer to a machine word. These helpers are internal
and require canonical inputs; they are not general string parsers.
"""

_HEX = '0123456789abcdef'


def _hex_digit(char: str) -> int:
    code = ord(char)
    if code <= 57:
        return code - 48
    return code - 87


def _hex_magnitude(value: str) -> str:
    if value.startswith('-'):
        return value[3:]
    return value[2:]


def _hex_compare_magnitudes(left: str, right: str) -> int:
    if len(left) < len(right):
        return -1
    if len(left) > len(right):
        return 1
    if left < right:
        return -1
    if left > right:
        return 1
    return 0


def _hex_add_magnitudes(left: str, right: str) -> str:
    digits: list[str] = []
    aa = len(left) - 1
    bb = len(right) - 1
    carry = 0
    while aa >= 0 or bb >= 0 or carry > 0:
        value = carry
        if aa >= 0:
            value += _hex_digit(left[aa])
            aa -= 1
        if bb >= 0:
            value += _hex_digit(right[bb])
            bb -= 1
        digits.append(_HEX[value % 16])
        carry = value // 16
    result = ''
    pos = len(digits) - 1
    while pos >= 0:
        result += digits[pos]
        pos -= 1
    return result


def _hex_sub_magnitudes(left: str, right: str) -> str:
    # Precondition: left >= right. Borrow is at most one.
    digits: list[str] = []
    aa = len(left) - 1
    bb = len(right) - 1
    borrow = 0
    while aa >= 0:
        value = _hex_digit(left[aa]) - borrow
        aa -= 1
        if bb >= 0:
            value -= _hex_digit(right[bb])
            bb -= 1
        borrow = 0
        if value < 0:
            value += 16
            borrow = 1
        digits.append(_HEX[value])
    end = len(digits) - 1
    while end > 0 and digits[end] == '0':
        end -= 1
    result = ''
    pos = end
    while pos >= 0:
        result += digits[pos]
        pos -= 1
    return result


def hex_negate(value: str) -> str:
    if value == '0x0':
        return value
    if value.startswith('-'):
        return value[1:]
    return '-' + value


def hex_add(left: str, right: str) -> str:
    aa = _hex_magnitude(left)
    bb = _hex_magnitude(right)
    negative = left.startswith('-')
    magnitude = ''
    if negative == right.startswith('-'):
        magnitude = _hex_add_magnitudes(aa, bb)
    else:
        order = _hex_compare_magnitudes(aa, bb)
        if order == 0:
            return '0x0'
        if order > 0:
            magnitude = _hex_sub_magnitudes(aa, bb)
        else:
            magnitude = _hex_sub_magnitudes(bb, aa)
            negative = right.startswith('-')
    if negative:
        return '-0x' + magnitude
    return '0x' + magnitude


def hex_subtract(left: str, right: str) -> str:
    return hex_add(left, hex_negate(right))


def hex_multiply(left: str, right: str) -> str:
    if left == '0x0' or right == '0x0':
        return '0x0'
    aa = _hex_magnitude(left)
    bb = _hex_magnitude(right)
    left_digits: list[int] = []
    right_digits: list[int] = []
    for pos in range(len(aa)):
        left_digits.append(_hex_digit(aa[pos]))
    for pos in range(len(bb)):
        right_digits.append(_hex_digit(bb[pos]))
    result_digits: list[int] = []
    for pos in range(len(left_digits) + len(right_digits)):
        result_digits.append(0)
    row = len(left_digits) - 1
    while row >= 0:
        column = len(right_digits) - 1
        carry = 0
        while column >= 0:
            pos = row + column + 1
            value = result_digits[pos] + left_digits[row] * right_digits[column] + carry
            result_digits[pos] = value % 16
            carry = value // 16
            column -= 1
        result_digits[row] = carry
        row -= 1
    start = 0
    while start < len(result_digits) - 1 and result_digits[start] == 0:
        start += 1
    result = '0x'
    if left.startswith('-') != right.startswith('-'):
        result = '-0x'
    for pos in range(start, len(result_digits)):
        result += _HEX[result_digits[pos]]
    return result
