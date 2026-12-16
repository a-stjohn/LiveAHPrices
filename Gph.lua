-- Live AH Prices: gold per hour (/gph)
-- Counted: coin gained away from a vendor/mailbox/AH/trade window, plus looted items at their AH market
-- price (vendor price for grey items or when none are listed). Vendor sales are excluded because the
-- items were already counted when looted; mail/AH/trade money is excluded because moving gold isn't farming it.

local ADDON_NAME, ns = ...
ns = ns or {}

local floor, max, min, format = math.floor, math.max, math.min, string.format
local gsub, match, find = string.gsub, string.match, string.find

local WIDTH       = 360
local ROW_H       = 16
local HEADER_H    = 66      -- height of the always-visible part
local MAX_ITEMS   = 8       -- item rows in the details before "+ N more"
local GRACE       = 2       -- money that lands this soon after a window closes still belongs to it
local TICK        = 1       -- seconds between display refreshes
local COL_W       = 90      -- width of each of the AH / vendor columns
local RIGHT_W     = 2 * COL_W  -- width of the value column on rows without them
local AH_CUT      = 0.05    -- the AH keeps 5% of a sale: vendor is as good when it pays at least 95%

local session                  -- db.gph[character], the running session
local lastMoney                -- GetMoney() at the last PLAYER_MONEY
local ui, Refresh
local resetArmedAt             -- the Reset button needs a second click within 3s
local campedAt                 -- time() the logout/exit countdown started; the clock is stopped meanwhile
local CAMP_MAX    = 30         -- the countdown is 20s: still here after this means it was cancelled

local function IsSecret(v)
    return issecretvalue ~= nil and issecretvalue(v)
end

local function Clock()
    return GetTime and GetTime() or time()
end

local function Money(c) return ns.Money(c) end
local function Count(n) return ns.Count(n) end

-------------------------------------------------------------------------------- session

local function NewSession()
    local now = time()
    return {
        started = now, elapsed = 0, since = now, paused = false,
        coin = 0, spent = 0, vendorIn = 0, vendorOut = 0, transferIn = 0, transferOut = 0,
        items = {},            -- [itemID] = count looted
        links = {},            -- [itemID] = item link from the loot message (for names, colors, chat links)
        excluded = {},         -- [itemID] = true: toggled off, left out of the total (e.g. a rare drop)
    }
end

local function CharKey()
    return (UnitName and UnitName("player") or "?") .. "-" .. (GetRealmName and GetRealmName() or "?")
end

local function UIConfig()
    local db = ns.GetDB and ns.GetDB()
    if not db then return {} end
    db.gphUI = db.gphUI or { shown = false, expanded = false }
    return db.gphUI
end

-- Fold the running time into `elapsed`. Called every tick, so a crash loses at most a second.
local function Checkpoint()
    if session and session.since then
        local now = time()
        session.elapsed = session.elapsed + max(0, now - session.since)
        session.since = now
    end
end

local function Elapsed()
    Checkpoint()
    return session and session.elapsed or 0
end

local function SetPaused(paused)
    if not session then return end
    Checkpoint()
    campedAt = nil
    session.paused = paused
    session.since = (not paused) and time() or nil
end

-- Logging out (or exiting) stops the clock as soon as the countdown starts.
local function StartCamping()
    if not session or session.paused or campedAt then return end
    Checkpoint()
    campedAt = session.since or time()
    session.since = nil
end

-- The countdown was cancelled: the player never left, so that time counts after all.
local function StopCamping()
    if not campedAt then return end
    if session and not session.paused then session.since = campedAt end
    campedAt = nil
end

-- A 0 at login may just be the balance not loaded yet: the first real reading becomes the baseline
-- instead of counting as looted. (A character that truly has 0 loses only its first coin.)
local function Baseline()
    local m = GetMoney and GetMoney()
    if m ~= 0 then return m end
end

local function Reset()
    local db = ns.GetDB and ns.GetDB()
    if not db then return end
    db.gph = db.gph or {}
    session = NewSession()
    db.gph[CharKey()] = session
    lastMoney = Baseline()
end

-------------------------------------------------------------------------------- money

