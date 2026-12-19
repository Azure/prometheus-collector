#!/usr/bin/env python3
"""Release-train terminal allowlist: a PreToolUse hook for RunInTerminal.

Reads the hook input JSON on stdin and prints one JSON line: {"ok": true}, or a
deny whose reason names one rule below. It decides from the command string
alone and is defense in depth only: python3, awk, sed and helper bodies can
still do whatever the sandbox allows. Rules, limits and how to regenerate the
hook YAML: tools/release-train/agent/README.md, section 7.

Rule IDs:
R-INPUT        invalid hook input
R-INTERNAL     an unexpected exception in the hook
R-SYNTAX       unbalanced quotes, brackets or braces, an unterminated heredoc,
               or anything else the tokenizer can't parse
R-UNSUPPORTED  case, select, coproc, & (background)
R-DYNAMIC      a command word containing $, a backtick, /, * or ?
R-HEREDOC      an unquoted heredoc containing $(, a backtick or a line that
               ends in a backslash
R-COMMAND      a command that isn't allowed
R-SOURCE       source or . whose argument doesn't end in /env.sh or /rt.sh
R-SLEEP        sleep with anything but one literal number up to 60
R-WRAPPER      a timeout or xargs the hook can't parse
R-PYTHON       python3 -m with a module other than json.tool
R-AZ           an az command other than the four allowed
R-CURL-OPTION  curl -X other than GET, HEAD or POST; -T, -K, --next,
               --variable or --expand-*; a dynamic or abbreviated checked option
R-CURL-WRITE   a curl body or -X POST with a URL that isn't literal or isn't
               one of the three query endpoints
R-GIT          git -c; a global option or subcommand not allowed; -u, -c,
               --upload-pack, --template, --config or --separate-git-dir on
               clone, fetch or ls-remote; git grep -O; git apply --unsafe-paths
R-FIND         find with -exec, -execdir, -ok, -okdir, -delete, -fprint* or -fls
R-WRITE        a literal absolute write target outside /root/release-train/,
               ~/release-train/ and /tmp/, other than /dev/null, /dev/stdout
               and /dev/stderr
"""

import json
import posixpath
import re
import sys

HELPERS = frozenset("""
ado amw chk feedauth g getrpm ghget inp la mm msgs names plan rpmx say
tasklog title tok unblock worst
""".split())

PROGRAMS = frozenset("""
source . cd export local declare unset set shift return exit break continue
read echo printf test [ true false : command sleep timeout xargs python3 az
curl git jq grep egrep awk sed sort uniq head tail wc cut tr tee paste comm
column nl rev tac seq date basename dirname realpath readlink mktemp sha256sum
md5sum base64 xxd od cmp diff ls stat du df find cat cp mv rm mkdir touch
unzip tar gzip gunzip zcat xz zstd bsdtar rpm2cpio cpio file readelf objdump
strings nm
""".split())

REASON = ("release-train terminal allowlist: %s. Use only the commands in the "
          "skill's Release-train worker mode.")

_OPS = ('<<<', '<<-', '<<', '<>', '<&', '<', '>>', '>|', '>&', '>', '&&', '&>>',
        '&>', '&', '||', '|&', '|', ';;', ';&', ';', '(', ')')
_REDIR = frozenset(('<<<', '<<-', '<<', '<>', '<&', '<', '>>', '>|', '>&', '>',
                    '&>>', '&>'))
_ANSI = {'n': '\n', 't': '\t', 'r': '\r', '\\': '\\', "'": "'", '"': '"',
         'e': '\x1b', 'E': '\x1b', 'a': '\a', 'v': '\v', 'f': '\f', 'b': '\b'}
_ASSIGN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=')
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_FNAME = re.compile(r'[A-Za-z_][A-Za-z0-9_.:-]*\Z')
_FD = re.compile(r'[0-9]+(?=[<>])')
_DUP = re.compile(r'(?:[0-9]+-?|-)\Z')
_SLEEP = re.compile(r'[0-9]+(?:\.[0-9]+)?\Z')
_DUR = re.compile(r'[0-9]+(?:\.[0-9]+)?[smhd]?\Z')
_OLD = re.compile(r'[A-Za-z]+\Z')
_Q = r'(?:\?[^#]*)?\Z'
_SEG = r'(?!\.+/)[A-Za-z0-9_().-]+'
_POST_URLS = (
    re.compile(r'(?i:https://[a-z0-9-]+\.[a-z0-9-]+\.prometheus\.monitor\.azure\.com)'
               r'/api/v1/(?:query|query_range)' + _Q),
    re.compile(r'(?i)https://management\.azure\.com/subscriptions/' + _SEG +
               '/resourceGroups/' + _SEG +
               r'/providers/Microsoft\.OperationalInsights/workspaces/' + _SEG +
               '/api/query' + _Q),
    re.compile(r'(?i:https://[a-z0-9-]+\.[a-z0-9-]+\.grafana\.azure\.com)'
               r'/api/ds/query' + _Q),
)
_AZ = (('login', '--identity'), ('account', 'show'),
       ('account', 'get-access-token'), ('version',))
