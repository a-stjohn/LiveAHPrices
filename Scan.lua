-- Full AH scan without the companion app: one C_AuctionHouse.ReplicateItems() call returns every
-- auction on the house. The server allows that about once every 15 minutes (scans by other addons
-- count too) and silently ignores calls in between, so a missing reply is reported after a timeout.

local _, ns = ...
local COOLDOWN = 15 * 60
local TIMEOUT = 90           -- seconds to wait for the server's reply
local BATCH = 2000           -- auctions read per frame, so a big house doesn't freeze the client

local Scan = {}
ns.Scan = Scan

local state = "idle"         -- idle | waiting | reading
local token = 0              -- invalidates the timeout of an earlier request
local ahOpen = false
local index, total, auctions, prices, answeredAt
local button, worker

local function P(msg) print("|cff33ff99Live AH Prices|r: " .. msg) end

local function IsSecret(v) return issecretvalue ~= nil and issecretvalue(v) end

local function Supported()
    local ah = C_AuctionHouse
    return ah and ah.ReplicateItems and ah.GetNumReplicateItems and ah.GetReplicateItemInfo and true or false
end

local function CooldownLeft()
    local db = ns.GetDB and ns.GetDB()
    local last = db and db.scanRequestedAt
    return last and math.max(0, last + COOLDOWN - time()) or 0
end

local function Clock(s) return string.format("%d:%02d", math.floor(s / 60), s % 60) end

local function Refresh()
    if not button then return end
    if state == "waiting" then
        button:SetText("Waiting...")
    elseif state == "reading" then
        button:SetText(string.format("Scanning %d%%", total > 0 and math.floor(index * 100 / total) or 0))
    else
        local left = CooldownLeft()
        button:SetText(left > 0 and ("Scan (" .. Clock(left) .. ")") or "Scan AH")
    end
end

local function Finish()
    state, prices = "idle", nil
    if worker then worker:Hide() end
    Refresh()
end

-- GetReplicateItemInfo: name, texture, count, quality, usable, level, levelType, minBid, minIncrement,
-- buyoutPrice, bidAmount, highBidder, bidderFullName, owner, ownerFullName, saleStatus, itemID, hasAllInfo.
-- itemID and prices are there even when hasAllInfo is false (that only covers name/link).
local function ReadAuction(i)
    local _, _, count, _, _, _, _, _, _, buyout, _, _, _, _, _, _, itemID = C_AuctionHouse.GetReplicateItemInfo(i)
    return itemID, count, buyout
end

