-- Live AH Prices (WoW: Forever)
-- Adds auction house prices to item tooltips. Three price sources, newest wins per item:
--   1. "live": results of any Auction House search you run in game (saved automatically)
--   2. "scan": a full AH scan from the Scan button (Scan.lua)
--   3. "API":  the Battle.net snapshot written to Data/PriceData.lua by companion/ah_sync.py

local ADDON_NAME, ns = ...
ns = ns or {}                  -- shared with Search.lua
local MARKET_FRACTION = 0.15   -- must match ah_sync.py
local LIVE_MAX_AGE = 14 * 86400
local DB_SCHEMA = 3            -- 2: item (non-commodity) live prices fixed; older live rows are discarded
                               -- 3: "none listed" rows from unfinished/wrong-kind searches are discarded

local db                       -- SavedVariables: LiveAHPricesDB
                               -- db.live[itemID] = { min, market, qty, at [, "scan"] }
local apiItems = {}            -- [itemID] = { min, market, qty }
local apiHouse                 -- { id, name, snapshotAt }

-------------------------------------------------------------------------------- helpers

local function IsSecret(v)
    return issecretvalue ~= nil and issecretvalue(v)
end

-- Forever's client has no global GetCoinTextureString, so try the namespaced
-- version first and fall back to building the coin string ourselves.
local GOLD   = "|TInterface\\MoneyFrame\\UI-GoldIcon:0:0:2:0|t"
local SILVER = "|TInterface\\MoneyFrame\\UI-SilverIcon:0:0:2:0|t"
local COPPER = "|TInterface\\MoneyFrame\\UI-CopperIcon:0:0:2:0|t"

