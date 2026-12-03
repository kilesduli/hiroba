"""MDict binary decryption (RIPEMD-128, fast XOR) and block decompression (raw, LZO, zlib)."""

from __future__ import annotations

import ctypes
import struct
import threading
import zlib
from typing import Any


class MDXError(Exception):
    """Raised when an .mdx / .mdd file cannot be parsed or read."""


# ---------------------------------------------------------------------------
# Pure-Python RIPEMD-128 (needed for MDict v2.0 encrypted key-block info)
# ---------------------------------------------------------------------------

_R1 = (
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
    7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8,
    3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12,
    1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2,
)
_R2 = (
    5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12,
    6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2,
    15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13,
    8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14,
)
_S1 = (
    11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8,
    7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12,
    11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5,
    11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12,
)
_S2 = (
    8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6,
    9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11,
    9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5,
    15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8,
)


def _rol32(x: int, n: int) -> int:
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def _ripemd128(data: bytes) -> bytes:
    """Compute 16-byte RIPEMD-128 digest (pure Python, standard spec)."""
    ml = len(data) * 8
    padded = bytearray(data)
    padded.append(0x80)
    while (len(padded) % 64) != 56:
        padded.append(0)
    padded.extend(struct.pack("<Q", ml))

    h0 = 0x67452301
    h1 = 0xEFCDAB89
    h2 = 0x98BADCFE
    h3 = 0x10325476

    for off in range(0, len(padded), 64):
        x = struct.unpack_from("<16I", padded, off)
        a1, b1, c1, d1 = h0, h1, h2, h3
        a2, b2, c2, d2 = h0, h1, h2, h3

        for j in range(64):
            if j < 16:
                f1 = b1 ^ c1 ^ d1
                k1 = 0x00000000
                f2 = (b2 & d2) | (c2 & (~d2 & 0xFFFFFFFF))
                k2 = 0x50A28BE6
            elif j < 32:
                f1 = (b1 & c1) | ((~b1 & 0xFFFFFFFF) & d1)
                k1 = 0x5A827999
                f2 = (b2 | (~c2 & 0xFFFFFFFF)) ^ d2
                k2 = 0x5C4DD124
            elif j < 48:
                f1 = (b1 | (~c1 & 0xFFFFFFFF)) ^ d1
                k1 = 0x6ED9EBA1
                f2 = (b2 & c2) | ((~b2 & 0xFFFFFFFF) & d2)
                k2 = 0x6D703EF3
            else:
                f1 = (b1 & d1) | (c1 & (~d1 & 0xFFFFFFFF))
                k1 = 0x8F1BBCDC
                f2 = b2 ^ c2 ^ d2
                k2 = 0x00000000

            t1 = _rol32((a1 + f1 + x[_R1[j]] + k1) & 0xFFFFFFFF, _S1[j])
            a1, d1, c1, b1 = d1, c1, b1, t1

            t2 = _rol32((a2 + f2 + x[_R2[j]] + k2) & 0xFFFFFFFF, _S2[j])
            a2, d2, c2, b2 = d2, c2, b2, t2

        t = (h1 + c1 + d2) & 0xFFFFFFFF
        h1 = (h2 + d1 + a2) & 0xFFFFFFFF
        h2 = (h3 + a1 + b2) & 0xFFFFFFFF
        h3 = (h0 + b1 + c2) & 0xFFFFFFFF
        h0 = t

    return struct.pack("<4I", h0, h1, h2, h3)


def _fast_decrypt(data: bytes, key: bytes) -> bytes:
    """MDict v2.0 fast XOR/nibble decryption for encrypted key-block info."""
    b = bytearray(data)
    prev = 0x36
    klen = len(key)
    for i in range(len(b)):
        t = (b[i] >> 4 | b[i] << 4) & 0xFF
        t = t ^ prev ^ (i & 0xFF) ^ key[i % klen]
        prev = b[i]
        b[i] = t
    return bytes(b)


# ---------------------------------------------------------------------------
# LZO decompression via system liblzo2.so.2 (ctypes) or python-lzo fallback
# ---------------------------------------------------------------------------

_PYTHON_LZO: Any = None
_PYTHON_LZO_CHECKED = False
_LIBLZO2: Any = None
_LIBLZO2_CHECKED = False
_LZO_INIT_LOCK = threading.Lock()


def _decompress_lzo(comp_data: bytes, decomp_size: int) -> bytes:
    """Decompress MDict LZO1X block using python-lzo or system liblzo2.so.2."""
    global _PYTHON_LZO, _PYTHON_LZO_CHECKED, _LIBLZO2, _LIBLZO2_CHECKED

    if not _PYTHON_LZO_CHECKED:
        with _LZO_INIT_LOCK:
            if not _PYTHON_LZO_CHECKED:
                try:
                    import lzo  # type: ignore[import-not-found]

                    _PYTHON_LZO = lzo
                except ImportError:
                    _PYTHON_LZO = None
                _PYTHON_LZO_CHECKED = True

    if _PYTHON_LZO is not None:
        return _PYTHON_LZO.decompress(b"\xf0" + struct.pack(">I", decomp_size) + comp_data)

    if not _LIBLZO2_CHECKED:
        with _LZO_INIT_LOCK:
            if not _LIBLZO2_CHECKED:
                found_lib: Any = None
                for name in ("liblzo2.so.2", "liblzo2.so", "libminilzo.so.0"):
                    try:
                        lib = ctypes.CDLL(name)
                        lib.lzo1x_decompress_safe.argtypes = [
                            ctypes.c_char_p,
                            ctypes.c_size_t,
                            ctypes.c_char_p,
                            ctypes.POINTER(ctypes.c_size_t),
                            ctypes.c_void_p,
                        ]
                        lib.lzo1x_decompress_safe.restype = ctypes.c_int
                        found_lib = lib
                        break
                    except OSError:
                        continue
                _LIBLZO2 = found_lib
                _LIBLZO2_CHECKED = True

    if _LIBLZO2 is None:
        raise MDXError("此 MDX 词典使用 LZO 压缩，但未找到 liblzo2 或 python-lzo 库。")

    out_buf = ctypes.create_string_buffer(max(decomp_size + 64, 256))
    out_len = ctypes.c_size_t(len(out_buf))
    rc = _LIBLZO2.lzo1x_decompress_safe(
        comp_data,
        len(comp_data),
        out_buf,
        ctypes.byref(out_len),
        None,
    )
    if rc != 0:
        raise MDXError(f"LZO 解压失败 (error code {rc})")
    return out_buf.raw[: out_len.value]


def _decompress_block(block: bytes, decomp_size: int) -> bytes:
    """Decompress a single MDict key/record block (raw / LZO / zlib)."""
    if len(block) < 8:
        raise MDXError("MDX 数据块长度不足。")
    comp_type = block[:4]
    # bytes 4..8 are big-endian Adler32 checksum of uncompressed data
    payload = block[8:]

    if comp_type == b"\x00\x00\x00\x00":
        return payload
    if comp_type == b"\x01\x00\x00\x00":
        return _decompress_lzo(payload, decomp_size)
    if comp_type == b"\x02\x00\x00\x00":
        try:
            return zlib.decompress(payload)
        except zlib.error as exc:
            raise MDXError(f"Zlib 解压失败: {exc}") from exc
    raise MDXError(f"不支持的 MDX 压缩格式: {comp_type.hex()}")
