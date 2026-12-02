# -*- coding: utf-8 -*-
"""Web Push 的两段密码学：消息加密（RFC 8291，aes128gcm）和 VAPID 签名（RFC 8292）。

不引 pywebpush：它带 aiohttp / requests / http-ece / py-vapid 一串依赖，而这里只需要
`cryptography` 一个包加一百行。正确性靠 tests/test_webpush.py 里 RFC 8291 第 5 节的官方
样例逐字节比对——改这个文件前先跑那条用例。

生成一对 VAPID 密钥：
    python -m app.webpush gen
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

RECORD_SIZE = 4096
# 推送服务对整条消息的上限是 4096 字节；头 86 + 分隔 1 + GCM tag 16，明文留足余量
MAX_PLAINTEXT = 3900
VAPID_TTL = 12 * 3600   # RFC 8292：exp 不得超过 24 小时


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64u_dec(text: str) -> bytes:
    text = "".join(text.split())
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hmac(key: bytes, data: bytes) -> bytes:
    h = hmac.HMAC(key, hashes.SHA256())
    h.update(data)
    return h.finalize()


def _public_bytes(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962,
                            serialization.PublicFormat.UncompressedPoint)


def check_subscription_keys(p256dh: bytes, auth: bytes) -> ec.EllipticCurvePublicKey:
    """浏览器订阅的两把钥匙：p256dh 必须是曲线上的未压缩 P-256 点，auth 16 字节。

    只看长度不够：65 字节、0x04 开头但不在曲线上的点，存下来以后每次推送都会失败。
    """
    if len(p256dh) != 65 or p256dh[0] != 4:
        raise ValueError("p256dh 不是 65 字节的未压缩 P-256 公钥")
    if len(auth) != 16:
        raise ValueError("auth 不是 16 字节")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
    except ValueError:
        raise ValueError("p256dh 不在 P-256 曲线上") from None


def encrypt(plaintext: bytes, p256dh: bytes, auth: bytes, *,
            as_private: ec.EllipticCurvePrivateKey | None = None,
            salt: bytes | None = None) -> bytes:
    """RFC 8291 的消息体（Content-Encoding: aes128gcm，单条记录）。

    p256dh / auth 是浏览器订阅里的两把钥匙（已解 base64url）。as_private 和 salt 每条
    消息都必须是新的；参数只为测试能代入 RFC 的固定值。
    """
    if len(plaintext) > MAX_PLAINTEXT:
        raise ValueError(f"推送内容 {len(plaintext)} 字节，超过 {MAX_PLAINTEXT}")
    ua_public = check_subscription_keys(p256dh, auth)
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    as_public = _public_bytes(as_private.public_key())

    ecdh_secret = as_private.exchange(ec.ECDH(), ua_public)
    prk_key = _hmac(auth, ecdh_secret)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + p256dh + as_public + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]

    header = salt + RECORD_SIZE.to_bytes(4, "big") + bytes([len(as_public)]) + as_public
    return header + AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)


def load_private_key(text: str) -> ec.EllipticCurvePrivateKey:
    """VAPID 私钥：PEM，或 web-push 工具那种 base64url 的 32 字节标量。"""
    text = text.strip()
    if "BEGIN" in text:
        key = serialization.load_pem_private_key(text.replace("\\n", "\n").encode(), None)
        if not (isinstance(key, ec.EllipticCurvePrivateKey)
                and isinstance(key.curve, ec.SECP256R1)):
            raise ValueError("VAPID 私钥必须是 P-256 椭圆曲线密钥")
        return key
    raw = b64u_dec(text)
    if len(raw) != 32:
        raise ValueError("VAPID 私钥应为 PEM，或 base64url 编码的 32 字节")
    return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())


def public_key_b64(key: ec.EllipticCurvePrivateKey) -> str:
    """给浏览器 pushManager.subscribe 用的 applicationServerKey。"""
    return b64u(_public_bytes(key.public_key()))


def vapid_authorization(endpoint: str, key: ec.EllipticCurvePrivateKey, sub: str,
                        now: float | None = None) -> str:
    """RFC 8292 的 Authorization 头：`vapid t=<ES256 JWT>, k=<公钥>`。

    aud 是推送服务的 origin；sub 是推送服务联系得到你的地址（mailto: 或 https:），
    苹果对格式不对的 sub 直接回 403 BadJwtToken。
    """
    parts = urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}",
              "exp": int(now if now is not None else time.time()) + VAPID_TTL,
              "sub": sub}
    signing_input = ".".join(
        b64u(json.dumps(part, separators=(",", ":")).encode())
        for part in ({"typ": "JWT", "alg": "ES256"}, claims))
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")   # JWS 要 r||s，不是 DER
    return f"vapid t={signing_input}.{b64u(sig)}, k={public_key_b64(key)}"


def generate_keys() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    private = b64u(key.private_numbers().private_value.to_bytes(32, "big"))
    return private, public_key_b64(key)


if __name__ == "__main__":
    if sys.argv[1:] != ["gen"]:
        sys.exit("用法: python -m app.webpush gen")
    _private, _public = generate_keys()
    print(f"PUSH_VAPID_PRIVATE_KEY={_private}")
    print(f"# 公钥（由私钥推出，不用配，留着核对）: {_public}")
