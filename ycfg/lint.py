"""cfg-aware 린터 — cfg로 잘려나갈 수 있는 심볼 참조를 정적 검출.

Rust는 cfg로 제거된 항목을 가드 없이 참조하면 컴파일 에러를 낸다. ycfg의
스트리핑(Tier C)엔 그 보장이 없으므로 이 린터가 대신한다.

원리(추상 해석):
  * 각 모듈-스코프 심볼의 **정의 조건** def_cond = (그 심볼을 정의하는 모든
    지점의 cfg 조건의 OR)을 구한다.
  * 각 참조의 **사용 조건** use_cond = (그 참조를 감싸는 모든 cfg 게이트의 AND)
    을 구한다(`@cfg`, `if cfg`, `with cfg`, `case … if cfg`, 그리고 바깥 def/class의
    `@cfg`까지 누적). `if`/삼항/`and`·`or` 단락평가의 테스트식은 `cfg()`/`enabled()`
    호출과 `not`/`and`/`or` 조합(런타임 조건이 섞여도)에서 술어를 뽑는다.
  * 제어흐름: 같은 문장 리스트에서 앞 가지가 return/raise/continue/break로 끝나면
    뒤 형제 문장의 사용 조건을 좁힌다(`if not cfg("unix"): return` 가드).
  * 어떤 cfg 조합에서 `use_cond ∧ ¬def_cond` 가 참이면(=참조는 살아있는데 정의는
    사라지는 설정이 존재) 경고한다. SAT는 관련 atom에 대한 전수 탐색으로 풀되,
    알려진 제약(target_* 등 단일값 키, 상호 배타 feature 그룹, unix/windows)을
    반영해 거짓양성을 줄인다.

범위: cross-module. import는 실행하지 않고 디스크에서 해석한다 — `from m import x`,
`from m import *`(리터럴 `__all__` 또는 공개 이름), 모듈 별칭의 속성 체인
(`a.b.c`, 패키지 서브모듈·`from . import x` 재노출을 따라감). 3.14의 지연
애너테이션(PEP 649)이라 애너테이션 표현식은 검사하지 않는다(접근 전엔 평가되지
않음). `# noqa[: YCF00x]`는 lint_source/lint_file/check_paths/LSP에서 존중된다.
"""

import ast
import builtins
import itertools
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field

from . import _features
from ._hook import _irrefutable, _is_named
from ._predicate import All, Any, Flag, KeyValue, Not, parse

_TRUE = All(())
_FALSE = Any(())
_BUILTINS = frozenset(dir(builtins)) | {
    "__name__", "__file__", "__doc__", "__package__", "__spec__",
    "__loader__", "__builtins__", "__annotations__", "__dict__", "__path__",
}


def _and(a, b):
    if a is _TRUE:
        return b
    if b is _TRUE:
        return a
    if a is _FALSE or b is _FALSE:
        return _FALSE
    return All((a, b))


def _or(a, b):
    if a is _TRUE or b is _TRUE:
        return _TRUE
    if a is _FALSE:
        return b
    if b is _FALSE:
        return a
    return Any((a, b))


def _neg(p):
    if p is _TRUE:
        return _FALSE
    if p is _FALSE:
        return _TRUE
    if isinstance(p, Not):
        return p.pred
    return Not(p)


def _and_all(preds):
    out = _TRUE
    for p in preds:
        out = _and(out, p)
    return out


def _or_all(preds):
    out = _FALSE
    for p in preds:
        out = _or(out, p)
    return out


# ── 게이트 인식: if/삼항/단락평가의 테스트식 → (참일 때, 거짓일 때) 술어 ────────
def _gate_callee(func, name) -> bool:
    if name == "cfg":
        return _is_named(func, "cfg")  # 훅과 같은 규칙(스트리핑 대상과 일치)
    # `enabled`는 흔한 메서드 이름(`flags.enabled("beta")`)이라 bare 이름과
    # `ycfg.enabled`만 받는다.
    return (isinstance(func, ast.Name) and func.id == name) or (
        isinstance(func, ast.Attribute) and func.attr == name
        and isinstance(func.value, ast.Name) and func.value.id == "ycfg"
    )