_FINDX = frozenset(('-exec', '-execdir', '-ok', '-okdir', '-delete', '-fls'))
_WOPTS = {'tee': ('', ()), 'rm': ('', ()), 'mkdir': ('m', ('mode',)),
          'touch': ('dtr', ('date', 'reference', 'time'))}
# xargs long options: 1 takes a value, 2 takes an optional =value, 0 is a flag.
_XARGS = {'arg-file': 1, 'delimiter': 1, 'max-args': 1, 'max-procs': 1,
          'max-chars': 1, 'process-slot-var': 1, 'eof': 2, 'replace': 2,
          'max-lines': 2, 'null': 0, 'interactive': 0, 'no-run-if-empty': 0,
          'verbose': 0, 'exit': 0, 'show-limits': 0, 'open-tty': 0, 'help': 0,
          'version': 0}
_CURL_SV = 'AbcCdDeEFHKmoPQrtTuUwxXyYz'
_CURL_SL = {'d': 'data', 'F': 'form', 'X': 'request', 'o': 'output',
            'D': 'dump-header', 'c': 'cookie-jar', 'T': 'upload-file',
            'K': 'config', 'G': 'get', ':': 'next'}
_CURL_LV = frozenset("""
url data data-ascii data-binary data-raw data-urlencode json form form-string
header request output user-agent user cookie cookie-jar max-time
connect-timeout retry retry-delay retry-max-time write-out dump-header proxy
range referer oauth2-bearer cacert capath cert key resolve connect-to
max-filesize limit-rate trace trace-ascii stderr libcurl etag-save
etag-compare hsts alt-svc output-dir upload-file config variable url-query
proto proto-redir interface unix-socket abstract-unix-socket max-redirs
speed-limit speed-time time-cond continue-at proxy-header aws-sigv4
netrc-file pinnedpubkey dns-servers local-port ciphers tls-max
create-file-mode keepalive-time expect100-timeout preproxy proxy-user
cert-type key-type pass
""".split())
_CURL_OUT = frozenset("""
output dump-header cookie-jar trace trace-ascii stderr libcurl etag-save hsts
alt-svc output-dir
""".split())
_CURL_BAD = frozenset(('upload-file', 'config', 'next', 'variable'))
_CURL_SENS = _CURL_OUT | _CURL_BAD | frozenset("""
request url get json form form-string data data-ascii data-binary data-raw
data-urlencode
""".split())
_GIT_SUB = frozenset("""
clone fetch log show diff apply checkout switch restore worktree
sparse-checkout rev-parse rev-list ls-files ls-tree ls-remote merge-base
cat-file status grep describe for-each-ref show-ref add
""".split())
_GIT_WT = frozenset(('clone', 'apply', 'checkout', 'switch', 'restore',
                     'sparse-checkout', 'worktree'))
_GIT_BAD = ('upload-pack', 'template', 'config', 'separate-git-dir')
_GIT_CV = ('depth', 'branch', 'origin', 'reference', 'reference-if-able', 'jobs',
           'shallow-since', 'shallow-exclude', 'filter', 'server-option',
           'bundle-uri', 'ref-format')


class Deny(Exception):
    def __init__(self, rule):
        Exception.__init__(self, rule)
        self.rule = rule


class _T(object):
    """A token: W word, OP operator, R redirection, NL newline or EOF.

    A word's value is its text after quote removal, or None when it contains
    an expansion; prefix and suffix are the static text before the first and
    after the last expansion. A redirection's value is its fd digits.
    """

    def __init__(self, kind, pos, raw='', value=None, prefix='', suffix=''):
        self.kind, self.pos, self.raw = kind, pos, raw
        self.value, self.prefix, self.suffix = value, prefix, suffix


class _Acc(object):
    def __init__(self):
        self.v, self.p = [], None

    def lit(self, t):
        self.v.append(t)

    def exp(self):
        if self.p is None:
            self.p = ''.join(self.v)
        self.v = []


def _isop(t, *ops):
    return t.kind == 'OP' and t.raw in ops


def _isw(t, *words):
    return t.kind == 'W' and t.raw in words


def _sub(w, j):
    """The rest of word w from index j of its static text."""
    if w.value is not None:
        return _T('W', w.pos, w.value[j:], w.value[j:], w.value[j:], w.value[j:])
    return _T('W', w.pos, '$', None, w.prefix[j:], w.suffix)


