"""소스 코덱 방식 — import 훅과 **다른 메커니즘**의 Tier C.

`# coding: ycfg` 코딩 쿠키가 달린 파일은, 파이썬이 그 소스를 읽어 컴파일할 때
이 코덱의 `decode`를 거친다. 여기서 거짓 cfg 코드를 걷어낸 소스 텍스트를
돌려준다. 따라서:

  장점: `install(...)`로 meta_path를 건드릴 필요 없이 **파일 단위 opt-in**.
        표준 SourceFileLoader가 그대로 처리(빌드 도구 무관).
  단점: 코덱이 파일을 읽기 *전에* 등록돼 있어야 한다(부트스트랩: .pth /
        sitecustomize / 대상 import 전에 `ycfg.codec.register()`).
        표준 로더가 결과를 .pyc로 캐시하므로 cfg(feature 등)를 바꿨다면
        `__pycache__`를 지우거나 PYTHONDONTWRITEBYTECODE를 써야 한다.

**줄 번호 보존**: `ast.unparse` 왕복 대신 원문 텍스트를 제자리 치환한다(들여쓰기를
다시 하지 않음). 살아남은 코드는 원래 줄·열 그대로라 트레이스백이 정확하다.

  * `@cfg(거짓)` def/class        → 같은 줄 수의 `pass` + 빈 줄
  * `@cfg(참)` 데코레이터 줄       → 빈 줄
  * `@cfg_attr(참, attr)`          → `@attr` (속성 1개일 때), 거짓이면 빈 줄
  * `with cfg(p):`                 → `if True:` / `if False:` + `pass`
  * `if cfg(p):` / `elif cfg(p):`  → 테스트를 `True`/`False`로, 버리는 가지는 `pass`
  * `case P if cfg(p):`            → guard를 `True`/`False`로, 거짓이면 본문 `pass`

한 줄에 펼 수 없는 경우(속성 2개 이상인 `cfg_attr` 등)는 예전처럼
`ast.unparse`로 폴백한다(그 파일만 줄 번호가 어긋남).
"""

import ast
import bisect
import codecs
import io
import re
import tokenize

from . import _state
from ._hook import _cfg_attr_spec, _cfg_pred, strip_tree

CODEC_NAME = "ycfg"
_utf8 = codecs.lookup("utf-8")
_NL = re.compile(r"\r\n|\r|\n")


class _Fallback(Exception):
    """줄 보존 치환이 불가능 → unparse 폴백."""


class _LineEditor:
    """원문에 대한 비중첩 치환 모음. 모든 치환은 줄 수를 보존한다."""

    def __init__(self, source: str):
        self.src = source
        self.line_starts = [0] + [m.end() for m in _NL.finditer(source)]
        self.edits = []
        self._newlines = None  # NEWLINE 토큰(논리 줄 끝) 오프셋, 지연 계산

    # ── 좌표 ──────────────────────────────────────────────────────────
    def _line_text(self, lineno):
        a = self.line_starts[lineno - 1]
        b = self.line_starts[lineno] if lineno < len(self.line_starts) else len(self.src)
        return self.src[a:b]

    def off(self, lineno, byte_col):
        """ast (1-기반 줄, UTF-8 바이트 열) → 문자열 오프셋."""
        line = self._line_text(lineno)
        return self.line_starts[lineno - 1] + len(
            line.encode("utf-8")[:byte_col].decode("utf-8", "ignore")
        )

    def start(self, node):
        return self.off(node.lineno, node.col_offset)

    def end(self, node):
        return self.off(node.end_lineno, node.end_col_offset)

    def logical_line_end(self, pos):
        """pos 이후 첫 NEWLINE 토큰의 위치(= 그 논리 줄의 끝, 개행 직전)."""
        if self._newlines is None:
            self._newlines = []
            try:
                for tok in tokenize.generate_tokens(io.StringIO(self.src).readline):
                    if tok.type == tokenize.NEWLINE:
                        row, col = tok.start
                        self._newlines.append(self.line_starts[row - 1] + col)
            except (tokenize.TokenError, SyntaxError) as exc:
                raise _Fallback from exc
        i = bisect.bisect_left(self._newlines, pos)
        if i == len(self._newlines):
            return len(self.src)
        return self._newlines[i]

    # ── 치환 ──────────────────────────────────────────────────────────
    def replace(self, a, b, text):
        """[a, b)를 text로 바꾸되 사라지는 개행 수만큼 뒤에 개행을 채운다."""
        old = self.src.count("\n", a, b) + self.src.count("\r", a, b) - self.src.count("\r\n", a, b)
        new = text.count("\n")
        if new > old:
            raise _Fallback
        self.edits.append((a, b, text + "\n" * (old - new)))

    def replace_expr(self, node, text):
        """식 노드를 text로. 여러 줄이면 괄호로 감싸 개행이 괄호 안에 머물게 한다."""
        a, b = self.start(node), self.end(node)
        if node.lineno != node.end_lineno:
            lines = node.end_lineno - node.lineno
            self.edits.append((a, b, "(" + text + "\n" * lines + ")"))
        else:
            self.replace(a, b, text)

    def discard_suite(self, stmts):
        """버리는 suite를 같은 줄 수의 `pass`로(컴파일조차 되지 않게)."""
        self.replace(self.start(stmts[0]), self.end(stmts[-1]), "pass")

    def result(self):
        out, last = [], 0
        for a, b, text in sorted(self.edits):
            if a < last:
                raise _Fallback  # 중첩(있어선 안 됨)
            out.append(self.src[last:a])
            out.append(text)
            last = b
        out.append(self.src[last:])
        return "".join(out)


