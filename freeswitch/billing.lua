local API = "https://web-production-d5e1c.up.railway.app"
local KEY_FILE = "/etc/freeswitch/billing_api_key"
local NODE_FILE = "/etc/freeswitch/voice_node"
local DIRECT_PROFILE = "internal"
local AUDIO_DIR = "/usr/share/freeswitch/sounds/lexico/ivr/"

local client_ip = session:getVariable("network_addr") or session:getVariable("sip_received_ip") or ""
local client_port = session:getVariable("network_port") or session:getVariable("sip_received_port") or session:getVariable("sip_network_port") or ""
local dest = session:getVariable("destination_number") or ""
local uuid = session:getVariable("uuid") or tostring(os.time())
local clid = session:getVariable("caller_id_number") or session:getVariable("sip_from_user") or ""
local user_agent = session:getVariable("sip_user_agent") or ""
local sip_call_id = session:getVariable("sip_call_id") or ""
local profile = session:getVariable("sofia_profile_name") or session:getVariable("sip_profile_name") or ""
local context = session:getVariable("context") or ""
local sip_login = ""
if profile == "lexico-users" then
  sip_login = session:getVariable("sip_auth_username") or
    session:getVariable("user_name") or
    session:getVariable("lexico_sip_login") or ""
end

local function trim(s)
  local cleaned = (s or ""):gsub("^%s+", "")
  cleaned = cleaned:gsub("%s+$", "")
  return cleaned
end

local function looks_like_direct_sip_host(s)
  s = trim(s)
  if s:match("^%d+%.%d+%.%d+%.%d+$") then
    return true
  end
  if s:match("^%d+%.%d+%.%d+%.%d+:%d+$") then
    return true
  end
  return false
end

local function read_value_file(path, default_value)
  local f = io.open(path, "r")
  if not f then return default_value or "" end
  local value = trim(f:read("*a"))
  f:close()
  if value == "" then return default_value or "" end
  return value
end

local function read_api_key()
  local f = io.open(KEY_FILE, "r")
  if not f then return "" end
  local key = trim(f:read("*a"))
  f:close()
  return key
end

local API_KEY = read_api_key()
local VOICE_NODE = read_value_file(NODE_FILE, "primary")

local function url_encode(s)
  return (tostring(s or ""):gsub("([^%w%-_%.~])", function(char)
    return string.format("%%%02X", string.byte(char))
  end))
end

local function safe_filename(s)
  local cleaned = tostring(s or ""):gsub("[^%w%._%-]", "_")
  return cleaned
end

local function read_number_file(path)
  local f = io.open(path, "r")
  if not f then return 0 end
  local raw = trim(f:read("*a"))
  f:close()
  local value = tonumber(raw)
  return value or 0
end

local function file_exists(path)
  local f = io.open(path, "rb")
  if not f then return false end
  f:close()
  return true
end

local function json_escape(s)
  s = tostring(s or "")
  s = s:gsub("\\", "\\\\"):gsub('"', '\\"'):gsub("\n", "\\n"):gsub("\r", "\\r")
  return s
end

local function json_unescape(s)
  if not s then return nil end
  s = s:gsub('\\"', '"'):gsub("\\n", "\n"):gsub("\\r", "\r"):gsub("\\\\", "\\")
  return s
end

local function positive_number_var(...)
  for i = 1, select("#", ...) do
    local key = select(i, ...)
    local value = tonumber(session:getVariable(key))
    if value and value > 0 then
      return value, key
    end
  end
  return 0, ""
end

local function jstr(body, key)
  return json_unescape(body:match('"' .. key .. '"%s*:%s*"(.-)"'))
end

local function jnum(body, key)
  return tonumber(body:match('"' .. key .. '"%s*:%s*([%-0-9%.]+)'))
end