def _gate_call(node, names=("cfg", "enabled")):
    """`cfg("…")` / `enabled("…")` 호출이면 Pred(파싱 실패·기타면 None).

    `enabled()`는 스트리핑되지 않지만(Tier A, 양쪽 분기 컴파일) Python은 안 택한
    가지를 실행하지 않으므로 NameError 관점에선 `if cfg`와 똑같은 가드다.
    """
    if (
        isinstance(node, ast.Call)
        and any(_gate_callee(node.func, n) for n in names)
        and len(node.args) == 1
        and not node.keywords
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        try:
            return parse(node.args[0].value)
        except SyntaxError:
            return None
    return None


def _branch_preds(expr):
    """테스트식이 참/거짓일 때 함의되는 cfg 술어 (T, F). 모르면 _TRUE(정보 없음).

    `not`, `and`, `or` 조합과 런타임 조건이 섞인 식도 다룬다:
    `cfg(a) and x`가 참이면 a는 참이지만, 거짓일 때는 a에 대해 아무것도 모른다.
    """
    p = _gate_call(expr)
    if p is not None:
        return p, _neg(p)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        t, f = _branch_preds(expr.operand)
        return f, t
    if isinstance(expr, ast.BoolOp):
        pairs = [_branch_preds(v) for v in expr.values]
        ts = [t for t, _ in pairs]
        fs = [f for _, f in pairs]
        if isinstance(expr.op, ast.And):
            return _and_all(ts), _or_all(fs)
        return _or_all(ts), _and_all(fs)
    return _TRUE, _TRUE


# ── 제어흐름: 문장 뒤로 실행이 "흘러 내려가는" cfg 조건 ─────────────────────────
_TERMINATORS = (ast.Return, ast.Raise, ast.Continue, ast.Break)
_TRY_TYPES = (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())


def _fallthrough_suite(stmts, raise_exits=True):
    out = _TRUE
    for s in stmts:
        out = _and(out, _fallthrough(s, raise_exits))
        if out is _FALSE:
            break
    return out


def _fallthrough(s, raise_exits=True):
    """문장 s를 지나 다음 형제 문장에 도달하는 cfg 조건(모르면 _TRUE).

    `if not cfg("unix"): return` 뒤의 문장은 unix에서만 실행된다 — 이를 사용
    조건에 반영해 early-return 가드를 인식한다. 정의 조건에는 쓰지 않는다
    (발견을 줄이는 방향으로만 작동하도록).
    """
    if isinstance(s, ast.Raise) and not raise_exits:
        return _TRUE  # 바깥 `with`(contextlib.suppress 등)가 예외를 삼킬 수 있음
    if isinstance(s, _TERMINATORS):
        return _FALSE
    if isinstance(s, ast.If):
        t, f = _branch_preds(s.test)
        return _or(_and(t, _fallthrough_suite(s.body, raise_exits)),
                   _and(f, _fallthrough_suite(s.orelse, raise_exits)))
    if isinstance(s, ast.With):
        p = _cfg_pred_safe(s.items[0].context_expr) if len(s.items) == 1 else None
        if p is None:  # 일반 컨텍스트 매니저는 예외를 삼킬 수 있다
            return _fallthrough_suite(s.body, raise_exits=False)
        return _or(_and(p, _fallthrough_suite(s.body, raise_exits)), _neg(p))
    if isinstance(s, ast.AsyncWith):
        return _fallthrough_suite(s.body, raise_exits=False)
    if isinstance(s, _TRY_TYPES):
        normal = _and(_fallthrough_suite(s.body, raise_exits),
                      _fallthrough_suite(s.orelse, raise_exits))
        handled = _or_all(_fallthrough_suite(h.body, raise_exits) for h in s.handlers)
        return _and(_or(normal, handled), _fallthrough_suite(s.finalbody, raise_exits))
    if isinstance(s, ast.Match):
        out = _FALSE
        exhaustive = False
        for case in s.cases:
            g = _TRUE
            if case.guard is not None:
                g, _ = _branch_preds(case.guard)
            elif _irrefutable(case.pattern):
                exhaustive = True
            out = _or(out, _and(g, _fallthrough_suite(case.body, raise_exits)))
        return out if exhaustive else _TRUE
    return _TRUE  # def/class/loop/단순문 등: 흘러 내려간다고 본다(보수적)


def _cfg_pred_safe(node):
    return _gate_call(node, names=("cfg",))


# ── SAT: atom 수집 / 평가 / 제약 ────────────────────────────────────────────
def _collect_atoms(pred, out):
    if isinstance(pred, Flag):
        out.add(("flag", pred.name))
    elif isinstance(pred, KeyValue):
        out.add(("kv", pred.key, pred.value))
    elif isinstance(pred, Not):
        _collect_atoms(pred.pred, out)
    elif isinstance(pred, (All, Any)):
        for p in pred.preds:
            _collect_atoms(p, out)


def _eval(pred, a):
    if isinstance(pred, Flag):
        return a.get(("flag", pred.name), False)
    if isinstance(pred, KeyValue):
        return a.get(("kv", pred.key, pred.value), False)
    if isinstance(pred, Not):
        return not _eval(pred.pred, a)
    if isinstance(pred, All):
        return all(_eval(p, a) for p in pred.preds)
    if isinstance(pred, Any):
        return any(_eval(p, a) for p in pred.preds)
    raise TypeError(pred)


_SINGLE_VALUE_KEYS = {
    "target_os", "target_arch", "target_pointer_width",
    "target_endian", "target_family",
}
_EXCLUSIVE_FLAGS = ({"unix", "windows"},)


def _constraints_ok(a) -> bool:
    """현실에서 불가능한 cfg 조합(반례 후보)을 걸러낸다."""
    # 단일값 플랫폼 키(target_os 등): 알 수 없는 값이 많으므로 '최대 하나'만.
    by_key = defaultdict(list)
    for atom, v in a.items():
        if atom[0] == "kv":
            by_key[atom[1]].append(v)
    for key, vals in by_key.items():
        if key in _SINGLE_VALUE_KEYS and sum(vals) > 1:
            return False

    # feature 그룹: 멤버 전체를 알고 있으므로 정밀하게.
    groups = _features._groups
    for key, g in groups.items():
        members = list(g["members"])
        has_default = g["default"] is not None
        for repr_key in ("feature", key):  # feature=m / groupkey=m 두 표현
            present = [("kv", repr_key, m) for m in members if ("kv", repr_key, m) in a]
            on = sum(1 for at in present if a[at])
            if on > 1:
                return False  # 최대 하나(상호 배타)
            if has_default and len(present) == len(members) and on == 0:
                return False  # 모든 멤버가 등장 + default → 정확히 하나(최소 하나)
        for m in members:  # feature=m ↔ groupkey=m 동치
            fa, ga = ("kv", "feature", m), ("kv", key, m)
            if fa in a and ga in a and a[fa] != a[ga]:
                return False

    for grp in _EXCLUSIVE_FLAGS:
        if sum(1 for atom, v in a.items()
               if v and atom[0] == "flag" and atom[1] in grp) > 1:
            return False
    return True


_MAX_ATOMS = 22


def _find_witness(use_cond, def_cond):
    """`use ∧ ¬def`를 만족하는 허용된 cfg 조합을 찾는다. (kind, assignment)."""
    target = _and(use_cond, Not(def_cond))
    atoms = set()
    _collect_atoms(target, atoms)
    atoms = sorted(atoms)
    if len(atoms) > _MAX_ATOMS:
        return ("toobig", None)
    for bits in itertools.product((False, True), repeat=len(atoms)):
        a = dict(zip(atoms, bits))
        if _constraints_ok(a) and _eval(target, a):
            return ("witness", a)
    return ("safe", None)


def _render_witness(a) -> str:
    parts = []
    for atom, v in sorted(a.items()):
        p = Flag(atom[1]) if atom[0] == "flag" else KeyValue(atom[1], atom[2])
        parts.append(p if v else Not(p))
    return str(All(tuple(parts))) if parts else "임의의 cfg"


# ── 바인딩 추출(스코프/정의) ────────────────────────────────────────────────
def _target_names(t):
    if isinstance(t, ast.Name):
        yield t.id
    elif isinstance(t, (ast.Tuple, ast.List)):
        for e in t.elts:
            yield from _target_names(e)
    elif isinstance(t, ast.Starred):
        yield from _target_names(t.value)


def _arg_names(args) -> set:
    out = set()
    for a in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        out.add(a.arg)
    if args.vararg:
        out.add(args.vararg.arg)
    if args.kwarg:
        out.add(args.kwarg.arg)
    return out


def _scan_bindings(stmts, locs, glbs):
    """중첩 함수/클래스 *본문*에는 들어가지 않고(이름만 바인딩) 로컬 바인딩 수집."""
    for s in stmts:
        t = type(s)
        if t in (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef):
            locs.add(s.name)
        elif t is ast.Assign:
            for tgt in s.targets:
                locs.update(_target_names(tgt))
        elif t is ast.AnnAssign and isinstance(s.target, ast.Name):
            locs.add(s.target.id)  # 애너테이션만 있어도 로컬로 취급
        elif t is ast.AugAssign:
            locs.update(_target_names(s.target))
        elif t in (ast.For, ast.AsyncFor):
            locs.update(_target_names(s.target))
            _scan_bindings(s.body, locs, glbs)
            _scan_bindings(s.orelse, locs, glbs)
        elif t is ast.While:
            _scan_bindings(s.body, locs, glbs)
            _scan_bindings(s.orelse, locs, glbs)
        elif t in (ast.With, ast.AsyncWith):
            for it in s.items:
                if it.optional_vars is not None:
                    locs.update(_target_names(it.optional_vars))
            _scan_bindings(s.body, locs, glbs)
        elif t is ast.If:
            _scan_bindings(s.body, locs, glbs)
            _scan_bindings(s.orelse, locs, glbs)
        elif t in (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ()):
            _scan_bindings(s.body, locs, glbs)
            for h in s.handlers:
                if h.name:
                    locs.add(h.name)
                _scan_bindings(h.body, locs, glbs)
            _scan_bindings(s.orelse, locs, glbs)
            _scan_bindings(s.finalbody, locs, glbs)
        elif t is ast.Match:
            for case in s.cases:
                _scan_bindings(case.body, locs, glbs)
        elif t in (ast.Import, ast.ImportFrom):
            for a in s.names:
                if a.name == "*":
                    continue
                locs.add(a.asname or a.name.split(".")[0])
        elif t is ast.Global:
            glbs.update(s.names)
        elif t is ast.Nonlocal:
            glbs.update(s.names)  # 모듈 심볼이 아니므로 로컬 취급에서 제외하기 위함


def _scope_of(node):
    locs, glbs = set(), set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        locs |= _arg_names(node.args)
    _scan_bindings(node.body, locs, glbs)
    return locs, glbs


def _comp_targets(node) -> set:
    out = set()
    for gen in node.generators:
        out.update(_target_names(gen.target))
    return out


# ── 정의 조건 수집 ──────────────────────────────────────────────────────────
class _DefCollector:
    def __init__(self):
        self.defs = defaultdict(list)
        self.stars = []          # (module, level, cond) — `from m import *`
        self.all_names = None    # 리터럴 `__all__`(list[str]) 또는 None
        self.from_imports = []   # (module, level, [(name, asname, alias)], cond, lineno, col)
        self.plain_imports = []  # (dotted, asname, cond, lineno, col)

    def _record_all(self, s):
        """`__all__ = [...]` / `__all__ += [...]` (문자열 리터럴만) 추적."""
        value = s.value
        if not isinstance(value, (ast.List, ast.Tuple)) or not all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in value.elts
        ):
            return
        names = [e.value for e in value.elts]
        if isinstance(s, ast.AugAssign):
            self.all_names = (self.all_names or []) + names
        else:
            self.all_names = names

    def run(self, module):
        self._suite(module.body, _TRUE)
        return self.defs

    def _decorator_cfg(self, node):
        c = _TRUE
        for d in node.decorator_list:
            p = _cfg_pred_safe(d)
            if p is not None:
                c = _and(c, p)
        return c

    def _suite(self, stmts, cond):
        for s in stmts:
            self._stmt(s, cond)

    def _stmt(self, s, cond):
        t = type(s)
        if t in (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef):
            self.defs[s.name].append(_and(cond, self._decorator_cfg(s)))
        elif t is ast.Assign:
            for tgt in s.targets:
                for n in _target_names(tgt):
                    self.defs[n].append(cond)
                    if n == "__all__":
                        self._record_all(s)
        elif t is ast.AugAssign and isinstance(s.target, ast.Name) and s.target.id == "__all__":
            self._record_all(s)
        elif t is ast.AnnAssign and s.value is not None and isinstance(s.target, ast.Name):
            self.defs[s.target.id].append(cond)
        elif t is ast.Import:
            for a in s.names:
                self.defs[a.asname or a.name.split(".")[0]].append(cond)
                self.plain_imports.append(
                    (a.name, a.asname, cond, s.lineno, s.col_offset)
                )
        elif t is ast.ImportFrom:
            named = []
            for a in s.names:
                if a.name == "*":
                    self.stars.append((s.module, s.level or 0, cond))
                else:
                    self.defs[a.asname or a.name].append(cond)
                    named.append((a.name, a.asname, a))
            if named:
                self.from_imports.append(
                    (s.module, s.level or 0, named, cond, s.lineno, s.col_offset)
                )
        elif t is ast.If:
            tp, fp = _branch_preds(s.test)  # `if not cfg(…)`/`enabled(…)`/and·or 포함
            self._suite(s.body, _and(cond, tp))
            self._suite(s.orelse, _and(cond, fp))
        elif t is ast.With:
            p = _cfg_pred_safe(s.items[0].context_expr) if len(s.items) == 1 else None
            self._suite(s.body, _and(cond, p) if p is not None else cond)
        elif t is ast.AsyncWith:
            self._suite(s.body, cond)
        elif t is ast.Match:
            for case in s.cases:
                g = _branch_preds(case.guard)[0] if case.guard is not None else _TRUE
                self._suite(case.body, _and(cond, g))
        elif t in (ast.For, ast.AsyncFor):
            for n in _target_names(s.target):
                self.defs[n].append(cond)
            self._suite(s.body, cond)
            self._suite(s.orelse, cond)
        elif t is ast.While:
            self._suite(s.body, cond)
            self._suite(s.orelse, cond)
        elif t in (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ()):
            self._suite(s.body, cond)
            for h in s.handlers:
                self._suite(h.body, cond)
            self._suite(s.orelse, cond)
            self._suite(s.finalbody, cond)


