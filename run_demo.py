"""ycfg 3개 티어 + feature(extra) 해석 검증."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "demo"))

import ycfg
from ycfg import cfg, enabled

# ── feature 선언 (= Cargo [features] / --check-cfg) ────────────────────────
# 'fast' extra는 orjson을 끌어온다고 가정. 설치돼 있으면 자동으로 켜진다.
ycfg.register_feature("fast", probe=("orjson",))
ycfg.default_features()  # 기본 feature 없음

print("=== 활성 cfg 집합 ===")
for k, v in ycfg.active_cfgs().items():
    print(f"  {k}: {v}")

# ── Tier A: 런타임 불리언 (Rust cfg!) ──────────────────────────────────────
print("\n=== Tier A (cfg!) ===")
print("  enabled('unix')                 :", enabled("unix"))
print("  enabled('target_pointer_width=64'):",
      enabled(("target_pointer_width", "64")))
print("  bool(cfg('all(unix, not(test))')):", bool(cfg("all(unix, not(test))")))

# ── Tier C: AST 스트리핑 (이 import가 핵심 증명) ───────────────────────────
print("\n=== Tier C (AST 스트리핑) ===")
# 1) 스트리핑 없이 소스를 그대로 compile하면 SyntaxError (sys.modules 오염 없음).
_src_path = os.path.join(os.path.dirname(__file__), "demo", "app", "platform_mod.py")
with open(_src_path) as f:
    _raw = f.read()
try:
    compile(_raw, _src_path, "exec")
    print("  ERROR: 스트리핑 없이 compile 성공? (있을 수 없음)")
except SyntaxError as e:
    print(f"  스트리핑 없이 compile → SyntaxError: {e.msg}  (예상된 결과)")

# 2) 훅 설치 후 import → AST에서 거짓 cfg가 삭제되어 컴파일·로드 성공.
ycfg.install("app")
import app.platform_mod as m  # noqa: E402

print("  import 성공 (with cfg('not(unix)'): return 5 가 컴파일 이전에 삭제됨)")
print("  only_unix()                     :", m.only_unix())
print("  hasattr(m, 'only_non_unix')     :", hasattr(m, "only_non_unix"),
      "(unix에서 정의 자체가 사라짐)")
print("  UNIX_CONST                      :", getattr(m, "UNIX_CONST", "<없음>"))
print("  hasattr(m, 'fast_only')         :", hasattr(m, "fast_only"),
      "(fast feature 미설치 시 사라짐)")
# if cfg(...) 스트리핑: 택하지 않은 가지는 컴파일조차 안 됨
print("  BACKEND (if cfg 스트리핑)        :", m.BACKEND)
# cfg_attr: unix에서 @functools.cache가 적용됐는지(cache_info 존재)
m.memoized(21)
m.memoized(21)
print("  memoized에 cache 적용?           :", hasattr(m.memoized, "cache_info"),
      "| 실제 호출 횟수:", m.CALLS["n"], "(캐시되면 1)")

# ── Tier C (소스 코덱): install() 없이 코딩 쿠키만으로 ──────────────────────
print("\n=== Tier C (소스 코덱) ===")
ycfg.codec.register()
import codec_demo as cm  # noqa: E402  'app' 밖이라 훅 대상 아님 — 코덱이 처리

print("  CODEC_OK / VIA                  :", cm.CODEC_OK, "/", cm.VIA)
print("  kept()                          :", cm.kept())
print("  hasattr(cm, 'dropped')          :", hasattr(cm, "dropped"),
      "(코덱이 정의를 제거)")
print("  memoized에 cache 적용?           :", hasattr(cm.memoized, "cache_info"))

# ── match 암 게이팅 / try 블록 / 중첩 cfg_attr ─────────────────────────────
print("\n=== match / try / 중첩 cfg_attr ===")
print("  select('x') (match 암 게이팅)    :", m.select("x"))
print("  guarded() (try 안 cfg 블록)      :", m.guarded())
print("  nested에 cache 적용?(중첩 cfg_attr):", hasattr(m.nested, "cache_info"))

# ── 상호 배타적 feature 그룹 (PyTorch cpu/cu126/cu128/cu130 스타일) ─────────
print("\n=== 상호 배타적 feature 그룹 ===")
ycfg.register_feature_group(
    "accelerator", ["cpu", "cu126", "cu128", "cu130"], default="cpu"
)
ycfg.rebuild()
acc = ycfg.active_cfgs()["pairs"]["accelerator"]
print("  선택 없음 → default              :", acc, "(cfg(accelerator='cpu') 참)")

ycfg.enable("cu128")  # = YCFG_FEATURES=cu128
ycfg.rebuild()
pairs = ycfg.active_cfgs()["pairs"]
print("  cu128 선택 시 accelerator         :", pairs["accelerator"],
      "| feature에 cpu?", "cpu" in pairs.get("feature", []), "(배타적)")

ycfg.enable("cu126")  # cu126 + cu128 동시 → 충돌
try:
    ycfg.rebuild()
    ycfg.active_cfgs()
    print("  ERROR: 충돌이 감지되지 않음")
except ycfg.CfgConflict as e:
    print("  cu126+cu128 동시 → CfgConflict:", str(e).split(" — ")[0])
ycfg.disable("cu126")  # 충돌 해소(이후 섹션을 위해 상태 정상화)
ycfg.rebuild()

# ── Tier B: 런타임 데코레이터 (훅 없이도 degrade 동작) ─────────────────────
print("\n=== Tier B (런타임 데코레이터) ===")


@cfg("not(unix)")
def windows_only():
    return "win"


print("  windows_only는 poison?           :",
      type(windows_only).__name__ == "_Stripped")
try:
    windows_only()
except ycfg.StrippedError as e:
    print("  호출 시 →", e)

# ── cfg-aware 린터 (잘린 심볼 참조 정적 검출) ──────────────────────────────
print("\n=== cfg-aware 린터 ===")
# 'accelerator' 그룹은 위에서 이미 등록됨 → cu126/cu128 배타가 정밀 반영된다.
_target = os.path.join(os.path.dirname(__file__), "demo", "lint_target.py")
_findings = ycfg.lint.lint_file(_target)
print(f"  demo/lint_target.py → {len(_findings)}건 (BUG만 검출)")
for _f in _findings:
    print(f"   - L{_f.lineno} '{_f.name}': 반례 {_f.witness}")

print("\nOK")
