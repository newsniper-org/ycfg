"""최소 LSP 서버 — cfg 진단을 에디터에 인라인 표시.

외부 의존성 0(stdlib만). JSON-RPC over stdio로 LSP의 핵심만 구현한다:
initialize / didOpen / didChange / didSave / didClose → `publishDiagnostics`.

editor 연동(예):
  * Neovim:  vim.lsp.start({ name='ycfg', cmd={'ycfg-lsp'},
                             root_dir=vim.fn.getcwd() })
  * 일반 LSP 클라이언트: 명령 `ycfg-lsp`(stdio)를 python 파일에 연결.
feature 그룹 선언은 환경변수 YCFG_LINT_SETUP 또는 initializationOptions.setup
(모듈 이름 배열)로 주입한다.

좌표: LSP는 0-기반 (line, character)를 쓴다. ast의 1-기반 lineno와 0-기반
col_offset을 변환한다. character는 ASCII 식별자 기준(비-ASCII 줄에서는 utf-16
환산이 어긋날 수 있음 — 한계).
"""

import ast
import json
import os
import sys
from urllib.parse import unquote, urlparse
from urllib.request import pathname2url, url2pathname

from .lint import _Analyzer, _default_roots, _env_setup, load_setup

SEVERITY_ERROR = 1
SEVERITY_WARNING = 2


def uri_to_path(uri: str) -> str:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return uri
    return url2pathname(unquote(parsed.path))


def path_to_uri(path: str) -> str:
    return "file://" + pathname2url(os.path.abspath(path))


def to_diagnostic(finding) -> dict:
    line = max(finding.lineno - 1, 0)
    start = max(finding.col, 0)
    end = start + max(len(finding.name), 1)
    return {
        "range": {
            "start": {"line": line, "character": start},
            "end": {"line": line, "character": end},
        },
        "severity": SEVERITY_WARNING,
        "code": finding.code,
        "source": "ycfg",
        "message": finding.message(),
    }


def _syntax_diagnostic(exc: SyntaxError) -> dict:
    line = max((exc.lineno or 1) - 1, 0)
    char = max((exc.offset or 1) - 1, 0)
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


def diagnostics(source: str, path: str, roots=None) -> list:
    """소스에 대한 LSP Diagnostic dict 목록(파싱 실패 시 구문오류 1건)."""
    try:
        tree = ast.parse(source, path)
    except SyntaxError as exc:
        return [_syntax_diagnostic(exc)]
    analyzer = _Analyzer(roots if roots is not None else _default_roots([path]))
    return [to_diagnostic(f) for f in analyzer.lint_tree(tree, path)]


class _Server:
    """stdio JSON-RPC 루프. 테스트를 위해 임의의 바이트 스트림을 받는다."""

    def __init__(self, rstream, wstream):
        self.r = rstream
        self.w = wstream
        self.roots = None
        self._shutdown = False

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
                "capabilities": {"textDocumentSync": 1},  # 1 = Full
                "serverInfo": {"name": "ycfg-lsp"},
            })
        elif method in (
            "textDocument/didOpen",
            "textDocument/didChange",
            "textDocument/didSave",
        ):
            self._lint_doc(msg.get("params") or {}, method)
        elif method == "textDocument/didClose":
            uri = (msg["params"]["textDocument"]["uri"])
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
        roots = self.roots if self.roots is not None else _default_roots([path])
        self._notify("textDocument/publishDiagnostics",
                     {"uri": uri, "diagnostics": diagnostics(text, path, roots)})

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
