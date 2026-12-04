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

Three modes:
  * download (default, no credentials): fetches the shared snapshot that a
    GitHub Actions job publishes every hour (.github/workflows/publish.yml),
    verifies its sha256 and writes Data/PriceData.lua.
  * sync (advanced, bring your own key): calls the Blizzard API directly with
    your own client ID/secret. Unchanged from earlier versions.
  * publish (maintainer / CI): fetches every region and house and writes one
    compact gzipped file per house plus manifest.json, to upload as release assets.

Settings come from environment variables, or from a `.env` file in the addon
folder (copy .env.example). Real environment variables win over .env:
    LIVEAH_HOUSE      auction house id(s), comma-separated; first is the addon default
    LIVEAH_REGION     us | eu | kr | tw for download (falls back to BLIZZARD_REGION, then us)
    LIVEAH_DATA_URL   where download fetches from (default: DEFAULT_DATA_URL below)
  sync / publish only:
    BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET   (https://develop.battle.net)
    BLIZZARD_REGION   us | eu | kr | tw          (default us)
    LIVEAH_RULESET    ruleset id                 (default 2)

Examples (from the addon folder):
    uv run companion/ah_sync.py                   # same as: download
    uv run companion/ah_sync.py download --list   # published regions and house ids
    uv run companion/ah_sync.py download --watch  # keep running, rewrite when new data is published
    uv run companion/ah_sync.py houses
    uv run companion/ah_sync.py price 2447
    uv run companion/ah_sync.py sync              # writes Data/PriceData.lua using your own API key
    uv run companion/ah_sync.py sync --watch      # keep running, rewrite on each new snapshot
    uv run companion/ah_sync.py publish --out dist --previous prev/manifest.json   # CI only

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
import hashlib
import http.client
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable

TOKEN_URL = "https://oauth.battle.net/token"
API_HOST = "https://{region}.api.blizzard.com"
GAME = "forever"
MARKET_FRACTION = 0.15  # "market" = avg unit price of the cheapest 15% of listed units


ADDON_DIR = Path(__file__).resolve().parent.parent


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retry_after: str | None = None):
        super().__init__(message)
        self.status = status            # HTTP status code, when there was one
        self.retry_after = retry_after  # Retry-After header value, if any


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
            raise ApiError(f"OAuth failed ({e.code}): check BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET",
                           status=e.code) from e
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
            raise ApiError(f"HTTP {e.code} for {path}: {body}", status=e.code,
                           retry_after=e.headers.get("Retry-After") if e.headers else None) from e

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


