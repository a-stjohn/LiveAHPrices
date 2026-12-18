# /// script
# requires-python = ">=3.9"
# dependencies = ["lupa"]
# ///
"""End-to-end test: fake API payloads -> ah_sync -> PriceData.lua -> addon under stubbed WoW API (Lua 5.1).
Also covers the shared-data path offline (publish -> manifest/sha256 -> download -> PriceData.lua).
Also covers /ahs search (ranking, narrowing, async name loading, window) and benchmarks it on ~7.5k items,
and the /gph gold-per-hour tracker (loot/money accounting, time, window)."""
import sys, time, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "companion"))
import ah_sync  # noqa: E402

try:
    import lupa.lua51 as lupa_mod
except ImportError:
    import lupa as lupa_mod
    print("WARN: lua51 not available, using default lupa runtime")


class FakeClient:
    region = "us"

    def house(self, ruleset, house_id, if_modified_since=None):
        if if_modified_since == "SAME":
            return None, "SAME"
        return {
            "id": house_id, "name": 'Alliance "Test" House',
            "auctions": [
                {"id": 1, "item": {"id": 4306}, "buyout": 2000, "quantity": 20},   # 100c/u
                {"id": 2, "item": {"id": 4306}, "buyout": 1200, "quantity": 10},   # 120c/u
                {"id": 3, "item": {"id": 9999}, "bid": 50, "quantity": 1},         # bid-only -> skipped
                {"id": 4, "item": {"id": 8218}, "buyout": 43175, "quantity": 1},   # ammo pouch
            ],
            "commodities": {"href": "..."},
        }, "Fri, 27 Nov 2026 13:00:00 GMT"

    def commodities(self, ruleset, house_id):
        return [
            {"id": 10, "item": {"id": 2447}, "unit_price": 500, "quantity": 5},
            {"id": 11, "item": {"id": 2447}, "unit_price": 700, "quantity": 95},
        ]


def test_python():
    h, lm = ah_sync.fetch_house(FakeClient(), 2, 110, None)
    items = h["items"]
    assert 9999 not in items
    # 2447: 100 units, 15% = 15 units -> 5@500 + 10@700 = 9500/15 = 633
    assert items[2447] == ah_sync.ItemPrice(500, 633, 100, 2), items[2447]
    # 4306: 30 units -> target 5 -> all at 100
    assert items[4306] == ah_sync.ItemPrice(100, 100, 30, 2), items[4306]
    assert h["snapshot_at"] == 1795784400, h["snapshot_at"]
    assert ah_sync.fetch_house(FakeClient(), 2, 110, "SAME")[0] is None
    print("python: aggregation OK")
    return ah_sync.render_lua("us", 2, [h])


STUBS = r"""
local now = 1795784400 + 3 * 60
function time() return now end
function wipe(t) for k in pairs(t) do t[k] = nil end return t end
function GetCoinTextureString(c) return string.format("%dg%02ds%02dc", math.floor(c/10000), math.floor(c/100)%100, c%100) end
function BreakUpLargeNumbers(n) return tostring(n) end
printed = {}
function print(...) local t = {...} for i=1,#t do t[i]=tostring(t[i]) end printed[#printed+1] = table.concat(t, " ") end
Enum = { TooltipDataType = { Item = 0 } }
SlashCmdList = {}
function GetBuildInfo() return "1.60.1", "70500", "Nov 1 2026", 16001 end
TooltipDataProcessor = { AddTooltipPostCall = function(_, fn) tooltipHook = fn end }
-- Minimal widget mock: any method not defined below is a no-op, so UI code can run headless.
local eventFrames, updaters = {}, {}
local Widget = {}
local function noop() end
local WidgetMT = { __index = function(_, k) local v = Widget[k]; if v ~= nil then return v end return noop end }
function newWidget(kind) return setmetatable({ kind = kind, shown = true, scripts = {} }, WidgetMT) end
function Widget:SetScript(what, fn)
  self.scripts[what] = fn
  if what == "OnEvent" then eventFrames[#eventFrames + 1] = self end
  if what == "OnUpdate" then updaters[#updaters + 1] = self end
end
function Widget:HookScript(what, fn)
  local old = self.scripts[what]
  self.scripts[what] = old and function(...) old(...); fn(...) end or fn
end
function Widget:GetScript(what) return self.scripts[what] end
Widget.TitleText = false  -- a field, not a method: frames start without one
function Widget:Show() local was = self.shown; self.shown = true; if not was and self.scripts.OnShow then self.scripts.OnShow(self) end end
function Widget:Hide() local was = self.shown; self.shown = false; if was and self.scripts.OnHide then self.scripts.OnHide(self) end end
function Widget:IsShown() return self.shown end
function Widget:SetText(t) self.text = t; if self.scripts.OnTextChanged then self.scripts.OnTextChanged(self, false) end end
function Widget:GetText() return self.text end
function Widget:SetTexture(t) self.texture = t end
function Widget:SetTextColor(r, g, b) self.color = { r, g, b } end
function Widget:CreateFontString() return newWidget("FontString") end
function Widget:CreateTexture() return newWidget("Texture") end
function Widget:SetOwner(owner) self.owner = owner end
function Widget:GetOwner() return self.owner end
function Widget:SetItemByID(id) self.itemID = id end
function CreateFrame(kind, name, parent, template)
  local w = newWidget(kind); w.template = template
  if template == "BasicFrameTemplateWithInset" then w.CloseButton = newWidget("Button") end
  if name then _G[name] = w end
  return w
end
function fire(event, ...) for _, f in ipairs(eventFrames) do f.scripts.OnEvent(f, event, ...) end end
function tick(n) for _ = 1, n or 1 do for _, f in ipairs(updaters) do if f.shown then f.scripts.OnUpdate(f, 0.016) end end end end
-- fake AH: commodity 2447 has two rows, item 4306 has none
C_AuctionHouse = {
  GetNumCommoditySearchResults = function(id) return id == 2447 and 2 or 0 end,
  GetCommoditySearchResultInfo = function(id, i) return ({ {unitPrice=450, quantity=10}, {unitPrice=480, quantity=90} })[i] end,
  GetCommoditySearchResultsQuantity = function(id) return id == 2447 and 100 or 0 end,
  -- item 7777 (a pattern): 5 identical auctions grouped in one row at 26g99s each, plus one at 28g
  GetNumItemSearchResults = function(key) return key.itemID == 7777 and 2 or 0 end,
  GetItemSearchResultInfo = function(key, i)
    if key.itemID == 7777 then return ({ {buyoutAmount=269900, quantity=5}, {buyoutAmount=280000, quantity=1} })[i] end
  end,
}
function newTooltip() local tt = { lines = {} }
  function tt:AddDoubleLine(l, r) self.lines[#self.lines+1] = l .. " | " .. r end
  function tt:AddLine(l) self.lines[#self.lines+1] = l end
  return tt end
function hover(id) local tt = newTooltip(); tooltipHook(tt, { id = id }); return table.concat(tt.lines, "\n") end
-- stack-size support: bag 0 slot 1 holds 20 Peacebloom, slot 2 holds 1
shift = false
function IsShiftKeyDown() return shift end
C_Container = { GetContainerItemInfo = function(bag, slot)
  if bag == 0 and slot == 1 then return { stackCount = 20 } end
  if bag == 0 and slot == 2 then return { stackCount = 1 } end end }
refreshes = 0
-- equipped ammo pouch (item 8218, max stack 1) in bag slot 20: count reports the 2750 arrows inside it
function GetInventoryItemCount(unit, slot) if slot == 20 then return 2750 end return 1 end
C_Item = { GetItemMaxStackSizeByID = function(id) if id == 8218 then return 1 end return id == 2447 and 1000 or nil end }
-- retail-style tooltip that remembers its getter (SetBagItem -> "GetBagItem", bag, slot)
function bagTooltip(id, getterName, ...)
  local tt = newTooltip(); tt.shown = true
  tt.info = { getterName = getterName, getterArgs = { ... } }
  function tt:GetPrimaryTooltipInfo() return self.info end
  function tt:IsShown() return self.shown end
  function tt:RefreshData() refreshes = refreshes + 1; self.lines = {}; tooltipHook(self, { id = id }) end
  tooltipHook(tt, { id = id })
  return tt
end
function text(tt) return table.concat(tt.lines, "\n") end
-- tooltip with no getter info, owned by a bag-slot button (fallback path)
function ownedTooltip(id, bag, slot)
  local tt = newTooltip()
  local owner = { GetBagID = function() return bag end, GetID = function() return slot end }
  function tt:GetOwner() return owner end
  tooltipHook(tt, { id = id })
  return text(tt)
end
"""