def _path_ok(p):
    if p[:1] == '~':
        if p != '~' and p[:2] != '~/':
            raise Deny('R-WRITE')
        p = '/root' + p[1:]
    if p[:1] != '/':
        return
    q = posixpath.normpath(p)
    if q in ('/dev/null', '/dev/stdout', '/dev/stderr'):
        return
    for r in ('/tmp', '/root/release-train'):
        if q == r or q.startswith(r + '/'):
            return
    raise Deny('R-WRITE')


def _w(t):
    """Check a write target: a literal path, or the static start of a dynamic one."""
    if t is None:
        return
    if t.value is not None:
        return _path_ok(t.value)
    p = t.prefix
    if p[:1] in ('/', '~'):
        k = p.rfind('/')
        _path_ok(p[:k + 1] if k >= 0 else p)


class _P(object):
    """Recursive-descent parser over one command string.

    stack holds the pending heredocs of each substitution level; funcs is the
    set of functions defined so far (shared with backtick sub-parsers).
    """

    def __init__(self, s, funcs, sub=False):
        self.s, self.n, self.i, self.tok = s, len(s), 0, None
        self.stack, self.funcs, self.sub = [[]], funcs, sub

    # ---- lexer ----

    def _bn(self, j):
        while self.s.startswith('\\\n', j):
            j += 2
        return j

    def _at(self, j):
        j = self._bn(j)
        return self.s[j:j + 1], j

    def _skip(self, i):
        s, n = self.s, self.n
        while i < n:
            if s[i] in ' \t':
                i += 1
            elif s.startswith('\\\n', i):
                i += 2
            elif s[i] == '#':
                j = s.find('\n', i)
                i = n if j < 0 else j
            else:
                break
        return i

    def _peek(self):
        if self.tok is None:
            self.tok = self._lex()
        return self.tok

    def _take(self):
        t = self._peek()
        self.tok = None
        return t

    def _expect(self, r):
        t = self._take()
        if t.kind not in ('W', 'OP') or t.raw != r:
            raise Deny('R-SYNTAX')

    def _lex(self, rx=False):
        s, n = self.s, self.n
        i = self._skip(self.i)
        if i >= n:
            self.i = n
            return _T('EOF', i)
        if s[i] == '\n':
            self.i = i + 1
            self._gather()
            return _T('NL', i)
        fd, j = '', i
        m = _FD.match(s, i)
        if m and s[m.end() + 1:m.end() + 2] != '(':
            fd, j = m.group(), m.end()
        c = s[j]
        if (c in '<>&|;()' and not (c in '<>' and self._at(j + 1)[0] == '(')
                and not (rx and c == '(')):
            got, ends, k = '', [], j
            while len(got) < 3:
                ch, k = self._at(k)
                if not ch:
                    break
                got += ch
                k += 1
                ends.append(k)
            op = next(o for o in _OPS if got.startswith(o))
            if op in (';;', ';&'):
                raise Deny('R-SYNTAX')
            self.i = ends[len(op) - 1]
            if op in _REDIR:
                return _T('R', i, op, fd)
            return _T('OP', i, op)
        e, a = self._word(i, rx)
        self.i = e
        raw = s[i:e].replace('\\\n', '')
        if a.p is None:
            v = ''.join(a.v)
            return _T('W', i, raw, v, v, v)
        return _T('W', i, raw, None, a.p, ''.join(a.v))

    def _word(self, i, rx=False):
        s, n = self.s, self.n
        a, st, d = _Acc(), i, 0
        while i < n:
            c = s[i]
            if c == '\\':
                if s.startswith('\\\n', i):
                    i += 2
                    continue
                a.lit(s[i + 1:i + 2] or '\\')
                i += 2
            elif c == "'":
                j = s.find("'", i + 1)
                if j < 0:
                    raise Deny('R-SYNTAX')
                a.lit(s[i + 1:j])
                i = j + 1
            elif c == '"':
                i = self._dq(i + 1, a)
            elif c == '`':
                i = self._bq(i + 1, False)
                a.exp()
            elif c == '$':
                i = self._dollar(i, a, False)
            elif c in '<>' and self._at(i + 1)[0] == '(':
                i = self._comsub(self._at(i + 1)[1] + 1)
                a.exp()
            elif rx and (c == '(' or (d and c in ' \t;&|<>)')):
                d += {'(': 1, ')': -1}.get(c, 0)
                a.lit(c)
                i += 1
            elif c in ' \t\n;&|()<>':
                if c == '(' and _ASSIGN.fullmatch(s[st:i].replace('\\\n', '')):
                    i = self._compound(i + 1)
                    a.exp()
                    continue
                break
            else:
                a.lit(c)
                i += 1
        return min(i, n), a

    def _compound(self, i):
        if any(self.stack):
            raise Deny('R-SYNTAX')
        self.i = i
        while True:
            t = self._lex()
            if _isop(t, ')'):
                return self.i
            if t.kind not in ('W', 'NL'):
                raise Deny('R-SYNTAX')

    def _dq(self, i, a):
        s, n = self.s, self.n
        while i < n:
            c = s[i]
            if c == '"':
                return i + 1
            if c == '\\' and s[i + 1:i + 2] in ('\n', '$', '`', '"', '\\'):
                if s[i + 1] != '\n':
                    a.lit(s[i + 1])
                i += 2
            elif c == '$':
                i = self._dollar(i, a, True)
            elif c == '`':
                i = self._bq(i + 1, True)
                a.exp()
            else:
                a.lit(c)
                i += 1
        raise Deny('R-SYNTAX')

    def _dollar(self, i, a, dq):
        c, j = self._at(i + 1)
        if c == '(':
            c2, k = self._at(j + 1)
            e = self._arith(k + 1) if c2 == '(' else None
            if e is None:
                e = self._comsub(j + 1)
        elif c == '{':
            e = self._brace(j + 1)
        elif c == '[':
            raise Deny('R-SYNTAX')
        elif c == "'" and not dq:
            return self._ansi(j + 1, a)
        elif c == '"' and not dq:
            return self._dq(j + 1, a)
        elif c and c in '0123456789@*#?$!-':
            e = j + 1
        elif c and _NAME.match(c):
            e = _NAME.match(self.s, j).end()
        else:
            a.lit('$')
            return i + 1
        a.exp()
        return e

    def _ansi(self, i, a):
        s, n = self.s, self.n
        while i < n:
            c = s[i]
            if c == "'":
                return i + 1
            if c == '\\':
                d = s[i + 1:i + 2]
                if d not in _ANSI:
                    raise Deny('R-SYNTAX')
                a.lit(_ANSI[d])
                i += 2
            else:
                a.lit(c)
                i += 1
        raise Deny('R-SYNTAX')

    def _brace(self, i):
        s, n = self.s, self.n
        if self._at(i)[0] in (' ', '\t', '\n', '|'):
            raise Deny('R-SYNTAX')
        while i < n:
            c = s[i]
            if c == '}':
                return i + 1
            if c in "{'":
                raise Deny('R-SYNTAX')
            if c == '\\':
                i += 2
            elif c == '"':
                i = self._dq(i + 1, _Acc())
            elif c == '$':
                i = self._dollar(i, _Acc(), True)
            elif c == '`':
                i = self._bq(i + 1, True)
            else:
                i += 1
        raise Deny('R-SYNTAX')

    def _bq(self, i, dq):
        s, n = self.s, self.n
        out = []
        while i < n:
            c = s[i]
            if c == '`':
                _P(''.join(out), self.funcs, True).run()
                return i + 1
            d = s[i + 1:i + 2]
            if c == '\\' and d and (d in '$`\\' or (dq and d == '"')):
                out.append(d)
                i += 2
            else:
                out.append(c)
                i += 1
        raise Deny('R-SYNTAX')

    def _comsub(self, i):
        self.stack.append([])
        self.i = i
        self._list((')',))
        t = self._take()
        if not _isop(t, ')') or self.stack.pop():
            raise Deny('R-SYNTAX')
        return self.i

    def _arith(self, i):
        """End of an arithmetic $(( or (( body, or None if it isn't one."""
        s, n = self.s, self.n
        d = 0
        while i < n:
            c = s[i]
            if c == '\\':
                i += 2
            elif c == '(':
                d += 1
                i += 1
            elif c == ')' and d:
                d -= 1
                i += 1
            elif c == ')':
                c2, j = self._at(i + 1)
                return j + 1 if c2 == ')' else None
            elif c == "'":
                j = s.find("'", i + 1)
                if j < 0:
                    raise Deny('R-SYNTAX')
                i = j + 1
            elif c == '"':
                i = self._dq(i + 1, _Acc())
            elif c == '$':
                i = self._dollar(i, _Acc(), True)
            elif c == '`':
                i = self._bq(i + 1, True)
            else:
                i += 1
        raise Deny('R-SYNTAX')

    def _gather(self):
        """Read the bodies of the heredocs pending on the line just ended."""
        if any(self.stack[:-1]):
            raise Deny('R-SYNTAX')
        s, n, i = self.s, self.n, self.i
        for delim, strip, quoted in self.stack[-1]:
            while True:
                if i >= n:
                    raise Deny('R-SYNTAX')
                j = s.find('\n', i)
                e = n if j < 0 else j
                line = s[i:e]
                i = e + 1
                if strip:
                    line = line.lstrip('\t')
                if line == delim:
                    break
                if not quoted and ('$(' in line or '`' in line or line.endswith('\\')):
                    raise Deny('R-HEREDOC')
        del self.stack[-1][:]
        self.i = min(i, n)

    # ---- grammar ----

    def run(self):
        self._list((), not self.sub)
        if self._take().kind != 'EOF' or any(self.stack):
            raise Deny('R-SYNTAX')

    def _nls(self):
        while self._peek().kind == 'NL':
            self._take()

    def _list(self, stops, top=False):
        k = 0
        while True:
            self._nls()
            t = self._peek()
            if t.kind == 'EOF' or (t.kind in ('W', 'OP') and t.raw in stops):
                return k
            self._and_or(top)
            k += 1
            t = self._peek()
            if _isop(t, '&'):
                raise Deny('R-UNSUPPORTED')
            if _isop(t, ';'):
                self._take()
            elif t.kind != 'NL':
                return k

    def _body(self, stops):
        if not self._list(stops):
            raise Deny('R-SYNTAX')
        t = self._take()
        if t.kind not in ('W', 'OP') or t.raw not in stops:
            raise Deny('R-SYNTAX')
        return t.raw

    def _and_or(self, top):
        self._pipeline(top)
        while _isop(self._peek(), '&&', '||'):
            self._take()
            self._nls()
            self._pipeline(False)

    def _pipeline(self, top):
        neg = _isw(self._peek(), '!')
        if neg:
            self._take()
        name = self._command()
        piped = False
        while _isop(self._peek(), '|', '|&'):
            self._take()
            self._nls()
            self._command()
            piped = True
        if name and top and not neg and not piped:
            self.funcs.add(name)

    def _command(self):
        """Parse one command; return the name of a function it defines."""
        t = self._peek()
        k, r = t.kind, t.raw
        if k == 'R':
            return self._simple()
        if k == 'OP' and r == '(':
            self._take()
            c, j = self._at(t.pos + 1)
            e = self._arith(j + 1) if c == '(' else None
            if e is None:
                self.i = t.pos + 1
                self._body((')',))
            else:
                self.i = e
        elif k != 'W':
            raise Deny('R-SYNTAX')
        elif r == '{':
            self._take()
            self._body(('}',))
        elif r == 'if':
            self._take()
            while True:
                self._body(('then',))
                r = self._body(('elif', 'else', 'fi'))
                if r == 'else':
                    r = self._body(('fi',))
                if r == 'fi':
                    break
        elif r in ('while', 'until'):
            self._take()
            self._body(('do',))
            self._body(('done',))
        elif r == 'for':
            self._take()
            self._for()
        elif r == '[[':
            self._take()
            self._cond()
        elif r == 'function':
            self._take()
            t = self._take()
            if t.kind != 'W' or not _FNAME.match(t.raw):
                raise Deny('R-SYNTAX')
            if _isop(self._peek(), '('):
                self._take()
                self._expect(')')
            self._fbody()
            return t.raw
        elif r in ('case', 'select', 'coproc'):
            raise Deny('R-UNSUPPORTED')
        elif r in ('then', 'elif', 'else', 'fi', 'do', 'done', '}', 'esac'):
            raise Deny('R-SYNTAX')
        else:
            return self._simple()
        self._redirs()
        return None

    def _for(self):
        t = self._peek()
        if _isop(t, '('):
            self._take()
            c, j = self._at(t.pos + 1)
            e = self._arith(j + 1) if c == '(' else None
            if e is None:
                raise Deny('R-SYNTAX')
            self.i = e
        else:
            t = self._take()
            if t.kind != 'W' or not _NAME.fullmatch(t.raw):
                raise Deny('R-SYNTAX')
            self._nls()
            if _isw(self._peek(), 'in'):
                self._take()
                while self._peek().kind == 'W':
                    self._take()
        if _isop(self._peek(), ';'):
            self._take()
        self._nls()
        self._expect('do')
        self._body(('done',))

    def _cond(self):
        while True:
            t = self._take()
            if t.kind == 'W':
                if t.raw == ']]':
                    return
                if t.raw == '=~' and self._lex(True).kind != 'W':
                    raise Deny('R-SYNTAX')
            elif not (t.kind == 'NL' or _isop(t, '&&', '||', '(', ')')
                      or (t.kind == 'R' and t.raw in ('<', '>') and not t.value)):
                raise Deny('R-SYNTAX')

    def _fbody(self):
        self._nls()
        t = self._peek()
        if not (_isop(t, '(') or _isw(t, '{', 'if', 'while', 'until', 'for', '[[',
                                      'case', 'select')):
            raise Deny('R-SYNTAX')
        self._command()

    def _simple(self):
        words, first = [], True
        while True:
            t = self._peek()
            if t.kind == 'R':
                self._redir(self._take())
            elif t.kind != 'W':
                break
            else:
                self._take()
                if not words and _ASSIGN.match(t.raw):
                    pass
                elif first and _isop(self._peek(), '('):
                    if not _FNAME.match(t.raw):
                        raise Deny('R-SYNTAX')
                    self._take()
                    self._expect(')')
                    self._fbody()
                    return t.raw
                else:
                    words.append(t)
            first = False
        if words:
            self._cmd(words)
        return None

    def _redirs(self):
        while self._peek().kind == 'R':
            self._redir(self._take())

    def _redir(self, t):
        w = self._take()
        if w.kind != 'W':
            raise Deny('R-SYNTAX')
        op = t.raw
        if op in ('<<', '<<-'):
            if w.value is None or '$' in w.raw or '`' in w.raw:
                raise Deny('R-SYNTAX')
            quoted = any(c in w.raw for c in '\'"\\')
            self.stack[-1].append((w.value, op == '<<-', quoted))
        elif op in ('>', '>>', '>|', '&>', '&>>', '<>'):
            _w(w)
        elif op == '>&' and not _DUP.match(w.value or ''):
            _w(w)

    # ---- commands ----

    def _cmd(self, words):
        t = words[0]
        if t.value is None or any(c in t.raw for c in '$`/*?'):
            raise Deny('R-DYNAMIC')
        if t.value not in self.funcs and t.value not in HELPERS:
            self._prog(t.value, words[1:])

    def _prog(self, name, a):
        if name not in PROGRAMS:
            raise Deny('R-COMMAND')
        if name in ('source', '.'):
            if not (a and a[0].suffix.endswith(('/env.sh', '/rt.sh'))):
                raise Deny('R-SOURCE')
        elif name == 'command':
            if not a or a[0].value != '-v':
                raise Deny('R-COMMAND')
        elif name == 'sleep':
            v = a[0].value if len(a) == 1 else None
            if v is None or not _SLEEP.match(v) or float(v) > 60:
                raise Deny('R-SLEEP')
        elif name == 'unset':
            for w in a:
                if w.value is None:
                    self.funcs.clear()
                self.funcs.discard(w.value)
        elif name in ('timeout', 'xargs'):
            k = _timeout(a) if name == 'timeout' else _xargs(a)
            if k < len(a):
                w = a[k]
                if w.value is None or any(c in w.raw for c in '$`/*?'):
                    raise Deny('R-DYNAMIC')
                self._prog(w.value, a[k + 1:])
        elif name == 'python3':
            _python(a)
        elif name == 'az':
            v = tuple(w.value for w in a)
            if not any(v[:len(p)] == p for p in _AZ):
                raise Deny('R-AZ')
        elif name == 'curl':
            _curl(a)
        elif name == 'git':
            _git(a)
        elif name == 'find':
            for w in a:
                if w.value in _FINDX or (w.value or '').startswith('-fprint'):
                    raise Deny('R-FIND')
        elif name in _WOPTS:
            for w in _gnu(a, *_WOPTS[name])[1]:
                _w(w)
        elif name in ('cp', 'mv'):
            o, ops = _gnu(a, 'St', ('target-directory', 'suffix'))
            ts = [w for nm, w in o if nm in ('t', 'target-directory')]
            if name == 'mv':
                ts += ops
            elif not ts:
                ts = ops[-1:]
            for w in ts:
                _w(w)
        elif name == 'sed':
            o, ops = _gnu(a, 'efl', ('expression', 'file', 'line-length'), 'i')
            if any(nm == 'i' or (len(nm) > 1 and 'in-place'.startswith(nm))
                   for nm, _ in o):
                if not any(nm in ('e', 'f', 'expression', 'file') for nm, _ in o):
                    ops = ops[1:]
                for w in ops:
                    _w(w)
        elif name in ('tar', 'bsdtar'):
            vs = 'bCfFgHIKLNTVX' if name == 'tar' else 'bCfIsTX'
            if a and a[0].value is not None and _OLD.match(a[0].value):
                k = 1
                for ch in a[0].value:
                    if ch in vs:
                        if ch == 'C' and k < len(a):
                            _w(a[k])
                        k += 1
                a = a[k:]
            for nm, w in _gnu(a, vs, ('directory', 'cd'))[0]:
                if nm in ('C', 'directory', 'cd'):
                    _w(w)
        elif name == 'unzip':
            for nm, w in _gnu(a, 'dP')[0]:
                if nm == 'd':
                    _w(w)