def _def_conditions(defs):
    """무조건(unconditional) 정의가 하나라도 있으면 안전 → 제외. 나머지는 OR."""
    out = {}
    for name, conds in defs.items():
        if any(c is _TRUE for c in conds):
            continue
        out[name] = Any(tuple(conds))
    return out


def _full_def_conditions(defs):
    """모든 이름의 정의 조건(무조건이면 _TRUE). cross-module에서 import 대상 판정용."""
    return {
        name: (_TRUE if any(c is _TRUE for c in conds) else Any(tuple(conds)))
        for name, conds in defs.items()
    }


# ── 모듈 → 파일 해석(import 실행 없이 디스크에서) ───────────────────────────
def _package_root(path: str) -> str:
    d = os.path.dirname(os.path.abspath(path))
    while os.path.isfile(os.path.join(d, "__init__.py")):
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return d


def _default_roots(paths) -> list:
    roots = {os.getcwd()}
    for p in paths:
        roots.add(_package_root(p))
    return list(roots)


def load_setup(modules) -> None:
    """feature/그룹 선언이 담긴 모듈들을 import(부작용으로 등록). 멱등(캐시됨)."""
    import importlib

    for m in modules:
        if m:
            importlib.import_module(m)


def _env_setup() -> list:
    raw = os.environ.get("YCFG_LINT_SETUP", "")
    return [x.strip() for x in raw.replace(",", " ").split() if x.strip()]


