local request, logRoot, docs = ...
-- finish: hand a cloud record that an earlier Classic process left in state 'updating' back to Lightroom's own
-- LrCatDownloadOperations.processDownloadComplete, the call the normal Sync loop makes after a download. A row stays
-- 'updating' when its processing step never ended (for example the process quit or hung while making a virtual
-- copy); the launch-time reset only clears 'error' rows, so later records wait behind it.
-- The caller (watcher) picks only rows whose processing started before this Classic process launched, and the UI
-- side drops any record an ordinary processDownloadComplete request still owns. Here each record is checked again:
-- still 'updating' with the same revId, and linked to exactly one image. Nothing of our own is written.
local clock = import 'AgDate'.timeIntervalSinceReferenceDate
local function log(s) local f = assert(io.open(logRoot .. '/native.txt', 'a')); f:write(string.format('%.3f ', clock()) .. s .. '\n'); f:close() end
if type(docs) ~= 'table' or #docs == 0 then log('NOTHING requested'); return 'NOTHING' end
local sp = request:serverProperty('storeProvider')
assert(sp._mainDbPath == __CATALOG__ and not sp.readServer, 'not the Main writer of the expected catalog: no change')
local db = sp.db
local user = db:firstRow("SELECT value FROM Adobe_variablesTable WHERE name = 'Adobe_lrMobileOzUserId'")
assert(user and type(user.value) == 'string' and user.value:match('^%x+$'), 'no Sync user id: no change')
local list, catalog, held = {}, nil, 0
for _, d in ipairs(docs) do
 local r = db:firstRow('SELECT state, revId, ozCatalogId FROM AgPendingOzDocs WHERE ozDocId = ?', d.id)
 if not r then log('GONE ' .. d.id)
 elseif r.state ~= 'updating' or r.revId ~= d.rev then log('CHANGED ' .. d.id .. ' state=' .. tostring(r.state))
 else
  local links = db:firstRow('SELECT COUNT(*) AS n FROM AgLibraryImageOzAssetIds WHERE ozAssetId = ?', d.id).n
  if links ~= 1 then log('HELD ' .. d.id .. ' linked images=' .. tostring(links)); held = held + 1
  elseif catalog and catalog ~= r.ozCatalogId then log('HELD ' .. d.id .. ' different cloud catalog'); held = held + 1
  else catalog = r.ozCatalogId; list[#list + 1] = d.id end
 end
end
if #list == 0 then return held > 0 and ('HELD ' .. held) or 'NOTHING' end
log('INTENT processDownloadComplete ' .. table.concat(list, ','))
import('LrCatDownloadOperations').processDownloadComplete(request, list, catalog, user.value)
log('RETURNED (it schedules the work; the watcher checks the rows afterwards)')
return 'SUBMITTED ' .. #list .. (held > 0 and (' HELD ' .. held) or '')
