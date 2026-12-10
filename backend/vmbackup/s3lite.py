"""A small S3 client on the standard library alone (G1, offsite copies).

The agents carry no S3 library, and what an offsite upload needs is short: put an
object, upload one in parts in parallel (Backblaze's advice, and what the speed
test on ACME-VMWARE measured: one connection 249 Mbit/s, four 465), complete or
abort it, ask about one, list a prefix, and read one back. Requests are signed
with AWS Signature Version 4, which Backblaze B2's S3 API, IDrive e2 and AWS all
take. Object lock is asked for per object (``COMPLIANCE`` until a date), so a
copy cannot be deleted or overwritten before then by anyone, this key included.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import http.client
import ssl
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


class S3Error(Exception):
    def __init__(self, message: str, status: int = 0, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


def _sign(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def signing_key(secret: str, day: str, region: str, service: str = "s3") -> bytes:
    k = _sign(("AWS4" + secret).encode("utf-8"), day)
    k = _sign(k, region)
    k = _sign(k, service)
    return _sign(k, "aws4_request")


def _quote(value: str, safe: str = "-_.~") -> str:
    return urllib.parse.quote(value, safe=safe)


def canonical_query(params: Dict[str, str]) -> str:
    return "&".join(f"{_quote(k)}={_quote(str(v))}" for k, v in sorted(params.items()))


def authorization(*, method: str, host: str, path: str, params: Dict[str, str],
                  headers: Dict[str, str], payload_hash: str, access_key: str, secret: str,
                  region: str, moment: datetime, service: str = "s3") -> Dict[str, str]:
    """The headers that sign this request (``x-amz-date``, ``x-amz-content-sha256``,
    ``Authorization``), added to ``headers`` (whose names must be lower case)."""
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    day = moment.strftime("%Y%m%d")
    signed = dict(headers)
    signed["host"] = host
    signed["x-amz-date"] = amz_date
    signed["x-amz-content-sha256"] = payload_hash
    names = sorted(signed)
    canonical = "\n".join([
        method, _quote(path, safe="/-_.~"), canonical_query(params),
        "".join(f"{n}:{' '.join(str(signed[n]).split())}\n" for n in names),
        ";".join(names), payload_hash,
    ])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    signature = hmac.new(signing_key(secret, day, region, service), to_sign.encode("utf-8"),
                         hashlib.sha256).hexdigest()
    signed["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                               f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return signed


def region_of(endpoint: str) -> str:
    """``s3.us-east-005.backblazeb2.com`` -> ``us-east-005``; else ``us-east-1``."""
    host = urllib.parse.urlparse(endpoint).hostname or ""
    parts = host.split(".")
    if len(parts) >= 3 and parts[0] == "s3":
        return parts[1]
    return "us-east-1"


class S3:
    """One bucket at one endpoint (path-style requests)."""

    def __init__(self, endpoint: str, bucket: str, access_key: str, secret: str, *,
                 region: str = "", storage_class: str = "", timeout: float = 300.0, retries: int = 5,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        parsed = urllib.parse.urlparse(endpoint)
        if parsed.scheme != "https" or not parsed.hostname:
            raise S3Error(f"the endpoint must be https://host: {endpoint}")
        self.host = parsed.hostname
        self.port = parsed.port or 443
        self.bucket = bucket
        self.access_key = access_key
        self.secret = secret
        self.region = region or region_of(endpoint)
        #: Where new objects go (``x-amz-storage-class``); "" sends none: the store's own.
        self.storage_class = storage_class
        self.timeout = timeout
        self.retries = retries
        self.clock = clock
        self._context = ssl.create_default_context()

    # -- the one request ------------------------------------------------------

    def request(self, method: str, key: str = "", *, params: Optional[Dict[str, str]] = None,
                headers: Optional[Dict[str, str]] = None, body: bytes = b"",
                ok: Iterable[int] = (200,)) -> Tuple[int, Dict[str, str], bytes]:
        params = params or {}
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        path = f"/{self.bucket}" + (f"/{key}" if key else "")
        payload_hash = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256
        last: Optional[Exception] = None
        for attempt in range(self.retries):
            signed = authorization(method=method, host=self.host, path=path, params=params,
                                   headers=headers, payload_hash=payload_hash,
                                   access_key=self.access_key, secret=self.secret,
                                   region=self.region, moment=self.clock())
            url = _quote(path, safe="/-_.~") + (("?" + canonical_query(params)) if params else "")
            try:
                conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                   context=self._context)
                try:
                    conn.request(method, url, body=body or None, headers=signed)
                    response = conn.getresponse()
                    data = response.read()
                    got = {k.lower(): v for k, v in response.getheaders()}
                finally:
                    conn.close()
            except (OSError, http.client.HTTPException) as exc:
                last = exc
                time.sleep(min(30, 2 ** attempt))
                continue
            if response.status in ok:
                return response.status, got, data
            code, message = _error(data)
            # 5xx and throttling are worth another try; anything else is an answer.
            if response.status >= 500 or response.status == 429 or code in ("SlowDown", "RequestTimeout"):
                last = S3Error(f"{method} {key}: {response.status} {code} {message}", response.status, code)
                time.sleep(min(30, 2 ** attempt))
                continue
            raise S3Error(f"{method} {key}: {response.status} {code} {message}", response.status, code)
        raise S3Error(f"{method} {key}: gave up after {self.retries} tries: {last}")

    # -- what an upload needs ---------------------------------------------------

    @staticmethod
    def lock_headers(retain_until: Optional[datetime]) -> Dict[str, str]:
        if retain_until is None:
            return {}
        return {"x-amz-object-lock-mode": "COMPLIANCE",
                "x-amz-object-lock-retain-until-date": retain_until.strftime("%Y-%m-%dT%H:%M:%SZ")}

    def new_object_headers(self, retain_until: Optional[datetime]) -> Dict[str, str]:
        """What a new object is created with: its lock, and its storage class if one is set."""
        return {**self.lock_headers(retain_until),
                **({"x-amz-storage-class": self.storage_class} if self.storage_class else {})}

    def put(self, key: str, body: bytes, *, retain_until: Optional[datetime] = None,
            content_type: str = "application/octet-stream") -> str:
        headers = {"content-type": content_type, "content-md5": _b64md5(body),
                   **self.new_object_headers(retain_until)}
        _, got, _ = self.request("PUT", key, headers=headers, body=body)
        return got.get("etag", "").strip('"')

    def head(self, key: str) -> Optional[Dict[str, str]]:
        try:
            _, got, _ = self.request("HEAD", key)
        except S3Error as exc:
            if exc.status == 404:
                return None
            raise
        return got

    def get(self, key: str, *, byte_range: Optional[Tuple[int, int]] = None) -> bytes:
        headers = {"range": f"bytes={byte_range[0]}-{byte_range[1]}"} if byte_range else {}
        _, _, data = self.request("GET", key, headers=headers, ok=(200, 206))
        return data

    def download(self, key: str, out, *, size: Optional[int] = None, piece: int = 64 << 20) -> int:
        """Write an object to the file ``out`` in ranged pieces, never whole in memory;
        returns its size. ``size`` from a listing saves a HEAD."""
        if size is None:
            size = int((self.head(key) or {}).get("content-length") or -1)
            if size < 0:
                raise S3Error(f"GET {key}: no such object", 404, "NoSuchKey")
        for start in range(0, size, piece):
            end = min(size, start + piece) - 1
            data = self.get(key, byte_range=(start, end))
            if len(data) != end - start + 1:
                raise S3Error(f"GET {key}: {len(data)} bytes for the range {start}-{end}")
            out.write(data)
        return size

    def list(self, prefix: str) -> List[Dict[str, str]]:
        found, token = [], ""
        while True:
            params = {"list-type": "2", "prefix": prefix}
            if token:
                params["continuation-token"] = token
            _, _, data = self.request("GET", params=params)
            root = ET.fromstring(data)
            for item in root.iter(f"{_NS}Contents"):
                found.append({"key": item.findtext(f"{_NS}Key") or "",
                              "size": item.findtext(f"{_NS}Size") or "0",
                              "etag": (item.findtext(f"{_NS}ETag") or "").strip('"')})
            if (root.findtext(f"{_NS}IsTruncated") or "false") != "true":
                return found
            token = root.findtext(f"{_NS}NextContinuationToken") or ""

    def versions(self, prefix: str) -> List[Dict[str, str]]:
        """Every version of every object under ``prefix``, hidden ones (delete
        markers, and the versions under them) included: what the bucket bills
        for, which a plain listing does not show. ``modified`` is the upload time
        as the bucket gives it (ISO 8601, UTC)."""
        found: List[Dict[str, str]] = []
        markers: Dict[str, str] = {}
        while True:
            params = {"versions": "", "prefix": prefix}
            params.update(markers)
            _, _, data = self.request("GET", params=params)
            root = ET.fromstring(data)
            for tag, marker in (("Version", False), ("DeleteMarker", True)):
                for item in root.iter(f"{_NS}{tag}"):
                    found.append({"key": item.findtext(f"{_NS}Key") or "",
                                  "size": item.findtext(f"{_NS}Size") or "0",
                                  "modified": item.findtext(f"{_NS}LastModified") or "",
                                  "latest": item.findtext(f"{_NS}IsLatest") or "false",
                                  "delete_marker": "true" if marker else "false"})
            if (root.findtext(f"{_NS}IsTruncated") or "false") != "true":
                return found
            markers = {"key-marker": root.findtext(f"{_NS}NextKeyMarker") or ""}
            version = root.findtext(f"{_NS}NextVersionIdMarker") or ""
            if version:
                markers["version-id-marker"] = version

    def delete_versions(self, prefix: str) -> int:
        """Delete every version of every object under ``prefix`` (tests and maintenance
        only: an offsite key is given no delete right, and object lock refuses it)."""
        removed = 0
        while True:
            _, _, data = self.request("GET", params={"versions": "", "prefix": prefix})
            root = ET.fromstring(data)
            entries = list(root.iter(f"{_NS}Version")) + list(root.iter(f"{_NS}DeleteMarker"))
            if not entries:
                return removed
            for entry in entries:
                self.request("DELETE", entry.findtext(f"{_NS}Key") or "",
                             params={"versionId": entry.findtext(f"{_NS}VersionId") or ""}, ok=(200, 204))
                removed += 1

    def multipart(self, key: str, parts: Iterable[bytes], *, parallel: int = 4,
                  retain_until: Optional[datetime] = None,
                  on_part: Optional[Callable[[int, int], None]] = None) -> str:
        """Upload ``parts`` (each but the last at least 5 MiB) ``parallel`` at a time.

        Returns the multipart ETag the store reports, after checking it is the one
        these bytes make (MD5 of the parts' MD5s, ``-N``): what landed is what was
        sent. Any failure aborts the upload, so no half object is left behind.
        """
        _, _, data = self.request("POST", key, params={"uploads": ""},
                                  headers={"content-type": "application/octet-stream",
                                           **self.new_object_headers(retain_until)})
        upload_id = ET.fromstring(data).findtext(f"{_NS}UploadId") or ""
        if not upload_id:
            raise S3Error(f"POST {key}?uploads: no UploadId in {data[:200]!r}")
        done: Dict[int, Tuple[str, bytes]] = {}

        def send(number: int, body: bytes) -> Tuple[int, str, bytes]:
            digest = hashlib.md5(body, usedforsecurity=False).digest()
            _, got, _ = self.request("PUT", key, params={"partNumber": str(number), "uploadId": upload_id},
                                     headers={"content-md5": _b64(digest)}, body=body)
            return number, got.get("etag", "").strip('"'), digest

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
                pending = set()
                for number, body in enumerate(parts, start=1):
                    pending.add(pool.submit(send, number, body))
                    # A bounded window: never more than 2 x parallel parts in memory.
                    while len(pending) >= 2 * max(1, parallel):
                        finished, pending = concurrent.futures.wait(
                            pending, return_when=concurrent.futures.FIRST_COMPLETED)
                        for future in finished:
                            n, etag, digest = future.result()
                            done[n] = (etag, digest)
                            if on_part:
                                on_part(n, len(done))
                for future in concurrent.futures.as_completed(pending):
                    n, etag, digest = future.result()
                    done[n] = (etag, digest)
                    if on_part:
                        on_part(n, len(done))
            if not done:
                raise S3Error(f"{key}: nothing to upload")
            body = ("<CompleteMultipartUpload>" + "".join(
                f"<Part><PartNumber>{n}</PartNumber><ETag>\"{done[n][0]}\"</ETag></Part>"
                for n in sorted(done)) + "</CompleteMultipartUpload>").encode("utf-8")
            _, _, data = self.request("POST", key, params={"uploadId": upload_id},
                                      headers={"content-type": "application/xml"}, body=body)
            etag = (ET.fromstring(data).findtext(f"{_NS}ETag") or "").strip('"')
            expected = hashlib.md5(b"".join(done[n][1] for n in sorted(done)), usedforsecurity=False).hexdigest() + f"-{len(done)}"
            if etag and etag != expected:
                raise S3Error(f"{key}: the store reports ETag {etag}, these parts make {expected}")
            return etag or expected
        except BaseException:
            try:
                self.request("DELETE", key, params={"uploadId": upload_id}, ok=(200, 204, 404))
            except Exception:  # noqa: BLE001 - the upload's own error is the one to report
                pass
            raise


def _b64(data: bytes) -> str:
    import base64  # noqa: PLC0415

    return base64.b64encode(data).decode("ascii")


def _b64md5(body: bytes) -> str:
    return _b64(hashlib.md5(body, usedforsecurity=False).digest())


def _error(data: bytes) -> Tuple[str, str]:
    try:
        root = ET.fromstring(data)
        return root.findtext("Code") or "", root.findtext("Message") or ""
    except ET.ParseError:
        return "", data[:200].decode("utf-8", "replace")


__all__ = ["EMPTY_SHA256", "S3", "S3Error", "authorization", "canonical_query", "region_of",
           "signing_key"]