def test_lua(price_lua: str):
    lua = lupa_mod.LuaRuntime(unpack_returned_tuples=True)
    print("lua:", lua.eval("_VERSION"))
    lua.execute(STUBS)
    lua.execute(price_lua)
    addon = (ROOT / "LiveAHPrices.lua").read_text()
    loader = lua.eval("function(src) return loadstring(src, 'LiveAHPrices.lua') end")
    chunk = loader(addon)
    assert chunk, "addon failed to compile"
    chunk("LiveAHPrices")
    fire = lua.globals().fire
    hover = lua.globals().hover
    fire("ADDON_LOADED", "LiveAHPrices")
    fire("PLAYER_LOGIN")
    print("login msg:", lua.globals().printed[1])

    t = hover(2447)
    print("--- tooltip 2447 (API)\n" + t)
    assert "AH min | 0g05s00c" in t and "AH market | 0g06s33c" in t and "API 3m ago" in t
    assert hover(123456) == "", "unknown item should add nothing"

    # live search beats API snapshot
    fire("COMMODITY_SEARCH_RESULTS_UPDATED", 2447)
    t = hover(2447)
    print("--- tooltip 2447 (after live AH search)\n" + t)
    assert "AH min | 0g04s50c" in t and "live just now" in t
    # 15 units: 10@450 + 5@480 = 6900/15 = 460
    assert "AH market | 0g04s60c" in t

    # stacks: total by default, unit price while Shift is held
    g = lua.globals()
    tt = g.bagTooltip(2447, "GetBagItem", 0, 1)
    t = g.text(tt)
    print("--- tooltip 2447, stack of 20\n" + t)
    # 20 x 450 = 9000 = 90s; 20 x 460 = 9200 = 92s
    assert "AH min (x20) | 0g90s00c" in t and "AH market (x20) | 0g92s00c" in t, t
    assert "Shift: each" in t, t
    g.shift = True
    fire("MODIFIER_STATE_CHANGED", "LSHIFT", 1)
    t = g.text(tt)
    print("--- same tooltip, Shift held\n" + t)
    assert g.refreshes == 1, "Shift should refresh the open tooltip"
    assert "AH min (each) | 0g04s50c" in t and "AH market (each) | 0g04s60c" in t and "Shift" not in t, t
    g.shift = False
    fire("MODIFIER_STATE_CHANGED", "LSHIFT", 0)
    assert "AH min (x20) | 0g90s00c" in g.text(tt) and g.refreshes == 2
    fire("MODIFIER_STATE_CHANGED", "LCTRL", 1)
    assert g.refreshes == 2, "only Shift triggers a refresh"
    tt.shown = False
    fire("MODIFIER_STATE_CHANGED", "LSHIFT", 1)
    assert g.refreshes == 2, "hidden tooltip is not refreshed"
    # single item in a bag slot, unknown getter (merchant), and owner-button fallback
    t = g.text(g.bagTooltip(2447, "GetBagItem", 0, 2))
    assert "AH min | 0g04s50c" in t and "Shift" not in t, t
    t = g.text(g.bagTooltip(2447, "GetMerchantItem", 3))
    assert "AH min | 0g04s50c" in t, t
    t = g.ownedTooltip(2447, 0, 1)
    assert "AH min (x20) | 0g90s00c" in t, t
    t = g.text(g.bagTooltip(2447, "GetBagItem", 9, 9))   # empty/unknown slot
    assert "AH min | 0g04s50c" in t, t
    # equipped ammo pouch: must not be multiplied by the ammo inside it
    t = g.text(g.bagTooltip(8218, "GetInventoryItem", "player", 20))
    print("--- tooltip 8218, equipped ammo pouch\n" + t)
    assert "(x" not in t and "AH min | " in t, t

    # live search with zero listings
    fire("ITEM_SEARCH_RESULTS_UPDATED", lua.table_from({"itemID": 4306}))
    t = hover(4306)
    print("--- tooltip 4306 (live, none listed)\n" + t)
    assert "none listed (live" in t

    # grouped item auctions: buyoutAmount is per item, so a quantity-5 row is NOT divided by 5
    fire("ITEM_SEARCH_RESULTS_UPDATED", lua.table_from({"itemID": 7777}))
    t = hover(7777)
    print("--- tooltip 7777 (live, 5 grouped auctions + 1)\n" + t)
    assert "AH min | 26g99s00c" in t and "AH market | 26g99s00c" in t and "6 listed" in t, t

    # live rows saved by older versions are discarded once (they may hold the divided price)
    lua3 = lupa_mod.LuaRuntime()
    lua3.execute(STUBS)
    lua3.execute("LiveAHPricesDB = { live = { [7777] = { 5398, 5398, 6, time() } } }")
    lua3.eval("function(src) return loadstring(src) end")(addon)("LiveAHPrices")
    lua3.globals().fire("ADDON_LOADED", "LiveAHPrices")
    db3 = lua3.globals().LiveAHPricesDB
    assert db3.schema == 3 and db3.live[7777] is None, "old live rows should be dropped"
    lua3.execute("LiveAHPricesDB.live[7777] = { 269900, 269900, 6, time() }")
    lua3.globals().fire("ADDON_LOADED", "LiveAHPrices")
    assert db3.live[7777] is not None, "current-schema live rows must be kept"
    print("live schema migration OK")

    # placeholder data file must load cleanly too
    lua2 = lupa_mod.LuaRuntime()
    lua2.execute(STUBS)
    # no PriceData.lua at all (fresh clone, companion never run)
    lua2.eval("function(src) return loadstring(src) end")(addon)("LiveAHPrices")
    lua2.globals().fire("ADDON_LOADED", "LiveAHPrices")
    lua2.globals().fire("PLAYER_LOGIN")
    print("no-data login msg:", lua2.globals().printed[1])
    lua.globals().SlashCmdList.LIVEAHPRICES("status")
    out = "\n".join(str(v) for _, v in sorted(lua.globals().printed.items()) if "Live AH" in str(v))
    print("--- /ahprices status\n" + out)
    assert "items parsed" in out and "Peacebloom (2447):" in out
    # bare /ahprices, "help" and unknown subcommands all list every command
    pr = lua.globals().printed
    for arg in ("", " HELP ", "bogus"):
        n = len(pr)
        lua.globals().SlashCmdList.LIVEAHPRICES(arg)
        out = "\n".join(str(pr[i]) for i in range(n + 1, len(pr) + 1))
        for cmd in ("/ahprices status", "/ahprices scan", "/ahs", "/gph reset", "/gph details"):
            assert cmd in out, (arg, out)
        assert ("unknown command" in out) == (arg == "bogus"), out
    # Forever's client: neither coin formatter exists -> built-in fallback must work
    lua3 = lupa_mod.LuaRuntime()
    lua3.execute(STUBS + "\nGetCoinTextureString = nil; C_CurrencyInfo = nil; BreakUpLargeNumbers = nil")
    lua3.execute(price_lua)
    lua3.eval("function(src) return loadstring(src) end")(addon)("LiveAHPrices")
    lua3.globals().fire("ADDON_LOADED", "LiveAHPrices")
    t3 = lua3.globals().hover(2447)
    print("--- tooltip 2447 (Forever client, fallback coins)\n" + t3)
    assert "UI-SilverIcon" in t3 and "5|T" in t3 and "100 listed" in t3, t3
    # namespaced formatter is preferred when present
    lua3.execute("C_CurrencyInfo = { GetCoinTextureString = function(c) return 'NS' .. c end }")
    assert "NS500" in lua3.globals().hover(2447)
    print("lua: addon OK")


# --------------------------------------------------------------------------- empty / unloaded live results

def test_empty_live_results():
    """Regression: Rugged Leather (8170, a commodity) showed "none listed (live)" over a good API price
    while 5,938 were on the AH. An empty search result must only count as "sold out" when the client
    says the search finished and it was the right kind of search (commodity vs item)."""
    lua = lupa_mod.LuaRuntime(unpack_returned_tuples=True)
    lua.execute(STUBS)
    lua.execute('LiveAHPrices_Data = { generatedAt = time(), defaultHouse = 110, houses = { [110] = '
                '{ name = "Alliance Auction House", snapshotAt = time() - 60, items = "8170:1206:1381:4978:162" } } }')
    lua.execute(r"""
      Enum.ItemCommodityStatus = { Unknown = 0, Item = 1, Commodity = 2 }
      ah = { loaded = false, rows = {} }   -- fake AH state for commodity 8170
      C_AuctionHouse = {
        GetItemCommodityStatus = function(key) return key.itemID == 8170 and 2 or 1 end,
        HasFullCommoditySearchResults = function(id) return ah.loaded end,
        HasFullItemSearchResults = function(key) return true end,
        GetNumCommoditySearchResults = function(id) return ah.loaded and #ah.rows or 0 end,
        GetCommoditySearchResultInfo = function(id, i) return ah.rows[i] end,
        GetCommoditySearchResultsQuantity = function(id)
          local n = 0 for _, r in ipairs(ah.loaded and ah.rows or {}) do n = n + r.quantity end return n end,
        GetNumItemSearchResults = function(key) return 0 end,   -- item search never returns commodities
        GetItemSearchResultInfo = function(key, i) end,
      }
      LiveAHPricesDB = { schema = 2, live = {
        [8170] = { 0, 0, 0, time() },          -- bad row saved by an older version
        [2447] = { 450, 460, 100, time() },    -- good row, must survive the migration
      } }
    """)
    lua.eval("function(src) return loadstring(src, 'LiveAHPrices.lua') end")((ROOT / "LiveAHPrices.lua").read_text())("LiveAHPrices")
    g = lua.globals()
    g.fire("ADDON_LOADED", "LiveAHPrices")
    db = g.LiveAHPricesDB
    assert db.schema == 3 and db.live[8170] is None and db.live[2447] is not None, "bad 'none listed' rows are dropped once"

    def tip():
        return g.hover(8170)

    api = "AH min | 0g12s06c"
    assert api in tip() and "API" in tip(), tip()
    # an item-search event for a commodity has no rows, but that says nothing about the commodity
    g.fire("ITEM_SEARCH_RESULTS_UPDATED", lua.table_from({"itemID": 8170}))
    assert api in tip() and "none listed" not in tip(), "item search must not mark a commodity sold out:\n" + tip()
    # commodity search event that fires before the results have loaded
    g.fire("COMMODITY_SEARCH_RESULTS_UPDATED", 8170)
    assert api in tip() and "none listed" not in tip(), "unloaded commodity search must not be saved:\n" + tip()
    # results arrive: live price wins
    lua.execute("ah.loaded = true; ah.rows = { {unitPrice=1379, quantity=5938} }")
    g.fire("COMMODITY_SEARCH_RESULTS_UPDATED", 8170)
    t = tip()
    assert "AH min | 0g13s79c" in t and "5938 listed" in t and "live just now" in t, t
    # genuinely sold out (search complete, nothing listed) is still reported
    lua.execute("ah.rows = {}")
    g.fire("COMMODITY_SEARCH_RESULTS_UPDATED", 8170)
    assert "none listed (live" in tip(), tip()
    print("lua: empty/unloaded live results OK")


# --------------------------------------------------------------------------- /ahs search

SEARCH_STUBS = r"""
local clockNow = time()
function GetTime() return clockNow end
function advance(sec) clockNow = clockNow + sec end
function debugprofilestop() return os.clock() * 1000 end
timers = {}
C_Timer = { After = function(d, fn) timers[#timers + 1] = fn end }
UIParent = newWidget("Frame")
GameTooltip = newWidget("GameTooltip")
UISpecialFrames = {}
ITEM_QUALITY_COLORS = { [1] = { r = 1, g = 1, b = 1 }, [2] = { r = 0.1, g = 1, b = 0 } }
clicked = nil
function HandleModifiedItemClick(link) clicked = link end
itemNames = {}     -- what the client has cached
serverNames = {}   -- what it only gets after asking the server
requested = {}
C_Item.GetItemNameByID = function(id) return itemNames[id] end
C_Item.RequestLoadItemDataByID = function(id) requested[id] = (requested[id] or 0) + 1 end
C_Item.GetItemQualityByID = function(id) return 1 end
C_Item.GetItemIconByID = function(id) return 134400 + id end
C_Item.GetItemInfo = function(id) local n = itemNames[id]; if n then return n, "|cffffffff|Hitem:" .. id .. "::::|h[" .. n .. "]|h|r" end end
function serverAnswers(id, ok)
  if ok then itemNames[id] = serverNames[id] end
  fire("ITEM_DATA_LOAD_RESULT", id, ok)
end
function ids(list) local t = {} for i, id in ipairs(list) do t[i] = tostring(id) end return table.concat(t, ",") end
"""

SEARCH_ITEMS = {
    2589: "Linen Cloth", 2592: "Wool Cloth", 4306: "Silk Cloth", 4338: "Mageweave Cloth",
    14047: "Runecloth", 12345: "Cloth", 2447: "Peacebloom", 765: "Silverleaf", 2449: "Earthroot",
    2770: "Copper Ore", 2771: "Tin Ore", 2772: "Iron Ore", 2840: "Copper Bar", 3858: "Mithril Ore",
    5000: "Lion's Mane", 99999: None,
}
UNCACHED = {3858: "Mithril Ore"}       # client has to ask the server
NEVER = {99999}                        # server says the item doesn't exist


