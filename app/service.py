"""Work-order domain service: create, claim, report, re-plan.

State machine
=============

``running``
    The current plan is feasible and no claim is open.  ``/claim`` may hand out
    the first unfinished pass of the current plan.

``claimed``
    Exactly one pass of the current plan is checked out.  A new claim is
    rejected until that pass is reported.  The threading was consumed at claim
    time (领出即扣一次穿线机会).

``stopped``
    The current plan is infeasible (or a re-plan found no solution).  The
    machine must stop; the order cannot be claimed any more.

``finished``
    Every broken interval has been struck off.  No further claims are possible.

Claiming
--------

Only the **first** unfinished pass of the current list may be claimed.  Claiming
consumes one threading immediately and returns a receipt (``claim_id``) plus the
pass instructions.  A second claim while one is open returns ``409``.  An
optional ``request_id`` makes the claim idempotent: replaying the same key
returns the original claim without consuming another threading.

Reporting
---------

A report references a ``claim_id``:

* ``completed=true`` -- the whole passage was walked and the tail locked.  Its
  broken intervals are struck off, the claim closes, and the order returns to
  ``running`` (or ``finished`` when nothing is left).
* ``completed=false`` -- the machine stopped mid-pass; the breaks are **kept**
  (脱线照旧), the claim closes, the consumed threading stays consumed, and the
  remaining intervals are re-planned against the remaining threading budget.
  If the re-plan is infeasible the new plan says so and the order stops (重排
  无解也照收报工).  A report always succeeds and returns a receipt.

Report idempotency: replaying a report for the same ``claim_id`` returns the
original stored receipt and never re-plans or re-consumes budget (报工重送沿用
原回执).  Superseded plan versions are closed; a claim referencing one cannot be
used to claim again (旧清单不能再领).

Needle quota
------------

A needle is registered once (``needle_no`` globally unique) with its
``walkable_needles`` allowance; the latest registration is the current needle.
Claiming reserves the whole pass width (both lock endpoints counted) against the
current needle, in the same ``BEGIN IMMEDIATE`` transaction, so concurrent claims
across orders can never over-reserve; an insufficient balance rolls the whole
claim back (the threading is not consumed either).  The claim freezes the
needle number, so a late report after a needle swap or a restart settles
against the original needle.  Completing charges the full pass; a stop report
requires ``walked_needles`` in ``0..width``, charges what was walked and refunds
the rest to the original needle -- even when the re-plan is infeasible.  Claims
made before the feature (no needle attached) report exactly as before.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from . import db
from .model import (
    Interval,
    Outcome,
    PlanningError,
    Segment,
    solve_item,
)
from .schemas import NeedleIn

STATUS_RUNNING = "running"
STATUS_CLAIMED = "claimed"
STATUS_STOPPED = "stopped"
STATUS_FINISHED = "finished"

PASS_PENDING = "pending"
PASS_CLAIMED = "claimed"
PASS_REPAIRED = "repaired"

STOP_NOTE_INCOMPLETE = "未收尾：机器已停机，脱线照旧，按剩余穿线次数重排"


class ServiceError(Exception):
    """A domain error carrying an HTTP status code and a stable code."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex


# --------------------------------------------------------------------- create


def _build_segments(payload_segments: list[Any]) -> list[Segment]:
    return [
        Segment(
            item.name,
            item.length,
            tuple(Interval(iv.left, iv.right) for iv in item.broken_intervals),
            None if item.lock_needles is None else tuple(item.lock_needles),
        )
        for item in payload_segments
    ]


