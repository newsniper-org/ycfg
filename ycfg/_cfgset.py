"""활성 cfg 집합 — Rust 컴파일러가 `--cfg`로 넘기는 것의 런타임 대응.

Rust에서 `target_os`, `target_arch`, `unix` 등은 컴파일러가 타깃을 보고
정해준다. Python엔 그런 단계가 없으므로 런타임에 플랫폼을 introspection 해서
**Rust와 동일한 cfg 이름/값**으로 채운다. 외부 의존성 없음(stdlib만).
"""

import os
import sys


def _norm_os(p: str) -> str:
    table = {
        "linux": "linux", "darwin": "macos", "win32": "windows",
        "cygwin": "windows", "msys": "windows", "aix": "aix", "sunos": "solaris",
    }
    if p in table:
        return table[p]
    base = p.rstrip("0123456789.")  # freebsd14 -> freebsd
    return table.get(base, base)


def _norm_arch(m: str) -> str:
    m = m.lower()
    table = {
        "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64",
        "aarch64": "aarch64", "arm64": "aarch64",
        "i386": "x86", "i686": "x86", "x86": "x86",
        "ppc64le": "powerpc64", "ppc64": "powerpc64",
        "riscv64": "riscv64", "s390x": "s390x",
    }
    return table.get(m, m)


class CfgSet:
    """플래그 집합 + (키 → 값들) 매핑. `Pred.eval`이 질의하는 대상."""

    __slots__ = ("_flags", "_pairs")

    def __init__(self, flags=(), pairs=None):
        self._flags = set(flags)
        self._pairs: dict[str, set[str]] = {}
        for k, vs in (pairs or {}).items():
            self._pairs[k] = set(vs)

    # Pred가 호출하는 질의 인터페이스 -------------------------------------
    def has_flag(self, name: str) -> bool:
        return name in self._flags

    def has_pair(self, key: str, value: str) -> bool:
        return value in self._pairs.get(key, ())

    def eval(self, pred) -> bool:
        return pred.eval(self)

    # 구성 ----------------------------------------------------------------
    def add_flag(self, name: str) -> None:
        self._flags.add(name)

    def add_pair(self, key: str, value: str) -> None:
        self._pairs.setdefault(key, set()).add(value)

    def to_dict(self) -> dict:
        return {
            "flags": sorted(self._flags),
            "pairs": {k: sorted(v) for k, v in sorted(self._pairs.items())},
        }


def platform_cfgs() -> CfgSet:
    """현재 인터프리터/플랫폼으로부터 기본 cfg 집합을 만든다(feature 제외)."""
    cs = CfgSet()

    target_os = _norm_os(sys.platform)
    cs.add_pair("target_os", target_os)

    if os.name == "posix":
        cs.add_flag("unix")
        cs.add_pair("target_family", "unix")
    elif os.name == "nt":
        cs.add_flag("windows")
        cs.add_pair("target_family", "windows")

    import platform as _platform
    cs.add_pair("target_arch", _norm_arch(_platform.machine()))
    cs.add_pair("target_pointer_width", "64" if sys.maxsize > 2**32 else "32")
    cs.add_pair("target_endian", sys.byteorder)  # 'little' | 'big'

    if __debug__:  # python -O 이면 거짓 → Rust debug_assertions와 대응
        cs.add_flag("debug_assertions")

    if "pytest" in sys.modules or os.environ.get("YCFG_TEST", "").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        cs.add_flag("test")

    return cs