def load_search_runtime(items: dict, files=("LiveAHPrices.lua", "Search.lua"), blob=None, extra=""):
    lua = lupa_mod.LuaRuntime(unpack_returned_tuples=True)
    lua.execute(STUBS)
    lua.execute(SEARCH_STUBS)
    if extra:
        lua.execute(extra)
    blob = blob or ";".join(f"{i}:100:120:5:1" for i in sorted(items))
    lua.execute(f'LiveAHPrices_Data = {{ generatedAt = 1795784400, defaultHouse = 110, houses = {{ [110] = '
                f'{{ name = "Alliance Auction House", snapshotAt = 1795784400, items = "{blob}" }} }} }}')
    g = lua.globals()
    loader = lua.eval("function(src, name) return loadstring(src, name) end")
    ns = lua.table()
    for fname in files:
        chunk = loader((ROOT / fname).read_text(), fname)
        assert chunk, f"{fname} failed to compile"
        chunk("LiveAHPrices", ns)
    return lua, g, ns


def test_search():
    lua, g, ns = load_search_runtime(SEARCH_ITEMS)
    for i, n in SEARCH_ITEMS.items():
        if n and i not in UNCACHED:
            g.itemNames[i] = n
    for i, n in UNCACHED.items():
        g.serverNames[i] = n
    fire, S = g.fire, ns.Search
    fire("ADDON_LOADED", "LiveAHPrices")
    fire("PLAYER_LOGIN")
    assert len(g.timers) == 1, "indexing should be scheduled after login, not run during it"
    g.timers[1]()                          # login delay elapses -> Start()
    g.tick(3)
    named, todo = S.Status()
    assert named == 14 and todo == 2, (named, todo)  # Mithril + 99999 waiting on the server
    assert g.requested[3858] == 1 and g.requested[99999] == 1

    q = lambda text: g.ids(S.Query(text))
    names = lambda text: [SEARCH_ITEMS[i] for i in S.Query(text).values()]

    # ranking: exact, then prefix, then word start, then anywhere; A-Z inside each group
    assert names("cloth") == ["Cloth", "Linen Cloth", "Mageweave Cloth", "Silk Cloth", "Wool Cloth", "Runecloth"], names("cloth")
    assert names("si") == ["Silk Cloth", "Silverleaf"], names("si")
    assert names("CLOTH wool") == ["Wool Cloth"]                     # any word order, case-insensitive
    assert names("  copper   ore ") == ["Copper Ore"]
    assert names("lions") == ["Lion's Mane"] and names("lion's") == ["Lion's Mane"]
    assert names("ore") == ["Copper Ore", "Iron Ore", "Tin Ore"]     # Mithril not named yet
    assert names("2447")[0] == "Peacebloom"                          # item id lookup
    assert q("") == "" and q("zzz") == ""

    # narrowing (typing more letters) must give exactly what a fresh search gives
    for word in ("copper bar", "mageweave", "earthroot", "c l o"):
        for k in range(1, len(word) + 1):
            typed = q(word[:k])
            q("xyz-reset")
            assert typed == q(word[:k]), word[:k]

    # the server answers: Mithril becomes searchable, the unknown item is dropped
    g.serverAnswers(3858, True)
    g.serverAnswers(99999, False)
    g.tick(1)
    assert names("ore") == ["Copper Ore", "Iron Ore", "Mithril Ore", "Tin Ore"], names("ore")
    assert S.Status()[1] == 0

    # an item first seen in a live AH search (not in the API data) is indexed too
    g.itemNames[4338 + 1] = "Bolt of Mageweave"
    fire("ITEM_SEARCH_RESULTS_UPDATED", lua.table_from({"itemID": 4339}))
    g.tick(1)
    assert "4339" in q("bolt"), q("bolt")

    # public API with a limit
    res, total = g.LiveAHPrices_Search("cloth", 2)
    assert total == 6 and len(res) == 2

    # window: /ahs <text>, rows, tooltip, shift-click, scrolling, toggle
    slash = g.SlashCmdList.LIVEAHPRICESSEARCH
    slash("silk")
    f = g.LiveAHPricesSearchFrame
    assert f.shown and f.box.text == "silk"
    r1 = f.rows[1]
    assert r1.name.text == "Silk Cloth" and r1.itemID == 4306 and r1.shown
    assert r1.min.text == "0g01s00c" and r1.market.text == "0g01s20c" and r1.qty.text == "5", (r1.min.text, r1.qty.text)
    assert not f.rows[2].shown
    print("--- /ahs silk:", r1.name.text, "|", f.status.text)
    r1.scripts.OnEnter(r1)
    assert g.GameTooltip.itemID == 4306
    r1.scripts.OnClick(r1)
    assert "Hitem:4306" in g.clicked
    f.box.SetText(f.box, "o")              # typing in the box: 15 hits, 14 rows
    assert f.rows[1].name.text == "Bolt of Mageweave" and f.status.text.startswith("1-14 of 15"), f.status.text
    f.list.scripts.OnMouseWheel(f.list, -1)  # scroll down (clamped to the last page)
    assert f.rows[1].name.text == "Copper Ore" and f.status.text.startswith("2-15 of 15"), f.status.text
    assert f.thumb.shown
    slash("|cffffffff|Hitem:2447::::|h[Peacebloom]|h|r")   # shift-clicked link
    assert f.box.text == "Peacebloom" and f.rows[1].itemID == 2447
    slash("")
    assert not f.shown, "/ahs with no text toggles the window"
    slash("")
    assert f.shown and f.rows[1].itemID == 2447, "reopening keeps the last search"
    f.CloseButton.scripts.OnClick(f.CloseButton)
    assert not f.shown, "the X hides the window directly (HideUIPanel is blocked in combat)"
    slash("help")
    assert not f.shown and "/gph details" in str(g.printed[len(g.printed)]), "/ahs help prints help, not a search"
    print("lua: search OK")


def bench_search():
    """~7.5k items (the real snapshot has ~7k) with made-up names: index build + per-keystroke cost."""
    import random
    rnd = random.Random(7)
    words = ("Linen Wool Silk Mageweave Rune Felcloth Copper Tin Iron Mithril Thorium Bronze Steel Arcanite "
             "Peacebloom Silverleaf Earthroot Mageroyal Briarthorn Bruiseweed Kingsblood Goldthorn Firebloom "
             "Leather Hide Scale Ore Bar Bolt Cloth Potion Elixir Flask Scroll Bracers Boots Gloves Belt "
             "Helm Shoulders Cloak Robe Vest Ring Amulet Sword Axe Mace Dagger Staff Bow Gun Shield of the "
             "Bear Eagle Monkey Owl Tiger Wolf Falcon Whale Gorilla Boar Agility Strength Stamina").split()
    items = {}
    for i in range(7500):
        items[1000 + i * 37] = " ".join(rnd.choice(words) for _ in range(rnd.randint(1, 4)))
    lua, g, ns = load_search_runtime(items)
    for i, n in items.items():
        g.itemNames[i] = n
    g.fire("ADDON_LOADED", "LiveAHPrices")
    S = ns.Search
    clock = lua.eval("function() return os.clock() end")

    t0 = clock()
    S.Start()
    frame_ms = []
    more = True
    while more:
        f0 = clock()
        more = S.Work(3)
        frame_ms.append((clock() - f0) * 1000)
        g.advance(0.016)
    build = (clock() - t0) * 1000
    frames = len(frame_ms)
    named = S.Status()[0]
    assert named == 7500

    def timed(text, reps=20):
        t = clock()
        for _ in range(reps):
            S.Query("reset!")        # defeat narrowing so this is a full scan
            S.Query(text)
        return (clock() - t) * 1000 / reps

    worst = 0.0
    report = []
    for text in ("e", "s", "silk", "silk cloth", "of the", "bracers of the bear", "12345", "zzz"):
        ms = timed(text)
        worst = max(worst, ms)
        report.append(f"{text!r} {ms:.2f}ms ({len(S.Query(text))} hits)")
    # typing a word letter by letter (narrowing kicks in after the first letter)
    S.Query("reset!")
    t = clock()
    word = "mithril bar"
    for k in range(1, len(word) + 1):
        S.Query(word[:k])
    typing = (clock() - t) * 1000 / len(word)
    print(f"bench: indexed {named} names in {build:.0f}ms over {frames} frames, worst frame {max(frame_ms):.1f}ms")
    print("bench: full-scan query: " + ", ".join(report))
    print(f"bench: typing {word!r}: {typing:.2f}ms per keystroke")
    assert worst < 50 and typing < 25 and max(frame_ms) < 25, "search got slow"


# --------------------------------------------------------------------------- /gph gold per hour

GPH_STUBS = r"""
local wall = time()
function time() return wall end
function wait(sec) wall = wall + sec; advance(sec) end      -- wall clock and GetTime together
money = 100000
function GetMoney() return money end
function earn(c) money = money + c; fire("PLAYER_MONEY") end
function UnitName() return "Farmer" end
function GetRealmName() return "Forever" end
LOOT_ITEM_SELF = "You receive loot: %s."
LOOT_ITEM_SELF_MULTIPLE = "You receive loot: %sx%d."
sellPrices = { [2447] = 10, [2589] = 13, [4306] = 150, [5000] = 97 }
C_Item.GetItemInfo = function(id)
  local n = itemNames[id]
  if n then return n, "|cffffffff|Hitem:" .. id .. "::::|h[" .. n .. "]|h|r", 1, 1, 1, "", "", 20, "", 134400, sellPrices[id] end
end
function link(id, name) return "|cffffffff|Hitem:" .. id .. "::::::::60:::::|h[" .. name .. "]|h|r" end
cursor = nil                        -- { id, n } of the item held on the cursor
function GetCursorInfo() if cursor then return "item", cursor.id end end
C_Cursor = { GetCursorItem = function() return cursor and { n = cursor.n } end }
C_Item.GetStackCount = function(loc) return loc.n end
function hooksecurefunc(t, name, fn)
  if type(t) == "string" then t, name, fn = _G, t, name end
  local orig = t[name] or function() end
  t[name] = function(...) local r = orig(...); fn(...); return r end
end
C_Container.SplitContainerItem = function(bag, slot, count) cursor = { id = cursor and cursor.id, n = count } end
bags = {}                           -- ["bag:slot"] = { itemID, stackCount }
local slotInfo = C_Container.GetContainerItemInfo
C_Container.GetContainerItemInfo = function(bag, slot) return bags[bag .. ":" .. slot] or slotInfo(bag, slot) end
C_Container.PickupContainerItem = function(bag, slot)
  local it = bags[bag .. ":" .. slot]
  cursor = it and { id = it.itemID, n = it.stackCount }
end
function DeleteCursorItem() cursor = nil end
function pickup(id, n) cursor = { id = id, n = n }; fire("CURSOR_CHANGED") end
function split(id, n) cursor = { id = id, n = 99 }; C_Container.SplitContainerItem(0, 1, n); fire("CURSOR_CHANGED") end
function delete() DeleteCursorItem(); fire("CURSOR_CHANGED") end
function loot(id, name, n) fire("CHAT_MSG_LOOT", "You receive loot: " .. link(id, name) .. (n and ("x" .. n) or "") .. ".") end
"""