def create_order(payload) -> dict:
    """Persist a new order and produce its initial plan."""

    try:
        segments = _build_segments(payload.segments)
        outcome = solve_item(segments, payload.remaining_threadings,
                             payload.max_needles_per_pass)
    except PlanningError as exc:
        raise ServiceError(422, "invalid_order", str(exc)) from exc

    version = _make_version(1, outcome)
    total_intervals = sum(len(s.intervals) for s in segments)
    total_broken = sum(iv.length for s in segments for iv in s.intervals)

    if outcome.plan is not None and outcome.plan.pass_count == 0:
        status, stopped = STATUS_FINISHED, False
    elif outcome.plan is not None:
        status, stopped = STATUS_RUNNING, False
    else:
        status, stopped = STATUS_STOPPED, True

    order_id = _new_id()
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO orders (id, piece_code, status, machine_stopped,
                   remaining_threadings, initial_threadings, max_needles_per_pass,
                   current_plan_version, stop_notice, initial_interval_count,
                   initial_broken_needles, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_id, payload.piece_code, status, int(stopped),
             payload.remaining_threadings, payload.remaining_threadings,
             payload.max_needles_per_pass, 1, version["notice"], total_intervals,
             total_broken, _now(), _now()),
        )
        for seq, seg in enumerate(segments, start=1):
            conn.execute(
                """INSERT INTO segments (order_id, seq, name, length, lock_needles,
                       initial_intervals, intervals) VALUES (?,?,?,?,?,?,?)""",
                (order_id, seq, seg.name, seg.length,
                 None if seg.lock_needles is None else db.dumps(list(seg.lock_needles)),
                 db.dumps([iv.as_list() for iv in seg.intervals]),
                 db.dumps([iv.as_list() for iv in seg.intervals])),
            )
        _insert_plan(conn, order_id, version)
        _log(conn, order_id, "created", {"plan_version": 1, "feasible": version["feasible"]})
        if stopped:
            _log(conn, order_id, "stopped", {"reason": outcome.reason, "plan_version": 1})

    return get_order(order_id)


def _make_version(version: int, outcome: Outcome) -> dict:
    if outcome.plan is not None:
        plan = outcome.plan
        return {
            "version": version,
            "feasible": True,
            "reason": None,
            "notice": None,
            "total_good": plan.total_good,
            "pass_count": plan.pass_count,
            "passes": [
                {"segment": p.segment, "start": p.start, "end": p.end,
                 "covered": [iv.as_list() for iv in p.covered], "good": p.good_cost,
                 "status": PASS_PENDING}
                for p in plan.passes
            ],
        }
    return {
        "version": version,
        "feasible": False,
        "reason": outcome.reason,
        "notice": outcome.message,
        "total_good": None,
        "pass_count": 0,
        "passes": [],
    }


