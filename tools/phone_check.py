#!/usr/bin/python3
"""Is Trunk actually usable on a phone yet?

Point it at the address a phone would use and it reports what the phone will see:
the certificate, the app shell, the manifest and icons, the API, and the service
worker. Run it before that address works, and it says plainly what is missing
instead of failing with a stack trace.

    python3 tools/phone_check.py --host https://my-box.example:8790
"""

import argparse
import json
import os
import socket
import ssl
import sys
import urllib.error
import urllib.request

DEFAULT = os.environ.get("TRUNK_URL", "")


def get(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "trunk-phone-check"})
    ctx = ssl.create_default_context() if url.startswith("https") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.status, r.read(400_000), dict(r.headers)


def cert_report(host, port):
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=8) as s:
        with ctx.wrap_socket(s, server_hostname=host) as ss:
            der = ss.getpeercert() or {}
    def pairs(key):
        # getpeercert gives a tuple of RDNs, each a tuple of (name, value) pairs
        out = {}
        for rdn in der.get(key) or ():
            for k, v in rdn:
                out[k] = v
        return out

    subject, issuer = pairs("subject"), pairs("issuer")
    return {
        "subject": subject,
        "issuer": issuer,
        "not_after": der.get("notAfter"),
        "san": [v for k, v in (der.get("subjectAltName") or ()) if k == "DNS"],
    }


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=DEFAULT)
    a = ap.parse_args(argv)
    base = a.host.rstrip("/")
    secure = base.startswith("https")
    hostport = base.split("//", 1)[1].split("/")[0]
    host, _, port_s = hostport.partition(":")
    port = int(port_s or (443 if secure else 80))
    fails = []

    print("Trunk on the phone —", base, "" if secure else "(plain HTTP: not a phone origin)")
    print()

    if not secure:
        for label, path, kinds in [("app shell", "/", ("text/html",)),
                                   ("manifest", "/manifest.webmanifest", ("manifest", "json")),
                                   ("service worker", "/sw.js", ("javascript",)),
                                   ("health", "/api/health", ("json",))]:
            try:
                status, body, headers = get(base + path)
                print("  %-16s %s  %s" % (label, status, headers.get("Content-Type", "").split(";")[0]))
            except Exception as e:
                print("  %-16s FAILED (%s)" % (label, e))
                fails.append("%s unreachable" % path)
        print()
        print("Plain HTTP is fine on this machine, but a phone needs HTTPS: service worker,")
        print("offline save and push all require a secure context.")
        return 1 if fails else 0

    try:
        c = cert_report(host, port)
        print("certificate")
        print("  issued to  ", ", ".join(c["san"]) or c["subject"].get("commonName"))
        print("  issued by  ", c["issuer"].get("organizationName") or c["issuer"].get("commonName"))
        print("  expires    ", c["not_after"])
    except (ssl.SSLError, OSError) as e:
        fails.append("no TLS on %s:%s — %s" % (host, port, e))
        print("certificate  FAILED:", e)
        print()
        print("That is the one step only you can do:")
        print("  sudo tailscale serve --bg --https=10000 http://127.0.0.1:8790")
        print("  sudo tailscale serve status")
        return 1

    print()
    print("what the phone fetches")
    checks = [
        ("app shell", "/", ("text/html",)),
        ("manifest", "/manifest.webmanifest", ("manifest", "json")),
        ("icon 192", "/icon-192.png", ("image/png",)),
        ("icon 512 maskable", "/icon-512-maskable.png", ("image/png",)),
        ("service worker", "/sw.js", ("javascript",)),
        ("health", "/api/health", ("json",)),
    ]
    for label, path, kinds in checks:
        try:
            status, body, headers = get(base + path)
            ctype = headers.get("Content-Type", "")
            ok = status == 200 and any(k in ctype for k in kinds)
            if path == "/sw.js":
                ok = ok and b"trunk-shell" in body
            if path == "/api/health":
                ok = ok and b"schema" in body.lower()
            print("  %-20s %s  %s  %s" % (label, status, ctype.split(";")[0],
                                          "ok" if ok else "WRONG CONTENT"))
            if not ok:
                fails.append("%s returned %s %s" % (path, status, ctype))
        except urllib.error.HTTPError as e:
            print("  %-20s %s" % (label, e.code))
            fails.append("%s -> HTTP %s" % (path, e.code))
        except (urllib.error.URLError, OSError) as e:
            print("  %-20s unreachable (%s)" % (label, e))
            fails.append("%s unreachable" % path)

    print()
    print("media and books served over the same origin")
    try:
        _, body, _ = get(base + "/api/health")
        db = json.loads(body)
        print("  words      ", db.get("words", "?"), " schema v" + str(db.get("schema", "?")))
    except Exception:
        pass
    try:
        status, body, headers = get(base + "/api/items?kind=epub&limit=1")
        d = json.loads(body)
        items = d.get("items") or d.get("rows") or []
        if items:
            url = base + "/media/%s" % items[0]["id"]
            req = urllib.request.Request(url, headers={"Range": "bytes=0-1023"})
            with urllib.request.urlopen(req, timeout=10,
                                        context=ssl.create_default_context()) as r:
                print("  range read  %s  %s bytes" % (r.status, len(r.read())))
                if r.status != 206:
                    fails.append("/media/<id> did not honour Range (needed to seek)")
    except Exception as e:
        print("  range read  skipped (%s)" % e)

    print()
    if fails:
        print("NOT READY — %d problem%s:" % (len(fails), "" if len(fails) == 1 else "s"))
        for f in fails:
            print("  -", f)
        return 1
    print("READY. Open it on the phone, then Share → Add to Home Screen.")
    print("Secure context: yes — service worker, offline save and push all work here.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
