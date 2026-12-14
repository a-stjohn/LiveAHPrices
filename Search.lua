-- Live AH Prices: item search (/ahs)
-- Look up any item in the current price data by name (or item id) from anywhere in the world.
--
-- How it stays fast:
--   * The price data only has item ids, so names come from the game client. They are resolved once per
--     session in the background, a few milliseconds per frame, and kept in a name index sorted A-Z.
--   * A search is one linear pass with plain (non-pattern) string.find over ~7k short strings, and needs
--     no sorting: matches are dropped into rank buckets while scanning in A-Z order, so every bucket
--     comes out already alphabetical.
--   * Typing more letters only rescans the previous query's matches, not the whole index.
--   * The results list is virtual: a fixed set of row buttons is re-pointed as you scroll, so 3 or
--     3,000 results cost the same to draw.

local ADDON_NAME, ns = ...
ns = ns or {}

local find, sub, lower, gsub, gmatch = string.find, string.sub, string.lower, string.gsub, string.gmatch
local floor, max, min = math.floor, math.max, math.min

local FRAME_BUDGET_MS = 3      -- time per frame spent looking up item names
local MERGE_CHUNK     = 1000   -- newly named items merged into the sorted index per frame (~1-2 ms)
local REFRESH_INTERVAL = 0.25  -- an open search refreshes at most this often while names stream in
local RETRY_AFTER     = 15     -- seconds before re-requesting names the server hasn't answered
local LOGIN_DELAY     = 5      -- start indexing this long after login so it never competes with loading
local ROWS, ROW_H     = 14, 20

-------------------------------------------------------------------------------- name index

-- Sorted part of the index: parallel arrays, A-Z by normalized name.
local names, ids = {}, {}
-- Newly named items wait here until the next merge, so the sorted arrays aren't re-sorted per item.
local tailNames, tailIds = {}, {}
local display = {}             -- [itemID] = name as the game shows it
local queued = {}              -- [itemID] = true once the item has been queued (never queue twice)
local queue, qHead, qN = {}, 1, 0  -- item ids still to name (FIFO; entries before qHead are done)
local pending, nPending = {}, 0  -- [itemID] = time requested, for names the client had to fetch
local retried = {}             -- [itemID] = true after one re-request
local generation = 0           -- bumps whenever the sorted arrays change
local started = false
local lastRefresh, lastRetryScan = 0, 0
local driver                   -- hidden frame whose OnUpdate does the background work

local function Normalize(s)
    return (gsub(lower(s), "'", ""))
end

local function ItemName(id)
    if C_Item and C_Item.GetItemNameByID then return C_Item.GetItemNameByID(id) end
    if GetItemInfo then return (GetItemInfo(id)) end
end

local function RequestName(id)
    if C_Item and C_Item.RequestLoadItemDataByID then
        pcall(C_Item.RequestLoadItemDataByID, id)
    elseif GetItemInfo then
        GetItemInfo(id)        -- an uncached lookup also asks the server
    end
end

local function Now()
    return GetTime and GetTime() or time()
end

