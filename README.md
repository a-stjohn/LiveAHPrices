# Live AH Prices (WoW: Forever)

Adds auction house prices to item tooltips, plus a sell list for posting at the AH:

<img width="243" height="132" alt="image" src="https://github.com/user-attachments/assets/5b7af486-07a0-41f8-8640-8f46bef53049" />

Prices come from three sources, and for each item the tooltip uses whichever is newest:

| Source | When it updates | Needs |
|---|---|---|
| **live** | Whenever you search the AH in game. Results are saved automatically, with no extra buttons | Nothing |
| **scan** | When you click **Scan AH** at the auction house (or type `/ahprices scan` there). Reads every auction on the house at once | Nothing |
| **API** | Blizzard publishes a new snapshot about once an hour. `companion/ah_sync.py` downloads it to `Data/PriceData.lua`, and the game loads it at login or `/reload` | [uv](https://docs.astral.sh/uv/) (no Blizzard account setup) |

When you hover a stack (bags, bank, guild bank, mail, loot, trade), the prices are for the **whole stack**. Hold **Shift** to see the price of one item:

<img width="286" height="119" alt="image" src="https://github.com/user-attachments/assets/68a7a8ba-0f30-4f14-8576-e62ba815d786" />

*min* is the cheapest buyout per unit. *market* is the average unit price of the cheapest 15% of listed units, which a single cheap troll listing can't skew much.

## Commands

Type `/ahprices` (or `/ahs help`, `/gph help`) in game to list these:

| Command | What it does |
|---|---|
| `/ahprices` | List every command |
| `/ahprices status` | Where prices come from, plus troubleshooting info |
| `/ahprices scan` | Scan the whole AH, same as its **Scan AH** button (the AH must be open) |
| `/ahs [name or id]` | Search prices from anywhere. `/ahs` alone opens or closes the window |
| `/ahsell` | Show or hide the sell list (the AH must be open) |
| `/gph` | Show or hide the gold-per-hour tracker |
| `/gph reset` | Start a new gold-per-hour session |
| `/gph pause` | Pause or resume the gold-per-hour timer |
| `/gph details` | Show or hide the gold-per-hour breakdown |

## Full AH scan, no companion app

No companion app? Open the auction house and click **Scan AH**, below the window's bottom-right corner, in line with the Buy/Sell/Auctions tabs. The addon asks the server for every auction on the house in one go, then reads it over a few frames (the button shows the progress) and saves a price for every item with a buyout. This gives you the same kind of data as the companion app, but only as fresh as your last visit to the AH. If you also run the companion app, you don't need to scan: for each item, whichever is newer wins.

- The server allows one full scan about every 15 minutes, and full scans by other addons count too. The button counts down until the next one. If the server ignores a request, the addon says so after 90 seconds.
- Keep the AH open while the button says *Waiting...*: closing it before the data arrives cancels the scan.
- An item missing from a scan keeps its older price instead of showing as *none listed*.
- Scanned prices, like searched ones, are kept for 14 days. `/ahprices status` shows when you last scanned.

## Search prices from anywhere: `/ahs`

Type `/ahs` to open a search window, or `/ahs silk` to search right away. It searches every item in the latest price data (the API snapshot plus anything you've scanned or searched at the AH), so you can look something up while you're out in the world.

- Matches anywhere in the name, in any word order and case: `cloth wool` finds *Wool Cloth*.
- Results are ranked: exact name, then names that start with what you typed, then whole-word matches, then everything else, A to Z within each group.
- An item id works too (`/ahs 2447`). So does a shift-clicked item link: type `/ahs ` in chat, shift-click the item, and press Enter.
- Hover a result for its tooltip with prices. Shift-click a result to link it in chat. Scroll with the mouse wheel; hold Shift to scroll a page at a time. `Esc` or `/ahs` closes it.

The price data only has item ids, so the addon gets item names from the game client. It does this once per session, in the background, starting a few seconds after login, using about 3 ms per frame for a few frames. Items the client hasn't cached are fetched from the server and show up in results as they arrive; the status line shows progress. After that, each search is a single pass over about 7,000 names: about 2–3 ms for a fresh search and well under 1 ms per extra letter you type, since typing more only re-checks the previous matches.

## Sell list: post a batch of items quickly

At the auction house, click **Sell list** (next to **Scan AH**) to open a panel beside the AH window. Put the items you sell on it once, and each visit is a few clicks of **Post next**, with no dragging items around or typing prices.

- **Adding items:** Alt-click an item in your bags, drag it onto the panel, or click **Add from bags** to add every unbound, non-junk item in your bags that has an AH price. The list lasts one visit: it's empty each time you open the AH, and an item leaves it once none of it is left in your bags, for example after posting it.
- **Prices:** when the panel opens, the addon searches the AH for each item you're carrying (a few per second) and suggests the lowest buyout listed right now, yours included, with no undercut. The **AH min** column shows that lowest buyout (blue when it's your own listing). Only these live searches count: until an item's search answers, its price box stays empty and it isn't posted, and if nothing is listed you type a price. Saved, scan and API prices are never used here, since they can be hours old. It never suggests less than the vendor price after the AH's 5% cut (shown in orange). Hover an item to see where its price came from.
- **Checking an item:** click an item to open its listings in the AH's own Buy view. That search also refreshes the item's **AH min**, suggested price, and the price in its tooltips. Shift-click links it in chat.
- **Your own price:** type into the price box, for example `1g 20s`, `45s`, `75c`, or `1.5` for 1g 50s. Typed prices are white, suggested ones green. Clear the box to go back to the suggestion.
- **Posting:** **Post next** posts the first item on the list that's in your bags and has a price: everything you have of it, at the chosen duration (2, 8 or 24 hours). Herbs, ore, cloth and other commodities go up as one auction. Other items go up as one auction per copy. The line above the buttons shows what's next, the total, and the deposit. Each post waits for the server to confirm it before the next one can go.
- **One click per auction:** the game only lets an addon post an auction while you're clicking or pressing a key, so no addon can post the whole list from a single click. To post by key, make a macro with `/click LiveAHPricesPostButton` and put it on your action bars or a key binding, then press it once per item.
- Click the red **x** to remove an item. **Add from bags** then leaves it alone for the rest of the visit, but Alt-click or drag brings it back.

## Gold per hour: `/gph`

Type `/gph` to show or hide a small, movable tracker:

```
Gold / hour                    [+][x]
45g 20s per hour
1h 12m played · 54g 24s total
```

Click **+** to see how it gets there: coin looted, the value of looted items (the most valuable 8 listed with counts, the rest summed), and money it deliberately leaves out. Each item shows its **AH** and **Vendor** value side by side. The white one is what's counted. A **green** vendor value means vendoring pays at least as much as the AH would after its 5% cut, so it isn't worth listing. Hover an item for its price tooltip; shift-click to link it in chat. Click an item to toggle it off (and click again to turn it back on): it stays listed, greyed out, but leaves the total and the rate, so one lucky rare drop doesn't skew your gold per hour. More of that item looted later stays off too, and the tracker notes how many items are excluded. **Pause**, **Reset** (click twice to confirm) and the details are also available as `/gph pause`, `/gph reset` and `/gph details`.

What it counts:

- **Coin**: money you gain away from a vendor, mailbox, AH or trade window: looted coin, quest rewards, your share of group loot.
- **Looted items** ("You receive loot: ..."), valued at the AH *market* price, or the vendor price when none are listed. Grey (junk) items always use the vendor price, since their AH listings rarely sell. Values follow the latest price data, so they update when a new snapshot lands. Items with neither price count as zero.

What it shows but doesn't count: vendor sales and repairs (what you sell was already counted when you looted it), mail/AH/trade money (moving gold isn't farming it), and other spending like flights or training.

