"""최소 LSP 서버 — cfg 진단을 에디터에 인라인 표시.

외부 의존성 0(stdlib만). JSON-RPC over stdio로 LSP의 핵심만 구현한다:
initialize / didOpen / didChange / didSave / didClose → `publishDiagnostics`.

editor 연동(예):
  * Neovim:  vim.lsp.start({ name='ycfg', cmd={'ycfg-lsp'},
                             root_dir=vim.fn.getcwd() })
  * 일반 LSP 클라이언트: 명령 `ycfg-lsp`(stdio)를 python 파일에 연결.
feature 그룹 선언은 환경변수 YCFG_LINT_SETUP 또는 initializationOptions.setup
(모듈 이름 배열)로 주입한다.

좌표: LSP는 0-기반 (line, character)를 쓰고 character는 기본 인코딩인 **UTF-16
코드 단위**다. ast의 col_offset은 UTF-8 바이트, SyntaxError.offset은 1-기반
코드포인트이므로 줄 텍스트를 보고 UTF-16으로 환산한다(한글·이모지 줄에서도 정확).
"""

import ast
import io
import json
import os
import sys
import tokenize
from urllib.parse import unquote, urlparse
from urllib.request import pathname2url, url2pathname

from ._predicate import All, Any, Not, parse
from .lint import (
    _Analyzer, _DefCollector, _default_roots, _env_setup, _finalize, _split_lines, load_setup,
)

SEVERITY_ERROR = 1
SEVERITY_WARNING = 2


def uri_to_path(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return uri
    return url2pathname(unquote(parsed.path))


def path_to_uri(path: str) -> str:
    return "file://" + pathname2url(os.path.abspath(path))


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _byte_col_to_utf16(line: str, byte_col: int) -> int:
    """UTF-8 바이트 열(ast col_offset) → UTF-16 코드 단위 열(LSP character)."""
    return _utf16_len(line.encode("utf-8")[:byte_col].decode("utf-8", "ignore"))


def _char_col_to_utf16(line: str, char_col: int) -> int:
    """코드포인트 열 → UTF-16 코드 단위 열."""
    return _utf16_len(line[:char_col])


def _line(lines, idx):
    return lines[idx] if lines is not None and 0 <= idx < len(lines) else None


def to_diagnostic(finding, lines=None) -> dict:
    """Finding → LSP Diagnostic. lines(원문 줄 목록)가 있으면 UTF-16으로 환산."""
    def get(i):
        if lines is not None:
            return _line(lines, i)
        return finding.line_text if i == finding.lineno - 1 else None

    line = max(finding.lineno - 1, 0)
    text = get(line)
    start = _byte_col_to_utf16(text, finding.col) if text is not None else max(finding.col, 0)
    end_line, end = line, None
    if finding.end_lineno is not None and finding.end_col is not None:
        end_line = finding.end_lineno - 1
        etext = get(end_line)
        if etext is not None:
            end = _byte_col_to_utf16(etext, finding.end_col)
        elif end_line == line:
            end = start + (finding.end_col - finding.col)
    if end is None:
        end_line, end = line, start + max(_utf16_len(finding.name), 1)
    return {
        "range": {
            "start": {"line": line, "character": start},
            "end": {"line": end_line, "character": end},
        },
        "severity": SEVERITY_WARNING,
        "code": finding.code,
        "source": "ycfg",
        "message": finding.message(),
    }


def _syntax_diagnostic(exc: SyntaxError, lines=None) -> dict:
    line = max((exc.lineno or 1) - 1, 0)
    char = max((exc.offset or 1) - 1, 0)  # str 입력이면 1-기반 코드포인트
    text = _line(lines, line)
    if text is not None:
        char = _char_col_to_utf16(text, char)
    return {
        "range": {
            "start": {"line": line, "character": char},
            "end": {"line": line, "character": char + 1},
        },
        "severity": SEVERITY_ERROR,
        "code": "YCF999",
        "source": "ycfg",
        "message": f"syntax error: {exc.msg}",
    }


def _lint(source: str, path: str, roots):
    """(tree, noqa 적용된 findings). 구문오류면 SyntaxError를 그대로 던진다."""
    tree = ast.parse(source, path)
    analyzer = _Analyzer(roots if roots is not None else _default_roots([path]))
    return tree, _finalize(analyzer.lint_tree(tree, path), source)


def diagnostics(source: str, path: str, roots=None) -> list:
    """소스에 대한 LSP Diagnostic dict 목록(파싱 실패 시 구문오류 1건)."""
    lines = _split_lines(source)
    try:
        _tree, findings = _lint(source, path, roots)
    except SyntaxError as exc:
        return [_syntax_diagnostic(exc, lines)]
    return [to_diagnostic(f, lines) for f in findings]


def _simplify(p):
    """all(x)/any(x) → x 로 단조 단순화(가드 문자열을 간결하게)."""
    if isinstance(p, (All, Any)):
        sub = [_simplify(x) for x in p.preds]
        if len(sub) == 1:
            return sub[0]
        return type(p)(tuple(sub))
    if isinstance(p, Not):
        return Not(_simplify(p.pred))
    return p


def _cond_str(def_cond_text: str) -> str:
    try:
        return str(_simplify(parse(def_cond_text)))
    except SyntaxError:
        return def_cond_text


def _enclosing(tree, line):
    """1-기반 line을 감싸는 (가장 안쪽 statement, 가장 안쪽 FunctionDef)."""
    best_stmt = None
    func = None
    for node in ast.walk(tree):
        end = getattr(node, "end_lineno", None)
        if end is None or not isinstance(node, ast.stmt):
            continue
        if not (node.lineno <= line <= end):
            continue
        if best_stmt is None or node.lineno > best_stmt.lineno:
            best_stmt = node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if func is None or node.lineno > func.lineno:
                func = node
    return best_stmt, func


def _edit(sl, sc, el, ec, new_text):
    return {
        "range": {"start": {"line": sl, "character": sc},
                  "end": {"line": el, "character": ec}},
        "newText": new_text,
    }


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _string_inner_lines(text: str) -> set:
    """여러 줄 문자열 리터럴의 *연속* 줄(0-기반). 들여쓰면 문자열 값이 바뀐다."""
    out = set()
    starts = {getattr(tokenize, n) for n in ("FSTRING_START", "TSTRING_START") if hasattr(tokenize, n)}
    ends = {getattr(tokenize, n) for n in ("FSTRING_END", "TSTRING_END") if hasattr(tokenize, n)}
    stack = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text, newline=None).readline):
            if tok.type == tokenize.STRING and tok.end[0] > tok.start[0]:
                out.update(range(tok.start[0], tok.end[0]))  # 1-기반 start+1..end → 0-기반
            elif tok.type in starts:
                stack.append(tok.start[0])
            elif tok.type in ends and stack:
                first = stack.pop()
                if tok.end[0] > first:
                    out.update(range(first, tok.end[0]))
    except (tokenize.TokenError, SyntaxError):
        pass
    return out


