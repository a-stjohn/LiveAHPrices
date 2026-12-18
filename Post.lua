-- Sell list: a panel beside the Auction House that keeps the items you sell, suggests a price for
-- each, and posts them one at a time. The game only allows a post inside a real click or key press,
-- so there is no "post everything" button: Post posts the next item, and a key bound to
-- /click LiveAHPricesPostButton turns that into one key press per item.

local _, ns = ...
local Sell = {}
ns.Sell = Sell

local ROWS, ROW_H, WIDTH = 14, 20, 460
local DURATIONS = { "2h", "8h", "24h" }   -- Forever's post durations, by the index the API takes
local POST_TIMEOUT = 20                   -- seconds to wait for the server to confirm a post
local CONFIRM_TIMEOUT = 60                -- seconds a server price warning waits for your confirm click
local SEARCH_TIMEOUT = 5
local SEARCH_TRIES = 3                    -- a search with no answer goes back in the queue this many times
local FRESH_FOR = 120                     -- seconds before an item is searched again
local AH_CUT = 0.05

local function P(msg) print("|cff33ff99Live AH Prices|r: " .. msg) end
local function IsSecret(v) return issecretvalue ~= nil and issecretvalue(v) end
local function Num(v) if type(v) == "number" and not IsSecret(v) then return v end end

local ahOpen = false
local panel, toggle
local bags = {}          -- [itemID] = { count, bag, slot, quality, link, sameLink }, unbound items only
local fresh = {}         -- [itemID] = { comp = cheapest other seller (per unit), own = your cheapest, at },
                         -- from this AH visit only
local pending            -- the post waiting for the server's answer
local postToken, searchToken = 0, 0
local searching          -- itemID of the search in flight
local searchQueue = {}
local searchTries = {}   -- [itemID] = searches sent this visit without an answer
local posted = {}        -- [itemID] = bag count when its post was confirmed; skipped until the bags change
local display = {}       -- list order
-- The list itself lasts one AH visit: it starts empty each time the AH opens.
local items = {}         -- itemIDs in the order added
local prices = {}        -- [itemID] = copper you typed
local ignore = {}        -- [itemID] = true: removed, so "Add from bags" skips it
local offset = 0
local lastError
local selected           -- itemID last opened in the AH's Buy view

-- db.sell = { duration, shown }
local function SDB()
    local db = ns.GetDB and ns.GetDB()
    if not db then return nil end
    local s = db.sell or {}
    db.sell = s
    s.items, s.prices, s.ignore, s.lastPost = nil, nil, nil, nil   -- older versions saved the list
    s.duration = s.duration or 3
    if s.shown == nil then s.shown = true end
    return s
end

local function InList(id)
    for i, v in ipairs(items) do if v == id then return i end end
    return false
end

-------------------------------------------------------------------------------- money text