def _resolve(current_file: str, module, level: int, roots) -> str | None:
    """`from <module> import …`의 대상 .py 파일 경로(없으면 None)."""
    if level and level > 0:  # 상대 import
        base = os.path.dirname(os.path.abspath(current_file))
        for _ in range(level - 1):
            base = os.path.dirname(base)
        candidates_roots = [base]
    else:
        if not module:
            return None
        candidates_roots = roots
    if not module:  # from . import x → x는 서브모듈(심볼 아님) → 스킵
        return None
    rel = module.replace(".", os.sep)
    for root in candidates_roots:
        cand = os.path.join(root, rel + ".py")
        if os.path.isfile(cand):
            return cand
        pkg = os.path.join(root, rel, "__init__.py")
        if os.path.isfile(pkg):
            return pkg
    return None


def _resolve_submodule(current_file, package, level, name, roots) -> str | None:
    """`from <package> import <name>`에서 name이 서브모듈이면 그 파일 경로."""
    if level and level > 0:
        base = os.path.dirname(os.path.abspath(current_file))
        for _ in range(level - 1):
            base = os.path.dirname(base)
        if package:
            base = os.path.join(base, package.replace(".", os.sep))
        bases = [base]
    else:
        if not package:
            return None
        bases = []
        rel = package.replace(".", os.sep)
        for root in roots:
            d = os.path.join(root, rel)
            if os.path.isdir(d):
                bases.append(d)
    for base in bases:
        cand = os.path.join(base, name + ".py")
        if os.path.isfile(cand):
            return cand
        pkg = os.path.join(base, name, "__init__.py")
        if os.path.isfile(pkg):
            return pkg
    return None