class _TextStripper:
    """`_hook._Stripper`와 같은 판정을 원문 텍스트 치환으로 수행."""

    def __init__(self, ed: _LineEditor, cfgs):
        self.ed = ed
        self.cfgs = cfgs

    def suite(self, stmts):
        for s in stmts:
            self.stmt(s)

    def stmt(self, s):
        t = type(s)
        if t in (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef):
            self._def(s)
        elif t is ast.If:
            self._if(s)
        elif t is ast.With and len(s.items) == 1 and (p := _cfg_pred(s.items[0].context_expr)) is not None:
            self._with(s, p)
        elif t is ast.Match:
            self._match(s)
        else:
            for name in ("body", "orelse", "finalbody"):
                block = getattr(s, name, None)
                if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                    self.suite(block)
            for h in getattr(s, "handlers", ()) or ():
                self.suite(h.body)

    def _decorator_span(self, node, deco):
        """데코레이터 한 줄(`@`부터 논리 줄 끝까지) 범위."""
        a = self.ed.off(deco.lineno, node.col_offset)  # `@`는 def와 같은 들여쓰기
        return a, self.ed.logical_line_end(self.ed.end(deco))

    def _resolve_attrs(self, attrs):
        out = []
        for attr in attrs:
            spec = _cfg_attr_spec(attr)
            if spec is not None:
                pred, inner = spec
                if self.cfgs.eval(pred):
                    out.extend(self._resolve_attrs(inner))
            else:
                out.append(attr)
        return out

    def _def(self, node):
        ed = self.ed
        for deco in node.decorator_list:
            pred = _cfg_pred(deco)
            if pred is not None and not self.cfgs.eval(pred):
                first = node.decorator_list[0]
                ed.replace(ed.off(first.lineno, node.col_offset), ed.end(node), "pass")
                return  # 정의 전체 삭제(본문은 컴파일조차 안 됨)
        for deco in node.decorator_list:
            if _cfg_pred(deco) is not None:
                ed.replace(*self._decorator_span(node, deco), "")  # 참 → 마커 제거
                continue
            spec = _cfg_attr_spec(deco)
            if spec is None:
                continue
            pred, attrs = spec
            resolved = self._resolve_attrs(attrs) if self.cfgs.eval(pred) else []
            if not resolved:
                ed.replace(*self._decorator_span(node, deco), "")
            elif len(resolved) == 1:
                seg = ast.get_source_segment(ed.src, resolved[0])
                if seg is None:
                    raise _Fallback
                if "\n" in seg or "\r" in seg:
                    seg = "(" + seg + ")"  # 여러 줄 속성: 개행을 괄호 안에
                ed.replace(ed.start(deco), ed.end(deco), seg)
            else:
                raise _Fallback  # 데코레이터 한 줄에 여러 속성을 펼 수 없음
        self.suite(node.body)

    def _is_elif(self, node):
        return (len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If)
                and node.orelse[0].col_offset == node.col_offset
                and node.orelse[0].lineno > node.lineno)

    def _discard_orelse(self, node):
        if not node.orelse:
            return
        if self._is_elif(node):
            # `elif …` 절 전체 → 같은 들여쓰기의 `pass` 문(if 다음 형제 문장)
            self.ed.replace(self.ed.start(node.orelse[0]), self.ed.end(node.orelse[0]), "pass")
        else:
            self.ed.discard_suite(node.orelse)

    def _keep_orelse(self, node):
        if self._is_elif(node):
            self._if(node.orelse[0])
        else:
            self.suite(node.orelse)

    def _if(self, node):
        pred = _cfg_pred(node.test)
        if pred is None:
            self.suite(node.body)
            self._keep_orelse(node)
            return
        if self.cfgs.eval(pred):
            self.ed.replace_expr(node.test, "True")
            self.suite(node.body)
            self._discard_orelse(node)
        else:
            self.ed.replace_expr(node.test, "False")
            self.ed.discard_suite(node.body)
            self._keep_orelse(node)

    def _with(self, node, pred):
        ed = self.ed
        kw = ed.start(node)
        if ed.src[kw:kw + 4] != "with":
            raise _Fallback
        ed.replace(kw, kw + 4, "if")
        item = node.items[0]
        last = item.optional_vars if item.optional_vars is not None else item.context_expr
        a, b = ed.start(item.context_expr), ed.end(last)
        keep = self.cfgs.eval(pred)
        text = "True" if keep else "False"
        lines = last.end_lineno - item.context_expr.lineno
        ed.edits.append((a, b, "(" + text + "\n" * lines + ")") if lines else (a, b, text))
        if keep:
            self.suite(node.body)
        else:
            ed.discard_suite(node.body)

    def _match(self, node):
        preds = [_cfg_pred(c.guard) if c.guard is not None else None for c in node.cases]
        if all(p is not None and not self.cfgs.eval(p) for p in preds):
            # 훅처럼 모든 암이 사라지면 match 문 자체를 제거(subject도 평가하지 않음)
            self.ed.replace(self.ed.start(node), self.ed.end(node), "pass")
            return
        for case in node.cases:
            pred = _cfg_pred(case.guard) if case.guard is not None else None
            if pred is None:
                self.suite(case.body)
            elif self.cfgs.eval(pred):
                self.ed.replace_expr(case.guard, "True")
                self.suite(case.body)
            else:
                self.ed.replace_expr(case.guard, "False")  # 이 암은 절대 매치 안 됨
                self.ed.discard_suite(case.body)