def _insert_plan(conn, order_id: str, version: dict) -> None:
    payload = {
        "feasible": version["feasible"],
        "reason": version["reason"],
        "notice": version["notice"],
        "total_good": version["total_good"],
        "pass_count": version["pass_count"],
        "passes": version["passes"],
    }
    conn.execute(
        """INSERT INTO plans (order_id, version, feasible, reason, notice, total_good,
               pass_count, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (order_id, version["version"], int(version["feasible"]), version["reason"],
         version["notice"], version["total_good"], version["pass_count"],
         db.dumps(payload), _now()),
    )


# ----------------------------------------------------------------------- read


def _read_order(conn, order_id: str) -> dict:
    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "order_not_found", f"工单 {order_id} 不存在")
    return dict(row)


def _read_segments(conn, order_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM segments WHERE order_id=? ORDER BY seq", (order_id,)
    ).fetchall()
    segments = []
    for row in rows:
        r = dict(row)
        r["initial_intervals"] = db.loads(r["initial_intervals"])
        r["intervals"] = db.loads(r["intervals"])
        r["lock_needles"] = db.loads(r["lock_needles"])
        segments.append(r)
    return segments


def _read_plans(conn, order_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM plans WHERE order_id=? ORDER BY version", (order_id,)
    ).fetchall()]


def _read_claims(conn, order_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM claims WHERE order_id=? ORDER BY id", (order_id,)
    ).fetchall()]


def get_order(order_id: str) -> dict:
    with db.reader() as conn:
        return _serialize_order(conn, order_id)


def list_orders() -> list[dict]:
    with db.reader() as conn:
        rows = conn.execute("SELECT id FROM orders ORDER BY created_at DESC, id").fetchall()
        return [_serialize_order(conn, r["id"]) for r in rows]


def _serialize_order(conn, order_id: str) -> dict:
    order = _read_order(conn, order_id)
    segments = _read_segments(conn, order_id)
    plans = _read_plans(conn, order_id)
    claims = _read_claims(conn, order_id)
    current = next((p for p in plans if p["version"] == order["current_plan_version"]), None)
    if current is None:
        raise ServiceError(500, "plan_missing", "工单当前清单缺失")

    payload = db.loads(current["payload"])
    open_claim = next((c for c in claims if c["reported_at"] is None), None)
    remaining = order["remaining_threadings"]

    plan_out = {
        "version": current["version"],
        "feasible": bool(current["feasible"]),
        "reason": current["reason"],
        "stop_notice": current["notice"],
        "total_good_needles_resewn": current["total_good"],
        "pass_count": current["pass_count"],
        "passes": [
            {
                "seq": i,
                "segment": p["segment"],
                "start": p["start"],
                "end": p["end"],
                "needles_sewn": p["end"] - p["start"] + 1,
                "broken_needles": sum(b - a + 1 for a, b in p["covered"]),
                "good_needles_resewn": p["good"],
                "covered_broken_intervals": p["covered"],
                "status": p["status"],
            }
            for i, p in enumerate(payload["passes"], start=1)
        ],
    }

    return {
        "id": order["id"],
        "piece_code": order["piece_code"],
        "status": order["status"],
        "machine_stopped": bool(order["machine_stopped"]),
        "remaining_threadings": remaining,
        "max_needles_per_pass": order["max_needles_per_pass"],
        "stop_notice": order["stop_notice"],
        "plan": plan_out,
        "segments": [
            {
                "name": s["name"],
                "length": s["length"],
                "lock_needles": s["lock_needles"] if s["lock_needles"] is not None
                else [g for g in range(1, s["length"] + 1)
                      if not _inside_any(g, s["initial_intervals"])],
                "broken_intervals": s["initial_intervals"],
                "pending_intervals": s["intervals"],
                "repaired_intervals": [
                    iv for iv in s["initial_intervals"]
                    if not any(iv[0] <= r[0] <= r[1] <= iv[1] for r in s["intervals"])
                ],
            }
            for s in segments
        ],
        "progress": {
            "initial_intervals": order["initial_interval_count"],
            "repaired_intervals": order["initial_interval_count"]
            - sum(len(s["intervals"]) for s in segments),
            "pending_intervals": sum(len(s["intervals"]) for s in segments),
            "initial_broken_needles": order["initial_broken_needles"],
            "threadings_consumed": order["initial_threadings"] - remaining,
        },
        "open_claim": None if open_claim is None else _claim_dict(open_claim),
        "created_at": order["created_at"],
        "updated_at": order["updated_at"],
    }


def _inside_any(pos: int, intervals: list[list[int]]) -> bool:
    return any(a <= pos <= b for a, b in intervals)


def _claim_dict(claim: dict) -> dict:
    return {
        "claim_id": claim["id"],
        "plan_version": claim["plan_version"],
        "pass_seq": claim["pass_seq"],
        "pass": db.loads(claim["pass_payload"]),
        "threading_consumed": claim["threading_consumed"],
        "remaining_after": claim["remaining_after"],
        "needle_no": claim.get("needle_no"),
        "reserved_needles": claim.get("reserved_needles"),
        "created_at": claim["created_at"],
        "reported_at": claim["reported_at"],
        "report_completed": None if claim["report_completed"] is None
        else bool(claim["report_completed"]),
    }


# ---------------------------------------------------------------------- claim


def claim_first_pass(order_id: str, request_id: str | None = None) -> dict:
    with db.transaction() as conn:
        order = _read_order(conn, order_id)
        claims = _read_claims(conn, order_id)

        if request_id is not None:
            existing = next((c for c in claims if c["request_id"] == request_id), None)
            if existing is not None:
                return _claim_response(order, existing, reused=True)

        if order["status"] == STATUS_STOPPED:
            raise ServiceError(409, "stopped", "工单已停工，不能领取，请查看停工提示")
        if order["status"] == STATUS_FINISHED:
            raise ServiceError(409, "finished", "工单已全部补齐，没有可领取的工段")
        open_claim = next((c for c in claims if c["reported_at"] is None), None)
        if open_claim is not None:
            raise ServiceError(
                409, "claim_open",
                f"已领出工段（领取记录 {open_claim['id']}）尚未报工，报工后才能再领",
            )
        if order["remaining_threadings"] <= 0:
            raise ServiceError(409, "no_threading", "剩余穿线次数为 0，无法再领工")

        plans = _read_plans(conn, order_id)
        current = next((p for p in plans if p["version"] == order["current_plan_version"]), None)
        if current is None or not current["feasible"]:
            raise ServiceError(409, "no_plan", "当前清单无解，不能领工")

        payload = db.loads(current["payload"])
        pass_index = next(
            (i for i, p in enumerate(payload["passes"]) if p["status"] == PASS_PENDING), None
        )
        if pass_index is None:
            raise ServiceError(409, "no_pending", "当前清单没有待补工段")
        claimed = payload["passes"][pass_index]
        claimed["status"] = PASS_CLAIMED
        conn.execute("UPDATE plans SET payload=? WHERE order_id=? AND version=?",
                     (db.dumps(payload), order_id, current["version"]))
        plan_version = current["version"]

        threading_no = order["initial_threadings"] - order["remaining_threadings"] + 1
        remaining_after = order["remaining_threadings"] - 1
        conn.execute(
            "UPDATE orders SET remaining_threadings=?, status=?, updated_at=? WHERE id=?",
            (remaining_after, STATUS_CLAIMED, _now(), order_id),
        )

        pass_payload = {
            "seq": pass_index + 1,
            "segment": claimed["segment"],
            "start": claimed["start"],
            "end": claimed["end"],
            "needles_sewn": claimed["end"] - claimed["start"] + 1,
            "broken_needles": sum(b - a + 1 for a, b in claimed["covered"]),
            "good_needles_resewn": claimed["good"],
            "covered_broken_intervals": claimed["covered"],
        }
        width = pass_payload["needles_sewn"]

        # 领段按首尾都算的整段针数占用当前针额度；额度检查与写入在同一个
        # BEGIN IMMEDIATE 事务里，跨工单并发领段也不会超额。余额不足时抛出
        # 异常，整个事务回滚（本笔领段与已扣的穿线次数一并退回）。没有登记过
        # 针时沿用旧行为，领段不挂针。
        needle = _current_needle(conn)
        if needle is not None:
            _check_needle_quota(conn, needle, width)

        cursor = conn.execute(
            """INSERT INTO claims (order_id, plan_version, pass_seq, pass_payload,
                   request_id, threading_consumed, remaining_after, created_at,
                   needle_no, reserved_needles)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (order_id, plan_version, pass_index + 1, db.dumps(pass_payload),
             request_id, 1, remaining_after, _now(),
             needle["needle_no"] if needle is not None else None,
             width if needle is not None else None),
        )
        claim_id = cursor.lastrowid
        _log(conn, order_id, "claimed", {"claim_id": claim_id,
                                         "plan_version": plan_version,
                                         "pass_seq": pass_index + 1,
                                         "threading_no": threading_no,
                                         "needle_no": needle["needle_no"]
                                         if needle is not None else None,
                                         "reserved_needles": width
                                         if needle is not None else None})
        order_after = _read_order(conn, order_id)
        row = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
        return _claim_response(order_after, dict(row), reused=False)