def _submodule_file(pkg_file: str, name: str) -> str | None:
    """패키지(`…/__init__.py`)의 서브모듈 `name` 파일 경로."""
    if os.path.basename(pkg_file) != "__init__.py":
        return None
    base = os.path.dirname(pkg_file)
    for cand in (os.path.join(base, name + ".py"), os.path.join(base, name, "__init__.py")):
        if os.path.isfile(cand):
            return cand
    return None


@dataclass
class _ModuleInfo:
    """디스크에서 해석한 모듈 하나의 요약(실행 없이)."""
    path: str
    defs: dict            # 이름 → 정의 조건(무조건이면 _TRUE). star 병합 포함.
    all_names: list | None
    aliases: dict         # 로컬 이름 → (label, 모듈 파일) — `import x` / `from . import x`

    def exported(self):
        """`from <이 모듈> import *`가 들여오는 이름들."""
        if self.all_names is not None:
            return [n for n in self.all_names if n in self.defs]
        return [n for n in self.defs if not n.startswith("_")]


_EMPTY_INFO = _ModuleInfo("", {}, None, {})


# ── 사용 조건 수집 + 검사 ───────────────────────────────────────────────────
@dataclass
class Finding:
    name: str
    lineno: int
    col: int
    use_cond: str
    def_cond: str
    witness: str
    path: str
    kind: str = "use"  # "use" | "import" | "attr"
    source_module: str | None = None
    end_lineno: int | None = None  # 진단 범위 끝(ast 기준: 1-기반 줄, UTF-8 바이트 열)
    end_col: int | None = None
    # 진단 줄의 원문(있으면 문자 단위 열 계산·noqa 판정에 쓴다).
    line_text: str | None = field(default=None, repr=False, compare=False)

    @property
    def char_col(self) -> int:
        """0-기반 **문자(code point)** 열. `col`은 ast 규약대로 UTF-8 바이트 열이다."""
        return _byte_to_char(self.line_text, self.col)

    @property
    def code(self) -> str:
        # flake8 접두사 규칙(^[A-Z]{1,3}[0-9]{0,3}$)에 맞춰 'YCF' 사용.
        return "YCF001" if self.kind == "use" else "YCF002"

    def message(self) -> str:
        if self.kind == "import":
            return (
                f"cfg-stripped 임포트 '{self.name}' (from {self.source_module}) — "
                f"대상의 정의 조건 [{self.def_cond}]이(가) 임포트 조건 "
                f"[{self.use_cond}]에서 보장되지 않음 (반례: {self.witness})"
            )
        if self.kind == "attr":
            return (
                f"cfg-stripped 속성 접근 '{self.name}' ({self.source_module}) — "
                f"대상의 정의 조건 [{self.def_cond}]이(가) 사용 조건 "
                f"[{self.use_cond}]에서 보장되지 않음 (반례: {self.witness})"
            )
        return (
            f"cfg-stripped 참조 '{self.name}' — 정의 조건 [{self.def_cond}]이(가) "
            f"사용 조건 [{self.use_cond}]에서 보장되지 않음 (반례: {self.witness})"
        )

    def format(self) -> str:
        # ruff/flake8과 같은 1-기반 문자 열(에디터 errorformat 호환).
        return f"{self.path}:{self.lineno}:{self.char_col + 1}: {self.code} {self.message()}"


def _byte_to_char(line: str | None, col: int) -> int:
    if line is None:
        return col
    return len(line.encode("utf-8")[:col].decode("utf-8", "ignore"))


# flake8과 같은 문법: `# noqa`(전부) / `# noqa: YCF001,YCF002`(해당 코드·접두사만).
_NOQA = re.compile(
    r"#\s*noqa(?::[\s]?(?P<codes>[A-Z][A-Z0-9]*(?:[,\s]+[A-Z][A-Z0-9]*)*))?",
    re.IGNORECASE,
)


def _suppressed(finding) -> bool:
    m = _NOQA.search(finding.line_text or "")
    if m is None:
        return False
    codes = m.group("codes")
    if not codes:
        return True
    return any(finding.code.startswith(c.upper()) for c in re.split(r"[,\s]+", codes) if c)


_NL = re.compile(r"\r\n|\r|\n")


def _split_lines(source: str) -> list:
    """ast/LSP와 같은 줄 분할(\r\n, \r, \n만). str.splitlines()는 \f·\x85·
    \u2028 등에서도 나눠 줄 번호가 어긋난다."""
    lines = _NL.split(source)
    if lines and lines[-1] == "" and source:
        lines.pop()
    return lines