def test_gph():
    # 2447: AH market 6s; 2589: none listed (vendor 13c); 4306: AH market 12s; 9999: no price at all
    blob = "2447:500:600:100:5;2589:0:0:0:0;4306:1100:1200:30:3;5000:90:100:40:4"
    lua, g, ns = load_search_runtime({}, files=("LiveAHPrices.lua", "Gph.lua"), blob=blob, extra=GPH_STUBS)
    for i, n in {2447: "Peacebloom", 2589: "Linen Cloth", 4306: "Silk Cloth", 9999: "Quest Thing", 5000: "Light Leather"}.items():
        g.itemNames[i] = n
    G = ns.Gph
    fire = g.fire
    same = lua.eval("rawequal")
    slash = g.SlashCmdList.LIVEAHPRICESGPH
    slash("")
    assert "logged in" in str(g.printed[len(g.printed)]), "before login there's no session"
    fire("ADDON_LOADED", "LiveAHPrices")
    fire("PLAYER_LOGIN")
    s = G.Session()
    assert s.coin == 0 and s.elapsed == 0 and not s.paused
    assert same(g.LiveAHPricesDB.gph["Farmer-Forever"], s)

    # loot parsing: single, multiple, other players, numbered-arg locales, count-first locales
    pat, first = G.ToPattern("Vous recevez le butin : %s.")
    assert pat == "^Vous recevez le butin : (.+)%.$" and not first, pat
    pat, first = G.ToPattern("%2$d x %1$s erhalten.")
    assert first and lua.eval("string.match")("3 x [Foo] erhalten.", pat) == ("3", "[Foo]"), pat

    g.wait(900)
    g.loot(2447, "Peacebloom", 5)                 # 5 x 6s = 30s
    g.loot(2589, "Linen Cloth")                   # none on AH -> vendor 13c
    g.loot(2589, "Linen Cloth", 2)
    g.loot(9999, "Quest Thing")                   # no value
    g.loot(5000, "Light Leather", 2)              # AH 1s each, vendor 97c
    fire("CHAT_MSG_LOOT", "Bob receives loot: " + g.link(4306, "Silk Cloth") + "x20.")   # not ours
    g.earn(5000)                                  # looted 50s
    fire("MERCHANT_SHOW")
    g.earn(300)                                   # sold greys: not counted
    g.earn(-2000)                                 # repair: not counted
    fire("MERCHANT_CLOSED")
    g.earn(-50)                                   # money right after closing still belongs to the vendor
    g.wait(5)
    g.earn(-100)                                  # flight
    fire("MAIL_SHOW")
    g.earn(1000000)                               # AH sale collected from the mailbox
    fire("MAIL_CLOSED")
    g.wait(895)                                   # 30 minutes in total
    t = G.Totals()
    assert s["items"][2447] == 5 and s["items"][2589] == 3 and s["items"][9999] == 1 and s["items"][4306] is None
    assert t.coin == 5000 and t.itemValue == 5 * 600 + 2 * 100 + 3 * 13 and t.itemCount == 11, (t.coin, t.itemValue)
    assert s.vendorIn == 300 and s.vendorOut == 2050 and s.spent == 100 and s.transferIn == 1000000
    assert t.elapsed == 1800 and t.total == 8239 and t.rate == 16478, (t.elapsed, t.total, t.rate)
    items = t["items"]
    assert [items[i].id for i in range(1, 5)] == [2447, 5000, 2589, 9999]
    assert items[1].ah == 600 and items[1].vendor == 10 and items[3].src == "vendor" and items[4].src is None
    assert g.LiveAHPrices_GetGoldPerHour() == (16478, 8239, 1800)

    # window: /gph toggles it, + opens the breakdown
    slash("")
    f = g.LiveAHPricesGphFrame
    assert f.shown and g.LiveAHPricesDB.gphUI.shown
    assert f.rate.text.startswith("1g65s00c"), f.rate.text           # 16478c rounded to the silver
    assert "30m 00s played" in f.sub.text and "0g82s39c total" in f.sub.text, f.sub.text
    assert not f.pause.shown and f.toggle.text == "+"
    f.toggle.scripts.OnClick(f.toggle)
    assert f.toggle.text == "-" and f.pause.shown and f.reset.shown
    rows = [(r.left.text, r.mid.text if r.mid.shown else "", r.right.text) for r in f.rows.values() if r.shown]
    print("--- /gph details")
    for left, mid, right in rows:
        print(f"  {left:<60} {mid:>12} {right}")
    assert rows[0] == ("Coin looted", "", "0g50s00c")
    assert rows[1] == ("Items looted (11)", "", "0g32s39c")
    assert rows[2] == ("", "|cffffd100AH|r", "|cffffd100Vendor|r")
    # AH counts, vendor shown dimmed
    assert "[Peacebloom]" in rows[3][0] and rows[3][0].endswith(" x5") and rows[3][1:] == ("0g30s00c", "|cff9999990g00s50c|r")
    # vendor pays 97c vs 100c on the AH: after the 5% cut vendoring is as good -> green
    assert "[Light Leather]" in rows[4][0] and rows[4][1:] == ("0g02s00c", "|cff40ff400g01s94c|r"), rows[4]
    # nothing on the AH: vendor counts
    assert "[Linen Cloth]" in rows[5][0] and rows[5][1:] == ("|cff999999-|r", "0g00s39c"), rows[5]
    assert "[Quest Thing]" in rows[6][0] and rows[6][1:] == ("|cff999999-|r", "|cff999999-|r")
    assert rows[7][0].endswith("Not counted|r")
    assert rows[8][0] == "Vendor sales, repairs" and "+0g03s00c" in rows[8][2] and "0g20s50c" in rows[8][2]
    assert rows[9][0] == "Mail, AH, trade" and rows[10] == ("Other spending", "", "|cffff7070-|r0g01s00c")
    r = f.rows[4]
    r.scripts.OnEnter(r)
    assert g.GameTooltip.itemID == 2447
    g.shift = True
    r.scripts.OnClick(r)
    g.shift = False
    assert "Hitem:2447" in g.clicked and not G.Totals().excludedCount

    # a plain click toggles an item off: it stays listed, greyed, but leaves the total
    r.scripts.OnClick(r)
    t = G.Totals()
    assert s.excluded[2447] and t.excludedCount == 1 and t.itemValue == 2 * 100 + 3 * 13 and t.itemCount == 6
    assert t.total == 5239 and t.rate == 10478, (t.total, t.rate)
    assert "1 item excluded" in f.sub.text and "0g52s39c total" in f.sub.text, f.sub.text
    assert f.rows[4].left.text == "|cff999999[Peacebloom] x5 (off)|r" and f.rows[4].itemID == 2447, f.rows[4].left.text
    assert f.rows[4].mid.text == "|cff9999990g30s00c|r"
    g.loot(2447, "Peacebloom")                    # more of it stays off
    assert G.Totals().total == 5239
    r.scripts.OnClick(r)
    assert s.excluded[2447] is None and G.Totals().total == 8239 + 600 and "excluded" not in f.sub.text
    s["items"][2447] = 5

    # deleting looted items takes them off, never more than were looted this session
    g.loot(4306, "Silk Cloth", 10)
    g.split(4306, 3)
    g.delete()
    assert s["items"][4306] == 7
    g.pickup(4306, 20)                            # 7 looted + 13 already in the bags
    g.delete()
    assert s["items"][4306] is None and s.links[4306] is None
    assert not any("Silk Cloth" in r.left.text for r in f.rows.values() if r.shown)
    g.pickup(2447, 5)
    g.cursor = None
    fire("CURSOR_CHANGED")                        # put back down: a later delete isn't this item
    g.DeleteCursorItem()
    assert s["items"][2447] == 5
    g.pickup(2589, None)                          # unknown count: the whole item goes
    g.delete()
    assert s["items"][2589] is None
    g.loot(2589, "Linen Cloth")
    g.loot(2589, "Linen Cloth", 2)
    assert G.Totals().total == 8239
    # an addon (DeleteCheapestItem) picks up and deletes at once: CURSOR_CHANGED only arrives afterwards
    g.loot(4306, "Silk Cloth", 10)
    g.bags["1:4"] = lua.table_from({"itemID": 4306, "stackCount": 4})
    lua.execute("C_Container.PickupContainerItem(1, 4); DeleteCursorItem()")
    fire("CURSOR_CHANGED")
    assert s["items"][4306] == 6
    lua.execute("C_Container.PickupContainerItem(1, 4); DeleteCursorItem()")
    lua.execute("C_Container.PickupContainerItem(1, 4); DeleteCursorItem()")
    assert s["items"][4306] is None
    g.bags["1:4"] = None
    # the cursor reads empty while the delete box is up; the item is pinned when the box opens
    g.loot(4306, "Silk Cloth", 10)
    g.pickup(4306, 4)
    g.cursor = None
    fire("CURSOR_CHANGED")
    fire("DELETE_ITEM_CONFIRM", "Silk Cloth")
    g.DeleteCursorItem()
    assert s["items"][4306] == 6
    # put down earlier, then a different item's box: the old pickup isn't it
    g.pickup(4306, 6)
    g.cursor = None
    fire("CURSOR_CHANGED")
    fire("DELETE_ITEM_CONFIRM", "Peacebloom")
    g.DeleteCursorItem()
    assert s["items"][4306] == 6
    s["items"][4306] = None
    assert G.Totals().total == 8239

    # more than 8 kinds of item: the rest are summed in one row
    for i in range(10):
        g.loot(20000 + i, f"Junk {i}")
    G.Refresh()
    rows = [r.left.text for r in f.rows.values() if r.shown]
    assert any("+ 6 more" in x for x in rows), rows
    # an excluded item past the first 8 still gets its own row, so it can be turned back on
    s.excluded[20009] = True
    G.Refresh()
    rows = [r.left.text for r in f.rows.values() if r.shown]
    assert any("+ 5 more" in x for x in rows) and any("[Junk 9] (off)" in x for x in rows), rows
    s.excluded[20009] = None

    # pause: no time, loot or coin counted
    f.pause.scripts.OnClick(f.pause)
    assert s.paused and f.pause.text == "Resume" and "Paused" in f.sub.text
    before = G.Totals().total
    g.wait(600)
    g.loot(2447, "Peacebloom", 50)
    g.earn(99999)
    assert G.Totals().elapsed == 1800 and G.Totals().total == before
    f.pause.scripts.OnClick(f.pause)
    assert not s.paused

    # the logout countdown stops the clock; cancelling it gives that time back
    fire("PLAYER_CAMPING")
    g.wait(10)
    assert G.Totals().elapsed == 1800
    fire("LOGOUT_CANCEL")
    assert G.Totals().elapsed == 1810
    # a cancel we never hear about: the clock catches up once the countdown is long over
    fire("PLAYER_CAMPING")
    g.wait(31)
    g.tick(70)                      # a full 1s OnUpdate tick
    assert G.Totals().elapsed == 1841
    g.wait(19)
    assert G.Totals().elapsed == 1860

    # logged out time never counts; the session survives logout/reload
    fire("PLAYER_CAMPING")
    g.wait(20)
    assert G.Totals().elapsed == 1860
    fire("PLAYER_LOGOUT")
    assert s.elapsed == 1860 and s.since is None
    g.wait(36000)
    fire("PLAYER_LOGIN")
    assert same(G.Session(), s)
    g.wait(40)
    assert G.Totals().elapsed == 1900

    # party loot shares: coin that arrives without a PLAYER_MONEY still counts
    coin = s.coin
    g.money = g.money + 1234
    fire("CHAT_MSG_MONEY", "Your share of the loot is 12 Silver, 34 Copper.")
    assert s.coin == coin + 1234
    g.money = g.money + 500                       # no event at all: picked up on the next tick
    g.tick(70)
    assert s.coin == coin + 1734
    g.earn(0)
    assert s.coin == coin + 1734                  # never counted twice

    # zoning into an instance: GetMoney() reads 0 for a moment, then the balance (plus a little loot)
    coin, spent, balance = s.coin, s.spent, g.money
    g.money = 0
    g.tick(70)
    g.money = balance + 4600
    g.tick(70)
    assert s.coin == coin + 4600 and s.spent == spent, (s.coin - coin, s.spent - spent)
    # the balance not loaded yet at login: the first real reading is the baseline, not loot
    fire("PLAYER_LOGOUT")
    g.money = 0
    fire("PLAYER_LOGIN")
    g.tick(70)
    g.money = balance + 4600
    g.tick(70)
    g.earn(100)
    assert s.coin == coin + 4700 and s.spent == spent
    # spending down to exactly 0 is real when PLAYER_MONEY says so
    g.earn(-g.money)
    assert s.spent == spent + balance + 4700
    g.earn(balance)
    assert s.coin == coin + 4700 + balance

    # reset needs a second click within 3 seconds
    f.reset.scripts.OnClick(f.reset)
    assert same(G.Session(), s) and f.reset.text == "Sure?"
    g.wait(4)
    G.Refresh()
    assert f.reset.text == "Reset"
    f.reset.scripts.OnClick(f.reset)
    f.reset.scripts.OnClick(f.reset)
    s2 = G.Session()
    assert not same(s2, s) and s2.coin == 0 and len(list(s2["items"].keys())) == 0 and G.Totals().elapsed == 0
    assert same(g.LiveAHPricesDB.gph["Farmer-Forever"], s2)

    # slash commands
    slash("pause")
    assert s2.paused
    slash("resume")
    assert not s2.paused
    slash("hide")
    assert not f.shown and not g.LiveAHPricesDB.gphUI.shown
    slash("bogus")
    assert "/gph details" in str(g.printed[len(g.printed)])
    assert any('unknown command "/gph bogus"' in str(v) for v in g.printed.values())
    n = len(g.printed)
    slash("help")
    assert "/ahprices status" in "".join(str(g.printed[i]) for i in range(n + 1, len(g.printed) + 1))
    print("lua: gold per hour OK")