# -------------------------------------------------------------------- needles


def _read_needles(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM needles ORDER BY created_at, needle_no"
    ).fetchall()]


def _current_needle(conn) -> dict | None:
    return next((n for n in _read_needles(conn) if n["is_current"]), None)


def _needle_reserved_total(conn, needle_no: str) -> int:
    row = conn.execute(
        """SELECT COALESCE(SUM(reserved_needles), 0) AS total FROM claims
           WHERE needle_no=? AND reported_at IS NULL""",
        (needle_no,),
    ).fetchone()
    return int(row["total"])


def _needle_used_total(conn, needle_no: str) -> int:
    row = conn.execute(
        """SELECT COALESCE(SUM(charged_needles), 0) AS total FROM claims
           WHERE needle_no=? AND reported_at IS NOT NULL""",
        (needle_no,),
    ).fetchone()
    return int(row["total"])


def _needle_refunded_total(conn, needle_no: str) -> int:
    row = conn.execute(
        """SELECT COALESCE(SUM(needle_refunded), 0) AS total FROM claims
           WHERE needle_no=? AND reported_at IS NOT NULL""",
        (needle_no,),
    ).fetchone()
    return int(row["total"])


def _needle_view(conn, needle: dict) -> dict:
    used = _needle_used_total(conn, needle["needle_no"])
    refunded = _needle_refunded_total(conn, needle["needle_no"])
    reserved = _needle_reserved_total(conn, needle["needle_no"])
    return {
        "needle_no": needle["needle_no"],
        "walkable_needles": needle["walkable_needles"],
        "reserved_needles": reserved,
        "used_needles": used,
        "refunded_needles": refunded,
        "balance": needle["walkable_needles"] - reserved - used,
        "is_current": bool(needle["is_current"]),
        "created_at": needle["created_at"],
    }