def _wrap_edit(text, stmt, cond):
    """stmt를 `if cfg("cond"):` 블록으로 감싸는 TextEdit.

    들여쓰기는 원문 그대로(탭 파일이면 탭 한 단계), 여러 줄 문자열의 연속 줄과
    빈 줄은 건드리지 않는다.
    """
    lines = _split_lines(text)
    a, b = stmt.lineno - 1, stmt.end_lineno - 1
    indent = _leading_ws(lines[a])
    unit = "\t" if "\t" in indent else "    "
    inner = _string_inner_lines(text)
    new = [f'{indent}if cfg("{cond}"):']
    for i in range(a, b + 1):
        ln = lines[i]
        new.append(ln if (i in inner or not ln.strip()) else unit + ln)
    return _edit(a, 0, b, _utf16_len(lines[b]), "\n".join(new))


def _decorator_edit(text, func, cond):
    """func 위에 `@cfg("cond")` 데코레이터를 추가하는 TextEdit."""
    first = func.decorator_list[0].lineno if func.decorator_list else func.lineno
    line0 = first - 1
    indent = _leading_ws(_split_lines(text)[line0])
    return _edit(line0, 0, line0, 0, f'{indent}@cfg("{cond}")\n')


_CFG_IMPORT = "from ycfg import cfg\n"


def _import_line(tree):
    """`from ycfg import cfg`를 넣을 0-기반 줄(docstring·__future__ 다음). 필요 없으면 None."""
    if "cfg" in _DefCollector().run(tree):
        return None  # 이미 모듈 스코프에 cfg가 바인딩됨
    line = 0
    for i, s in enumerate(tree.body):
        is_doc = (i == 0 and isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                  and isinstance(s.value.value, str))
        is_future = isinstance(s, ast.ImportFrom) and s.module == "__future__"
        if not (is_doc or is_future):
            break
        line = s.end_lineno
    return line


def _with_import(edit, import_line):
    """주 편집(+필요하면 cfg import 삽입). 주 편집은 항상 목록의 첫 번째다.

    삽입 지점이 주 편집 시작과 같으면(겹침 방지) 한 편집으로 합친다.
    """
    if import_line is None:
        return [edit]
    start = edit["range"]["start"]
    if start["line"] == import_line and start["character"] == 0:
        merged = dict(edit, newText=_CFG_IMPORT + edit["newText"])
        return [merged]
    return [edit, _edit(import_line, 0, import_line, 0, _CFG_IMPORT)]


def _action(title, uri, edits, diag):
    return {
        "title": title,
        "kind": "quickfix",
        "diagnostics": [diag],
        "edit": {"changes": {uri: edits}},
    }


