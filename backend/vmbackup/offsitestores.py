"""Every kind of offsite store, declared once (TODO P39), as the kinds of site are
(vmbackup.sitekinds).

The offsite copy speaks plain S3 (vmbackup.s3lite: Signature Version 4, multipart,
per-object COMPLIANCE lock, versioned listings), so one code copies to any store
that has those. What differs between stores is small, and is declared here: how
to tell the store from its endpoint, which region a request is signed for, which
storage classes a copy may be put in, and how long each class bills at least.

The manager picks the store from ``offsite.endpoint`` (or ``offsite.store``),
resolves the region (``offsite.region`` wins), checks ``offsite.storage_class``
against the store and against how long a copy lives, and sends the agent the
region and class only when they are not what the endpoint already says - so an
agent older than this still takes a B2 job unchanged. Standard library only: the
agents and the desks import it too.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Dict, Tuple

#: A region as S3 signs it: ``us-east-005``, ``eu-west-1``.
REGION = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


@dataclass(frozen=True)
class OffsiteStore:
    #: ``offsite.store`` names it.
    name: str
    #: In words.
    title: str
    #: Endpoint host names ending in one of these are this store.
    hosts: Tuple[str, ...] = ()
    #: Where the region sits in a host name: a pattern whose first group is it.
    region_in_host: str = ""
    #: The region when neither ``offsite.region`` nor the host names one; "" means
    #: the store needs one named (AWS's global endpoint signs for no region).
    default_region: str = "us-east-1"
    #: The storage classes a copy may be put in, each with the days it is billed
    #: at least (0: none). Empty: the store has one class, and none is sent.
    storage_classes: Dict[str, int] = field(default_factory=dict)
    #: Classes that cannot be read without a separate restore request first, which
    #: the restore does not make: refused, by name.
    unreadable_classes: Tuple[str, ...] = ()
    #: Proved against a real bucket (docs/OFFSITE.md); the others are built for.
    proved: bool = False

    def region(self, endpoint: str, given: str = "") -> str:
        """The region a request to ``endpoint`` is signed for, or "" when it must be named."""
        if given:
            return given
        host = urllib.parse.urlparse(endpoint).hostname or ""
        found = re.match(self.region_in_host, host) if self.region_in_host else None
        return found.group(1) if found else self.default_region


STORES: Tuple[OffsiteStore, ...] = (
    OffsiteStore("b2", "Backblaze B2", hosts=(".backblazeb2.com",),
                 region_in_host=r"^s3\.([a-z0-9-]+)\.backblazeb2\.com$", proved=True),
    OffsiteStore("aws", "Amazon S3", hosts=(".amazonaws.com",),
                 # s3.eu-west-1.amazonaws.com, s3.dualstack.eu-west-1.amazonaws.com
                 region_in_host=r"^s3\.(?:dualstack\.)?([a-z0-9-]+)\.amazonaws\.com$", default_region="",
                 storage_classes={"STANDARD": 0, "STANDARD_IA": 30, "GLACIER_IR": 90, "INTELLIGENT_TIERING": 0},
                 unreadable_classes=("GLACIER", "DEEP_ARCHIVE")),
    # Any other S3 store (IDrive e2, Wasabi, MinIO...): s3.<region>.<domain> or the default.
    OffsiteStore("s3", "an S3-compatible store", region_in_host=r"^s3\.([a-z0-9-]+)\.[a-z0-9.-]+$"),
)

BY_NAME: Dict[str, OffsiteStore] = {store.name: store for store in STORES}


def store_for(endpoint: str, named: str = "") -> OffsiteStore:
    """The store ``offsite.store`` names, else the one the endpoint's host belongs to,
    else a plain S3-compatible one."""
    if named:
        found = BY_NAME.get(str(named).strip().lower())
        if found is None:
            raise ValueError(f"offsite.store '{named}' is not one of {', '.join(BY_NAME)}")
        return found
    host = (urllib.parse.urlparse(endpoint).hostname or "").lower()
    for store in STORES:
        if any(host.endswith(suffix) for suffix in store.hosts):
            return store
    return BY_NAME["s3"]


def settings(section: Dict[str, object], *, expire_days: int) -> Dict[str, str]:
    """What an offsite job adds for its store: ``region`` and ``storage_class``, each
    only when the agent could not know it from the endpoint. Raises ValueError, in
    words, for a region missing or malformed, or a class the store has not, cannot
    read back, or bills longer than a copy lives (``expire_days``)."""
    endpoint = str(section.get("endpoint") or "")
    store = store_for(endpoint, str(section.get("store") or ""))
    given = str(section.get("region") or "").strip()
    if given and not REGION.match(given):
        raise ValueError(f"offsite.region '{given}' is not a region name (like eu-west-1)")
    region = store.region(endpoint, given)
    if not region:
        raise ValueError(f"{store.title} needs a region: give offsite.region, or a regional endpoint "
                         "(https://s3.<region>.amazonaws.com)")
    added: Dict[str, str] = {}
    # What an agent works out by itself (vmbackup.s3lite.region_of); anything else is sent.
    from .s3lite import region_of  # noqa: PLC0415

    if region != region_of(endpoint):
        added["region"] = region
    wanted = str(section.get("storage_class") or "").strip().upper()
    if wanted:
        added["storage_class"] = storage_class(store, wanted, expire_days=expire_days)
    return added


def storage_class(store: OffsiteStore, wanted: str, *, expire_days: int) -> str:
    """``wanted`` if a copy may be put there, else ValueError saying why not."""
    if wanted in store.unreadable_classes:
        raise ValueError(f"offsite.storage_class {wanted}: a copy there cannot be read back without a "
                         "restore request first, which the restore does not make")
    if wanted not in store.storage_classes:
        offered = ", ".join(store.storage_classes) or "none: it has one"
        raise ValueError(f"offsite.storage_class {wanted}: {store.title} offers {offered}")
    minimum = store.storage_classes[wanted]
    if minimum > expire_days:
        raise ValueError(f"offsite.storage_class {wanted} is billed for at least {minimum} days, "
                         f"and a copy lives {expire_days} (offsite.expire_days): pay for days nobody keeps")
    return wanted


__all__ = ["BY_NAME", "OffsiteStore", "REGION", "STORES", "settings", "storage_class", "store_for"]
