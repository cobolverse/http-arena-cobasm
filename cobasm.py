#!/usr/bin/env python3
"""cobasm: a COBOL compiler that writes x86-64 assembly.

    cobasm.py prog.cbl -o prog        # compile, assemble (as) and link (ld)
    cobasm.py prog.cbl -S -o prog.s   # stop at the assembly

The output is a static Linux x86-64 binary with no C library and no runtime:
every CALL of a C library function that cobasm knows (socket, recv, epoll_wait,
fork, ...) becomes the Linux system call itself, with the C library's return
convention (-1 on failure) kept, so a program written against the C library runs
unchanged.

One file, Python 3 standard library only. The COBOL it takes is a subset; see
README.md. Anything outside it is a compile error with a line number, never a
silent guess.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile

__version__ = "0.1.0"


class CobolError(Exception):
    def __init__(self, msg, line=None):
        super().__init__(msg)
        self.line = line


# ---------------------------------------------------------------------------
# source: fixed or free format into logical lines
# ---------------------------------------------------------------------------

def strip_inline_comment(code):
    """Remove a floating '*>' comment that is not inside a literal."""
    q = None
    i = 0
    while i < len(code):
        c = code[i]
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == "*" and code[i + 1:i + 2] == ">":
            return code[:i]
        i += 1
    return code


def open_quote(text):
    """The quote character left open at the end of text, or None."""
    q = None
    for c in text:
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
    return q


def read_source(text, free=False):
    lines = []  # (lineno, code)
    raw = text.split("\n")
    if not free:
        for ln in raw[:5]:
            if ">>SOURCE" in ln.upper() and "FREE" in ln.upper():
                free = True
    for n, line in enumerate(raw, 1):
        line = line.rstrip("\r").expandtabs(8)
        if free:
            s = line.strip()
            if s.startswith(">>") or s.startswith("*>"):
                continue
            lines.append((n, strip_inline_comment(line)))
            continue
        if len(line) < 7:
            continue
        ind = line[6]
        code = line[7:72]
        if ind in "*/":
            continue
        if ind in "dD":
            continue
        if code.strip().startswith(">>"):
            continue
        if ind == "-":
            if not lines:
                raise CobolError("continuation line with nothing to continue", n)
            pn, prev = lines[-1]
            q = open_quote(prev)
            body = code.lstrip()
            if q:
                # an open literal runs to column 72; the continuation
                # resumes after its own opening quote
                prev = prev.ljust(65)
                if not body.startswith(q):
                    raise CobolError("continued literal must restart with a quote", n)
                lines[-1] = (pn, prev + body[1:])
            else:
                lines[-1] = (pn, prev.rstrip() + body)
            continue
        if ind != " ":
            raise CobolError("unknown indicator %r in column 7" % ind, n)
        lines.append((n, strip_inline_comment(code)))
    return lines


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------

class Tok:
    __slots__ = ("kind", "val", "raw", "line", "sp")

    def __init__(self, kind, val, raw, line, sp):
        self.kind = kind  # word str hex num punct
        self.val = val
        self.raw = raw
        self.line = line
        self.sp = sp  # preceded by white space

    def __repr__(self):
        return "Tok(%s,%r)" % (self.kind, self.val)

    def is_(self, *words):
        return self.kind in ("word", "punct") and self.val in words


TOKEN_RE = re.compile(r"""
    (?P<ws>[\s,;]+(?=\s|$)|\s+)
  | (?P<hex>[Xx](?P<hq>["'])(?P<hx>[0-9A-Fa-f]*)(?P=hq))
  | (?P<str>"(?:[^"]|"")*"|'(?:[^']|'')*')
  | (?P<num>[+-]?\d+(?:\.\d+)?(?![A-Za-z0-9-]*[A-Za-z]))
  | (?P<word>[A-Za-z0-9][A-Za-z0-9_-]*[A-Za-z0-9_]|[A-Za-z0-9])
  | (?P<period>\.(?=\s|$))
  | (?P<op>\*\*|<=|>=|[()+\-*/=<>:&,;])
""", re.X)


def tokenize(lines):
    toks = []
    for n, code in lines:
        pos = 0
        sp = True
        while pos < len(code):
            m = TOKEN_RE.match(code, pos)
            if not m:
                raise CobolError("cannot read %r" % code[pos:pos + 20], n)
            kind = m.lastgroup
            text = m.group(0)
            pos = m.end()
            if kind == "ws":
                sp = True
                continue
            if kind == "hex":
                hx = m.group("hx")
                if len(hx) % 2:
                    raise CobolError("odd number of hex digits", n)
                toks.append(Tok("str", bytes.fromhex(hx), text, n, sp))
            elif kind == "str":
                q = text[0]
                body = text[1:-1].replace(q + q, q)
                toks.append(Tok("str", body.encode("latin-1"), text, n, sp))
            elif kind == "num":
                # a sign belongs to the number only after a space or "("
                if text[0] in "+-" and not sp and toks and toks[-1].val != "(":
                    toks.append(Tok("punct", text[0], text[0], n, sp))
                    text = text[1:]
                    sp = False
                toks.append(Tok("num", text, text, n, sp))
            elif kind == "word":
                toks.append(Tok("word", text.upper(), text, n, sp))
            elif kind == "period":
                toks.append(Tok("punct", ".", ".", n, sp))
            else:
                if text in ",;":
                    sp = True
                    continue
                toks.append(Tok("punct", text, text, n, sp))
            sp = False
    return toks


# ---------------------------------------------------------------------------
# data items
# ---------------------------------------------------------------------------

FIGURATIVE = {
    "SPACE": b" ", "SPACES": b" ",
    "ZERO": b"0", "ZEROS": b"0", "ZEROES": b"0",
    "LOW-VALUE": b"\x00", "LOW-VALUES": b"\x00",
    "HIGH-VALUE": b"\xff", "HIGH-VALUES": b"\xff",
    "QUOTE": b'"', "QUOTES": b'"',
}

BINARY_USAGE = {
    "BINARY-CHAR": 1, "BINARY-SHORT": 2, "BINARY-LONG": 4,
    "BINARY-DOUBLE": 8, "BINARY-C-LONG": 8,
}
DISPLAY_DIGITS = {1: 3, 2: 5, 4: 10, 8: 20}


class Item:
    def __init__(self, level, name, line):
        self.level = level
        self.name = name  # None for FILLER
        self.line = line
        self.parent = None
        self.children = []
        self.pic = None
        self.usage = None
        self.kind = None  # group alnum bin
        self.size = 0  # one occurrence, in bytes
        self.signed = True
        self.digits = 0
        self.occurs = None
        self.redefines = None
        self.value = None  # ('str', bytes) ('num', int) ('fig', bytes) ('all', bytes)
        self.conds = []  # 88 levels: list of (name, [(lo, hi or None)])
        self.offset = 0
        self.dims = []  # [(stride, count)] outermost first
        self.const = None  # bytes or int when nothing ever writes it

    def record(self):
        it = self
        while it.parent is not None:
            it = it.parent
        return it

    def __repr__(self):
        return "Item(%s)" % self.name


class CondName:
    def __init__(self, name, parent, values, line):
        self.name = name
        self.parent = parent
        self.values = values  # [(lo, hi)] where each is ('str',b)|('num',n)|('fig',b)
        self.line = line


def pic_info(pic, line):
    """('alnum', size) or ('num', digits, signed) for a PICTURE string."""
    p = pic.upper()
    out = []
    i = 0
    while i < len(p):
        c = p[i]
        i += 1
        n = 1
        if i < len(p) and p[i] == "(":
            j = p.index(")", i)
            n = int(p[i + 1:j])
            i = j + 1
        out.append((c, n))
    chars = set(c for c, _ in out)
    if chars <= set("XA"):
        return ("alnum", sum(n for _, n in out))
    if chars <= set("S9"):
        digits = sum(n for c, n in out if c == "9")
        return ("num", digits, "S" in chars)
    raise CobolError("PICTURE %s is not supported (X, A, 9 and S only)" % pic, line)


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------

VERBS = {
    "MOVE", "ADD", "SUBTRACT", "MULTIPLY", "DIVIDE", "COMPUTE", "IF", "EVALUATE",
    "PERFORM", "EXIT", "CONTINUE", "STOP", "GOBACK", "CALL", "DISPLAY", "SET",
    "INSPECT", "INITIALIZE", "GO", "STRING", "UNSTRING", "ACCEPT", "READ",
    "WRITE", "OPEN", "CLOSE", "SEARCH", "SORT", "MERGE", "RETURN", "RELEASE",
    "ALLOCATE", "FREE", "CANCEL", "ENTRY", "NEXT",
}
STMT_END = {
    "END-IF", "END-PERFORM", "END-EVALUATE", "ELSE", "WHEN", "END-CALL",
    "END-ADD", "END-SUBTRACT", "END-MULTIPLY", "END-DIVIDE", "END-COMPUTE",
    "END-DISPLAY",
}
RELOPS = {"=", "<", ">", "<=", ">="}
KEYWORDS_NOT_NAMES = VERBS | STMT_END | {
    "TO", "FROM", "BY", "UNTIL", "VARYING", "GIVING", "USING", "RETURNING",
    "OR", "AND", "NOT", "THEN", "OTHER", "TIMES", "INTO", "REMAINDER", "THRU",
    "THROUGH", "IS", "EQUAL", "GREATER", "LESS", "THAN", "CONVERTING", "UPON",
    "WITH", "NO", "ADVANCING", "VALUE", "REFERENCE", "CONTENT", "TRUE", "FALSE",
    "ALSO", "ANY", "AFTER", "BEFORE", "TEST", "OF", "IN", "UP", "DOWN", "ON",
    "SIZE", "ERROR", "RUN", "PARAGRAPH", "SECTION", "CYCLE", "ROUNDED", "ALL",
}


class Parser:
    def __init__(self, toks):
        self.t = toks
        self.i = 0
        self.items = []  # every item, in order
        self.records = []  # level 01 and 77
        self.names = {}  # name -> [Item]
        self.conds = {}  # name -> [CondName]
        self.paras = []  # [(name, [stmts], line, section)]
        self.para_names = set()
        self.program_id = "PROGRAM"

    # --- token helpers
    def peek(self, k=0):
        j = self.i + k
        return self.t[j] if j < len(self.t) else Tok("eof", None, "", self.line(), True)

    def line(self):
        if self.i < len(self.t):
            return self.t[self.i].line
        return self.t[-1].line if self.t else 0

    def next(self):
        tok = self.peek()
        self.i += 1
        return tok

    def at(self, *words):
        return self.peek().is_(*words)

    def accept(self, *words):
        if self.at(*words):
            return self.next()
        return None

    def expect(self, *words):
        tok = self.peek()
        if not tok.is_(*words):
            raise CobolError("expected %s, found %r" % ("/".join(words), tok.raw), tok.line)
        return self.next()

    def err(self, msg):
        return CobolError(msg, self.line())

    # --- divisions
    def parse(self):
        self.expect("IDENTIFICATION", "ID")
        self.expect("DIVISION")
        self.expect(".")
        while not self.at("ENVIRONMENT", "DATA", "PROCEDURE") and self.peek().kind != "eof":
            if self.accept("PROGRAM-ID"):
                self.accept(".")
                self.program_id = self.next().val
            else:
                self.next()
        if self.accept("ENVIRONMENT"):
            self.expect("DIVISION")
            while not self.at("DATA", "PROCEDURE") and self.peek().kind != "eof":
                self.next()
        if self.accept("DATA"):
            self.expect("DIVISION")
            self.expect(".")
            self.parse_data()
        self.expect("PROCEDURE")
        self.expect("DIVISION")
        if self.at("USING", "RETURNING"):
            raise self.err("PROCEDURE DIVISION USING/RETURNING is not supported")
        self.expect(".")
        self.parse_procedure()

    def parse_data(self):
        stack = []
        while self.peek().kind != "eof" and not self.at("PROCEDURE"):
            if self.accept("WORKING-STORAGE", "LOCAL-STORAGE"):
                self.expect("SECTION")
                self.expect(".")
                continue
            if self.at("FILE", "LINKAGE", "SCREEN", "REPORT"):
                raise self.err("%s SECTION is not supported" % self.peek().val)
            tok = self.next()
            if tok.kind != "num":
                raise CobolError("expected a level number, found %r" % tok.raw, tok.line)
            level = int(tok.val)
            name = None
            if self.peek().kind == "word" and not self.at("FILLER") and \
                    self.peek().val not in ("PIC", "PICTURE", "VALUE", "VALUES",
                                            "REDEFINES", "OCCURS", "USAGE") and \
                    self.peek().val not in BINARY_USAGE:
                name = self.next().val
            else:
                self.accept("FILLER")
            if level == 88:
                self.parse_88(name, stack, tok.line)
                continue
            if level == 66:
                raise CobolError("level 66 (RENAMES) is not supported", tok.line)
            it = Item(level, name, tok.line)
            self.parse_clauses(it)
            if level in (1, 77):
                stack = [it]
                self.records.append(it)
            else:
                while stack and stack[-1].level >= level:
                    stack.pop()
                if not stack:
                    raise CobolError("level %d item outside a record" % level, tok.line)
                it.parent = stack[-1]
                stack[-1].children.append(it)
                stack.append(it)
            self.items.append(it)
            if name:
                self.names.setdefault(name, []).append(it)

    def literal(self):
        tok = self.next()
        if tok.kind == "str":
            val = tok.val
            while self.at("&"):
                self.next()
                nxt = self.next()
                if nxt.kind != "str":
                    raise CobolError("& joins literals only", nxt.line)
                val += nxt.val
            return ("str", val)
        if tok.kind == "num":
            if "." in tok.val:
                raise CobolError("decimal literals are not supported", tok.line)
            return ("num", int(tok.val))
        if tok.kind == "word" and tok.val in FIGURATIVE:
            return ("fig", FIGURATIVE[tok.val])
        if tok.is_("ALL"):
            nxt = self.next()
            if nxt.kind != "str":
                raise CobolError("ALL needs a literal", nxt.line)
            return ("all", nxt.val)
        raise CobolError("expected a literal, found %r" % tok.raw, tok.line)

    def parse_88(self, name, stack, line):
        if not stack:
            raise CobolError("level 88 with no item above it", line)
        parent = stack[-1]
        self.expect("VALUE", "VALUES")
        self.accept("IS", "ARE")
        vals = []
        while not self.at("."):
            lo = self.literal()
            hi = None
            if self.accept("THRU", "THROUGH"):
                hi = self.literal()
            vals.append((lo, hi))
        self.expect(".")
        cn = CondName(name, parent, vals, line)
        parent.conds.append(cn)
        self.conds.setdefault(name, []).append(cn)

    def pic_string(self):
        parts = [self.next().raw]
        while not self.peek().sp and not self.at(".") and self.peek().kind != "eof":
            parts.append(self.next().raw)
        return "".join(parts)

    def parse_clauses(self, it):
        while not self.at("."):
            tok = self.peek()
            if self.accept("PIC", "PICTURE"):
                self.accept("IS")
                it.pic = self.pic_string()
            elif self.accept("USAGE"):
                self.accept("IS")
                self.usage_word(it)
            elif tok.kind == "word" and (tok.val in BINARY_USAGE or tok.val.startswith("COMP")
                                         or tok.val in ("BINARY", "DISPLAY", "INDEX",
                                                        "POINTER", "PACKED-DECIMAL")):
                self.usage_word(it)
            elif self.accept("VALUE"):
                self.accept("IS")
                it.value = self.literal()
            elif self.accept("REDEFINES"):
                target = self.next().val
                cands = [x for x in self.names.get(target, []) if x.level == it.level]
                if not cands:
                    raise CobolError("REDEFINES of unknown %s" % target, tok.line)
                it.redefines = cands[-1]
            elif self.accept("OCCURS"):
                n = self.next()
                if n.kind != "num":
                    raise CobolError("OCCURS needs a count", n.line)
                if self.accept("TO"):
                    raise CobolError("OCCURS DEPENDING ON is not supported", n.line)
                it.occurs = int(n.val)
                self.accept("TIMES")
                if self.at("INDEXED", "ASCENDING", "DESCENDING", "DEPENDING"):
                    raise CobolError("%s is not supported" % self.peek().val, n.line)
            elif self.accept("SIGNED"):
                it.signed = True
            elif self.accept("UNSIGNED"):
                it.signed = False
            elif self.at("SYNC", "SYNCHRONIZED", "JUST", "JUSTIFIED", "BLANK",
                         "EXTERNAL", "GLOBAL", "SIGN"):
                raise CobolError("%s is not supported" % tok.val, tok.line)
            else:
                raise CobolError("unexpected %r in a data entry" % tok.raw, tok.line)
        self.expect(".")

    def usage_word(self, it):
        tok = self.next()
        v = tok.val
        if v in BINARY_USAGE:
            it.usage = v
        elif v in ("COMP-5", "COMPUTATIONAL-5"):
            it.usage = "COMP-5"
        elif v == "DISPLAY":
            it.usage = None
        else:
            raise CobolError(
                "USAGE %s is not supported (BINARY-CHAR/SHORT/LONG/DOUBLE and COMP-5 are)" % v,
                tok.line)

    # --- procedure division
    def parse_procedure(self):
        # paragraph names first, so PERFORM can tell them from statements
        prev = "."
        for k, tok in enumerate(self.t[self.i:]):
            j = self.i + k
            nxt = self.t[j + 1] if j + 1 < len(self.t) else None
            if prev == "." and tok.kind == "word" and tok.val not in VERBS and nxt is not None \
                    and (nxt.is_(".") or nxt.is_("SECTION")):
                self.para_names.add(tok.val)
            prev = tok.val if tok.kind == "punct" else None
        section = None
        cur = None
        while self.peek().kind != "eof":
            tok = self.peek()
            if tok.kind == "word" and tok.val in self.para_names and \
                    (self.peek(1).is_(".") or self.peek(1).is_("SECTION")):
                self.next()
                if self.accept("SECTION"):
                    self.expect(".")
                    section = tok.val
                    self.paras.append([tok.val, None, tok.line, section])
                    cur = None
                    continue
                self.expect(".")
                cur = [tok.val, [], tok.line, section]
                self.paras.append(cur)
                continue
            if cur is None:
                cur = ["(main)", [], tok.line, section]
                self.paras.append(cur)
            stmts = self.statements(set())
            cur[1].extend(stmts)
            if self.at("."):
                self.next()
            elif self.peek().kind != "eof" and not (self.peek().kind == "word"
                                                    and self.peek().val in self.para_names):
                raise self.err("unexpected %r" % self.peek().raw)

    def statements(self, stops):
        out = []
        while True:
            tok = self.peek()
            if tok.kind == "eof" or tok.is_("."):
                return out
            if tok.kind == "word" and (tok.val in stops or tok.val in STMT_END):
                return out
            if tok.kind == "word" and tok.val in self.para_names and \
                    (self.peek(1).is_(".") or self.peek(1).is_("SECTION")):
                return out
            out.append(self.statement())

    def statement(self):
        tok = self.next()
        if tok.kind != "word":
            raise CobolError("expected a statement, found %r" % tok.raw, tok.line)
        fn = getattr(self, "st_" + tok.val.replace("-", "_"), None)
        if fn is None:
            raise CobolError("statement %s is not supported" % tok.val, tok.line)
        st = fn()
        st["line"] = tok.line
        return st

    # identifiers and expressions -----------------------------------------
    def is_data_name(self, tok):
        return tok.kind == "word" and (tok.val in self.names or tok.val in self.conds)

    def lookup(self, name, quals, line):
        cands = self.names.get(name, [])
        for q in quals:
            cands = [c for c in cands if self._has_ancestor(c, q)]
        if not cands:
            raise CobolError("unknown data name %s" % name, line)
        if len(cands) > 1:
            raise CobolError("%s is ambiguous; qualify it with OF" % name, line)
        return cands[0]

    @staticmethod
    def _has_ancestor(it, name):
        p = it.parent
        while p is not None:
            if p.name == name:
                return True
            p = p.parent
        return False

    def identifier(self):
        tok = self.next()
        if tok.kind != "word":
            raise CobolError("expected a data name, found %r" % tok.raw, tok.line)
        name = tok.val
        quals = []
        while self.at("OF", "IN"):
            self.next()
            quals.append(self.next().val)
        if name in self.conds and name not in self.names:
            cands = self.conds[name]
            if quals:
                cands = [c for c in cands if c.parent.name in quals or
                         any(self._has_ancestor(c.parent, q) for q in quals)]
            if len(cands) != 1:
                raise CobolError("condition name %s is unknown or ambiguous" % name, tok.line)
            cn = cands[0]
            subs = []
            if self.at("(") and cn.parent.dims:
                subs = self.paren_list()
            return ("cond", cn, subs)
        it = self.lookup(name, quals, tok.line)
        ref = {"item": it, "subs": [], "rs": None, "rl": None, "line": tok.line}
        if self.at("(") and it.dims_count() > 0:
            self.next()
            ref["subs"] = self.subscripts()
        if self.at("(") and it.kind != "bin" and self.has_colon_ahead():
            self.next()
            ref["rs"] = self.expr()
            self.expect(":")
            if not self.at(")"):
                ref["rl"] = self.expr()
            self.expect(")")
        return ("ref", ref)

    def has_colon_ahead(self):
        depth = 0
        k = 0
        while True:
            tok = self.peek(k)
            if tok.kind == "eof":
                return False
            if tok.is_("("):
                depth += 1
            elif tok.is_(")"):
                depth -= 1
                if depth == 0:
                    return False
            elif tok.is_(":") and depth == 1:
                return True
            k += 1

    def subscripts(self):
        subs = []
        while not self.at(")"):
            subs.append(self.expr())
        self.expect(")")
        return subs

    def paren_list(self):
        self.expect("(")
        return self.subscripts()

    def operand(self):
        """A literal, figurative constant or identifier (no arithmetic)."""
        tok = self.peek()
        if tok.kind in ("str", "num") or (tok.kind == "word" and
                                           (tok.val in FIGURATIVE or tok.val == "ALL")):
            return self.literal()
        return self.identifier()

    def expr(self):
        left = self.term()
        while self.at("+", "-"):
            op = self.next().val
            left = ("bin", op, left, self.term())
        return left

    def term(self):
        left = self.factor()
        while self.at("*", "/"):
            op = self.next().val
            left = ("bin", op, left, self.factor())
        return left

    def factor(self):
        if self.accept("-"):
            return ("neg", self.factor())
        if self.accept("+"):
            return self.factor()
        if self.accept("("):
            e = self.expr()
            self.expect(")")
            return e
        if self.at("**"):
            raise self.err("** is not supported")
        return self.operand()

    # conditions ----------------------------------------------------------
    def condition(self):
        left = self.cond_and()
        while self.accept("OR"):
            left = ("or", left, self.cond_and())
        return left

    def cond_and(self):
        left = self.cond_not()
        while self.accept("AND"):
            left = ("and", left, self.cond_not())
        return left

    def cond_not(self):
        if self.at("NOT") and not self.peek(1).is_(*RELOPS) and \
                not self.peek(1).is_("EQUAL", "GREATER", "LESS"):
            self.next()
            return ("not", self.cond_not())
        return self.cond_primary()

    def cond_primary(self):
        if self.at("("):
            save = self.i
            self.next()
            try:
                c = self.condition()
                if self.accept(")") and not self.relop_ahead():
                    return c
            except CobolError:
                pass
            self.i = save
        tok = self.peek()
        if tok.kind == "word" and tok.val in self.conds and tok.val not in self.names:
            return self.identifier()
        left = self.expr()
        neg, op = self.relop()
        if op is None:
            raise self.err("expected a relational operator, found %r" % self.peek().raw)
        right = self.expr()
        if self.at("OR", "AND") and (self.peek(1).is_(*RELOPS) or self.peek(1).kind in ("str", "num")
                                      and not self.peek(2).is_(*RELOPS)):
            raise self.err("abbreviated combined conditions are not supported")
        c = ("rel", op, left, right)
        return ("not", c) if neg else c

    def relop_ahead(self):
        return self.at(*RELOPS) or self.at("NOT", "IS", "EQUAL", "GREATER", "LESS")

    def relop(self):
        self.accept("IS")
        neg = bool(self.accept("NOT"))
        if self.at(*RELOPS):
            return neg, self.next().val
        if self.accept("EQUAL"):
            self.accept("TO")
            return neg, "="
        if self.accept("GREATER"):
            self.accept("THAN")
            if self.accept("OR"):
                self.expect("EQUAL")
                self.accept("TO")
                return neg, ">="
            return neg, ">"
        if self.accept("LESS"):
            self.accept("THAN")
            if self.accept("OR"):
                self.expect("EQUAL")
                self.accept("TO")
                return neg, "<="
            return neg, "<"
        if self.at("NUMERIC", "ALPHABETIC", "POSITIVE", "NEGATIVE", "ZERO"):
            raise self.err("class and sign conditions are not supported")
        return neg, None

    # statements ----------------------------------------------------------
    def target_list(self):
        out = []
        while self.peek().kind == "word" and self.is_data_name(self.peek()):
            k, ref = self.identifier()
            if k != "ref":
                raise self.err("a condition name cannot be a target")
            out.append(ref)
            self.accept("ROUNDED")
        if not out:
            tok = self.peek()
            if tok.kind == "word" and tok.val not in KEYWORDS_NOT_NAMES:
                raise self.err("unknown data name %s" % tok.val)
            raise self.err("expected a data name, found %r" % tok.raw)
        return out

    def no_size_error(self):
        if self.at("ON", "SIZE", "NOT"):
            raise self.err("ON SIZE ERROR is not supported")

    def st_MOVE(self):
        if self.accept("CORRESPONDING", "CORR"):
            raise self.err("MOVE CORRESPONDING is not supported")
        src = self.operand()
        self.expect("TO")
        return {"op": "move", "src": src, "dst": self.target_list()}

    def arith_operands(self, stop):
        out = []
        while not self.at(*stop):
            out.append(self.operand())
        return out

    def st_ADD(self):
        srcs = self.arith_operands(("TO", "GIVING"))
        giving = None
        tgts = []
        if self.accept("TO"):
            if self.at("GIVING"):
                raise self.err("ADD ... TO GIVING needs an operand")
            tgts = self.target_list() if not self.giving_ahead() else [self.operand()]
        if self.accept("GIVING"):
            giving = self.target_list()
        self.no_size_error()
        self.accept("END-ADD")
        if giving:
            e = None
            for s in srcs + [("ref", t) if isinstance(t, dict) else t for t in tgts]:
                e = s if e is None else ("bin", "+", e, s)
            return {"op": "compute", "dst": giving, "expr": e}
        e = None
        for s in srcs:
            e = s if e is None else ("bin", "+", e, s)
        return {"op": "add", "expr": e, "dst": tgts, "sign": 1}

    def giving_ahead(self):
        k = 0
        while self.peek(k).kind not in ("eof",) and not self.peek(k).is_("."):
            if self.peek(k).is_("GIVING"):
                return True
            if self.peek(k).kind == "word" and self.peek(k).val in VERBS:
                return False
            k += 1
        return False

    def st_SUBTRACT(self):
        srcs = self.arith_operands(("FROM",))
        self.expect("FROM")
        if self.giving_ahead():
            base = self.operand()
            self.expect("GIVING")
            giving = self.target_list()
            e = base
            for s in srcs:
                e = ("bin", "-", e, s)
            self.no_size_error()
            self.accept("END-SUBTRACT")
            return {"op": "compute", "dst": giving, "expr": e}
        tgts = self.target_list()
        self.no_size_error()
        self.accept("END-SUBTRACT")
        e = None
        for s in srcs:
            e = s if e is None else ("bin", "+", e, s)
        return {"op": "add", "expr": e, "dst": tgts, "sign": -1}

    def st_MULTIPLY(self):
        a = self.operand()
        self.expect("BY")
        if self.giving_ahead():
            b = self.operand()
            self.expect("GIVING")
            dst = self.target_list()
            self.no_size_error()
            self.accept("END-MULTIPLY")
            return {"op": "compute", "dst": dst, "expr": ("bin", "*", a, b)}
        dst = self.target_list()
        self.no_size_error()
        self.accept("END-MULTIPLY")
        return {"op": "update", "dst": dst, "fn": lambda t: ("bin", "*", t, a), "arg": a}

    def st_DIVIDE(self):
        a = self.operand()
        if self.accept("INTO"):
            if self.giving_ahead():
                b = self.operand()
                self.expect("GIVING")
                dst = self.target_list()
                rem = self.remainder()
                return {"op": "divide", "dst": dst, "num": b, "den": a, "rem": rem}
            dst = self.target_list()
            self.no_size_error()
            self.accept("END-DIVIDE")
            return {"op": "update", "dst": dst, "fn": lambda t: ("bin", "/", t, a), "arg": a}
        self.expect("BY")
        b = self.operand()
        self.expect("GIVING")
        dst = self.target_list()
        rem = self.remainder()
        return {"op": "divide", "dst": dst, "num": a, "den": b, "rem": rem}

    def remainder(self):
        rem = None
        if self.accept("REMAINDER"):
            rem = self.target_list()[0]
        self.no_size_error()
        self.accept("END-DIVIDE")
        return rem

    def st_COMPUTE(self):
        dst = self.target_list()
        if not self.accept("="):
            self.expect("EQUAL")
        e = self.expr()
        self.no_size_error()
        self.accept("END-COMPUTE")
        return {"op": "compute", "dst": dst, "expr": e}

    def st_IF(self):
        c = self.condition()
        self.accept("THEN")
        then = self.statements({"ELSE", "END-IF"})
        els = []
        if self.accept("ELSE"):
            els = self.statements({"END-IF"})
        self.accept("END-IF")
        return {"op": "if", "cond": c, "then": then, "else": els}

    def st_EVALUATE(self):
        if self.accept("TRUE"):
            subj = ("true",)
        elif self.accept("FALSE"):
            subj = ("false",)
        else:
            subj = self.expr()
        if self.at("ALSO"):
            raise self.err("EVALUATE ... ALSO is not supported")
        whens = []
        while self.accept("WHEN"):
            if self.accept("OTHER"):
                whens.append((None, self.statements({"WHEN", "END-EVALUATE"})))
                continue
            objs = [self.when_object(subj)]
            while self.at("WHEN") and not self.peek(1).is_("OTHER") and self.empty_when():
                self.next()
                objs.append(self.when_object(subj))
            whens.append((objs, self.statements({"WHEN", "END-EVALUATE"})))
        self.accept("END-EVALUATE")
        return {"op": "evaluate", "subj": subj, "whens": whens}

    def empty_when(self):
        return True

    def when_object(self, subj):
        if subj[0] in ("true", "false"):
            return ("cond", self.condition())
        if self.accept("ANY"):
            return ("any",)
        neg = bool(self.accept("NOT"))
        lo = self.expr()
        hi = None
        if self.accept("THRU", "THROUGH"):
            hi = self.expr()
        return ("val", neg, lo, hi)

    def st_PERFORM(self):
        target = None
        if self.peek().kind == "word" and self.peek().val in self.para_names:
            target = self.next().val
            if self.at("THRU", "THROUGH"):
                raise self.err("PERFORM ... THRU is not supported")
        st = {"op": "perform", "target": target, "kind": "once"}
        test_after = False
        if self.accept("WITH"):
            self.expect("TEST")
            test_after = bool(self.accept("AFTER"))
            if not test_after:
                self.expect("BEFORE")
        elif self.at("TEST"):
            self.next()
            test_after = bool(self.accept("AFTER"))
            if not test_after:
                self.expect("BEFORE")
        st["after"] = test_after
        if self.accept("UNTIL"):
            st["kind"] = "until"
            st["cond"] = self.condition()
        elif self.accept("VARYING"):
            st["kind"] = "varying"
            k, var = self.identifier()
            if k != "ref":
                raise self.err("VARYING needs a data name")
            st["var"] = var
            self.expect("FROM")
            st["from"] = self.expr()
            self.expect("BY")
            st["by"] = self.expr()
            self.expect("UNTIL")
            st["cond"] = self.condition()
            if self.at("AFTER"):
                raise self.err("PERFORM VARYING ... AFTER is not supported")
        elif not self.at(".") and self.peek(1).is_("TIMES"):
            st["kind"] = "times"
            st["count"] = self.expr()
            self.expect("TIMES")
        if target is None:
            st["body"] = self.statements({"END-PERFORM"})
            self.expect("END-PERFORM")
        return st

    def st_EXIT(self):
        if self.accept("PARAGRAPH"):
            return {"op": "exit_para"}
        if self.accept("PERFORM"):
            return {"op": "exit_perform", "cycle": bool(self.accept("CYCLE"))}
        if self.accept("PROGRAM"):
            return {"op": "stop"}
        if self.at("SECTION"):
            raise self.err("EXIT SECTION is not supported")
        return {"op": "nop"}

    def st_CONTINUE(self):
        return {"op": "nop"}

    def st_STOP(self):
        self.expect("RUN")
        return {"op": "stop"}

    def st_GOBACK(self):
        return {"op": "stop"}

    def st_GO(self):
        raise self.err("GO TO is not supported")

    def st_CALL(self):
        tok = self.next()
        if tok.kind != "str":
            raise CobolError("CALL needs a literal program name", tok.line)
        name = tok.val.decode("latin-1")
        args = []
        mode = "ref"
        if self.accept("USING"):
            while True:
                if self.accept("BY"):
                    m = self.expect("VALUE", "REFERENCE", "CONTENT").val
                    mode = {"VALUE": "val", "REFERENCE": "ref", "CONTENT": "content"}[m]
                    continue
                tok = self.peek()
                if tok.kind in ("str", "num") or (tok.kind == "word" and
                                                   (self.is_data_name(tok) or tok.val in FIGURATIVE)):
                    args.append((mode, self.operand()))
                    continue
                break
        ret = None
        if self.accept("RETURNING", "GIVING"):
            ret = self.target_list()[0]
        if self.at("ON", "EXCEPTION", "OVERFLOW"):
            raise self.err("CALL ... ON EXCEPTION is not supported")
        self.accept("END-CALL")
        return {"op": "call", "name": name, "args": args, "ret": ret}

    def st_DISPLAY(self):
        items = []
        while True:
            tok = self.peek()
            if tok.kind in ("str", "num") or (tok.kind == "word" and
                                               (self.is_data_name(tok) or tok.val in FIGURATIVE)):
                items.append(self.operand())
            else:
                break
        upon = None
        if self.accept("UPON"):
            upon = self.next().val
        nl = True
        if self.accept("WITH"):
            self.expect("NO")
            self.expect("ADVANCING")
            nl = False
        elif self.accept("NO"):
            self.expect("ADVANCING")
            nl = False
        self.accept("END-DISPLAY")
        return {"op": "display", "items": items, "nl": nl,
                "fd": 2 if upon in ("SYSERR", "STDERR") else 1}

    def st_SET(self):
        tgt = []
        while self.peek().kind == "word" and self.is_data_name(self.peek()):
            tgt.append(self.identifier())
        if self.accept("TO"):
            if self.accept("TRUE"):
                for x in tgt:
                    if x[0] != "cond":
                        raise self.err("SET ... TO TRUE needs a condition name")
                return {"op": "set_true", "conds": tgt}
            if self.at("FALSE"):
                raise self.err("SET ... TO FALSE is not supported")
            e = self.expr()
            return {"op": "compute", "dst": [x[1] for x in tgt], "expr": e}
        if self.accept("UP"):
            self.expect("BY")
            return {"op": "add", "expr": self.expr(), "dst": [x[1] for x in tgt], "sign": 1}
        if self.accept("DOWN"):
            self.expect("BY")
            return {"op": "add", "expr": self.expr(), "dst": [x[1] for x in tgt], "sign": -1}
        raise self.err("unsupported SET")

    def st_INSPECT(self):
        k, ref = self.identifier()
        if k != "ref":
            raise self.err("INSPECT needs a data name")
        if not self.accept("CONVERTING"):
            raise self.err("only INSPECT ... CONVERTING is supported")
        a = self.operand()
        self.expect("TO")
        b = self.operand()
        if self.at("BEFORE", "AFTER"):
            raise self.err("INSPECT ... BEFORE/AFTER is not supported")
        return {"op": "convert", "dst": ref, "from": a, "to": b}

    def st_INITIALIZE(self):
        return {"op": "initialize", "dst": self.target_list()}


def _dims_count(self):
    n = 0
    it = self
    while it is not None:
        if it.occurs:
            n += 1
        it = it.parent
    return n


Item.dims_count = _dims_count


# ---------------------------------------------------------------------------
# storage layout
# ---------------------------------------------------------------------------

def finish_items(parser):
    """Sizes, offsets, dimensions and the initial storage image."""
    def size_of(it):
        if it.children:
            if it.pic or it.usage:
                raise CobolError("a group item cannot have PICTURE or USAGE", it.line)
            it.kind = "group"
            total = 0
            for ch in it.children:
                sz = size_of(ch) * (ch.occurs or 1)
                if ch.redefines is None:
                    total += sz
            it.size = total
            return total
        if it.usage in BINARY_USAGE:
            if it.pic:
                raise CobolError("%s takes no PICTURE" % it.usage, it.line)
            it.kind = "bin"
            it.size = BINARY_USAGE[it.usage]
            it.digits = DISPLAY_DIGITS[it.size]
            return it.size
        if it.pic is None:
            raise CobolError("%s needs a PICTURE or a USAGE" % (it.name or "FILLER"), it.line)
        info = pic_info(it.pic, it.line)
        if it.usage == "COMP-5":
            if info[0] != "num":
                raise CobolError("COMP-5 needs a numeric PICTURE", it.line)
            it.kind = "bin"
            d = info[1]
            it.digits = d
            it.signed = info[2]
            it.size = 1 if d <= 2 else 2 if d <= 4 else 4 if d <= 9 else 8
            it.digits = DISPLAY_DIGITS[it.size]  # GnuCOBOL shows the whole size
            return it.size
        if info[0] == "num":
            raise CobolError("USAGE DISPLAY numeric items (PIC 9) are not supported; "
                             "use BINARY-LONG or COMP-5", it.line)
        it.kind = "alnum"
        it.size = info[1]
        return it.size

    def place(it, base, dims):
        it.offset = base
        if it.occurs:
            dims = dims + [(it.size, it.occurs)]
        it.dims = dims
        cur = base
        for ch in it.children:
            b = ch.redefines.offset if ch.redefines is not None else cur
            place(ch, b, dims)
            if ch.redefines is None:
                cur += ch.size * (ch.occurs or 1)

    off = 0
    for rec in parser.records:
        size_of(rec)
        if rec.occurs:
            raise CobolError("OCCURS at level 01 is not allowed", rec.line)
        if rec.redefines is not None:
            place(rec, rec.redefines.offset, [])
            continue
        off = (off + 15) & ~15
        place(rec, off, [])
        off += rec.size
    total = (off + 63) & ~63
    image = bytearray(total)

    def put_value(it, at):
        kind, v = it.value
        if it.kind == "bin":
            if kind == "num":
                n = v
            elif kind == "fig" and v == b"0":
                n = 0
            else:
                raise CobolError("%s needs a numeric VALUE" % it.name, it.line)
            lim = 1 << (8 * it.size)
            if it.signed and not (-(lim >> 1) <= n < lim >> 1) or \
                    not it.signed and not (0 <= n < lim):
                raise CobolError("VALUE %d does not fit %s" % (n, it.name), it.line)
            image[at:at + it.size] = (n % lim).to_bytes(it.size, "little")
            return
        if kind == "str":
            data = v
        elif kind in ("fig", "all"):
            data = (v * (it.size // max(1, len(v)) + 1))
        else:
            data = str(v).encode()
        data = (data + b" " * it.size)[:it.size]
        image[at:at + it.size] = data

    def init(it, at):
        for k in range(it.occurs or 1):
            here = at + k * it.size
            if it.value is not None:
                put_value(it, here)
            elif it.kind == "alnum":
                image[here:here + it.size] = b" " * it.size
            elif it.kind == "group":
                for ch in it.children:
                    if ch.redefines is None:
                        init(ch, here + (ch.offset - it.offset))
                    elif ch.value is not None:
                        init(ch, here + (ch.offset - it.offset))

    for rec in parser.records:
        if rec.redefines is None or rec.value is not None:
            init(rec, rec.offset)
    return total, image


# ---------------------------------------------------------------------------
# which items are never written: those become constants
# ---------------------------------------------------------------------------

def walk_statements(stmts):
    for st in stmts:
        yield st
        for key in ("then", "else", "body"):
            if st.get(key):
                yield from walk_statements(st[key])
        if st["op"] == "evaluate":
            for _, body in st["whens"]:
                yield from walk_statements(body)


def find_constants(parser, image):
    dirty = set()  # records written somewhere

    def mark(item):
        rec = item.record()
        dirty.add(id(rec))
        # a record that redefines another, or is redefined, shares its bytes
        for r in parser.records:
            if r.redefines is rec or rec.redefines is r:
                dirty.add(id(r))

    for _, stmts, _, _ in parser.paras:
        for st in walk_statements(stmts or []):
            op = st["op"]
            tg = []
            if op in ("move", "add", "compute", "update", "initialize"):
                tg = st["dst"]
            elif op == "divide":
                tg = st["dst"] + ([st["rem"]] if st["rem"] else [])
            elif op == "perform" and st["kind"] == "varying":
                tg = [st["var"]]
            elif op == "convert":
                tg = [st["dst"]]
            elif op == "set_true":
                for _, cn, _ in st["conds"]:
                    mark(cn.parent)
            elif op == "call":
                for mode, a in st["args"]:
                    if mode == "ref" and a[0] == "ref":
                        tg.append(a[1])
                if st["ret"]:
                    tg.append(st["ret"])
            for r in tg:
                mark(r["item"])
    for it in parser.items:
        rec = it.record()
        if id(rec) in dirty or it.dims or it.redefines is not None:
            continue
        if rec.redefines is not None:
            continue
        if it.kind == "bin":
            raw = bytes(image[it.offset:it.offset + it.size])
            it.const = int.from_bytes(raw, "little", signed=it.signed)
        else:
            it.const = bytes(image[it.offset:it.offset + it.size])


# ---------------------------------------------------------------------------
# code generation
# ---------------------------------------------------------------------------

R64 = ["rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp", "r8", "r9", "r10", "r11",
       "r12", "r13", "r14", "r15"]
SUB = {
    "rax": ("eax", "ax", "al"), "rbx": ("ebx", "bx", "bl"), "rcx": ("ecx", "cx", "cl"),
    "rdx": ("edx", "dx", "dl"), "rsi": ("esi", "si", "sil"), "rdi": ("edi", "di", "dil"),
    "rbp": ("ebp", "bp", "bpl"),
}
for _r in ("r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"):
    SUB[_r] = (_r + "d", _r + "w", _r + "b")


def reg(r, size):
    if size == 8:
        return "%" + r
    return "%" + SUB[r][{4: 0, 2: 1, 1: 2}[size]]


SUFFIX = {1: "b", 2: "w", 4: "l", 8: "q"}
POOL = ["rbx", "rbp", "r12", "r13", "r14", "r15", "r8", "r9", "r10", "r11", "rsi", "rdi", "rcx"]

# The C library calls cobasm turns into system calls: (number, argument count,
# how the result maps back to the C library's).
SYSCALLS = {
    "read": (0, 3, "libc"), "write": (1, 3, "libc"), "close": (3, 1, "libc"),
    "socket": (41, 3, "libc"), "connect": (42, 3, "libc"),
    "accept": (43, 3, "libc"), "sendto": (44, 6, "libc"), "recvfrom": (45, 6, "libc"),
    "send": (44, 4, "libc"), "recv": (45, 4, "libc"),
    "shutdown": (48, 2, "libc"), "bind": (49, 3, "libc"), "listen": (50, 2, "libc"),
    "setsockopt": (54, 5, "libc"), "getsockopt": (55, 5, "libc"),
    "fork": (57, 0, "libc"), "getpid": (39, 0, "libc"), "kill": (62, 2, "libc"),
    "exit": (231, 1, "libc"), "_exit": (231, 1, "libc"),
    "epoll_wait": (232, 4, "libc"), "epoll_ctl": (233, 4, "libc"),
    "epoll_create1": (291, 1, "libc"), "accept4": (288, 4, "libc"),
    "sched_getaffinity": (204, 3, "affinity"), "sched_yield": (24, 0, "libc"),
    "writev": (20, 3, "libc"), "dup2": (33, 2, "libc"), "pipe": (22, 1, "libc"),
    "nanosleep": (35, 2, "libc"), "time": (201, 1, "libc"),
}
ARGREGS = ["rdi", "rsi", "rdx", "r10", "r8", "r9"]


class Pool:
    def __init__(self, regs=None):
        self.free = list(regs or POOL)

    def take(self):
        if not self.free:
            raise CobolError("expression too complex (out of registers)")
        return self.free.pop(0)

    def give(self, r):
        if r is not None and r not in self.free:
            self.free.insert(0, r)


class Mem:
    """A memory operand: sym+disp(base,index,scale)."""

    def __init__(self, sym, disp, base=None, index=None, scale=1):
        self.sym, self.disp, self.base, self.index, self.scale = sym, disp, base, index, scale

    def at(self, delta):
        return Mem(self.sym, self.disp + delta, self.base, self.index, self.scale)

    def regs(self):
        return [r for r in (self.base, self.index) if r]

    def __str__(self):
        d = "%s%+d" % (self.sym, self.disp) if self.disp else self.sym
        if self.base is None and self.index is None:
            return "%s(%%rip)" % d
        if self.index is None:
            return "%s(%%%s)" % (d, self.base)
        return "%s(%s,%%%s,%d)" % (d, "%" + self.base if self.base else "", self.index, self.scale)


def imm_ok(n):
    return -(1 << 31) <= n < (1 << 31)


class Gen:
    def __init__(self, parser, ws_size, image, opts=None):
        self.opts = opts or {}
        self.p = parser
        self.ws_size = ws_size
        self.image = image
        self.out = []
        self.ro = []  # read-only data lines
        self.lits = {}  # bytes -> label
        self.nlabel = 0
        self.helpers = set()
        self.para_end = None
        self.loops = []  # (continue_label, break_label) of inline PERFORMs
        self.hidden = 0  # bytes of hidden storage
        self.line = 0
        self.pinned = {}  # Item -> register that holds it inside a loop

    def mkpool(self, regs=None):
        busy = set(self.pinned.values())
        return Pool([r for r in (regs or POOL) if r not in busy])

    # --- emitting
    def e(self, s):
        self.out.append("\t" + s)

    def label(self, name):
        self.out.append(name + ":")

    def new(self, hint="L"):
        self.nlabel += 1
        return ".L%s%d" % (hint, self.nlabel)

    def lit(self, data, align=1):
        key = (data, align)
        if key not in self.lits:
            lab = "LIT%d" % len(self.lits)
            self.lits[key] = lab
            if align > 1:
                self.ro.append(".balign %d" % align)
            self.ro.append("%s:\t.byte %s" % (lab, ",".join(str(b) for b in data) or "0"))
        return self.lits[key]

    def err(self, msg):
        return CobolError(msg, self.line)

    # --- constant folding
    def const(self, e):
        k = e[0]
        if k == "num":
            return e[1]
        if k == "fig" and e[1] == b"0":
            return 0
        if k == "ref":
            r = e[1]
            it = r["item"]
            if it.kind == "bin" and it.const is not None and not r["subs"]:
                return it.const
            return None
        if k == "neg":
            v = self.const(e[1])
            return None if v is None else -v
        if k == "bin":
            a, b = self.const(e[2]), self.const(e[3])
            if a is None or b is None:
                return None
            if e[1] == "+":
                return a + b
            if e[1] == "-":
                return a - b
            if e[1] == "*":
                return a * b
            if e[1] == "/" and b != 0:
                q = abs(a) // abs(b)
                return q if (a >= 0) == (b >= 0) else -q
        return None

    def is_numeric(self, e):
        k = e[0]
        if k == "num":
            return True
        if k == "ref":
            return e[1]["item"].kind == "bin"
        if k in ("neg", "bin"):
            return True
        return False

    # --- addressing
    def addr(self, ref, pool):
        """The Mem of a reference and its length: ('c', n) or ('r', reg64)."""
        it = ref["item"]
        self.line = ref.get("line", self.line)
        subs = ref["subs"]
        if len(subs) != len(it.dims):
            raise self.err("%s needs %d subscript(s), has %d" % (it.name, len(it.dims), len(subs)))
        disp = it.offset
        dyn = []
        for sub, (stride, _count) in zip(subs, it.dims):
            c = self.const(sub)
            if c is not None:
                disp += (c - 1) * stride
            else:
                disp -= stride
                dyn.append((sub, stride))
        size = it.size
        length = ("c", size)
        if ref["rs"] is not None:
            c = self.const(ref["rs"])
            if c is not None:
                disp += c - 1
                if ref["rl"] is None:
                    length = ("c", size - (c - 1))
            else:
                disp -= 1
                dyn.append((ref["rs"], 1))
                if ref["rl"] is None:
                    # length is what is left after the start
                    r = pool.take()
                    v = self.ev(ref["rs"], pool)
                    self.e("movq $%d, %%%s" % (size + 1, r))
                    self.sub_from(r, v)
                    self.release(v, pool)
                    length = ("r", r)
            if ref["rl"] is not None:
                c = self.const(ref["rl"])
                if c is not None:
                    length = ("c", c)
                else:
                    v = self.ev(ref["rl"], pool, want_reg=True)
                    length = ("r", v[1])
        if not dyn:
            return Mem("WS", disp), length
        base = None
        index = None
        scale = 1
        for sub, stride in dyn:
            v = self.ev(sub, pool, want_reg=True)
            r = v[1]
            if index is None and stride in (1, 2, 4, 8):
                index, scale = r, stride
                continue
            if stride in (3, 5, 9):
                self.e("leaq (%%%s,%%%s,%d), %%%s" % (r, r, stride - 1, r))
            elif stride != 1:
                if stride & (stride - 1) == 0:
                    self.e("shlq $%d, %%%s" % (stride.bit_length() - 1, r))
                elif stride % 4 == 0 and index is None and (stride // 4) in (3, 5, 9):
                    s4 = stride // 4
                    self.e("leaq (%%%s,%%%s,%d), %%%s" % (r, r, s4 - 1, r))
                    index, scale = r, 4
                    continue
                else:
                    self.e("imulq $%d, %%%s, %%%s" % (stride, r, r))
            if base is None:
                base = r
            else:
                self.e("addq %%%s, %%%s" % (r, base))
                pool.give(r)
        if base is None and index is not None and scale == 1:
            base, index = index, None
        return Mem("WS", disp, base, index, scale), length

    def release_mem(self, m, pool):
        for r in m.regs():
            pool.give(r)

    def release(self, v, pool):
        if v[0] == "reg":
            pool.give(v[1])

    # --- numeric values: ('imm', n) or ('reg', r64)
    def load_item(self, mem, it, r):
        s = it.size
        if s == 8:
            self.e("movq %s, %%%s" % (mem, r))
        elif s == 4:
            if it.signed:
                self.e("movslq %s, %%%s" % (mem, r))
            else:
                self.e("movl %s, %s" % (mem, reg(r, 4)))
        elif s == 2:
            self.e("%s %s, %%%s" % ("movswq" if it.signed else "movzwq", mem, r))
        else:
            self.e("%s %s, %%%s" % ("movsbq" if it.signed else "movzbq", mem, r))

    def ev(self, e, pool, want_reg=False):
        c = self.const(e)
        if c is not None:
            if want_reg:
                r = pool.take()
                self.e("movq $%d, %%%s" % (c, r) if imm_ok(c) else "movabsq $%d, %%%s" % (c, r))
                return ("reg", r)
            return ("imm", c)
        k = e[0]
        if k == "ref":
            ref = e[1]
            it = ref["item"]
            if it.kind != "bin":
                raise self.err("%s is not numeric" % it.name)
            if it in self.pinned:
                r = pool.take()
                p = self.pinned[it]
                if it.size == 8:
                    self.e("movq %%%s, %%%s" % (p, r))
                elif it.signed:
                    self.e("movslq %s, %%%s" % (reg(p, 4), r))
                else:
                    self.e("movl %s, %s" % (reg(p, 4), reg(r, 4)))
                return ("reg", r)
            m, _ = self.addr(ref, pool)
            self.release_mem(m, pool)
            r = pool.take()
            self.load_item(m, it, r)
            return ("reg", r)
        if k == "neg":
            v = self.ev(e[1], pool, want_reg=True)
            self.e("negq %%%s" % v[1])
            return v
        if k == "bin":
            op = e[1]
            a = self.ev(e[2], pool, want_reg=True)
            if op == "/":
                b = self.ev(e[3], pool, want_reg=True)
                skip = self.new("dz")
                self.e("testq %%%s, %%%s" % (b[1], b[1]))
                self.e("je %s" % skip)
                self.e("movq %%%s, %%rax" % a[1])
                self.e("cqto")
                self.e("idivq %%%s" % b[1])
                self.e("movq %%rax, %%%s" % a[1])
                self.label(skip)
                self.release(b, pool)
                return a
            b = self.ev(e[3], pool)
            ins = {"+": "addq", "-": "subq", "*": "imulq"}[op]
            if b[0] == "imm" and imm_ok(b[1]):
                self.e("%s $%d, %%%s" % (ins, b[1], a[1]))
            else:
                if b[0] == "imm":
                    t = pool.take()
                    self.e("movabsq $%d, %%%s" % (b[1], t))
                    b = ("reg", t)
                self.e("%s %%%s, %%%s" % (ins, b[1], a[1]))
                self.release(b, pool)
            return a
        if k == "str":
            raise self.err("a string is not a number")
        raise self.err("not a number: %r" % (e,))

    def sub_from(self, r, v):
        if v[0] == "imm":
            self.e("subq $%d, %%%s" % (v[1], r))
        else:
            self.e("subq %%%s, %%%s" % (v[1], r))

    def store_num(self, ref, v, pool, op="mov"):
        """ref = v (op mov), ref += v (add), ref -= v (sub); v is imm or reg."""
        it = ref["item"]
        if it.kind != "bin":
            raise self.err("%s is not numeric" % it.name)
        if op == "mov" and not it.signed:
            # an unsigned item keeps the absolute value
            if v[0] == "imm":
                v = ("imm", abs(v[1]))
            else:
                t = pool.take()
                self.e("movq %%%s, %%%s" % (v[1], t))
                self.e("negq %%%s" % t)
                self.e("cmovnsq %%%s, %%%s" % (t, v[1]))
                pool.give(t)
        if it in self.pinned:
            p = self.pinned[it]
            s = it.size
            if v[0] == "imm":
                n = v[1] & ((1 << (8 * s)) - 1)
                if s == 8 and n >= 1 << 63:
                    n -= 1 << 64
                if s == 4 and n >= 1 << 31:
                    n -= 1 << 32
                if s == 8 and not imm_ok(n):
                    t = pool.take()
                    self.e("movabsq $%d, %%%s" % (n, t))
                    self.e("%sq %%%s, %%%s" % (op, t, p))
                    pool.give(t)
                elif op == "mov" and n == 0:
                    self.e("xorl %s, %s" % (reg(p, 4), reg(p, 4)))
                else:
                    self.e("%s%s $%d, %s" % (op, SUFFIX[s], n, reg(p, s)))
            else:
                self.e("%s%s %s, %s" % (op, SUFFIX[s], reg(v[1], s), reg(p, s)))
            return
        m, _ = self.addr(ref, pool)
        s = it.size
        ins = op + SUFFIX[s]
        if v[0] == "imm":
            n = v[1]
            n = n & ((1 << (8 * s)) - 1)
            if s == 8 and not imm_ok(n if n < (1 << 63) else n - (1 << 64)):
                t = pool.take()
                self.e("movabsq $%d, %%%s" % (n, t))
                self.e("%s %%%s, %s" % (ins, t, m))
                pool.give(t)
            else:
                if s == 8 and n >= (1 << 63):
                    n -= 1 << 64
                if s == 4 and n >= (1 << 31):
                    n -= 1 << 32
                self.e("%s $%d, %s" % (ins, n, m))
        else:
            self.e("%s %s, %s" % (ins, reg(v[1], s), m))
        self.release_mem(m, pool)

    # --- statements
    def gen_stmts(self, stmts):
        for st in stmts:
            self.line = st.get("line", self.line)
            getattr(self, "g_" + st["op"])(st)

    def g_nop(self, st):
        pass

    def g_stop(self, st):
        self.e("jmp _cob_exit")

    def g_exit_para(self, st):
        self.e("jmp %s" % self.para_end)

    def g_inlined(self, st):
        """A performed paragraph with an independent EXIT PARAGRAPH scope."""
        save, loops = self.para_end, self.loops
        self.para_end, self.loops = self.new("inline_end"), []
        self.gen_stmts(st["body"])
        self.label(self.para_end)
        self.para_end, self.loops = save, loops

    def g_exit_perform(self, st):
        if not self.loops:
            raise self.err("EXIT PERFORM outside an inline PERFORM")
        cont, brk = self.loops[-1]
        self.e("jmp %s" % (cont if st["cycle"] else brk))

    def g_move(self, st):
        src = st["src"]
        for dst in st["dst"]:
            pool = self.mkpool()
            it = dst["item"]
            if it.kind == "bin" and dst["rs"] is None:
                if not self.is_numeric(src) and not (src[0] == "fig" and src[1] == b"0"):
                    raise self.err("MOVE of a non-number to numeric %s" % it.name)
                v = self.ev(src, pool)
                self.store_num(dst, v, pool)
            else:
                if src[0] == "ref" and src[1]["item"].kind == "bin" and src[1]["rs"] is None:
                    raise self.err("MOVE of numeric %s to alphanumeric %s is not supported"
                                   % (src[1]["item"].name, it.name))
                if src[0] == "num":
                    src = ("str", str(src[1]).encode())
                self.move_alnum(dst, src, pool)

    def alnum_src(self, src, pool):
        """('lit', bytes, fill_byte) or ('mem', Mem, length)."""
        k = src[0]
        if k == "str":
            return ("lit", src[1], b" ")
        if k == "fig":
            return ("lit", b"", src[1])
        if k == "all":
            return ("lit", src[1], None)
        if k == "num":
            return ("lit", str(src[1]).encode(), b" ")
        if k == "ref":
            ref = src[1]
            it = ref["item"]
            if it.const is not None and not ref["subs"] and ref["rs"] is None and it.kind != "bin":
                return ("lit", it.const, b" ")
            m, ln = self.addr(ref, pool)
            return ("mem", m, ln)
        raise self.err("cannot move %r" % (src,))

    def lit_fill(self, data, fill, n):
        if fill is None:  # ALL literal
            rep = data * (n // max(1, len(data)) + 1)
            return rep[:n]
        if len(data) >= n:
            return data[:n]
        return data + fill * (n - len(data))

    def store_bytes(self, m, data, pool):
        """Store constant bytes at m, in 8/4/2/1 byte pieces."""
        n = len(data)
        if n > 128:
            if len(set(data)) == 1:
                self.rep_fill(m, n, data[0])
            else:
                self.rep_copy(m, Mem(self.lit(bytes(data)), 0), n)
            return
        i = 0
        t = None
        while i < n:
            left = n - i
            if left >= 8:
                q = int.from_bytes(data[i:i + 8], "little")
                if q >= 1 << 63:
                    q -= 1 << 64
                if imm_ok(q):
                    self.e("movq $%d, %s" % (q, m.at(i)))
                else:
                    if t is None:
                        t = pool.take()
                    self.e("movabsq $%d, %%%s" % (q, t))
                    self.e("movq %%%s, %s" % (t, m.at(i)))
                i += 8
            elif left >= 4:
                self.e("movl $%d, %s" % (int.from_bytes(data[i:i + 4], "little"), m.at(i)))
                i += 4
            elif left >= 2:
                self.e("movw $%d, %s" % (int.from_bytes(data[i:i + 2], "little"), m.at(i)))
                i += 2
            else:
                self.e("movb $%d, %s" % (data[i], m.at(i)))
                i += 1
        pool.give(t)

    def copy_bytes(self, dm, sm, n, pool):
        if n > 128:
            self.rep_copy(dm, sm, n)
            return
        t = pool.take()
        i = 0
        while i < n:
            left = n - i
            s = 8 if left >= 8 else 4 if left >= 4 else 2 if left >= 2 else 1
            if s < 8 and n >= 8 and left > 0 and i > 0:
                # finish with one overlapping 8-byte move
                i = n - 8
                s = 8
            self.e("mov%s %s, %s" % (SUFFIX[s], sm.at(i), reg(t, s)))
            self.e("mov%s %s, %s" % (SUFFIX[s], reg(t, s), dm.at(i)))
            i += s
        pool.give(t)

    def lea(self, m, r):
        self.e("leaq %s, %%%s" % (m, r))

    def rep_fill(self, m, n, byte):
        self.lea(m, "rdi")
        self.e("movl $%d, %%ecx" % n)
        self.e("movb $%d, %%al" % byte)
        self.e("rep stosb")

    def rep_copy(self, dm, sm, n):
        if "rsi" in dm.regs() or "rdi" in sm.regs():
            self.e("pushq %%%s" % "rsi")
        self.lea(sm, "rax")
        self.lea(dm, "rdi")
        self.e("movq %rax, %rsi")
        self.e("movl $%d, %%ecx" % n)
        self.e("rep movsb")

    def parallel_moves(self, moves):
        """moves: list of (dst_reg, src) where src is ('reg', r), ('imm', n) or ('lea', Mem)."""
        pending = [(d, s) for d, s in moves if not (s[0] == "reg" and s[1] == d)]
        # register sources must be moved before anything overwrites them
        while pending:
            srcregs = set()
            for d, s in pending:
                if s[0] == "reg":
                    srcregs.add(s[1])
                elif s[0] == "lea":
                    srcregs.update(s[1].regs())
            for k, (d, s) in enumerate(pending):
                if d not in srcregs:
                    self.emit_move(d, s)
                    pending.pop(k)
                    break
            else:
                d, s = pending[0]
                # break the cycle through rax
                self.e("movq %%%s, %%rax" % d)
                pending = [(dd, ("reg", "rax") if ss[0] == "reg" and ss[1] == d else
                            ("lea", self.sub_reg(ss[1], d, "rax")) if ss[0] == "lea" else ss)
                           for dd, ss in pending]

    @staticmethod
    def sub_reg(m, old, new):
        return Mem(m.sym, m.disp, new if m.base == old else m.base,
                   new if m.index == old else m.index, m.scale)

    def emit_move(self, d, s):
        if s[0] == "reg":
            self.e("movq %%%s, %%%s" % (s[1], d))
        elif s[0] == "imm":
            n = s[1]
            if n == 0:
                self.e("xorl %s, %s" % (reg(d, 4), reg(d, 4)))
            elif imm_ok(n):
                self.e("movq $%d, %%%s" % (n, d))
            else:
                self.e("movabsq $%d, %%%s" % (n, d))
        else:
            self.lea(s[1], d)

    def move_alnum(self, dst, src, pool):
        s = self.alnum_src(src, pool)
        dm, dl = self.addr(dst, pool)
        if dl[0] == "c":
            n = dl[1]
            if n <= 0:
                return
            if s[0] == "lit":
                self.store_bytes(dm, self.lit_fill(s[1], s[2], n), pool)
                return
            sm, sl = s[1], s[2]
            if sl[0] == "c":
                k = min(n, sl[1])
                if k > 0:
                    self.copy_bytes(dm, sm, k, pool)
                if n > k:
                    self.store_bytes(dm.at(k), b" " * (n - k), pool)
                return
            dl = ("imm", n)
        else:
            dl = ("reg", dl[1])
        if s[0] == "lit":
            if s[2] is None:
                raise self.err("MOVE ALL to a variable length is not supported")
            data = s[1] if s[1] else s[2]
            sm, sl = Mem(self.lit(data), 0), ("imm", len(data))
            if s[2] != b" " and not s[1]:
                # figurative: repeat it over the whole target
                self.helpers.add("fill")
                self.parallel_moves([("rdi", ("lea", dm)), ("rcx", dl), ("rax", ("imm", data[0]))])
                self.e("call _cob_fill")
                return
        else:
            sm, sl = s[1], s[2]
            sl = ("imm", sl[1]) if sl[0] == "c" else ("reg", sl[1])
        dl = dl if dl[0] != "c" else ("imm", dl[1])
        self.helpers.add("move")
        self.parallel_moves([("rdi", ("lea", dm)), ("rdx", dl), ("rsi", ("lea", sm)), ("rcx", sl)])
        self.e("call _cob_move")

    def g_add(self, st):
        for dst in st["dst"]:
            pool = self.mkpool()
            v = self.ev(st["expr"], pool)
            if v[0] == "imm":
                n = v[1] * st["sign"]
                if n == 0:
                    continue
                self.store_num(dst, ("imm", n), pool, op="add")
            else:
                self.store_num(dst, v, pool, op="add" if st["sign"] > 0 else "sub")

    def g_compute(self, st):
        for dst in st["dst"]:
            pool = self.mkpool()
            e = st["expr"]
            if e[0] == "bin" and self.contains_div(e[2]) or self.contains_div(e[3] if e[0] == "bin" else ("num", 0)):
                raise self.err("division inside a larger expression is not supported")
            if e[0] == "bin" and e[1] == "/":
                self.gen_divide(dst, e[2], e[3], None, pool)
                continue
            v = self.ev(e, pool)
            self.store_num(dst, v, pool)

    def contains_div(self, e):
        if e[0] == "bin":
            return e[1] == "/" or self.contains_div(e[2]) or self.contains_div(e[3])
        if e[0] == "neg":
            return self.contains_div(e[1])
        return False

    def g_update(self, st):
        for dst in st["dst"]:
            e = st["fn"](("ref", dst))
            self.g_compute({"dst": [dst], "expr": e})

    def g_divide(self, st):
        for dst in st["dst"]:
            self.gen_divide(dst, st["num"], st["den"], st["rem"], self.mkpool())

    def gen_divide(self, dst, num, den, rem, pool):
        a = self.ev(num, pool, want_reg=True)
        b = self.ev(den, pool, want_reg=True)
        skip = self.new("dz")
        self.e("testq %%%s, %%%s" % (b[1], b[1]))
        self.e("je %s" % skip)
        self.e("movq %%%s, %%rax" % a[1])
        self.e("cqto")
        self.e("idivq %%%s" % b[1])
        self.e("movq %%rax, %%%s" % a[1])
        self.e("movq %%rdx, %%%s" % b[1])
        self.store_num(dst, a, pool)
        if rem is not None:
            self.store_num(rem, b, pool)
        self.label(skip)

    def g_initialize(self, st):
        for dst in st["dst"]:
            it = dst["item"]
            pool = self.mkpool()
            if it.kind == "bin":
                self.store_num(dst, ("imm", 0), pool)
            elif it.kind == "alnum":
                self.move_alnum(dst, ("fig", b" "), pool)
            else:
                raise self.err("INITIALIZE of a group is not supported")

    def g_set_true(self, st):
        for _, cn, subs in st["conds"]:
            lo, _hi = cn.values[0]
            ref = {"item": cn.parent, "subs": subs, "rs": None, "rl": None, "line": self.line}
            self.g_move({"src": lo, "dst": [ref]})

    def g_convert(self, st):
        pool = self.mkpool()
        a = self.lit_bytes(st["from"])
        b = self.lit_bytes(st["to"])
        if len(b) == 1 and len(a) > 1:
            b = b * len(a)
        if len(a) != len(b):
            raise self.err("INSPECT CONVERTING needs strings of equal length")
        table = bytearray(range(256))
        seen = set()
        for x, y in zip(a, b):
            if x not in seen:
                table[x] = y
                seen.add(x)
        tab = self.lit(bytes(table))
        m, ln = self.addr(st["dst"], pool)
        self.helpers.add("convert")
        ln = ("imm", ln[1]) if ln[0] == "c" else ("reg", ln[1])
        self.parallel_moves([("rdi", ("lea", m)), ("rcx", ln), ("rsi", ("lea", Mem(tab, 0)))])
        self.e("call _cob_convert")

    def lit_bytes(self, x):
        if x[0] == "str":
            return x[1]
        if x[0] == "ref" and x[1]["item"].const is not None and x[1]["item"].kind != "bin" \
                and not x[1]["subs"] and x[1]["rs"] is None:
            return x[1]["item"].const
        if x[0] == "fig":
            return x[1]
        raise self.err("INSPECT CONVERTING takes literals or constants")

    def g_display(self, st):
        self.helpers.add("display")
        for x in st["items"]:
            pool = self.mkpool()
            if x[0] == "ref" and x[1]["item"].kind == "bin":
                it = x[1]["item"]
                v = self.ev(x, pool, want_reg=True)
                self.parallel_moves([("rax", v), ("rcx", ("imm", it.digits)),
                                     ("rdx", ("imm", 1 if it.signed else 0))])
                self.e("call _cob_dnum")
                continue
            s = self.alnum_src(x, pool)
            if s[0] == "lit":
                data = s[1] if s[1] else s[2]
                if not data:
                    continue
                self.parallel_moves([("rsi", ("lea", Mem(self.lit(data), 0))),
                                     ("rcx", ("imm", len(data)))])
            else:
                ln = ("imm", s[2][1]) if s[2][0] == "c" else ("reg", s[2][1])
                self.parallel_moves([("rsi", ("lea", s[1])), ("rcx", ln)])
            self.e("call _cob_dput")
        if st["nl"]:
            self.e("call _cob_dnl")
        self.e("movl $%d, %%edi" % st["fd"])
        self.e("call _cob_dflush")

    def g_call(self, st):
        name = st["name"]
        if name not in SYSCALLS:
            raise self.err("CALL \"%s\": cobasm has no C library; it knows %s"
                           % (name, ", ".join(sorted(SYSCALLS))))
        nr, nargs, post = SYSCALLS[name]
        args = st["args"]
        if len(args) != nargs:
            raise self.err("CALL \"%s\" takes %d argument(s), has %d" % (name, nargs, len(args)))
        pool = self.mkpool(["rbx", "rbp", "r12", "r13", "r14", "r15", "r11", "rcx"])
        moves = []
        for k, (mode, a) in enumerate(args):
            if mode == "val":
                if a[0] == "ref" and a[1]["item"].kind != "bin":
                    raise self.err("BY VALUE needs a number")
                moves.append((ARGREGS[k], self.ev(a, pool)))
            else:
                if a[0] == "ref":
                    m, _ = self.addr(a[1], pool)
                else:
                    data = a[1] if a[0] == "str" else str(a[1]).encode() if a[0] == "num" else a[1]
                    m = Mem(self.lit(data + b"\0"), 0)
                moves.append((ARGREGS[k], ("lea", m)))
        if name in ("send", "recv"):
            moves += [("r8", ("imm", 0)), ("r9", ("imm", 0))]
        self.parallel_moves(moves)
        if name == "epoll_wait" and self.opts.get("epoll_spin"):
            # poll a few times before sleeping: a server that drains its
            # events quickly then skips the sleep and wake-up that would
            # follow (the result is the same as one blocking call)
            last = self.new("ew")
            done = self.new("ewd")
            top = self.new("ews")
            self.e("movq %r10, %rbx")
            self.e("testq %rbx, %rbx")
            self.e("je %s" % last)
            self.e("movl $%d, %%ebp" % self.opts["epoll_spin"])
            self.label(top)
            self.e("xorl %r10d, %r10d")
            self.e("movl $232, %eax")
            self.e("syscall")
            self.e("testq %rax, %rax")
            self.e("jne %s" % done)
            self.e("decl %ebp")
            self.e("jne %s" % top)
            self.e("movq %rbx, %r10")
            self.label(last)
            self.e("movl $232, %eax")
            self.e("syscall")
            self.label(done)
        else:
            self.e("movl $%d, %%eax" % nr)
            self.e("syscall")
        if post == "affinity":
            # the C library zeroes the rest of the mask and returns 0
            done = self.new("af")
            self.e("testq %rax, %rax")
            self.e("js %s" % done)
            self.e("movq %rsi, %rcx")
            self.e("subq %rax, %rcx")
            self.e("jbe 1f")
            self.e("leaq (%rdx,%rax), %rdi")
            self.e("xorl %eax, %eax")
            self.e("rep stosb")
            self.e("1:")
            self.e("xorl %eax, %eax")
            self.label(done)
        # errors come back as -errno; the C library returns -1
        self.e("movq $-1, %rdx")
        self.e("cmpq $-4095, %rax")
        self.e("cmovaeq %rdx, %rax")
        if st["ret"] is not None:
            p2 = self.mkpool(["rbx", "rbp", "r12", "r13", "r14", "r15", "r11", "rcx"])
            self.store_num(st["ret"], ("reg", "rax"), p2)

    # --- control flow
    def g_if(self, st):
        lelse = self.new("else")
        self.jump(st["cond"], False, lelse)
        self.gen_stmts(st["then"])
        if st["else"]:
            lend = self.new("fi")
            self.e("jmp %s" % lend)
            self.label(lelse)
            self.gen_stmts(st["else"])
            self.label(lend)
        else:
            self.label(lelse)

    def g_evaluate(self, st):
        if self.opts.get("dense_evaluate") and self.g_dense_evaluate(st):
            return
        subj = st["subj"]
        lend = self.new("esac")
        for objs, body in st["whens"]:
            lnext = self.new("when")
            if objs is not None:
                lbody = self.new("then")
                conds = [self.when_cond(subj, o) for o in objs]
                for c in conds[:-1]:
                    if c is True:
                        self.e("jmp %s" % lbody)
                    else:
                        self.jump(c, True, lbody)
                last = conds[-1]
                if last is not True:
                    self.jump(last, False, lnext)
                self.label(lbody)
            self.gen_stmts(body)
            self.e("jmp %s" % lend)
            self.label(lnext)
        self.label(lend)

    def g_dense_evaluate(self, st):
        """Compile dense, disjoint integer WHEN literals to a jump table.

        Ranges, ANY, NOT, nonconstant expressions and overlapping values use
        the normal ordered comparison path. The subject is restricted to
        a numeric data item, and the table is bounded in size.
        """
        subj = st["subj"]
        if subj[0] != "ref" or not self.is_numeric(subj):
            return False
        values = {}
        default = None
        bodies = []
        for objs, body in st["whens"]:
            label = self.new("densewhen")
            if objs is None:
                if default is not None:
                    return False
                default = label
            else:
                if default is not None:
                    return False
                for obj in objs:
                    if obj[0] != "val" or obj[1] or obj[3] is not None:
                        return False
                    if not self.is_numeric(obj[2]):
                        return False
                    val = self.const(obj[2])
                    if val is None or val in values or not imm_ok(val):
                        return False
                    values[val] = label
            bodies.append((label, body))
        if len(values) < 4:
            return False
        lo, hi = min(values), max(values)
        span = hi - lo + 1
        if span > 256 or len(values) * 2 < span:
            return False
        done = self.new("denseend")
        default = default or done
        table = self.new("densetable")
        self.ro.append(".balign 8")
        self.ro.append(table + ":")
        self.ro.extend(".quad " + values.get(n, default) for n in range(lo, hi + 1))
        pool = self.mkpool()
        v = self.ev(subj, pool, want_reg=True)[1]
        if lo:
            self.e("subq $%d, %%%s" % (lo, v))
        # Unsigned comparison also rejects values below lo after subtraction.
        self.e("cmpq $%d, %%%s" % (span - 1, v))
        self.e("ja %s" % default)
        self.e("jmp *%s(,%%%s,8)" % (table, v))
        for label, body in bodies:
            self.label(label)
            self.gen_stmts(body)
            self.e("jmp %s" % done)
        self.label(done)
        return True

    def when_cond(self, subj, obj):
        if obj[0] == "any":
            return True
        if obj[0] == "cond":
            c = obj[1]
            return c if subj[0] == "true" else ("not", c)
        _, neg, lo, hi = obj
        if hi is None:
            c = ("rel", "=", subj, lo)
        else:
            c = ("and", ("rel", ">=", subj, lo), ("rel", "<=", subj, hi))
        return ("not", c) if neg else c

    def g_perform(self, st):
        kind = st["kind"]
        if st["target"]:
            body = lambda: self.e("call %s" % self.para_label(st["target"]))
            inline = False
        else:
            body = None
            inline = True
        ltop = self.new("loop")
        lcont = self.new("next")
        lbrk = self.new("done")

        def run_body():
            if inline:
                self.loops.append((lcont, lbrk))
                self.gen_stmts(st["body"])
                self.loops.pop()
            else:
                body()

        if kind == "once":
            run_body()
            self.label(lcont)
            self.label(lbrk)
            return
        if kind == "times":
            slot = self.hidden_slot(8)
            pool = self.mkpool()
            v = self.ev(st["count"], pool, want_reg=True)
            self.e("movq %%%s, %s" % (v[1], slot))
            self.label(ltop)
            self.e("decq %s" % slot)
            self.e("js %s" % lbrk)
            run_body()
            self.label(lcont)
            self.e("jmp %s" % ltop)
            self.label(lbrk)
            return
        if inline and kind == "until" and not st["after"] and self.scan_loop(st):
            return
        pins = self.pin_loop(st) if inline else []
        if kind == "varying":
            pool = self.mkpool()
            v = self.ev(st["from"], pool)
            self.store_num(st["var"], v, pool)
        if st["after"]:
            self.label(ltop)
            run_body()
            self.label(lcont)
            if kind == "varying":
                pool = self.mkpool()
                v = self.ev(st["by"], pool)
                self.store_num(st["var"], v, pool, op="add")
            self.jump(st["cond"], False, ltop)
            self.label(lbrk)
            self.unpin(pins)
            return
        self.label(ltop)
        self.jump(st["cond"], True, lbrk)
        run_body()
        self.label(lcont)
        if kind == "varying":
            pool = self.mkpool()
            v = self.ev(st["by"], pool)
            self.store_num(st["var"], v, pool, op="add")
        self.e("jmp %s" % ltop)
        self.label(lbrk)
        self.unpin(pins)

    # --- scans: PERFORM UNTIL X(V:1) = c OR ... ADD 1 TO V, 16 bytes at a time
    def byte_const(self, e):
        if e[0] == "str" and len(e[1]) == 1:
            return e[1][0]
        if e[0] == "fig" and len(e[1]) == 1:
            return e[1][0]
        if e[0] == "ref":
            it = e[1]["item"]
            if it.kind != "bin" and it.const is not None and len(it.const) == 1 \
                    and not e[1]["subs"] and e[1]["rs"] is None:
                return it.const[0]
        return None

    def scan_loop(self, st):
        body = st["body"]
        if len(body) != 1 or body[0]["op"] != "add" or body[0]["sign"] != 1 \
                or len(body[0]["dst"]) != 1 or self.const(body[0]["expr"]) != 1:
            return False
        vref = body[0]["dst"][0]
        v = vref["item"]
        if v.kind != "bin" or v.size not in (4, 8) or vref["subs"] or vref["rs"] is not None:
            return False
        terms = []

        def flat(c):
            if c[0] == "or":
                flat(c[1])
                flat(c[2])
            else:
                terms.append(c)
        flat(st["cond"])
        chars = []
        limit = None
        target = None

        def is_v(e):
            return e[0] == "ref" and e[1]["item"] is v and not e[1]["subs"] and e[1]["rs"] is None

        def uses_v(e):
            if isinstance(e, dict):
                return e.get("item") is v or any(uses_v(x) for x in e.values())
            if isinstance(e, (list, tuple)):
                return any(uses_v(x) for x in e)
            return False

        for t in terms:
            if t[0] != "rel":
                return False
            _, op, a, b = t
            if op == ">" and is_v(a) and self.is_numeric(b) and not uses_v(b) and limit is None:
                limit = b
                continue
            if op != "=":
                return False
            if self.byte_const(a) is not None:
                a, b = b, a
            c = self.byte_const(b)
            if c is None or a[0] != "ref":
                return False
            r = a[1]
            it = r["item"]
            if it.kind == "bin" or r["subs"] or r["rs"] is None or not is_v(r["rs"]) \
                    or r["rl"] is None or self.const(r["rl"]) != 1:
                return False
            if target is None:
                target = it
            elif target is not it:
                return False
            if c not in chars:
                chars.append(c)
        if target is None or not 1 <= len(chars) <= 4:
            return False
        # base: the address of X(V:1) is base + V
        pool = self.mkpool()
        vv = self.ev(("ref", vref), pool, want_reg=True)
        cur = vv[1]
        lim = None
        done = self.new("scand")
        found = self.new("scanf")
        top = self.new("scan")
        base = "WS+%d" % (target.offset - 1)
        if limit is not None:
            lv = self.ev(limit, pool, want_reg=True)
            lim = lv[1]
            # V past the limit already: the loop does not run
            self.e("cmpq %%%s, %%%s" % (lim, cur))
            self.e("jg %s" % done)
            self.e("incq %%%s" % lim)  # the first V that stops the loop
        p = pool.take()
        self.e("leaq %s(%%%s), %%%s" % (base, cur, p))
        consts = [self.lit(bytes([c]) * 16, 16) for c in chars]
        self.label(top)
        self.e("movdqu (%%%s), %%xmm0" % p)
        for k, lab in enumerate(consts):
            dst = "%%xmm%d" % (k + 1)
            self.e("movdqa %%xmm0, %s" % dst)
            self.e("pcmpeqb %s(%%rip), %s" % (lab, dst))
        for k in range(2, len(consts) + 1):
            self.e("por %%xmm%d, %%xmm1" % k)
        self.e("pmovmskb %xmm1, %eax")
        self.e("testl %eax, %eax")
        self.e("jne %s" % found)
        self.e("addq $16, %%%s" % p)
        if lim is not None:
            # stop once a whole block lies past the limit
            t = pool.take()
            self.e("leaq %s(%%%s), %%%s" % (base, lim, t))
            self.e("cmpq %%%s, %%%s" % (t, p))
            pool.give(t)
            self.e("jle %s" % top)
            self.e("movq %%%s, %%%s" % (lim, cur))
            self.e("jmp %s" % done)
        else:
            self.e("jmp %s" % top)
        self.label(found)
        self.e("bsfl %eax, %eax")
        self.e("addq %%rax, %%%s" % p)
        self.e("movq %%%s, %%%s" % (p, cur))
        self.e("subq $%s, %%%s" % (base, cur))
        if lim is not None:
            self.e("cmpq %%%s, %%%s" % (lim, cur))
            self.e("cmovgq %%%s, %%%s" % (lim, cur))
        self.label(done)
        self.store_num(vref, ("reg", cur), pool)
        return True

    # --- loops keep their counters in registers
    PIN_REGS = ["r12", "r13", "r14", "r15", "rbx", "rbp"]
    LEAVES = {"call", "exit_para", "stop"}

    def pin_loop(self, st, leaves=None):
        """Put the loop's binary 01-level items in registers while it runs.

        Only for loops that call nothing and cannot leave except through
        their end (or EXIT PERFORM), so every exit passes the store-back."""
        refs = []
        writes = {}
        ok = [True]

        def walk(x, local_exit=False):
            if isinstance(x, dict):
                if "item" in x and "subs" in x:
                    refs.append(x)
                op = x.get("op")
                if (op in (self.LEAVES if leaves is None else leaves) and
                        not (local_exit and op == "exit_para")) or \
                        (op == "perform" and x.get("target")):
                    ok[0] = False
                for key in ("dst", "var", "rem"):
                    t = x.get(key)
                    for r in (t if isinstance(t, list) else [t]):
                        if isinstance(r, dict) and "item" in r:
                            writes[r["item"]] = writes.get(r["item"], 0) + 1
                for k, v in x.items():
                    if k not in ("fn", "line"):
                        walk(v, local_exit or op == "inlined")
            elif isinstance(x, (list, tuple)):
                if len(x) == 3 and x[0] == "cond" and isinstance(x[1], CondName):
                    refs.append({"item": x[1].parent, "subs": x[2], "rs": None})
                    walk(x[2], local_exit)
                    return
                for v in x:
                    walk(v, local_exit)
            elif isinstance(x, CondName):
                pass

        walk({k: v for k, v in st.items() if k != "line"})
        if not ok[0]:
            return []
        redefined = set(id(r.redefines) for r in self.p.records if r.redefines is not None)
        count = {}
        for r in refs:
            it = r["item"]
            good = (it.kind == "bin" and it.size in (4, 8) and it.parent is None and not it.dims
                    and it.redefines is None and id(it) not in redefined and it.const is None
                    and not r["subs"] and r.get("rs") is None)
            if not good:
                count[it] = None
            elif it in count and count[it] is None:
                pass
            else:
                count[it] = count.get(it, 0) + 1
        cands = [it for it, n in count.items() if n and it not in self.pinned]
        cands.sort(key=lambda it: (-(it in writes), -count[it]))
        free = [r for r in self.PIN_REGS if r not in self.pinned.values()]
        pins = []
        for it, r in zip(cands, free):
            m = Mem("WS", it.offset)
            self.e("mov%s %s, %s" % (SUFFIX[it.size], m, reg(r, it.size)))
            self.pinned[it] = r
            pins.append((it, it in writes))
        return pins

    def unpin(self, pins):
        for it, written in pins:
            r = self.pinned.pop(it)
            if written:
                self.e("mov%s %s, %s" % (SUFFIX[it.size], reg(r, it.size), Mem("WS", it.offset)))

    def hidden_slot(self, n):
        off = self.hidden
        self.hidden += n
        return "HID+%d(%%rip)" % off

    def para_label(self, name):
        return "P_" + re.sub(r"[^A-Za-z0-9_]", "_", name)

    # --- conditions
    def jump(self, c, sense, target):
        """Jump to target when c is sense; fall through otherwise."""
        k = c[0]
        if c is True:
            if sense:
                self.e("jmp %s" % target)
            return
        if k == "not":
            return self.jump(c[1], not sense, target)
        if k in ("and", "or"):
            if (k == "and") != sense:
                # and/false or or/true: either side decides alone
                self.jump(c[1], sense, target)
                self.jump(c[2], sense, target)
            else:
                skip = self.new("c")
                self.jump(c[1], not sense, skip)
                self.jump(c[2], sense, target)
                self.label(skip)
            return
        if k == "cond":
            return self.jump(self.cond_expand(c), sense, target)
        if k == "rel":
            return self.relation(c[1], c[2], c[3], sense, target)
        raise self.err("bad condition %r" % (c,))

    def cond_expand(self, c):
        _, cn, subs = c
        ref = ("ref", {"item": cn.parent, "subs": subs, "rs": None, "rl": None, "line": self.line})
        out = None
        for lo, hi in cn.values:
            if hi is None:
                one = ("rel", "=", ref, lo)
            else:
                one = ("and", ("rel", ">=", ref, lo), ("rel", "<=", ref, hi))
            out = one if out is None else ("or", out, one)
        return out

    JCC_S = {"=": "je", "<": "jl", ">": "jg", "<=": "jle", ">=": "jge", "!=": "jne"}
    JCC_U = {"=": "je", "<": "jb", ">": "ja", "<=": "jbe", ">=": "jae", "!=": "jne"}
    NEG = {"=": "!=", "!=": "=", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
    MIRROR = {"=": "=", "!=": "!=", "<": ">", ">": "<", "<=": ">=", ">=": "<="}

    def relation(self, op, a, b, sense, target):
        if not sense:
            op = self.NEG[op]
        if self.is_numeric(a) and (self.is_numeric(b) or b[0] == "fig" and b[1] == b"0") or \
                self.is_numeric(b) and a[0] == "fig" and a[1] == b"0":
            return self.num_relation(op, a, b, target)
        return self.alnum_relation(op, a, b, target)

    def static_true(self, op, x, y):
        return {"=": x == y, "!=": x != y, "<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y}[op]

    def num_relation(self, op, a, b, target):
        ca, cb = self.const(a), self.const(b)
        if ca is not None and cb is not None:
            if self.static_true(op, ca, cb):
                self.e("jmp %s" % target)
            return
        if ca is not None:
            a, b, op, ca, cb = b, a, self.MIRROR[op], cb, ca
        pool = self.mkpool()
        # memory operand against an immediate, without a load
        if cb is not None and a[0] == "ref" and imm_ok(cb):
            it = a[1]["item"]
            s = it.size
            lim = 1 << (8 * s)
            fits = (-(lim >> 1) <= cb < (lim >> 1)) if it.signed else (0 <= cb < lim)
            if fits and s in (4, 8) and it in self.pinned and imm_ok(cb):
                n = cb if s == 8 or it.signed or cb < (1 << 31) else cb - (1 << 32)
                self.e("cmp%s $%d, %s" % (SUFFIX[s], n, reg(self.pinned[it], s)))
                self.e("%s %s" % ((self.JCC_S if it.signed else self.JCC_U)[op], target))
                return
            if fits and s in (1, 2, 4) and it not in self.pinned:
                m, _ = self.addr(a[1], pool)
                n = cb if it.signed or s < 4 or cb < (1 << 31) else cb - (1 << 32)
                if not it.signed and n >= (lim >> 1):
                    n -= lim
                self.e("cmp%s $%d, %s" % (SUFFIX[s], n, m))
                self.e("%s %s" % ((self.JCC_S if it.signed else self.JCC_U)[op], target))
                return
        va = self.ev(a, pool, want_reg=True)
        vb = self.ev(b, pool)
        if vb[0] == "imm" and imm_ok(vb[1]):
            self.e("cmpq $%d, %%%s" % (vb[1], va[1]))
        else:
            if vb[0] == "imm":
                t = pool.take()
                self.e("movabsq $%d, %%%s" % (vb[1], t))
                vb = ("reg", t)
            self.e("cmpq %%%s, %%%s" % (vb[1], va[1]))
        self.e("%s %s" % (self.JCC_S[op], target))

    def alnum_relation(self, op, a, b, target):
        pool = self.mkpool()
        if a[0] in ("str", "fig", "all", "num") or (a[0] == "ref" and a[1]["item"].const is not None
                                                     and a[1]["item"].kind != "bin"
                                                     and not a[1]["subs"] and a[1]["rs"] is None):
            a, b, op = b, a, self.MIRROR[op]
        sa = self.alnum_src(a, pool)
        sb = self.alnum_src(b, pool)
        if sa[0] == "lit" and sb[0] == "lit":
            n = max(len(sa[1]) or 1, len(sb[1]) or 1)
            x = self.lit_fill(sa[1], sa[2] or sa[1][:1], n)
            y = self.lit_fill(sb[1], sb[2] or sb[1][:1], n)
            if self.static_true(op, x, y):
                self.e("jmp %s" % target)
            return
        if sa[0] == "mem" and sa[2][0] == "c" and sb[0] == "lit":
            n = sa[2][1]
            data, fill = sb[1], sb[2]
            if fill is None:
                data = self.lit_fill(data, None, n)
                fill = b" "
            if len(data) > n:
                extra = data[n:]
                if extra.strip(b" "):
                    if op in ("=", "!="):
                        if op == "!=":
                            self.e("jmp %s" % target)
                        return
                    raise self.err("ordering against a literal longer than the field")
                data = data[:n]
            data = self.lit_fill(data, fill, n)
            if n == 1 or op in ("=", "!="):
                if op in ("=", "!=") and n <= 64:
                    return self.chunk_eq(op, sa[1], None, data, target, pool)
                if n == 1:
                    self.e("cmpb $%d, %s" % (data[0], sa[1]))
                    self.e("%s %s" % (self.JCC_U[op], target))
                    return
            sb = ("mem", Mem(self.lit(data), 0), ("c", n))
        if sa[0] == "lit":
            data = self.lit_fill(sa[1], sa[2], max(1, len(sa[1])))
            sa = ("mem", Mem(self.lit(data), 0), ("c", len(data)))
        if sb[0] == "lit":
            data = self.lit_fill(sb[1], sb[2], max(1, len(sb[1])))
            sb = ("mem", Mem(self.lit(data), 0), ("c", len(data)))
        la, lb = sa[2], sb[2]
        if la[0] == "c" and lb[0] == "c" and la[1] == lb[1] and op in ("=", "!=") and la[1] <= 64:
            return self.chunk_eq(op, sa[1], sb[1], None, target, pool)
        if la[0] == "c" and lb[0] == "c" and la[1] == lb[1] == 1:
            t = pool.take()
            self.e("movb %s, %s" % (sb[1], reg(t, 1)))
            self.e("cmpb %s, %s" % (reg(t, 1), sa[1]))
            self.e("%s %s" % (self.JCC_U[op], target))
            return
        self.helpers.add("compare")
        cv = lambda ln: ("imm", ln[1]) if ln[0] == "c" else ("reg", ln[1])
        self.parallel_moves([("rdi", ("lea", sa[1])), ("rsi", cv(la)),
                             ("rdx", ("lea", sb[1])), ("rcx", cv(lb))])
        self.e("call _cob_compare")
        self.e("testl %eax, %eax")
        self.e("%s %s" % (self.JCC_S[op], target))

    def chunk_eq(self, op, ma, mb, data, target, pool):
        """Equality of n bytes at ma with bytes at mb, or with constant data."""
        n = len(data) if data is not None else None
        if n is None:
            raise self.err("internal: chunk_eq needs a length")
        if mb is not None:
            raise self.err("internal")
        return self._chunks(op, ma, lambda i, s, t: self._cmp_imm(ma, i, s, data, t, pool),
                            n, target)

    def _cmp_imm(self, ma, i, s, data, t, pool):
        v = int.from_bytes(data[i:i + s], "little")
        if s == 8:
            if v >= 1 << 63:
                v -= 1 << 64
            if imm_ok(v):
                self.e("cmpq $%d, %s" % (v, ma.at(i)))
            else:
                self.e("movabsq $%d, %%%s" % (v, t))
                self.e("cmpq %%%s, %s" % (t, ma.at(i)))
        else:
            if s == 4 and v >= 1 << 31:
                v -= 1 << 32
            if s == 2 and v >= 1 << 15:
                v -= 1 << 16
            if s == 1 and v >= 128:
                v -= 256
            self.e("cmp%s $%d, %s" % (SUFFIX[s], v, ma.at(i)))

    def _chunks(self, op, ma, emit_cmp, n, target):
        pool = self.mkpool([r for r in POOL if r not in ma.regs()])
        t = pool.take()
        pieces = []
        i = 0
        while i < n:
            left = n - i
            s = 8 if left >= 8 else 4 if left >= 4 else 2 if left >= 2 else 1
            pieces.append((i, s))
            i += s
        if op == "!=":
            for i, s in pieces:
                emit_cmp(i, s, t)
                self.e("jne %s" % target)
        else:
            skip = self.new("ne")
            for i, s in pieces[:-1]:
                emit_cmp(i, s, t)
                self.e("jne %s" % skip)
            i, s = pieces[-1]
            emit_cmp(i, s, t)
            self.e("je %s" % target)
            self.label(skip)

    # --- the program
    def generate(self):
        p = self.p
        self.e(".text")
        self.out.append(".globl _start")
        self.label("_start")
        self.emit_init()
        order = []
        sections = {}
        for name, stmts, line, section in p.paras:
            if stmts is None:
                sections[name] = []
                order.append(("S", name))
            elif section is not None and section in sections:
                sections[section].append(name)
            else:
                order.append(("P", name))
        for kind, name in order:
            self.e("call %s" % self.para_label(name))
        self.label("_cob_exit")
        self.e("xorl %edi, %edi")
        self.e("movl $231, %eax")
        self.e("syscall")
        for name, paras in sections.items():
            self.label(self.para_label(name))
            for pn in paras:
                self.e("call %s" % self.para_label(pn))
            self.e("ret")
        for name, stmts, line, section in p.paras:
            if stmts is None:
                continue
            self.out.append("")
            self.out.append("# %s (line %d)" % (name, line))
            self.label(self.para_label(name))
            self.para_end = self.new("end")
            self.line = line
            # a paragraph that calls nothing keeps its counters in registers;
            # EXIT PARAGRAPH reaches the store-back at its end, STOP RUN needs none
            pins = self.pin_loop({"op": "para", "body": stmts}, leaves={"call"})
            self.gen_stmts(stmts)
            self.label(self.para_end)
            self.unpin(pins)
            self.e("ret")
        self.emit_helpers()
        tail = ["", ".section .rodata", ".balign 16"] + self.ro
        tail += ["", ".bss", ".balign 64", "WS:\t.skip %d" % self.ws_size,
                 ".balign 64", "HID:\t.skip %d" % max(8, self.hidden),
                 "DBUF:\t.skip 4096", "DLEN:\t.skip 8",
                 "", '.section .note.GNU-stack,"",@progbits', ""]
        return "\n".join(self.out + tail)

    def emit_init(self):
        img = self.image
        n = len(img)
        i = 0
        copies = []  # (offset, bytes)
        fills = []  # (offset, length, byte)
        while i < n:
            j = i
            while j < n and img[j] == img[i]:
                j += 1
            if j - i >= 32:
                if img[i] != 0:
                    fills.append((i, j - i, img[i]))
                i = j
                continue
            # a stretch of mixed bytes, up to the next long run
            k = i
            while k < n:
                m = k
                while m < n and img[m] == img[k]:
                    m += 1
                if m - k >= 32:
                    break
                k = m
            chunk = bytes(img[i:k])
            if chunk.strip(b"\0"):
                copies.append((i, chunk))
            i = k
        # fills that repeat at a fixed stride (a table's rows) become a loop
        k = 0
        while k < len(fills):
            off, ln, byte = fills[k]
            m = k + 1
            if m < len(fills):
                stride = fills[m][0] - off
                while m < len(fills) and fills[m][1:] == (ln, byte) and \
                        fills[m][0] - fills[m - 1][0] == stride:
                    m += 1
            if m - k >= 4:
                top = self.new("init")
                self.e("leaq WS+%d(%%rip), %%rdx" % off)
                self.e("movl $%d, %%r8d" % (m - k))
                self.label(top)
                self.e("movq %rdx, %rdi")
                self.e("movl $%d, %%ecx" % ln)
                self.e("movb $%d, %%al" % byte)
                self.e("rep stosb")
                self.e("addq $%d, %%rdx" % stride)
                self.e("decl %r8d")
                self.e("jne %s" % top)
                k = m
            else:
                self.rep_fill(Mem("WS", off), ln, byte)
                k += 1
        for off, chunk in copies:
            lab = self.lit(chunk)
            self.e("leaq %s(%%rip), %%rsi" % lab)
            self.e("leaq WS+%d(%%rip), %%rdi" % off)
            self.e("movl $%d, %%ecx" % len(chunk))
            self.e("rep movsb")

    def emit_helpers(self):
        h = self.helpers
        out = self.out
        if "move" in h:
            # rdi dst, rdx dst length, rsi src, rcx src length: copy, then pad
            out += """
_cob_move:
	testq %rdx, %rdx
	jle 9f
	testq %rcx, %rcx
	jg 1f
	xorl %ecx, %ecx
1:	cmpq %rcx, %rdx
	jge 2f
	movq %rdx, %rcx
2:	subq %rcx, %rdx
	cmpq $16, %rcx
	ja 7f
	cmpq $8, %rcx
	jb 4f
	movq (%rsi), %rax
	movq -8(%rsi,%rcx), %r8
	movq %rax, (%rdi)
	movq %r8, -8(%rdi,%rcx)
	jmp 8f
4:	cmpq $4, %rcx
	jb 5f
	movl (%rsi), %eax
	movl -4(%rsi,%rcx), %r8d
	movl %eax, (%rdi)
	movl %r8d, -4(%rdi,%rcx)
	jmp 8f
5:	testq %rcx, %rcx
	je 8f
	movzbl (%rsi), %eax
	movb %al, (%rdi)
	cmpq $2, %rcx
	jb 8f
	movzwl -2(%rsi,%rcx), %eax
	movw %ax, -2(%rdi,%rcx)
	jmp 8f
7:	movq %rcx, %r8
	rep movsb
	subq %r8, %rdi
	movq %r8, %rcx
8:	testq %rdx, %rdx
	je 9f
	addq %rcx, %rdi
	movq %rdx, %rcx
	movb $32, %al
	rep stosb
9:	ret
""".split("\n")
        if "fill" in h:
            out += """
_cob_fill:
	testq %rcx, %rcx
	jle 1f
	rep stosb
1:	ret
""".split("\n")
        if "compare" in h:
            # rdi a, rsi a length, rdx b, rcx b length: -1, 0 or 1 in eax,
            # the shorter one padded with spaces
            out += """
_cob_compare:
	testq %rsi, %rsi
	jg 1f
	xorl %esi, %esi
1:	testq %rcx, %rcx
	jg 2f
	xorl %ecx, %ecx
2:	movq %rsi, %r8
	cmpq %rcx, %r8
	jle 3f
	movq %rcx, %r8
3:	xorl %r9d, %r9d
4:	cmpq %r8, %r9
	jge 6f
	movzbl (%rdi,%r9), %eax
	movzbl (%rdx,%r9), %r10d
	incq %r9
	cmpl %r10d, %eax
	je 4b
5:	sbbl %eax, %eax
	orl $1, %eax
	ret
6:	cmpq %rsi, %r9
	jge 7f
	movzbl (%rdi,%r9), %eax
	incq %r9
	cmpl $32, %eax
	je 6b
	jmp 5b
7:	cmpq %rcx, %r9
	jge 8f
	movzbl (%rdx,%r9), %r10d
	incq %r9
	movl $32, %eax
	cmpl %r10d, %eax
	je 7b
	jmp 5b
8:	xorl %eax, %eax
	ret
""".split("\n")
        if "convert" in h:
            out += """
_cob_convert:
	testq %rcx, %rcx
	jle 2f
1:	movzbl (%rdi), %eax
	movb (%rsi,%rax), %al
	movb %al, (%rdi)
	incq %rdi
	decq %rcx
	jne 1b
2:	ret
""".split("\n")
        if "display" in h:
            # a buffer that DISPLAY fills and then writes in one go
            out += """
_cob_dput:
	movq DLEN(%rip), %rdi
1:	testq %rcx, %rcx
	jle 3f
	cmpq $4096, %rdi
	jb 2f
	pushq %rsi
	pushq %rcx
	movq %rdi, DLEN(%rip)
	movl $1, %edi
	call _cob_dflush
	popq %rcx
	popq %rsi
	xorl %edi, %edi
2:	movb (%rsi), %al
	leaq DBUF(%rip), %rdx
	movb %al, (%rdx,%rdi)
	incq %rdi
	incq %rsi
	decq %rcx
	jmp 1b
3:	movq %rdi, DLEN(%rip)
	ret
_cob_dnl:
	leaq NL(%rip), %rsi
	movl $1, %ecx
	jmp _cob_dput
_cob_dflush:
	movq DLEN(%rip), %rdx
	leaq DBUF(%rip), %rsi
	movl $1, %eax
	syscall
	movq $0, DLEN(%rip)
	ret
_cob_dnum:
	subq $32, %rsp
	movq %rsp, %rsi
	testl %edx, %edx
	je 2f
	movb $43, (%rsi)
	testq %rax, %rax
	jns 1f
	movb $45, (%rsi)
	negq %rax
1:	incq %rsi
2:	leaq (%rsi,%rcx), %rdi
	movq %rcx, %r9
	movq %rax, %r8
	movl $10, %r10d
3:	movq %r8, %rax
	xorl %edx, %edx
	divq %r10
	movq %rax, %r8
	addb $48, %dl
	decq %rdi
	movb %dl, (%rdi)
	decq %rcx
	jne 3b
	addq %r9, %rsi
	movq %rsi, %rcx
	subq %rsp, %rcx
	movq %rsp, %rsi
	call _cob_dput
	addq $32, %rsp
	ret
""".split("\n")
            self.ro.append("NL:\t.byte 10")


# ---------------------------------------------------------------------------
# driver
# ---------------------------------------------------------------------------

def inline_leaf_paragraphs(p, max_statements=24):
    """Inline small, non-recursive PERFORM-once paragraphs at AST level.

    External CALLs, paragraph calls, paragraph/program exits and STOP RUN
    remain out-of-line. Wrapping in a single-iteration inline PERFORM keeps
    the scope of an existing EXIT PERFORM separate from the caller.
    """
    def walk(x):
        if isinstance(x, dict):
            yield x
            for v in x.values():
                yield from walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                yield from walk(v)

    candidates = {}
    for name, body, line, sec in p.paras:
        if body is None:
            continue
        stmts = [d for d in walk(body) if "op" in d]
        if not stmts or len(stmts) > max_statements:
            continue
        if any(d["op"] in ("call", "exit_para", "stop") or
               (d["op"] == "perform" and d.get("target")) for d in stmts):
            continue
        candidates[name] = body

    def transform(x):
        if isinstance(x, dict):
            if (x.get("op") == "perform" and x.get("kind") == "once" and
                    x.get("target") in candidates):
                return {**x, "target": None, "body": candidates[x["target"]]}
            return {k: transform(v) for k, v in x.items()}
        if isinstance(x, list):
            return [transform(v) for v in x]
        if isinstance(x, tuple):
            return tuple(transform(v) for v in x)
        return x

    p.paras = [(name, transform(body), line, sec)
               for name, body, line, sec in p.paras]


def inline_single_use_paragraphs(p, max_statements=220):
    """Inline bounded single-site PERFORM-once paragraphs without recursion.

    Keep original paragraph bodies, including any fall-through entry.
    A dedicated AST scope preserves EXIT PARAGRAPH and EXIT PERFORM.
    """
    def walk(x):
        if isinstance(x, dict):
            yield x
            for v in x.values():
                yield from walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                yield from walk(v)
    bodies = {name: body for name, body, _, _ in p.paras if body is not None}
    uses, edges = {}, {}
    for name, body in bodies.items():
        edges[name] = set()
        for st in walk(body):
            if st.get("op") == "perform" and st.get("target"):
                target = st["target"]
                uses.setdefault(target, []).append(st["kind"])
                edges[name].add(target)
    def recursive(node, seen):
        if node not in bodies:
            return True  # unknown/section target: keep out of line
        if node in seen:
            return True
        return any(recursive(t, seen | {node}) for t in edges[node])
    selected = {name for name, body in bodies.items()
                if uses.get(name) == ["once"]
                and 0 < sum("op" in st for st in walk(body)) <= max_statements
                and not any(st.get("op") in ("call", "stop") for st in walk(body))
                and not recursive(name, set())}
    def transform(x):
        if isinstance(x, dict):
            if x.get("op") == "perform" and x.get("kind") == "once" and x.get("target") in selected:
                return {"op": "inlined", "body": transform(bodies[x["target"]]), "line": x.get("line")}
            return {k: transform(v) for k, v in x.items()}
        if isinstance(x, list):
            return [transform(v) for v in x]
        if isinstance(x, tuple):
            return tuple(transform(v) for v in x)
        return x
    p.paras = [(name, transform(body), line, sec) for name, body, line, sec in p.paras]


def compile_source(text, free=False, opts=None):
    lines = read_source(text, free)
    toks = tokenize(lines)
    p = Parser(toks)
    p.parse()
    size, image = finish_items(p)
    find_constants(p, image)
    if opts and opts.get("inline_leaves"):
        inline_leaf_paragraphs(p)
    if opts and opts.get("inline_single_use"):
        inline_single_use_paragraphs(p)
    g = Gen(p, size, image, opts)
    return g.generate()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cobasm", description="COBOL to x86-64 assembly")
    ap.add_argument("source")
    ap.add_argument("-o", dest="output")
    ap.add_argument("-S", action="store_true", help="write the assembly and stop")
    ap.add_argument("--free", action="store_true", help="free-format source")
    ap.add_argument("--epoll-spin", type=int, default=0, metavar="N",
                    help="CALL \"epoll_wait\" polls up to N times before it sleeps (default 0)")
    ap.add_argument("--dense-evaluate", action="store_true",
                    help="lower dense integer EVALUATE to bounded jump tables")
    ap.add_argument("--inline-leaves", action="store_true",
                    help="inline small leaf PERFORM paragraphs")
    ap.add_argument("--inline-single-use", action="store_true", help="inline bounded nonrecursive single-site PERFORM-once paragraphs")
    ap.add_argument("--version", action="version", version="cobasm " + __version__)
    a = ap.parse_args(argv)
    with open(a.source, encoding="latin-1") as f:
        text = f.read()
    try:
        asm = compile_source(text, a.free, {"epoll_spin": a.epoll_spin, "dense_evaluate": a.dense_evaluate, "inline_leaves": a.inline_leaves, "inline_single_use": a.inline_single_use})
    except CobolError as ex:
        where = ":%d" % ex.line if ex.line else ""
        print("%s%s: error: %s" % (a.source, where, ex), file=sys.stderr)
        return 1
    base = os.path.splitext(os.path.basename(a.source))[0]
    if a.S:
        out = a.output or base + ".s"
        with open(out, "w") as f:
            f.write(asm)
        return 0
    out = a.output or base
    with tempfile.TemporaryDirectory() as tmp:
        s = os.path.join(tmp, "prog.s")
        o = os.path.join(tmp, "prog.o")
        with open(s, "w") as f:
            f.write(asm)
        for cmd in (["as", "--64", "-o", o, s],
                    ["ld", "-static", "-nostdlib", "-z", "noexecstack", "-o", out, o]):
            r = subprocess.run(cmd)
            if r.returncode != 0:
                print("%s: error: %s failed" % (a.source, cmd[0]), file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