local function ReadBatch()
    local last = math.min(index + BATCH, total)
    for i = index, last - 1 do                   -- replicate indexes start at 0
        local ok, itemID, count, buyout = pcall(ReadAuction, i)
        if ok and type(itemID) == "number" and type(buyout) == "number" and buyout > 0
           and not IsSecret(itemID) and not IsSecret(buyout) and not IsSecret(count) then
            -- buyoutPrice is for the whole stack, same as the API's non-commodity "buyout"
            count = math.max(1, type(count) == "number" and count or 1)
            local p = prices[itemID]
            if not p then p = { {}, 0 }; prices[itemID] = p end
            p[1][#p[1] + 1] = { buyout / count, count }
            p[2] = p[2] + count
            auctions = auctions + 1
        end
    end
    index = last
    if index < total then Refresh() return end
    local n = ns.SaveScan(prices, answeredAt)
    P(string.format("scan done: %s auctions with a buyout, %s items priced.", ns.Count(auctions), ns.Count(n)))
    Finish()
end

local function OnReplicate()
    if state ~= "waiting" then return end        -- another addon's scan, or a late duplicate
    answeredAt = time()
    local db = ns.GetDB and ns.GetDB()
    if db then db.scanRequestedAt = answeredAt end
    total = C_AuctionHouse.GetNumReplicateItems() or 0
    if IsSecret(total) or total == 0 then
        P("the server returned no auctions. Try again in a few minutes.")
        Finish()
        return
    end
    state, index, auctions, prices = "reading", 0, 0, {}
    worker:Show()
    Refresh()
end

function Scan.Start()
    if not Supported() then P("this client has no full-scan API (C_AuctionHouse.ReplicateItems).") return end
    if state ~= "idle" then P("a scan is already running.") return end
    if not ahOpen then P("open the Auction House first, then click Scan or type /ahprices scan.") return end
    local left = CooldownLeft()
    if left > 0 then
        P("the server allows one full scan every 15 minutes. Next scan in " .. Clock(left) .. ".")
        return
    end
    local ok, err = pcall(C_AuctionHouse.ReplicateItems)
    if not ok then P("scan request failed: " .. tostring(err)) return end
    state = "waiting"
    token = token + 1
    local mine = token
    P("scanning the Auction House. This can take up to a minute; keep the AH open until it finishes.")
    Refresh()
    if C_Timer then
        C_Timer.After(TIMEOUT, function()
            if state == "waiting" and token == mine then
                P("the server didn't send the scan. It allows one full scan every 15 minutes, and scans by other addons count too. Try again later.")
                Finish()
            end
        end)
    end
end

function Scan.State() return state end

local function ShowTooltip(self)
    GameTooltip:SetOwner(self, "ANCHOR_BOTTOM")
    GameTooltip:AddLine("Live AH Prices: full scan")
    GameTooltip:AddLine("Reads every auction on this house and saves its prices. Per item, the newest price wins, whether it came from a scan, an AH search or the API snapshot.", 1, 1, 1, true)
    local db = ns.GetDB and ns.GetDB()
    GameTooltip:AddLine(db and db.scanAt and ("Last scan: " .. ns.Ago(db.scanAt)) or "No scan yet.", 0.6, 0.6, 0.6)
    local left = CooldownLeft()
    if left > 0 and state == "idle" then
        GameTooltip:AddLine("Next scan allowed in " .. Clock(left) .. ".", 0.6, 0.6, 0.6)
    end
    GameTooltip:Show()
end

local buttonError              -- why the button couldn't be made, for /ahprices

-- Made even without the scan API, so a click can say why scanning doesn't work.
local function MakeButton()
    button = CreateFrame("Button", nil, AuctionHouseFrame, "UIPanelButtonTemplate")
    button:SetSize(120, 24)
    -- Below the window, in line with the Buy/Sell/Auctions tabs: inside the title bar the
    -- window's border art is drawn over it.
    button:SetPoint("TOPRIGHT", AuctionHouseFrame, "BOTTOMRIGHT", -4, -2)
    button:SetFrameLevel(AuctionHouseFrame:GetFrameLevel() + 10)
    button:SetScript("OnClick", function() Scan.Start() end)
    button:SetScript("OnEnter", ShowTooltip)
    button:SetScript("OnLeave", function() GameTooltip:Hide() end)
    local acc = 0
    button:SetScript("OnUpdate", function(_, elapsed)   -- keeps the cooldown countdown current
        acc = acc + elapsed
        if acc >= 0.5 then acc = 0; Refresh() end
    end)
    Scan.button = button
    Refresh()
end

local function CreateButton()
    if button or not AuctionHouseFrame then return end
    local ok, err = pcall(MakeButton)
    if not ok then
        if button then button:Hide() end
        button, Scan.button, buttonError = nil, nil, tostring(err)
    end
end

function Scan.Diagnose()
    local parts = { "scan API " .. (Supported() and "available" or "MISSING") }
    parts[#parts + 1] = "AH frame " .. (AuctionHouseFrame and "loaded" or "not loaded yet")
    parts[#parts + 1] = "button " .. (button and (button:IsShown() and "shown" or "hidden") or "not created")
    if buttonError then parts[#parts + 1] = "error: " .. buttonError end
    return table.concat(parts, " | ")
end

worker = CreateFrame("Frame")
worker:Hide()
worker:SetScript("OnUpdate", ReadBatch)

local events = CreateFrame("Frame")
events:RegisterEvent("ADDON_LOADED")
events:RegisterEvent("AUCTION_HOUSE_SHOW")
events:RegisterEvent("AUCTION_HOUSE_CLOSED")
events:RegisterEvent("REPLICATE_ITEM_LIST_UPDATE")
events:SetScript("OnEvent", function(_, event, arg1)
    if event == "ADDON_LOADED" then
        if arg1 == "Blizzard_AuctionHouseUI" then CreateButton() end
    elseif event == "AUCTION_HOUSE_SHOW" then
        ahOpen = true
        -- AuctionHouseFrame is load-on-demand and may not exist yet when this event reaches us.
        CreateButton()
        if not button and C_Timer then C_Timer.After(0, CreateButton) end
        Refresh()
    elseif event == "AUCTION_HOUSE_CLOSED" then
        ahOpen = false
        -- Once reading, the list is already on the client, so only a pending request is dropped.
        if state == "waiting" then
            P("scan cancelled: the Auction House closed before the data arrived.")
            Finish()
        end
    elseif event == "REPLICATE_ITEM_LIST_UPDATE" then
        OnReplicate()
    end
end)
