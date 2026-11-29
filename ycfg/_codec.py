"""소스 코덱 방식 — import 훅과 **다른 메커니즘**의 Tier C.

`# coding: ycfg` 코딩 쿠키가 달린 파일은, 파이썬이 그 소스를 읽어 컴파일할 때
이 코덱의 `decode`를 거친다. 여기서 AST를 스트리핑한 뒤 `ast.unparse`로 다시
소스 텍스트를 돌려준다. 따라서:

  장점: `install(...)`로 meta_path를 건드릴 필요 없이 **파일 단위 opt-in**.
        표준 SourceFileLoader가 그대로 처리(빌드 도구 무관).
  단점: `ast.unparse` 왕복이라 **줄 번호가 어긋난다**(트레이스백 부정확).
        코덱이 파일을 읽기 *전에* 등록돼 있어야 한다(부트스트랩: .pth /
        sitecustomize / 대상 import 전에 `ycfg.codec.register()`).

import 훅(`_hook.install`)은 반대로 원본 AST를 직접 compile하므로 줄 번호가
보존되지만 meta_path 설치가 필요하다. 둘은 트레이드오프가 다른 두 길이다.
"""

import ast
import codecs

from . import _state
from ._hook import strip_tree

CODEC_NAME = "ycfg"
_utf8 = codecs.lookup("utf-8")


def _transform_source(source: str) -> str:
    tree = strip_tree(ast.parse(source), _state.active())
    # 끝 개행 필수: 없으면 compile(bytes) 경로(= 파일 import)의 토크나이저가
    # 마지막 줄을 SyntaxError로 처리한다.
    return ast.unparse(tree) + "\n"


def _decode(data, errors: str = "strict"):
    raw = bytes(data)
    text = raw.decode("utf-8", errors)
    return _transform_source(text), len(raw)


class _IncrementalDecoder(codecs.BufferedIncrementalDecoder):
    # 전체를 모은 뒤(final) 한 번에 변환 — 부분 스트리핑은 의미가 없다.
    def _buffer_decode(self, input, errors, final):
        if not final:
            return "", 0
        return _decode(input, errors)


class _StreamReader(codecs.StreamReader):
    def decode(self, input, errors="strict"):
        return _decode(input, errors)


def _search(name: str):
    if name.replace("-", "_").lower() != CODEC_NAME:
        return None
    return codecs.CodecInfo(
        name=CODEC_NAME,
        encode=_utf8.encode,  # 쓰기는 utf-8 패스스루
        decode=_decode,
        incrementalencoder=_utf8.incrementalencoder,
        incrementaldecoder=_IncrementalDecoder,
        streamreader=_StreamReader,
        streamwriter=_utf8.streamwriter,
    )


_registered = False


def register() -> None:
    """`ycfg` 코덱을 등록한다(멱등). 대상 파일 import 전에 호출돼야 한다."""
    global _registered
    if not _registered:
        codecs.register(_search)
        _registered = True
