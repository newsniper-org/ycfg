"""cfg 술어 대수 — Rust `cfg(all/any/not, key = "value")`의 미러.

외부 의존성 없음(stdlib만). `Pred`는 활성 cfg 집합(`has_flag`/`has_pair`를
제공하는 객체)에 대해 평가된다. Rust의 cfg 문법과 1:1 대응하는 작은 파서도
포함한다 — import 훅(Tier C)이 데코레이터/`with` 안의 문자열 술어를
**컴파일 이전에** 평가할 때 쓰인다.
"""

import re
from dataclasses import dataclass


class Pred:
    """술어 추상 기반 클래스. `&`, `|`, `~`로 합성 가능."""

    def eval(self, q) -> bool:  # q: has_flag(name)/has_pair(key, value) 제공
        raise NotImplementedError

    def __and__(self, other: "Pred | str | tuple") -> "Pred":
        return All((self, _coerce(other)))

    def __or__(self, other: "Pred | str | tuple") -> "Pred":
        return Any((self, _coerce(other)))

    def __invert__(self) -> "Pred":
        return Not(self)


@dataclass(frozen=True)
class Flag(Pred):
    """`cfg(unix)`처럼 값이 없는 플래그."""
    name: str

    def eval(self, q) -> bool:
        return q.has_flag(self.name)

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class KeyValue(Pred):
    """`cfg(target_os = "linux")`, `cfg(feature = "fast")`."""
    key: str
    value: str

    def eval(self, q) -> bool:
        return q.has_pair(self.key, self.value)

    def __str__(self) -> str:
        return f'{self.key} = "{self.value}"'


@dataclass(frozen=True)
class All(Pred):
    preds: tuple

    def eval(self, q) -> bool:
        return all(p.eval(q) for p in self.preds)

    def __str__(self) -> str:
        return "all(" + ", ".join(map(str, self.preds)) + ")"


@dataclass(frozen=True)
class Any(Pred):
    preds: tuple

    def eval(self, q) -> bool:
        return any(p.eval(q) for p in self.preds)

    def __str__(self) -> str:
        return "any(" + ", ".join(map(str, self.preds)) + ")"


@dataclass(frozen=True)
class Not(Pred):
    pred: Pred

    def eval(self, q) -> bool:
        return not self.pred.eval(q)

    def __str__(self) -> str:
        return f"not({self.pred})"


# ── 생성자(DSL) ────────────────────────────────────────────────────────────
def flag(name: str) -> Flag:
    return Flag(name)


def kv(key: str, value: str) -> KeyValue:
    return KeyValue(key, value)


def feature(name: str) -> KeyValue:
    """Cargo feature ↔ Python extra. `feature("fast")` == `cfg(feature = "fast")`."""
    return KeyValue("feature", name)


def all_(*preds) -> All:
    return All(tuple(_coerce(p) for p in preds))


def any_(*preds) -> Any:
    return Any(tuple(_coerce(p) for p in preds))


def not_(pred) -> Not:
    return Not(_coerce(pred))


def _coerce(x) -> Pred:
    if isinstance(x, Pred):
        return x
    if isinstance(x, str):
        return Flag(x)  # "unix"
    if isinstance(x, tuple) and len(x) == 2:
        return KeyValue(str(x[0]), str(x[1]))  # ("target_os", "linux")
    raise TypeError(f"cfg 술어로 변환할 수 없음: {x!r}")


# ── 문자열 파서(Rust cfg 문법) ─────────────────────────────────────────────
#   pred     := ('all' | 'any') '(' predlist ')'
#             | 'not' '(' pred ')'
#             | IDENT [ '=' STRING ]
#   predlist := pred (',' pred)* [',']
_TOKEN = re.compile(
    r"""\s*(?:(?P<lpar>\()|(?P<rpar>\))|(?P<comma>,)|(?P<eq>=)"""
    r"""|(?P<str>"(?:[^"\\]|\\.)*")|(?P<ident>[A-Za-z_][A-Za-z0-9_]*))"""
)


def _tokenize(s: str):
    pos, out = 0, []
    while pos < len(s):
        if s[pos].isspace():
            pos += 1
            continue
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            raise SyntaxError(f"cfg 술어 토큰화 실패 (위치 {pos}): {s!r}")
        pos = m.end()
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
    out.append(("end", ""))
    return out


class _Parser:
    def __init__(self, toks):
        self.toks, self.i = toks, 0

    def _peek(self):
        return self.toks[self.i]

    def _next(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def _expect(self, kind):
        k, v = self._next()
        if k != kind:
            raise SyntaxError(f"cfg: '{kind}' 기대했으나 {k!r}({v!r})")

    def pred(self) -> Pred:
        kind, val = self._peek()
        if kind == "ident" and val in ("all", "any", "not"):
            self._next()
            self._expect("lpar")
            if val == "not":
                inner = self.pred()
                self._expect("rpar")
                return Not(inner)
            preds = [self.pred()]
            while self._peek()[0] == "comma":
                self._next()
                if self._peek()[0] == "rpar":  # 후행 콤마 허용
                    break
                preds.append(self.pred())
            self._expect("rpar")
            return All(tuple(preds)) if val == "all" else Any(tuple(preds))
        if kind == "ident":
            self._next()
            if self._peek()[0] == "eq":
                self._next()
                k2, v2 = self._next()
                if k2 != "str":
                    raise SyntaxError(f"cfg: '=' 뒤 문자열 기대, {k2!r}")
                return KeyValue(val, _unquote(v2))
            return Flag(val)
        raise SyntaxError(f"cfg 술어 파싱 실패: 예상치 못한 {kind!r}")

    def finish(self):
        if self._peek()[0] != "end":
            raise SyntaxError("cfg 술어: 잉여 토큰")


def _unquote(s: str) -> str:
    return bytes(s[1:-1], "utf-8").decode("unicode_escape")


def parse(text: str) -> Pred:
    """`'all(unix, not(test), feature = "fast")'` → `Pred`."""
    p = _Parser(_tokenize(text))
    node = p.pred()
    p.finish()
    return node
