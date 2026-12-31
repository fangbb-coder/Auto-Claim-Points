#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从客户端保存在本机的数据里读取登录状态。

桌面端（Chromium / Electron 系）把自己用的 cookie 存在用户数据目录的
Cookies 库里，其中加密项用「Local State 里的数据密钥 + AES-256-GCM」保护，
数据密钥本身由操作系统按当前用户保护。

本模块只做**只读**：不改客户端的数据、不启动或结束任何程序、不导出凭据，
只把候选值交给调用方去接口上校验。文件读不出来就返回空列表，由调用方
再走别的路径。
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Iterable, List, Optional

IS_WINDOWS = os.name == "nt"


# ------------------------------------------------------------------ AES-GCM
# 自带的纯 Python 实现，避免额外依赖；只用于解开客户端自己保存在本机的数据。

def _build_sbox() -> List[int]:
    sbox = [0] * 256
    p = q = 1
    while True:
        p = (p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)) & 0xFF
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        if q & 0x80:
            q ^= 0x09
        q &= 0xFF
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        sbox[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


SBOX = _build_sbox()
INV_SBOX = [0] * 256
for _i, _v in enumerate(SBOX):
    INV_SBOX[_v] = _i


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else (a << 1) & 0xFF


def _gmul(a: int, b: int) -> int:
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r


def _expand_key(key: bytes):
    nk = len(key) // 4
    nr = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [SBOX[b] for b in t]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        elif nk > 6 and i % nk == 4:
            t = [SBOX[b] for b in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return w, nr


def _add_round_key(s, w, rnd):
    return [s[i] ^ w[rnd * 4 + (i // 4)][i % 4] for i in range(16)]


def _shift_rows(s):
    out = [0] * 16
    for c in range(4):
        for r in range(4):
            out[r + 4 * c] = s[r + 4 * ((c + r) % 4)]
    return out


def _inv_shift_rows(s):
    out = [0] * 16
    for c in range(4):
        for r in range(4):
            out[r + 4 * c] = s[r + 4 * ((c - r) % 4)]
    return out


def _mix_columns(s):
    out = [0] * 16
    for c in range(4):
        a = s[4 * c:4 * c + 4]
        out[4 * c + 0] = _gmul(a[0], 2) ^ _gmul(a[1], 3) ^ a[2] ^ a[3]
        out[4 * c + 1] = a[0] ^ _gmul(a[1], 2) ^ _gmul(a[2], 3) ^ a[3]
        out[4 * c + 2] = a[0] ^ a[1] ^ _gmul(a[2], 2) ^ _gmul(a[3], 3)
        out[4 * c + 3] = _gmul(a[0], 3) ^ a[1] ^ a[2] ^ _gmul(a[3], 2)
    return out


def _inv_mix_columns(s):
    out = [0] * 16
    for c in range(4):
        a = s[4 * c:4 * c + 4]
        out[4 * c + 0] = _gmul(a[0], 14) ^ _gmul(a[1], 11) ^ _gmul(a[2], 13) ^ _gmul(a[3], 9)
        out[4 * c + 1] = _gmul(a[0], 9) ^ _gmul(a[1], 14) ^ _gmul(a[2], 11) ^ _gmul(a[3], 13)
        out[4 * c + 2] = _gmul(a[0], 13) ^ _gmul(a[1], 9) ^ _gmul(a[2], 14) ^ _gmul(a[3], 11)
        out[4 * c + 3] = _gmul(a[0], 11) ^ _gmul(a[1], 13) ^ _gmul(a[2], 9) ^ _gmul(a[3], 14)
    return out


def _encrypt_block(w, nr, block: bytes) -> bytes:
    s = _add_round_key(list(block), w, 0)
    for rnd in range(1, nr):
        s = [SBOX[b] for b in s]
        s = _shift_rows(s)
        s = _mix_columns(s)
        s = _add_round_key(s, w, rnd)
    s = [SBOX[b] for b in s]
    s = _shift_rows(s)
    s = _add_round_key(s, w, nr)
    return bytes(s)


def _ghash_mul(x: int, y: int) -> int:
    r = 0xE1 << 120
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        if v & 1:
            v = (v >> 1) ^ r
        else:
            v >>= 1
    return z


def _ghash(h: int, data: bytes) -> int:
    y = 0
    for i in range(0, len(data), 16):
        blk = data[i:i + 16].ljust(16, b"\x00")
        y = _ghash_mul(y ^ int.from_bytes(blk, "big"), h)
    return y


def aes_gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes = b"") -> bytes:
    """AES-256-GCM 解密。返回明文；校验失败抛 ValueError。"""
    w, nr = _expand_key(key)
    h = int.from_bytes(_encrypt_block(w, nr, b"\x00" * 16), "big")
    if len(nonce) == 12:
        j0 = nonce + b"\x00\x00\x00\x01"
    else:
        pad = (-len(nonce)) % 16
        j0 = _ghash(h, nonce + b"\x00" * pad + b"\x00" * 8
                    + (len(nonce) * 8).to_bytes(8, "big")).to_bytes(16, "big")
    if len(ciphertext) < 16:
        raise ValueError("密文长度不足")
    ct, tag = ciphertext[:-16], ciphertext[-16:]
    s = _ghash(h, aad + b"\x00" * ((-len(aad)) % 16) + ct + b"\x00" * ((-len(ct)) % 16)
              + (len(aad) * 8).to_bytes(8, "big") + (len(ct) * 8).to_bytes(8, "big"))
    expect = bytes(a ^ b for a, b in zip(_encrypt_block(w, nr, j0), s.to_bytes(16, "big")))
    if expect != tag:
        raise ValueError("GCM 校验失败")
    out = bytearray()
    counter = int.from_bytes(j0, "big")
    for i in range(0, len(ct), 16):
        counter = (counter & ~0xFFFFFFFF) | ((counter + 1) & 0xFFFFFFFF)
        ks = _encrypt_block(w, nr, counter.to_bytes(16, "big"))
        chunk = ct[i:i + 16]
        out.extend(a ^ b for a, b in zip(chunk, ks))
    return bytes(out)


# ------------------------------------------------------------ 系统级解密支持

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _system_decrypt(blob: bytes) -> bytes:
    """调用系统自带的用户级解密能力，解开客户端保存在本机的加密数据。"""
    if not IS_WINDOWS:
        raise RuntimeError("当前系统不支持该方式")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_string_buffer(blob, len(blob))
    din = _DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dout = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(din), None, None, None, None, 0,
                                      ctypes.byref(dout)):
        raise RuntimeError(f"系统解密失败（code={ctypes.get_last_error()}）")
    try:
        return ctypes.string_at(dout.pbData, dout.cbData)
    finally:
        kernel32.LocalFree(dout.pbData)


# ------------------------------------------------------- 客户端本地存储读取

def _appdata_roaming() -> Path:
    return Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))


def master_key(local_state: Path) -> bytes:
    """从客户端的 Local State 里取出数据加密密钥（用户级保护）。"""
    d = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
    ek = ((d.get("os_crypt") or {}).get("encrypted_key") or "")
    if not ek:
        raise RuntimeError(f"{local_state} 里没有可用的数据密钥")
    raw = base64.b64decode(ek)
    if raw[:5] == b"DPAPI":
        raw = raw[5:]
    return _system_decrypt(raw)


def decrypt_blob(raw: bytes, key: bytes) -> bytes:
    """解开客户端按 AES-GCM 保存的数据（v10/v11 两种前缀）。"""
    if raw[:3] == b"v10":
        return aes_gcm_decrypt(key, raw[3:15], raw[15:])
    if raw[:3] == b"v11":
        return aes_gcm_decrypt(key, raw[3:15], raw[15:], b"v11")
    raise RuntimeError(f"未知的存储格式 {raw[:3]!r}")


def _cookie_dbs(profile_root: Path) -> List[Path]:
    dbs: List[Path] = []
    if not profile_root.exists():
        return dbs
    for pat in ("Network/Cookies", "Cookies"):
        for p in profile_root.rglob(pat):
            if p.is_file() and p not in dbs:
                dbs.append(p)
    return dbs


def printable_tail(text: str) -> str:
    """取末尾那段连续的可打印字符（客户端会在值前面加一段前缀数据）。"""
    i = len(text)
    while i > 0 and 0x21 <= ord(text[i - 1]) <= 0x7E:
        i -= 1
    return text[i:].strip("\x00\r\n\t ")


def cookie_candidates(profile_dirs: Iterable[Path], cookie_name: str) -> List[str]:
    """列出客户端本地保存的同名 cookie 的候选明文（按可能性排序）。"""
    out: List[str] = []
    for root in profile_dirs:
        root = Path(root)
        local_state = root / "Local State"
        if not local_state.exists():
            continue
        try:
            key = master_key(local_state)
        except Exception:
            continue
        for db in _cookie_dbs(root):
            try:
                con = sqlite3.connect("file:" + db.as_posix() + "?immutable=1", uri=True)
                rows = con.execute(
                    "select host_key, value, encrypted_value from cookies where name = ?",
                    (cookie_name,)).fetchall()
                con.close()
            except Exception:
                continue
            for _host, value, enc in rows:
                plain = None
                if value:
                    plain = str(value)
                elif enc:
                    try:
                        plain = decrypt_blob(bytes(enc), key).decode("utf-8", "ignore")
                    except Exception:
                        continue
                if not plain:
                    continue
                plain = plain.strip("\x00\r\n\t ")
                cand = printable_tail(plain)
                if len(cand) >= 16 and cand not in out:
                    out.append(cand)
    return out


# ---- 各客户端的用户数据目录 --------------------------------------------

def wps_comate_dirs() -> List[Path]:
    return [_appdata_roaming() / "cn.wpscomate.comate-agent" / "browser"]


def wps_lingxi_dirs() -> List[Path]:
    return [_appdata_roaming() / "WPS 灵犀"]


def loomy_dirs() -> List[Path]:
    return [Path.home() / ".loomy"]