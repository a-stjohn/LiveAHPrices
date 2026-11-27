# Live AH Prices (WoW: Forever)

Adds auction house prices to item tooltips:

```
AH min        4s 50c
AH market     4s 60c
100 listed · live just now
```

Prices come from two sources, and the tooltip uses whichever is newer:

| Source | When it updates | Needs |
|---|---|---|
| **live** | Whenever you search the AH in game. Results are saved automatically, with no extra buttons | Nothing |
| **API** | Blizzard publishes a new snapshot about once an hour. `companion/ah_sync.py` writes it to `Data/PriceData.lua`, and the game loads it at login or `/reload` | Python + a free Battle.net API client |

When you hover a stack (bags, bank, guild bank, mail, loot, trade), the prices are for the **whole stack**. Hold **Shift** to see the price of one item:

```
AH min (x20)        90s              AH min (each)       4s 50c
AH market (x20)     92s       ⇧      AH market (each)    4s 60c
100 listed · live just now · Shift: each
```

*min* is the cheapest buyout per unit. *market* is the average unit price of the cheapest 15% of listed units, which a single cheap troll listing can't skew much.

## Install (clone straight into AddOns)

```powershell
cd "D:\BattlenetGames\World of Warcraft\_forever_\Interface\AddOns"
git clone https://github.com/a-stjohn/LiveAHPrices.git
```

The repo root *is* the addon folder, so WoW loads it as-is. If WoW is running, restart it once so it picks up the new addon.

**To update:** run `git pull` inside `AddOns\LiveAHPrices`, then `/reload` in game. If the update changes the `.toc` file, restart WoW instead.

If WoW reports the addon as out of date, run `/dump (select(4, GetBuildInfo()))` in game and put that number on the `## Interface:` line of `LiveAHPrices.toc`. It is currently 16001.

## Optional: API prices for when you're away from the AH

Uses [uv](https://docs.astral.sh/uv/). The script has no dependencies, so `uv run` just works.
Run these commands in Git Bash from the addon folder:

```bash
cd "/d/BattlenetGames/World of Warcraft/_forever_/Interface/AddOns/LiveAHPrices"
```

1. Create a client at https://develop.battle.net/access/clients to get a client ID and secret.
2. Copy `.env.example` to `.env` and fill in `BLIZZARD_CLIENT_ID` and `BLIZZARD_CLIENT_SECRET`. `.env` is gitignored, so it never gets pushed.
3. Find your auction house id and put it in `.env` as `LIVEAH_HOUSE`:
   ```bash
   uv run companion/ah_sync.py houses
   ```
   Forever uses *rulesets* instead of realms (`LIVEAH_RULESET`: 1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP).
4. Check a single item, for example Peacebloom (2447):
   ```bash
   uv run companion/ah_sync.py price 2447
   ```
5. Sync. The script writes `Data/PriceData.lua` into this folder. `--watch` keeps it running and picks up each new snapshot:
   ```bash
   uv run companion/ah_sync.py sync --watch
   ```
   After a sync, type `/reload` in game. **The very first sync creates a new file, so fully restart WoW that one time:** the game can't see files that were created after it launched.

Any setting can also be passed as a flag (`--house 110 --ruleset 2 --region us`), and real environment variables take precedence over `.env`.

`Data/PriceData.lua` is gitignored, so syncing never conflicts with `git pull`. The addon works fine when the file doesn't exist yet.

## Development

```bash
uv run tests/test_all.py   # fake API payloads -> ah_sync -> PriceData -> addon under a stubbed WoW API (Lua 5.1)
```

## Caveats

- Blizzard hasn't officially documented the Forever API. The paths in `ah_sync.py` are the ones the community confirmed in November 2026, and they may change.
- Every ruleset currently returns the same 15 houses (five Alliance, five Horde, five Blackwater). It's not yet clear which one matches the AH you use in game, so compare a few with `price` against what you see at the auctioneer.
- For non-commodity stacks, both sides treat the buyout as the price of the whole stack and divide it by the quantity. Herbs, ore, and cloth are commodities and use a true unit price.

## For other addons

`LiveAHPrices_GetPrice(itemID)` returns `{ min, market, qty, at, source }` or `nil`.
