# -*- coding: utf-8 -*-
"""Web Push 密码学（app/webpush.py）：RFC 8291 官方样例逐字节比对 + VAPID 签名验签。

为什么要有官方样例这条：加密错一个字节，推送服务照样回 201，手机上只是静悄悄不弹通知——
没有任何一端会报错。这条用例是唯一能在本机发现「密文不对」的地方。
"""
import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import webpush

# RFC 8291 第 5 节与附录 A
RFC_PLAINTEXT = b"When I grow up, I want to be a watermelon"
RFC_AS_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
RFC_UA_PRIVATE = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"
RFC_UA_PUBLIC = ("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcx"
                 "aOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4")
RFC_AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
RFC_SALT = "DGv6ra1nlYgDCS1FRnbzlw"
RFC_BODY = ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
            "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
            "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


def _h(key: bytes, data: bytes) -> bytes:
    m = hmac.HMAC(key, hashes.SHA256())
    m.update(data)
    return m.finalize()


def decrypt(body: bytes, ua_private: ec.EllipticCurvePrivateKey, auth: bytes) -> bytes:
    """接收端（浏览器）那一半，照 RFC 8291 3.4 节独立写一遍，不复用 webpush.encrypt 的中间量。"""
    salt, rs, idlen = body[:16], int.from_bytes(body[16:20], "big"), body[20]
    as_public = body[21:21 + idlen]
    assert rs == 4096 and idlen == 65
    ua_public = ua_private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    secret = ua_private.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = _h(_h(auth, secret), b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _h(salt, ikm)
    cek = _h(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _h(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    plain = AESGCM(cek).decrypt(nonce, body[21 + idlen:], None)
    assert plain.endswith(b"\x02")      # 单条记录的结束分隔符
    return plain[:-1]


def test_rfc8291_example_byte_for_byte():
    body = webpush.encrypt(
        RFC_PLAINTEXT, webpush.b64u_dec(RFC_UA_PUBLIC), webpush.b64u_dec(RFC_AUTH),
        as_private=webpush.load_private_key(RFC_AS_PRIVATE), salt=webpush.b64u_dec(RFC_SALT))
    assert webpush.b64u(body) == RFC_BODY


def test_rfc8291_example_decrypts_with_receiver_key():
    ua = webpush.load_private_key(RFC_UA_PRIVATE)
    assert decrypt(webpush.b64u_dec(RFC_BODY), ua, webpush.b64u_dec(RFC_AUTH)) == RFC_PLAINTEXT


def test_roundtrip_fresh_keys_and_chinese_payload():
    ua = ec.generate_private_key(ec.SECP256R1())
    p256dh = ua.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"0123456789abcdef"
    msg = json.dumps({"title": "尾盘 · STAGE2_WINDOW", "body": "新: 破下沿 NVDA · CSP×3"},
                     ensure_ascii=False).encode()
    a, b = webpush.encrypt(msg, p256dh, auth), webpush.encrypt(msg, p256dh, auth)
    assert decrypt(a, ua, auth) == msg and decrypt(b, ua, auth) == msg
    assert a != b       # 每条消息都换临时密钥和 salt
    assert len(a) == 86 + len(msg) + 1 + 16


@pytest.mark.parametrize("p256dh, auth", [
    (b"\x04" + b"\x01" * 63, b"x" * 16),        # 短了一个字节
    (b"\x02" + b"\x01" * 64, b"x" * 16),        # 压缩格式
    (b"\x04" + b"\x01" * 64, b"x" * 15),
    (b"\x04" + b"\x01" * 64, b"x" * 16),        # 长度对，但不在曲线上
])
def test_bad_subscription_keys_rejected(p256dh, auth):
    with pytest.raises(ValueError):
        webpush.encrypt(b"hi", p256dh, auth)


def test_oversized_payload_rejected():
    ua = ec.generate_private_key(ec.SECP256R1())
    p256dh = ua.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    with pytest.raises(ValueError):
        webpush.encrypt(b"x" * (webpush.MAX_PLAINTEXT + 1), p256dh, b"a" * 16)
    assert len(webpush.encrypt(b"x" * webpush.MAX_PLAINTEXT, p256dh, b"a" * 16)) <= 4096


def _b64json(part: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def test_vapid_authorization_verifies_and_claims():
    private, public = webpush.generate_keys()
    key = webpush.load_private_key(private)
    now = 1_800_000_000
    header = webpush.vapid_authorization(
        "https://web.push.apple.com/QGk3abc?x=1", key, "mailto:me@example.com", now=now)
    assert header.startswith("vapid t=")
    token, k = header[len("vapid t="):].split(", k=")
    assert k == public
    h, c, sig = token.split(".")
    assert _b64json(h) == {"typ": "JWT", "alg": "ES256"}
    claims = _b64json(c)
    assert claims == {"aud": "https://web.push.apple.com", "exp": now + 12 * 3600,
                      "sub": "mailto:me@example.com"}
    assert claims["exp"] - now <= 24 * 3600      # RFC 8292 上限
    raw = webpush.b64u_dec(sig)
    assert len(raw) == 64                         # JWS 的 r||s，不是 DER
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key.public_key().verify(der, f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))


def test_private_key_formats():
    private, public = webpush.generate_keys()
    key = webpush.load_private_key(private)
    assert webpush.public_key_b64(key) == public
    assert len(webpush.b64u_dec(public)) == 65
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    assert webpush.public_key_b64(webpush.load_private_key(pem)) == public
    # .env 文件里换行常被写成字面的 \n
    assert webpush.public_key_b64(webpush.load_private_key(pem.replace("\n", "\\n"))) == public
    with pytest.raises(ValueError):
        webpush.load_private_key("abc")
    rsa_pem = rsa.generate_private_key(65537, 2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    with pytest.raises(ValueError):
        webpush.load_private_key(rsa_pem)
    # 别的曲线（P-384）也不行：签名分量 48 字节，塞不进 VAPID 的 32 字节
    p384_pem = ec.generate_private_key(ec.SECP384R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    with pytest.raises(ValueError):
        webpush.load_private_key(p384_pem)
