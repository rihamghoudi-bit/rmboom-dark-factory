"""Version syntax and order for the four ecosystems (spec stage 2, "Versions")."""
import functools
import re

ECOSYSTEMS = ('plain', 'wren', 'heron', 'crane')
LONGEST = 64
_N = r'(?:0|[1-9][0-9]{0,8})'
_PLAIN = re.compile(rf'({_N})\.({_N})\.({_N})')
_ID = r'[0-9A-Za-z-]+'
_WREN = re.compile(rf'({_N})\.({_N})\.({_N})(?:-({_ID}(?:\.{_ID})*))?(?:\+{_ID}(?:\.{_ID})*)?')
_HERON = re.compile(rf'(?:({_N})!)?({_N}(?:\.{_N}){{0,4}})(?:(a|b|rc)({_N})|\.(post|dev)({_N}))?')
_CRANE = re.compile(rf'(?:({_N}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?')
_RANK = {'dev': 0, 'a': 1, 'b': 2, 'rc': 3, None: 4, 'post': 5}
_DIGITS_ASCII = re.compile(r'[0-9]+')


def _plain(text):
    m = _PLAIN.fullmatch(text)
    if not m:
        raise ValueError(text)
    return tuple(int(g) for g in m.groups())


def _wren(text):
    m = _WREN.fullmatch(text)
    if not m:
        raise ValueError(text)
    core = tuple(int(g) for g in m.groups()[:3])
    if m.group(4) is None:
        return core, 1, ()
    ids = []
    for ident in m.group(4).split('.'):
        if _DIGITS_ASCII.fullmatch(ident):
            if not re.fullmatch(_N, ident):
                raise ValueError(text)
            ids.append((1, int(ident), ''))       # numeric: newer than any alphanumeric
        else:
            ids.append((0, 0, ident))
    return core, 0, tuple(ids)


def _heron(text):
    m = _HERON.fullmatch(text)
    if not m:
        raise ValueError(text)
    epoch, release, pre, pre_n, other, other_n = m.groups()
    nums = [int(x) for x in release.split('.')]
    while nums and nums[-1] == 0:
        nums.pop()
    kind, n = (pre, pre_n) if pre else (other, other_n)
    return int(epoch or 0), tuple(nums), _RANK[kind], int(n or 0)


def _cw(ch):
    if ch == '~':
        return -1
    if ch == '.':
        return 300
    if ch == '+':
        return 301
    return ord(ch)


def _part(text):
    runs = []
    for letters, digits in re.findall(r'([^0-9]*)([0-9]*)', text):
        if letters or digits:
            runs.append((tuple(_cw(c) for c in letters) + (0,), int(digits or 0)))
    runs.append(((0,), 0))
    return tuple(runs)


def _crane(text):
    m = _CRANE.fullmatch(text)
    if not m or re.search(r'[0-9]{10}', text):
        raise ValueError(text)
    epoch, upstream, revision = m.groups()
    return int(epoch or 0), _part(upstream), _part(revision or '0')


_ORDERS = {'plain': _plain, 'wren': _wren, 'heron': _heron, 'crane': _crane}


@functools.lru_cache(maxsize=65536)
def order(ecosystem, text):
    """Sort key of `text` in `ecosystem`; ValueError when it is not one of its versions."""
    if ecosystem not in _ORDERS or not isinstance(text, str) or len(text) > LONGEST \
            or not text.isascii():
        raise ValueError(text)
    return _ORDERS[ecosystem](text)