def register_needle(payload: NeedleIn) -> dict:
    """登记一根新针；新针登记后即成为领段时占额度的当前针。

    针号全局唯一，只能登记一次；重复登记返回 409，不改变当前针。
    """

    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM needles WHERE needle_no=?", (payload.needle_no,)
        ).fetchone()
        if existing is not None:
            raise ServiceError(409, "needle_exists",
                               f"针号 {payload.needle_no} 已登记过，不能重复登记")
        conn.execute("UPDATE needles SET is_current=0")
        conn.execute(
            "INSERT INTO needles (needle_no, walkable_needles, is_current, created_at) "
            "VALUES (?,?,?,?)",
            (payload.needle_no, payload.walkable_needles, 1, _now()),
        )
    return get_needle(payload.needle_no)


def get_needle(needle_no: str) -> dict:
    with db.reader() as conn:
        row = conn.execute(
            "SELECT * FROM needles WHERE needle_no=?", (needle_no,)
        ).fetchone()
        if row is None:
            raise ServiceError(404, "needle_not_found", f"针号 {needle_no} 未登记")
        return _needle_view(conn, dict(row))


def list_needles() -> list[dict]:
    with db.reader() as conn:
        return [_needle_view(conn, n) for n in _read_needles(conn)]


def _check_needle_quota(conn, needle: dict, needed: int) -> None:
    """余额不足时抛出 409；尚未写入任何东西，调用方事务整笔回滚。"""

    reserved = _needle_reserved_total(conn, needle["needle_no"])
    used = _needle_used_total(conn, needle["needle_no"])
    available = needle["walkable_needles"] - reserved - used
    if available < needed:
        raise ServiceError(
            409, "needle_quota",
            f"当前针 {needle['needle_no']} 余额不足：可用 {available} 针，"
            f"本次领段需 {needed} 针，本次领段已退回",
        )


def _claim_response(order: dict, claim: dict, reused: bool) -> dict:
    needle_no = claim.get("needle_no")
    balance = None
    if needle_no is not None:
        with db.reader() as conn:
            row = conn.execute(
                "SELECT * FROM needles WHERE needle_no=?", (needle_no,)
            ).fetchone()
            if row is not None:
                # 余额已把本次领取的占用算在内，即这次领段之后还剩多少可用。
                balance = _needle_view(conn, dict(row))["balance"]
    return {
        "claim_id": claim["id"],
        "order_id": order["id"],
        "plan_version": claim["plan_version"],
        "pass": db.loads(claim["pass_payload"]),
        "threading_consumed": claim["threading_consumed"],
        "remaining_threadings": order["remaining_threadings"],
        "needle_no": needle_no,
        "reserved_needles": claim.get("reserved_needles"),
        "needle_balance_after": balance,
        "reused": reused,
    }


