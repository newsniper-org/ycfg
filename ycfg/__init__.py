"""ycfg — Rust `#[cfg(...)]`를 Python(>= 3.14)에서 흉내내기.

세 가지 충실도 티어:
  * Tier A  `enabled(pred)` / `bool(cfg(pred))`   — Rust `cfg!`   (양쪽 분기 컴파일됨)
  * Tier B  `@cfg(pred)`                           — `#[cfg]` 근사 (런타임에 심볼 제거)
  * Tier C  `install(pkg)` + AST 스트리핑          — `#[cfg]` 충실 (컴파일 이전 삭제)

stdlib만 사용. build tool-agnostic(feature↔extra는 PEP 621 + 표준 metadata).
"""

from ._features import (
    declared,
    default_features,
    disable,
    enable,
    load_features_from_distribution,
    register_feature,
)
from . import _codec as codec
from ._predicate import all_, any_, feature, flag, kv, not_, parse
from ._runtime import CfgConflict, CfgError, StrippedError, cfg, cfg_attr, enabled, prune
from ._state import active as _active
from ._state import rebuild
from ._features import register_feature_group
from ._hook import install, uninstall

__all__ = [
    # 술어 DSL
    "all_", "any_", "not_", "flag", "kv", "feature", "parse",
    # 런타임 (Tier A/B)
    "cfg", "cfg_attr", "enabled", "prune",
    "CfgError", "StrippedError", "CfgConflict",
    # import 훅 (Tier C)
    "install", "uninstall",
    # 소스 코덱 (Tier C, 대안 메커니즘)
    "codec",
    # cfg-aware 린터 (잘린 심볼 참조 정적 검출) + LSP 서버
    "lint", "lsp",
    # feature(=extra) 선언/해석
    "register_feature", "register_feature_group", "default_features",
    "enable", "disable", "declared", "load_features_from_distribution",
    # 상태/introspection
    "rebuild", "active_cfgs",
]


def active_cfgs() -> dict:
    """현재 활성 cfg 집합을 디버깅용 dict로 반환."""
    return _active().to_dict()


def __getattr__(name):
    # `ycfg.lint`/`ycfg.lsp`는 지연 import — `python -m ycfg.lint` 등의
    # RuntimeWarning 방지.
    if name in ("lint", "lsp"):
        import importlib

        mod = importlib.import_module(f"ycfg.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