-- Windows whose money isn't farming income, and the bucket it goes in.
local WINDOW_BUCKET = { vendor = "vendor", mail = "transfer", ah = "transfer", trade = "transfer", gbank = "transfer" }
local WINDOW_EVENTS = {
    MERCHANT_SHOW = { "vendor", true },         MERCHANT_CLOSED = { "vendor", false },
    MAIL_SHOW = { "mail", true },               MAIL_CLOSED = { "mail", false },
    AUCTION_HOUSE_SHOW = { "ah", true },        AUCTION_HOUSE_CLOSED = { "ah", false },
    TRADE_SHOW = { "trade", true },             TRADE_CLOSED = { "trade", false },
    GUILDBANKFRAME_OPENED = { "gbank", true },  GUILDBANKFRAME_CLOSED = { "gbank", false },
}
local isOpen, closedAt = {}, {}

local function MoneyBucket()
    local now = Clock()
    if isOpen.vendor or (closedAt.vendor and now - closedAt.vendor <= GRACE) then return "vendor" end
    for w, bucket in pairs(WINDOW_BUCKET) do
        if isOpen[w] or (closedAt[w] and now - closedAt[w] <= GRACE) then return bucket end
    end
end

-- While zoning (e.g. into an instance) GetMoney() can read 0 until the server resends the balance.
-- Taken at face value, the whole balance is booked as spent, then as looted when it comes back.
-- A real drop to 0 comes with PLAYER_MONEY, so only that event is trusted with a 0.
local function OnMoney(fromMoneyEvent)
    local m = GetMoney and GetMoney()
    if type(m) ~= "number" or IsSecret(m) then return end
    if not lastMoney then
        if m ~= 0 then lastMoney = m end
        return
    end
    if m == 0 and not fromMoneyEvent then return end
    local d = m - lastMoney
    lastMoney = m
    if d == 0 or not session or not session.since then return end
    local bucket = MoneyBucket()
    if bucket == "vendor" then
        if d > 0 then session.vendorIn = session.vendorIn + d else session.vendorOut = session.vendorOut - d end
    elseif bucket == "transfer" then
        if d > 0 then session.transferIn = session.transferIn + d else session.transferOut = session.transferOut - d end
    elseif d > 0 then
        session.coin = session.coin + d
    else
        session.spent = session.spent - d
    end
end

-------------------------------------------------------------------------------- loot

-- "You receive loot: %sx%d." -> "^You receive loot: (.+)x(%d+)%.$", from the client's own (localized)
-- strings. Returns the pattern and whether the count comes before the item in this locale.
local function ToPattern(fmt)
    fmt = gsub(fmt, "%%%d+%$", "%%")                      -- "%1$s" -> "%s" (numbered args in some locales)
    local s, d = find(fmt, "%%s"), find(fmt, "%%d")
    local countFirst = d ~= nil and s ~= nil and d < s
    fmt = gsub(fmt, "[%^%$%(%)%.%[%]%*%+%-%?%%]", "%%%0")
    fmt = gsub(fmt, "%%%%s", "(.+)")
    fmt = gsub(fmt, "%%%%d", "(%%d+)")
    return "^" .. fmt .. "$", countFirst
end

