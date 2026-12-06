"""Web Push (RFC 8030) with VAPID (RFC 8292) and aes128gcm (RFC 8291).

No third-party push library is installed on this box and none is needed: the
two primitives involved — ECDH on P-256 and HKDF/AES-128-GCM — are in
`cryptography`, which is already here. The whole protocol is:
`tools/webpush.py --selftest` proves the encryption and signing round-trip.
"""

import base64
import json
import os
import secrets
import struct
import time

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VAPID_FILE = os.environ.get(
    "TRUNK_VAPID", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "data", "vapid.json"))
RECORD_SIZE = 4096


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


# ---------------------------------------------------------------- keys

def load_or_make_vapid() -> dict:
    """The app's own signing key. Created once, owner-read-only, never leaves the box."""
    if os.path.exists(VAPID_FILE):
        with open(VAPID_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    key = ec.generate_private_key(ec.SECP256R1())
    raw_priv = key.private_numbers().private_value.to_bytes(32, "big")
    raw_pub = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    data = {"private": b64u(raw_priv), "public": b64u(raw_pub), "created": int(time.time())}
    os.makedirs(os.path.dirname(VAPID_FILE), exist_ok=True)
    tmp = VAPID_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, VAPID_FILE)
    return data


def _vapid_key(vapid: dict):
    priv = ec.derive_private_key(int.from_bytes(unb64u(vapid["private"]), "big"), ec.SECP256R1())
    return priv


# ---------------------------------------------------------------- VAPID JWT

def _b64u_json(obj) -> bytes:
    return b64u(json.dumps(obj, separators=(",", ":")).encode()).encode()


def vapid_headers(endpoint: str, vapid: dict, subject: str, ttl: int = 12 * 3600) -> dict:
    """`aud` must be the push service origin, not the full endpoint."""
    parts = endpoint.split("/")
    aud = parts[0] + "//" + parts[2]
    header = _b64u_json({"typ": "JWT", "alg": "ES256"})
    claims = _b64u_json({"aud": aud, "exp": int(time.time()) + ttl, "sub": subject})
    signing_input = header + b"." + claims
    der = _vapid_key(vapid).sign(signing_input, ec.ECDSA(hashes.SHA256()))
    # JWS wants raw R||S, DER is what cryptography hands back
    raw_sig = _der_to_raw(der)                      # JWS wants R||S, not DER
    jwt = (signing_input + b"." + b64u(raw_sig).encode()).decode()
    return {
        "Authorization": "vapid t=%s, k=%s" % (jwt, vapid["public"]),
        "TTL": str(ttl),
    }


def _der_to_raw(der: bytes):
    # SEQUENCE { INTEGER r, INTEGER s } — fixed 32-byte big-endian each
    def read_int(buf, i):
        assert buf[i] == 0x02, "expected INTEGER"
        ln = buf[i + 1]
        val = buf[i + 2:i + 2 + ln].lstrip(b"\x00")
        return int.from_bytes(val, "big"), i + 2 + ln
    assert der[0] == 0x30
    i = 2
    r, i = read_int(der, i)
    s, i = read_int(der, i)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


# ---------------------------------------------------------------- encryption

def encrypt(payload: bytes, p256dh: str, auth: str) -> bytes:
    """aes128gcm body: salt(16) | rs(4) | idlen(1) | as_public(65) | ciphertext."""
    ua_public = unb64u(p256dh)
    auth_secret = unb64u(auth)
    if len(ua_public) != 65 or ua_public[0] != 0x04:
        raise ValueError("p256dh must be a 65-byte uncompressed point")
    if len(auth_secret) != 16:
        raise ValueError("auth secret must be 16 bytes")

    eph = ec.generate_private_key(ec.SECP256R1())
    as_public = eph.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = eph.exchange(ec.ECDH(), ua_key)

    # RFC 8291 §3.3/§3.4: ikm = HKDF(auth_secret, ecdh, "WebPush: info" || ua || as)
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=auth_secret,
               info=b"WebPush: info\x00" + ua_public + as_public).derive(ecdh_secret)
    salt = secrets.token_bytes(16)
    prk = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=b"").derive(ikm)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=None,
               info=b"Content-Encoding: aes128gcm\x00").derive(prk)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=None,
                 info=b"Content-Encoding: nonce\x00").derive(prk)

    # 0x02 marks the final record (padding delimiter), so no length prefix is needed
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + struct.pack("!IB", RECORD_SIZE, len(as_public)) + as_public + ciphertext