def _transform_lines(source: str, cfgs) -> str:
    """줄 번호를 보존하는 스트리핑. 불가능하면 _Fallback."""
    tree = ast.parse(source)
    ed = _LineEditor(source)
    _TextStripper(ed, cfgs).suite(tree.body)
    out = ed.result()
    try:
        ast.parse(out)  # 내부 오류 방어: 결과가 파싱되지 않으면 폴백
    except SyntaxError as exc:
        raise _Fallback from exc
    return out if out.endswith(("\n", "\r")) else out + "\n"


def _transform_source(source: str) -> str:
    cfgs = _state.active()
    try:
        return _transform_lines(source, cfgs)
    except _Fallback:
        tree = strip_tree(ast.parse(source), cfgs)
        # 끝 개행 필수: 없으면 compile(bytes) 경로(= 파일 import)의 토크나이저가
        # 마지막 줄을 SyntaxError로 처리한다.
        return ast.unparse(tree) + "\n"


def _decode(data, errors: str = "strict"):
    raw = bytes(data)
    if not raw:
        # 빈 입력 → 빈 출력. TextIOWrapper는 EOF에서 decode(b"", final=True)를
        # 반복 호출하므로 여기서 "\n"을 내면 readline()이 끝나지 않는다.
        return "", 0
    text = raw.decode("utf-8", errors)
    return _transform_source(text), len(raw)


class _IncrementalDecoder(codecs.BufferedIncrementalDecoder):
    # 전체를 모은 뒤(final) 한 번에 변환 — 부분 스트리핑은 의미가 없다.
    def _buffer_decode(self, input, errors, final):
        if not final:
            return "", 0
        return _decode(input, errors)


class _StreamReader(codecs.StreamReader):
    def decode(self, input, errors="strict"):
        return _decode(input, errors)


def _search(name: str):
    if name.replace("-", "_").lower() != CODEC_NAME:
        return None
    return codecs.CodecInfo(
        name=CODEC_NAME,
        encode=_utf8.encode,  # 쓰기는 utf-8 패스스루
        decode=_decode,
        incrementalencoder=_utf8.incrementalencoder,
        incrementaldecoder=_IncrementalDecoder,
        streamreader=_StreamReader,
        streamwriter=_utf8.streamwriter,
    )


_registered = False


def register() -> None:
    """`ycfg` 코덱을 등록한다(멱등). 대상 파일 import 전에 호출돼야 한다."""
    global _registered
    if not _registered:
        codecs.register(_search)
        _registered = True
