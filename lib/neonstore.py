"""Job cards stored in Neon. Used by the Vercel site."""

import os
import re
from datetime import date, datetime
from decimal import Decimal

import psycopg2
from psycopg2.extras import Json, RealDictCursor, execute_batch, execute_values

import server

PAGE_SIZE = 2000


def connect():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not set.")
    connection = psycopg2.connect(url, connect_timeout=20)
    with connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE job_cards ADD COLUMN IF NOT EXISTS bill_date TEXT NOT NULL DEFAULT ''"
        )
        cursor.execute(
            "ALTER TABLE job_cards ADD COLUMN IF NOT EXISTS tally_checked TEXT NOT NULL DEFAULT ''"
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS tally_vouchers (
                id BIGSERIAL PRIMARY KEY,
                voucher_number TEXT NOT NULL,
                on_date TEXT NOT NULL DEFAULT '',
                branch TEXT NOT NULL,
                voucher_type TEXT NOT NULL DEFAULT '',
                party TEXT NOT NULL DEFAULT '',
                registration TEXT NOT NULL DEFAULT '',
                jc_number TEXT NOT NULL DEFAULT '',
                job_card_row INTEGER,
                labour DOUBLE PRECISION,
                spares DOUBLE PRECISION,
                total DOUBLE PRECISION,
                ledger_lines TEXT NOT NULL DEFAULT '',
                item_lines TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                read_at TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (voucher_number, branch)
            )
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS tally_vouchers_branch_date
            ON tally_vouchers (branch, on_date, id)
            """
        )
    connection.commit()
    return connection


def _iso(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10] if not isinstance(value, datetime) else value.date().isoformat()
    return value or None


def _money(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return value


def as_card(row):
    vas = row["vas"] if isinstance(row["vas"], list) else []
    return {
        "id": row["id"],
        "jc_number": row["jc_number"],
        "on_date": _iso(row["on_date"]) or "",
        "registration": row["registration"],
        "customer_name": row["customer_name"],
        "model": row["model"] or "",
        "branch": row["branch"],
        "serviced_at": row["serviced_at"] or "",
        "service_type": row["service_type"] or "",
        "booking_source": row["booking_source"] or "",
        "adviser": row["adviser"] or "",
        "technician": row["technician"] or "",
        "status": row["status"],
        "final_inspection": row["final_inspection"] or "",
        "claim": row["claim"] or "",
        "bill_number": row["bill_number"] or "",
        "labour": _money(row["labour"]),
        "spares": _money(row["spares"]),
        "bill_amount": _money(row["bill_amount"]),
        "payment_mode": row["payment_mode"] or "",
        "vas": vas,
        "items": row["items"] or "",
        "bill_date": row.get("bill_date") or "",
        "tally_checked": row.get("tally_checked") or "",
        "remarks": row["remarks"] or "",
        "repeat_complaint": bool(row["repeat_complaint"]),
        "day_serial": row["day_serial"],
        "delivered_on": _iso(row["delivered_on"]),
    }


def page_cards(page, size):
    page = max(1, int(page or 1))
    size = min(PAGE_SIZE, max(1, int(size or PAGE_SIZE)))
    offset = (page - 1) * size
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT COUNT(*) AS total FROM job_cards")
            total = cursor.fetchone()["total"]
            cursor.execute(
                """
                SELECT * FROM job_cards
                ORDER BY on_date DESC, branch, day_serial, id
                LIMIT %s OFFSET %s
                """,
                (size, offset),
            )
            rows = cursor.fetchall()
    pages = max(1, (total + size - 1) // size) if total else 1
    return {"cards": [as_card(row) for row in rows], "page": page, "pages": pages, "total": total}


def _kept(value, options, label, current, required=False):
    cleaned = server.text(value, 80)
    if current is not None and cleaned == server.text(current, 80):
        return cleaned
    return server.one_of(value, options, label, required=required)


def _clean(connection, payload, current=None):
    if current and current["status"] == "Delivered":
        raise ValueError("Delivered job cards are locked.")
    merged = dict(as_card(current) if current else {})
    merged.update(payload or {})
    item = {
        "jc_number": server.norm_jc(merged.get("jc_number")),
        "on_date": server.norm_date(merged.get("on_date")),
        "registration": server.norm_reg(merged.get("registration")),
        "customer_name": server.text(merged.get("customer_name"), 80),
        "model": _kept(merged.get("model"), server.ALL_MODELS, "Model", current["model"] if current else None),
        "branch": server.one_of(merged.get("branch"), server.BRANCHES, "Branch", required=True),
        "serviced_at": server.one_of(merged.get("serviced_at"), server.BRANCHES, "Serviced at"),
        "service_type": _kept(
            merged.get("service_type"), server.SERVICES, "Service type",
            current["service_type"] if current else None, required=True,
        ),
        "booking_source": _kept(
            merged.get("booking_source"), server.BOOKINGS, "Booking source",
            current["booking_source"] if current else None,
        ),
        "status": server.one_of(merged.get("status") or "Received", server.STATUSES, "Status", required=True),
        "final_inspection": server.one_of(merged.get("final_inspection"), server.INSPECTIONS, "Final inspection"),
        "claim": server.one_of(merged.get("claim"), server.CLAIMS, "Claim type"),
        "bill_number": server.text(merged.get("bill_number"), 40),
        "labour": server.money(merged.get("labour")),
        "spares": server.money(merged.get("spares")),
        "payment_mode": server.one_of(merged.get("payment_mode"), server.PAYMENTS, "Payment mode"),
        "remarks": server.text(merged.get("remarks"), 2000),
        "items": server.item_text(merged.get("items"), 4000),
        "repeat_complaint": bool(merged.get("repeat_complaint")),
    }
    if not item["customer_name"]:
        raise ValueError("Customer name is required.")
    if item["serviced_at"] == item["branch"]:
        item["serviced_at"] = ""
    adviser = server.text(merged.get("adviser"), 80)
    current_adviser = current["adviser"] if current else None
    if not (current is not None and adviser == server.text(current_adviser, 80)):
        if adviser and adviser not in server.names_for(server.ADVISERS, item["branch"]):
            raise ValueError("Pick an adviser for this branch.")
        if not adviser:
            raise ValueError("Adviser is required.")
    item["adviser"] = adviser
    technician = server.text(merged.get("technician"), 80)
    current_tech = current["technician"] if current else None
    if not (current is not None and technician == server.text(current_tech, 80)):
        if technician and technician not in server.names_for(server.TECHS, item["branch"]):
            raise ValueError("Pick a technician for this branch.")
    item["technician"] = technician
    if item["service_type"] == "Accident" and not item["claim"]:
        raise ValueError("Accident job cards need a claim type.")
    if item["service_type"] != "Accident":
        item["claim"] = ""
    vas = []
    for name in merged.get("vas") or []:
        cleaned = server.one_of(name, server.VAS_OPTIONS, "VAS")
        if cleaned and cleaned not in vas:
            vas.append(cleaned)
    item["vas"] = vas
    own_id = current["id"] if current else None
    if _is_repeat(connection, item["registration"], item["on_date"], own_id):
        item["repeat_complaint"] = True
    if item["repeat_complaint"] and not item["remarks"]:
        raise ValueError("A remark is required for a repeat complaint.")
    item["bill_amount"] = server.kept_bill_amount(current, item["labour"], item["spares"])
    if item["status"] == "Delivered":
        problems = server.delivery_problems(item)
        if problems:
            raise ValueError("To deliver, fill: " + ", ".join(problems) + ".")
        if current and current["delivered_on"]:
            item["delivered_on"] = _iso(current["delivered_on"])
        else:
            item["delivered_on"] = date.today().isoformat()
    else:
        item["delivered_on"] = None
    return item


def _is_repeat(connection, registration, on_date, own_id):
    current = datetime.strptime(on_date, "%Y-%m-%d").date()
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            "SELECT id, on_date FROM job_cards WHERE registration = %s AND id <> %s",
            (registration, own_id or 0),
        )
        rows = cursor.fetchall()
    for row in rows:
        other = row["on_date"]
        if hasattr(other, "year"):
            other_date = other if not isinstance(other, datetime) else other.date()
        else:
            other_date = datetime.strptime(str(other), "%Y-%m-%d").date()
        if abs((current - other_date).days) <= 14:
            return True
    return False


def _renumber(cursor, branch, on_date):
    cursor.execute(
        """
        UPDATE job_cards AS card
        SET day_serial = ranked.serial
        FROM (
            SELECT id, ROW_NUMBER() OVER (ORDER BY jc_number, id) AS serial
            FROM job_cards
            WHERE branch = %s AND on_date = %s
        ) AS ranked
        WHERE card.id = ranked.id
        """,
        (branch, on_date),
    )


def _write(cursor, item, card_id=None):
    values = (
        item["jc_number"], item["on_date"], item["registration"], item["customer_name"],
        item["model"], item["branch"], item["serviced_at"], item["service_type"],
        item["booking_source"], item["adviser"], item["technician"], item["status"],
        item["final_inspection"], item["claim"], item["bill_number"], item["labour"],
        item["spares"], item["bill_amount"], item["payment_mode"], Json(item["vas"]),
        item["items"], item["remarks"], item["repeat_complaint"], item["delivered_on"],
    )
    if card_id is None:
        cursor.execute(
            """
            INSERT INTO job_cards (
                jc_number, on_date, registration, customer_name, model, branch,
                serviced_at, service_type, booking_source, adviser, technician, status,
                final_inspection, claim, bill_number, labour, spares, bill_amount,
                payment_mode, vas, items, remarks, repeat_complaint, delivered_on
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s
            )
            RETURNING id
            """,
            values,
        )
        return cursor.fetchone()["id"]
    cursor.execute(
        """
        UPDATE job_cards SET
            jc_number = %s, on_date = %s, registration = %s, customer_name = %s,
            model = %s, branch = %s, serviced_at = %s, service_type = %s,
            booking_source = %s, adviser = %s, technician = %s, status = %s,
            final_inspection = %s, claim = %s, bill_number = %s, labour = %s,
            spares = %s, bill_amount = %s, payment_mode = %s, vas = %s, items = %s,
            remarks = %s, repeat_complaint = %s, delivered_on = %s, updated_at = NOW()
        WHERE id = %s
        """,
        values + (card_id,),
    )
    return card_id


def _load(cursor, card_id):
    cursor.execute("SELECT * FROM job_cards WHERE id = %s", (card_id,))
    return cursor.fetchone()


def create_card(payload):
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            item = _clean(connection, payload)
            card_id = _write(cursor, item)
            _renumber(cursor, item["branch"], item["on_date"])
            saved = _load(cursor, card_id)
        connection.commit()
    return as_card(saved)


def update_card(card_id, payload):
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            current = _load(cursor, card_id)
            if current is None:
                return None
            previous = (current["branch"], _iso(current["on_date"]))
            item = _clean(connection, payload, current)
            _write(cursor, item, card_id)
            _renumber(cursor, item["branch"], item["on_date"])
            if previous != (item["branch"], item["on_date"]):
                _renumber(cursor, previous[0], previous[1])
            saved = _load(cursor, card_id)
        connection.commit()
    return as_card(saved)


def fill_cards(cards):
    """Save Bill #, Labour, Spares, Total, VAS, and the two compare dates.

    Items already on the card stay.
    """
    results = []
    updated = 0
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            for card in cards or []:
                jc_text = str(card.get("jc_number") or card.get("job_card") or "")
                key = str(card.get("key") or "")
                try:
                    count = _fill_one(cursor, card)
                except ValueError as error:
                    results.append({"job_card": jc_text, "key": key, "ok": False, "error": str(error)})
                    continue
                updated += count
                results.append({"job_card": jc_text, "key": key, "ok": True, "rows": count})
        connection.commit()
    return {"updated": updated, "results": results}


def as_voucher(row):
    return {
        "id": row["id"],
        "voucher_number": row["voucher_number"],
        "on_date": row["on_date"] or "",
        "branch": row["branch"],
        "voucher_type": row["voucher_type"] or "",
        "party": row["party"] or "",
        "registration": row["registration"] or "",
        "jc_number": row["jc_number"] or "",
        "job_card_row": row["job_card_row"],
        "labour": _money(row["labour"]),
        "spares": _money(row["spares"]),
        "total": _money(row["total"]),
        "ledger_lines": row["ledger_lines"] or "",
        "item_lines": row["item_lines"] or "",
        "status": row["status"] or "",
        "note": row["note"] or "",
        "read_at": row["read_at"] or "",
        "updated_at": _iso_stamp(row["updated_at"]) if row.get("updated_at") is not None else "",
    }


def upsert_vouchers(vouchers):
    """Create or update by Voucher Number + Branch (demo mirror of Baserow 880)."""
    results = []
    updated = 0
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            for raw in vouchers or []:
                number = server.text(
                    (raw or {}).get("Voucher Number") if isinstance(raw, dict) else "",
                    80,
                ) or server.text(
                    (raw or {}).get("voucher_number") if isinstance(raw, dict) else "",
                    80,
                )
                branch = server.text(
                    (raw or {}).get("Branch") if isinstance(raw, dict) else "",
                    80,
                ) or server.text(
                    (raw or {}).get("branch") if isinstance(raw, dict) else "",
                    80,
                )
                key = {"voucher_number": number, "branch": branch}
                try:
                    item = server.clean_voucher_payload(raw)
                    cursor.execute(
                        """
                        SELECT status, note, total FROM tally_vouchers
                        WHERE voucher_number = %s AND branch = %s
                        """,
                        (item["voucher_number"], item["branch"]),
                    )
                    current = cursor.fetchone()
                    if server._keep_ignored(current, item, bool((raw or {}).get("Restore"))):
                        item["status"] = "Ignored"
                        item["note"] = current["note"] or ""
                    cursor.execute(
                        """
                        INSERT INTO tally_vouchers (
                            voucher_number, on_date, branch, voucher_type, party,
                            registration, jc_number, job_card_row, labour, spares,
                            total, ledger_lines, item_lines, status, note, read_at,
                            updated_at
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            NOW()
                        )
                        ON CONFLICT (voucher_number, branch) DO UPDATE SET
                            on_date = EXCLUDED.on_date,
                            voucher_type = EXCLUDED.voucher_type,
                            party = EXCLUDED.party,
                            registration = EXCLUDED.registration,
                            jc_number = EXCLUDED.jc_number,
                            job_card_row = EXCLUDED.job_card_row,
                            labour = EXCLUDED.labour,
                            spares = EXCLUDED.spares,
                            total = EXCLUDED.total,
                            ledger_lines = EXCLUDED.ledger_lines,
                            item_lines = EXCLUDED.item_lines,
                            status = EXCLUDED.status,
                            note = EXCLUDED.note,
                            read_at = EXCLUDED.read_at,
                            updated_at = NOW()
                        """,
                        (
                            item["voucher_number"],
                            item["on_date"],
                            item["branch"],
                            item["voucher_type"],
                            item["party"],
                            item["registration"],
                            item["jc_number"],
                            item["job_card_row"],
                            item["labour"],
                            item["spares"],
                            item["total"],
                            item["ledger_lines"],
                            item["item_lines"],
                            item["status"],
                            item["note"],
                            item["read_at"],
                        ),
                    )
                except ValueError as error:
                    results.append({**key, "ok": False, "error": str(error)})
                    continue
                updated += 1
                results.append(
                    {
                        "ok": True,
                        "voucher_number": item["voucher_number"],
                        "branch": item["branch"],
                    }
                )
        connection.commit()
    return {"updated": updated, "results": results}


def list_vouchers():
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """
                SELECT * FROM tally_vouchers
                ORDER BY on_date DESC, branch, voucher_number, id
                """
            )
            rows = cursor.fetchall()
    vouchers = [as_voucher(row) for row in rows]
    return {"vouchers": vouchers, "total": len(vouchers)}


def _fill_one(cursor, card):
    jc = server.norm_jc(card.get("jc_number") or card.get("job_card"))
    cursor.execute(
        "SELECT id, registration, status FROM job_cards WHERE jc_number = %s",
        (jc,),
    )
    open_rows = server.matching_fill_rows(cursor.fetchall(), card)
    bill = server.text(card.get("bill_number") or card.get("bill"), 40)
    labour = server._amount(card.get("labour"))
    spares = server._amount(card.get("spares"))
    total = server._amount(card.get("total"))
    vas = server._vas_names(card.get("vas"))
    bill_date = server.text(card.get("bill_date"), 80)
    tally_checked = server.text(card.get("tally_checked"), 80)
    for row in open_rows:
        assignments = [
            "bill_number = %s",
            "labour = %s",
            "spares = %s",
            "bill_amount = %s",
            "vas = %s",
            "updated_at = NOW()",
        ]
        values = [bill, labour, spares, total, Json(vas)]
        if bill_date:
            assignments.insert(-1, "bill_date = %s")
            values.append(bill_date)
        if tally_checked:
            assignments.insert(-1, "tally_checked = %s")
            values.append(tally_checked)
        values.append(row["id"])
        cursor.execute(
            f"UPDATE job_cards SET {', '.join(assignments)} WHERE id = %s",
            values,
        )
    return len(open_rows)


def delete_card(card_id):
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            current = _load(cursor, card_id)
            if current is None:
                return False
            if current["status"] == "Delivered":
                raise ValueError("Delivered job cards are locked.")
            cursor.execute("DELETE FROM job_cards WHERE id = %s", (card_id,))
            _renumber(cursor, current["branch"], _iso(current["on_date"]))
        connection.commit()
    return True


def latest_date():
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT MAX(on_date) FROM job_cards")
            found = cursor.fetchone()[0]
    if isinstance(found, datetime):
        return found.date()
    return found


_IDENTITY_FIELDS = (
    "jc_number",
    "on_date",
    "registration",
    "customer_name",
    "model",
    "branch",
    "service_type",
    "booking_source",
    "adviser",
    "technician",
    "final_inspection",
    "repeat_complaint",
)


def _identity_changed(current, card):
    for field in _IDENTITY_FIELDS:
        left = current[field]
        right = card[field]
        if field == "on_date":
            left = _iso(left)
            right = _iso(right) if not isinstance(right, str) else right
        elif field == "repeat_complaint":
            left = bool(left)
            right = bool(right)
        else:
            left = "" if left is None else str(left)
            right = "" if right is None else str(right)
        if left != right:
            return True
    return False


def add_new_cards(cards):
    """Insert new live cards and refresh identity fields on cards already copied.

    Bill Number, Labour, Spares, Total, VAS, Items, Bill Date, and Tally Checked
    stay as they are on the demo card.
    """
    cards = server.unique_live_cards(cards)
    if not cards:
        return {"added": 0, "updated": 0}
    source_ids = [card["source_row_id"] for card in cards]
    added = 0
    updated = 0
    touched = set()
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """
                SELECT id, source_row_id, jc_number, on_date, registration, customer_name,
                       model, branch, service_type, booking_source, adviser, technician,
                       final_inspection, repeat_complaint
                FROM job_cards
                WHERE source_row_id = ANY(%s)
                """,
                (source_ids,),
            )
            existing = {row["source_row_id"]: row for row in cursor.fetchall()}
            to_insert = []
            to_update = []
            for card in cards:
                current = existing.get(card["source_row_id"])
                if current is None:
                    to_insert.append(
                        (
                            card["source_row_id"], card["jc_number"], card["on_date"],
                            card["registration"], card["customer_name"], card["model"],
                            card["branch"], card["service_type"], card["booking_source"],
                            card["adviser"], card["technician"], card["final_inspection"],
                            card["repeat_complaint"],
                        )
                    )
                    continue
                if not _identity_changed(current, card):
                    continue
                to_update.append(
                    (
                        card["jc_number"], card["on_date"], card["registration"],
                        card["customer_name"], card["model"], card["branch"],
                        card["service_type"], card["booking_source"], card["adviser"],
                        card["technician"], card["final_inspection"],
                        card["repeat_complaint"], current["id"],
                    )
                )
                touched.add((current["branch"], _iso(current["on_date"])))
                touched.add((card["branch"], card["on_date"]))
            if to_update:
                execute_batch(
                    cursor,
                    """
                    UPDATE job_cards SET
                        jc_number = %s, on_date = %s, registration = %s, customer_name = %s,
                        model = %s, branch = %s, service_type = %s, booking_source = %s,
                        adviser = %s, technician = %s, final_inspection = %s,
                        repeat_complaint = %s, updated_at = NOW()
                    WHERE id = %s
                    """,
                    to_update,
                    page_size=200,
                )
                updated = len(to_update)
            if to_insert:
                inserted = execute_values(
                    cursor,
                    """
                    INSERT INTO job_cards (
                        source_row_id, jc_number, on_date, registration, customer_name,
                        model, branch, service_type, booking_source, adviser, technician,
                        final_inspection, repeat_complaint, status
                    ) VALUES %s
                    ON CONFLICT (source_row_id) DO NOTHING
                    RETURNING branch, on_date
                    """,
                    to_insert,
                    template="(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Received')",
                    fetch=True,
                )
                added = len(inserted or [])
                for row in inserted or []:
                    touched.add((row["branch"], _iso(row["on_date"])))
            for branch, on_date in touched:
                if branch and on_date:
                    _renumber(cursor, branch, on_date)
        connection.commit()
    return {"added": added, "updated": updated}


def changed_cards(since):
    since = (since or "").strip()
    if len(since) > 40:
        raise ValueError("The update check could not be read.")
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT NOW() AS now")
            now = cursor.fetchone()["now"]
            rows = []
            if since:
                cursor.execute(
                    """
                    SELECT * FROM job_cards
                    WHERE updated_at > %s
                    ORDER BY updated_at, id
                    LIMIT 2001
                    """,
                    (since,),
                )
                rows = cursor.fetchall()
    more = len(rows) > 2000
    return {
        "cards": [as_card(row) for row in rows[:2000]],
        "now": _iso_stamp(now),
        "more": more,
    }


def _iso_stamp(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def read_page(params):
    try:
        size = min(200, max(1, int((params.get("size") or ["200"])[0])))
        page = max(1, int((params.get("page") or ["1"])[0]))
    except ValueError as error:
        raise ValueError("The page request could not be read.") from error
    clauses = []
    args = []
    for key, values in params.items():
        if not values:
            continue
        matched = re.fullmatch(r"filter__field_(\d+)__([a-z_]+)", key)
        if not matched:
            continue
        field_id = int(matched.group(1))
        operator = matched.group(2)
        raw = values[0]
        if field_id == server.DATE_FIELD and operator == "date_equal":
            clauses.append("on_date = %s")
            args.append(raw)
        elif field_id == server.JC_FIELD and operator == "equal":
            try:
                clauses.append("jc_number = %s")
                args.append(server.norm_jc(raw))
            except ValueError:
                clauses.append("1 = 0")
        else:
            clauses.append("1 = 0")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    offset = (page - 1) * size
    with connect() as connection:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(f"SELECT COUNT(*) AS total FROM job_cards {where}", args)
            total = cursor.fetchone()["total"]
            cursor.execute(
                f"""
                SELECT * FROM job_cards
                {where}
                ORDER BY on_date DESC, branch, day_serial, id
                LIMIT %s OFFSET %s
                """,
                args + [size, offset],
            )
            rows = [as_card(row) for row in cursor.fetchall()]
    return {"total": total, "page": page, "size": size, "rows": rows}
