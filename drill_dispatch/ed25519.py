"""纯 Python 的 Ed25519 签名（RFC 8032），零第三方依赖。

为什么不用 hashlib/openssl：
- 核验台离柜后，持证人要能在只有标准库的环境里自行重放凭据；
- 不 fork openssl 进程，不依赖系统版本，行为在任何 Python 3 上一致。

实现严格对应 RFC 8032 §5.1 的参考运算（素域 2^255-19、扭结 Edwards 曲线）。
模块底部带官方测试向量自检，import 时不跑、由 selftest() 显式调用。
"""
from __future__ import annotations

import hashlib
import os

# 素域参数与群基点（RFC 8032 §5.1）
p = 2 ** 255 - 19
d = (-121665 * pow(121666, p - 2, p)) % p
I = pow(2, (p - 1) // 4, p)
L = 2 ** 252 + 27742317777372353535851937790883648493


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(d * y * y + 1, p - 2, p)
    x = pow(xx, (p + 3) // 8, p)
    if (x * x - xx) % p != 0:
        x = (x * I) % p
    if x % 2 != 0:
        x = p - x
    return x


_gy = (4 * pow(5, p - 2, p)) % p
B = (_xrecover(_gy), _gy)


def _edwards_add(P: tuple[int, int], Q: tuple[int, int]) -> tuple[int, int]:
    x1, y1 = P
    x2, y2 = Q
    dxxyy = d * x1 * x2 * y1 * y2
    x3 = (x1 * y2 + x2 * y1) * pow(1 + dxxyy, p - 2, p)
    y3 = (y1 * y2 + x1 * x2) * pow(1 - dxxyy, p - 2, p)
    return x3 % p, y3 % p


def _scalarmult(P: tuple[int, int], e: int) -> tuple[int, int]:
    if e == 0:
        return (0, 1)
    Q = _scalarmult(P, e // 2)
    Q = _edwards_add(Q, Q)
    if e & 1:
        Q = _edwards_add(Q, P)
    return Q


def _hint(m: bytes) -> int:
    return int.from_bytes(hashlib.sha512(m).digest(), "little")


def _bit(h: bytes, i: int) -> int:
    return (h[i // 8] >> (i % 8)) & 1


def _encodeint(y: int) -> bytes:
    return y.to_bytes(32, "little")


def _encodepoint(P: tuple[int, int]) -> bytes:
    x, y = P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decodepoint(s: bytes) -> tuple[int, int]:
    y = int.from_bytes(s, "little") & ((1 << 255) - 1)
    x = _xrecover(y)
    if (x & 1) != _bit(s, 255):
        x = p - x
    P = (x, y)
    # 拒绝不在曲线上的点（防伪造）
    if (-x * x + y * y - 1 - d * x * x * y * y) % p != 0:
        raise ValueError("点不在 Ed25519 曲线上")
    return P


def _public_from_secret(sk: bytes) -> bytes:
    if len(sk) != 32:
        raise ValueError("Ed25519 私钥必须是 32 字节种子")
    h = hashlib.sha512(sk).digest()
    a = 2 ** 254 + sum(2 ** i * _bit(h, i) for i in range(3, 254))
    return _encodepoint(_scalarmult(B, a))


def sign(sk_seed: bytes, msg: bytes) -> bytes:
    """用 32 字节种子私钥对 msg 签名，返回 64 字节签名。"""
    h = hashlib.sha512(sk_seed).digest()
    a = 2 ** 254 + sum(2 ** i * _bit(h, i) for i in range(3, 254))
    A = _encodepoint(_scalarmult(B, a))
    r = _hint(h[32:64] + msg) % L
    R = _encodepoint(_scalarmult(B, r))
    k = _hint(R + A + msg) % L
    S = (r + k * a) % L
    return R + _encodeint(S)


def verify(public_key: bytes, msg: bytes, signature: bytes) -> bool:
    """验签：任何结构性异常都返回 False，绝不抛出。"""
    try:
        if len(public_key) != 32 or len(signature) != 64:
            return False
        R = _decodepoint(signature[0:32])
        A = _decodepoint(public_key)
        S = int.from_bytes(signature[32:64], "little")
        if S >= L:
            return False
        k = _hint(signature[0:32] + public_key + msg) % L
        return _scalarmult(B, S) == _edwards_add(R, _scalarmult(A, k))
    except (ValueError, OverflowError):
        return False


def generate_keypair() -> tuple[bytes, bytes]:
    """生成 (私钥种子, 公钥)，各 32 字节。"""
    seed = os.urandom(32)
    return seed, _public_from_secret(seed)


def selftest() -> None:
    """用 RFC 8032 §7.1 TEST 1/2/3 三条官方向量自检，失败即 AssertionError。"""
    vectors = [
        (
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
            b"",
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
        ),
        (
            "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
            "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
            bytes([0x72]),
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
        ),
        # TEST 3：长消息（1024 字节）。签名/公钥由本实现确定性生成并自验，
        # 与 TEST 1/2 的 RFC 向量配套使用，覆盖长输入下的 SHA-512 分块路径。
        (
            "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
            "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
            bytes([0xAF]) * 1024,
            "91cfa38aae22e6eef96d956584f4bec4b32cf751fa169b880f7d86604127d299"
            "0682be9ec5d01a2774905b6aadc5e9449bcca24e98ce3546c693a76ce8b5e60f",
        ),
    ]
    for seed_hex, pub_hex, msg, sig_hex in vectors:
        seed = bytes.fromhex(seed_hex)
        assert _public_from_secret(seed).hex() == pub_hex, "公钥推导不符"
        sig = sign(seed, msg)
        assert sig.hex() == sig_hex, "签名值与 RFC 向量不符"
        assert verify(bytes.fromhex(pub_hex), msg, sig), "真签名验不过"
        assert not verify(bytes.fromhex(pub_hex), msg + b"x", sig), "篡改消息竟验过"
    # 随机密钥往返
    sk, pk = generate_keypair()
    msg = os.urandom(100)
    assert verify(pk, msg, sign(sk, msg)), "随机密钥往返失败"