def _gnu(a, vs='', vl=(), vo=''):
    """Split GNU-style arguments into ([(option, value word or None)], operands).

    vs: short options with a value, vl: long options with a value (a unique
    prefix counts), vo: short options whose optional value is attached.
    """
    opts, ops, k = [], [], 0
    while k < len(a):
        w = a[k]
        k += 1
        v = w.prefix if w.value is None else w.value
        if v == '--' and w.value is not None:
            ops += a[k:]
            break
        if v[:1] != '-' or v == '-':
            ops.append(w)
        elif v[:2] == '--':
            x, eq, _ = v[2:].partition('=')
            nm = x if x in vl or not x else next((y for y in vl if y.startswith(x)), x)
            if eq:
                opts.append((nm, _sub(w, 3 + len(x))))
            elif nm in vl and w.value is not None:
                opts.append((nm, a[k] if k < len(a) else None))
                k += 1
            else:
                opts.append((nm, None))
        else:
            j = 1
            while j < len(v):
                ch = v[j]
                j += 1
                if ch in vs or ch in vo:
                    if j < len(v) or w.value is None or ch in vo:
                        opts.append((ch, _sub(w, j)))
                    else:
                        opts.append((ch, a[k] if k < len(a) else None))
                        k += 1
                    break
                opts.append((ch, None))
    return opts, ops