# --------------------------------------------------------------------- report


def report_pass(order_id: str, claim_id: int, completed: bool,
                walked_needles: int | None = None,
                request_id: str | None = None) -> dict:
    with db.transaction() as conn:
        order = _read_order(conn, order_id)
        row = conn.execute(
            "SELECT * FROM claims WHERE id=? AND order_id=?", (claim_id, order_id)
        ).fetchone()
        if row is None:
            raise ServiceError(404, "claim_not_found", f"领取记录 {claim_id} 不存在")
        claim = dict(row)

        if claim["reported_at"] is not None:
            # Replay: return the original receipt untouched.
            return _stored_receipt(claim)

        plans = _read_plans(conn, order_id)
        claim_plan = next((p for p in plans if p["version"] == claim["plan_version"]), None)
        if claim_plan is None:
            raise ServiceError(500, "plan_missing", "领取记录对应的清单版本缺失")
        claim_payload = db.loads(claim_plan["payload"])
        pass_index = claim["pass_seq"] - 1
        if not 0 <= pass_index < len(claim_payload["passes"]):
            raise ServiceError(500, "claim_corrupt", "领取记录对应的工段不存在")
        claimed_pass = claim_payload["passes"][pass_index]
        width = claimed_pass["end"] - claimed_pass["start"] + 1

        # 停机报工必须填实走针数，范围 0..整段针数；完工按全段扣账。
        # 填错（含完工却少填）整笔退回：不关单、不重排、不改额度。本来就无解的
        # 停工单没有可领工段，不再要求填针数。
        if completed:
            if walked_needles is not None and walked_needles != width:
                raise ServiceError(
                    422, "walked_needles_invalid",
                    f"完工报工必须走完整段 {width} 针，填报 {walked_needles} 针，本次报工已退回",
                )
            walked_needles = width
        elif walked_needles is None:
            if claim.get("needle_no") is not None:
                raise ServiceError(
                    422, "walked_needles_invalid",
                    f"停机报工必须填写实走针数（0 到 {width} 针），本次报工已退回",
                )
            # 启用换针额度前领出的段：沿用旧报工口径，不涉及针额度。
            walked_needles = 0
        elif not 0 <= walked_needles <= width:
            raise ServiceError(
                422, "walked_needles_invalid",
                f"停机报工实走针数必须在 0 到 {width} 针之间，填报 {walked_needles} 针，本次报工已退回",
            )

        charged = width if completed else walked_needles
        refunded = 0 if completed else width - walked_needles
        if claim.get("needle_no") is None:
            # 启用前领出的段不挂针，针额度不扣不退，只照旧报工。
            charged = 0
            refunded = 0
        needle_balance_after = None

        replan_info = None
        if completed:
            _apply_completion(conn, order_id, claim, claimed_pass)
            notice = None
        else:
            replan_info = _apply_incomplete(conn, order_id, claim, claimed_pass,
                                            walked_needles)
            notice = replan_info["notice"]

        # 按原针结账：扣实际走针数，未走的针数退回领段时的那根针（重排无解
        # 也照退）。没有挂针的旧领取记录不涉及针额度。
        if claim.get("needle_no") is not None:
            needle_balance_after = _settle_needle(
                conn, claim["needle_no"], refunded
            )

        order_after = _read_order(conn, order_id)
        receipt = {
            "claim_id": claim_id,
            "completed": completed,
            "plan_version": claim["plan_version"],
            "pass_seq": claim["pass_seq"],
            "needle_no": claim.get("needle_no"),
            "needle_reserved": claim.get("reserved_needles"),
            "walked_needles": walked_needles,
            "charged_needles": charged,
            "needle_refunded": refunded,
            "needle_balance_after": needle_balance_after,
            "struck_off_intervals": [list(iv) for iv in claimed_pass["covered"]]
            if completed else [],
            "breaks_kept": not completed,
            "remaining_threadings": order_after["remaining_threadings"],
            "order_status": order_after["status"],
            "machine_stopped": bool(order_after["machine_stopped"]),
            "stop_notice": notice,
            "replanned": replan_info,
            "reused": False,
        }
        conn.execute(
            """UPDATE claims SET reported_at=?, report_request_id=?, report_completed=?,
                   walked_needles=?, charged_needles=?, needle_refunded=?,
                   needle_balance_after=?, receipt=? WHERE id=?""",
            (_now(), request_id, int(completed), walked_needles, charged, refunded,
             needle_balance_after, db.dumps(receipt), claim_id),
        )
        return receipt