def _finalize(findings, source: str, *, noqa: bool = True):
    """원문 줄을 붙이고(`char_col`용) `# noqa`로 억제된 진단을 걸러낸다.

    flake8 플러그인 경로는 flake8이 noqa를 직접 처리하므로 이 함수를 거치지 않는다.
    """
    lines = _split_lines(source)
    out = []
    for f in findings:
        if 0 < f.lineno <= len(lines):
            f.line_text = lines[f.lineno - 1]
        if noqa and _suppressed(f):
            continue
        out.append(f)
    return out


class _UseCollector:
    def __init__(self, def_conds, path, module_aliases=None, module_info=None):
        self.def_conds = def_conds
        self.candidates = set(def_conds)
        self.module_aliases = module_aliases or {}  # local -> (label, 모듈 파일)
        self.module_info = module_info or (lambda _p: _EMPTY_INFO)
        self.path = path
        self.findings = []
        self.scopes = []  # (kind, locals, globals)

    def run(self, module):
        self._suite(module.body, _TRUE)
        return self.findings

    def _suite(self, stmts, cond):
        """문장 리스트를 순서대로 방문하며 제어흐름으로 사용 조건을 좁힌다.

        앞 문장이 어떤 cfg에서 return/raise/continue/break로 끝나면, 뒤 형제
        문장은 그 cfg에서 실행되지 않는다(`if not cfg("unix"): return` 가드).
        """
        for s in stmts:
            if cond is _FALSE:
                return  # 어떤 cfg에서도 도달 불가 → 검사할 필요 없음
            self._visit(s, cond)
            cond = _and(cond, _fallthrough(s))

    def _decorator_cfg(self, node):
        c = _TRUE
        for d in node.decorator_list:
            p = _cfg_pred_safe(d)
            if p is not None:
                c = _and(c, p)
        return c

    def _defaults(self, args, cond):
        for d in args.defaults:
            self._visit(d, cond)
        for d in args.kw_defaults:
            if d is not None:
                self._visit(d, cond)
        # 애너테이션(PEP 649 지연)은 검사하지 않음.

    def _visit(self, node, cond):
        t = type(node)

        if t in (ast.FunctionDef, ast.AsyncFunctionDef):
            body_cond = _and(cond, self._decorator_cfg(node))
            for d in node.decorator_list:
                self._visit(d, body_cond)
            self._defaults(node.args, body_cond)
            self.scopes.append(("func", *_scope_of(node)))
            self._suite(node.body, body_cond)
            self.scopes.pop()
            return

        if t is ast.Lambda:
            self._defaults(node.args, cond)
            self.scopes.append(("func", _arg_names(node.args), set()))
            self._visit(node.body, cond)
            self.scopes.pop()
            return

        if t is ast.ClassDef:
            body_cond = _and(cond, self._decorator_cfg(node))
            for d in node.decorator_list:
                self._visit(d, body_cond)
            for b in node.bases:
                self._visit(b, body_cond)
            for k in node.keywords:
                self._visit(k.value, body_cond)
            self.scopes.append(("class", *_scope_of(node)))
            self._suite(node.body, body_cond)
            self.scopes.pop()
            return

        if t in (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp):
            self.scopes.append(("comp", _comp_targets(node), set()))
            for gen in node.generators:
                self._visit(gen.iter, cond)
                for c in gen.ifs:
                    self._visit(c, cond)
            if t is ast.DictComp:
                self._visit(node.key, cond)
                self._visit(node.value, cond)
            else:
                self._visit(node.elt, cond)
            self.scopes.pop()
            return

        if t is ast.AnnAssign:  # 애너테이션 건너뛰고 값만
            if node.value is not None:
                self._visit(node.value, cond)
            return

        if t is ast.If:
            self._visit(node.test, cond)
            tp, fp = _branch_preds(node.test)
            self._suite(node.body, _and(cond, tp))
            self._suite(node.orelse, _and(cond, fp))
            return

        if t in (ast.With, ast.AsyncWith):
            for it in node.items:
                self._visit(it.context_expr, cond)
                if it.optional_vars is not None:
                    self._visit(it.optional_vars, cond)
            p = (_cfg_pred_safe(node.items[0].context_expr)
                 if t is ast.With and len(node.items) == 1 else None)
            self._suite(node.body, _and(cond, p) if p is not None else cond)
            return

        if t is ast.Match:
            self._visit(node.subject, cond)
            for case in node.cases:
                g = _TRUE
                if case.guard is not None:
                    if _cfg_pred_safe(case.guard) is None:
                        self._visit(case.guard, cond)
                    g = _branch_preds(case.guard)[0]
                self._suite(case.body, _and(cond, g))
            return

        if t in (ast.For, ast.AsyncFor, ast.While):
            if t is ast.While:
                self._visit(node.test, cond)
            else:
                self._visit(node.target, cond)
                self._visit(node.iter, cond)
            self._suite(node.body, cond)
            self._suite(node.orelse, cond)
            return

        if t in _TRY_TYPES:
            self._suite(node.body, cond)
            for h in node.handlers:
                if h.type is not None:
                    self._visit(h.type, cond)
                self._suite(h.body, cond)
            # else는 본문이 정상 종료했을 때만 실행된다.
            self._suite(node.orelse, _and(cond, _fallthrough_suite(node.body)))
            self._suite(node.finalbody, cond)
            return

        if t is ast.IfExp:  # `a if cfg("p") else b` — 안 택한 쪽은 평가되지 않음
            self._visit(node.test, cond)
            tp, fp = _branch_preds(node.test)
            self._visit(node.body, _and(cond, tp))
            self._visit(node.orelse, _and(cond, fp))
            return

        if t is ast.BoolOp:  # 단락 평가: `enabled("p") and f()`
            for v in node.values:
                self._visit(v, cond)
                tp, fp = _branch_preds(v)
                cond = _and(cond, tp if isinstance(node.op, ast.And) else fp)
            return

        if t is ast.Attribute:
            # 체인 `a.b.c.d`를 펼친다(chain[0] = a.b, …, chain[-1] = node).
            chain, base = [], node
            while isinstance(base, ast.Attribute):
                chain.append(base)
                base = base.value
            chain.reverse()
            if (
                isinstance(base, ast.Name)
                and isinstance(base.ctx, ast.Load)
                and base.id in self.module_aliases
                and not self._shadowed(base.id)
            ):
                self._check_chain(base, chain, cond)
                self._visit(base, cond)  # Name(a) 자체도 처리
            else:
                self._visit(node.value, cond)
            return

        if t is ast.Name:
            if isinstance(node.ctx, ast.Load):
                self._check(node, cond)
            return

        for child in ast.iter_child_nodes(node):
            self._visit(child, cond)

    def _shadowed(self, name) -> bool:
        for depth, (kind, locs, glbs) in enumerate(reversed(self.scopes)):
            if kind == "class" and depth != 0:
                continue  # 클래스 스코프는 중첩 함수에서 보이지 않음
            if name in glbs:
                return False  # global 선언 → 모듈 심볼 참조로 확정
            if name in locs:
                return True  # 로컬이 가림 → 모듈 심볼 아님
        return False

    def _check_chain(self, base, chain, cond):
        """모듈 별칭에서 시작하는 속성 체인을 모듈 경계를 따라 단계별로 검사.

        `app.sub.backend.posix_api` → app(패키지) → sub(서브모듈) → backend
        (서브모듈) → posix_api(정의 조건 검사). 다음 단계는 대상 모듈 안의 모듈
        별칭(`from . import x`)이나 패키지의 서브모듈 파일로 해석한다.
        """
        label, path = self.module_aliases[base.id]
        dotted = base.id
        for attr_node in chain:
            info = self.module_info(path)
            attr = attr_node.attr
            dotted += "." + attr
            dcond = info.defs.get(attr)
            if isinstance(attr_node.ctx, ast.Load) and dcond is not None and dcond is not _TRUE:
                self._emit(cond, dcond, dotted, attr_node, kind="attr", source=label)
            if attr in info.aliases:
                label, path = info.aliases[attr]
                continue
            nxt = _submodule_file(path, attr)
            if nxt is None:
                return
            label, path = f"{label}.{attr}", nxt

    def _emit(self, use_cond, def_cond, name, node, *, kind, source=None):
        if def_cond is None:
            return
        verdict, wit = _find_witness(use_cond, def_cond)
        if verdict == "witness":
            self.findings.append(Finding(
                name, node.lineno, node.col_offset, str(use_cond),
                str(def_cond), _render_witness(wit), self.path,
                kind=kind, source_module=source,
                end_lineno=node.end_lineno, end_col=node.end_col_offset,
            ))

    def _check(self, node, cond):
        name = node.id
        if name not in self.candidates or self._shadowed(name):
            return
        self._emit(cond, self.def_conds[name], name, node, kind="use")


