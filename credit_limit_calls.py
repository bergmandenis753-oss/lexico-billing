import math
import sqlite3
import caller_id
import route_line_limit
import route_number_whitelist
import voice_nodes

from fastapi import HTTPException
from pydantic import BaseModel

from terminator_balance_patch import post_call_cost

from credit_limit_common import (
    active_call_count,
    available_client_units,
    client_credit_limit_units,
    ensure_schema,
    max_charge_units_for_client,
    minimum_client_balance_units,
)


class OpsBalanceAdjustIn(BaseModel):
    client_id: int
    amount_cents: int
    reason: str = ""


class ClientBalanceAdjustIn(BaseModel):
    amount_cents: int


def install_call_routes(app, main, db):
    @app.post("/api/reserve", dependencies=main.API_AUTH)
    def reserve(data: main.ReserveIn):
        conn = db.get_conn()
        conn.execute("PRAGMA busy_timeout=2500")
        client = rate = route = None
        existing_reservation = None
        stage = "received"
        client_tech_prefix = dial_destination = gateway_name = route_ip = provider_number = ""
        route_mode = "sip"
        audio_asset = ""
        audio_max_seconds = 300
        outbound_caller_id = ""
        max_seconds = None
        try:
            now_ts = db.now()
            stage = "client_lookup"
            resolver = getattr(db, "get_client_for_sip_request", None)
            client = resolver(conn, data) if resolver else db.get_client_by_ip(conn, data.sip_ip)
            if client is None:
                if getattr(data, "sip_login", ""):
                    raise HTTPException(403, f"SIP логин {data.sip_login} не найден или выключен")
                raise HTTPException(403, f"Клиент с IP {data.sip_ip} не найден")
            stage = "client_status"
            if not client["active"]:
                raise HTTPException(403, "Клиент неактивен")
            stage = "client_rate"
            route_seed = (
                data.call_uuid
                or data.sip_call_id
                or f"{data.sip_ip}:{data.sip_port}:{data.clid}:{data.destination}:{now_ts}"
            )
            incoming_node = voice_nodes.normalize(data.voice_node)
            rate_match = db.match_client_rate_for_destination(
                conn, client["id"], data.destination, route_seed, incoming_node
            )
            if rate_match is None:
                other_node_match = db.match_client_rate_for_destination(
                    conn, client["id"], data.destination, route_seed
                )
                if other_node_match is not None:
                    stage = "voice_node"
                    assigned_node = voice_nodes.normalize(other_node_match[0]["voice_node"])
                    raise HTTPException(
                        503,
                        f"Роут назначен серверу {assigned_node}, звонок пришёл на {incoming_node}",
                    )
                raise HTTPException(403, f"Нет тарифа клиента для {data.destination}")
            rate, dial_destination, client_tech_prefix = rate_match
            denied_kind = route_number_whitelist.denied_kind(rate, data.clid, dial_destination)
            if denied_kind:
                stage = f"{denied_kind}_number_whitelist"
                raise HTTPException(503, f"{denied_kind.upper()}-номер отсутствует в whitelist роута")
            if rate["sell_rate_cents"] <= 0:
                raise HTTPException(403, "Некорректный тариф продажи (<= 0)")
            stage = "terminator"
            route = db.get_terminator(conn, rate["terminator_id"]) if "terminator_id" in rate.keys() else None
            if route is None:
                route = db.match_active_terminator(conn, dial_destination)
            if route is None:
                raise HTTPException(403, f"Нет терминатора для {dial_destination}")
            route_mode = db.normalize_terminator_mode(route["route_mode"] if "route_mode" in route.keys() else "sip")
            if route_mode == "audio":
                audio_asset = db.normalize_audio_asset(route["audio_asset"] if "audio_asset" in route.keys() else "")
                audio_max_seconds = int(route["audio_max_seconds"] if "audio_max_seconds" in route.keys() else 300)
                if not audio_asset:
                    stage = "audio_asset"
                    raise HTTPException(503, "У Audio/IVR терминатора не задан корректный WAV-файл")
                gateway_name = f"audio:{audio_asset}"
                route_ip = ""
                provider_number = dial_destination
            else:
                group = db.get_termination_group(conn, route["gateway_group_id"]) if "gateway_group_id" in route.keys() else None
                gateway_name = (route["gateway_name"] or "").strip()
                route_ips = route["ips"] or ""
                if group is not None:
                    gateway_name = gateway_name or (group["gateway_name"] or "").strip()
                    route_ips = route_ips or group["ips"] or ""
                route_ip = db.pick_ip(route_ips, data.call_uuid or dial_destination)
                stage = "gateway"
                if not gateway_name and not route_ip:
                    raise HTTPException(403, "У терминатора не указан ни gateway, ни IP")
                provider_number = f"{route['tech_prefix'] or ''}{dial_destination}"
            call_uuid = data.call_uuid or f"nouuid-{now_ts}-{client['id']}"

            # Only calls that belong to this voice node acquire the SQLite write
            # lock. Wrong-node retries are common and must stay read-only.
            conn.execute("BEGIN IMMEDIATE")
            db.cleanup_expired(conn, now_ts)
            existing_reservation = conn.execute(
                "SELECT 1 FROM reservations WHERE call_uuid = ?",
                (call_uuid,),
            ).fetchone()
            client = conn.execute("SELECT * FROM clients WHERE id = ?", (client["id"],)).fetchone()
            rate = conn.execute("SELECT * FROM client_rates WHERE id = ?", (rate["id"],)).fetchone()
            if client is None or not client["active"]:
                stage = "client_status"
                raise HTTPException(403, "Клиент неактивен")
            if rate is None:
                stage = "client_rate"
                raise HTTPException(403, "Тариф клиента был удалён")
            line_allowed, route_active_calls, route_line_limit_value = route_line_limit.check(
                conn, rate, now_ts, call_uuid
            )
            if not line_allowed:
                stage = "route_line_limit"
                raise HTTPException(
                    503,
                    f"Лимит линий роута исчерпан: {route_active_calls}/{route_line_limit_value}",
                )
            stage = "balance"
            active_calls = active_call_count(conn, client["id"], now_ts, call_uuid)
            spendable_balance = available_client_units(client, 0)
            if spendable_balance <= 0:
                raise HTTPException(403, "Недостаточно средств")
            per_call_balance = math.floor(spendable_balance / (active_calls + 1))
            max_seconds = math.floor(per_call_balance / rate["sell_rate_cents"] * 60)
            if route_mode == "audio":
                max_seconds = min(max_seconds, max(1, min(audio_max_seconds, 3600)))
            if max_seconds <= 0:
                raise HTTPException(403, "Недостаточно средств даже на 1 секунду разговора")

            outbound_caller_id = caller_id.select_number(conn, rate, call_uuid, client['id'])
            reserved = math.ceil(max_seconds * rate["sell_rate_cents"] / 60)
            expires_at = now_ts + max_seconds + db.RESERVATION_BUFFER_SEC
            conn.execute(
                "INSERT OR REPLACE INTO reservations "
                "(client_id, client_rate_id, call_uuid, reserved_cents, expires_at) VALUES (?, ?, ?, ?, ?)",
                (client["id"], rate["id"], call_uuid, reserved, expires_at),
            )
            if outbound_caller_id:
                conn.execute(
                    "UPDATE reservations SET outbound_caller_id = ?, caller_id_rate_id = ? WHERE call_uuid = ?",
                    (outbound_caller_id, rate['id'], call_uuid),
                )
            stage = "reserved"
            reason = f"Пропущен; активных звонков={active_calls}; лимит={max_seconds} сек"
            if route_mode == "audio":
                reason += f"; Audio/IVR={audio_asset}"
            if existing_reservation is None:
                main._safe_record_sip_hit(
                    data,
                    status_text="allowed",
                    stage=stage,
                    reason=reason,
                    client=client,
                    rate=rate,
                    route=route,
                    gateway_name=gateway_name,
                    route_ip=route_ip,
                    dial_destination=dial_destination,
                    provider_number=provider_number,
                    client_tech_prefix=client_tech_prefix,
                    outbound_caller_id=outbound_caller_id or data.clid,
                    max_seconds=max_seconds,
                    conn=conn,
                )
            conn.commit()
            return {
                "allowed": True,
                "outbound_caller_id": outbound_caller_id,
                "max_seconds": max_seconds,
                "sell_rate_cents": rate["sell_rate_cents"],
                "cost_rate_cents": 0 if route_mode == "audio" else route["cost_rate_cents"],
                "sell_billing_cycle": db.normalize_billing_cycle(rate["billing_cycle"]),
                "cost_billing_cycle": db.normalize_billing_cycle(route["billing_cycle"]),
                "route_mode": route_mode,
                "jitter_buffer_mode": (
                    rate["jitter_buffer_mode"]
                    if incoming_node == rate["voice_node"] == "third" and route_mode == "sip"
                    else "off"
                ),
                "audio_asset": audio_asset,
                "gateway_name": gateway_name,
                "route_ip": route_ip,
                "tech_prefix": route["tech_prefix"],
                "client_tech_prefix": client_tech_prefix,
                "dial_destination": dial_destination,
                "provider_number": provider_number,
                "terminator_id": route["id"],
                "terminator_name": route["name"],
                "terminator_destination_name": route["destination_name"],
                "terminator_prefix": route["prefix"],
                "terminator_tech_prefix": route["tech_prefix"],
                "voice_node": incoming_node,
                "client_id": client["id"],
                "call_uuid": call_uuid,
            }
        except HTTPException as exc:
            conn.rollback()
            # The same customer may send a call to both public IPs. Recording
            # every expected wrong-node retry would create another write storm.
            if stage != "voice_node":
                main._safe_record_sip_hit(
                    data,
                    status_text="rejected",
                    stage=stage,
                    reason=str(exc.detail),
                    client=client,
                    rate=rate,
                    route=route,
                    gateway_name=gateway_name,
                    route_ip=route_ip,
                    dial_destination=dial_destination,
                    provider_number=provider_number,
                    client_tech_prefix=client_tech_prefix,
                    max_seconds=max_seconds,
                )
            raise
        except sqlite3.OperationalError as exc:
            conn.rollback()
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise HTTPException(503, "База временно занята") from exc
            raise
        finally:
            conn.close()

    @app.post("/api/finalize", dependencies=main.API_AUTH)
    def finalize(data: main.FinalizeIn):
        if not data.call_uuid.strip():
            raise HTTPException(422, "call_uuid must not be empty")
        conn = db.get_conn()
        try:
            sell_billing_cycle = db.normalize_billing_cycle(data.sell_billing_cycle)
            cost_billing_cycle = db.normalize_billing_cycle(data.cost_billing_cycle)
            bsec = db.billed_seconds(data.billsec, sell_billing_cycle)
            charged = db.charge_units(data.sell_rate_cents, data.billsec, sell_billing_cycle)
            cost = db.charge_units(data.cost_rate_cents, data.billsec, cost_billing_cycle)
            conn.execute("BEGIN IMMEDIATE")
            client = conn.execute("SELECT * FROM clients WHERE id = ?", (data.client_id,)).fetchone()
            if client is None:
                raise HTTPException(404, "Клиент не найден")

            previous = conn.execute(
                "SELECT * FROM cdr WHERE call_uuid = ? ORDER BY id LIMIT 1", (data.call_uuid,)
            ).fetchone()
            if previous is not None:
                identity_fields = ("client_id", "destination", "terminator_id", "billsec",
                                   "sell_rate_cents", "cost_rate_cents")
                if any(previous[key] != getattr(data, key) for key in identity_fields) or (
                    db.normalize_billing_cycle(previous["sell_billing_cycle"]) != sell_billing_cycle
                    or db.normalize_billing_cycle(previous["cost_billing_cycle"]) != cost_billing_cycle
                ):
                    raise HTTPException(409, "call_uuid already finalized with different billing data")
                conn.rollback()
                return {
                    "ok": True, "already_finalized": True,
                    "charged_cents": previous["charged_cents"],
                    "margin_cents": previous["margin_cents"],
                    "balance_cents": client["balance_cents"],
                    "billsec": previous["billsec"], "billed_seconds": bsec,
                    "sell_billing_cycle": sell_billing_cycle, "cost_billing_cycle": cost_billing_cycle,
                }

            new_balance = client["balance_cents"] - charged
            min_balance = minimum_client_balance_units(client)
            if new_balance < min_balance:
                max_charge = max_charge_units_for_client(client)
                print(
                    f"[FINALIZE WARN] client={data.client_id} call={data.call_uuid} "
                    f"charged={charged} exceeds available credit={max_charge}: clamp to limit {min_balance}"
                )
                charged = min(charged, max_charge)
                new_balance = client["balance_cents"] - charged

            margin = charged - cost
            conn.execute("UPDATE clients SET balance_cents = ? WHERE id = ?", (new_balance, data.client_id))
            cdr_cursor = conn.execute(
                "INSERT INTO cdr (client_id, call_uuid, sip_ip, clid, destination, client_tech_prefix, "
                "dial_destination, provider_number, outbound_caller_id, gateway_name, route_ip, terminator_id, terminator_name, "
                "terminator_destination_name, terminator_prefix, terminator_tech_prefix, hangup_cause, "
                "bridge_hangup_cause, result, billsec, sell_rate_cents, cost_rate_cents, sell_billing_cycle, "
                "cost_billing_cycle, charged_cents, margin_cents, voice_node) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    data.client_id,
                    data.call_uuid,
                    data.sip_ip,
                    data.clid,
                    data.destination,
                    data.client_tech_prefix,
                    data.dial_destination,
                    data.provider_number,
                    data.outbound_caller_id or data.clid,
                    data.gateway_name,
                    data.route_ip,
                    data.terminator_id,
                    data.terminator_name,
                    data.terminator_destination_name,
                    data.terminator_prefix,
                    data.terminator_tech_prefix,
                    data.hangup_cause,
                    data.bridge_hangup_cause,
                    data.result,
                    data.billsec,
                    data.sell_rate_cents,
                    data.cost_rate_cents,
                    sell_billing_cycle,
                    cost_billing_cycle,
                    charged,
                    margin,
                    voice_nodes.normalize(data.voice_node),
                ),
            )
            supplier_charge = post_call_cost(conn, cdr_cursor.lastrowid)

            final_status = "answered" if data.billsec > 0 else "failed"
            hangup = data.bridge_hangup_cause or data.hangup_cause or data.result or ""
            reason_parts = [part for part in (hangup, data.result if data.result != hangup else "") if part]
            reason_parts.append(f"billsec={data.billsec}")
            if charged:
                reason_parts.append(f"charged={charged}")
            if margin:
                reason_parts.append(f"margin={margin}")
            conn.execute(
                "UPDATE sip_hits SET status = ?, stage = ?, reason = ?, client_id = ?, client_name = ?, "
                "client_tech_prefix = ?, dial_destination = ?, provider_number = ?, outbound_caller_id = ?, gateway_name = ?, "
                "route_ip = ?, terminator_id = ?, terminator_name = ?, terminator_destination_name = ?, "
                "terminator_prefix = ?, sell_rate_cents = ?, cost_rate_cents = ?, sell_billing_cycle = ?, "
                "cost_billing_cycle = ?, voice_node = ? WHERE call_uuid = ?",
                (
                    final_status,
                    "finalized",
                    " · ".join(reason_parts),
                    data.client_id,
                    client["name"],
                    data.client_tech_prefix,
                    data.dial_destination,
                    data.provider_number,
                    data.outbound_caller_id or data.clid,
                    data.gateway_name or "",
                    data.route_ip,
                    data.terminator_id,
                    data.terminator_name,
                    data.terminator_destination_name,
                    data.terminator_prefix,
                    data.sell_rate_cents,
                    data.cost_rate_cents,
                    sell_billing_cycle,
                    cost_billing_cycle,
                    voice_nodes.normalize(data.voice_node),
                    data.call_uuid,
                ),
            )

            conn.execute("DELETE FROM reservations WHERE call_uuid = ?", (data.call_uuid,))
            conn.commit()
            return {
                "ok": True,
                "charged_cents": charged,
                "margin_cents": margin,
                "balance_cents": new_balance,
                "billsec": data.billsec,
                "billed_seconds": bsec,
                "sell_billing_cycle": sell_billing_cycle,
                "cost_billing_cycle": cost_billing_cycle,
                "supplier_charge": supplier_charge,
            }
        except HTTPException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @app.post("/api/ops/client-balance-adjust", dependencies=main.API_AUTH)
    def ops_client_balance_adjust(data: OpsBalanceAdjustIn):
        if data.amount_cents == 0:
            raise HTTPException(400, "amount_cents must be non-zero")
        ensure_schema(db)
        conn = db.get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            client = conn.execute("SELECT * FROM clients WHERE id = ?", (data.client_id,)).fetchone()
            if client is None:
                conn.rollback()
                raise HTTPException(404, "Клиент не найден")
            new_balance = int(client["balance_cents"]) + int(data.amount_cents)
            if new_balance < minimum_client_balance_units(client):
                conn.rollback()
                raise HTTPException(409, "Корректировка уведет баланс ниже кредитного лимита")
            conn.execute("UPDATE clients SET balance_cents = ? WHERE id = ?", (new_balance, data.client_id))
            conn.commit()
            return {
                "ok": True,
                "client_id": data.client_id,
                "old_balance_cents": int(client["balance_cents"]),
                "adjustment_cents": int(data.amount_cents),
                "balance_cents": new_balance,
                "credit_limit_cents": client_credit_limit_units(client),
            }
        finally:
            conn.close()

    @app.post(
        "/api/clients/{client_id}/balance-adjust",
        dependencies=main.ADMIN_WRITE_AUTH,
    )
    def admin_client_balance_adjust(client_id: int, data: ClientBalanceAdjustIn):
        amount = int(data.amount_cents)
        if amount == 0:
            raise HTTPException(400, "Сумма корректировки не может быть нулевой")
        conn = db.get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            client = conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
            if client is None:
                conn.rollback()
                raise HTTPException(404, "Клиент не найден")
            old_balance = int(client["balance_cents"] or 0)
            new_balance = old_balance + amount
            minimum_balance = minimum_client_balance_units(client)
            if new_balance < minimum_balance:
                conn.rollback()
                raise HTTPException(
                    409,
                    "Списание превысит доступный баланс с учётом кредитного лимита",
                )
            conn.execute(
                "UPDATE clients SET balance_cents = ? WHERE id = ?",
                (new_balance, client_id),
            )
            conn.commit()
            return {
                "ok": True,
                "client_id": client_id,
                "old_balance_cents": old_balance,
                "adjustment_cents": amount,
                "balance_cents": new_balance,
                "credit_limit_cents": client_credit_limit_units(client),
            }
        except HTTPException:
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