local function AddName(id, name)
    if display[id] or type(name) ~= "string" or name == "" then return end
    display[id] = name
    tailNames[#tailNames + 1] = Normalize(name)
    tailIds[#tailIds + 1] = id
end

local function Enqueue(id)
    if queued[id] then return end
    queued[id] = true
    qN = qN + 1
    queue[qN] = id
    if driver then driver:Show() end
end

-- Merge up to `limit` tail items into the sorted arrays: sort that slice of the tail, then one linear
-- merge pass. Chunking keeps the first big index build from costing one long frame.
local function Merge(limit)
    local nt = #tailIds
    if nt == 0 then return false end
    local first = max(1, nt - limit + 1)          -- take from the end: removing those is free
    local order = {}
    for i = first, nt do order[#order + 1] = i end
    table.sort(order, function(a, b)
        local na, nb = tailNames[a], tailNames[b]
        if na ~= nb then return na < nb end
        return tailIds[a] < tailIds[b]
    end)
    local outN, outI = {}, {}
    local i, j, k, nm, no = 1, 1, 0, #names, #order
    while i <= nm or j <= no do
        local takeOld
        if j > no then
            takeOld = true
        elseif i > nm then
            takeOld = false
        else
            local o = order[j]
            local a, b = names[i], tailNames[o]
            takeOld = a < b or (a == b and ids[i] < tailIds[o])
        end
        k = k + 1
        if takeOld then
            outN[k], outI[k] = names[i], ids[i]
            i = i + 1
        else
            local o = order[j]
            outN[k], outI[k] = tailNames[o], tailIds[o]
            j = j + 1
        end
    end
    names, ids = outN, outI
    for t = nt, first, -1 do
        tailNames[t], tailIds[t] = nil, nil
    end
    generation = generation + 1
    return true
end

local function IndexStatus()
    return #ids + #tailIds, qN - qHead + 1 + nPending
end

local OnIndexChanged         -- set by the UI: re-runs the open search when new names arrive

-- One slice of background work. budgetMs = nil means "do everything that's possible right now".
local function Work(budgetMs)
    local clock = debugprofilestop
    local t0 = clock and clock()
    local steps = 0
    while qHead <= qN do
        local id = queue[qHead]
        qHead = qHead + 1
        local name = ItemName(id)
        if name then
            AddName(id, name)
        else
            pending[id] = Now()
            nPending = nPending + 1
            RequestName(id)
        end
        steps = steps + 1
        if budgetMs and steps % 32 == 0 then
            if clock then
                if clock() - t0 >= budgetMs then break end
            elseif steps >= 256 then
                break
            end
        end
    end
    if qHead > qN then queue, qHead, qN = {}, 1, 0 end

    -- Names the server never answered: ask once more, then give up (removed/unknown items).
    local now = Now()
    if nPending > 0 and now - lastRetryScan >= 1 then
        lastRetryScan = now
        for id, at in pairs(pending) do
            if now - at >= RETRY_AFTER then
                local name = ItemName(id)
                if name then
                    pending[id] = nil
                    nPending = nPending - 1
                    AddName(id, name)
                elseif retried[id] then
                    pending[id] = nil
                    nPending = nPending - 1
                else
                    retried[id] = true
                    pending[id] = now
                    RequestName(id)
                end
            end
        end
    end

    if #tailIds > 0 then
        Merge(budgetMs and MERGE_CHUNK or #tailIds)
        if OnIndexChanged and (#tailIds == 0 or now - lastRefresh >= REFRESH_INTERVAL) then
            lastRefresh = now
            OnIndexChanged()
        end
    end

    return qHead <= qN or nPending > 0 or #tailIds > 0
end

local function OnNameLoaded(id, success)
    if not pending[id] then return end
    pending[id] = nil
    nPending = nPending - 1
    if success ~= false then AddName(id, ItemName(id)) end
    if driver then driver:Show() end
end

-- Queue every item that has a price: the API snapshot plus anything saved from live AH searches.
local function Start()
    if not started then
        started = true
        for id in pairs(ns.apiItems or {}) do Enqueue(id) end
        local db = ns.GetDB and ns.GetDB()
        for id in pairs(db and db.live or {}) do Enqueue(id) end
    end
    if driver then driver:Show() end
end

ns.OnLiveSaved = function(id)
    if started then Enqueue(id) end
end

-------------------------------------------------------------------------------- search

local hasPrice   -- [itemID] -> bool, set below

local tokens = {}
local b1, b2, b3, b4 = {}, {}, {}, {}  -- exact, prefix, word-start, anywhere
local lastQ, lastGen, lastCand = nil, -1, nil

local function Append(dst, src, skip)
    local n = #dst
    for i = 1, #src do
        local id = src[i]
        if id ~= skip then n = n + 1; dst[n] = id end
    end
end

-- Returns an array of item ids, best match first. q must already be normalized.
local function Query(q)
    local nt = 0
    for w in gmatch(q, "%S+") do nt = nt + 1; tokens[nt] = w end
    for i = #tokens, nt + 1, -1 do tokens[i] = nil end
    if nt == 0 then lastQ = nil return {} end

    -- Narrowing: if this query extends the last one, only its matches can still match.
    local cand
    if lastQ and lastGen == generation and #q >= #lastQ and sub(q, 1, #lastQ) == lastQ then
        cand = lastCand
    end

    local spaced = " " .. q
    local qlen = #q
    local t1 = tokens[1]
    local newCand, nc = {}, 0
    local n1, n2, n3, n4 = 0, 0, 0, 0

    local function Test(name, id, pos)
        local s = find(name, t1, 1, true)
        if not s then return end
        for t = 2, nt do
            if not find(name, tokens[t], 1, true) then return end
        end
        if pos then nc = nc + 1; newCand[nc] = pos end
        -- rank against the whole query string
        if nt > 1 then s = find(name, q, 1, true) end
        if s == 1 then
            if #name == qlen then n1 = n1 + 1; b1[n1] = id else n2 = n2 + 1; b2[n2] = id end
        elseif find(name, spaced, 1, true) then
            n3 = n3 + 1; b3[n3] = id
        else
            n4 = n4 + 1; b4[n4] = id
        end
    end

    if cand then
        for k = 1, #cand do
            local i = cand[k]
            Test(names[i], ids[i], i)
        end
    else
        for i = 1, #names do Test(names[i], ids[i], i) end
    end
    for i = 1, #tailIds do Test(tailNames[i], tailIds[i], nil) end

    for i = #b1, n1 + 1, -1 do b1[i] = nil end
    for i = #b2, n2 + 1, -1 do b2[i] = nil end
    for i = #b3, n3 + 1, -1 do b3[i] = nil end
    for i = #b4, n4 + 1, -1 do b4[i] = nil end

    -- Candidates are positions in the sorted arrays, valid until the next merge (generation).
    -- Tail items are always rescanned in full, so they never need caching.
    lastQ, lastGen, lastCand = q, generation, newCand

    local out = {}
    -- "2447" or an item link's id: that exact item first, even if its name isn't known yet.
    local asId = q:match("^%d+$") and tonumber(q)
    if asId and hasPrice(asId) then out[1] = asId else asId = nil end
    Append(out, b1, asId)
    Append(out, b2, asId)
    Append(out, b3, asId)
    Append(out, b4, asId)
    return out
end

hasPrice = function(id)
    if ns.apiItems and ns.apiItems[id] then return true end
    local db = ns.GetDB and ns.GetDB()
    return db and db.live and db.live[id] ~= nil or false
end

local function Search(text)
    text = gsub(text or "", "^%s+", "")
    text = gsub(text, "%s+$", "")
    text = gsub(text, "%s+", " ")
    return Query(Normalize(text))
end

-- Public: LiveAHPrices_Search("silk", 10) -> { itemID, ... }, totalMatches
-- Uses whatever names are indexed so far (indexing starts a few seconds after login).
function LiveAHPrices_Search(text, limit)
    Start()
    local res = Search(text)
    local total = #res
    if limit and total > limit then
        for i = total, limit + 1, -1 do res[i] = nil end
    end
    return res, total
end

-- Internals for tests/debugging.
ns.Search = {
    Start = Start,
    Work = Work,
    OnNameLoaded = OnNameLoaded,
    Query = function(text) return Search(text) end,
    Status = IndexStatus,
    Name = function(id) return display[id] end,
}

-------------------------------------------------------------------------------- window

local ui                       -- built on first open
local results, offset = {}, 0
local currentText = ""

local function Color(id)
    local q = C_Item and C_Item.GetItemQualityByID and C_Item.GetItemQualityByID(id)
    local c = q and ITEM_QUALITY_COLORS and ITEM_QUALITY_COLORS[q]
    if c then return c.r, c.g, c.b end
    return 1, 1, 1
end

local function Icon(id)
    if C_Item and C_Item.GetItemIconByID then return C_Item.GetItemIconByID(id) end
    if GetItemIcon then return GetItemIcon(id) end
end

local function ItemLink(id)
    local getInfo = (C_Item and C_Item.GetItemInfo) or GetItemInfo
    local link = getInfo and select(2, getInfo(id))
    return link
end

local function UpdateStatus()
    if not ui then return end
    local named, todo = IndexStatus()
    local parts = {}
    if currentText == "" then
        parts[1] = "Type an item name or id."
    elseif #results == 0 then
        parts[1] = "No matches."
    else
        local last = min(#results, offset + ROWS)
        parts[1] = string.format("%s-%s of %s", ns.Count(offset + 1), ns.Count(last), ns.Count(#results))
    end
    if todo > 0 then
        parts[#parts + 1] = string.format("indexing names %s / %s", ns.Count(named), ns.Count(named + todo))
    end
    local house = ns.GetApiHouse and ns.GetApiHouse()
    local db = ns.GetDB and ns.GetDB()
    local scanAt = db and db.scanAt
    if scanAt and (not house or scanAt > house.snapshotAt) then
        parts[#parts + 1] = string.format("AH scan, %s", ns.Ago(scanAt))
    elseif house then
        parts[#parts + 1] = string.format("%s, %s", house.name or "API", ns.Ago(house.snapshotAt))
    end
    ui.status:SetText(table.concat(parts, "  ·  "))
end

local function UpdateRows()
    local total = #results
    offset = max(0, min(offset, total - ROWS))
    for i = 1, ROWS do
        local row = ui.rows[i]
        local id = results[offset + i]
        row.itemID = id
        if id then
            row.icon:SetTexture(Icon(id))
            row.name:SetText(display[id] or ("item " .. id))
            row.name:SetTextColor(Color(id))
            local p = LiveAHPrices_GetPrice(id)
            if p and p.qty > 0 then
                row.min:SetText(ns.Money(p.min))
                row.market:SetText(ns.Money(p.market))
                row.qty:SetText(ns.Count(p.qty))
            else
                row.min:SetText("|cff999999none listed|r")
                row.market:SetText("")
                row.qty:SetText(p and "0" or "")
            end
            row:Show()
        else
            row:Hide()
        end
    end
    if total > ROWS then
        local trackH = ROWS * ROW_H
        local thumbH = max(16, trackH * ROWS / total)
        local y = (trackH - thumbH) * offset / (total - ROWS)
        ui.thumb:SetHeight(thumbH)
        ui.thumb:ClearAllPoints()
        ui.thumb:SetPoint("TOPRIGHT", ui.list, "TOPRIGHT", 0, -y)
        ui.thumb:Show()
    else
        ui.thumb:Hide()
    end
    UpdateStatus()
end

local function RunSearch(resetScroll)
    results = Search(currentText)
    if resetScroll then offset = 0 end
    UpdateRows()
end

OnIndexChanged = function()
    if ui and ui:IsShown() then RunSearch(false) end
end

local function MakeText(parent, font, justify, width)
    local fs = parent:CreateFontString(nil, "OVERLAY", font)
    fs:SetJustifyH(justify)
    fs:SetWordWrap(false)
    if width then fs:SetWidth(width) end
    return fs
end

local function OnRowEnter(row)
    if not row.itemID then return end
    GameTooltip:SetOwner(row, "ANCHOR_RIGHT")
    GameTooltip:SetItemByID(row.itemID)   -- our tooltip hook adds the price lines
    GameTooltip:Show()
end

local function OnRowClick(row)
    if not row.itemID then return end
    local link = ItemLink(row.itemID)
    if link and HandleModifiedItemClick then HandleModifiedItemClick(link) end  -- shift: link in chat, ctrl: dress up
end

local function BuildUI()
    local ok, f = pcall(CreateFrame, "Frame", "LiveAHPricesSearchFrame", UIParent, "BasicFrameTemplateWithInset")
    if not ok or not f then
        f = CreateFrame("Frame", "LiveAHPricesSearchFrame", UIParent, "BackdropTemplate")
        if f.SetBackdrop then
            f:SetBackdrop({
                bgFile = "Interface\\DialogFrame\\UI-DialogBox-Background",
                edgeFile = "Interface\\DialogFrame\\UI-DialogBox-Border",
                tile = true, tileSize = 32, edgeSize = 32,
                insets = { left = 8, right = 8, top = 8, bottom = 8 },
            })
        end
    end
    f:SetSize(520, 120 + ROWS * ROW_H)
    f:SetPoint("CENTER")
    f:SetFrameStrata("HIGH")
    f:SetToplevel(true)
    f:SetClampedToScreen(true)
    f:SetMovable(true)
    f:EnableMouse(true)
    f:RegisterForDrag("LeftButton")
    f:SetScript("OnDragStart", f.StartMoving)
    f:SetScript("OnDragStop", f.StopMovingOrSizing)
    f:Hide()
    if UISpecialFrames then table.insert(UISpecialFrames, "LiveAHPricesSearchFrame") end  -- Esc closes
    -- The template's X calls HideUIPanel, which goes through a secure delegate and is blocked in combat
    if f.CloseButton then f.CloseButton:SetScript("OnClick", function() f:Hide() end) end

    local title = f.TitleText or MakeText(f, "GameFontNormal", "CENTER")
    if not f.TitleText then title:SetPoint("TOP", 0, -14) end
    title:SetText("Live AH Prices - Search")

    local okBox, box = pcall(CreateFrame, "EditBox", "LiveAHPricesSearchBox", f, "SearchBoxTemplate")
    if not okBox or not box then
        box = CreateFrame("EditBox", "LiveAHPricesSearchBox", f, "InputBoxTemplate")
    end
    box:SetSize(490, 20)
    box:SetPoint("TOPLEFT", 18, -32)
    box:SetAutoFocus(false)
    box:SetMaxLetters(80)
    if type(box.Instructions) == "table" then box.Instructions:SetText("Item name or id") end  -- placeholder
    box:HookScript("OnTextChanged", function(self)
        local text = self:GetText() or ""
        if text == currentText then return end
        currentText = text
        RunSearch(true)
    end)
    box:HookScript("OnEnterPressed", function(self) self:ClearFocus() end)
    box:HookScript("OnEscapePressed", function() f:Hide() end)
    f.box = box

    local list = CreateFrame("Frame", nil, f)
    list:SetPoint("TOPLEFT", 14, -78)
    list:SetSize(492, ROWS * ROW_H)
    list:EnableMouseWheel(true)
    list:SetScript("OnMouseWheel", function(_, delta)
        local step = (IsShiftKeyDown and IsShiftKeyDown()) and ROWS or 3
        offset = offset - delta * step
        UpdateRows()
    end)
    f.list = list

    local function Header(text, x, w, justify)
        local h = MakeText(f, "GameFontNormalSmall", justify, w)
        h:SetPoint("BOTTOMLEFT", list, "TOPLEFT", x, 4)
        h:SetText(text)
    end
    Header("Item", 24, 190, "LEFT")
    Header("Min", 218, 98, "RIGHT")
    Header("Market", 320, 98, "RIGHT")
    Header("Listed", 422, 56, "RIGHT")

    f.rows = {}
    for i = 1, ROWS do
        local row = CreateFrame("Button", nil, list)
        row.isSearchRow = true
        row:SetSize(482, ROW_H)
        row:SetPoint("TOPLEFT", 0, -(i - 1) * ROW_H)
        row:SetHighlightTexture("Interface\\QuestFrame\\UI-QuestTitleHighlight", "ADD")
        row:RegisterForClicks("LeftButtonUp")
        row.icon = row:CreateTexture(nil, "ARTWORK")
        row.icon:SetSize(16, 16)
        row.icon:SetPoint("LEFT", 4, 0)
        row.name = MakeText(row, "GameFontHighlightSmall", "LEFT", 190)
        row.name:SetPoint("LEFT", 24, 0)
        row.min = MakeText(row, "GameFontHighlightSmall", "RIGHT", 98)
        row.min:SetPoint("LEFT", 218, 0)
        row.market = MakeText(row, "GameFontHighlightSmall", "RIGHT", 98)
        row.market:SetPoint("LEFT", 320, 0)
        row.qty = MakeText(row, "GameFontDisableSmall", "RIGHT", 56)
        row.qty:SetPoint("LEFT", 422, 0)
        row:SetScript("OnEnter", OnRowEnter)
        row:SetScript("OnLeave", function() GameTooltip:Hide() end)
        row:SetScript("OnClick", OnRowClick)
        row:Hide()
        f.rows[i] = row
    end

    local thumb = list:CreateTexture(nil, "OVERLAY")
    thumb:SetWidth(4)
    thumb:SetColorTexture(0.8, 0.8, 0.8, 0.5)
    thumb:Hide()
    f.thumb = thumb

    f.status = MakeText(f, "GameFontDisableSmall", "LEFT", 490)
    f.status:SetPoint("BOTTOMLEFT", 18, 14)

    f:SetScript("OnShow", function()
        Start()
        RunSearch(false)
        box:SetFocus()
    end)
    f:SetScript("OnHide", function()
        box:ClearFocus()
        local owner = GameTooltip:GetOwner()
        if owner and owner.isSearchRow then GameTooltip:Hide() end
    end)
    return f
end

local function Open(text)
    ui = ui or BuildUI()
    if text then
        currentText = text          -- set first so the OnTextChanged that SetText fires is a no-op
        ui.box:SetText(text)
        offset = 0
    end
    if ui:IsShown() then RunSearch(text ~= nil) else ui:Show() end  -- OnShow runs the search
end

-------------------------------------------------------------------------------- /ahs

SLASH_LIVEAHPRICESSEARCH1 = "/ahs"
SLASH_LIVEAHPRICESSEARCH2 = "/ahsearch"
SlashCmdList.LIVEAHPRICESSEARCH = function(msg)
    msg = gsub(msg or "", "^%s+", "")
    msg = gsub(msg, "%s+$", "")
    if lower(msg) == "help" then ns.PrintHelp() return end
    -- Shift-clicked item link: "/ahs [Silk Cloth]" -> search that exact item
    local linkId = tonumber(msg:match("|Hitem:(%d+)") or "")
    if linkId then
        msg = display[linkId] or ItemName(linkId) or tostring(linkId)
    end
    if msg == "" then
        if ui and ui:IsShown() then ui:Hide() else Open(nil) end
    else
        Open(msg)
    end
end

-------------------------------------------------------------------------------- events

driver = CreateFrame("Frame")
driver:Hide()
driver:SetScript("OnUpdate", function(self)
    local more = Work(FRAME_BUDGET_MS)
    if ui and ui:IsShown() then UpdateStatus() end
    if not more then self:Hide() end
end)
driver:RegisterEvent("PLAYER_LOGIN")
driver:RegisterEvent("ITEM_DATA_LOAD_RESULT")
driver:RegisterEvent("GET_ITEM_INFO_RECEIVED")
driver:SetScript("OnEvent", function(_, event, arg1, arg2)
    if event == "PLAYER_LOGIN" then
        if C_Timer and C_Timer.After then C_Timer.After(LOGIN_DELAY, Start) end
    elseif arg1 then           -- ITEM_DATA_LOAD_RESULT / GET_ITEM_INFO_RECEIVED: itemID, success
        OnNameLoaded(arg1, arg2)
    end
end)