# ── cross-module 오케스트레이션 ─────────────────────────────────────────────
class _Analyzer:
    """파일 간 import를 추적하며 린트. 모듈별 요약(_ModuleInfo)을 캐시한다."""

    def __init__(self, roots):
        self.roots = roots
        self._cache = {}        # abspath -> _ModuleInfo
        self._inprogress = set()

    def _module_info(self, path):
        ap = os.path.abspath(path)
        if ap in self._cache:
            return self._cache[ap]
        if ap in self._inprogress:  # 순환 import 가드
            return _EMPTY_INFO
        self._inprogress.add(ap)
        try:
            with open(ap, encoding="utf-8") as f:
                tree = ast.parse(f.read(), ap)
        except (OSError, SyntaxError, ValueError):
            info = _ModuleInfo(ap, {}, None, {})
        else:
            dc = _DefCollector()
            raw = dc.run(tree)
            self._merge_stars(dc, ap, raw)
            info = _ModuleInfo(ap, _full_def_conditions(raw), dc.all_names,
                               self._module_aliases(dc, ap))
        self._inprogress.discard(ap)
        self._cache[ap] = info
        return info

    def _full_defs(self, path):  # 하위 호환
        return self._module_info(path).defs

    def lint_tree(self, tree, path):
        dc = _DefCollector()
        raw = dc.run(tree)
        self._merge_stars(dc, path, raw)
        aliases = self._module_aliases(dc, path)
        findings = _UseCollector(_def_conditions(raw), path, aliases,
                                 self._module_info).run(tree)
        findings.extend(self._import_findings(dc, path))
        findings.sort(key=lambda f: (f.lineno, f.col))
        return findings

    def _merge_stars(self, dc, path, raw):
        """`from m import *`가 들여오는 이름을 (import 조건 ∧ m의 정의 조건)으로 병합.

        해석 불가(서드파티 등)한 star는 무시한다 — 그 경우 star에서 올 수 있는
        이름의 정밀도는 여전히 떨어진다.
        """
        for module, level, cond in dc.stars:
            target = _resolve(path, module, level, self.roots)
            if target is None:
                continue
            info = self._module_info(target)
            for name in info.exported():
                raw[name].append(_and(cond, info.defs[name]))

    def _module_aliases(self, dc, path):
        """`import B` / `from . import B` 로 들어온 모듈 별칭 → (label, 모듈 파일)."""
        aliases = {}
        for dotted, asname, _cond, _ln, _col in dc.plain_imports:
            if asname:
                local, modref = asname, dotted
            else:
                local = modref = dotted.split(".")[0]
            f = _resolve(path, modref, 0, self.roots)
            if f:
                aliases[local] = (modref, f)
        for module, level, names, _cond, _ln, _col in dc.from_imports:
            for name, asname, _alias in names:
                subf = _resolve_submodule(path, module, level, name, self.roots)
                if subf:
                    label = ("." * level) + (module + "." if module else "") + name
                    aliases[asname or name] = (label, subf)
        return aliases

    def _import_findings(self, dc, path):
        out = []
        for module, level, names, cond, lineno, col in dc.from_imports:
            target = _resolve(path, module, level, self.roots)
            if target is None:
                continue
            tgt = self._module_info(target).defs
            label = ("." * level) + (module or "")
            for name, asname, alias in names:
                dcond = tgt.get(name)
                if dcond is None:  # 대상에 없음(서브모듈/불명) → 스킵
                    continue
                kind, wit = _find_witness(cond, dcond)
                if kind == "witness":
                    out.append(Finding(
                        asname or name, alias.lineno, alias.col_offset, str(cond),
                        str(dcond), _render_witness(wit), path, kind="import",
                        source_module=label, end_lineno=alias.end_lineno,
                        end_col=alias.end_col_offset,
                    ))
        return out


