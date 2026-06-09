"""Tier A/B — 런타임 cfg.

`cfg("…")`는 세 얼굴을 가진 하나의 객체를 돌려준다:
  * 컨텍스트 매니저  → `with cfg("unix"): …`
  * 데코레이터       → `@cfg("unix")` (Tier B: 거짓이면 심볼을 poison으로 교체)
  * 불리언           → `if cfg("unix"): …`  /  `bool(cfg(...))`  (Rust `cfg!`)

훅(Tier C)이 없으면 `with`는 **항상 본문을 실행**(= "항상 포함"으로 degrade)하고
데코레이터는 런타임에 평가한다. 훅이 있으면 동일한 소스가 **컴파일 이전 AST
스트리핑**으로 승격된다 — 같은 코드, 더 높은 충실도.
"""

from ._predicate import Pred, _coerce, parse


class CfgError(Exception):
    pass


class StrippedError(CfgError):
    """cfg에 의해 제거된 심볼을 사용하려 할 때."""


class CfgConflict(CfgError):
    """상호 배타적 feature 그룹에서 둘 이상이 활성 등, 모순된 cfg 설정.

    Rust에서 충돌하는 feature 조합에 `compile_error!`를 거는 것에 대응한다.
    """


class _Stripped:
    """거짓 cfg 데코레이터가 남기는 poison. 어떤 사용이든 즉시 예외."""

    __slots__ = ("_name", "_pred")

    def __init__(self, name, pred):
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_pred", pred)

    def _raise(self, *a, **k):
        raise StrippedError(f"{self._name!r}은(는) cfg({self._pred})에 의해 제거됨")

    __call__ = _raise
    __getattr__ = _raise
    __setattr__ = _raise


def _as_pred(pred) -> Pred:
    if isinstance(pred, Pred):
        return pred
    if isinstance(pred, str):
        return parse(pred)
    return _coerce(pred)


class _Cfg:
    __slots__ = ("pred", "_src")

    def __init__(self, pred):
        self._src = pred
        self.pred = _as_pred(pred)

    # 컨텍스트 매니저: 훅이 없으면 no-op(본문 항상 실행) ---------------
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False

    # 데코레이터(Tier B) -----------------------------------------------
    def __call__(self, obj):
        from . import _state

        if _state.active().eval(self.pred):
            return obj
        return _Stripped(getattr(obj, "__name__", repr(obj)), self._src)

    # 불리언(Tier A, Rust cfg!) ----------------------------------------
    def __bool__(self) -> bool:
        from . import _state

        return _state.active().eval(self.pred)

    def __repr__(self) -> str:
        return f"cfg({self.pred})"


def cfg(pred) -> _Cfg:
    return _Cfg(pred)


def enabled(pred) -> bool:
    """Rust `cfg!(…)`. 양쪽 분기 모두 컴파일됨 — 순수 런타임 불리언."""
    from . import _state

    return _state.active().eval(_as_pred(pred))


def cfg_attr(pred, *attrs):
    """Rust `#[cfg_attr(pred, attr…)]`.

    pred가 참이면 attrs(데코레이터들)를 대상에 적용, 거짓이면 무변경.
    훅(Tier C)이 있으면 `@cfg_attr("pred", deco)`는 컴파일 이전에 `@deco`로
    치환되거나 통째로 사라진다(런타임 비용 0). 훅이 없으면 이 런타임 경로로
    degrade한다.
    """
    p = _as_pred(pred)

    def deco(obj):
        from . import _state

        if _state.active().eval(p):
            for attr in reversed(attrs):  # 쌓인 데코레이터처럼 아래→위로 적용
                obj = attr(obj)
        return obj

    return deco


def prune(namespace: dict) -> None:
    """네임스페이스에서 poison 심볼을 실제로 제거(이름 자체를 없앤다).

    데코레이터는 `def`가 이미 객체를 만든 뒤 실행되므로 이름을 원천적으로
    못 없앤다. 그게 진짜 제거를 원하면 Tier C(import 훅)가 필요한 이유다.
    이 헬퍼는 모듈 끝에서 `ycfg.prune(globals())`로 차선책을 제공한다.
    """
    for key in [k for k, v in namespace.items() if isinstance(v, _Stripped)]:
        del namespace[key]