def _settle_needle(conn, needle_no: str, refunded: int) -> int | None:
    """按原针结账后的余额：本笔占用释放、实走扣账、未走退回。

    余额由 ``needles`` 与 ``claims`` 两张表实时算出，因此这里只读不写；
    本笔领取记录尚在事务里未标记报工，故该行仍算在 ``reserved`` 里。
    结账后 ``reserved`` 减少 ``reserved_needles``、``used`` 增加 ``charged``，
    净变化为 ``refunded - reserved_needles``，故当前余额加回占用、再退回差额
    即为结账后余额（``refunded = reserved_needles - charged``）。
    """

    row = conn.execute("SELECT * FROM needles WHERE needle_no=?", (needle_no,)).fetchone()
    if row is None:
        return None
    return _needle_view(conn, dict(row))["balance"] + refunded


def _stored_receipt(claim: dict) -> dict:
    receipt = dict(db.loads(claim["receipt"]) or {})
    receipt["reused"] = True
    return receipt


def _subtract(interval: list[int], cut: list[int]) -> list[list[int]]:
    left, right = interval
    a, b = cut
    if b < left or a > right:
        return [[left, right]]
    if a <= left and b >= right:
        return []
    if a <= left:
        return [[b + 1, right]]
    if b >= right:
        return [[left, a - 1]]
    return [[left, a - 1], [b + 1, right]]


def _strike_off(segments: list[dict], covered: list[list[int]]) -> None:
    for seg in segments:
        remaining: list[list[int]] = []
        for iv in seg["intervals"]:
            pieces = [iv]
            for cut in covered:
                pieces = [p for piece in pieces for p in _subtract(piece, cut)]
            remaining.extend(pieces)
        seg["intervals"] = sorted(remaining)


def _apply_completion(conn, order_id: str, claim: dict, claimed_pass: dict) -> None:
    segments = _read_segments(conn, order_id)
    _strike_off(segments, claimed_pass["covered"])
    for seg in segments:
        conn.execute("UPDATE segments SET intervals=? WHERE order_id=? AND seq=?",
                     (db.dumps(seg["intervals"]), order_id, seg["seq"]))
    _set_pass_status(conn, order_id, claim["plan_version"], claim["pass_seq"], PASS_REPAIRED)

    pending = sum(len(s["intervals"]) for s in segments)
    if pending == 0:
        conn.execute(
            "UPDATE orders SET status=?, machine_stopped=0, updated_at=? WHERE id=?",
            (STATUS_FINISHED, _now(), order_id),
        )
        _close_plan(conn, order_id, claim["plan_version"])
        _log(conn, order_id, "finished", {"claim_id": claim["id"],
                                          "plan_version": claim["plan_version"]})
    else:
        conn.execute(
            "UPDATE orders SET status=?, machine_stopped=0, updated_at=? WHERE id=?",
            (STATUS_RUNNING, _now(), order_id),
        )
    _log(conn, order_id, "reported_complete",
         {"claim_id": claim["id"], "struck_off": claimed_pass["covered"]})