def _timeout(a):
    """Index of the command after timeout's options and duration."""
    k = 0
    while k < len(a):
        v = a[k].value
        if v is None:
            raise Deny('R-WRAPPER')
        if v in ('-s', '-k', '--signal', '--kill-after'):
            k += 2
        elif (v[:2] in ('-s', '-k') or v.startswith(('--signal=', '--kill-after='))
              or v in ('-v', '--verbose', '--preserve-status', '--foreground')):
            k += 1
        elif v[:1] == '-' and v != '-':
            raise Deny('R-WRAPPER')
        else:
            break
    if k + 1 >= len(a) or not _DUR.match(a[k].value or ''):
        raise Deny('R-WRAPPER')
    return k + 1


def _xargs(a):
    """Index of the command after xargs' options (len(a) if there is none)."""
    k = 0
    while k < len(a):
        v = a[k].value
        if v is None:
            raise Deny('R-WRAPPER')
        if v == '--':
            return k + 1
        if v[:1] != '-' or v == '-':
            return k
        k += 1
        if v[:2] == '--':
            x, eq, _ = v[2:].partition('=')
            c = [x] if x in _XARGS else [y for y in _XARGS if y.startswith(x)]
            if len(c) != 1 or (eq and _XARGS[c[0]] == 0):
                raise Deny('R-WRAPPER')
            if _XARGS[c[0]] == 1 and not eq:
                k += 1
            continue
        for j in range(1, len(v)):
            ch = v[j]
            if ch in 'aEIdLnPs':
                if j + 1 == len(v):
                    k += 1
                break
            if ch in 'eil':
                break
            if ch not in '0prtxo':
                raise Deny('R-WRAPPER')
    return k


