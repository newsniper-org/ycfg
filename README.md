# ycfg

Rust `#[cfg(...)]` 스타일 **조건부 컴파일**을 Python(>= 3.14)에서 흉내내는 라이브러리.
**stdlib만** 사용하고(런타임 의존성 0), **build tool-agnostic**(PEP 621 + 표준 metadata),
**public domain**(Unlicense)이다.

## 개념 대응 (Rust → Python)

| Rust | Python(ycfg) |
|---|---|
| Cargo `[features]` (additive) | `[project.optional-dependencies]` (extras) |
| `--features fast` | `pip install ycfg[fast]` / `YCFG_FEATURES=fast` |
| `cfg(feature = "fast")` | `feature("fast")` — extra 설치 여부로 판정 |
| 컴파일러 set cfg (`target_os`, `target_arch`, `unix`, …) | 런타임 플랫폼 introspection을 **동일 이름**으로 노출 |
| 상호 배타 변형(`target_os`처럼 enum 1개) | `register_feature_group` — 정확히 하나, 충돌 시 `CfgConflict` |
| `cfg_attr(p, attr…)`, 중첩 | `cfg_attr(p, *attrs)` (다중·중첩 지원) |
| `#[cfg]` on match arm | `case P if cfg("…"):` (거짓이면 암 삭제) |
| `compile_error!`(충돌 조합) | `CfgConflict` 예외 |
| cfg'd-out 항목을 가드 없이 참조 → **컴파일 에러** | `ycfg.lint`로 정적 검출(SAT) |
| `all/any/not`, `key = "value"` | `all_/any_/not_`, `kv`, `&`/`\|`/`~`, 또는 `parse("…")` |
| `--check-cfg` (유효 cfg 선언) | `register_feature` / `load_features_from_distribution` |

## 세 가지 충실도 티어

| 티어 | API | Rust 대응 | 동작 |
|---|---|---|---|
| A | `enabled(p)`, `bool(cfg(p))` | `cfg!(...)` | 순수 런타임 불리언(양쪽 분기 컴파일됨) |
| B | `@cfg(p)` 데코레이터 | `#[cfg]` 근사 | 거짓이면 심볼을 poison으로 교체(런타임) |
| C-1 | `install(pkg)` + AST 스트리핑 | `#[cfg]` 충실 | **컴파일 이전** AST에서 삭제 — 유효성 불요 |
| C-2 | `# coding: ycfg` 소스 코덱 | `#[cfg]` 충실 | 표준 import가 코덱 경유 — `install()` 불필요 |

지원 구문(C-1/C-2 공통, 술어는 문자열 리터럴):

```python
@cfg("unix")                       # 거짓이면 정의째 삭제
def f(): ...

@cfg_attr('feature = "fast"', functools.cache)   # 참이면 @functools.cache 적용
def g(x): ...

with cfg("not(unix)"):             # 거짓이면 블록 삭제, 참이면 인라인
    import winreg

if cfg("unix"):                    # 택한 가지만 남기고 나머지 삭제
    BACKEND = "posix"
else:
    BACKEND = winreg.HKEY_LOCAL_MACHINE   # 안 택한 가지는 컴파일조차 안 됨

match kind:                        # match 암 게이팅
    case "win" if cfg("not(unix)"):     # 거짓이면 이 암 자체가 사라짐
        ...

@cfg_attr("unix", cfg_attr('feature = "fast"', functools.cache))  # 중첩: 둘 다 참일 때만
def f(x): ...
```

거짓 cfg 블록이 어떤 블록(`try`/`for`/`while`/`match` 등)의 유일한 문장이어서
본문이 비면 자동으로 `pass`가 채워져 컴파일 가능 상태가 유지된다.

### 상호 배타적 feature (PyTorch `cpu`/`cu126`/`cu128`/`cu130` 스타일)

Cargo feature는 additive(단조)라 상호 배타에 안 맞는다. 이런 변형은 Rust의
`target_os`처럼 **하나의 키에 enum 값 정확히 하나**로 본다:

```python
ycfg.register_feature_group(
    "accelerator", ["cpu", "cu126", "cu128", "cu130"], default="cpu",
    probes={"cu126": ("torch",)},     # 멤버별 자동 감지(선택)
)
# 선택은 두 가지로 노출된다:  cfg(accelerator = "cu128")  /  cfg(feature = "cu128")
# YCFG_FEATURES=cu126,cu128 처럼 둘 이상 명시하면 CfgConflict (= compile_error!)
```

우선순위: 명시(`YCFG_FEATURES`/`enable`) → 자동 감지(probe/requires) → `default`.
선택된 하나만 활성이므로 `@cfg('feature = "cu128"')` 같은 스트리핑이 그대로 적용된다.

## cfg-aware 린터

Rust는 cfg로 제거된 항목을 가드 없이 참조하면 **컴파일 에러**를 낸다. ycfg의
스트리핑엔 그 보장이 없으므로 `ycfg.lint`가 정적으로 대신 검출한다.

각 심볼의 **정의 조건**과 각 참조의 **사용 조건**을 cfg 술어로 계산한 뒤,
`사용 ∧ ¬정의`가 참이 되는 cfg 조합이 존재하면(SAT) 경고한다(= 참조는 살아있는데
정의는 잘려나가는 설정이 존재). 추상 해석이라 *모든* cfg 조합을 본다.

```sh
# feature 그룹을 쓰면 --setup으로 선언을 주입해야 배타 제약이 정밀 반영됨
python -m ycfg.lint --setup myapp.cfg_setup  src/myapp/*.py
```

```python
from ycfg import lint
for f in lint.lint_file("src/myapp/backend.py"):
    print(f.format())
# backend.py:23:11: cfg-stripped 참조 '_posix_only' — 정의 조건 [any(unix)]이(가)
#   사용 조건 [all()]에서 보장되지 않음 (반례: all(not(unix)))
```

진단 코드: **YCF001**(모듈 내 참조), **YCF002**(cross-module 임포트).

**cross-module**: import는 실행하지 않고 디스크에서 파일을 해석해 두 형태를 검사한다.
모듈별 정의 조건은 캐시한다.
- `from .backend import posix_api` — 임포트 게이트 조건이 대상의 정의 조건을 함의하는지
  검사(상대·절대 모두).
- `import backend` / `from . import backend` 후 **`backend.posix_api` 속성 접근** —
  모듈 별칭을 대상 파일로 해석하고 접근 지점의 사용 조건을 `posix_api`의 정의 조건과 대조.

정밀도: `target_os` 등 단일값 키와 feature 그룹의 상호 배타(+default면 정확히 하나)를
반영해 거짓양성을 줄인다. 로컬 변수/파라미터가 가리는 경우, 같은 `@cfg`로 함께 잘리는
경우는 보고하지 않는다. 한계: 제어흐름 도달성 미고려(early return으로만 안전한 코드는
명시적 `else`/가드로 작성해야 통과), `import *`는 정밀도 저하, 깊은 체인(`a.b.c`)은
첫 단계만, 3.14 지연 애너테이션이라 애너테이션 참조는 검사 안 함.

### flake8 / ruff 통합

**flake8**: 정식 플러그인으로 노출된다(entry point `flake8.extension`, 코드 접두사
`YCF`). `pip install ycfg[flake8]` 후 그냥 `flake8`을 돌리면 `YCF001`/`YCF002`가 함께
보고된다. feature 그룹 선언은 flake8 옵션으로 주입한다:

```ini
# setup.cfg / tox.ini
[flake8]
ycfg-setup = myapp.cfg_setup    # register_feature_group 등이 있는 모듈
```

**ruff**: ruff는 **Python 플러그인 API가 없다**(룰을 Rust로 재구현하는 설계). 따라서
이 flake8 플러그인을 ruff에 그대로 꽂을 수 없다. ruff 사용자는 다음으로 통합한다:

1. **독립 실행** `ycfg-lint`(ruff와 동일한 `path:line:col: CODE msg` 출력)를 CI/
   pre-commit에서 ruff와 나란히 실행. 선언 주입은 `--setup` 또는 `YCFG_LINT_SETUP`.