local function http_post(path, json, attempts, transient_only)
  if API_KEY == "" then
    return 0, "missing API key file"
  end
  attempts = tonumber(attempts) or 1
  local code, body = 0, ""
  for attempt = 1, attempts do
    local started_at = os.time()
    local command = table.concat({
      API .. path,
      "json",
      "connect-timeout", "2",
      "timeout", "4",
      "append_headers", "'Authorization: Bearer " .. API_KEY .. "'",
      "content-type", "application/json",
      "post", url_encode(json)
    }, " ")
    local response = freeswitch.API():execute("curl", command) or ""
    code = tonumber(response:match('"status_code":"(%d+)"')) or 0
    body = json_unescape(response:match('"body":"(.-)","version"')) or ""
    local elapsed = os.time() - started_at
    if elapsed >= 2 then
      freeswitch.consoleLog("warning", string.format(
        "[billing] slow HTTP path=%s call_uuid=%s elapsed=%ds status=%d attempt=%d/%d\n",
        path, uuid, elapsed, code, attempt, attempts
      ))
    end
    if code == 200 then
      return code, body
    end
    local should_retry = attempt < attempts
    if should_retry and transient_only then
      should_retry = code == 0 or code == 500 or code == 502 or
        (code == 503 and body:find("временно занята", 1, true) ~= nil)
    end
    if should_retry then
      freeswitch.msleep(250 * attempt)
    else
      break
    end
  end
  return code, body
end

local function reject_call(message, sip_code)
  freeswitch.consoleLog("warning", message .. "\n")
  local response_code = tonumber(sip_code) == 503 and "503" or "403"
  session:execute("respond", response_code)
  session:hangup(response_code == "503" and "NORMAL_TEMPORARY_FAILURE" or "CALL_REJECTED")
end

local rjson = string.format(
  '{"sip_ip":"%s","sip_port":"%s","destination":"%s","call_uuid":"%s","clid":"%s","user_agent":"%s","sip_call_id":"%s","profile":"%s","context":"%s","sip_login":"%s","voice_node":"%s"}',
  json_escape(client_ip),
  json_escape(client_port),
  json_escape(dest),
  json_escape(uuid),
  json_escape(clid),
  json_escape(user_agent),
  json_escape(sip_call_id),
  json_escape(profile),
  json_escape(context),
  json_escape(sip_login),
  json_escape(VOICE_NODE)
)

-- /api/reserve is the authoritative gate and repeats the client/IP checks.
-- Keeping a separate sip-guard request here doubled the API load and could
-- consume the whole call-setup timeout before the reservation was returned.
local code, body = http_post("/api/reserve", rjson, 2, true)
if code ~= 200 then
  reject_call("[billing] reserve rejected (" .. code .. "): " .. body, code)
  return
end

local max_seconds = jnum(body, "max_seconds")
local sell = jnum(body, "sell_rate_cents")
local cost = jnum(body, "cost_rate_cents")
local sell_billing_cycle = jstr(body, "sell_billing_cycle") or "1/1"
local cost_billing_cycle = jstr(body, "cost_billing_cycle") or "1/1"
local client_id = jnum(body, "client_id")
local gateway = trim(jstr(body, "gateway_name") or "")
local route_ip = trim(jstr(body, "route_ip") or "")
local tech_prefix = jstr(body, "tech_prefix") or ""
local client_tech_prefix = jstr(body, "client_tech_prefix") or ""
local dial_destination = jstr(body, "dial_destination") or dest
local provider_number = jstr(body, "provider_number") or (tech_prefix .. dial_destination)
local terminator_id = jnum(body, "terminator_id") or 0
local terminator_name = jstr(body, "terminator_name") or ""
local terminator_destination_name = jstr(body, "terminator_destination_name") or ""
local terminator_prefix = jstr(body, "terminator_prefix") or ""
local terminator_tech_prefix = jstr(body, "terminator_tech_prefix") or tech_prefix
local route_mode = trim(jstr(body, "route_mode") or "sip"):lower()
local audio_asset = trim(jstr(body, "audio_asset") or "")
local audio_path = ""

if not max_seconds or max_seconds <= 0 or not client_id or not sell or not cost then
  reject_call("[billing] invalid reserve response: " .. body)
  return
end