def _apply_incomplete(conn, order_id: str, claim: dict, claimed_pass: dict,
                      walked_needles: int = 0) -> dict:
    """机器停机、脱线照旧，按剩余穿线次数重排。

    重排只受剩余穿线次数约束，不受针额度约束：停机重排期间其他工单仍可用当时
    已可用的针额度领段。实走针数只进流水，结账见 ``report_pass``。
    """

    _set_pass_status(conn, order_id, claim["plan_version"], claim["pass_seq"], PASS_PENDING)
    _close_plan(conn, order_id, claim["plan_version"])
    _log(conn, order_id, "reported_incomplete",
         {"claim_id": claim["id"], "needle_no": claim.get("needle_no"),
          "walked_needles": walked_needles})
    return _replan(conn, order_id)


def _set_pass_status(conn, order_id: str, version: int, pass_seq: int, status: str) -> None:
    row = conn.execute("SELECT payload FROM plans WHERE order_id=? AND version=?",
                       (order_id, version)).fetchone()
    if row is None:
        return
    payload = db.loads(row["payload"])
    idx = pass_seq - 1
    if 0 <= idx < len(payload["passes"]):
        payload["passes"][idx]["status"] = status
        conn.execute("UPDATE plans SET payload=? WHERE order_id=? AND version=?",
                     (db.dumps(payload), order_id, version))


def _close_plan(conn, order_id: str, version: int) -> None:
    conn.execute(
        "UPDATE plans SET closed_at=? WHERE order_id=? AND version=? AND closed_at IS NULL",
        (_now(), order_id, version),
    )


# --------------------------------------------------------------------- re-plan


def _replan(conn, order_id: str) -> dict:
    order = _read_order(conn, order_id)
    rows = _read_segments(conn, order_id)
    segments = _segments_from_rows(rows)
    next_version = max((p["version"] for p in _read_plans(conn, order_id)), default=0) + 1

    outcome = solve_item(segments, order["remaining_threadings"],
                         order["max_needles_per_pass"])
    version = _make_version(next_version, outcome)
    _insert_plan(conn, order_id, version)

    stopped = outcome.plan is None
    status = STATUS_STOPPED if stopped else STATUS_RUNNING
    conn.execute(
        """UPDATE orders SET current_plan_version=?, status=?, machine_stopped=?,
               stop_notice=?, updated_at=? WHERE id=?""",
        (next_version, status, int(stopped), version["notice"], _now(), order_id),
    )
    _log(conn, order_id, "replanned",
         {"plan_version": next_version, "feasible": version["feasible"],
          "reason": outcome.reason,
          "remaining_threadings": order["remaining_threadings"]})
    if stopped:
        _log(conn, order_id, "stopped", {"reason": outcome.reason,
                                          "plan_version": next_version})
    return {
        "plan_version": next_version,
        "feasible": version["feasible"],
        "reason": outcome.reason,
        "notice": version["notice"],
        "pass_count": version["pass_count"],
        "remaining_threadings": order["remaining_threadings"],
    }


def _segments_from_rows(rows: list[dict]) -> list[Segment]:
    return [
        Segment(r["name"], r["length"],
                tuple(Interval(a, b) for a, b in r["intervals"]),
                None if r["lock_needles"] is None else tuple(r["lock_needles"]))
        for r in rows
    ]


# ----------------------------------------------------------------------- misc


def _log(conn, order_id: str, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO events (order_id, kind, detail, created_at) VALUES (?,?,?,?)",
        (order_id, kind, db.dumps(detail), _now()),
    )


def get_order_events(order_id: str) -> list[dict]:
    with db.reader() as conn:
        _read_order(conn, order_id)
        rows = conn.execute(
            "SELECT id, kind, detail, created_at FROM events WHERE order_id=? ORDER BY id",
            (order_id,),
        ).fetchall()
        return [
            {"id": r["id"], "kind": r["kind"], "detail": db.loads(r["detail"]),
             "created_at": r["created_at"]}
            for r in rows
        ]
