"""Cargo feature ↔ Python extra.

설계 원칙(요구사항):
  * **build tool-agnostic** — setuptools/hatch/poetry 등 특정 백엔드 API를 쓰지
    않는다. extra는 PEP 621 `[project.optional-dependencies]`라는 표준 개념이고,
    설치 여부는 PEP 566 core metadata를 stdlib `importlib.metadata`로만 읽는다.
  * **외부 의존성 0** — `packaging`조차 쓰지 않고 정규식으로 marker를 best-effort
    파싱한다(완전한 PEP 508 파서가 필요하면 그때 교체).

핵심 난점: Python에는 "어떤 extra로 설치했는가"의 1급 기록이 없다.
`importlib.metadata`는 *선언된* extra(`Provides-Extra`)만 알 뿐 *선택된* extra는
모른다. 그래서 feature 활성 여부를 다음 OR로 정의한다(= Cargo `--features`와
"설치되어 있으면 켜진 것으로 본다"의 절충):

  active = (defaults     없으면 ∅, YCFG_NO_DEFAULT_FEATURES면 ∅)
         ∪ explicit      (YCFG_FEATURES, 코드의 enable())
         ∪ auto          (probe 모듈 import 가능 OR requires dist 설치됨)
         − off           (YCFG_DISABLE_FEATURES, 코드의 disable())
"""

import importlib.metadata as _md
import importlib.util as _util
import os
import re
import warnings

from ._runtime import CfgConflict

_registry: dict[str, dict] = {}   # name -> {"probe": tuple, "requires": tuple}
_defaults: set[str] = set()
_forced_on: set[str] = set()
_forced_off: set[str] = set()
_groups: dict[str, dict] = {}     # key -> {"members": tuple, "default": str | None}


def register_feature(name: str, *, probe=(), requires=()) -> None:
    """feature를 선언한다(= `--check-cfg`의 정신: 유효한 cfg를 미리 등록).

    probe:    이 모듈들이 import 가능하면 feature가 설치된 것으로 본다.
    requires: 이 배포(dist)들이 설치돼 있으면 설치된 것으로 본다(이름→import명
              매핑 문제를 피하므로 더 견고).
    """
    e = _registry.setdefault(name, {"probe": (), "requires": ()})
    e["probe"] = tuple(dict.fromkeys((*e["probe"], *probe)))
    e["requires"] = tuple(dict.fromkeys((*e["requires"], *requires)))


def register_feature_group(
    key: str, members, *, default=None, probes=None, requires=None
) -> None:
    """상호 배타적 feature 그룹을 선언한다(정확히 하나만 활성).

    Cargo feature는 additive(단조)라 상호 배타에 안 맞는다. 이런 변형(예: PyTorch
    `cpu`/`cu126`/`cu128`/`cu130`)은 Rust의 `target_os`처럼 **하나의 키에 enum 값**
    으로 보는 게 맞다. 선택된 멤버는 두 가지로 노출된다:
        cfg(<key> = "cu126")     # enum 스타일
        cfg(feature = "cu126")   # feature 스타일
    충돌(둘 이상 명시) 시 CfgConflict(=Rust compile_error!).

    probes/requires: {멤버: (...)} — 멤버별 자동 감지 수단(없으면 명시/기본값만).
    """
    members = tuple(members)
    if default is not None and default not in members:
        raise ValueError(f"그룹 {key!r}의 default {default!r}가 멤버에 없음")
    _groups[key] = {"members": members, "default": default}
    probes = probes or {}
    requires = requires or {}
    for m in members:
        register_feature(m, probe=probes.get(m, ()), requires=requires.get(m, ()))


def default_features(*names: str) -> None:
    _defaults.update(names)


def enable(*names: str) -> None:
    _forced_on.update(names)


def disable(*names: str) -> None:
    _forced_off.update(names)


def declared() -> set[str]:
    return set(_registry)


_EXTRA_RE = re.compile(r'extra\s*==\s*["\']([^"\']+)["\']')
_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def load_features_from_distribution(dist: str) -> None:
    """설치된 배포의 표준 metadata에서 extra와 그 의존성을 읽어 자동 등록.

    어떤 빌드 백엔드로 만들었든 `Provides-Extra` / `Requires-Dist`는 표준이므로
    build tool-agnostic 하다.
    """
    meta = _md.metadata(dist)
    extras = meta.get_all("Provides-Extra") or []
    reqs = meta.get_all("Requires-Dist") or []
    buckets: dict[str, list[str]] = {e: [] for e in extras}
    for r in reqs:
        m = _EXTRA_RE.search(r)
        if not m:
            continue
        extra = m.group(1)
        nm = _NAME_RE.match(r)
        if nm and extra in buckets:
            buckets[extra].append(nm.group(1))
    for extra, deps in buckets.items():
        register_feature(extra, requires=deps)


def _dist_installed(name: str) -> bool:
    try:
        _md.distribution(name)
        return True
    except _md.PackageNotFoundError:
        return False


def _auto_on(spec: dict) -> bool:
    probe, requires = spec["probe"], spec["requires"]
    if probe and all(_util.find_spec(m) is not None for m in probe):
        return True
    if requires and all(_dist_installed(d) for d in requires):
        return True
    return False


def _env_set(var: str) -> set[str]:
    raw = os.environ.get(var, "")
    return {x.strip() for x in raw.replace(",", " ").split() if x.strip()}


def _truthy(var: str) -> bool:
    return os.environ.get(var, "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_group(key: str, group: dict, explicit: set, off: set):
    """그룹에서 정확히 하나의 멤버를 고른다(없으면 None). 충돌 시 CfgConflict."""
    members = set(group["members"]) - off

    chosen = explicit & members
    if len(chosen) > 1:
        raise CfgConflict(
            f"상호 배타적 feature 그룹 {key!r}에 둘 이상 활성: "
            f"{sorted(chosen)} — 하나만 선택하세요"
        )
    if len(chosen) == 1:
        return next(iter(chosen))

    auto = {m for m in members if _auto_on(_registry[m])}
    if len(auto) > 1:
        raise CfgConflict(
            f"feature 그룹 {key!r} 자동 감지가 모호함: {sorted(auto)} "
            f"— YCFG_FEATURES로 하나를 명시하세요"
        )
    if len(auto) == 1:
        return next(iter(auto))

    default = group["default"]
    return default if (default is not None and default not in off) else None


def resolve_active():
    """(활성 feature 집합, 그룹키→선택값 dict)를 돌려준다."""
    explicit = set(_forced_on) | _env_set("YCFG_FEATURES")
    off = set(_forced_off) | _env_set("YCFG_DISABLE_FEATURES")
    base = set() if _truthy("YCFG_NO_DEFAULT_FEATURES") else set(_defaults)

    group_members = {m for g in _groups.values() for m in g["members"]}

    selections: dict[str, str] = {}
    for key, group in _groups.items():
        sel = _resolve_group(key, group, explicit, off)
        if sel is not None:
            selections[key] = sel

    # 일반(additive) feature는 그룹 멤버를 제외하고 처리.
    auto = {n for n, spec in _registry.items()
            if n not in group_members and _auto_on(spec)}
    features = ((base | explicit | auto) - off) - group_members
    features |= set(selections.values())  # 그룹 선택을 feature로도 노출

    known = set(_registry) | group_members
    for f in explicit:
        if f not in known:
            warnings.warn(
                f"ycfg: 선언되지 않은 feature {f!r}이 활성화됨 "
                f"(register_feature/register_feature_group/"
                f"load_features_from_distribution로 선언 권장)",
                stacklevel=2,
            )
    return features, selections
