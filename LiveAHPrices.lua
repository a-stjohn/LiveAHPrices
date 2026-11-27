-- Live AH Prices (WoW: Forever)
-- Adds auction house prices to item tooltips. Two price sources, newest wins:
--   1. "live": results of any Auction House search you run in game (saved automatically)
--   2. "API":  the Battle.net snapshot written to Data/PriceData.lua by companion/ah_sync.py

local ADDON_NAME = ...
local MARKET_FRACTION = 0.15   -- must match ah_sync.py
local LIVE_MAX_AGE = 14 * 86400

local db                       -- SavedVariables: LiveAHPricesDB
local apiItems = {}            -- [itemID] = { min, market, qty }
local apiHouse                 -- { id, name, snapshotAt }

-------------------------------------------------------------------------------- helpers

local function IsSecret(v)
    return issecretvalue ~= nil and issecretvalue(v)
end

local function Money(copper)
    return GetCoinTextureString(math.floor(copper + 0.5))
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
        return
    end
    local mn, market = Summarize(rows, totalQty)
    db.live[itemID] = { math.floor(mn + 0.5), math.floor(market + 0.5), totalQty, time() }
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
    SaveLive(itemID, rows, total)
end

local function OnItemResults(itemKey)
    if not itemKey or IsSecret(itemKey) or not itemKey.itemID then return end
    local rows, total = {}, 0
    for i = 1, C_AuctionHouse.GetNumItemSearchResults(itemKey) or 0 do
        local r = C_AuctionHouse.GetItemSearchResultInfo(itemKey, i)
        if r and r.buyoutAmount then
            local qty = math.max(1, r.quantity or 1)
            rows[#rows + 1] = { r.buyoutAmount / qty, qty }
            total = total + qty
        end
    end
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
        best = { min = live[1], market = live[2], qty = live[3], at = live[4], source = "live" }
    end
    return best
end

local function AddPriceLines(tooltip, itemID)
    local p = LiveAHPrices_GetPrice(itemID)
    if not p then return end
    if p.qty == 0 then
        tooltip:AddDoubleLine("AH", "none listed (" .. p.source .. ", " .. Ago(p.at) .. ")", 0.2, 1, 0.6, 0.6, 0.6, 0.6)
        return
    end
    tooltip:AddDoubleLine("AH min", Money(p.min), 0.2, 1, 0.6, 1, 1, 1)
    tooltip:AddDoubleLine("AH market", Money(p.market), 0.2, 1, 0.6, 1, 1, 1)
    tooltip:AddLine(string.format("%s listed · %s %s", BreakUpLargeNumbers(p.qty), p.source, Ago(p.at)), 0.6, 0.6, 0.6)
end

TooltipDataProcessor.AddTooltipPostCall(Enum.TooltipDataType.Item, function(tooltip, data)
    local itemID = data and data.id
    if not itemID or IsSecret(itemID) or not tooltip.AddDoubleLine then return end
    AddPriceLines(tooltip, itemID)
end)

-------------------------------------------------------------------------------- events

local frame = CreateFrame("Frame")
frame:RegisterEvent("ADDON_LOADED")
frame:RegisterEvent("PLAYER_LOGIN")
frame:RegisterEvent("COMMODITY_SEARCH_RESULTS_UPDATED")
frame:RegisterEvent("ITEM_SEARCH_RESULTS_UPDATED")

frame:SetScript("OnEvent", function(_, event, arg1)
    if event == "ADDON_LOADED" and arg1 == ADDON_NAME then
        LiveAHPricesDB = LiveAHPricesDB or {}
        db = LiveAHPricesDB
        db.live = db.live or {}
        local cutoff = time() - LIVE_MAX_AGE
        for id, row in pairs(db.live) do
            if row[4] < cutoff then db.live[id] = nil end
        end
        LoadApiData()
    elseif event == "PLAYER_LOGIN" then
        if apiHouse then
            print(string.format("|cff33ff99Live AH Prices|r: %s snapshot from %s.", apiHouse.name or "API", Ago(apiHouse.snapshotAt)))
        else
            print("|cff33ff99Live AH Prices|r: no API snapshot yet. Prices will appear after you search the AH, or after running ah_sync.py.")
        end
    elseif event == "COMMODITY_SEARCH_RESULTS_UPDATED" then
        OnCommodityResults(arg1)
    elseif event == "ITEM_SEARCH_RESULTS_UPDATED" then
        OnItemResults(arg1)
    end
end)