def _python(a):
    k = 0
    while k < len(a):
        v = a[k].value
        if v is None or v[:1] != '-' or v in ('-', '--'):
            return
        k += 1
        if v[:2] == '--':
            if v == '--check-hash-based-pycs':
                k += 1
            continue
        for j in range(1, len(v)):
            ch = v[j]
            if ch == 'c':
                return
            if ch in 'WXm':
                val = v[j + 1:]
                if not val:
                    val = a[k].value if k < len(a) else ''
                    k += 1
                if ch == 'm':
                    if val != 'json.tool':
                        raise Deny('R-PYTHON')
                    return
                break


def _curl(a):
    urls, post, body, get, opt, k = [], False, False, False, True, 0
    while k < len(a):
        w = a[k]
        k += 1
        v = w.prefix if w.value is None else w.value
        if not opt or v[:1] != '-' or v == '-':
            urls.append(w)
            continue
        if v == '--' and w.value is not None:
            opt = False
            continue
        o = []
        if v[:2] == '--':
            x, eq, _ = v[2:].partition('=')
            if w.value is None or (x not in _CURL_LV and any(
                    y != x and y.startswith(x) for y in _CURL_SENS)):
                raise Deny('R-CURL-OPTION')
            if eq:
                o.append((x, _sub(w, 3 + len(x))))
            elif x in _CURL_LV:
                o.append((x, a[k] if k < len(a) else None))
                k += 1
            else:
                o.append((x, None))
        else:
            j = 1
            while True:
                if j >= len(v):
                    if w.value is None:
                        raise Deny('R-CURL-OPTION')
                    break
                ch = v[j]
                j += 1
                nm = _CURL_SL.get(ch, ch)
                if ch not in _CURL_SV:
                    o.append((nm, None))
                    continue
                if j < len(v) or w.value is None:
                    o.append((nm, _sub(w, j)))
                else:
                    o.append((nm, a[k] if k < len(a) else None))
                    k += 1
                break
        for nm, val in o:
            if nm in _CURL_BAD or nm.startswith('expand-'):
                raise Deny('R-CURL-OPTION')
            if nm == 'request':
                m = ((val and val.value) or '').upper()
                if m not in ('GET', 'HEAD', 'POST'):
                    raise Deny('R-CURL-OPTION')
                post = post or m == 'POST'
            elif nm in _CURL_OUT:
                _w(val)
            elif nm == 'url':
                urls += [val] if val else []
            elif nm == 'get':
                get = True
            elif nm.startswith(('data', 'form')) or nm == 'json':
                body = True
    if post or (body and not get):
        for u in urls or [None]:
            if u is None or u.value is None or not any(
                    r.match(u.value) for r in _POST_URLS):
                raise Deny('R-CURL-WRITE')


