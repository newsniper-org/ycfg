"""Tier C — import 훅 기반 AST 스트리핑 (Rust `#[cfg]`의 충실한 미러).

소스를 `compile()` 하기 **전에** AST에서 거짓 cfg 노드를 삭제한다. 따라서
잘려나간 코드는:
  * 바이트코드로 컴파일되지 않고,
  * 의미적으로 유효할 필요가 없으며(파싱만 되면 됨 — Rust가 토큰 유효만 요구하듯),
  * 정말로 사라진다.

처리 대상(소스에 문자열 술어로 표기):
  * `@cfg("pred")`            함수/비동기함수/클래스 → 거짓이면 정의 전체 삭제
  * `with cfg("pred"): …`     블록 → 거짓이면 삭제, 참이면 껍데기 제거 후 본문 인라인

cfg 집합이 바뀌면 결과가 달라지므로 .pyc 캐시를 우회한다(Rust도 cfg가 바뀌면
재컴파일한다).
"""

import ast
import importlib
import sys
from importlib.abc import MetaPathFinder
from importlib.machinery import PathFinder, SourceFileLoader
from importlib.util import decode_source

from . import _state
from ._predicate import parse


def _is_named(func: ast.AST, name: str) -> bool:
    return (isinstance(func, ast.Name) and func.id == name) or (
        isinstance(func, ast.Attribute) and func.attr == name
    )


def _str_arg(node: ast.AST):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _cfg_pred(node: ast.AST):
    """`cfg("문자열")` 호출이면 Pred를, 아니면 None을 돌려준다."""
    if (
        isinstance(node, ast.Call)
        and _is_named(node.func, "cfg")
        and len(node.args) == 1
        and not node.keywords
        and (s := _str_arg(node.args[0])) is not None
    ):
        return parse(s)
    return None


def _cfg_attr_spec(node: ast.AST):
    """`cfg_attr("문자열", attr, ...)`이면 (Pred, [attr 노드])를, 아니면 None."""
    if (
        isinstance(node, ast.Call)
        and _is_named(node.func, "cfg_attr")
        and len(node.args) >= 1
        and not node.keywords
        and (s := _str_arg(node.args[0])) is not None
    ):
        return parse(s), node.args[1:]
    return None


class _Stripper(ast.NodeTransformer):
    def __init__(self, cfgs):
        self.cfgs = cfgs

    def _strip_def(self, node):
        keep = []
        for deco in node.decorator_list:
            pred = _cfg_pred(deco)
            if pred is not None:
                if not self.cfgs.eval(pred):
                    return None  # 정의 전체 삭제 (컴파일조차 안 됨)
                continue  # cfg() 마커 자체는 제거
            spec = _cfg_attr_spec(deco)
            if spec is not None:
                attr_pred, attrs = spec
                if self.cfgs.eval(attr_pred):
                    keep.extend(self._resolve_attrs(attrs))  # 참 → 속성 적용(중첩 해석)
                continue  # 거짓 → 아무 속성도 적용 안 함(드롭)
            keep.append(deco)
        node.decorator_list = keep
        self.generic_visit(node)
        return node

    def _resolve_attrs(self, attrs):
        """cfg_attr의 속성 목록을 평탄화한다. 다중 속성 + 중첩 cfg_attr 지원.

        `cfg_attr("a", cfg_attr("b", x))` → a,b 모두 참일 때만 x. 내부 cfg_attr를
        컴파일 이전에 재귀적으로 해석하므로 런타임 비용이 0이 된다.
        """
        out = []
        for attr in attrs:
            spec = _cfg_attr_spec(attr)
            if spec is not None:
                inner_pred, inner_attrs = spec
                if self.cfgs.eval(inner_pred):
                    out.extend(self._resolve_attrs(inner_attrs))
                # 거짓 → 드롭
            else:
                out.append(attr)
        return out

    visit_FunctionDef = _strip_def
    visit_AsyncFunctionDef = _strip_def
    visit_ClassDef = _strip_def

    def _inline(self, stmts):
        out = []
        for stmt in stmts:
            res = self.visit(stmt)
            if res is None:
                continue
            out.extend(res if isinstance(res, list) else [res])
        return out

    def visit_If(self, node):
        # `if cfg("pred"): ... [else: ...]` → 택한 가지만 남기고 나머지는 삭제.
        # 안 택한 가지는 컴파일조차 안 되므로 의미적으로 유효할 필요가 없다.
        pred = _cfg_pred(node.test)
        if pred is not None:
            taken = node.body if self.cfgs.eval(pred) else node.orelse
            return self._inline(taken)
        self.generic_visit(node)
        return node

    def visit_With(self, node):
        if len(node.items) == 1:
            pred = _cfg_pred(node.items[0].context_expr)
            if pred is not None:
                if not self.cfgs.eval(pred):
                    return None  # 블록 삭제
                # 참: with 껍데기를 벗기고 본문을 그대로 인라인
                return self._inline(node.body)
        self.generic_visit(node)
        return node

    def visit_Match(self, node):
        # `case PATTERN if cfg("pred"):` → 거짓이면 암 삭제, 참이면 guard 제거.
        # (Rust의 match 암에 붙는 #[cfg]에 해당.) 본문 내부도 재귀 스트리핑.
        kept = []
        for case in node.cases:
            if case.guard is not None:
                pred = _cfg_pred(case.guard)
                if pred is not None:
                    if not self.cfgs.eval(pred):
                        continue  # 암 삭제
                    # 참 → guard 제거(패턴만으로 매치). 단 `case _`/`case x`처럼
                    # 무조건 패턴이면 guard를 없앨 때 뒤 암이 "unreachable"
                    # SyntaxError가 되므로 상수 True guard로 남긴다.
                    case.guard = (
                        ast.copy_location(ast.Constant(True), case.guard)
                        if _irrefutable(case.pattern) else None
                    )
            case.body = self._inline(case.body)
            kept.append(case)
        if not kept:
            return None  # 모든 암이 사라지면 match 문 자체를 제거
        node.cases = kept
        return node


