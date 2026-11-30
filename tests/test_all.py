# /// script
# requires-python = ">=3.9"
# dependencies = ["lupa"]
# ///
"""End-to-end test: fake API payloads -> ah_sync -> PriceData.lua -> addon under stubbed WoW API (Lua 5.1)."""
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
local handlers
function CreateFrame() return { RegisterEvent = function() end, SetScript = function(self, _, fn) handlers = fn; self.fn = fn end } end
function fire(event, ...) handlers(nil, event, ...) end
-- fake AH: commodity 2447 has two rows, item 4306 has none
C_AuctionHouse = {
  GetNumCommoditySearchResults = function(id) return id == 2447 and 2 or 0 end,
  GetCommoditySearchResultInfo = function(id, i) return ({ {unitPrice=450, quantity=10}, {unitPrice=480, quantity=90} })[i] end,
  GetCommoditySearchResultsQuantity = function(id) return id == 2447 and 100 or 0 end,
  GetNumItemSearchResults = function() return 0 end,
  GetItemSearchResultInfo = function() return nil end,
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

    # placeholder data file must load cleanly too
    lua2 = lupa_mod.LuaRuntime()
    lua2.execute(STUBS)
    # no PriceData.lua at all (fresh clone, companion never run)
    lua2.eval("function(src) return loadstring(src) end")(addon)("LiveAHPrices")
    lua2.globals().fire("ADDON_LOADED", "LiveAHPrices")
    lua2.globals().fire("PLAYER_LOGIN")
    print("no-data login msg:", lua2.globals().printed[1])
    lua.globals().SlashCmdList.LIVEAHPRICES("")
    out = "\n".join(str(v) for _, v in sorted(lua.globals().printed.items()) if "Live AH" in str(v))
    print("--- /ahprices\n" + out)
    assert "items parsed" in out and "Peacebloom (2447):" in out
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


if __name__ == "__main__":
    test_lua(test_python())
    print("ALL TESTS PASSED")