def render_lua(region: str, ruleset: int, houses: list[dict], generated_at: int | None = None) -> str:
    lines = [
        "-- Generated by ah_sync.py. Do not edit: this file is overwritten on every sync.",
        "LiveAHPrices_Data = {",
        f"  generatedAt = {int(time.time()) if generated_at is None else int(generated_at)},",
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


def _atomic_write_bytes(path: Path, data: bytes, prefix: str) -> None:
    """Write to a temp file in the same folder, then os.replace() it over the target in one step,
    so readers never see a half-written file. The temp file is removed if anything fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), prefix=".pricedata-")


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


# --------------------------------------------------------------------------- shared data: publish (CI) / download (players)
#
# One central job (GitHub Actions) runs `publish` every hour with the maintainer's API key and uploads the result
# as assets of a fixed GitHub release. Players run `download`, which needs no credentials.
#
#   manifest.json           schema, generated_at, ruleset, and per region/house: status, file, sha256, size, ...
#   <region>-<house>.json.gz  gzipped JSON: {"schema", "region", "ruleset", "house": {...}, "items": "<encode_items>"}
#
# A house that could not be refreshed keeps its last good file for up to --max-stale-hours (its entry is
# copied from the previous manifest and marked "stale"; the file is not re-uploaded, so the copy already
# in the release still matches its sha256). Nothing is ever published empty or half-written.

SCHEMA_VERSION = 1
REGIONS = ("us", "eu", "kr", "tw")
RELEASE_TAG = "data"  # fixed GitHub release tag; every publish overwrites its assets
# Hosting is swappable: point LIVEAH_DATA_URL (or --data-url) at any URL folder that serves the same files.
DEFAULT_DATA_URL = "https://github.com/a-stjohn/LiveAHPrices/releases/download/" + RELEASE_TAG + "/"
MANIFEST_NAME = "manifest.json"
STATE_NAME = ".download-state.json"     # in Data/ (gitignored): lets download skip pointless rewrites
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024   # cap per fetched file
MAX_JSON_BYTES = 256 * 1024 * 1024      # cap per decompressed house file
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
TRANSIENT_ERRORS = (OSError, EOFError, ValueError, http.client.HTTPException)  # network, timeout, truncated body
SUSPICIOUS_DROP = 0.2        # publish: a house falling below 20% of its last good item count ...
SUSPICIOUS_MIN_ITEMS = 200   # ... (if it had at least this many) is treated as a bad API response
_ITEM_RE = re.compile(r"\d+:\d+:\d+:\d+:\d+", re.ASCII)
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class DownloadError(RuntimeError):
    pass


class ChecksumError(DownloadError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short_error(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:300]


def _ago(ts, now: float | None = None) -> str:
    s = max(0, int((time.time() if now is None else now) - int(ts or 0)))
    if s < 90:
        return "just now"
    return f"{s // 60} min ago" if s < 5400 else f"{s / 3600:.1f} h ago"


def _retry_after_seconds(value) -> float | None:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def call_with_retries(fn, retries: int = 4, backoff: float = 2.0, max_delay: float = 60.0,
                      sleep=time.sleep, log=None):
    """Call fn(). On 408/425/429/5xx or network/timeout/truncated-body errors, retry with exponential backoff
    (honouring Retry-After). Anything else (404, OAuth failure, ...) is raised at once."""
    for attempt in range(retries + 1):
        try:
            return fn()
        except ApiError as e:
            if e.status not in RETRYABLE_STATUS or attempt >= retries:
                raise
            err, delay = e, _retry_after_seconds(e.retry_after)
        except TRANSIENT_ERRORS as e:
            if attempt >= retries:
                raise
            err, delay = e, None
        delay = min(max_delay, backoff * (2 ** attempt) if delay is None else delay)
        if log:
            log(f"    retry {attempt + 1}/{retries} in {delay:.0f}s ({_short_error(err)})")
        sleep(delay)


class RetryingClient(BlizzardClient):
    """BlizzardClient plus a request throttle and retries with backoff. Used by `publish`;
    `sync` keeps the plain client so its behaviour is unchanged."""

    def __init__(self, *args, retries: int = 4, backoff: float = 2.0, min_interval: float = 0.2,
                 sleep=time.sleep, log=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.retries, self.backoff, self.min_interval = retries, backoff, min_interval
        self._sleep, self._log = sleep, log
        self._last_request = 0.0

    def get(self, path: str, kind: str = "dynamic", if_modified_since: str | None = None,
            _retried: bool = False) -> tuple[Any | None, str | None]:
        def once():
            wait = self._last_request + self.min_interval - time.monotonic()
            if wait > 0:  # Blizzard allows 100 req/s and 36k/h; we stay far below
                self._sleep(wait)
            self._last_request = time.monotonic()
            return BlizzardClient.get(self, path, kind, if_modified_since, _retried)
        return call_with_retries(once, self.retries, self.backoff, sleep=self._sleep, log=self._log)


# House files --------------------------------------------------------------------------------------------


def encode_house_file(region: str, ruleset: int, house: dict) -> bytes:
    """Compact, deterministic (same input -> same bytes) gzipped JSON for one house."""
    doc = {
        "schema": SCHEMA_VERSION,
        "region": region,
        "ruleset": int(ruleset),
        "house": {"id": int(house["id"]), "name": str(house["name"]),
                  "snapshot_at": int(house["snapshot_at"]), "listings": int(house.get("listings") or 0)},
        "items": encode_items(house["items"]),
    }
    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return gzip.compress(raw, compresslevel=9, mtime=0)


def _gunzip_capped(data: bytes, cap: int = MAX_JSON_BYTES) -> bytes:
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(data, cap)
    except zlib.error as e:
        raise ValueError(f"not valid gzip data ({e})") from e
    if d.unconsumed_tail:
        raise ValueError("decompressed data is too large")
    if not d.eof or d.unused_data:
        raise ValueError("truncated or trailing gzip data")
    return out


def decode_items(text: str) -> dict[int, ItemPrice]:
    items: dict[int, ItemPrice] = {}
    if not text:
        return items
    for part in text.split(";"):
        if not _ITEM_RE.fullmatch(part):
            raise ValueError(f"bad item entry {part[:40]!r}")
        item_id, mn, mk, qty, n = (int(x) for x in part.split(":"))
        if item_id in items:
            raise ValueError(f"duplicate item {item_id}")
        items[item_id] = ItemPrice(mn, mk, qty, n)
    return items


def decode_house_file(data: bytes) -> dict:
    """Inverse of encode_house_file. Raises ValueError on anything malformed or empty."""
    try:
        doc = json.loads(_gunzip_capped(data).decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_VERSION:
            raise ValueError("unsupported house file schema")
        h = doc["house"]
        name = re.sub(r"[\x00-\x1f\x7f]", " ", str(h["name"]))  # keep the generated Lua string well-formed
        house = {"id": int(h["id"]), "name": name, "snapshot_at": int(h["snapshot_at"]),
                 "listings": int(h.get("listings") or 0), "items": decode_items(str(doc["items"]))}
        result = {"region": str(doc["region"]), "ruleset": int(doc["ruleset"]), "house": house}
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"malformed house file ({_short_error(e)})") from e
    if not house["items"]:
        raise ValueError("house file has no items")
    return result


# publish ------------------------------------------------------------------------------------------------


def _house_file_name(region: str, house_id: int) -> str:
    return f"{region}-{int(house_id)}.json.gz"


def _load_previous_manifest(path) -> dict:
    """The last published manifest (CI downloads it first). Missing or unreadable -> {} (nothing to carry forward)."""
    if not path:
        return {}
    try:
        m = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    ok = isinstance(m, dict) and m.get("schema") == SCHEMA_VERSION and isinstance(m.get("regions"), dict)
    return m if ok else {}


def _previous_houses(prev: dict, region: str) -> dict:
    reg = (prev.get("regions") or {}).get(region)
    houses = reg.get("houses") if isinstance(reg, dict) else None
    return houses if isinstance(houses, dict) else {}


def _carry_forward(prev: dict, region: str, house_id, now: int, max_stale: int, reason: str) -> dict | None:
    """Re-list the last good file of a house we could not refresh, if it was fetched within max_stale seconds."""
    e = _previous_houses(prev, region).get(str(house_id))
    if not isinstance(e, dict) or e.get("status") != "ok" or str(e.get("id")) != str(house_id):
        return None
    if not _FILE_RE.fullmatch(str(e.get("file", ""))) or not _SHA_RE.fullmatch(str(e.get("sha256", ""))):
        return None
    try:
        fetched_at = int(e.get("fetched_at") or 0)
    except (TypeError, ValueError):
        return None
    if now - fetched_at > max_stale:
        return None
    return dict(e, stale=True, error=reason)


def _publish_house(client, region, ruleset, house_id, out_dir: Path, prev, now, max_stale, log) -> dict:
    try:
        house, _ = fetch_house(client, ruleset, house_id, None)
        if house is None:
            raise ApiError("unexpected 304 Not Modified")
    except Exception as e:  # one bad house must not sink the whole run
        reason = _short_error(e)
        entry = _carry_forward(prev, region, house_id, now, max_stale, reason)
        log(f"  {region} {house_id}: FAILED ({reason}); "
            + ("keeping its last good snapshot" if entry else "no recent good snapshot to keep"))
        return entry or {"id": int(house_id), "status": "failed", "error": reason}

    n = len(house["items"])
    last = _previous_houses(prev, region).get(str(house_id))
    if isinstance(last, dict) and last.get("status") == "ok":
        try:
            last_n = int(last.get("items") or 0)
        except (TypeError, ValueError):
            last_n = 0
        if last_n >= SUSPICIOUS_MIN_ITEMS and n < last_n * SUSPICIOUS_DROP:
            reason = f"suspicious drop: {n} items now vs {last_n} last time"
            entry = _carry_forward(prev, region, house_id, now, max_stale, reason)
            if entry:
                log(f"  {region} {house_id}: {reason}; keeping its last good snapshot")
                return entry
    if n == 0:
        log(f"  {region} {house_id} {house['name']}: no buyout listings, skipped")
        return {"id": int(house_id), "name": house["name"], "status": "empty",
                "listings": house["listings"], "fetched_at": now}

    data = encode_house_file(region, ruleset, house)
    name = _house_file_name(region, house_id)
    _atomic_write_bytes(out_dir / name, data, prefix=".tmp-")
    log(f"  {region} {house_id} {house['name']}: {house['listings']:,} listings -> {n:,} items ({len(data):,} bytes)")
    return {"id": int(house_id), "name": house["name"], "status": "ok", "stale": False, "error": None,
            "file": name, "sha256": _sha256(data), "size": len(data), "items": n,
            "listings": house["listings"], "snapshot_at": house["snapshot_at"], "fetched_at": now}


def validate_dist(out_dir: Path, manifest: dict) -> list[str]:
    """Cross-check manifest and files before anything is uploaded. Returns problems (empty list = OK)."""
    out_dir = Path(out_dir)
    errors: list[str] = []
    if manifest.get("schema") != SCHEMA_VERSION or not isinstance(manifest.get("generated_at_unix"), int):
        errors.append("manifest header is malformed")
    referenced: set[str] = set()
    for region, reg in (manifest.get("regions") or {}).items():
        for key, e in (reg.get("houses") or {}).items():
            where = f"{region}/{key}"
            if str(e.get("id")) != str(key):
                errors.append(f"{where}: id does not match its key")
            if e.get("status") != "ok":
                continue
            name, size = e.get("file"), e.get("size")
            if (not isinstance(name, str) or not _FILE_RE.fullmatch(name) or not isinstance(size, int)
                    or size <= 0 or not _SHA_RE.fullmatch(str(e.get("sha256", "")))):
                errors.append(f"{where}: incomplete entry")
                continue
            path = out_dir / name
            if e.get("stale"):  # lives on in the release from an earlier run; must not be re-uploaded
                if path.exists():
                    errors.append(f"{where}: stale entry, but {name} is in the upload folder")
                continue
            referenced.add(name)
            if not path.is_file():
                errors.append(f"{where}: {name} is missing")
                continue
            data = path.read_bytes()
            if len(data) != size or _sha256(data) != e["sha256"]:
                errors.append(f"{where}: {name} does not match its size/sha256")
                continue
            try:
                doc = decode_house_file(data)
            except ValueError as ex:
                errors.append(f"{where}: {name} is unreadable ({ex})")
                continue
            if doc["region"] != region or doc["house"]["id"] != e["id"] or len(doc["house"]["items"]) != e.get("items"):
                errors.append(f"{where}: {name} content does not match its manifest entry")
    for p in out_dir.iterdir():
        if p.name.endswith(".json.gz") and p.name not in referenced:
            errors.append(f"{p.name} is in the upload folder but not in the manifest")
        if p.name.startswith(".tmp-"):
            errors.append(f"leftover temp file {p.name}")
    if not referenced:
        errors.append("no freshly fetched house data")
    return errors


def publish(make_client, regions, ruleset: int, out_dir: Path, previous=None, now: int | None = None,
            max_stale: int = 24 * 3600, log=print) -> int:
    """Fetch every region/house; write <region>-<house>.json.gz files and manifest.json into out_dir.
    Returns an exit code: 0 = validated manifest written (individual failures are marked in it),
    1 = nothing fresh or validation failed: manifest.json is NOT written, so nothing must be uploaded."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    leftovers = sorted(p.name for p in out_dir.iterdir() if p.name == MANIFEST_NAME or p.name.endswith(".json.gz"))
    if leftovers:
        log(f"::error::{out_dir} already contains {', '.join(leftovers[:5])}; publish into an empty folder")
        return 1
    now = int(time.time()) if now is None else int(now)
    prev = _load_previous_manifest(previous)
    if previous and not prev:
        log(f"(no usable previous manifest at {previous}; failed houses cannot keep older data this run)")
    manifest: dict = {"schema": SCHEMA_VERSION, "generated_at": _iso_utc(now), "generated_at_unix": now,
                      "ruleset": int(ruleset), "regions": {}}
    problems: list[str] = []

    for region in regions:
        log(f"[{region}]")
        reg: dict = {"status": "ok", "error": None, "houses": {}}
        manifest["regions"][region] = reg
        try:
            client = make_client(region)
            index = client.houses(ruleset)  # /data/wow/ruleset/{id}/auctions/ (trailing slash)
            house_ids = sorted({int(h["id"]) for h in index if isinstance(h, dict) and h.get("id") is not None})
        except Exception as e:
            reason = _short_error(e)
            reg.update(status="failed", error=reason)
            problems.append(f"{region}: could not list auction houses ({reason})")
            for hid in sorted(_previous_houses(prev, region), key=str):
                entry = _carry_forward(prev, region, hid, now, max_stale, reason)
                if entry:
                    reg["houses"][str(hid)] = entry
            log(f"  FAILED to list houses ({reason}); kept {len(reg['houses'])} last good house file(s)")
            continue
        if not house_ids:
            reg["status"] = "empty"
            log("  no auction houses listed")
            continue
        for hid in house_ids:
            entry = _publish_house(client, region, ruleset, hid, out_dir, prev, now, max_stale, log)
            reg["houses"][str(hid)] = entry
            if entry["status"] == "failed" or entry.get("stale"):
                problems.append(f"{region} {hid}: {entry.get('error')}"
                                + (" (kept last good snapshot)" if entry.get("stale") else ""))
        if any(e["status"] == "failed" or e.get("stale") for e in reg["houses"].values()):
            reg["status"] = "partial"

    for msg in problems:
        log(f"::warning::{msg}")
    fresh = sum(1 for r in manifest["regions"].values() for e in r["houses"].values()
                if e["status"] == "ok" and not e.get("stale"))
    if fresh == 0:
        log("::error::no auction house could be refreshed; manifest.json NOT written (nothing to upload)")
        return 1
    errors = validate_dist(out_dir, manifest)
    if errors:
        for e in errors:
            log(f"::error::{e}")
        log("::error::validation failed; manifest.json NOT written (nothing to upload)")
        return 1
    body = json.dumps(manifest, indent=1, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\n"
    _atomic_write_bytes(out_dir / MANIFEST_NAME, body, prefix=".tmp-")
    log(f"Wrote {fresh} house file(s) and {MANIFEST_NAME} to {out_dir} (generated_at {manifest['generated_at']})")
    return 0


def cmd_publish(client_id: str, client_secret: str, args) -> int:
    regions = [r.strip().lower() for r in args.regions.split(",") if r.strip()]
    bad = [r for r in regions if r not in REGIONS]
    if bad or not regions:
        print(f"unknown region(s): {', '.join(bad) or '(none given)'}", file=sys.stderr)
        return 2
    log = lambda msg: print(msg, flush=True)  # noqa: E731
    make = lambda region: RetryingClient(client_id, client_secret, region, args.locale, log=log)  # noqa: E731
    return publish(make, regions, args.ruleset, Path(args.out), previous=args.previous,
                   max_stale=int(args.max_stale_hours * 3600), log=log)


# download -----------------------------------------------------------------------------------------------


def fetch_url(url: str, timeout: int = 60, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "LiveAHPrices-companion", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(max_bytes + 1)
    except urllib.error.HTTPError as e:
        raise ApiError(f"HTTP {e.code} for {url}", status=e.code,
                       retry_after=e.headers.get("Retry-After") if e.headers else None) from e
    if len(data) > max_bytes:
        raise ApiError(f"{url} is larger than {max_bytes:,} bytes")
    return data


def _default_fetch(url: str) -> bytes:
    return call_with_retries(lambda: fetch_url(url), retries=3, backoff=2.0)


def _load_manifest(data: bytes) -> dict:
    try:
        m = json.loads(data.decode("utf-8"))
    except ValueError as e:
        raise DownloadError(f"{MANIFEST_NAME} is not valid JSON ({e})") from e
    if not isinstance(m, dict) or not isinstance(m.get("schema"), int):
        raise DownloadError(f"{MANIFEST_NAME} is not a LiveAHPrices manifest")
    if m["schema"] > SCHEMA_VERSION:
        raise DownloadError("the published data uses a newer format than this script understands. "
                            "Update the addon (git pull) and try again.")
    if (m["schema"] != SCHEMA_VERSION or not isinstance(m.get("regions"), dict)
            or not isinstance(m.get("generated_at"), str) or not isinstance(m.get("generated_at_unix"), int)
            or not isinstance(m.get("ruleset"), int)):
        raise DownloadError(f"{MANIFEST_NAME} is malformed")
    return m


def format_listing(manifest: dict, region: str | None = None) -> str:
    lines = [f"Published {manifest['generated_at']} ({_ago(manifest['generated_at_unix'])})."]
    for name in sorted(manifest["regions"]):
        if region and name != region:
            continue
        reg = manifest["regions"][name] if isinstance(manifest["regions"][name], dict) else {}
        status = reg.get("status")
        note = "" if status == "ok" else f"  ({status}{': ' + str(reg['error']) if reg.get('error') else ''})"
        lines.append(f"\n[{name}]{note}")
        houses = reg.get("houses") if isinstance(reg.get("houses"), dict) else {}
        for key in sorted(houses, key=lambda k: int(k) if str(k).isdigit() else 0):
            e = houses[key]
            if e.get("status") == "ok":
                info = f"{int(e.get('items') or 0):,} items, snapshot {_ago(e.get('snapshot_at'))}"
                info += "  (stale: last refresh failed)" if e.get("stale") else ""
            elif e.get("status") == "empty":
                info = "no listings"
            else:
                info = "unavailable right now"
            label = HOUSE_RULESETS.get(int(key), "?") if str(key).isdigit() else "?"
            lines.append(f"{key:>5}  {str(e.get('name') or '?'):<26}  {label:<13}  {info}")
    lines.append("\nPut your region and house id in .env as LIVEAH_REGION / LIVEAH_HOUSE (or pass --region / --house).\n"
                 "Pick the house for your faction AND your character's ruleset (PvP / Normal / Roleplay / ...).")
    return "\n".join(lines)


def _read_state(path: Path) -> dict:
    try:
        s = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return s if isinstance(s, dict) else {}


def download(base_url: str, region: str, house_ids: list[int], addon_dir, fetch=None, log=print,
             force: bool = False) -> str:
    """Fetch manifest + house files, verify them, write Data/PriceData.lua atomically.
    Returns "created" (first file: restart WoW), "written" (/reload) or "unchanged".
    Raises DownloadError / ApiError / OSError on problems; the existing PriceData.lua is then left untouched."""
    fetch = fetch or _default_fetch
    base = base_url.rstrip("/") + "/"
    manifest = _load_manifest(fetch(base + MANIFEST_NAME))
    reg = manifest["regions"].get(region)
    if not isinstance(reg, dict):
        raise DownloadError(f"region {region!r} is not in the published data "
                            f"(available: {', '.join(sorted(manifest['regions'])) or 'none'})")
    houses = reg.get("houses") if isinstance(reg.get("houses"), dict) else {}
    if not house_ids:
        raise DownloadError("no auction house chosen: set LIVEAH_HOUSE in .env or pass --house")

    chosen: list[dict] = []
    for hid in house_ids:
        e = houses.get(str(hid))
        if not isinstance(e, dict):
            raise DownloadError(f"house {hid} is not in the {region} data. "
                                "List the ids with: uv run companion/ah_sync.py download --list")
        if e.get("status") != "ok":
            log(f"WARNING: house {hid} ({e.get('name') or '?'}) has no usable data right now "
                f"({e.get('status')}{': ' + str(e['error']) if e.get('error') else ''}); skipping it.")
            continue
        if (str(e.get("id")) != str(hid) or not _FILE_RE.fullmatch(str(e.get("file", "")))
                or not isinstance(e.get("size"), int) or not _SHA_RE.fullmatch(str(e.get("sha256", "")))):
            raise DownloadError(f"{MANIFEST_NAME} entry for house {hid} is malformed")
        chosen.append(e)
    if not chosen:
        raise DownloadError("none of the chosen houses has data right now")
    if int(chosen[0]["id"]) != int(house_ids[0]):
        log(f"WARNING: your first house ({house_ids[0]}) is unavailable, so the addon will default to {chosen[0]['id']}.")

    out_path = Path(addon_dir) / "Data" / "PriceData.lua"
    state_path = out_path.parent / STATE_NAME
    key = {"url": base, "generated_at": manifest["generated_at"], "region": region, "ruleset": manifest["ruleset"],
           "houses": [[int(e["id"]), e["sha256"]] for e in chosen]}
    if not force and out_path.is_file():
        state = _read_state(state_path)
        if state.get("key") == key and state.get("lua_sha256") == _sha256(out_path.read_bytes()):
            return "unchanged"

    decoded = []
    for e in chosen:
        data = fetch(base + e["file"])
        if len(data) != e["size"] or _sha256(data) != e["sha256"]:
            raise ChecksumError(f"{e['file']} does not match the manifest (size/sha256)")
        try:
            doc = decode_house_file(data)
        except ValueError as ex:
            raise DownloadError(f"{e['file']} is unreadable ({ex})") from ex
        if doc["region"] != region or doc["house"]["id"] != int(e["id"]):
            raise DownloadError(f"{e['file']} holds a different region/house than the manifest says")
        decoded.append(doc["house"])

    text = render_lua(region, manifest["ruleset"], decoded, generated_at=manifest["generated_at_unix"])
    first = not out_path.exists()
    atomic_write(out_path, text)
    try:
        state = {"key": key, "lua_sha256": _sha256(text.encode("utf-8"))}
        _atomic_write_bytes(state_path, json.dumps(state, sort_keys=True).encode("utf-8"), prefix=".pricedata-")
    except OSError as ex:  # only costs a redundant rewrite next time
        log(f"(could not save {STATE_NAME}: {ex})")
    for e, h in zip(chosen, decoded):
        log(f"  {h['name']} ({h['id']}): {len(h['items']):,} items, snapshot {_ago(h['snapshot_at'])}"
            + ("  [stale: the last hourly refresh of this house failed]" if e.get("stale") else ""))
    return "created" if first else "written"


def _download_once(args, fetch) -> int:
    out_path = Path(args.addon_dir) / "Data" / "PriceData.lua"
    for attempt in (1, 2):
        try:
            result = download(args.data_url, args.region, args.house, args.addon_dir, fetch=fetch, force=args.force)
            break
        except ChecksumError as e:
            if attempt == 2:
                print(f"Download failed: {e}. Kept the existing {out_path.name}.", file=sys.stderr)
                return 1
            print(f"{e}. The data was probably being updated; retrying in 15s...", file=sys.stderr)
            time.sleep(15)
        except (DownloadError, ApiError, OSError, ValueError) as e:
            print(f"Download failed: {e}\nKept the existing {out_path.name} (if any).", file=sys.stderr)
            return 1
    stamp = time.strftime("%H:%M:%S")
    if result == "unchanged":
        print(f"[{stamp}] Already up to date.")
    elif result == "created":
        print(f"[{stamp}] Created {out_path}\n  First download: fully RESTART WoW once. The game can't see files that "
              "were created after it launched, and /reload won't pick this one up. After that, /reload is enough.")
    else:
        print(f"[{stamp}] Wrote {out_path}  - type /reload in game to load it.")
    return 0


def cmd_download(args) -> int:
    if args.list:
        try:
            manifest = _load_manifest(_default_fetch(args.data_url.rstrip("/") + "/" + MANIFEST_NAME))
        except (DownloadError, ApiError, OSError, ValueError) as e:
            print(f"Could not read the published data: {e}", file=sys.stderr)
            return 1
        print(format_listing(manifest, None if args.all_regions else args.region))
        return 0
    while True:
        code = _download_once(args, _default_fetch)
        if not args.watch:
            return code
        time.sleep(args.interval)


# --------------------------------------------------------------------------- CLI

COMMANDS = ("download", "sync", "publish", "houses", "price", "rulesets")


def _with_default_command(argv: list[str] | None) -> list[str]:
    """`download` is the default: `ah_sync.py` or `ah_sync.py --house 110` mean `ah_sync.py download ...`."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if not any(a in COMMANDS for a in argv) and not any(a in ("-h", "--help") for a in argv):
        argv.insert(0, "download")
    return argv


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="WoW: Forever AH prices for the LiveAHPrices addon. "
                                            "Default command: download (no Blizzard credentials needed).")
    p.add_argument("--region", default=None, choices=list(REGIONS),
                   help="default: BLIZZARD_REGION (download: LIVEAH_REGION, then BLIZZARD_REGION), else us")
    p.add_argument("--locale", default="en_US")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("download", help="(default) download the shared hourly snapshot; no credentials needed")
    sp.add_argument("--region", dest="dl_region", default=None, choices=list(REGIONS))
    sp.add_argument("--house", type=int, action="append",
                    help="auction house id (repeatable; first one is the addon's default)")
    sp.add_argument("--data-url", default=os.environ.get("LIVEAH_DATA_URL") or DEFAULT_DATA_URL,
                    help="folder URL holding manifest.json (default: LIVEAH_DATA_URL or %(default)s)")
    sp.add_argument("--addon-dir", default=os.environ.get("LIVEAH_ADDON_DIR") or str(ADDON_DIR),
                    help="addon folder to write Data/PriceData.lua into (default: the folder this script lives in)")
    sp.add_argument("--list", action="store_true", help="list published houses for your region and exit")
    sp.add_argument("--all-regions", action="store_true", help="with --list: show every region")
    sp.add_argument("--force", action="store_true", help="rewrite even if nothing changed")
    sp.add_argument("--watch", action="store_true", help="keep running and rewrite when new data is published")
    sp.add_argument("--interval", type=int, default=900, help="seconds between checks in --watch mode")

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

    sp = sub.add_parser("sync", help="advanced: write Data/PriceData.lua using your own Blizzard API key")
    add_common(sp)
    sp.add_argument("--addon-dir", default=os.environ.get("LIVEAH_ADDON_DIR") or str(ADDON_DIR),
                    help="addon folder to write Data/PriceData.lua into (default: the folder this script lives in)")
    sp.add_argument("--watch", action="store_true", help="keep running and rewrite on new snapshots")
    sp.add_argument("--interval", type=int, default=600, help="seconds between checks in --watch mode")

    sp = sub.add_parser("publish", help="maintainer/CI: write compact files + manifest.json for every region")
    sp.add_argument("--out", default="dist", help="empty output folder (default: dist)")
    sp.add_argument("--regions", default=",".join(REGIONS), help="comma-separated (default: %(default)s)")
    sp.add_argument("--ruleset", type=int, default=int(os.environ.get("LIVEAH_RULESET", 2)),
                    help="any valid ruleset id; the house id decides the data")
    sp.add_argument("--previous", default=None,
                    help="last published manifest.json; lets houses that fail this run keep their last good file")
    sp.add_argument("--max-stale-hours", type=float, default=24.0,
                    help="how long a failing house may keep its last good file (default: %(default)s)")
    return p


def main(argv: list[str] | None = None) -> None:
    load_dotenv(ADDON_DIR / ".env")
    load_dotenv(Path.cwd() / ".env")
    p = build_parser()
    args = p.parse_args(_with_default_command(argv))

    if args.cmd == "download":  # no credentials needed
        region = (args.dl_region or args.region or os.environ.get("LIVEAH_REGION")
                  or os.environ.get("BLIZZARD_REGION") or "us").strip().lower()
        if region not in REGIONS:
            p.error(f"unknown region {region!r} (use one of: {', '.join(REGIONS)})")
        args.region = region
        if args.house is None and not args.list:
            env_house = os.environ.get("LIVEAH_HOUSE", "")
            try:
                args.house = [int(h) for h in env_house.split(",") if h.strip()]
            except ValueError:
                p.error(f"LIVEAH_HOUSE must be comma-separated house ids, got {env_house!r}")
            if not args.house:
                p.error("set LIVEAH_HOUSE in .env or pass --house "
                        "(list the ids with: uv run companion/ah_sync.py download --list)")
        try:
            sys.exit(cmd_download(args))
        except KeyboardInterrupt:
            return

    if args.region is None:
        args.region = os.environ.get("BLIZZARD_REGION", "us")
    if getattr(args, "house", None) is None and args.cmd in ("price", "sync"):
        env_house = os.environ.get("LIVEAH_HOUSE")
        if not env_house:
            p.error("set LIVEAH_HOUSE in .env or pass --house (find ids with: uv run companion/ah_sync.py houses)")
        args.house = [int(h) for h in env_house.split(",")]

    cid, secret = os.environ.get("BLIZZARD_CLIENT_ID"), os.environ.get("BLIZZARD_CLIENT_SECRET")
    if not cid or not secret:
        sys.exit(f"Missing BLIZZARD_CLIENT_ID / BLIZZARD_CLIENT_SECRET. Copy .env.example to {ADDON_DIR / '.env'} "
                 "and fill them in (create a client at https://develop.battle.net/access/clients).")
    if args.cmd == "publish":
        sys.exit(cmd_publish(cid, secret, args))
    client = BlizzardClient(cid, secret, args.region, args.locale)
    try:
        {"rulesets": cmd_rulesets, "houses": cmd_houses, "price": cmd_price, "sync": cmd_sync}[args.cmd](client, args)
    except ApiError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