# --------------------------------------------------------------------------- shared data: publish / download
# All offline: fake clients, a fake urlopen and a local folder standing in for the GitHub release.

import io, json, shutil, urllib.error, urllib.request  # noqa: E402

LM = "Fri, 27 Nov 2026 13:00:00 GMT"
NOW = 1795784400 + 600
BASE = "https://example.invalid/releases/download/data/"


def _listings(n, price=100):
    return [{"id": i, "item": {"id": 1000 + i}, "buyout": price + i, "quantity": 1} for i in range(n)]


class FakePublishClient(FakeClient):
    """spec[region] = Exception | {house_id: "FAKE" | payload dict | Exception}"""

    def __init__(self, region, spec):
        self.region, self.spec = region, spec

    def houses(self, ruleset):
        s = self.spec[self.region]
        if isinstance(s, Exception):
            raise s
        return [{"id": hid, "name": f"House {hid}"} for hid in s]

    def house(self, ruleset, house_id, if_modified_since=None):
        v = self.spec[self.region][house_id]
        if isinstance(v, Exception):
            raise v
        if v == "FAKE":
            return FakeClient.house(self, ruleset, house_id, if_modified_since)
        return v, LM


def _spec(**over):
    spec = {
        "us": {110: "FAKE",
               111: {"name": "Big", "auctions": _listings(300), "commodities": []},
               112: {"name": "Hardcore", "commodities": []},                       # no "auctions" key at all
               113: ah_sync.ApiError("HTTP 503 for x", status=503)},
        "eu": {200: {"name": "EU", "auctions": [{"id": 1, "item": {"id": 5}, "bid": 9, "quantity": 1}] + _listings(5),
                     "commodities": []}},
        "kr": ah_sync.ApiError("HTTP 404 for /data/wow/ruleset/2/auctions/", status=404),
        "tw": {},
    }
    spec.update(over)
    return spec


def _publish(out, spec, now=NOW, previous=None):
    logs = []
    code = ah_sync.publish(lambda r: FakePublishClient(r, spec), ah_sync.REGIONS, 2, out,
                           previous=previous, now=now, log=logs.append)
    return code, logs


def _fetcher(folder: Path, calls=None):
    def fetch(url):
        assert url.startswith(BASE), url
        if calls is not None:
            calls.append(url[len(BASE):])
        p = folder / url[len(BASE):]
        if not p.is_file():
            raise ah_sync.ApiError(f"HTTP 404 for {url}", status=404)
        return p.read_bytes()
    return fetch


class _Resp:
    def __init__(self, body):
        self._body, self.headers = body, {}

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_retries():
    sleeps = []
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise ah_sync.ApiError("HTTP 503", status=503)
        return "ok"
    assert ah_sync.call_with_retries(flaky, retries=4, backoff=2, sleep=sleeps.append) == "ok"
    assert sleeps == [2, 4], sleeps

    sleeps.clear()
    once = []

    def throttled():
        once.append(1)
        if len(once) == 1:
            raise ah_sync.ApiError("HTTP 429", status=429, retry_after="7")
        return 1
    ah_sync.call_with_retries(throttled, sleep=sleeps.append)
    assert sleeps == [7.0], sleeps

    sleeps.clear()
    try:
        ah_sync.call_with_retries(lambda: (_ for _ in ()).throw(ah_sync.ApiError("HTTP 404", status=404)),
                                  sleep=sleeps.append)
        raise AssertionError("404 should not be retried")
    except ah_sync.ApiError as e:
        assert e.status == 404 and sleeps == []

    try:
        ah_sync.call_with_retries(lambda: (_ for _ in ()).throw(urllib.error.URLError("down")),
                                  retries=2, backoff=1, sleep=sleeps.append)
        raise AssertionError("should give up")
    except urllib.error.URLError:
        assert sleeps == [1, 2], sleeps

    # Real BlizzardClient.get path (fake urlopen): 503 with Retry-After, then success; trailing slash kept.
    seen, sleeps = [], []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        seen.append(url)
        if url.startswith(ah_sync.TOKEN_URL):
            return _Resp(json.dumps({"access_token": "fake-token", "expires_in": 3600}).encode())
        if sum("auctions" in u for u in seen) == 1:
            raise urllib.error.HTTPError(url, 503, "busy", {"Retry-After": "3"}, io.BytesIO(b"busy"))
        return _Resp(json.dumps({"auctions": [{"id": 110, "name": "A"}]}).encode())
    orig = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        c = ah_sync.RetryingClient("fake-id", "fake-secret", "us", min_interval=0, sleep=sleeps.append)
        assert c.houses(2) == [{"id": 110, "name": "A"}]
    finally:
        urllib.request.urlopen = orig
    assert sleeps == [3.0], sleeps
    assert "/data/wow/ruleset/2/auctions/?namespace=dynamic-forever-us" in seen[-1], seen[-1]
    print("shared: retries/backoff OK")


def test_compaction():
    h, _ = ah_sync.fetch_house(FakeClient(), 2, 110, None)
    a = ah_sync.encode_house_file("us", 2, h)
    assert a == ah_sync.encode_house_file("us", 2, h), "encoding must be deterministic"
    doc = ah_sync.decode_house_file(a)
    assert doc["region"] == "us" and doc["house"]["items"] == h["items"]
    # Same input -> byte-identical PriceData.lua whether it came from sync or from a downloaded file.
    assert ah_sync.render_lua("us", 2, [doc["house"]], generated_at=NOW) == \
        ah_sync.render_lua("us", 2, [h], generated_at=NOW)
    for bad in (b"not gzip", a[:-5], ah_sync.gzip.compress(b'{"schema":1}'),
                ah_sync.gzip.compress(json.dumps({"schema": 1, "region": "us", "ruleset": 2, "items": "1:2:3",
                                                  "house": {"id": 1, "name": "x", "snapshot_at": 1}}).encode())):
        try:
            ah_sync.decode_house_file(bad)
            raise AssertionError(f"accepted bad file {bad[:20]!r}")
        except ValueError:
            pass
    print("shared: compaction OK")
    return h