def decrypt(body: bytes, ua_private: ec.EllipticCurvePrivateKey, auth: str) -> bytes:
    """Only used by --selftest: the receiving side of the same record."""
    salt, rs, idlen = body[:16], struct.unpack("!I", body[16:20])[0], body[20]
    as_public = body[21:21 + idlen]
    ciphertext = body[21 + idlen:]
    ua_public = ua_private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    eph_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public)
    ecdh_secret = ua_private.exchange(ec.ECDH(), eph_key)
    auth_secret = unb64u(auth)
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=auth_secret,
               info=b"WebPush: info\x00" + ua_public + as_public).derive(ecdh_secret)
    prk = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=b"").derive(ikm)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=None,
               info=b"Content-Encoding: aes128gcm\x00").derive(prk)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=None,
                 info=b"Content-Encoding: nonce\x00").derive(prk)
    return AESGCM(cek).decrypt(nonce, ciphertext, None).rstrip(b"\x02")


# ---------------------------------------------------------------- send

def send(subscription: dict, payload, vapid: dict, subject: str, timeout: int = 10) -> dict:
    """POST one notification. Returns {ok, status, body} — never raises on a push failure."""
    endpoint = subscription["endpoint"]
    keys = subscription.get("keys") or {}
    data = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload).encode()
    body = encrypt(data, keys["p256dh"], keys["auth"])
    headers = vapid_headers(endpoint, vapid, subject)
    headers.update({
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "Urgency": "normal",
    })
    try:
        r = requests.post(endpoint, data=body, headers=headers, timeout=timeout)
        return {"ok": r.status_code in (200, 201, 202), "status": r.status_code,
                "body": (r.text or "")[:200]}
    except Exception as exc:                       # noqa: BLE001 — a dead endpoint is data, not a crash
        return {"ok": False, "status": 0, "body": str(exc)[:200]}


# ---------------------------------------------------------------- selftest

def _selftest():
    vapid = load_or_make_vapid()
    # 1. the app key is a valid P-256 pair
    pub = vapid["public"]
    assert len(unb64u(pub)) == 65 and unb64u(pub)[0] == 4, "bad vapid public key"

    # 2. VAPID JWT verifies against the published key
    endpoint = "https://fcm.googleapis.com/fcm/send/abc123"
    hdrs = vapid_headers(endpoint, vapid, os.environ.get("TRUNK_NUDGE_SUBJECT", ""))
    jwt = hdrs["Authorization"].split("t=")[1].split(",")[0].strip()
    h, c, sig = jwt.split(".")
    signing_input = (h + "." + c).encode()
    raw_sig = unb64u(sig)
    der = _raw_to_der(raw_sig)
    ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), unb64u(pub)).verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
    claims = json.loads(unb64u(c))
    assert claims["aud"] == "https://fcm.googleapis.com", claims["aud"]

    # 3. payload round-trips through the browser-side decryption
    ua = ec.generate_private_key(ec.SECP256R1())
    ua_pub = ua.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = secrets.token_bytes(16)
    sub = {"endpoint": endpoint,
           "keys": {"p256dh": b64u(ua_pub), "auth": b64u(auth)}}
    message = {"title": "14 cards due", "body": "10 new words, 4 to review"}
    body = encrypt(json.dumps(message).encode(), sub["keys"]["p256dh"], sub["keys"]["auth"])
    assert decrypt(body, ua, sub["keys"]["auth"]).decode() == json.dumps(message)
    print("vapid public :", pub)
    print("jwt aud      :", claims["aud"])
    print("record       :", len(body), "bytes, ciphertext", len(body) - 86)
    print("round-trip   : ok")


def _raw_to_der(raw: bytes) -> bytes:
    r, s = raw[:32], raw[32:]
    def enc(b):
        b = b.lstrip(b"\x00") or b"\x00"
        if b[0] & 0x80:
            b = b"\x00" + b
        return b"\x02" + bytes([len(b)]) + b
    body = enc(r) + enc(s)
    return b"\x30" + bytes([len(body)]) + body


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        _selftest()
    elif "--key" in sys.argv:
        print(json.dumps(load_or_make_vapid(), indent=2))
    else:
        print(__doc__)