Time only runs while you're logged in and not paused. Each character keeps its own session through `/reload` and logouts, so start a farm with `/gph reset`. AH values don't subtract the 5% AH cut.

## Install (clone straight into AddOns)

```powershell
cd "D:\BattlenetGames\World of Warcraft\_forever_\Interface\AddOns"
git clone https://github.com/a-stjohn/LiveAHPrices.git
```

The repo root *is* the addon folder, so WoW loads it as-is. If WoW is running, restart it once so it picks up the new addon.

**To update:** run `git pull` inside `AddOns\LiveAHPrices`, then `/reload` in game. If the update changes the `.toc` file or adds a new file, restart WoW instead.

If WoW reports the addon as out of date, run `/dump (select(4, GetBuildInfo()))` in game and put that number on the `## Interface:` line of `LiveAHPrices.toc`. It is currently 16001.

## API prices for when you're away from the AH (no setup beyond uv)

A GitHub Actions job fetches every auction house once an hour and publishes a compact snapshot as a GitHub release. The companion script just downloads the snapshot for your house, checks its sha256, and writes `Data/PriceData.lua`. You don't need a Blizzard API client.

Uses [uv](https://docs.astral.sh/uv/). The script has no dependencies. In Git Bash, from the addon folder:

```bash
cd "/d/BattlenetGames/World of Warcraft/_forever_/Interface/AddOns/LiveAHPrices"
uv run companion/ah_sync.py download --list      # find your house id (add --all-regions for every region)
```

1. Copy `.env.example` to `.env` and set `LIVEAH_HOUSE` (and `LIVEAH_REGION` if you're not on `us`). Or pass `--house 110 --region us`.
2. Download. `download` is the default command, so plain `uv run companion/ah_sync.py` works too. `--watch` keeps it running and picks up each hourly update:
   ```bash
   uv run companion/ah_sync.py download --watch
   ```
3. Type `/reload` in game. **The very first download creates a new file, so fully restart WoW that one time:** the game can't see files that were created after it launched.

If nothing changed since the last download, the file isn't rewritten. A failed or corrupted download never replaces your existing file. To use other hosting, set `LIVEAH_DATA_URL` to a folder URL that serves the same `manifest.json` and `*.json.gz` files.

**Desktop launcher:** a copy of `ah_sync.py` on your Desktop doesn't get updates from `git pull` and has no `download` command. Point the shortcut or `.bat` at the script in this folder instead, for example `uv run "D:\BattlenetGames\World of Warcraft\_forever_\Interface\AddOns\LiveAHPrices\companion\ah_sync.py" download`. The script finds `.env` and `Data\` next to itself, wherever you run it from.

## Advanced: sync with your own API key

This fetches straight from the Blizzard API instead of the shared snapshot. Run these commands in Git Bash from the addon folder.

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

## Maintainer: publishing the shared snapshot

`.github/workflows/publish.yml` runs `ah_sync.py publish` at minute 17 of every hour (and on demand). It fetches houses for us, eu, kr, and tw, writes one `<region>-<house>.json.gz` per house with data and a `manifest.json` (`generated_at`, schema version, per-file sha256 and size, and the status of each region and house), validates them, and uploads them to the release tagged `data`, overwriting the previous assets. Houses with no listings are skipped. If a house or region fails, its last good file stays listed for up to 24 hours, marked `stale`. If nothing could be fetched, or validation fails, the job fails and uploads nothing.

1. In the repo on GitHub: **Settings → Secrets and variables → Actions → New repository secret**. Add `BLIZZARD_CLIENT_ID` and `BLIZZARD_CLIENT_SECRET`. Keep credentials there and nowhere else: never in the repo, the release, or players' machines.
2. Make the repo **public** (Settings → General → Danger Zone). Anonymous release downloads only work for public repos.
3. **Actions → Publish AH data → Run workflow** for the first run. It creates the `data` release if it doesn't exist. Players then download from `https://github.com/a-stjohn/LiveAHPrices/releases/download/data/manifest.json`.
4. GitHub disables scheduled workflows in public repos after 60 days without repository activity. If that happens, re-enable the workflow in the Actions tab or push a commit.

To test locally, put the credentials in `.env`, then run `uv run companion/ah_sync.py publish --out dist`. The output folder must be empty.

Before you share the data, check the Blizzard Developer API Terms of Use (linked from https://develop.battle.net) on redistributing data derived from the API.

## Development

```bash
uv run tests/test_all.py   # fake API payloads -> ah_sync -> PriceData -> addon under a stubbed WoW API (Lua 5.1)
                           # also tests /ahs search (benchmarked on ~7.5k items), /gph gold per hour, the AH scan, and the
                           # publish -> manifest -> download path, all offline (no network, no credentials)
```

## Caveats

- Blizzard hasn't officially documented the Forever API. The paths in `ah_sync.py` are the ones the community confirmed in November 2026, and they may change.
- Every ruleset currently returns the same 15 houses (five Alliance, five Horde, five Blackwater). The PvP / Normal / Roleplay labels that `download --list` shows come from a community mapping, not from the API. If prices don't match what you see at the auctioneer, check that you picked the house for your faction and your character's ruleset.
- For non-commodity stacks, both sides treat the buyout as the price of the whole stack and divide it by the quantity. Herbs, ore, and cloth are commodities and use a true unit price.

## For other addons

`LiveAHPrices_GetPrice(itemID)` returns `{ min, market, qty, at, source }` or `nil`. `source` is `"live"`, `"scan"` or `"API"`.
`LiveAHPrices_Search(text, limit)` returns `{ itemID, ... }, totalMatches`, best match first.