def test_publish(tmp: Path):
    d1 = tmp / "run1"
    code, logs = _publish(d1, _spec())
    assert code == 0, logs
    m = json.loads((d1 / "manifest.json").read_text())
    assert m["schema"] == 1 and m["generated_at"] == "2026-11-27T13:10:00Z" and m["generated_at_unix"] == NOW
    assert sorted(p.name for p in d1.iterdir()) == ["eu-200.json.gz", "manifest.json", "us-110.json.gz", "us-111.json.gz"]
    us = m["regions"]["us"]
    assert us["status"] == "partial"
    assert us["houses"]["112"]["status"] == "empty" and "file" not in us["houses"]["112"]
    assert us["houses"]["113"]["status"] == "failed" and "503" in us["houses"]["113"]["error"]
    assert m["regions"]["kr"]["status"] == "failed" and m["regions"]["kr"]["houses"] == {}
    assert m["regions"]["tw"]["status"] == "empty"
    assert m["regions"]["eu"]["houses"]["200"]["items"] == 5           # bid-only listing skipped
    for reg in m["regions"].values():
        for e in reg["houses"].values():
            if e["status"] == "ok":
                data = (d1 / e["file"]).read_bytes()
                assert e["size"] == len(data) and e["sha256"] == ah_sync._sha256(data)
    assert any(l.startswith("::warning::us 113") for l in logs) and any(l.startswith("::warning::kr") for l in logs)
    assert ah_sync.validate_dist(d1, m) == []

    # Run 2: 111 fails and eu's house list fails -> both keep their run-1 files (not re-uploaded), marked stale.
    d2 = tmp / "run2"
    spec = _spec(eu=ah_sync.ApiError("HTTP 500", status=500))
    spec["us"][111] = urllib.error.URLError("timed out")
    code, logs = _publish(d2, spec, now=NOW + 3600, previous=d1 / "manifest.json")
    assert code == 0, logs
    m2 = json.loads((d2 / "manifest.json").read_text())
    assert sorted(p.name for p in d2.iterdir()) == ["manifest.json", "us-110.json.gz"]
    e111 = m2["regions"]["us"]["houses"]["111"]
    assert e111["stale"] and e111["sha256"] == us["houses"]["111"]["sha256"] and e111["fetched_at"] == NOW
    assert m2["regions"]["eu"]["status"] == "failed" and m2["regions"]["eu"]["houses"]["200"]["stale"]

    # Run 3: a house collapsing to <20% of its item count is treated as a bad response.
    d3 = tmp / "run3"
    spec = _spec()
    spec["us"][111] = {"name": "Big", "auctions": _listings(10), "commodities": []}
    code, logs = _publish(d3, spec, now=NOW + 3600, previous=d1 / "manifest.json")
    m3 = json.loads((d3 / "manifest.json").read_text())
    assert code == 0 and m3["regions"]["us"]["houses"]["111"]["stale"]
    assert "suspicious" in m3["regions"]["us"]["houses"]["111"]["error"] and not (d3 / "us-111.json.gz").exists()

    # Run 4: last good data is older than max_stale -> not carried forward any more.
    d4 = tmp / "run4"
    spec = _spec()
    spec["us"][111] = ah_sync.ApiError("HTTP 503", status=503)
    code, _ = _publish(d4, spec, now=NOW + 25 * 3600, previous=d1 / "manifest.json")
    m4 = json.loads((d4 / "manifest.json").read_text())
    assert code == 0 and m4["regions"]["us"]["houses"]["111"]["status"] == "failed"

    # Everything fails -> exit 1 and NO manifest (the workflow must not upload).
    d5 = tmp / "run5"
    err = ah_sync.ApiError("HTTP 503", status=503)
    code, logs = _publish(d5, {"us": err, "eu": err, "kr": err, "tw": err}, previous=d1 / "manifest.json")
    assert code == 1 and not (d5 / "manifest.json").exists(), logs
    # Leftovers in the output folder are refused; a tampered file fails validation.
    assert _publish(d1, _spec())[0] == 1
    bad = dict(m)
    (d1 / "us-110.json.gz").write_bytes(b"x" + (d1 / "us-110.json.gz").read_bytes()[1:])
    assert any("sha256" in e for e in ah_sync.validate_dist(d1, bad))
    print("shared: publish/manifest/partial failures OK")


def test_download(tmp: Path, sync_house: dict):
    # Build a "release": run 1 everywhere, then run 2 uploaded on top (stale 111 keeps its run-1 asset).
    d1, d2 = tmp / "pub1", tmp / "pub2"
    assert _publish(d1, _spec())[0] == 0
    spec = _spec()
    spec["us"][111] = ah_sync.ApiError("HTTP 503", status=503)
    assert _publish(d2, spec, now=NOW + 3600, previous=d1 / "manifest.json")[0] == 0
    release = tmp / "release"
    shutil.copytree(d1, release)
    for f in d2.iterdir():
        shutil.copy(f, release / f.name)

    addon = tmp / "addon"
    out = addon / "Data" / "PriceData.lua"
    logs, calls = [], []
    r = ah_sync.download(BASE, "us", [110], addon, fetch=_fetcher(release, calls), log=logs.append)
    assert r == "created", r
    # Byte-identical to what `sync` renders for the same API input (generatedAt = publish time).
    assert out.read_text(encoding="utf-8") == ah_sync.render_lua("us", 2, [sync_house], generated_at=NOW + 3600)
    assert not [p for p in out.parent.iterdir() if p.name.endswith(".tmp")]

    calls.clear()
    mtime = out.stat().st_mtime_ns
    assert ah_sync.download(BASE, "us", [110], addon, fetch=_fetcher(release, calls), log=logs.append) == "unchanged"
    assert calls == ["manifest.json"] and out.stat().st_mtime_ns == mtime
    assert ah_sync.download(BASE, "us", [110], addon, fetch=_fetcher(release), log=logs.append, force=True) == "written"

    # Stale house still downloads (its old asset matches the carried-forward sha256); empty house is skipped.
    logs.clear()
    assert ah_sync.download(BASE, "us", [111, 112, 110], addon, fetch=_fetcher(release), log=logs.append) == "written"
    text = out.read_text(encoding="utf-8")
    assert "defaultHouse = 111," in text and "[110] =" in text and "[112]" not in text
    assert any("stale" in l for l in logs) and any("112" in l and "skipping" in l for l in logs)

    def expect_error(kind, *a, **kw):
        before = out.read_bytes()
        try:
            ah_sync.download(*a, **kw)
            raise AssertionError("expected " + kind.__name__)
        except kind as e:
            msg = str(e)
        assert out.read_bytes() == before, "existing PriceData.lua must be left untouched"
        assert not [p for p in out.parent.iterdir() if p.name.endswith(".tmp")]
        return msg

    expect_error(ah_sync.DownloadError, BASE, "us", [112], addon, fetch=_fetcher(release), log=logs.append)
    expect_error(ah_sync.DownloadError, BASE, "us", [999], addon, fetch=_fetcher(release), log=logs.append)
    expect_error(ah_sync.DownloadError, BASE, "kr", [1], addon, fetch=_fetcher(release), log=logs.append)

    bad = tmp / "tampered"
    shutil.copytree(release, bad)
    raw = bytearray((bad / "us-110.json.gz").read_bytes())
    raw[20] ^= 0xFF
    (bad / "us-110.json.gz").write_bytes(bytes(raw))
    expect_error(ah_sync.ChecksumError, BASE, "us", [110], addon, fetch=_fetcher(bad), log=logs.append, force=True)

    newer = tmp / "newer"
    shutil.copytree(release, newer)
    m = json.loads((newer / "manifest.json").read_text())
    m["schema"] = 2
    (newer / "manifest.json").write_text(json.dumps(m))
    assert "Update the addon" in expect_error(ah_sync.DownloadError, BASE, "us", [110], addon,
                                              fetch=_fetcher(newer), log=logs.append, force=True)

    # Atomic write: if the final replace fails, the old file survives and no temp file is left behind.
    orig = ah_sync.os.replace
    ah_sync.os.replace = lambda *a: (_ for _ in ()).throw(OSError("disk full"))
    try:
        expect_error(OSError, BASE, "us", [110], addon, fetch=_fetcher(release), log=logs.append, force=True)
    finally:
        ah_sync.os.replace = orig

    listing = ah_sync.format_listing(ah_sync._load_manifest((release / "manifest.json").read_bytes()), "us")
    assert "110" in listing and "stale" in listing and "no listings" in listing
    print("shared: download/verify/atomic write OK")


def test_cli_defaults():
    p = ah_sync.build_parser()
    parse = lambda argv: p.parse_args(ah_sync._with_default_command(argv))  # noqa: E731
    assert parse([]).cmd == "download"
    a = parse(["--house", "110", "--region", "eu"])
    assert a.cmd == "download" and a.house == [110] and a.dl_region == "eu"
    assert parse(["sync"]).cmd == "sync"
    a = parse(["--region", "eu", "sync", "--house", "111"])
    assert a.cmd == "sync" and a.region == "eu" and a.house == [111]
    assert parse(["publish", "--out", "x"]).out == "x"
    print("shared: CLI defaults OK")


def test_shared_data():
    test_retries()
    h = test_compaction()
    test_cli_defaults()
    with tempfile.TemporaryDirectory() as t:
        test_publish(Path(t) / "p")
        test_download(Path(t) / "d", h)


SCAN_STUBS = r"""
clock = 1795784400 + 180
function time() return clock end
AuctionHouseFrame = newWidget("Frame")
AuctionHouseFrame.CloseButton = newWidget("Button")
function AuctionHouseFrame:GetFrameLevel() return 1 end
replicateCalls = 0
-- 0-based like the real list: commodity 2447 in two stacks, item 4306, a bid-only 9999, and 5000 (not in the API)
replicate = {
  [0] = { 10, 4000, 2447 }, { 90, 90 * 420, 2447 }, { 5, 1000, 4306 }, { 1, 0, 9999 }, { 1, 25000, 5000 },
}
C_AuctionHouse.ReplicateItems = function() replicateCalls = replicateCalls + 1 end
C_AuctionHouse.GetNumReplicateItems = function() return 5 end
C_AuctionHouse.GetReplicateItemInfo = function(i)
  local r = replicate[i]
  return "name", 0, r[1], 1, true, 1, 0, 0, 0, r[2], 0, false, nil, "x", "x", 0, r[3], false
end
"""


