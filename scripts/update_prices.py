"""Regenerates duckless/prices.json from the Cloud Billing Catalog API (list prices, USD).

Run before a release, never by users:

    uv run python scripts/update_prices.py --quota-project <project>

The catalog is public: any credentials work (ADC), no IAM role, but the quota project needs the
Cloud Billing API enabled (cloudbilling.googleapis.com). Prices are stored per hour: vCPU, GiB of
memory, GiB of local SSD, for the machine families DuckLess knows and for Cloud Run Jobs.
"""

import argparse
import json
import re
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

COMPUTE_ENGINE = "6F81-5844-456A"
CLOUD_RUN = "152E-C115-5142"
OUTPUT = Path(__file__).resolve().parent.parent / "duckless" / "prices.json"

HOURS_PER_MONTH = 730
GIB_PER_GB = 1024**3 / 1000**3  # a GB-hour price is cheaper per GB than per GiB

# Catalog labels of the families duckless.core.machine knows (predefined shapes, not custom ones).
FAMILY_LABELS = {
    "N1 Predefined": "n1",
    "N2": "n2",
    "N2D AMD": "n2d",
    "N4": "n4",
    "E2": "e2",
    "C3": "c3",
    "C3D": "c3d",
    "C4": "c4",
    "C4D": "c4d",
    "T2D AMD": "t2d",
}
_MACHINE_SKU = re.compile(r"^(?P<spot>Spot Preemptible )?(?P<label>.+?) Instance (?P<resource>Core|Ram) running in ")
# "SSD backed Local Storage" alone for a few US/EU regions, "... in Paris" for the others.
_LOCAL_SSD_SKU = re.compile(r"^SSD backed Local Storage(?P<spot> attached to Spot Preemptible VMs)?( in .+)?$")
_CLOUD_RUN_SKU = re.compile(r"^Jobs (?P<resource>CPU|Memory) in ")


# ---------- pure ----------


def unit_price(sku: Mapping[str, Any]) -> tuple[float, str]:
    """(price, usage unit) of the last tier: the paid one when a free tier comes first."""
    expression = sku["pricingInfo"][0]["pricingExpression"]
    price = expression["tieredRates"][-1]["unitPrice"]
    return int(price.get("units", 0)) + price.get("nanos", 0) / 1e9, expression["usageUnit"]


def per_hour(price: float, unit: str) -> float:
    """Price per hour of one vCPU or one GiB, whatever unit the catalog uses."""
    factors = {
        "h": 1.0,
        "s": 3600.0,
        "GiBy.h": 1.0,
        "GBy.h": GIB_PER_GB,
        "GiBy.s": 3600.0,
        "GiBy.mo": 1 / HOURS_PER_MONTH,
    }
    if unit not in factors:
        raise ValueError(f"unexpected usage unit {unit!r}")
    return price * factors[unit]


def machine_entries(skus: Iterable[Mapping[str, Any]]) -> Iterator[tuple[str, tuple[str, ...], float]]:
    """(region, key path, hourly price) of the on-demand and Spot vCPU / memory SKUs."""
    for sku in skus:
        match = _MACHINE_SKU.match(sku["description"])
        family = FAMILY_LABELS.get(match["label"]) if match else None
        if family is None:
            continue
        prefix = "spot_" if match["spot"] else ""
        key = f"{prefix}{'vcpu' if match['resource'] == 'Core' else 'gib'}"
        price = per_hour(*unit_price(sku))
        yield from ((region, ("vm", family, key), price) for region in sku["serviceRegions"])


def local_ssd_entries(skus: Iterable[Mapping[str, Any]]) -> Iterator[tuple[str, tuple[str, ...], float]]:
    for sku in skus:
        match = _LOCAL_SSD_SKU.match(sku["description"])
        if match:
            key = "spot_local_ssd_gib" if match["spot"] else "local_ssd_gib"
            price = per_hour(*unit_price(sku))
            yield from ((region, (key,), price) for region in sku["serviceRegions"])


def cloud_run_entries(skus: Iterable[Mapping[str, Any]]) -> Iterator[tuple[str, tuple[str, ...], float]]:
    for sku in skus:
        match = _CLOUD_RUN_SKU.match(sku["description"])
        if match:
            key = "vcpu" if match["resource"] == "CPU" else "gib"
            price = per_hour(*unit_price(sku))
            yield from ((region, ("cloud_run", key), price) for region in sku["serviceRegions"])


def nest(entries: Iterable[tuple[str, tuple[str, ...], float]]) -> dict[str, Any]:
    """{region: {...nested keys: price}}; two SKUs for the same key keep the higher price."""
    regions: dict[str, Any] = {}
    for region, path, price in entries:
        node = regions.setdefault(region, {})
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = round(max(price, node.get(path[-1], 0.0)), 9)
    return regions


def price_table(compute_skus: list[Mapping[str, Any]], run_skus: list[Mapping[str, Any]], as_of: str) -> dict:
    entries = [*machine_entries(compute_skus), *local_ssd_entries(compute_skus), *cloud_run_entries(run_skus)]
    regions = nest(entries)
    return {
        "as_of": as_of,
        "source": "Cloud Billing Catalog API, list prices in USD per hour (vCPU, GiB of memory or local SSD)",
        "regions": {region: regions[region] for region in sorted(regions)},
    }


# ---------- I/O ----------


def fetch_skus(session, service_id: str, quota_project: str) -> list[Mapping[str, Any]]:
    url = f"https://cloudbilling.googleapis.com/v1/services/{service_id}/skus"
    skus, token = [], ""
    while True:
        response = session.get(
            url,
            params={"pageSize": 5000, "currencyCode": "USD", **({"pageToken": token} if token else {})},
            headers={"x-goog-user-project": quota_project},
        )
        response.raise_for_status()
        page = response.json()
        skus += page.get("skus", [])
        token = page.get("nextPageToken")
        if not token:
            return skus


def main() -> None:
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quota-project", required=True, help="project billed for the API quota")
    args = parser.parse_args()

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(credentials)
    table = price_table(
        fetch_skus(session, COMPUTE_ENGINE, args.quota_project),
        fetch_skus(session, CLOUD_RUN, args.quota_project),
        datetime.now(UTC).date().isoformat(),
    )
    OUTPUT.write_text(json.dumps(table, indent=1, sort_keys=True) + "\n")
    print(f"{OUTPUT}: {len(table['regions'])} regions, as of {table['as_of']}")


if __name__ == "__main__":
    main()