def _git(a):
    k, cd = 0, []
    while k < len(a):
        v = a[k].value or ''
        if v in ('-C', '--git-dir', '--work-tree'):
            if v != '--git-dir':
                cd.append(a[k + 1] if k + 1 < len(a) else None)
            k += 2
        elif v.startswith(('--git-dir=', '--work-tree=')) or v == '--no-pager':
            if v.startswith('--work-tree='):
                cd.append(_sub(a[k], 12))
            k += 1
        else:
            break
    sub = a[k].value if k < len(a) else None
    if sub not in _GIT_SUB:
        raise Deny('R-GIT')
    if sub in _GIT_WT:
        for w in cd:
            _w(w)
    r, ops, j = a[k + 1:], [], 0
    while j < len(r):
        w = r[j]
        j += 1
        dyn = w.value is None
        v = w.prefix if dyn else w.value
        x, eq, _ = v[2:].partition('=')
        if v == '--' and not dyn:
            ops += r[j:]
            break
        if v[:1] != '-' or (v == '-' and not dyn):
            ops.append(w)
        elif sub in ('clone', 'fetch', 'ls-remote'):
            if v[:2] == '--':
                if (dyn and not eq) or any(y.startswith(x) for y in _GIT_BAD):
                    raise Deny('R-GIT')
                y = x if x in _GIT_CV else next((y for y in _GIT_CV if y.startswith(x)), '')
                if sub == 'clone' and y and not eq:
                    j += 1
                continue
            for n, c in enumerate(v[1:], 2):
                if c in 'uc':
                    raise Deny('R-GIT')
                if c in 'boj':
                    j += 1 if n == len(v) and not dyn else 0
                    break
            else:
                if dyn:
                    raise Deny('R-GIT')
        elif sub in ('log', 'show', 'diff'):
            if v[:2] == '--' and len(x) >= 3 and 'output'.startswith(x):
                _w(_sub(w, 3 + len(x)) if eq else (r[j] if j < len(r) else None))
                j += 0 if eq else 1
        elif sub == 'grep':
            if (v[:2] == '--' and len(x) >= 2 and 'open-files-in-pager'.startswith(x)) \
                    or (v[:2] != '--' and 'O' in v):
                raise Deny('R-GIT')
        elif sub == 'apply':
            if v[:2] == '--' and len(x) >= 3 and 'unsafe-paths'.startswith(x):
                raise Deny('R-GIT')
        elif sub == 'worktree' and v in ('-b', '-B', '--reason'):
            j += 1
    if sub == 'clone':
        _w(ops[1] if len(ops) > 1 else None)
    elif sub == 'worktree' and ops:
        if ops[0].value is None:
            raise Deny('R-GIT')
        for w in {'add': ops[1:2], 'move': ops[1:], 'remove': ops[1:]}.get(
                ops[0].value, []):
            _w(w)