2. ruff가 `# noqa: YCF001`을 "unused noqa"로 오인하지 않도록 외부 코드 등록:
   ```toml
   [tool.ruff.lint]
   external = ["YCF"]
   ```
3. pre-commit 사용 시 이 저장소의 `ycfg-lint` 훅(`.pre-commit-hooks.yaml`)을 추가.

### LSP (에디터 인라인 진단)

`ycfg-lsp`는 stdio JSON-RPC 기반 최소 LSP 서버다(stdlib만, 외부 의존성 0).
`initialize`/`didOpen`/`didChange`/`didSave`/`didClose`를 처리하고
`textDocument/publishDiagnostics`로 YCF001/YCF002(경고)·YCF999(구문오류)를 보낸다.
에디터가 저장/타이핑 시 인라인으로 표시한다.

```lua
-- Neovim 예
vim.lsp.start({
  name = "ycfg",
  cmd = { "ycfg-lsp" },
  root_dir = vim.fn.getcwd(),
  init_options = { setup = { "myapp.cfg_setup" } },  -- feature 그룹 선언 주입(선택)
})
```

feature 그룹 선언은 `initializationOptions.setup`(모듈 이름 배열) 또는 환경변수
`YCFG_LINT_SETUP`로 주입한다. 좌표는 ASCII 식별자 기준이다(비-ASCII 줄에서는
utf-16 환산이 어긋날 수 있음).

**코드 액션(quickfix)**: 진단 위에서 다음 자동 수정을 제공한다(`codeActionProvider`).

- `Guard with `if cfg("…")`` — 참조/임포트를 감싸는 문장을 `if cfg("<정의조건>"):`
  블록으로 감싼다.
- `Add `@cfg("…")` to `<fn>`` — 참조를 감싼 함수에 `@cfg("<정의조건>")`를 붙여 함께
  잘리게 한다.

조건 문자열은 대상 심볼의 정의 조건을 단순화해 채운다(예: `any(unix)` → `unix`).
적용하면 해당 cfg-stripped 진단이 사라진다.

같은 소스가 훅/코덱이 없으면 런타임(A/B)으로 degrade하고, `install()` 또는
`# coding: ycfg`로 컴파일 이전 스트리핑(C)으로 승격된다.

### C-1(import 훅) vs C-2(소스 코덱)

| | import 훅 `install()` | 소스 코덱 `# coding: ycfg` |
|---|---|---|
| opt-in 단위 | 패키지 prefix | 파일(코딩 쿠키) |
| 메커니즘 | `MetaPathFinder` + AST 직접 compile | `codecs.register` + `ast.unparse` 왕복 |
| 줄 번호 | **보존**(트레이스백 정확) | 어긋남(unparse 때문) |
| 부트스트랩 | import 전에 `install()` | import 전에 코덱 등록(.pth/sitecustomize) |

## 사용 예

```python
import ycfg
from ycfg import cfg, enabled

ycfg.register_feature("fast", probe=("orjson",))   # 유효 feature 선언(= --check-cfg)
ycfg.install("myapp")                              # import 이전에 훅 설치

# Tier A — Rust cfg!
if enabled("all(unix, not(test))"):
    ...

# Tier B/C — myapp/* 안에서
from ycfg import cfg

@cfg("unix")
def posix_path(): ...

@cfg('feature = "fast"')
def fast_path(): ...

with cfg("not(unix)"):
    import winreg          # unix에서는 컴파일조차 안 됨
```

## 데모 / 테스트

```sh
python run_demo.py                  # 3개 티어 + feature 자동감지 시연
python -m unittest discover tests   # stdlib unittest, 외부 의존성 0
```

## 근본적 한계 (정직하게)

Python엔 Rust 같은 별도 cfg-stripping 단계가 없다. 모듈의 모든 코드는 import 시
바이트코드로 컴파일된다. Tier C(import 훅)가 `compile()` 직전에 AST를 조작해 가장
충실하게 흉내내지만, **이미 import·캐시된 모듈**에는 적용되지 않으므로 반드시
대상 패키지 import 전에 `install()` 해야 한다. 또 잘려나간 심볼을 참조하면 Rust는
컴파일 에러, ycfg는 런타임 `NameError`/`StrippedError`다.