# 본문(body)이 비면 안 되는 노드들 — 스트리핑으로 블록이 텅 비면 `pass`를 넣는다.
_NEEDS_BODY = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
    ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith,
    ast.If, ast.Try, ast.ExceptHandler, ast.match_case,
) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())


_TRY_TYPES = (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())


def _irrefutable(pattern) -> bool:
    """`case _` / `case x` / `case (x as y)` / `case a | _` 같은 무조건 패턴인가."""
    if isinstance(pattern, ast.MatchAs):
        return pattern.pattern is None or _irrefutable(pattern.pattern)
    if isinstance(pattern, ast.MatchOr):
        return any(_irrefutable(p) for p in pattern.patterns)
    return False


def _fix_empty(tree):
    """스트리핑 후 비어버린 블록에 `ast.Pass`를 채워 컴파일 가능 상태를 보장."""
    for node in ast.walk(tree):
        if isinstance(node, _NEEDS_BODY) and isinstance(getattr(node, "body", None), list):
            if not node.body:
                node.body = [ast.Pass()]
        # `try: … finally: <전부 스트리핑>` → except도 finally도 없는 try는 불법.
        if isinstance(node, _TRY_TYPES) and not node.handlers and not node.finalbody:
            node.finalbody = [ast.Pass()]
    ast.fix_missing_locations(tree)
    return tree


def strip_tree(tree, cfgs):
    """AST를 제자리 스트리핑하고 빈 블록을 보정해 돌려준다(훅·코덱 공용)."""
    tree = _Stripper(cfgs).visit(tree)
    return _fix_empty(tree)


class _CfgLoader(SourceFileLoader):
    def source_to_code(self, data, path, *, _optimize=-1):
        src = decode_source(data) if isinstance(data, (bytes, bytearray)) else data
        tree = strip_tree(ast.parse(src, path), _state.active())
        return compile(tree, path, "exec", dont_inherit=True, optimize=_optimize)

    def get_code(self, fullname):
        # .pyc 캐시 우회: 항상 소스에서 (재)스트리핑·재컴파일한다.
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _CfgFinder(MetaPathFinder):
    def __init__(self, prefixes):
        self.prefixes = tuple(prefixes)

    def _match(self, name: str) -> bool:
        return any(name == p or name.startswith(p + ".") for p in self.prefixes)

    def find_spec(self, fullname, path=None, target=None):
        if not self._match(fullname):
            return None
        # 표준 PathFinder로 위치만 찾고 로더만 우리 것으로 교체(재귀 없음).
        spec = PathFinder.find_spec(fullname, path, target)
        origin = getattr(spec, "origin", None)
        if spec is None or not origin or not origin.endswith(".py"):
            return None
        spec.loader = _CfgLoader(fullname, origin)
        return spec


_installed: list[_CfgFinder] = []


def install(*prefixes: str) -> _CfgFinder:
    """주어진 패키지 prefix들에 대해 AST 스트리핑 훅을 설치한다.

    반드시 대상 패키지를 import 하기 **전에** 호출해야 한다(이미 import·캐시된
    모듈에는 적용되지 않는다).
    """
    if not prefixes:
        raise ValueError("install()에는 최소 하나의 패키지 prefix가 필요하다")
    for name in prefixes:
        if name in sys.modules:
            import warnings

            warnings.warn(
                f"ycfg.install: {name!r}은(는) 이미 import됨 — 훅이 적용되지 않는다",
                stacklevel=2,
            )
    finder = _CfgFinder(prefixes)
    sys.meta_path.insert(0, finder)
    _installed.append(finder)
    importlib.invalidate_caches()
    return finder


def uninstall() -> None:
    while _installed:
        try:
            sys.meta_path.remove(_installed.pop())
        except ValueError:
            pass
    importlib.invalidate_caches()