def test_scan():
    lua, g, ns = load_search_runtime({2447: "Peacebloom", 4306: "Silk Cloth"},
                                     files=("LiveAHPrices.lua", "Search.lua", "Scan.lua"),
                                     blob="2447:500:600:40:3;4306:200:200:9:2", extra=SCAN_STUBS)
    fire, hover, Scan = g.fire, g.hover, ns.Scan
    fire("ADDON_LOADED", "LiveAHPrices")
    fire("PLAYER_LOGIN")
    assert "API" in hover(2447), hover(2447)

    Scan.Start()
    assert g.replicateCalls == 0 and "open the Auction House first" in g.printed[len(g.printed)]
    fire("AUCTION_HOUSE_SHOW")
    btn = Scan.button
    assert btn and btn.text == "Scan AH", btn and btn.text
    btn.scripts.OnClick(btn)
    assert g.replicateCalls == 1 and Scan.State() == "waiting" and btn.text == "Waiting..."
    fire("REPLICATE_ITEM_LIST_UPDATE")
    assert Scan.State() == "reading"
    g.tick()
    assert Scan.State() == "idle", Scan.State()
    assert "4 auctions with a buyout, 3 items priced" in g.printed[len(g.printed)], g.printed[len(g.printed)]

    # 2447: 100 units, 15 -> 10@400 + 5@420 = 6100/15 = 407
    t = hover(2447)
    assert "AH min | 0g04s00c" in t and "AH market | 0g04s07c" in t and "100 listed" in t and "scan just now" in t, t
    assert "0g02s00c" in hover(4306) and "scan" in hover(4306)   # 1000 for a stack of 5
    assert "scan" in hover(5000) and hover(9999) == ""           # bid-only isn't priced
    db = g.LiveAHPricesDB
    assert db.scanAt == g.clock and db.live[2447][5] == "scan"

    # a second click inside the 15 minute server throttle doesn't call the server
    btn.scripts.OnClick(btn)
    assert g.replicateCalls == 1 and "Next scan in 15:00" in g.printed[len(g.printed)]
    btn.scripts.OnUpdate(btn, 1)
    assert btn.text == "Scan (15:00)", btn.text

    # an AH search after the scan is newer, so it wins for that item
    lua.execute("clock = clock + 60")
    fire("COMMODITY_SEARCH_RESULTS_UPDATED", 2447)
    assert "live just now" in hover(2447) and "scan" in hover(4306)

    # a newer API snapshot wins over the scan; an item it lacks keeps the scan price
    lua.execute("clock = clock + 3600; LiveAHPrices_Data.houses[110].snapshotAt = clock - 10;"
                "LiveAHPrices_Data.houses[110].items = '4306:300:300:4:1'")
    fire("ADDON_LOADED", "LiveAHPrices")
    assert "API" in hover(4306) and "0g03s00c" in hover(4306), hover(4306)
    assert "scan" in hover(5000), hover(5000)

    # the server ignores a throttled request: report it after the timeout
    btn.scripts.OnClick(btn)
    assert g.replicateCalls == 2 and Scan.State() == "waiting"
    g.timers[len(g.timers)]()
    assert Scan.State() == "idle" and "didn't send the scan" in g.printed[len(g.printed)]
    fire("REPLICATE_ITEM_LIST_UPDATE")                     # a late reply is ignored
    assert Scan.State() == "idle"

    # closing the AH while waiting cancels; Start refuses with it closed
    btn.scripts.OnClick(btn)
    fire("AUCTION_HOUSE_CLOSED")
    assert Scan.State() == "idle" and "cancelled" in g.printed[len(g.printed)]
    g.SlashCmdList.LIVEAHPRICES(" scan ")
    assert g.replicateCalls == 3 and "open the Auction House first" in g.printed[len(g.printed)]
    g.SlashCmdList.LIVEAHPRICES("status")
    assert any("from last scan: 2" in str(line) for line in g.printed.values()), "status counts scan rows"

    # the AH frame shows up only after AUCTION_HOUSE_SHOW, on a client without the scan API
    lua, g, ns = load_search_runtime({2447: "Peacebloom"}, files=("LiveAHPrices.lua", "Scan.lua"),
                                     extra=SCAN_STUBS + "ahf = AuctionHouseFrame; AuctionHouseFrame = nil;"
                                                        "C_AuctionHouse.ReplicateItems = nil")
    g.fire("ADDON_LOADED", "LiveAHPrices")
    g.fire("AUCTION_HOUSE_SHOW")
    assert ns.Scan.button is None
    lua.execute("AuctionHouseFrame = ahf")
    g.timers[len(g.timers)]()
    btn = ns.Scan.button
    assert btn and btn.text == "Scan AH", "the button is made a frame later"
    btn.scripts.OnClick(btn)
    assert "no full-scan API" in g.printed[len(g.printed)]
    g.SlashCmdList.LIVEAHPRICES("status")
    assert any("scan API MISSING | AH frame loaded | button shown" in str(line) for line in g.printed.values())
    print("lua: AH scan OK")


SELL_STUBS = r"""
-- Widgets remember their parent (the price box finds its row that way)
local baseCreate = CreateFrame
function CreateFrame(kind, name, parent, template)
  local w = baseCreate(kind, name, parent, template)
  w.parent = parent
  w.GetParent = function(self) return self.parent end
  return w
end
Enum.ItemCommodityStatus = { Unknown = 0, Item = 1, Commodity = 2 }
NUM_BAG_SLOTS = 4
-- 2447 Peacebloom (commodity) in two stacks; 7777 bracers: two identical copies and one with another
-- suffix; 5000 soulbound; 8000 junk; 6000 a quest item the AH refuses; 9100 has no price data
bagItems = { [0] = {
  { itemID = 2447, stackCount = 20, quality = 1, hyperlink = "item:2447" },
  { itemID = 7777, stackCount = 1, quality = 2, hyperlink = "item:7777::bear" },
  { itemID = 5000, stackCount = 1, quality = 1, hyperlink = "item:5000", isBound = true },
  { itemID = 2447, stackCount = 15, quality = 1, hyperlink = "item:2447" },
  { itemID = 7777, stackCount = 1, quality = 2, hyperlink = "item:7777::bear" },
  { itemID = 7777, stackCount = 1, quality = 2, hyperlink = "item:7777::eagle" },
  { itemID = 8000, stackCount = 3, quality = 0, hyperlink = "item:8000" },
  { itemID = 6000, stackCount = 1, quality = 1, hyperlink = "item:6000" },
  { itemID = 9100, stackCount = 1, quality = 1, hyperlink = "item:9100" },
} }
function takeSlot(bag, slot) bagItems[bag][slot] = false end
C_Container = {
  GetContainerNumSlots = function(bag) return bagItems[bag] and 12 or 0 end,
  GetContainerItemInfo = function(bag, slot) local b = bagItems[bag]; return b and b[slot] or nil end,
}
ItemLocation = { CreateFromBagAndSlot = function(_, bag, slot) return { bag = bag, slot = slot } end }
commodities = { [2447] = true, [4306] = true }
local function at(loc) return bagItems[loc.bag][loc.slot] end
C_AuctionHouse.GetItemCommodityStatus = function(loc) return commodities[at(loc).itemID] and 2 or 1 end
posts, searches, confirms = {}, {}, {}
C_AuctionHouse.PostCommodity = function(loc, dur, qty, price) posts[#posts + 1] = { kind = "commodity", slot = loc.slot, dur = dur, qty = qty, price = price } end
C_AuctionHouse.PostItem = function(loc, dur, qty, bid, price) posts[#posts + 1] = { kind = "item", slot = loc.slot, dur = dur, qty = qty, bid = bid, price = price } end
C_AuctionHouse.ConfirmPostCommodity = function(loc, dur, qty, price) confirms[#confirms + 1] = qty .. "@" .. price end
C_AuctionHouse.SendSellSearchQuery = function(key) searches[#searches + 1] = key end
C_AuctionHouse.MakeItemKey = function(id) return { itemID = id } end
C_AuctionHouse.GetItemKeyFromItem = function(loc) return { itemID = at(loc).itemID, itemSuffix = loc.slot } end
C_AuctionHouse.CalculateCommodityDeposit = function(id, dur, qty) return 15 * qty * dur end
C_AuctionHouse.IsSellItemValid = function(loc) return at(loc).itemID ~= 6000 end
throttleReady = true
C_AuctionHouse.IsThrottledMessageSystemReady = function() return throttleReady end
-- commodity 2447: 10 of the cheapest are yours, so the price to beat is 480
C_AuctionHouse.GetCommoditySearchResultInfo = function(id, i)
  return ({ { unitPrice = 450, quantity = 10, numOwnerItems = 10 }, { unitPrice = 480, quantity = 90, numOwnerItems = 0 } })[i]
end
vendor = { [4306] = 300 }
C_Item.GetItemInfo = function(id)
  local n = itemNames[id]
  if n then return n, "|cffffffff|Hitem:" .. id .. "::::|h[" .. n .. "]|h|r", 1, 1, 1, "", "", 20, "", 0, vendor[id] or 0 end
end
function hooksecurefunc(name, fn) local old = _G[name]; _G[name] = function(...) local r = old(...); fn(...); return r end end
altDown = false
function IsAltKeyDown() return altDown end
function IsControlKeyDown() return false end
cursor = nil
function GetCursorInfo() if cursor then return "item", cursor, "item:" .. cursor end end
function ClearCursor() cursor = nil end
AuctionHouseFrameDisplayMode = { CommoditiesBuy = "commodities", ItemBuy = "item" }
AuctionHouseSearchContext = { BuyCommodities = "buyCommodities", BuyItems = "buyItems" }
-- Like Blizzard's: a Buy view searches from OnShow for the item it holds then, and not when it's already showing.
shownInAH = {}
local buyC = { context = "buyCommodities", IsShown = function(self) return self.shown end,
               SetItemIDAndPrice = function(self, id, price) self.itemID, self.price = id, price end }
local buyI = { context = "buyItems", IsShown = function(self) return self.shown end,
               SetItemKey = function(self, key) self.itemKey = key end }
AuctionHouseFrame.CommoditiesBuyFrame, AuctionHouseFrame.ItemBuyFrame = buyC, buyI
function AuctionHouseFrame:RefreshSearchResults(context, key) shownInAH.query = { context = context, key = key } end
function AuctionHouseFrame:SetDisplayMode(m)
  local target = (m == "commodities" and buyC) or (m == "item" and buyI) or nil
  shownInAH = { mode = m }
  if target == buyC then shownInAH.id, shownInAH.price = buyC.itemID, buyC.price end
  if target == buyI then shownInAH.key = buyI.itemKey end
  for _, f in ipairs({ buyC, buyI }) do if f ~= target then f.shown = false end end
  if target and not target.shown then
    target.shown = true
    local key = target == buyC and buyC.itemID and { itemID = buyC.itemID } or target.itemKey
    if key then self:RefreshSearchResults(target.context, key) end
  end
end
"""