if route_mode ~= "sip" and route_mode ~= "audio" then
  reject_call("[billing] invalid route_mode: " .. route_mode)
  return
end

if route_mode == "audio" then
  if #audio_asset > 128 or not audio_asset:match("^[%w][%w%._%-]*%.wav$") then
    reject_call("[billing] invalid Audio/IVR asset")
    return
  end
  audio_path = AUDIO_DIR .. audio_asset
  if not file_exists(audio_path) then
    reject_call("[billing] Audio/IVR file is missing: " .. audio_asset, 503)
    return
  end
elseif gateway == "" and route_ip == "" then
  reject_call("[billing] reserve has neither gateway nor route_ip: " .. body)
  return
end

local answer_stamp_path = "/tmp/billing_answer_" .. safe_filename(uuid) .. ".ts"
os.remove(answer_stamp_path)
local dial_number = provider_number
local bridge_target = ""
local used_route = route_mode == "audio" and ("audio:" .. audio_asset) or gateway
if route_mode == "audio" then
  -- Audio/IVR is handled locally and never creates an outbound supplier leg.
elseif gateway ~= "" and looks_like_direct_sip_host(gateway) then
  bridge_target = "sofia/" .. DIRECT_PROFILE .. "/" .. dial_number .. "@" .. gateway
  route_ip = route_ip ~= "" and route_ip or gateway
  used_route = "direct:" .. gateway
elseif gateway ~= "" then
  bridge_target = "sofia/gateway/" .. gateway .. "/" .. dial_number
else
  bridge_target = "sofia/" .. DIRECT_PROFILE .. "/" .. dial_number .. "@" .. route_ip
  used_route = "direct:" .. route_ip
end

-- Scope the override to the outbound leg; keep the original CLID for CDR.
local outbound_caller_id = jstr(body, "outbound_caller_id") or ""
if route_mode == "sip" and outbound_caller_id ~= "" then
  if outbound_caller_id:match("^[1-9]%d+$") and #outbound_caller_id >= 7 and #outbound_caller_id <= 15 then
    local caller_id_domain = session:getVariable("sip_local_network_addr") or
      freeswitch.getGlobalVariable("local_ip_v4") or ""
    -- A full From URI also overrides gateways with a fixed from-user.
    if not caller_id_domain:match("^[%w%.%-]+$") then
      reject_call("[billing] invalid local SIP domain for Caller ID")
      return
    end
    bridge_target = "{origination_caller_id_number=" .. outbound_caller_id ..
      ",origination_caller_id_name=" .. outbound_caller_id ..
      ",sip_invite_from_uri=sip:" .. outbound_caller_id .. "@" .. caller_id_domain ..
      ",sip_cid_type=pid}" .. bridge_target
  else
    reject_call("[billing] invalid outbound Caller ID")
    return
  end
end

local audio_answer_epoch = 0
local jitter_buffers = {light = "40:120", strong = "60:200"}
if session:ready() then
  session:execute("set", "api_on_answer=luarun /etc/freeswitch/scripts/billing_mark_answer.lua " .. uuid)
  session:execute("set", "execute_on_answer=sched_hangup +" .. max_seconds .. " normal_clearing")
  if route_mode == "audio" then
    freeswitch.consoleLog("info", "[billing] local Audio/IVR playback " .. audio_asset .. "\n")
    session:answer()
    audio_answer_epoch = os.time()
    if session:ready() then
      session:execute("playback", audio_path)
    end
    if session:ready() then
      session:hangup("NORMAL_CLEARING")
    end
  else
    if VOICE_NODE == "third" and jstr(body, "voice_node") == "third" then
      local jitter_mode = jstr(body, "jitter_buffer_mode") or "off"
      local buffer = jitter_buffers[jitter_mode]
      if buffer then
        -- Export to the outbound leg and set the inbound leg's defaults for
        -- late RTP negotiation. The app also covers already negotiated RTP.
        session:execute("export", "rtp_jitter_buffer_during_bridge=true")
        session:execute("export", "jitterbuffer_msec=" .. buffer)
        session:execute("jitterbuffer", buffer)
        freeswitch.consoleLog("info", "[billing] jitter buffer " .. jitter_mode .. " call_uuid=" .. uuid .. "\n")
      end
    end
    freeswitch.consoleLog("info", "[billing] bridge " .. bridge_target .. "\n")
    session:execute("bridge", bridge_target)
  end