local lootPatterns
local function ParseLoot(msg)
    if not lootPatterns then
        lootPatterns = {}
        -- "x5" first: the single-item pattern would also match it, with "x5" stuck to the link
        for _, f in ipairs({
            { LOOT_ITEM_SELF_MULTIPLE, "You receive loot: %sx%d." },
            { LOOT_ITEM_SELF, "You receive loot: %s." },
        }) do
            local fmt = type(f[1]) == "string" and f[1] or f[2]
            local p, countFirst = ToPattern(fmt)
            lootPatterns[#lootPatterns + 1] = { p, countFirst }
        end
    end
    for _, p in ipairs(lootPatterns) do
        local a, b = match(msg, p[1])
        if a then
            if p[2] then a, b = b, a end
            return a, tonumber(b) or 1
        end
    end
end

local function OnLoot(msg)
    if not session or not session.since or type(msg) ~= "string" or IsSecret(msg) then return end
    local link, n = ParseLoot(msg)
    local id = link and tonumber(match(link, "|Hitem:(%d+)"))
    if not id or n < 1 then return end
    session.items[id] = (session.items[id] or 0) + n
    session.links[id] = session.links[id] or link
    if Refresh then Refresh() end
end

-------------------------------------------------------------------------------- deleting

-- The item on the cursor. DeleteCursorItem can only be post-hooked, when the cursor is already
-- empty, so this is remembered on pickup. n = nil: count unknown, deleting drops the whole item.
local held
-- The cursor may already read empty while the "Delete this item?" box is up, so the last item held
-- is kept and pinned when the box opens.
local lastHeld, confirming
local debugDelete               -- /gph debug: trace cursor and delete events in chat

local function Trace(...)
    if debugDelete then print("|cff33ff99gph debug|r:", ...) end
end

local function CursorItemID()
    local kind, id = GetCursorInfo()
    if kind == "item" and type(id) == "number" and not IsSecret(id) then return id end
end

local function ItemName(id)
    local getInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
    local ok, name = pcall(getInfo, id)
    if ok and type(name) == "string" and not IsSecret(name) then return name end
end

local function OnCursorChanged()
    local id = CursorItemID()
    Trace("CURSOR_CHANGED", GetCursorInfo())
    if not id then
        if held then lastHeld = held end
        held = nil
        return
    end
    confirming = nil
    if held and held.id == id and held.split then return end   -- the split hook already knows the count
    local n
    local loc = C_Cursor and C_Cursor.GetCursorItem and C_Cursor.GetCursorItem()
    if loc and C_Item and C_Item.GetStackCount then
        local ok, c = pcall(C_Item.GetStackCount, loc)
        if ok and type(c) == "number" and not IsSecret(c) and c > 0 then n = c end
    end
    held = { id = id, n = n }
end

-- Addons like DeleteCheapestItem pick up and delete in one go, before CURSOR_CHANGED is delivered.
local function OnPickup(bag, slot)
    local id = CursorItemID()
    if not id then return end
    local info = C_Container.GetContainerItemInfo and C_Container.GetContainerItemInfo(bag, slot)
    local n = info and info.itemID == id and info.stackCount or nil   -- a swap leaves another item in the slot
    if type(n) ~= "number" or IsSecret(n) or n < 1 then n = nil end
    held, confirming = { id = id, n = n }, nil
    Trace("pickup", bag, slot, id, n)
end

local function OnDeleteConfirm(name)
    local h = held or lastHeld
    Trace("DELETE_ITEM_CONFIRM", name, h and h.id, h and h.n)
    if not h then return end
    local hn = ItemName(h.id)
    if type(name) == "string" and not IsSecret(name) and hn and hn ~= name then return end   -- stale pickup
    confirming = h
end

-- The cursor item still points at the whole stack after a split, so the split amount comes from here.
local function OnSplit(_, _, count)
    local id = CursorItemID()
    if id and type(count) == "number" and count > 0 then held, confirming = { id = id, n = count, split = true }, nil end
end

local function OnDelete()
    local h = held or confirming
    held, lastHeld, confirming = nil, nil, nil
    local have = h and session and session.items[h.id]
    Trace("DeleteCursorItem", h and h.id, h and h.n, "looted:", have)
    if not have then return end
    local left = have - min(have, h.n or have)       -- only loot from this session can be taken off
    if left > 0 then
        session.items[h.id] = left
    else
        session.items[h.id], session.links[h.id] = nil, nil
        if session.excluded then session.excluded[h.id] = nil end
    end
    if Refresh then Refresh() end
end

if hooksecurefunc then
    hooksecurefunc("DeleteCursorItem", OnDelete)
    if C_Container and C_Container.PickupContainerItem then hooksecurefunc(C_Container, "PickupContainerItem", OnPickup) end
    if C_Container and C_Container.SplitContainerItem then hooksecurefunc(C_Container, "SplitContainerItem", OnSplit) end
    if SplitContainerItem then hooksecurefunc("SplitContainerItem", OnSplit) end
end

-------------------------------------------------------------------------------- valuation

-- Vendor sell price and quality (0 = poor/grey) of one item.
local function SellInfo(id)
    local getInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
    if not getInfo then return nil end
    local ok, quality, sell = pcall(function()
        local r = { getInfo(id) }
        return r[3], r[11]
    end)
    if not ok then return nil end
    if type(sell) ~= "number" or IsSecret(sell) then sell = nil end
    if type(quality) ~= "number" or IsSecret(quality) then quality = nil end
    return sell, quality
end

-- AH market price and vendor price of one item (nil when there is none).
local function ItemPrices(id)
    local sell, quality = SellInfo(id)
    sell = sell and sell > 0 and sell or nil
    -- Grey listings sit unsold at inflated prices; the vendor is the only real buyer.
    if quality == 0 then return nil, sell end
    local p = LiveAHPrices_GetPrice and LiveAHPrices_GetPrice(id)
    local ah = p and p.qty > 0 and p.market > 0 and p.market or nil
    return ah, sell
end

local function IsExcluded(id)
    return session.excluded ~= nil and session.excluded[id] == true
end

local function ToggleExcluded(id)
    session.excluded = session.excluded or {}     -- sessions saved before this existed
    session.excluded[id] = (not session.excluded[id]) or nil
end

local function Totals()
    local list, itemValue, itemCount, excludedCount = {}, 0, 0, 0
    for id, n in pairs(session.items) do
        local ah, vendor = ItemPrices(id)
        local each = ah or vendor or 0
        local off = IsExcluded(id)
        list[#list + 1] = { id = id, n = n, ah = ah, vendor = vendor, each = each, total = each * n,
                            src = ah and "AH" or vendor and "vendor" or nil, excluded = off }
        if off then
            excludedCount = excludedCount + 1
        else
            itemValue, itemCount = itemValue + each * n, itemCount + n
        end
    end
    table.sort(list, function(a, b)
        if a.total ~= b.total then return a.total > b.total end
        return a.id < b.id
    end)
    local elapsed = Elapsed()
    local total = session.coin + itemValue
    return {
        elapsed = elapsed, coin = session.coin, itemValue = itemValue, itemCount = itemCount,
        items = list, total = total, rate = elapsed > 0 and total * 3600 / elapsed or 0,
        excludedCount = excludedCount,
    }
end

-- Public: LiveAHPrices_GetGoldPerHour() -> copper per hour, copper total, seconds counted (nil before login)
function LiveAHPrices_GetGoldPerHour()
    if not session then return nil end
    local t = Totals()
    return t.rate, t.total, t.elapsed
end

-------------------------------------------------------------------------------- formatting

local function Duration(s)
    s = floor(s)
    if s < 3600 then return format("%dm %02ds", floor(s / 60), s % 60) end
    return format("%dh %02dm", floor(s / 3600), floor(s % 3600 / 60))
end

-- Large amounts read better without copper.
local function Round(c)
    c = floor(c + 0.5)
    if c >= 10000 then c = floor(c / 100 + 0.5) * 100 end
    return c
end

local DIM, DASH = "|cff999999", "|cff999999-|r"

local function InOut(gain, loss)
    local parts = {}
    if gain > 0 then parts[#parts + 1] = "+" .. Money(gain) end
    if loss > 0 then parts[#parts + 1] = "|cffff7070-|r" .. Money(loss) end
    return table.concat(parts, "  ")
end

local function Icon(id)
    if C_Item and C_Item.GetItemIconByID then return C_Item.GetItemIconByID(id) end
    if GetItemIcon then return GetItemIcon(id) end
end

-------------------------------------------------------------------------------- window

local function MakeText(parent, font, justify)
    local fs = parent:CreateFontString(nil, "OVERLAY", font)
    fs:SetJustifyH(justify)
    fs:SetWordWrap(false)
    return fs
end

local function MakeButton(parent, text, w, h)
    local ok, b = pcall(CreateFrame, "Button", nil, parent, "UIPanelButtonTemplate")
    if not ok or not b then
        b = CreateFrame("Button", nil, parent)
        b:SetNormalFontObject("GameFontNormalSmall")
        b:SetHighlightFontObject("GameFontHighlightSmall")
    end
    b:SetSize(w, h or 20)
    b:SetText(text)
    return b
end

local function OnRowEnter(row)
    if not row.itemID and not row.tip then return end
    GameTooltip:SetOwner(row, "ANCHOR_LEFT")
    if row.itemID then
        GameTooltip:SetItemByID(row.itemID)   -- our tooltip hook adds the price lines
    else
        GameTooltip:SetText(row.tip, 1, 1, 1, 1, true)
    end
    GameTooltip:Show()
end

local function IsModified()
    if IsModifiedClick then return IsModifiedClick() end
    return IsShiftKeyDown ~= nil and IsShiftKeyDown()
end

local function OnRowClick(row)
    if not row.itemID then return end
    if IsModified() then
        if row.link and HandleModifiedItemClick then HandleModifiedItemClick(row.link) end  -- shift: link in chat
    else
        ToggleExcluded(row.itemID)
        Refresh()
    end
end

local function Row(i)
    local row = ui.rows[i]
    if row then return row end
    row = CreateFrame("Button", nil, ui)
    row.isGphRow = true
    row:SetSize(WIDTH - 20, ROW_H)
    row:RegisterForClicks("LeftButtonUp")
    row.icon = row:CreateTexture(nil, "ARTWORK")
    row.icon:SetSize(14, 14)
    row.icon:SetPoint("LEFT", 8, 0)
    row.left = MakeText(row, "GameFontHighlightSmall", "LEFT")
    row.right = MakeText(row, "GameFontHighlightSmall", "RIGHT")
    row.right:SetPoint("RIGHT", 0, 0)
    row.mid = MakeText(row, "GameFontHighlightSmall", "RIGHT")
    row.mid:SetWidth(COL_W)
    row.mid:SetPoint("RIGHT", -COL_W, 0)
    row:SetScript("OnEnter", OnRowEnter)
    row:SetScript("OnLeave", function() GameTooltip:Hide() end)
    row:SetScript("OnClick", OnRowClick)
    ui.rows[i] = row
    return row
end

local function SetShown(show)
    UIConfig().shown = show
    if show then
        ui:Show()
    elseif ui then
        ui:Hide()
    end
end

local function BuildUI()
    local f = CreateFrame("Frame", "LiveAHPricesGphFrame", UIParent, BackdropTemplateMixin and "BackdropTemplate" or nil)
    if f.SetBackdrop then
        f:SetBackdrop({
            bgFile = "Interface\\Tooltips\\UI-Tooltip-Background",
            edgeFile = "Interface\\Tooltips\\UI-Tooltip-Border",
            tile = true, tileSize = 16, edgeSize = 16,
            insets = { left = 4, right = 4, top = 4, bottom = 4 },
        })
        f:SetBackdropColor(0, 0, 0, 0.8)
        f:SetBackdropBorderColor(0.6, 0.6, 0.6, 1)
    else
        local bg = f:CreateTexture(nil, "BACKGROUND")
        bg:SetAllPoints()
        bg:SetColorTexture(0, 0, 0, 0.75)
    end
    f:SetSize(WIDTH, HEADER_H)
    f:SetFrameStrata("MEDIUM")
    f:SetClampedToScreen(true)
    f:SetMovable(true)
    f:EnableMouse(true)
    f:RegisterForDrag("LeftButton")
    local cfg = UIConfig()
    if cfg.point then
        f:SetPoint(cfg.point, UIParent, cfg.point, cfg.x or 0, cfg.y or 0)
    else
        f:SetPoint("TOP", UIParent, "TOP", 0, -140)
    end
    f:SetScript("OnDragStart", f.StartMoving)
    f:SetScript("OnDragStop", function(self)
        self:StopMovingOrSizing()
        local point, _, _, x, y = self:GetPoint()
        if point then cfg.point, cfg.x, cfg.y = point, x, y end
    end)
    f:Hide()

    f.title = MakeText(f, "GameFontNormal", "LEFT")
    f.title:SetPoint("TOPLEFT", 10, -9)
    f.title:SetText("Gold / hour")

    local okClose, close = pcall(CreateFrame, "Button", nil, f, "UIPanelCloseButton")
    if not okClose or not close then close = MakeButton(f, "x", 20, 18) end
    close:SetSize(24, 24)
    close:SetPoint("TOPRIGHT", 0, 0)
    close:SetScript("OnClick", function() SetShown(false) end)
    f.close = close

    local toggle = MakeButton(f, "+", 22, 18)
    toggle:SetPoint("RIGHT", close, "LEFT", -2, 0)
    toggle:SetScript("OnClick", function()
        cfg.expanded = not cfg.expanded
        Refresh()
    end)
    f.toggle = toggle

    f.rate = MakeText(f, "GameFontHighlightLarge", "LEFT")
    f.rate:SetPoint("TOPLEFT", 10, -26)
    f.rate:SetWidth(WIDTH - 20)
    f.sub = MakeText(f, "GameFontDisableSmall", "LEFT")
    f.sub:SetPoint("TOPLEFT", 10, -48)
    f.sub:SetWidth(WIDTH - 20)

    f.rows = {}
    f.note = f:CreateFontString(nil, "OVERLAY", "GameFontDisableSmall")
    f.note:SetJustifyH("LEFT")
    f.note:SetWordWrap(true)
    f.note:SetWidth(WIDTH - 20)
    f.note:SetText("Click an item to leave it out of the total (e.g. a rare drop); shift-click to link it.")

    f.pause = MakeButton(f, "Pause", 80)
    f.pause:SetScript("OnClick", function()
        SetPaused(not session.paused)
        Refresh()
    end)
    f.reset = MakeButton(f, "Reset", 80)
    f.reset:SetScript("OnClick", function()
        if resetArmedAt and Clock() - resetArmedAt <= 3 then
            resetArmedAt = nil
            Reset()
        else
            resetArmedAt = Clock()
        end
        Refresh()
    end)

    f:SetScript("OnShow", function() Refresh() end)
    f:SetScript("OnHide", function()
        local owner = GameTooltip:GetOwner()
        if owner and owner.isGphRow then GameTooltip:Hide() end
    end)
    return f
end

Refresh = function()
    if not ui or not ui:IsShown() or not session then return end
    local t = Totals()
    local cfg = UIConfig()

    ui.rate:SetText(Money(Round(t.rate)) .. " |cffbbbbbbper hour|r")
    ui.sub:SetText(format("%s%s played · %s total%s",
        session.paused and "|cffff8040Paused|r · " or "", Duration(t.elapsed), Money(Round(t.total)),
        t.excludedCount > 0 and format(" · |cffff8040%d item%s excluded|r", t.excludedCount, t.excludedCount > 1 and "s" or "") or ""))
    ui.toggle:SetText(cfg.expanded and "-" or "+")

    local specs = {}
    if cfg.expanded then
        specs[#specs + 1] = { left = "Coin looted", right = Money(t.coin), tip = "Money gained away from a vendor, mailbox, AH or trade: looted coin, quest rewards..." }
        specs[#specs + 1] = { left = format("Items looted (%s)", Count(t.itemCount)), right = Money(Round(t.itemValue)) }
        if #t.items > 0 then
            specs[#specs + 1] = { indent = true, left = "", mid = "|cffffd100AH|r", right = "|cffffd100Vendor|r",
                tip = "Totals for each item at the AH market price and at the vendor price. White is what's counted; "
                    .. "a green vendor price pays at least as much as the AH would after its 5% cut." }
        end
        -- Excluded items always get a row, even past MAX_ITEMS, so they can be toggled back on.
        local more = { ah = 0, vendor = 0, n = 0 }
        for i, it in ipairs(t.items) do
            if i > MAX_ITEMS and not it.excluded then
                more.ah, more.vendor, more.n = more.ah + (it.ah or 0) * it.n, more.vendor + (it.vendor or 0) * it.n, more.n + 1
            else
                local link = session.links[it.id] or ("item " .. it.id)
                local count = it.n > 1 and (" x" .. Count(it.n)) or ""
                local spec = { indent = true, icon = Icon(it.id), itemID = it.id, link = session.links[it.id],
                               dim = it.excluded }
                if it.excluded then
                    local name = match(link, "%[(.-)%]") or link
                    spec.left = DIM .. "[" .. name .. "]" .. count .. " (off)|r"
                    spec.mid = it.ah and (DIM .. Money(it.ah * it.n) .. "|r") or DASH
                    spec.right = it.vendor and (DIM .. Money(it.vendor * it.n) .. "|r") or DASH
                else
                    local vendorWins = it.ah and it.vendor and it.vendor >= it.ah * (1 - AH_CUT)
                    spec.left = link .. count
                    spec.mid = it.ah and Money(it.ah * it.n) or DASH
                    spec.right = not it.vendor and DASH
                        or vendorWins and ("|cff40ff40" .. Money(it.vendor * it.n) .. "|r")
                        or it.ah and (DIM .. Money(it.vendor * it.n) .. "|r")
                        or Money(it.vendor * it.n)
                end
                specs[#specs + 1] = spec
            end
        end
        if more.n > 0 then
            specs[#specs + 1] = { indent = true, left = format("|cff999999+ %d more|r", more.n),
                mid = Money(Round(more.ah)), right = Money(Round(more.vendor)) }
        end
        local vendor = InOut(session.vendorIn, session.vendorOut)
        local transfer = InOut(session.transferIn, session.transferOut)
        local spent = InOut(0, session.spent)
        if vendor ~= "" or transfer ~= "" or spent ~= "" then
            specs[#specs + 1] = { gap = true, left = "|cffffd100Not counted|r" }
            if vendor ~= "" then
                specs[#specs + 1] = { indent = true, left = "Vendor sales, repairs", right = vendor,
                    tip = "Selling loot to a vendor isn't extra income: the items were counted when you looted them." }
            end
            if transfer ~= "" then
                specs[#specs + 1] = { indent = true, left = "Mail, AH, trade", right = transfer,
                    tip = "Gold moved between characters or players isn't farmed gold." }
            end
            if spent ~= "" then
                specs[#specs + 1] = { indent = true, left = "Other spending", right = spent,
                    tip = "Flights, training and other costs away from a vendor." }
            end
        end
    end

    local y = HEADER_H
    for i, s in ipairs(specs) do
        local row = Row(i)
        if s.gap then y = y + 6 end
        row:ClearAllPoints()
        row:SetPoint("TOPLEFT", 10, -y)
        local x = s.icon and 26 or (s.indent and 8 or 0)
        row.icon:SetTexture(s.icon)
        row.icon:SetDesaturated(s.dim == true)
        if s.icon then row.icon:Show() else row.icon:Hide() end
        row.left:ClearAllPoints()
        row.left:SetPoint("LEFT", x, 0)
        row.left:SetWidth(WIDTH - 24 - (s.mid and 2 * COL_W or RIGHT_W) - x)
        row.left:SetText(s.left)
        row.right:SetWidth(s.mid and COL_W or RIGHT_W)
        row.right:SetText(s.right or "")
        row.mid:SetText(s.mid or "")
        if s.mid then row.mid:Show() else row.mid:Hide() end
        row.itemID, row.link, row.tip = s.itemID, s.link, s.tip
        row:Show()
        y = y + ROW_H
    end
    for i = #specs + 1, #ui.rows do ui.rows[i]:Hide() end

    if cfg.expanded then
        y = y + 4
        ui.note:ClearAllPoints()
        ui.note:SetPoint("TOPLEFT", 10, -y)
        ui.note:Show()
        local h = ui.note:GetStringHeight()
        y = y + ((type(h) == "number" and h > 0) and floor(h + 0.5) + 4 or 40)
        local armed = resetArmedAt ~= nil and Clock() - resetArmedAt <= 3
        if not armed then resetArmedAt = nil end
        ui.pause:SetText(session.paused and "Resume" or "Pause")
        ui.reset:SetText(armed and "Sure?" or "Reset")
        ui.pause:ClearAllPoints()
        ui.pause:SetPoint("TOPLEFT", 10, -y)
        ui.reset:ClearAllPoints()
        ui.reset:SetPoint("LEFT", ui.pause, "RIGHT", 6, 0)
        ui.pause:Show()
        ui.reset:Show()
        y = y + 28
    else
        ui.note:Hide()
        ui.pause:Hide()
        ui.reset:Hide()
    end
    ui:SetHeight(y)
end

-------------------------------------------------------------------------------- /gph

local function Say(msg) print("|cff33ff99Live AH Prices|r: " .. msg) end

SLASH_LIVEAHPRICESGPH1 = "/gph"
SLASH_LIVEAHPRICESGPH2 = "/goldperhour"
SlashCmdList.LIVEAHPRICESGPH = function(msg)
    msg = string.lower(gsub(msg or "", "^%s*(.-)%s*$", "%1"))
    if msg == "help" then ns.PrintHelp() return end
    if not session then Say("gold per hour starts once you're logged in.") return end
    ui = ui or BuildUI()
    if msg == "" then
        SetShown(not ui:IsShown())
    elseif msg == "show" or msg == "hide" then
        SetShown(msg == "show")
    elseif msg == "reset" then
        Reset()
        Say("gold per hour reset.")
    elseif msg == "pause" or msg == "resume" then
        SetPaused(msg == "pause" or not session.paused)
        Say(session.paused and "gold per hour paused." or "gold per hour running.")
    elseif msg == "details" then
        local cfg = UIConfig()
        cfg.expanded = not cfg.expanded
        SetShown(true)
    elseif msg == "debug" then
        debugDelete = not debugDelete
        Say(debugDelete and "delete tracing on." or "delete tracing off.")
        return
    else
        Say("unknown command \"/gph " .. msg .. "\".")
        ns.PrintHelp()
        return
    end
    Refresh()
end

-- Internals for tests/debugging.
ns.Gph = {
    Totals = function() return Totals() end,
    Session = function() return session end,
    Refresh = function() Refresh() end,
    ParseLoot = ParseLoot,
    ToPattern = ToPattern,
}

-------------------------------------------------------------------------------- events

local ev = CreateFrame("Frame")
ev:RegisterEvent("PLAYER_LOGIN")
ev:RegisterEvent("PLAYER_LOGOUT")
for _, event in ipairs({ "PLAYER_CAMPING", "PLAYER_QUITING", "LOGOUT_CANCEL" }) do
    pcall(ev.RegisterEvent, ev, event)
end
ev:RegisterEvent("PLAYER_MONEY")
-- A party's split coin ("Your share of the loot is...") can arrive without a PLAYER_MONEY.
pcall(ev.RegisterEvent, ev, "CHAT_MSG_MONEY")
ev:RegisterEvent("CHAT_MSG_LOOT")
ev:RegisterEvent("CURSOR_CHANGED")
pcall(ev.RegisterEvent, ev, "DELETE_ITEM_CONFIRM")
for event in pairs(WINDOW_EVENTS) do
    pcall(ev.RegisterEvent, ev, event)       -- not every client has every window (e.g. guild bank)
end
ev:SetScript("OnEvent", function(_, event, arg1)
    if event == "CHAT_MSG_LOOT" then
        OnLoot(arg1)
    elseif event == "CURSOR_CHANGED" then
        OnCursorChanged()
    elseif event == "DELETE_ITEM_CONFIRM" then
        OnDeleteConfirm(arg1)
    elseif event == "PLAYER_MONEY" or event == "CHAT_MSG_MONEY" then
        OnMoney(event == "PLAYER_MONEY")
    elseif WINDOW_EVENTS[event] then
        local w, open = WINDOW_EVENTS[event][1], WINDOW_EVENTS[event][2]
        isOpen[w] = open
        if not open then closedAt[w] = Clock() end
    elseif event == "PLAYER_LOGIN" then
        local db = ns.GetDB and ns.GetDB()
        if not db then return end
        db.gph = db.gph or {}
        session = db.gph[CharKey()]
        if not session then Reset() end
        session.since = (not session.paused) and time() or nil   -- time spent logged out never counts
        lastMoney = Baseline()
        if UIConfig().shown then
            ui = ui or BuildUI()
            ui:Show()
        end
    elseif event == "PLAYER_CAMPING" or event == "PLAYER_QUITING" then
        StartCamping()
    elseif event == "LOGOUT_CANCEL" then
        StopCamping()
    elseif event == "PLAYER_LOGOUT" then
        Checkpoint()
        campedAt = nil
        if session then session.since = nil end
    end
end)

local acc = 0
ev:SetScript("OnUpdate", function(_, dt)
    acc = acc + (dt or 0)
    if acc < TICK then return end
    acc = 0
    if campedAt and time() - campedAt > CAMP_MAX then StopCamping() end   -- cancel we didn't hear about
    OnMoney()   -- catches money that changed with no event, or before GetMoney() caught up
    Checkpoint()
    Refresh()
end)
