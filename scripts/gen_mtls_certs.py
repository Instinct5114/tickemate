#!/usr/bin/env python3
"""生成 mTLS 双向认证证书（本地/演示用自签 CA + server + client）。

用法：
    python scripts/gen_mtls_certs.py [--out deploy/gateway/certs] [--force]

产物：
    ca.crt / ca.key          自签根 CA（服务端与客户端共同信任）
    server.crt / server.key  网关 TLS 服务端证书（SAN: localhost, 127.0.0.1）
    client.crt / client.key  客户端身份证书（CN=tickemate-admin, EKU=clientAuth）
    client.p12               可导入 Windows 证书-store 的浏览器客户端证书（密码 changeit）

优先调用 openssl；无 openssl 时回退 cryptography（若已安装）。
私钥权限 0600；证书目录在 .gitignore 中忽略，绝不入库。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CA_SUBJ = "/CN=Tickemate Dev CA/O=Tickemate"
SERVER_SUBJ = "/CN=localhost/O=Tickemate Gateway"
CLIENT_SUBJ = "/CN=tickemate-admin/O=Tickemate Client"
P12_PASS = "changeit"  # 仅本地演示证书，生产请用 KMS / 企业 CA 签发


def _run(cmd: list[str]) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"openssl 失败：{' '.join(cmd)}\n{r.stderr[-800:]}")


def _gen_openssl(out: Path) -> None:
    def req(args: list[str]) -> None:
        _run(["openssl", *args])

    req(["req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(out / "ca.key"), "-out", str(out / "ca.crt"),
         "-days", "3650", "-subj", CA_SUBJ])
    req(["req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(out / "server.key"), "-out", str(out / "server.csr"),
         "-subj", SERVER_SUBJ])
    (out / "server.ext").write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:localhost,IP:127.0.0.1\n", encoding="utf-8")
    req(["x509", "-req", "-in", str(out / "server.csr"),
         "-CA", str(out / "ca.crt"), "-CAkey", str(out / "ca.key"),
         "-CAcreateserial", "-out", str(out / "server.crt"),
         "-days", "825", "-extfile", str(out / "server.ext")])
    req(["req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(out / "client.key"), "-out", str(out / "client.csr"),
         "-subj", CLIENT_SUBJ])
    (out / "client.ext").write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature\n"
        "extendedKeyUsage=clientAuth\n", encoding="utf-8")
    req(["x509", "-req", "-in", str(out / "client.csr"),
         "-CA", str(out / "ca.crt"), "-CAkey", str(out / "ca.key"),
         "-CAcreateserial", "-out", str(out / "client.crt"),
         "-days", "825", "-extfile", str(out / "client.ext")])
    req(["pkcs12", "-export", "-out", str(out / "client.p12"),
         "-inkey", str(out / "client.key"), "-in", str(out / "client.crt"),
         "-certfile", str(out / "ca.crt"), "-passout", f"pass:{P12_PASS}"])
    for tmp in ("server.csr", "server.ext", "client.csr", "client.ext", "ca.srl"):
        (out / tmp).unlink(missing_ok=True)


def _gen_cryptography(out: Path) -> None:
    import datetime as dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = dt.datetime.now(dt.timezone.utc)
    def name(cn: str, o: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn),
                          x509.NameAttribute(NameOID.ORGANIZATION_NAME, o)])

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_cert = (x509.CertificateBuilder()
               .subject_name(name("Tickemate Dev CA", "Tickemate"))
               .issuer_name(name("Tickemate Dev CA", "Tickemate"))
               .public_key(ca_key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - dt.timedelta(minutes=1))
               .not_valid_after(now + dt.timedelta(days=3650))
               .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
               .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                            key_encipherment=False, data_encipherment=False,
                                            key_agreement=False, key_cert_sign=True,
                                            crl_sign=True, encipher_only=False,
                                            decipher_only=False), critical=True)
               .sign(ca_key, hashes.SHA256()))

    def issue(cn: str, o: str, eku, san=None, days: int = 825):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        b = (x509.CertificateBuilder()
             .subject_name(name(cn, o))
             .issuer_name(ca_cert.subject)
             .public_key(key.public_key())
             .serial_number(x509.random_serial_number())
             .not_valid_before(now - dt.timedelta(minutes=1))
             .not_valid_after(now + dt.timedelta(days=days))
             .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
             .add_extension(x509.ExtendedKeyUsage([eku]), critical=False))
        if san:
            b = b.add_extension(san, critical=False)
        return key, b.sign(ca_key, hashes.SHA256())

    srv_key, srv_cert = issue(
        "localhost", "Tickemate Gateway", ExtendedKeyUsageOID.SERVER_AUTH,
        x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                     x509.IPAddress(__import__("ipaddress").ip_address("127.0.0.1"))]))
    cli_key, cli_cert = issue(
        "tickemate-admin", "Tickemate Client", ExtendedKeyUsageOID.CLIENT_AUTH)

    for fname, obj in (("ca.key", ca_key), ("server.key", srv_key), ("client.key", cli_key)):
        (out / fname).write_bytes(obj.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
    for fname, obj in (("ca.crt", ca_cert), ("server.crt", srv_cert), ("client.crt", cli_cert)):
        (out / fname).write_bytes(obj.public_bytes(serialization.Encoding.PEM))
    print("提示：未检测到 openssl，已跳过 client.p12；Windows 浏览器请用 openssl 另导出 PKCS#12。")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "deploy/gateway/certs"))
    ap.add_argument("--force", action="store_true", help="覆盖已有证书")
    args = ap.parse_args()
    out = Path(args.out).resolve()
    required = ["ca.crt", "ca.key", "server.crt", "server.key", "client.crt", "client.key"]
    if out.exists() and not args.force and all((out / f).is_file() for f in required):
        print(f"证书已存在：{out}（--force 可重新生成）")
        return 0
    out.mkdir(parents=True, exist_ok=True)
    if shutil.which("openssl"):
        _gen_openssl(out)
    else:
        try:
            _gen_cryptography(out)
        except ImportError as e:
            print("需要 openssl 或 cryptography 才能生成证书", file=sys.stderr)
            raise SystemExit(1) from e
    for f in ("ca.key", "server.key", "client.key"):
        p = out / f
        if os.name != "nt":
            os.chmod(p, 0o600)
    print(f"mTLS 证书已生成：{out}")
    print(f"  服务端：server.crt / server.key（SAN: localhost, 127.0.0.1）")
    print(f"  客户端：client.crt / client.key" +
          (" / client.p12（密码 changeit）" if (out / "client.p12").is_file() else ""))
    print("  Nginx 与内置网关均使用 ca.crt 校验客户端证书。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