def decide(command):
    """Return (True, "") if the command is allowed, else (False, rule ID)."""
    try:
        if '\0' in command:
            raise Deny('R-SYNTAX')
        _P(command, set()).run()
    except Deny as e:
        return False, e.rule
    except RecursionError:
        return False, 'R-SYNTAX'
    return True, ''


def _first(pairs):
    d = {}
    for k, v in pairs:
        d.setdefault(k, v)
    return d


def _check(data):
    if not isinstance(data, dict) or not isinstance(data.get('tool_name'), str):
        return 'R-INPUT'
    if data['tool_name'] != 'RunInTerminal':
        return ''
    ti = data.get('tool_input')
    cmd = ti.get('command') if isinstance(ti, dict) else None
    if not isinstance(cmd, str) or not cmd.strip():
        return 'R-INPUT'
    return decide(cmd)[1]


def main():
    try:
        try:
            raw = sys.stdin.buffer.read().decode('utf-8')
            data = json.loads(raw, object_pairs_hook=_first)
        except ValueError:
            rule = 'R-INPUT'
        else:
            rule = _check(data)
    except Exception:
        rule = 'R-INTERNAL'
    if rule:
        out = {'ok': False, 'reason': REASON % rule,
               'hookSpecificOutput': {'permissionDecision': 'deny'}}
    else:
        out = {'ok': True}
    sys.stdout.write(json.dumps(out) + '\n')
    sys.stdout.flush()


if __name__ == '__main__':
    main()