local function Money(copper)
    copper = math.floor(copper + 0.5)
    local fmt = (C_CurrencyInfo and C_CurrencyInfo.GetCoinTextureString) or GetCoinTextureString
    if fmt then
        local ok, text = pcall(fmt, copper)
        if ok and text then return text end
    end
    local g, s, c = math.floor(copper / 10000), math.floor(copper / 100) % 100, copper % 100
    local parts = {}
    if g > 0 then parts[#parts + 1] = g .. GOLD end
    if s > 0 then parts[#parts + 1] = s .. SILVER end
    if c > 0 or #parts == 0 then parts[#parts + 1] = c .. COPPER end
    return table.concat(parts, " ")
end

local function Count(n)
    return BreakUpLargeNumbers and BreakUpLargeNumbers(n) or tostring(n)
end

local function Ago(ts)
    local d = math.max(0, time() - ts)
    if d < 60 then return "just now" end
    if d < 3600 then return math.floor(d / 60) .. "m ago" end
    if d < 86400 then return math.floor(d / 3600) .. "h ago" end
    return math.floor(d / 86400) .. "d ago"
end

-- rows = { {unitPrice, quantity}, ... } -> min, market (same method as ah_sync.py)
local function Summarize(rows, totalQty)
    table.sort(rows, function(a, b) return a[1] < b[1] end)
    local units = 0
    for _, r in ipairs(rows) do units = units + r[2] end
    local target = math.max(1, math.ceil((totalQty or units) * MARKET_FRACTION))
    local spent, took = 0, 0
    for _, r in ipairs(rows) do
        local take = math.min(r[2], target - took)
        spent, took = spent + take * r[1], took + take
        if took >= target then break end
    end
    return rows[1][1], spent / took
end

-- Shared with Search.lua, Scan.lua
ns.Money, ns.Count, ns.Ago, ns.Summarize = Money, Count, Ago, Summarize
ns.apiItems = apiItems         -- same table for the whole session (LoadApiData wipes and refills it)
function ns.GetDB() return db end
function ns.GetApiHouse() return apiHouse end

-------------------------------------------------------------------------------- API snapshot

local function LoadApiData()
    wipe(apiItems)
    apiHouse = nil
    local data = LiveAHPrices_Data
    if type(data) ~= "table" or type(data.houses) ~= "table" then return end

    local id = data.defaultHouse
    local house = id and data.houses[id]
    if not house then id, house = next(data.houses) end
    if not house then return end

    apiHouse = { id = id, name = house.name, snapshotAt = house.snapshotAt or data.generatedAt or 0 }
    for itemID, mn, mk, qty in string.gmatch(house.items or "", "(%d+):(%d+):(%d+):(%d+):%d+") do
        apiItems[tonumber(itemID)] = { tonumber(mn), tonumber(mk), tonumber(qty) }
    end
end

-------------------------------------------------------------------------------- live capture

local function SaveLive(itemID, rows, totalQty)
    if not db or not itemID then return end
    if #rows == 0 then
        db.live[itemID] = { 0, 0, 0, time() }          -- searched, nothing with a buyout listed
    else
        local mn, market = Summarize(rows, totalQty)
        db.live[itemID] = { math.floor(mn + 0.5), math.floor(market + 0.5), totalQty, time() }
    end
    if ns.OnLiveSaved then ns.OnLiveSaved(itemID) end  -- lets the search index pick up new items
end

-- prices = { [itemID] = { rows, totalQty } } from a full scan, all stamped with the scan time.
-- Items the scan didn't see keep their older price rather than becoming "none listed": bid-only
-- auctions and items the server left out would otherwise wipe good data.
function ns.SaveScan(prices, at)
    if not db then return 0 end
    local n = 0
    for itemID, p in pairs(prices) do
        local old = db.live[itemID]
        if not old or old[4] <= at then          -- an AH search made while the scan was read is newer
            local mn, market = Summarize(p[1], p[2])
            db.live[itemID] = { math.floor(mn + 0.5), math.floor(market + 0.5), p[2], at, "scan" }
            n = n + 1
            if ns.OnLiveSaved then ns.OnLiveSaved(itemID) end
        end
    end
    db.scanAt = at
    return n
end

-- An empty result only means "none listed" once the client says the search has finished loading:
-- the update events also fire before the results arrive.
local function HasFull(fn, arg)
    if not fn then return true end                 -- client without the check: trust the event
    local ok, full = pcall(fn, arg)
    return ok and not IsSecret(full) and full == true
end

-- Item searches never return commodities (herbs, ore, leather, cloth...), so an empty item search
-- for one says nothing about whether it is listed.
local function IsCommodity(itemKey)
    local fn, status = C_AuctionHouse.GetItemCommodityStatus, Enum.ItemCommodityStatus
    if not fn or not status then return false end
    local ok, s = pcall(fn, itemKey)
    return ok and not IsSecret(s) and s == status.Commodity
end

local function OnCommodityResults(itemID)
    if not itemID or IsSecret(itemID) then return end
    local rows = {}
    for i = 1, C_AuctionHouse.GetNumCommoditySearchResults(itemID) or 0 do
        local r = C_AuctionHouse.GetCommoditySearchResultInfo(itemID, i)
        if r and r.unitPrice then rows[#rows + 1] = { r.unitPrice, r.quantity or 1 } end
    end
    local total = C_AuctionHouse.GetCommoditySearchResultsQuantity(itemID) or 0
    if total == 0 then
        for _, r in ipairs(rows) do total = total + r[2] end
    end
    if #rows == 0 and (total > 0 or not HasFull(C_AuctionHouse.HasFullCommoditySearchResults, itemID)) then return end
    SaveLive(itemID, rows, total)
end

local function OnItemResults(itemKey)
    if not itemKey or IsSecret(itemKey) or not itemKey.itemID then return end
    local rows, total = {}, 0
    for i = 1, C_AuctionHouse.GetNumItemSearchResults(itemKey) or 0 do
        local r = C_AuctionHouse.GetItemSearchResultInfo(itemKey, i)
        if r and r.buyoutAmount then
            -- buyoutAmount is already the price of ONE item. A row with quantity > 1 is several
            -- identical auctions grouped together (e.g. 5 copies of a pattern at 26g 99s each),
            -- not one stack priced as a whole, so it must not be divided by the quantity.
            local qty = math.max(1, r.quantity or 1)
            rows[#rows + 1] = { r.buyoutAmount, qty }
            total = total + qty
        end
    end
    if #rows == 0 and (IsCommodity(itemKey) or not HasFull(C_AuctionHouse.HasFullItemSearchResults, itemKey)) then return end
    SaveLive(itemKey.itemID, rows, total)
end

-------------------------------------------------------------------------------- lookup + tooltip

-- Public: LiveAHPrices_GetPrice(itemID) -> { min, market, qty, at, source } or nil
function LiveAHPrices_GetPrice(itemID)
    local best
    local api = apiItems[itemID]
    if api and apiHouse then
        best = { min = api[1], market = api[2], qty = api[3], at = apiHouse.snapshotAt, source = "API" }
    end
    local live = db and db.live[itemID]
    if live and (not best or live[4] >= best.at) then
        best = { min = live[1], market = live[2], qty = live[3], at = live[4], source = live[5] or "live" }
    end
    return best
end

-- How many items are in the stack the tooltip is showing (1 when unknown).
-- Blizzard's Set*Item tooltip calls record a getter name + args (e.g. "GetBagItem", bag, slot),
-- which works for Blizzard bags and for bag addons like Bagnon that use SetBagItem.
local STACK_GETTERS = {
    GetBagItem = function(bag, slot)
        local info = C_Container and C_Container.GetContainerItemInfo(bag, slot)
        return info and info.stackCount
    end,
    GetInventoryItem   = function(unit, slot) return GetInventoryItemCount(unit, slot) end,
    GetGuildBankItem   = function(tab, slot) return (select(2, GetGuildBankItemInfo(tab, slot))) end,
    GetLootItem        = function(slot) return (select(3, GetLootSlotInfo(slot))) end,
    GetInboxItem       = function(index, attach) return (select(4, GetInboxItem(index, attach))) end,
    GetSendMailItem    = function(index) return (select(4, GetSendMailItem(index))) end,
    GetTradePlayerItem = function(index) return (select(3, GetTradePlayerItemInfo(index))) end,
    GetTradeTargetItem = function(index) return (select(3, GetTradeTargetItemInfo(index))) end,
}

local function ValidCount(n)
    if n == nil or IsSecret(n) or type(n) ~= "number" or n < 1 then return nil end
    return math.floor(n)
end

-- Max stack size for an item, or nil if the client doesn't know it yet.
local function MaxStack(itemID)
    local ok, n = pcall(function()
        if C_Item and C_Item.GetItemMaxStackSizeByID then return C_Item.GetItemMaxStackSizeByID(itemID) end
        local getInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
        return getInfo and select(8, getInfo(itemID))
    end)
    if ok and type(n) == "number" and not IsSecret(n) then return n end
end

local function RawStackCount(tooltip)
    local info = tooltip.processingInfo
    if not info and tooltip.GetPrimaryTooltipInfo then
        local ok, res = pcall(tooltip.GetPrimaryTooltipInfo, tooltip)
        if ok then info = res end
    end
    if type(info) == "table" and info.getterName then
        local getter = STACK_GETTERS[info.getterName]
        if not getter then return 1 end            -- AH rows, merchant, chat links...: price one item
        local ok, n = pcall(getter, unpack(info.getterArgs or {}))
        return ok and ValidCount(n) or 1
    end
    -- No getter info: fall back to a bag-slot button owning the tooltip.
    local owner = tooltip.GetOwner and tooltip:GetOwner()
    local getBag = owner and (owner.GetBagID or owner.GetBag)   -- Blizzard / Bagnon item buttons
    if getBag and owner.GetID and C_Container then
        local ok, n = pcall(function()
            local i = C_Container.GetContainerItemInfo(getBag(owner), owner:GetID())
            return i and i.stackCount
        end)
        return ok and ValidCount(n) or 1
    end
    return 1
end

-- Items that can't stack are always priced as one: GetInventoryItemCount on an equipped bag slot
-- returns what's *inside* the bag (e.g. 2,750 arrows for an ammo pouch).
local function GetStackCount(tooltip, itemID)
    local max = MaxStack(itemID)
    if max and max <= 1 then return 1 end
    return RawStackCount(tooltip)
end

local shiftTooltip   -- last tooltip that showed a stack total, refreshed when Shift is pressed/released

local function AddPriceLines(tooltip, itemID)
    if shiftTooltip == tooltip then shiftTooltip = nil end
    local p = LiveAHPrices_GetPrice(itemID)
    if not p then return end
    if p.qty == 0 then
        tooltip:AddDoubleLine("AH", "none listed (" .. p.source .. ", " .. Ago(p.at) .. ")", 0.2, 1, 0.6, 0.6, 0.6, 0.6)
        return
    end
    local stack = GetStackCount(tooltip, itemID)
    local status = string.format("%s listed · %s %s", Count(p.qty), p.source, Ago(p.at))
    if stack <= 1 then
        tooltip:AddDoubleLine("AH min", Money(p.min), 0.2, 1, 0.6, 1, 1, 1)
        tooltip:AddDoubleLine("AH market", Money(p.market), 0.2, 1, 0.6, 1, 1, 1)
    elseif IsShiftKeyDown() then
        shiftTooltip = tooltip
        tooltip:AddDoubleLine("AH min (each)", Money(p.min), 0.2, 1, 0.6, 1, 1, 1)
        tooltip:AddDoubleLine("AH market (each)", Money(p.market), 0.2, 1, 0.6, 1, 1, 1)
    else
        shiftTooltip = tooltip
        tooltip:AddDoubleLine("AH min (x" .. Count(stack) .. ")", Money(p.min * stack), 0.2, 1, 0.6, 1, 1, 1)
        tooltip:AddDoubleLine("AH market (x" .. Count(stack) .. ")", Money(p.market * stack), 0.2, 1, 0.6, 1, 1, 1)
        status = status .. " · Shift: each"
    end
    tooltip:AddLine(status, 0.6, 0.6, 0.6)
end

-- Tooltips don't redraw on their own when a modifier changes, so ask for a refresh.
local function RefreshShiftTooltip()
    local tt = shiftTooltip
    if not tt or not tt:IsShown() then shiftTooltip = nil return end
    if tt.RefreshData then
        pcall(tt.RefreshData, tt)
        return
    end
    local owner = tt.GetOwner and tt:GetOwner()
    local onEnter = owner and owner.GetScript and owner:GetScript("OnEnter")
    if onEnter then pcall(onEnter, owner) end
end

local diag = { hookCalls = 0, secretSkips = 0, noId = 0, lastId = nil, lastError = nil }

TooltipDataProcessor.AddTooltipPostCall(Enum.TooltipDataType.Item, function(tooltip, data)
    diag.hookCalls = diag.hookCalls + 1
    local itemID = data and data.id
    if itemID ~= nil and IsSecret(itemID) then diag.secretSkips = diag.secretSkips + 1 return end
    if not itemID or not tooltip.AddDoubleLine then diag.noId = diag.noId + 1 return end
    diag.lastId = itemID
    local ok, err = pcall(AddPriceLines, tooltip, itemID)
    if not ok and not diag.lastError then
        diag.lastError = tostring(err)
        print("|cff33ff99Live AH Prices|r tooltip error (shown once): " .. diag.lastError)
    end
end)

-------------------------------------------------------------------------------- slash commands

-- Every command of the addon, in one place: "help" on any of them prints this list.
local HELP = {
    { "/ahprices", "show this help (also /ahs help, /gph help)" },
    { "/ahprices status", "where prices come from, plus troubleshooting info" },
    { "/ahprices scan", "scan the whole AH, same as its Scan AH button (AH must be open)" },
    { "/ahs [name or id]", "search prices from anywhere; /ahs alone opens or closes the window" },
    { "/ahsell", "show or hide the sell list (AH must be open)" },
    { "/ahsell undercut [amount]", "how much suggested prices undercut the cheapest listing, e.g. 1c or 5s" },
    { "/gph", "show or hide the gold-per-hour tracker" },
    { "/gph reset", "start a new gold-per-hour session" },
    { "/gph pause", "pause or resume the gold-per-hour timer" },
    { "/gph details", "show or hide the gold-per-hour breakdown" },
}

function ns.PrintHelp()
    print("|cff33ff99Live AH Prices|r commands:")
    for _, h in ipairs(HELP) do
        print("  |cffffd100" .. h[1] .. "|r - " .. h[2])
    end
end

local function PrintStatus()
    local P = function(...) print("|cff33ff99Live AH Prices|r:", ...) end
    local build, _, _, toc = GetBuildInfo()
    P("client", build, "interface", toc)
    local data = LiveAHPrices_Data
    if type(data) ~= "table" then
        P("Data/PriceData.lua NOT loaded (LiveAHPrices_Data is " .. type(data) .. "). Restart WoW fully.")
    else
        local n = 0
        for _ in pairs(apiItems) do n = n + 1 end
        P("data file generated", Ago(data.generatedAt or 0), "| house", tostring(apiHouse and apiHouse.id),
          tostring(apiHouse and apiHouse.name), "|", n, "items parsed")
    end
    local live, scanned = 0, 0
    for _, row in pairs(db and db.live or {}) do
        if row[5] == "scan" then scanned = scanned + 1 else live = live + 1 end
    end
    P("live AH results saved:", live, "| from last scan:", scanned,
      db and db.scanAt and ("(scanned " .. Ago(db.scanAt) .. ")") or "(no scan yet)")
    P("scan:", ns.Scan and ns.Scan.Diagnose() or "Scan.lua NOT loaded. Restart WoW fully.")
    P("tooltip hook calls:", diag.hookCalls, "| secret ids:", diag.secretSkips, "| no id:", diag.noId,
      "| last item:", tostring(diag.lastId))
    if diag.lastError then P("last tooltip error:", diag.lastError) end
    local p = LiveAHPrices_GetPrice(2447)
    P("Peacebloom (2447):", p and (Money(p.min) .. " from " .. p.source) or "no price")
end

SLASH_LIVEAHPRICES1 = "/ahprices"
SlashCmdList.LIVEAHPRICES = function(msg)
    msg = string.lower(string.match(msg or "", "^%s*(.-)%s*$"))
    if msg == "status" then
        PrintStatus()
    elseif msg == "scan" then
        if ns.Scan then
            ns.Scan.Start()
        else
            print("|cff33ff99Live AH Prices|r: Scan.lua isn't loaded. Restart WoW fully (a /reload doesn't load new files).")
        end
    else
        if msg ~= "" and msg ~= "help" then print("|cff33ff99Live AH Prices|r: unknown command \"/ahprices " .. msg .. "\".") end
        ns.PrintHelp()
    end
end

-------------------------------------------------------------------------------- events

local frame = CreateFrame("Frame")
frame:RegisterEvent("ADDON_LOADED")
frame:RegisterEvent("PLAYER_LOGIN")
frame:RegisterEvent("COMMODITY_SEARCH_RESULTS_UPDATED")
frame:RegisterEvent("ITEM_SEARCH_RESULTS_UPDATED")
frame:RegisterEvent("MODIFIER_STATE_CHANGED")

frame:SetScript("OnEvent", function(_, event, arg1)
    if event == "MODIFIER_STATE_CHANGED" then
        if arg1 == "LSHIFT" or arg1 == "RSHIFT" then RefreshShiftTooltip() end
        return
    end
    if event == "ADDON_LOADED" and arg1 == ADDON_NAME then
        LiveAHPricesDB = LiveAHPricesDB or {}
        db = LiveAHPricesDB
        db.live = db.live or {}
        local schema = db.schema or 1
        if schema < DB_SCHEMA then
            -- live rows from older versions may be wrong; the API snapshot covers them
            for id, row in pairs(db.live) do
                if schema < 2 or row[3] == 0 then db.live[id] = nil end
            end
            db.schema = DB_SCHEMA
        end
        local cutoff = time() - LIVE_MAX_AGE
        for id, row in pairs(db.live) do
            if row[4] < cutoff then db.live[id] = nil end
        end
        LoadApiData()
    elseif event == "PLAYER_LOGIN" then
        if apiHouse then
            print(string.format("|cff33ff99Live AH Prices|r: %s snapshot from %s. Type /ahprices for commands.", apiHouse.name or "API", Ago(apiHouse.snapshotAt)))
        else
            print("|cff33ff99Live AH Prices|r: no API snapshot yet. Prices will appear after you search the AH, click Scan AH there, or run ah_sync.py. Type /ahprices for commands.")
        end
    elseif event == "COMMODITY_SEARCH_RESULTS_UPDATED" then
        OnCommodityResults(arg1)
    elseif event == "ITEM_SEARCH_RESULTS_UPDATED" then
        OnItemResults(arg1)
    end
end)