def _actions_for(finding, tree, text, uri, lines=None):
    cond = _cond_str(finding.def_cond)
    diag = to_diagnostic(finding, lines if lines is not None else _split_lines(text))
    stmt, func = _enclosing(tree, finding.lineno)
    imp = _import_line(tree)
    actions = []
    if stmt is not None and not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        actions.append(_action(
            f'Guard with `if cfg("{cond}")`', uri,
            _with_import(_wrap_edit(text, stmt, cond), imp), diag))
    if func is not None and finding.kind in ("use", "attr"):
        actions.append(_action(
            f'Add `@cfg("{cond}")` to `{func.name}`', uri,
            _with_import(_decorator_edit(text, func, cond), imp), diag))
    return actions


class _Server:
    """stdio JSON-RPC 루프. 테스트를 위해 임의의 바이트 스트림을 받는다."""

    def __init__(self, rstream, wstream):
        self.r = rstream
        self.w = wstream
        self.roots = None
        self._shutdown = False
        self.docs = {}  # uri -> 현재 텍스트(코드 액션용)

    # ── 프레이밍 ──────────────────────────────────────────────────────
    def _read(self):
        headers = {}
        while True:
            line = self.r.readline()
            if not line:
                return None  # EOF
            line = line.strip()
            if line == b"":
                break
            if b":" in line:
                key, _, val = line.partition(b":")
                headers[key.strip().lower()] = val.strip()
        length = int(headers.get(b"content-length", b"0"))
        body = self.r.read(length)
        if not body:
            return None
        try:
            return json.loads(body.decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    def _send(self, msg):
        data = json.dumps(msg).encode("utf-8")
        self.w.write(b"Content-Length: %d\r\n\r\n" % len(data))
        self.w.write(data)
        self.w.flush()

    def _notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _reply(self, msg_id, result):
        self._send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    # ── 루프/디스패치 ─────────────────────────────────────────────────
    def serve(self):
        while True:
            msg = self._read()
            if msg is None:
                break
            self._dispatch(msg)
            if self._shutdown and msg.get("method") == "exit":
                break

    def _dispatch(self, msg):
        method = msg.get("method")
        if method == "initialize":
            opts = (msg.get("params") or {}).get("initializationOptions") or {}
            load_setup(list(opts.get("setup") or []) + _env_setup())
            self._reply(msg.get("id"), {
                "capabilities": {
                    "textDocumentSync": 1,  # 1 = Full
                    "codeActionProvider": True,
                },
                "serverInfo": {"name": "ycfg-lsp"},
            })
        elif method in (
            "textDocument/didOpen",
            "textDocument/didChange",
            "textDocument/didSave",
        ):
            self._lint_doc(msg.get("params") or {}, method)
        elif method == "textDocument/codeAction":
            self._reply(msg.get("id"), self._code_actions(msg.get("params") or {}))
        elif method == "textDocument/didClose":
            uri = (msg["params"]["textDocument"]["uri"])
            self.docs.pop(uri, None)
            self._notify("textDocument/publishDiagnostics",
                         {"uri": uri, "diagnostics": []})
        elif method == "shutdown":
            self._shutdown = True
            self._reply(msg.get("id"), None)
        # initialized / exit / 기타 알림은 무시

    def _lint_doc(self, params, method):
        td = params.get("textDocument") or {}
        uri = td.get("uri")
        if not uri:
            return
        path = uri_to_path(uri)
        text = self._extract_text(params, method)
        if text is None:  # didSave 등 본문 없음 → 디스크에서
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            except OSError:
                return
        self.docs[uri] = text
        roots = self.roots if self.roots is not None else _default_roots([path])
        self._notify("textDocument/publishDiagnostics",
                     {"uri": uri, "diagnostics": diagnostics(text, path, roots)})

    # ── 코드 액션 ─────────────────────────────────────────────────────
    def _code_actions(self, params):
        td = params.get("textDocument") or {}
        uri = td.get("uri")
        rng = params.get("range") or {}
        if not uri or uri not in self.docs:
            return []
        path = uri_to_path(uri)
        text = self.docs[uri]
        roots = self.roots if self.roots is not None else _default_roots([path])
        try:
            tree, findings = _lint(text, path, roots)
        except SyntaxError:
            return []
        lines = _split_lines(text)
        lo = (rng.get("start") or {}).get("line", 0)
        hi = (rng.get("end") or {}).get("line", lo)
        actions = []
        for f in findings:
            if not (lo <= f.lineno - 1 <= hi):
                continue
            actions.extend(_actions_for(f, tree, text, uri, lines))
        return actions

    @staticmethod
    def _extract_text(params, method):
        if method == "textDocument/didOpen":
            return (params.get("textDocument") or {}).get("text")
        if method == "textDocument/didChange":
            changes = params.get("contentChanges") or []
            if changes:  # Full sync → 마지막 변경이 문서 전체
                return changes[-1].get("text")
            return None
        return params.get("text")  # didSave가 text를 포함하는 경우


def main(argv=None) -> int:
    load_setup(_env_setup())
    _Server(sys.stdin.buffer, sys.stdout.buffer).serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