else
  freeswitch.consoleLog("notice", "[billing] caller disconnected before bridge or local route call_uuid=" .. uuid .. "\n")
end

local raw_billsec, billsec_source = positive_number_var("billsec", "flow_billsec", "bridge_billsec")
local billsec = raw_billsec
if billsec <= 0 then
  if audio_answer_epoch > 0 then
    billsec = math.max(0, os.time() - audio_answer_epoch)
    billsec_source = "audio_answer_epoch"
  end
end
if billsec <= 0 then
  local marked_answer_epoch = read_number_file(answer_stamp_path)
  if marked_answer_epoch > 0 then
    billsec = math.max(0, os.time() - marked_answer_epoch)
    billsec_source = "api_on_answer"
  end
end
if billsec <= 0 then
  local answer_epoch, answer_source = positive_number_var("answer_epoch", "answered_epoch", "bridge_answer_epoch")
  if answer_epoch > 0 then
    billsec = math.max(0, os.time() - answer_epoch)
    billsec_source = answer_source .. ":fallback"
  end
end
billsec = math.floor(billsec)
local hangup_cause = session:getVariable("hangup_cause") or ""
local bridge_hangup_cause = session:getVariable("bridge_hangup_cause")
  or session:getVariable("originate_disposition")
  or session:getVariable("endpoint_disposition")
  or ""
local result = "Normal"
if route_mode == "audio" and billsec > 0 then
  result = "AUDIO_IVR"
elseif billsec <= 0 then
  result = bridge_hangup_cause ~= "" and bridge_hangup_cause or hangup_cause
  if result == "" then result = "Rejected" end
end

local sent_caller_id = outbound_caller_id ~= "" and outbound_caller_id or clid
local fjson = string.format(
  '{"client_id":%d,"call_uuid":"%s","sip_ip":"%s","clid":"%s","outbound_caller_id":"%s","destination":"%s","client_tech_prefix":"%s","dial_destination":"%s","provider_number":"%s","billsec":%d,"sell_rate_cents":%d,"cost_rate_cents":%d,"sell_billing_cycle":"%s","cost_billing_cycle":"%s","gateway_name":"%s","route_ip":"%s","terminator_id":%d,"terminator_name":"%s","terminator_destination_name":"%s","terminator_prefix":"%s","terminator_tech_prefix":"%s","hangup_cause":"%s","bridge_hangup_cause":"%s","result":"%s","voice_node":"%s"}',
  client_id,
  json_escape(uuid),
  json_escape(client_ip),
  json_escape(clid),
  json_escape(sent_caller_id),
  json_escape(dest),
  json_escape(client_tech_prefix),
  json_escape(dial_destination),
  json_escape(provider_number),
  billsec,
  sell,
  cost,
  json_escape(sell_billing_cycle),
  json_escape(cost_billing_cycle),
  json_escape(used_route),
  json_escape(route_ip),
  terminator_id,
  json_escape(terminator_name),
  json_escape(terminator_destination_name),
  json_escape(terminator_prefix),
  json_escape(terminator_tech_prefix),
  json_escape(hangup_cause),
  json_escape(bridge_hangup_cause),
  json_escape(result),
  json_escape(VOICE_NODE)
)
local fcode, fbody = http_post("/api/finalize", fjson, 3)
if fcode ~= 200 then
  freeswitch.consoleLog("error", "[billing] finalize error (" .. fcode .. "): " .. fbody .. "\n")
else
  freeswitch.consoleLog("info", "[billing] finalize ok billsec=" .. billsec .. " source=" .. billsec_source .. " response=" .. fbody .. "\n")
end
os.remove(answer_stamp_path)