# ── 공개 API ────────────────────────────────────────────────────────────────
def lint_source(source: str, path: str = "<source>", *, roots=None, noqa=True):
    """소스 문자열을 린트. roots를 주면 cross-module import도 검사한다."""
    tree = ast.parse(source, path)
    return _finalize(_Analyzer(roots or []).lint_tree(tree, path), source, noqa=noqa)


def _read_source(path: str) -> str:
    # 코딩 쿠키 무시 — `# coding: ycfg`여도 스트리핑 전 원본(utf-8)을 분석한다.
    with open(path, encoding="utf-8") as f:
        return f.read()


def lint_file(path: str, *, roots=None, noqa=True):
    """파일을 린트(cross-module 포함). roots 미지정 시 패키지 루트를 추정."""
    analyzer = _Analyzer(roots or _default_roots([path]))
    source = _read_source(path)
    return _finalize(analyzer.lint_tree(ast.parse(source, path), path), source, noqa=noqa)


_SKIP_DIRS = {"__pycache__", "node_modules", "build", "dist", "venv", "site-packages"}


def iter_python_files(paths):
    """인자 경로들을 .py 파일로 펼친다(디렉터리는 재귀, 숨김/빌드 디렉터리 제외)."""
    for p in paths:
        if os.path.isdir(p):
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if not d.startswith(".") and d not in _SKIP_DIRS
                    and not d.endswith(".egg-info")
                )
                for fn in sorted(filenames):
                    if fn.endswith(".py"):
                        yield os.path.join(dirpath, fn)
        else:
            yield p


def check_paths(paths, *, roots=None, stream=sys.stdout) -> int:
    """경로(파일·디렉터리)를 검사해 진단을 출력하고 그 수를 돌려준다.

    읽기/구문 오류는 traceback 대신 `YCF999` 진단 한 줄로 보고한다(파일 단위로
    계속 진행).
    """
    files = list(iter_python_files(paths))
    analyzer = _Analyzer(roots or _default_roots(files))
    total = 0
    for p in files:
        try:
            source = _read_source(p)
            tree = ast.parse(source, p)
        except SyntaxError as exc:
            print(f"{p}:{exc.lineno or 1}:{exc.offset or 1}: YCF999 syntax error: {exc.msg}",
                  file=stream)
            total += 1
            continue
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            print(f"{p}:1:1: YCF999 cannot read: {exc}", file=stream)
            total += 1
            continue
        for finding in _finalize(analyzer.lint_tree(tree, p), source):
            print(finding.format(), file=stream)
            total += 1
    return total


def _main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m ycfg.lint",
                                 description="cfg로 잘려나갈 수 있는 참조를 검출")
    ap.add_argument("paths", nargs="+", help="검사할 .py 파일 또는 디렉터리")
    ap.add_argument(
        "-s", "--setup", action="append", default=[], metavar="MODULE",
        help="검사 전에 import할 모듈(여기서 register_feature_group 등으로 "
             "feature 선언을 등록하면 그룹 배타가 정밀 반영됨). 반복 가능. "
             "환경변수 YCFG_LINT_SETUP로도 지정 가능.",
    )
    ns = ap.parse_args(argv)
    load_setup(ns.setup + _env_setup())  # 부작용으로 feature/그룹 선언 등록
    n = check_paths(ns.paths)
    print(f"\n{n}건 발견" if n else "\n문제 없음")
    return 1 if n else 0


main = _main  # console_scripts 진입점(ycfg-lint)


if __name__ == "__main__":
    sys.exit(_main())