def test_sell():
    names = {2447: "Peacebloom", 4306: "Silk Cloth", 7777: "Bracers", 8000: "Junk", 6000: "Quest Thing",
             5000: "Bound Thing", 9100: "Unpriced"}
    lua, g, ns = load_search_runtime(names, files=("LiveAHPrices.lua", "Scan.lua", "Post.lua"),
                                     blob="2447:500:600:40:3;4306:200:200:9:2;7777:300000:310000:5:1;"
                                          "8000:5:5:9:1;6000:100:100:1:1;5000:100:100:1:1",
                                     extra=SCAN_STUBS + SELL_STUBS)
    for i, n in names.items():
        g.itemNames[i] = n
    fire, Sell = g.fire, ns.Sell
    last = lambda: g.printed[len(g.printed)]
    fire("ADDON_LOADED", "LiveAHPrices")
    fire("PLAYER_LOGIN")

    parse = Sell.ParseMoney
    assert parse("1g 20s") == 12000 and parse("1g20s5c") == 12005 and parse("1.5") == 15000
    assert parse("45s") == 4500 and parse(" 75C ") == 75 and parse("") is None
    assert parse("abc") is False and parse("0") is False and parse("1g 2x") is False

    Sell.PostNext()
    assert "open the Auction House first" in last() and len(g.posts) == 0
    fire("AUCTION_HOUSE_SHOW")
    panel, post = Sell.panel, g.LiveAHPricesPostButton
    assert panel and panel.shown and Sell.toggle.text == "Hide sell list"
    assert post.text == "Nothing to post", post.text

    # Add from bags: unbound, not junk, priced, sellable; in bag order
    assert Sell.AddFromBags() == 2
    s = g.LiveAHPricesDB.sell
    assert s["items"] is None, "the list isn't saved"
    assert len(g.searches) == 1 and g.searches[1].itemID == 2447 and g.searches[1].itemSuffix is None
    rows = panel.rows
    assert rows[1].itemID == 2447 and rows[2].itemID == 7777 and not rows[3].shown
    # saved and API prices don't count: nothing to post until the live search answers
    assert rows[1].itemID == 2447 and rows[1].have.text == "35" and rows[1].box.text == "" and rows[1].min.text == "-"
    assert post.text == "Nothing to post", post.text
    assert "waiting for the AH search" in Sell.Suggest(2447)[1]

    # the search: match the lowest buyout, yours included, with no undercut
    fire("COMMODITY_SEARCH_RESULTS_UPDATED", 2447)
    assert rows[1].box.text == "4s 50c", rows[1].box.text
    assert list(rows[1].box.color.values()) == [0.4, 1, 0.4]      # green: suggested
    assert rows[1].min.text == "4s 50c" and list(rows[1].min.color.values()) == [0.5, 0.8, 1]   # blue: yours
    g.timers[len(g.timers)]()                                      # next search: the exact bracers in the bags
    assert len(g.searches) == 2 and g.searches[2].itemID == 7777 and g.searches[2].itemSuffix == 2
    fire("ITEM_SEARCH_RESULTS_UPDATED", g.searches[2])
    assert rows[2].box.text == "26g 99s" and rows[2].min.text == "26g 99s", rows[2].box.text
    assert list(rows[2].min.color.values()) == [1, 1, 1]
    assert post.text == "Post next (2)", post.text
    assert "Next: Peacebloom x35 at 0g04s50c = 1g57s50c (deposit 0g15s75c)" in panel.next.text, panel.next.text

    # clicking an item opens its listings in the AH's Buy view; shift-click still links it
    rows[1].scripts.OnClick(rows[1])
    assert g.shownInAH.mode == "commodities" and g.shownInAH.id == 2447 and g.shownInAH.price == 450
    q = g.shownInAH.query
    assert q and q.context == "buyCommodities" and q.key.itemID == 2447, "the Buy view must search the clicked item"
    rows[1].scripts.OnClick(rows[1])
    q = g.shownInAH.query
    assert q and q.key.itemID == 2447, "a Buy view already showing still searches"
    rows[2].scripts.OnClick(rows[2])
    assert g.shownInAH.mode == "item" and g.shownInAH.key.itemID == 7777 and g.shownInAH.key.itemSuffix == 2
    q = g.shownInAH.query
    assert q and q.context == "buyItems" and q.key.itemID == 7777 and q.key.itemSuffix == 2
    g.shift = True
    rows[1].scripts.OnClick(rows[1])
    g.shift = False
    assert g.shownInAH.mode == "item" and "item:2447" in g.clicked

    # post 1: all the Peacebloom as one commodity auction; one post at a time
    post.scripts.OnClick(post)
    p = g.posts[1]
    assert (p.kind, p.slot, p.dur, p.qty, p.price) == ("commodity", 1, 3, 35, 450), (p.kind, p.slot, p.qty, p.price)
    assert post.text == "Posting..."
    post.scripts.OnClick(post)
    assert len(g.posts) == 1 and "still waiting" in last()
    fire("AUCTION_HOUSE_AUCTION_CREATED", 1)
    assert "posted" in last() and "x35" in last() and Sell.Pending() is None
    # the bags haven't caught up yet: Peacebloom isn't offered again
    assert post.text == "Post next (1)", post.text
    lua.execute("takeSlot(0, 1); takeSlot(0, 4)")
    fire("BAG_UPDATE_DELAYED")
    assert rows[1].itemID == 7777 and not rows[2].shown, "posted and gone from the bags: off the list"

    # the client doesn't know yet whether it's a commodity: wait for the item key's details
    lua.execute("realStatus = C_AuctionHouse.GetItemCommodityStatus;"
                "C_AuctionHouse.GetItemCommodityStatus = function() return 0 end")
    g.shownInAH = None
    rows[1].scripts.OnClick(rows[1])
    assert g.shownInAH is None
    lua.execute("C_AuctionHouse.GetItemKeyInfo = function(key) return { isCommodity = false } end")
    g.timers[len(g.timers)]()
    assert g.shownInAH.mode == "item" and g.shownInAH.key.itemID == 7777
    lua.execute("C_AuctionHouse.GetItemCommodityStatus = realStatus")

    # post 2: two identical bracers in one multi-post; the other suffix waits for the next click
    post.scripts.OnClick(post)
    p = g.posts[2]
    assert (p.kind, p.slot, p.qty, p.bid, p.price) == ("item", 2, 2, None, 269900), (p.kind, p.slot, p.qty, p.price)
    fire("AUCTION_HOUSE_AUCTION_CREATED", 2)
    assert Sell.Pending() is not None                              # a multi-post isn't done after the first
    fire("AUCTION_MULTISELL_UPDATE", 1, 2)
    assert post.text == "Posting 1/2...", post.text
    fire("AUCTION_MULTISELL_UPDATE", 2, 2)
    assert Sell.Pending() is None and "x2" in last()
    lua.execute("takeSlot(0, 2); takeSlot(0, 5)")
    fire("BAG_UPDATE_DELAYED")
    post.scripts.OnClick(post)
    p = g.posts[3]
    assert (p.kind, p.slot, p.qty) == ("item", 6, 1), (p.slot, p.qty)
    fire("AUCTION_HOUSE_AUCTION_CREATED", 3)
    lua.execute("takeSlot(0, 6)")
    fire("BAG_UPDATE_DELAYED")
    assert post.text == "Nothing to post" and not rows[1].shown and panel.empty.shown

    # Alt-click adds; the vendor floor beats a too-cheap suggestion; a typed price wins
    lua.execute("bagItems[0][10] = { itemID = 4306, stackCount = 8, quality = 1, hyperlink = 'item:4306' };"
                "throttleReady = false")
    fire("BAG_UPDATE_DELAYED")
    g.HandleModifiedItemClick("item:4306")
    assert not rows[1].shown, "a plain modified click doesn't add"
    g.altDown = True
    g.HandleModifiedItemClick("item:4306")
    g.altDown = False
    assert rows[1].itemID == 4306 and len(g.searches) == 2   # throttled: no search yet
    row = rows[1]
    assert row.itemID == 4306 and row.box.text == "", row.box.text
    lua.execute("throttleReady = true")
    fire("AUCTION_HOUSE_THROTTLED_SYSTEM_READY")
    assert len(g.searches) == 3 and g.searches[3].itemID == 4306
    lua.execute("local n, info = C_AuctionHouse.GetNumCommoditySearchResults, C_AuctionHouse.GetCommoditySearchResultInfo;"
                "C_AuctionHouse.GetNumCommoditySearchResults = function(id) if id == 4306 then return 1 end return n(id) end;"
                "C_AuctionHouse.GetCommoditySearchResultInfo = function(id, i) if id == 4306 then "
                "return { unitPrice = 200, quantity = 5, numOwnerItems = 0 } end return info(id, i) end")
    fire("COMMODITY_SEARCH_RESULTS_UPDATED", 4306)
    assert row.box.text == "3s 16c" and row.min.text == "2s", row.box.text   # vendor floor: 300 / 0.95, not 200
    assert list(row.box.color.values()) == [1, 0.6, 0.2]
    row.box.SetText(row.box, "1g 2s 3c")
    row.box.scripts.OnEditFocusLost(row.box)
    assert Sell.Suggest(4306)[0] == 10203 and row.box.text == "1g 2s 3c"
    row.box.SetText(row.box, "lots")
    row.box.scripts.OnEditFocusLost(row.box)
    assert "couldn't read" in last() and Sell.Suggest(4306)[0] == 10203

    # a server error fails the post and says why
    post.scripts.OnClick(post)
    assert g.posts[4].price == 10203 and g.posts[4].qty == 8
    fire("UI_ERROR_MESSAGE", 0, "Not enough money")
    assert Sell.Pending() is None and "Silk Cloth: Not enough money" in last()
    assert "Last post failed" in panel.next.text

    # no answer at all: give up after the timeout
    post.scripts.OnClick(post)
    assert Sell.Pending() is not None
    g.timers[len(g.timers)]()
    assert Sell.Pending() is None and "no answer from the server" in last()

    # the server warns about the price: the next click confirms it
    post.scripts.OnClick(post)
    fire("AUCTION_HOUSE_POST_WARNING")
    assert post.text == "Confirm post" and "unusual" in last()
    n = len(g.posts)
    post.scripts.OnClick(post)
    assert len(g.posts) == n and g.confirms[1] == "8@10203"
    fire("AUCTION_HOUSE_AUCTION_CREATED", 9)
    assert Sell.Pending() is None and "posted" in last()

    # remove: Add from bags leaves it alone afterwards, drag brings it back
    Sell.Remove(4306)
    assert not rows[1].shown
    assert Sell.AddFromBags() == 0 and "nothing new to add" in last()
    g.cursor = 4306
    panel.scripts.OnReceiveDrag(panel)
    assert g.cursor is None and rows[1].itemID == 4306
    assert row.box.text == "3s 16c", "removing forgets the typed price"
    assert Sell.Add(5000) is False and "isn't in your bags" in last()

    # duration button, toggle
    panel.duration.scripts.OnClick(panel.duration)
    assert s.duration == 1 and panel.duration.text == "Duration: 2h"
    g.SlashCmdList.LIVEAHPRICESSELL("undercut 5s")
    assert any("unknown command" in str(line) for line in g.printed.values())
    g.SlashCmdList.LIVEAHPRICESSELL("")
    assert not panel.shown and s.shown is False and Sell.toggle.text == "Sell list"
    g.SlashCmdList.LIVEAHPRICESSELL("")
    assert panel.shown and s.shown is True
    g.SlashCmdList.LIVEAHPRICESSELL("help")
    assert any("/ahsell" in str(line) for line in g.printed.values())
    fire("AUCTION_HOUSE_CLOSED")
    post.scripts.OnClick(post)
    assert "open the Auction House first" in last()
    assert Sell.Suggest(7777)[0] is None, "live prices last one AH visit"
    Sell.ShowInAH(7777)
    assert "open the Auction House first" in last()

    # the next visit starts with an empty list, and removed items are allowed again
    fire("AUCTION_HOUSE_SHOW")
    assert not rows[1].shown and panel.empty.shown and post.text == "Nothing to post"
    assert Sell.AddFromBags() == 1 and rows[1].itemID == 4306 and row.box.text == ""
    # a search with no answer goes back in the queue, a few times
    sent = len(g.searches)
    assert g.searches[sent].itemID == 4306
    for _ in range(4):
        g.timers[len(g.timers)]()
    assert len(g.searches) == sent + 2 and g.searches[sent + 2].itemID == 4306, len(g.searches) - sent
    print("lua: sell list OK")

if __name__ == "__main__":
    test_lua(test_python())
    test_empty_live_results()
    test_shared_data()
    test_search()
    bench_search()
    test_gph()
    test_scan()
    test_sell()
    print("ALL TESTS PASSED")