local function PlainMoney(c)
    local g, s, cp = math.floor(c / 10000), math.floor(c / 100) % 100, c % 100
    local t = {}
    if g > 0 then t[#t + 1] = g .. "g" end
    if s > 0 then t[#t + 1] = s .. "s" end
    if cp > 0 or #t == 0 then t[#t + 1] = cp .. "c" end
    return table.concat(t, " ")
end

-- "1g 20s 5c", "1g20s", "50s", "75c", or a number of gold ("1.5" is 1g 50s).
-- Returns copper, nil for an empty box, false for text it can't read (or a zero price).
function Sell.ParseMoney(text)
    text = string.lower(string.gsub(text or "", "%s+", ""))
    if text == "" then return nil end
    local total = tonumber(text)
    if total then
        total = total * 10000
    else
        total = 0
        local rest = string.gsub(text, "(%d+%.?%d*)([gsc])", function(n, unit)
            total = total + tonumber(n) * (unit == "g" and 10000 or unit == "s" and 100 or 1)
            return ""
        end)
        if rest ~= "" then return false end
    end
    total = math.floor(total + 0.5)
    return total > 0 and total or false
end

-------------------------------------------------------------------------------- items and bags

local function ItemInfo(id, field)
    local getInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
    if not getInfo then return nil end
    local ok, v = pcall(function() return (select(field, getInfo(id))) end)
    if ok and not IsSecret(v) then return v end
end

local function Name(id)
    local n = C_Item and C_Item.GetItemNameByID and C_Item.GetItemNameByID(id)
    if n and not IsSecret(n) then return n end
    return ItemInfo(id, 1) or ("item " .. id)
end

local function Link(id)
    local b = bags[id]
    return (b and b.link) or ItemInfo(id, 2) or Name(id)
end

local function Icon(id)
    if C_Item and C_Item.GetItemIconByID then return C_Item.GetItemIconByID(id) end
    if GetItemIcon then return GetItemIcon(id) end
end

local function Color(id)
    local q = C_Item and C_Item.GetItemQualityByID and C_Item.GetItemQualityByID(id)
    local c = q and not IsSecret(q) and ITEM_QUALITY_COLORS and ITEM_QUALITY_COLORS[q]
    if c then return c.r, c.g, c.b end
    return 1, 1, 1
end

local function IdFromLink(link)
    return type(link) == "string" and not IsSecret(link) and tonumber(string.match(link, "item:(%d+)")) or nil
end

local function ScanBags()
    wipe(bags)
    local C = C_Container
    if not (C and C.GetContainerNumSlots and C.GetContainerItemInfo) then return end
    -- 0 is the backpack; the reagent bag comes right after the four normal bags
    for bag = 0, NUM_TOTAL_EQUIPPED_BAG_SLOTS or NUM_BAG_SLOTS or 4 do
        for slot = 1, C.GetContainerNumSlots(bag) or 0 do
            local info = C.GetContainerItemInfo(bag, slot)
            local id = info and Num(info.itemID)
            if id and info.isBound ~= true then
                local n = Num(info.stackCount) or 1
                local link = not IsSecret(info.hyperlink) and info.hyperlink or nil
                local b = bags[id]
                if not b then
                    bags[id] = { count = n, bag = bag, slot = slot, quality = Num(info.quality), link = link, sameLink = n }
                else
                    b.count = b.count + n
                    -- Gear with a random suffix shares an item id, but a multi-post only takes identical copies
                    if link == b.link then b.sameLink = b.sameLink + n end
                end
            end
        end
    end
end

local function ItemLocationFor(id)
    local b = bags[id]
    if not b or not (ItemLocation and ItemLocation.CreateFromBagAndSlot) then return nil end
    return ItemLocation:CreateFromBagAndSlot(b.bag, b.slot)
end

-- true for a commodity (herbs, ore, cloth...), false for an item, nil when the client doesn't know yet
local function IsCommodity(loc)
    local status = Enum and Enum.ItemCommodityStatus
    if not (loc and status and C_AuctionHouse.GetItemCommodityStatus) then return nil end
    local ok, s = pcall(C_AuctionHouse.GetItemCommodityStatus, loc)
    if not ok or IsSecret(s) then return nil end
    if s == status.Commodity then return true elseif s == status.Item then return false end
end

-------------------------------------------------------------------------------- prices

-- Below this, selling to a vendor pays more than the AH does after its 5% cut.
local function VendorFloor(id)
    local v = Num(ItemInfo(id, 11))
    if v and v > 0 then return math.ceil(v / (1 - AH_CUT)) end
end

-- Cheapest buyout from this AH visit's search, yours included, and whether it's yours.
local function LiveMin(id)
    local f = fresh[id]
    if not f then return nil end
    if f.comp and f.own then return math.min(f.comp, f.own), f.own < f.comp end
    return f.comp or f.own, f.comp == nil and f.own ~= nil
end

-- Price per unit to post at, why, and whether the vendor floor raised it. Only live AH data counts:
-- saved and API prices can be hours old, so an item waits for its search instead.
function Sell.Suggest(id)
    local typed = prices[id]
    if typed then return typed, "the price you typed" end
    local f = fresh[id]
    if not f then return nil, "waiting for the AH search. Click the item to search it now, or type a price" end
    local price = LiveMin(id)
    if not price then return nil, "none listed on the AH right now: type a price" end
    local floor = VendorFloor(id)
    if floor and price < floor then
        return floor, "raised to the vendor price: below this, a vendor pays more than the AH after its 5% cut", true
    end
    return price, "the lowest buyout on the AH (searched " .. ns.Ago(f.at) .. ")"
end

-------------------------------------------------------------------------------- price searches

local Refresh, NextSearch

local function Sorts()
    local order = Enum and Enum.AuctionHouseSortOrder
    return { { sortOrder = order and order.Price or 0, reverseSort = false } }
end

-- Commodities are one listing per item id. Other items are searched by the exact copy in your bags,
-- so a random-suffix item is priced against the same suffix.
local function SearchKey(id)
    local ah = C_AuctionHouse
    local loc = ItemLocationFor(id)
    if IsCommodity(loc) == false and ah.GetItemKeyFromItem then
        local ok, key = pcall(ah.GetItemKeyFromItem, loc)
        if ok and type(key) == "table" and not IsSecret(key) then return key end
    end
    return ah.MakeItemKey and ah.MakeItemKey(id)
end

local function QueueSearches()
    wipe(searchQueue)
    for _, id in ipairs(display) do
        if bags[id] then searchQueue[#searchQueue + 1] = id end
    end
    NextSearch()
end

function NextSearch()
    local ah = C_AuctionHouse
    if searching or pending or not ahOpen or not (panel and panel:IsShown()) then return end
    if not (ah and ah.SendSellSearchQuery) then return end
    -- AUCTION_HOUSE_THROTTLED_SYSTEM_READY calls this again
    if ah.IsThrottledMessageSystemReady and not ah.IsThrottledMessageSystemReady() then return end
    while #searchQueue > 0 do
        local id = table.remove(searchQueue, 1)
        local f = fresh[id]
        if bags[id] and InList(id) and not (f and time() - f.at < FRESH_FOR) then
            local key = SearchKey(id)
            if key and pcall(ah.SendSellSearchQuery, key, Sorts(), true) then
                searching, searchToken = id, searchToken + 1
                local mine = searchToken
                if C_Timer then
                    C_Timer.After(SEARCH_TIMEOUT, function()
                        if searching ~= id or searchToken ~= mine then return end
                        -- a newer search, such as the AH's own Buy view, can replace ours unanswered
                        searching = nil
                        searchTries[id] = (searchTries[id] or 0) + 1
                        if searchTries[id] < SEARCH_TRIES then searchQueue[#searchQueue + 1] = id end
                        NextSearch()
                    end)
                end
                return
            end
        end
    end
end

local function Fresh(id, comp, own)
    fresh[id] = { comp = comp, own = own, at = time() }
    searchTries[id] = nil
    if searching == id then
        searching = nil
        if C_Timer then C_Timer.After(0.2, NextSearch) else NextSearch() end
    end
    Refresh()
end

local function Full(fn, arg)
    if not fn then return true end
    local ok, full = pcall(fn, arg)
    return ok and full == true
end

local function OnCommodityResults(id)
    id = Num(id)
    if not id or not InList(id) then return end
    local ah = C_AuctionHouse
    local n = Num(ah.GetNumCommoditySearchResults(id)) or 0
    if n == 0 and not Full(ah.HasFullCommoditySearchResults, id) then return end
    local comp, own
    for i = 1, n do
        local r = ah.GetCommoditySearchResultInfo(id, i)
        local price = r and Num(r.unitPrice)
        if price then
            local mine = Num(r.numOwnerItems) or 0
            if mine > 0 then own = math.min(own or price, price) end
            if (Num(r.quantity) or 1) > mine then comp = math.min(comp or price, price) end
        end
    end
    Fresh(id, comp, own)
end

local function OnItemResults(key)
    local id = type(key) == "table" and not IsSecret(key) and Num(key.itemID)
    if not id or not InList(id) then return end
    local ah = C_AuctionHouse
    local n = Num(ah.GetNumItemSearchResults(key)) or 0
    if n == 0 and not Full(ah.HasFullItemSearchResults, key) then return end
    local comp, own
    for i = 1, n do
        local r = ah.GetItemSearchResultInfo(key, i)
        local price = r and Num(r.buyoutAmount)      -- already the price of one item
        if price then
            if r.containsOwnerItem == true or r.containsAccountItem == true then
                own = math.min(own or price, price)
            else
                comp = math.min(comp or price, price)
            end
        end
    end
    Fresh(id, comp, own)
end

-------------------------------------------------------------------------------- showing an item in the AH

local function KeyIsCommodity(key)
    local info = C_AuctionHouse.GetItemKeyInfo and C_AuctionHouse.GetItemKeyInfo(key)
    if type(info) ~= "table" or IsSecret(info.isCommodity) then return nil end
    return info.isCommodity == true
end

-- Opens the item's listings in the AH's own Buy view. That search fires the same result events as
-- ours, so it refreshes this list's price and the saved price the tooltips show.
local function ShowInAH(id, tries)
    local ahf, modes = AuctionHouseFrame, AuctionHouseFrameDisplayMode
    if not (ahOpen and ahf and ahf.SetDisplayMode and modes) then P("open the Auction House first.") return end
    local key = SearchKey(id)
    if not key then return end
    selected = id
    Refresh()
    local commodity = IsCommodity(ItemLocationFor(id))
    if commodity == nil then commodity = KeyIsCommodity(key) end
    if commodity == nil then
        -- GetItemKeyInfo asks the server the first time and usually has the answer a moment later
        tries = (tries or 0) + 1
        if tries <= 5 and C_Timer then
            C_Timer.After(0.3, function() if selected == id and ahOpen then ShowInAH(id, tries) end end)
        else
            P(Name(id) .. ": the game hasn't loaded this item's details yet. Click it again in a moment.")
        end
        return
    end
    local ok, err = pcall(function()
        -- The Buy views send their search from OnShow, for whatever item they hold by then, so the
        -- item goes in before the mode switch (the AH's own browse click does the same). A view that
        -- is already showing gets no OnShow, so it's asked to search directly.
        local contexts = AuctionHouseSearchContext or {}
        local frame, mode, context
        if commodity then
            frame, mode, context = ahf.CommoditiesBuyFrame, modes.CommoditiesBuy, contexts.BuyCommodities
            frame:SetItemIDAndPrice(id, LiveMin(id) or 0)
        else
            frame, mode, context = ahf.ItemBuyFrame, modes.ItemBuy, contexts.BuyItems
            frame:SetItemKey(key)
        end
        local wasShown = frame.IsShown and frame:IsShown()
        ahf:SetDisplayMode(mode)
        if wasShown and context and ahf.RefreshSearchResults then ahf:RefreshSearchResults(context, key) end
    end)
    if not ok then P("couldn't show " .. Name(id) .. " in the Auction House: " .. tostring(err)) end
end

function Sell.ShowInAH(id) ShowInAH(id) end

-------------------------------------------------------------------------------- list

-- Items no longer in the bags (posted, sold, mailed...) leave the list.
local function Rebuild()
    for i = #items, 1, -1 do
        local id = items[i]
        if not bags[id] then table.remove(items, i); prices[id] = nil end
    end
    wipe(display)
    for i, id in ipairs(items) do display[i] = id end
end

-- How many to post: a commodity goes up as one auction of everything; items go up as one auction
-- each, and a multi-post only takes copies identical to the first one found.
local function PostQty(id, commodity)
    local b = bags[id]
    if not b then return 0 end
    if commodity == false then return b.sameLink end
    return b.count
end

-- The server can confirm a post before the bags catch up, and those items are already gone.
local function Postable(id)
    local b = bags[id]
    if not b then return nil end
    if posted[id] then
        if b.count >= posted[id] then return nil end
        posted[id] = nil
    end
    return Sell.Suggest(id)
end

local function NextPost()
    for _, id in ipairs(display) do
        local price = Postable(id)
        if price then return id, price end
    end
end

local function CountPostable()
    local n = 0
    for _, id in ipairs(display) do
        if Postable(id) then n = n + 1 end
    end
    return n
end

function Sell.Add(id)
    if not id then return false end
    ignore[id] = nil
    if InList(id) then return false end
    ScanBags()
    if not bags[id] then
        P(Name(id) .. " isn't in your bags. The sell list only takes items you can post now.")
        return false
    end
    items[#items + 1] = id
    Rebuild()
    searchQueue[#searchQueue + 1] = id
    NextSearch()
    Refresh()
    return true
end

function Sell.Remove(id)
    local i = InList(id)
    if not i then return end
    table.remove(items, i)
    prices[id] = nil
    ignore[id] = true
    if pending and pending.id == id and pending.warning then pending = nil end
    Rebuild()
    Refresh()
end

local function Sellable(id)
    local loc = ItemLocationFor(id)
    local valid = C_AuctionHouse and C_AuctionHouse.IsSellItemValid
    if not (loc and valid) then return true end
    local ok, yes = pcall(valid, loc, false)
    return not ok or IsSecret(yes) or yes ~= false
end

-- Adds every unbound, non-junk item in your bags that has an AH price, except ones you removed.
function Sell.AddFromBags()
    ScanBags()
    local found = {}
    for id, b in pairs(bags) do
        if not InList(id) and not ignore[id] and (b.quality or 1) >= 1 and LiveAHPrices_GetPrice(id) and Sellable(id) then
            found[#found + 1] = id
        end
    end
    table.sort(found, function(a, b)
        local x, y = bags[a], bags[b]
        if x.bag ~= y.bag then return x.bag < y.bag end
        return x.slot < y.slot
    end)
    for _, id in ipairs(found) do items[#items + 1] = id end
    Rebuild()
    for _, id in ipairs(found) do searchQueue[#searchQueue + 1] = id end
    NextSearch()
    Refresh()
    if #found == 0 then
        P("nothing new to add: every unbound item with an AH price is already on the list (or you removed it). Alt-click an item to add it anyway.")
    end
    return #found
end

-------------------------------------------------------------------------------- posting

local function Done(ok, msg)
    local p = pending
    if not p then return end
    pending = nil
    ScanBags()
    if ok then
        lastError = nil
        local b = bags[p.id]
        if b and b.count >= p.before then posted[p.id] = p.before end
        local f = fresh[p.id]
        if f then f.own = math.min(f.own or p.price, p.price) end
        P(string.format("posted %s x%d at %s each.", Link(p.id), p.qty, ns.Money(p.price)))
    else
        lastError = Name(p.id) .. ": " .. (msg or "the post failed")
        P("couldn't post " .. lastError)
    end
    Rebuild()
    Refresh()
    if C_Timer then C_Timer.After(0.3, NextSearch) end
end

local function WaitForServer(seconds)
    postToken = postToken + 1
    local mine = postToken
    if C_Timer then
        C_Timer.After(seconds, function()
            if pending and postToken == mine then
                Done(false, pending.warning and "not confirmed, so it wasn't posted"
                    or "no answer from the server. Check your Auctions tab before posting it again")
            end
        end)
    end
end

-- Asks the server to post with the same details again, after it warned about the price.
local function Confirm()
    local p, ah = pending, C_AuctionHouse
    local ok, err
    if p.commodity then
        ok, err = pcall(ah.ConfirmPostCommodity, p.loc, p.duration, p.qty, p.price)
    else
        ok, err = pcall(ah.ConfirmPostItem, p.loc, p.duration, p.qty, nil, p.price)
    end
    if not ok then Done(false, tostring(err)) return end
    p.warning = nil
    WaitForServer(POST_TIMEOUT)
    Refresh()
end

-- Must run inside a click or key press: the game refuses posts from anywhere else.
function Sell.PostNext()
    if pending then
        if pending.warning then Confirm() return end
        P("still waiting for the server to confirm the last post.")
        return
    end
    if not ahOpen then P("open the Auction House first.") return end
    local s = SDB()
    if not s then return end
    ScanBags()
    Rebuild()
    local id, price = NextPost()
    if not id then
        P("nothing to post: no item on your sell list is in your bags with a price.")
        Refresh()
        return
    end
    local loc = ItemLocationFor(id)
    local commodity = IsCommodity(loc)
    if commodity == nil then
        P(Name(id) .. ": the game hasn't loaded this item's details yet. Click again in a moment.")
        return
    end
    local qty = PostQty(id, commodity)
    local ah = C_AuctionHouse
    local ok, err
    if commodity then
        ok, err = pcall(ah.PostCommodity, loc, s.duration, qty, price)
    else
        ok, err = pcall(ah.PostItem, loc, s.duration, qty, nil, price)
    end
    if not ok then
        lastError = Name(id) .. ": " .. tostring(err)
        P("couldn't post " .. lastError)
        Refresh()
        return
    end
    pending = { id = id, qty = qty, price = price, commodity = commodity, duration = s.duration, loc = loc,
                created = 0, before = bags[id].count }
    WaitForServer(POST_TIMEOUT)
    Refresh()
end

function Sell.Pending() return pending end

local function Deposit(id, qty, commodity)
    local ah, s = C_AuctionHouse, SDB()
    local ok, d
    if commodity and ah.CalculateCommodityDeposit then
        ok, d = pcall(ah.CalculateCommodityDeposit, id, s.duration, qty)
    elseif commodity == false and ah.CalculateItemDeposit then
        ok, d = pcall(ah.CalculateItemDeposit, ItemLocationFor(id), s.duration, qty)
    end
    return ok and Num(d) or nil
end

-------------------------------------------------------------------------------- panel

local function MakeText(parent, font, justify, width)
    local fs = parent:CreateFontString(nil, "OVERLAY", font)
    fs:SetJustifyH(justify)
    fs:SetWordWrap(false)
    if width then fs:SetWidth(width) end
    return fs
end

local function UpdateRows()
    local total = #display
    offset = math.max(0, math.min(offset, total - ROWS))
    for i = 1, ROWS do
        local row = panel.rows[i]
        local id = display[offset + i]
        row.itemID = id
        if id then
            local b = bags[id]
            local price, _, floored = Sell.Suggest(id)
            local typed = prices[id] ~= nil
            row.icon:SetTexture(Icon(id))
            row.icon:SetDesaturated(not b)
            row.name:SetText(Name(id))
            if b then row.name:SetTextColor(Color(id)) else row.name:SetTextColor(0.5, 0.5, 0.5) end
            row.have:SetText(b and ns.Count(b.count) or "0")
            local min, yours = LiveMin(id)
            if min then
                row.min:SetText(PlainMoney(min))
                if yours then row.min:SetTextColor(0.5, 0.8, 1) else row.min:SetTextColor(1, 1, 1) end
            else
                row.min:SetText(fresh[id] and "none" or "-")
                row.min:SetTextColor(0.6, 0.6, 0.6)
            end
            if id == selected then row:LockHighlight() else row:UnlockHighlight() end
            if not row.box:HasFocus() then
                row.shownText = price and PlainMoney(price) or ""
                row.box:SetText(row.shownText)
                if not price then row.box:SetTextColor(0.6, 0.6, 0.6)
                elseif typed then row.box:SetTextColor(1, 1, 1)
                elseif floored then row.box:SetTextColor(1, 0.6, 0.2)
                else row.box:SetTextColor(0.4, 1, 0.4) end
            end
            row:Show()
        else
            row:Hide()
        end
    end
    panel.empty:SetShown(total == 0)
end

local function UpdateFooter()
    local s = SDB()
    panel.duration:SetText("Duration: " .. DURATIONS[s.duration])
    local post = panel.post
    if pending then
        post:SetText(pending.warning and "Confirm post"
            or (not pending.commodity and pending.qty > 1) and string.format("Posting %d/%d...", pending.created, pending.qty)
            or "Posting...")
    else
        local n = CountPostable()
        post:SetText(n > 0 and string.format("Post next (%d)", n) or "Nothing to post")
    end

    local id, price = NextPost()
    local line
    if pending and pending.warning then
        line = "|cffff9933The server warns this price is unusual. Click Confirm post to post anyway, or remove the item.|r"
    elseif pending then
        line = string.format("Posting %s x%d at %s each...", Name(pending.id), pending.qty, ns.Money(pending.price))
    elseif id then
        local commodity = IsCommodity(ItemLocationFor(id))
        local qty = PostQty(id, commodity)
        line = string.format("Next: %s x%d at %s = %s", Name(id), qty, ns.Money(price), ns.Money(price * qty))
        local d = Deposit(id, qty, commodity)
        if d then line = line .. string.format(" (deposit %s)", ns.Money(d)) end
    elseif lastError then
        line = "|cffff6060Couldn't post " .. lastError .. "|r"
    else
        line = "Nothing to post. Alt-click or drag items here to add them."
    end
    if lastError and (id or pending) then line = "|cffff6060Last post failed: " .. lastError .. "|r\n" .. line end
    panel.next:SetText(line)
end

function Refresh()
    if toggle then toggle:SetText(panel and panel:IsShown() and "Hide sell list" or "Sell list") end
    if not panel or not panel:IsShown() then return end
    UpdateRows()
    UpdateFooter()
end

local function AddFromCursor()
    if not GetCursorInfo then return end
    local kind, id, link = GetCursorInfo()
    if kind ~= "item" then return end
    id = Num(id) or IdFromLink(link)
    if id then
        if ClearCursor then ClearCursor() end
        Sell.Add(id)
    end
end

local function OnRowEnter(row)
    local id = row.itemID
    if not id then return end
    GameTooltip:SetOwner(row, "ANCHOR_RIGHT")
    GameTooltip:SetItemByID(id)     -- the tooltip hook adds the AH price lines
    local price, why = Sell.Suggest(id)
    GameTooltip:AddLine(" ")
    GameTooltip:AddLine("Sell list: " .. (price and ns.Money(price) .. " each, " or "") .. why, 1, 1, 1, true)
    local f = fresh[id]
    if f then
        local min, yours = LiveMin(id)
        GameTooltip:AddLine("Lowest buyout: " .. (min and ns.Money(min) .. (yours and " (yours)" or "") or "none listed")
            .. ", searched " .. ns.Ago(f.at), 0.6, 0.6, 0.6)
    end
    GameTooltip:AddLine("Click: show its listings in the Auction House. Shift-click: link in chat. "
        .. "Clear the price box to go back to the suggested price.", 0.6, 0.6, 0.6, true)
    GameTooltip:Show()
end

local function OnRowClick(row)
    local id = row.itemID
    if not id then return end
    if GetCursorInfo and GetCursorInfo() == "item" then AddFromCursor() return end
    local modified = (IsShiftKeyDown and IsShiftKeyDown()) or (IsControlKeyDown and IsControlKeyDown())
        or (IsAltKeyDown and IsAltKeyDown())
    if not modified then ShowInAH(id) return end
    local link = Link(id)
    if link and HandleModifiedItemClick then HandleModifiedItemClick(link) end
end

local function OnPriceCommit(box)
    local row = box:GetParent()
    local id = row and row.itemID
    if not id then return end
    local text = box:GetText() or ""
    if text == row.shownText then return end   -- left the box without changing it
    local copper = Sell.ParseMoney(text)
    if copper == false then
        P("couldn't read \"" .. text .. "\" as a price. Try 1g 20s, 45s, 75c or 1.5 (gold).")
    elseif copper == nil then
        prices[id] = nil
    else
        prices[id] = copper
    end
    row.shownText = nil
    Refresh()
end

local function MakeRow(list, i)
    local row = CreateFrame("Button", nil, list)
    row.isSellRow = true
    row:SetSize(WIDTH - 36, ROW_H)
    row:SetPoint("TOPLEFT", 0, -(i - 1) * ROW_H)
    row:SetHighlightTexture("Interface\\QuestFrame\\UI-QuestTitleHighlight", "ADD")
    row:RegisterForClicks("LeftButtonUp")
    row.icon = row:CreateTexture(nil, "ARTWORK")
    row.icon:SetSize(16, 16)
    row.icon:SetPoint("LEFT", 4, 0)
    row.name = MakeText(row, "GameFontHighlightSmall", "LEFT", 140)
    row.name:SetPoint("LEFT", 24, 0)
    row.have = MakeText(row, "GameFontHighlightSmall", "RIGHT", 40)
    row.have:SetPoint("LEFT", 166, 0)
    row.min = MakeText(row, "GameFontHighlightSmall", "RIGHT", 84)
    row.min:SetPoint("LEFT", 212, 0)

    local box = CreateFrame("EditBox", nil, row, "InputBoxTemplate")
    box:SetSize(92, 18)
    box:SetPoint("LEFT", 304, 0)
    box:SetAutoFocus(false)
    box:SetMaxLetters(20)
    box:SetFontObject("GameFontHighlightSmall")
    box:HookScript("OnEnterPressed", function(self) self:ClearFocus() end)
    box:HookScript("OnEscapePressed", function(self) self:SetText(row.shownText or ""); self:ClearFocus() end)
    box:HookScript("OnEditFocusLost", OnPriceCommit)
    row.box = box

    local remove = CreateFrame("Button", nil, row)
    remove:SetSize(14, 14)
    remove:SetPoint("LEFT", 400, 0)
    remove:SetNormalTexture("Interface\\Buttons\\UI-StopButton")
    remove:SetHighlightTexture("Interface\\Buttons\\UI-StopButton", "ADD")
    remove:SetScript("OnClick", function() if row.itemID then Sell.Remove(row.itemID) end end)
    remove:SetScript("OnEnter", function(self)
        GameTooltip:SetOwner(self, "ANCHOR_RIGHT")
        GameTooltip:AddLine("Remove from the sell list")
        GameTooltip:AddLine("Add from bags won't add it again this visit. Alt-click or drag it here to bring it back.", 1, 1, 1, true)
        GameTooltip:Show()
    end)
    remove:SetScript("OnLeave", function() GameTooltip:Hide() end)
    row.remove = remove

    row:SetScript("OnEnter", OnRowEnter)
    row:SetScript("OnLeave", function() GameTooltip:Hide() end)
    row:SetScript("OnClick", OnRowClick)
    row:SetScript("OnReceiveDrag", AddFromCursor)
    row:Hide()
    return row
end

local function Tip(button, title, text)
    button:SetScript("OnEnter", function(self)
        GameTooltip:SetOwner(self, "ANCHOR_TOP")
        GameTooltip:AddLine(title)
        GameTooltip:AddLine(text, 1, 1, 1, true)
        GameTooltip:Show()
    end)
    button:SetScript("OnLeave", function() GameTooltip:Hide() end)
end

local function BuildPanel()
    local ok, f = pcall(CreateFrame, "Frame", "LiveAHPricesSellFrame", AuctionHouseFrame, "BasicFrameTemplateWithInset")
    if not ok or not f then
        f = CreateFrame("Frame", "LiveAHPricesSellFrame", AuctionHouseFrame, "BackdropTemplate")
        if f.SetBackdrop then
            f:SetBackdrop({
                bgFile = "Interface\\DialogFrame\\UI-DialogBox-Background",
                edgeFile = "Interface\\DialogFrame\\UI-DialogBox-Border",
                tile = true, tileSize = 32, edgeSize = 32,
                insets = { left = 8, right = 8, top = 8, bottom = 8 },
            })
        end
    end
    f:SetSize(WIDTH, 150 + ROWS * ROW_H)
    f:SetPoint("TOPLEFT", AuctionHouseFrame, "TOPRIGHT", 4, 0)
    f:EnableMouse(true)
    f:SetScript("OnReceiveDrag", AddFromCursor)
    f:SetScript("OnMouseUp", AddFromCursor)
    f:Hide()
    panel = f
    if f.CloseButton then
        f.CloseButton:SetScript("OnClick", function() SDB().shown = false; f:Hide() end)
    end

    local title = f.TitleText or MakeText(f, "GameFontNormal", "CENTER")
    if not f.TitleText then title:SetPoint("TOP", 0, -14) end
    title:SetText("Live AH Prices - Sell list")

    local list = CreateFrame("Frame", nil, f)
    list:SetPoint("TOPLEFT", 14, -52)
    list:SetSize(WIDTH - 28, ROWS * ROW_H)
    list:EnableMouse(true)
    list:EnableMouseWheel(true)
    list:SetScript("OnMouseWheel", function(_, delta)
        offset = offset - delta * 3
        UpdateRows()
    end)
    list:SetScript("OnReceiveDrag", AddFromCursor)
    list:SetScript("OnMouseUp", AddFromCursor)

    local function Header(text, x, w, justify)
        local h = MakeText(f, "GameFontNormalSmall", justify, w)
        h:SetPoint("BOTTOMLEFT", list, "TOPLEFT", x, 4)
        h:SetText(text)
    end
    Header("Item", 24, 140, "LEFT")
    Header("In bags", 166, 40, "RIGHT")
    Header("AH min", 212, 84, "RIGHT")
    Header("Price each", 304, 92, "LEFT")

    f.rows = {}
    for i = 1, ROWS do f.rows[i] = MakeRow(list, i) end

    f.empty = MakeText(list, "GameFontDisable", "CENTER", WIDTH - 60)
    f.empty:SetWordWrap(true)
    f.empty:SetPoint("CENTER")
    f.empty:SetText("Your sell list is empty.\n\nAlt-click items in your bags, drag them here, or click Add from bags.")

    f.next = MakeText(f, "GameFontHighlightSmall", "LEFT", WIDTH - 32)
    f.next:SetWordWrap(true)
    f.next:SetPoint("TOPLEFT", list, "BOTTOMLEFT", 2, -8)

    local add = CreateFrame("Button", nil, f, "UIPanelButtonTemplate")
    add:SetSize(110, 22)
    add:SetPoint("BOTTOMLEFT", 14, 14)
    add:SetText("Add from bags")
    add:SetScript("OnClick", function() Sell.AddFromBags() end)
    Tip(add, "Add from bags", "Adds every unbound item in your bags that has an AH price, except junk and items you removed from the list.")
    f.add = add

    local duration = CreateFrame("Button", nil, f, "UIPanelButtonTemplate")
    duration:SetSize(100, 22)
    duration:SetPoint("LEFT", add, "RIGHT", 4, 0)
    duration:SetScript("OnClick", function()
        local s = SDB()
        s.duration = s.duration % #DURATIONS + 1
        Refresh()
    end)
    Tip(duration, "Auction duration", "Click to switch between 2, 8 and 24 hours. Longer auctions cost a bigger deposit.")
    f.duration = duration

    -- Named so a key binding can press it: /click LiveAHPricesPostButton
    local post = CreateFrame("Button", "LiveAHPricesPostButton", f, "UIPanelButtonTemplate")
    post:SetSize(130, 22)
    post:SetPoint("BOTTOMRIGHT", -14, 14)
    post:SetScript("OnClick", function() Sell.PostNext() end)
    Tip(post, "Post next", "Posts the next item on the list that's in your bags and has a price: one click per auction, which is all the game allows.\n\nTo post with a key, make a macro with |cffffd100/click LiveAHPricesPostButton|r and put it on your action bar or a key binding.")
    f.post = post

    f:SetScript("OnShow", function()
        ScanBags()
        Rebuild()
        QueueSearches()
        Refresh()
    end)
    f:SetScript("OnHide", function()
        local owner = GameTooltip:GetOwner()
        if type(owner) == "table" and owner.isSellRow then GameTooltip:Hide() end
        Refresh()
    end)
end

function Sell.Toggle()
    if not panel then
        P(ahOpen and "the sell list isn't ready yet. Try again in a moment." or "open the Auction House first.")
        return
    end
    local s = SDB()
    if panel:IsShown() then panel:Hide(); s.shown = false else panel:Show(); s.shown = true end
end

local function MakeToggle()
    toggle = CreateFrame("Button", nil, AuctionHouseFrame, "UIPanelButtonTemplate")
    toggle:SetSize(120, 24)
    -- Left of the Scan AH button, below the window like the Buy/Sell/Auctions tabs
    toggle:SetPoint("TOPRIGHT", AuctionHouseFrame, "BOTTOMRIGHT", -128, -2)
    toggle:SetFrameLevel(AuctionHouseFrame:GetFrameLevel() + 10)
    toggle:SetScript("OnClick", Sell.Toggle)
    Tip(toggle, "Sell list", "Keep a list of items to sell, with prices, and post them one click at a time.")
    Sell.toggle = toggle
end

local function Create()
    if panel or not AuctionHouseFrame then return end
    local ok, err = pcall(function() BuildPanel(); MakeToggle() end)
    if not ok then
        if panel then panel:Hide() end
        panel = nil
        P("couldn't create the sell list: " .. tostring(err))
        return
    end
    Sell.panel = panel
end

local function OnAHShow()
    Create()
    if not panel then return end
    ScanBags()
    Rebuild()
    if SDB().shown then panel:Show(); QueueSearches() end
    Refresh()
end

-------------------------------------------------------------------------------- adding by Alt-click

if hooksecurefunc and HandleModifiedItemClick then
    hooksecurefunc("HandleModifiedItemClick", function(link)
        if not (panel and panel:IsShown() and IsAltKeyDown and IsAltKeyDown()) then return end
        if (IsShiftKeyDown and IsShiftKeyDown()) or (IsControlKeyDown and IsControlKeyDown()) then return end
        local id = IdFromLink(link)
        if id then Sell.Add(id) end
    end)
end

-------------------------------------------------------------------------------- /ahsell

SLASH_LIVEAHPRICESSELL1 = "/ahsell"
SlashCmdList.LIVEAHPRICESSELL = function(msg)
    msg = string.match(msg or "", "^%s*(.-)%s*$")
    local cmd = string.lower(string.match(msg, "^(%S*)") or "")
    if cmd == "" then
        Sell.Toggle()
    else
        if cmd ~= "help" then P("unknown command \"/ahsell " .. msg .. "\".") end
        ns.PrintHelp()
    end
end

-------------------------------------------------------------------------------- events

local events = CreateFrame("Frame")
for _, e in ipairs({
    "ADDON_LOADED", "AUCTION_HOUSE_SHOW", "AUCTION_HOUSE_CLOSED", "BAG_UPDATE_DELAYED",
    "COMMODITY_SEARCH_RESULTS_UPDATED", "ITEM_SEARCH_RESULTS_UPDATED", "AUCTION_HOUSE_THROTTLED_SYSTEM_READY",
    "AUCTION_HOUSE_AUCTION_CREATED", "AUCTION_MULTISELL_UPDATE", "AUCTION_MULTISELL_FAILURE",
    "AUCTION_HOUSE_POST_WARNING", "UI_ERROR_MESSAGE",
}) do
    pcall(events.RegisterEvent, events, e)      -- not every client has every event
end
events:SetScript("OnEvent", function(_, event, arg1, arg2)
    if event == "ADDON_LOADED" then
        if arg1 == "Blizzard_AuctionHouseUI" then Create() end
    elseif event == "AUCTION_HOUSE_SHOW" then
        ahOpen = true
        wipe(items); wipe(prices); wipe(ignore); wipe(display)
        offset, lastError = 0, nil
        -- AuctionHouseFrame is load-on-demand and may not exist yet when this event reaches us.
        if AuctionHouseFrame then OnAHShow() elseif C_Timer then C_Timer.After(0, OnAHShow) end
    elseif event == "AUCTION_HOUSE_CLOSED" then
        ahOpen = false
        searching, selected = nil, nil
        wipe(fresh)
        wipe(searchTries)
        wipe(posted)
        wipe(searchQueue)
        Refresh()
    elseif event == "BAG_UPDATE_DELAYED" then
        if ahOpen then ScanBags(); Rebuild(); Refresh() end
    elseif event == "COMMODITY_SEARCH_RESULTS_UPDATED" then
        OnCommodityResults(arg1)
    elseif event == "ITEM_SEARCH_RESULTS_UPDATED" then
        OnItemResults(arg1)
    elseif event == "AUCTION_HOUSE_THROTTLED_SYSTEM_READY" then
        NextSearch()
    elseif not pending then
        return
    elseif event == "AUCTION_HOUSE_AUCTION_CREATED" then
        -- a multi-post reports through AUCTION_MULTISELL_UPDATE instead
        if pending.commodity or pending.qty <= 1 then Done(true) end
    elseif event == "AUCTION_MULTISELL_UPDATE" then
        local created, total = Num(arg1), Num(arg2)
        if created then pending.created = created end
        if created and total and created >= total then Done(true) else Refresh() end
    elseif event == "AUCTION_MULTISELL_FAILURE" then
        Done(false, pending.created > 0 and string.format("stopped after %d of %d", pending.created, pending.qty) or nil)
    elseif event == "AUCTION_HOUSE_POST_WARNING" then
        pending.warning = true
        P("the server says the price for " .. Name(pending.id) .. " is unusual. Click Confirm post to post it anyway, or remove it from the list.")
        WaitForServer(CONFIRM_TIMEOUT)
        Refresh()
    elseif event == "UI_ERROR_MESSAGE" then
        Done(false, not IsSecret(arg2) and type(arg2) == "string" and arg2 or nil)
    end
end)
