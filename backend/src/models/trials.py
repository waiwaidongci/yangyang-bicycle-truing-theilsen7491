"""PostgreSQL access for the paired spoke-cap trial workflow."""

from uuid import uuid4

from psycopg.types.json import Jsonb

TRIAL_SUMMARY = (
    "id, name, source_run_id, dataset_id, seed, missing_hours_low, missing_hours_high, "
    "state, created_by, created_at, updated_at"
)


def insert_trial(conn, *, name, source_run_id, dataset_id, seed,
                 missing_low_hours, missing_high_hours, design, actor_id):
    return conn.execute(
        f"""INSERT INTO trials
            (id, name, source_run_id, dataset_id, seed, missing_hours_low,
             missing_hours_high, design, state, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s)
            ON CONFLICT(name) DO NOTHING
            RETURNING {TRIAL_SUMMARY}""",
        (uuid4(), name, source_run_id, dataset_id, seed,
         missing_low_hours, missing_high_hours, Jsonb(design), actor_id),
    ).fetchone()


def get_by_name(conn, name):
    return conn.execute(f"SELECT {TRIAL_SUMMARY} FROM trials WHERE name=%s", (name,)).fetchone()


def retrieve(conn, trial_id, lock=False):
    statement = "SELECT * FROM trials WHERE id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (trial_id,)).fetchone()


def latest(conn, limit, offset):
    return conn.execute(
        f"SELECT {TRIAL_SUMMARY} FROM trials ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def save_report_and_state(conn, trial_id, report, state):
    return conn.execute(
        "UPDATE trials SET report=%s, state=%s, updated_at=now() WHERE id=%s RETURNING id, state",
        (Jsonb(report), state, trial_id),
    ).fetchone()


def insert_rims(conn, trial_id, rows, out_of_range_by_rim):
    params = [
        (trial_id, row["rim_id"], row["pair_id"], row["bench_kind"],
         row["estimate_minutes"], row["lottery_side"], row["assigned_method"],
         row["assigned_method"], bool(out_of_range_by_rim.get(row["rim_id"], False)))
        for row in rows
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO trial_rims
               (trial_id, rim_id, pair_id, bench_kind, estimate_minutes, lottery_side,
                assigned_method, actual_method, switched, out_of_range)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,false,%s)""",
            params,
        )


def list_rims(conn, trial_id):
    return conn.execute(
        "SELECT * FROM trial_rims WHERE trial_id=%s ORDER BY pair_id, id", (trial_id,)
    ).fetchall()


def get_rim(conn, trial_id, rim_id):
    return conn.execute(
        "SELECT * FROM trial_rims WHERE trial_id=%s AND rim_id=%s", (trial_id, rim_id)
    ).fetchone()


def update_rim_actual(conn, trial_id, rim_id, actual_method, switched):
    conn.execute(
        "UPDATE trial_rims SET actual_method=%s, switched=%s WHERE trial_id=%s AND rim_id=%s",
        (actual_method, switched, trial_id, rim_id),
    )


def insert_switch(conn, *, trial_id, rim_id, from_method, to_method, at, note, actor_id):
    return conn.execute(
        """INSERT INTO trial_switch_events
           (trial_id, rim_id, from_method, to_method, at, note, actor_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (trial_id, rim_id, from_method, to_method, at, note or "", actor_id),
    ).fetchone()


def list_switches(conn, trial_id):
    return conn.execute(
        "SELECT * FROM trial_switch_events WHERE trial_id=%s ORDER BY id", (trial_id,)
    ).fetchall()


def latest_minutes_map(conn, trial_id):
    rows = conn.execute(
        """SELECT DISTINCT ON (rim_id) rim_id, minutes, kind, recorded_at
           FROM trial_work_entries WHERE trial_id=%s
           ORDER BY rim_id, id DESC""",
        (trial_id,),
    ).fetchall()
    return {row["rim_id"]: float(row["minutes"]) for row in rows}


def current_entry(conn, trial_id, rim_id):
    return conn.execute(
        """SELECT * FROM trial_work_entries WHERE trial_id=%s AND rim_id=%s
           ORDER BY id DESC LIMIT 1""",
        (trial_id, rim_id),
    ).fetchone()


def insert_work_entry(conn, *, trial_id, rim_id, kind, minutes, previous_minutes, note, actor_id):
    return conn.execute(
        """INSERT INTO trial_work_entries
           (trial_id, rim_id, kind, minutes, previous_minutes, note, actor_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id, recorded_at""",
        (trial_id, rim_id, kind, minutes, previous_minutes, note or "", actor_id),
    ).fetchone()


def list_work_entries(conn, trial_id):
    return conn.execute(
        "SELECT * FROM trial_work_entries WHERE trial_id=%s ORDER BY id", (trial_id,)
    ).fetchall()


def insert_permission_event(conn, *, trial_id, event_type, at, reason, ref):
    return conn.execute(
        """INSERT INTO trial_permission_events (trial_id, type, at, reason, ref)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (trial_id, type, at, ref) DO NOTHING
           RETURNING id""",
        (trial_id, event_type, at, reason, ref),
    ).fetchone()


def list_permission_events(conn, trial_id):
    return conn.execute(
        "SELECT * FROM trial_permission_events WHERE trial_id=%s ORDER BY at, id",
        (trial_id,),
    ).fetchall()


def order_count(conn, trial_id):
    return conn.execute(
        "SELECT count(*) AS n FROM trial_orders WHERE trial_id=%s", (trial_id,)
    ).fetchone()["n"]


def insert_order(conn, order):
    conn.execute(
        """INSERT INTO trial_orders
           (id, trial_id, order_no, pair_id, rim_id, assigned_method, status,
            issued_at, claimed_at, started_at, offline, reconciled_at, reconciliation,
            review_decision, review_note, reviewed_by, reviewed_at, created_by)
           VALUES (%s,%s,%s,%s,%s,'new',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (uuid4(), order["trial_id"], order["order_no"], order["pair_id"], order["rim_id"],
         order["status"], order["issued_at"], order.get("claimed_at"),
         order.get("started_at"), order.get("offline", False),
         order.get("reconciled_at"), order.get("reconciliation"),
         order.get("review_decision"), order.get("review_note"),
         order.get("reviewed_by"), order.get("reviewed_at"), order.get("created_by")),
    )


def get_order_by_no(conn, order_no):
    return conn.execute("SELECT * FROM trial_orders WHERE order_no=%s", (order_no,)).fetchone()


def list_orders(conn, trial_id):
    return conn.execute(
        "SELECT * FROM trial_orders WHERE trial_id=%s ORDER BY issued_at, order_no", (trial_id,)
    ).fetchall()


def save_order(conn, order):
    conn.execute(
        """UPDATE trial_orders SET
             status=%(status)s, claimed_at=%(claimed_at)s, started_at=%(started_at)s,
             offline=%(offline)s, reconciled_at=%(reconciled_at)s,
             reconciliation=%(reconciliation)s, review_decision=%(review_decision)s,
             review_note=%(review_note)s, reviewed_by=%(reviewed_by)s,
             reviewed_at=%(reviewed_at)s
           WHERE order_no=%(order_no)s""",
        order,
    )
