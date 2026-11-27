#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""
ah_sync.py - pulls WoW: Forever auction house data from the Battle.net API and
writes it into the LiveAHPrices addon as Data/PriceData.lua.

WoW addons cannot make network requests, so this script is the bridge: it
fetches the latest auction snapshot, boils it down to one price row per item,
and writes a Lua file the addon loads at login or /reload.

No third-party dependencies (stdlib only). Run it with uv.

Settings come from environment variables, or from a `.env` file in the addon
folder (copy .env.example). Real environment variables win over .env:
    BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET   (https://develop.battle.net)
    BLIZZARD_REGION   us | eu | kr | tw          (default us)
    LIVEAH_RULESET    ruleset id                 (default 2)
    LIVEAH_HOUSE      auction house id(s), comma-separated; first is the addon default

Examples (from the addon folder):
    uv run companion/ah_sync.py houses
    uv run companion/ah_sync.py price 2447
    uv run companion/ah_sync.py sync              # writes Data/PriceData.lua
    uv run companion/ah_sync.py sync --watch      # keep running, rewrite on each new snapshot

Forever API notes (unofficial, observed Nov 2026 - may change):
  * Namespaces are {static,dynamic,profile}-forever-{region}.
  * There are no realms/connected realms; "rulesets" replace them:
        /data/wow/ruleset/index
        /data/wow/ruleset/{id}/auctions/            <- trailing slash REQUIRED
        /data/wow/ruleset/{id}/auctions/{houseId}
        /data/wow/ruleset/{id}/auctions/{houseId}/commodities
  * Every ruleset currently returns the same houses, so the ruleset id mostly
    just has to be valid.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import math
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable

TOKEN_URL = "https://oauth.battle.net/token"
API_HOST = "https://{region}.api.blizzard.com"
GAME = "forever"
MARKET_FRACTION = 0.15  # "market" = avg unit price of the cheapest 15% of listed units


ADDON_DIR = Path(__file__).resolve().parent.parent


class ApiError(RuntimeError):
    pass


def load_dotenv(path: Path) -> None:
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes. Never overrides real env vars."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and value:
            os.environ.setdefault(key, value)


# --------------------------------------------------------------------------- API client


class BlizzardClient:
    def __init__(self, client_id: str, client_secret: str, region: str = "us",
                 locale: str = "en_US", timeout: int = 120):
        self.client_id = client_id
        self.client_secret = client_secret
        self.region = region.lower()
        self.locale = locale
        self.timeout = timeout
        self._token: str | None = None
        self._token_expiry = 0.0

    def _access_token(self, force: bool = False) -> str:
        if not force and self._token and time.time() < self._token_expiry - 60:
            return self._token
        creds = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        req = urllib.request.Request(
            TOKEN_URL,
            data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
            headers={"Authorization": f"Basic {creds}",
                     "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                payload = json.load(r)
        except urllib.error.HTTPError as e:
            raise ApiError(f"OAuth failed ({e.code}): check BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET") from e
        self._token = payload["access_token"]
        self._token_expiry = time.time() + float(payload.get("expires_in", 3600))
        return self._token

    def get(self, path: str, kind: str = "dynamic", if_modified_since: str | None = None,
            _retried: bool = False) -> tuple[Any | None, str | None]:
        """GET a Game Data path. Returns (json, Last-Modified). json is None on 304."""
        qs = urllib.parse.urlencode({"namespace": f"{kind}-{GAME}-{self.region}", "locale": self.locale})
        url = f"{API_HOST.format(region=self.region)}{path}?{qs}"
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept-Encoding": "gzip"}
        if if_modified_since:
            headers["If-Modified-Since"] = if_modified_since
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw), r.headers.get("Last-Modified")
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return None, if_modified_since
            if e.code == 401 and not _retried:
                self._access_token(force=True)
                return self.get(path, kind, if_modified_since, _retried=True)
            body = e.read()[:300].decode("utf-8", "replace")
            raise ApiError(f"HTTP {e.code} for {path}: {body}") from e

    # Forever endpoints -------------------------------------------------------

    def rulesets(self) -> Any:
        return self.get("/data/wow/ruleset/index")[0]

    def houses(self, ruleset: int) -> list[dict]:
        data, _ = self.get(f"/data/wow/ruleset/{ruleset}/auctions/")  # trailing slash is required
        return list((data or {}).get("auctions", []))

    def house(self, ruleset: int, house_id: int, if_modified_since: str | None = None):
        return self.get(f"/data/wow/ruleset/{ruleset}/auctions/{house_id}", if_modified_since=if_modified_since)

    def commodities(self, ruleset: int, house_id: int) -> list[dict]:
        try:
            data, _ = self.get(f"/data/wow/ruleset/{ruleset}/auctions/{house_id}/commodities")
        except ApiError as e:
            if "HTTP 404" in str(e):
                return []
            raise
        return list((data or {}).get("auctions", []))


# --------------------------------------------------------------------------- aggregation


@dataclass
class ItemPrice:
    min: int        # cheapest unit price (copper)
    market: int     # avg unit price across the cheapest MARKET_FRACTION of units (copper)
    quantity: int   # total units listed
    auctions: int   # number of listings


def _unit_price(a: dict) -> float | None:
    qty = max(1, int(a.get("quantity") or 1))
    if a.get("unit_price"):
        return float(a["unit_price"])
    if a.get("buyout"):
        # Non-commodity listings carry a buyout for the whole stack.
        return float(a["buyout"]) / qty
    return None  # bid-only listing: no buyout, skip


def aggregate(*listing_groups: Iterable[dict]) -> dict[int, ItemPrice]:
    rows: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for group in listing_groups:
        for a in group or []:
            item_id = (a.get("item") or {}).get("id")
            price = _unit_price(a)
            if not item_id or price is None:
                continue
            rows[int(item_id)].append((price, max(1, int(a.get("quantity") or 1))))

    out: dict[int, ItemPrice] = {}
    for item_id, listings in rows.items():
        listings.sort()
        total = sum(q for _, q in listings)
        target = max(1, math.ceil(total * MARKET_FRACTION))
        spent, took = 0.0, 0
        for price, qty in listings:
            take = min(qty, target - took)
            spent += take * price
            took += take
            if took >= target:
                break
        out[item_id] = ItemPrice(round(listings[0][0]), round(spent / took), total, len(listings))
    return out


# --------------------------------------------------------------------------- Lua writer


def lua_str(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def encode_items(items: dict[int, ItemPrice]) -> str:
    # One compact string per house ("id:min:market:qty:auctions;...") keeps the
    # Lua file small and avoids the client's constant/table-size limits.
    return ";".join(f"{i}:{p.min}:{p.market}:{p.quantity}:{p.auctions}" for i, p in sorted(items.items()))


def render_lua(region: str, ruleset: int, houses: list[dict]) -> str:
    lines = [
        "-- Generated by ah_sync.py. Do not edit: this file is overwritten on every sync.",
        "LiveAHPrices_Data = {",
        f"  generatedAt = {int(time.time())},",
        f"  region = {lua_str(region)},",
        f"  ruleset = {int(ruleset)},",
        f"  defaultHouse = {int(houses[0]['id']) if houses else 'nil'},",
        "  houses = {",
    ]
    for h in houses:
        lines.append(
            f"    [{int(h['id'])}] = {{ name = {lua_str(h['name'])}, snapshotAt = {int(h['snapshot_at'])}, "
            f"items = {lua_str(encode_items(h['items']))} }},"
        )
    lines += ["  },", "}", ""]
    return "\n".join(lines)


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pricedata-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def http_date_to_unix(value: str | None) -> int:
    if not value:
        return int(time.time())
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError):
        return int(time.time())


# --------------------------------------------------------------------------- commands


def fetch_house(client: BlizzardClient, ruleset: int, house_id: int, since: str | None):
    """Returns (house_dict | None if unchanged, last_modified)."""
    data, last_modified = client.house(ruleset, house_id, if_modified_since=since)
    if data is None:
        return None, last_modified
    auctions = data.get("auctions") if isinstance(data.get("auctions"), list) else []
    commodities = data.get("commodities")
    if not isinstance(commodities, list):  # usually a link -> fetch the sub-resource
        commodities = client.commodities(ruleset, house_id)
    items = aggregate(auctions, commodities)
    return {
        "id": house_id,
        "name": data.get("name") or f"House {house_id}",
        "snapshot_at": http_date_to_unix(last_modified),
        "items": items,
        "listings": len(auctions) + len(commodities),
    }, last_modified


def cmd_rulesets(client, args):
    print(json.dumps(client.rulesets(), indent=2))


# Which ruleset each house belongs to. Not in the API: community mapping from
# Erorus on the Blizzard API forums (2026-11-26). Hardcore (112/115/118) is empty.
HOUSE_RULESETS = {
    110: "PvP", 111: "Normal", 112: "Hardcore",
    113: "PvP", 114: "Normal", 115: "Hardcore",
    116: "PvP", 117: "Normal", 118: "Hardcore",
    119: "Roleplay", 120: "Roleplay", 121: "Roleplay",
    123: "Roleplay PvP", 124: "Roleplay PvP", 125: "Roleplay PvP",
}


def cmd_houses(client, args):
    houses = sorted(client.houses(args.ruleset), key=lambda h: (h.get("name", ""), h.get("id", 0)))
    for h in houses:
        ruleset = HOUSE_RULESETS.get(h.get("id"), "?")
        print(f"{h.get('id'):>5}  {h.get('name'):<26}  {ruleset}")
    print("\nPick the house for your faction AND your character's ruleset (PvP / Normal / Roleplay / ...).")


def cmd_price(client, args):
    house, _ = fetch_house(client, args.ruleset, args.house[0], None)
    p = house["items"].get(args.item_id)
    if not p:
        print(f"No buyout listings for item {args.item_id} in {house['name']}.")
        return
    g = lambda c: f"{c // 10000}g {c // 100 % 100}s {c % 100}c"
    print(f"{house['name']} - item {args.item_id}: min {g(p.min)}, market {g(p.market)}, "
          f"{p.quantity} units in {p.auctions} listings")


def cmd_sync(client, args):
    out_path = Path(args.addon_dir) / "Data" / "PriceData.lua"
    cache: dict[int, dict] = {}
    since: dict[int, str | None] = {}

    while True:
        changed = False
        for house_id in args.house:
            try:
                house, last_modified = fetch_house(client, args.ruleset, house_id, since.get(house_id))
            except (ApiError, urllib.error.URLError, TimeoutError) as e:
                print(f"[{time.strftime('%H:%M:%S')}] house {house_id}: {e}", file=sys.stderr)
                continue
            since[house_id] = last_modified
            if house is None:
                continue
            cache[house_id] = house
            changed = True
            print(f"[{time.strftime('%H:%M:%S')}] {house['name']} ({house_id}): "
                  f"{house['listings']:,} listings -> {len(house['items']):,} items "
                  f"(snapshot {last_modified})")

        if changed and cache:
            ordered = [cache[h] for h in args.house if h in cache]
            first_write = not out_path.exists()
            atomic_write(out_path, render_lua(client.region, args.ruleset, ordered))
            if first_write:
                print(f"Created {out_path}\n  First sync: fully RESTART WoW once. The game can't see files that were "
                      "created after it launched, and /reload won't pick this one up. After that, /reload is enough.")
            else:
                print(f"Wrote {out_path}  - type /reload in game to load it.")
        elif not args.watch:
            print("Nothing new to write.")

        if not args.watch:
            return
        time.sleep(args.interval)


def main(argv: list[str] | None = None) -> None:
    load_dotenv(ADDON_DIR / ".env")
    load_dotenv(Path.cwd() / ".env")
    p = argparse.ArgumentParser(description="Sync WoW: Forever AH prices into the LiveAHPrices addon.")
    p.add_argument("--region", default=os.environ.get("BLIZZARD_REGION", "us"), choices=["us", "eu", "kr", "tw"])
    p.add_argument("--locale", default="en_US")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("rulesets", help="list rulesets (Forever's replacement for realms)")

    sp = sub.add_parser("houses", help="list auction houses for a ruleset")
    sp.add_argument("--ruleset", type=int, default=int(os.environ.get("LIVEAH_RULESET", 2)))

    def add_common(sp):
        sp.add_argument("--ruleset", type=int, default=int(os.environ.get("LIVEAH_RULESET", 2)))
        sp.add_argument("--house", type=int, action="append",
                        help="auction house id (repeatable; first one is the addon's default)")

    sp = sub.add_parser("price", help="print one item's price straight from the API")
    sp.add_argument("item_id", type=int)
    add_common(sp)

    sp = sub.add_parser("sync", help="write Data/PriceData.lua into the addon folder")
    add_common(sp)
    sp.add_argument("--addon-dir", default=os.environ.get("LIVEAH_ADDON_DIR") or str(ADDON_DIR),
                    help="addon folder to write Data/PriceData.lua into (default: the folder this script lives in)")
    sp.add_argument("--watch", action="store_true", help="keep running and rewrite on new snapshots")
    sp.add_argument("--interval", type=int, default=600, help="seconds between checks in --watch mode")

    args = p.parse_args(argv)
    if getattr(args, "house", None) is None and args.cmd in ("price", "sync"):
        env_house = os.environ.get("LIVEAH_HOUSE")
        if not env_house:
            p.error("set LIVEAH_HOUSE in .env or pass --house (find ids with: uv run companion/ah_sync.py houses)")
        args.house = [int(h) for h in env_house.split(",")]

    cid, secret = os.environ.get("BLIZZARD_CLIENT_ID"), os.environ.get("BLIZZARD_CLIENT_SECRET")
    if not cid or not secret:
        sys.exit(f"Missing BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET. Copy .env.example to {ADDON_DIR / '.env'} "
                 "and fill them in (create a client at https://develop.battle.net/access/clients).")
    client = BlizzardClient(cid, secret, args.region, args.locale)
    try:
        {"rulesets": cmd_rulesets, "houses": cmd_houses, "price": cmd_price, "sync": cmd_sync}[args.cmd](client, args)
    except ApiError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
