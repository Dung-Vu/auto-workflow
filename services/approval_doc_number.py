"""
Approval Document Number — Webhook Service.
Replaces Odoo base.automation ID 36 ("10.2 Documents Creator") on approval.request.

Original Odoo automation (7 lines) triggered on_create_or_write when
date_confirmed=False, then:
  1. Lookup hr.employee by request_owner_id
  2. Map department → dept_code (BD/MKT/SC/ACC/HR)
  3. Map company → company_code (BON/FUR/ORD/IDY/NAM)
  4. Call ir.sequence.next_by_code('approval.banhanh')
  5. Write x_studio_documents_number = "{seq}/{doc_type}-{dept}/{company}"

Since 2026-12-08 (HR request) the department segment is dropped:
    "{seq}/{doc_type}-{company}"  e.g. "4321/TB-BON"

This service receives a webhook from Odoo (simplified server action = 2 lines)
and performs the same logic via XML-RPC. Guard: only assigns if the field is
empty (fixes the original bug where every save consumed a sequence number).

Odoo server action 1922 should be replaced with:
    if not record.x_studio_documents_number:
        requests.post(WEBHOOK_URL, json={'id': record.id})
"""

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from config import Config
from services.odoo_client import odoo

logger = logging.getLogger(__name__)

# ─── Mappings ───
# Format (HR, 2026-12-08): "{seq}/{type}-{company}", e.g. "4321/TB-BON".
# Older numbers carry a department segment: "{seq}/{type}-{dept}/{company}".
# Both shapes count as auto-generated; anything else (typed by hand) is never touched.
AUTO_NUMBER_RE = re.compile(
    r"^(?P<seq>\d+)/(?P<type>[A-Z]{2})-(?:(?P<dept>[A-Za-z]+)/)?(?P<company>[A-Z]{3})$"
)

COMPANY_MAP = {
    "Bonario Vietnam": "BON",
    "FURNY": "FUR",
    "Ordinaire Việt Nam": "ORD",
    "IDYLLE HOME": "IDY",
    "NAMCHUL": "NAM",
}

# ─── Runtime stats ───
_total_requests = 0
_total_assigned = 0
_total_skipped_has_number = 0
_total_errors = 0
_total_type_synced = 0
_last_result = None

# Polling fallback stats
_poller_running = False
_poller_last_run = None
_poller_total_runs = 0
_poller_total_assigned = 0


def _format_number(seq, doc_type, company_code):
    return f"{seq}/{doc_type}-{company_code}"


def _synced_type_number(existing, doc_type):
    """Return the number rebuilt with doc_type (current format, no department),
    or None if nothing should change (no type chosen, same type, or hand-typed)."""
    if not existing or not doc_type:
        return None
    m = AUTO_NUMBER_RE.match(existing.strip())
    if not m or m.group("type") == doc_type:
        return None
    return _format_number(m.group("seq"), doc_type, m.group("company"))


def _sync_doc_type(rec) -> dict:
    """Number was assigned before the user picked the document type (poller runs
    every 30s, users usually pick the type after the first save) → keep the
    sequence, update the type segment while the request is not confirmed."""
    global _total_type_synced
    if rec.get("date_confirmed"):
        return None
    new_number = _synced_type_number(rec.get("x_studio_documents_number"), rec.get("x_studio_documents_types"))
    if not new_number:
        return None
    odoo.write("approval.request", [rec["id"]], {"x_studio_documents_number": new_number})
    _total_type_synced += 1
    logger.info(f"[DOC-NUM]   {rec.get('name','?')}: type synced '{rec.get('x_studio_documents_number')}' → '{new_number}'")
    return {
        "approval_id": rec["id"],
        "name": rec.get("name"),
        "action": "type_synced",
        "old_number": rec.get("x_studio_documents_number"),
        "doc_number": new_number,
    }


def generate_doc_number(approval_id: int) -> dict:
    """
    Generate and assign document number for an approval.request record.

    Args:
        approval_id: The approval.request record ID.

    Returns:
        dict with result details.
    """
    global _last_result, _total_requests, _total_assigned, _total_skipped_has_number, _total_errors

    _total_requests += 1
    logger.info(f"[DOC-NUM] Processing approval.request id={approval_id}")

    try:
        # 1. Fetch the approval.request record
        recs = odoo.read("approval.request", [approval_id], fields=[
            "id", "name", "request_owner_id", "x_studio_documents_number",
            "x_studio_documents_types", "company_id", "date_confirmed",
        ])
        if not recs:
            raise ValueError(f"approval.request {approval_id} not found")

        rec = recs[0]
        existing = rec.get("x_studio_documents_number")

        # 2. Guard: skip if already has a document number (fixes waste bug)
        if existing:
            synced = _sync_doc_type(rec)
            if synced:
                _last_result = synced
                return synced
            _total_skipped_has_number += 1
            logger.info(f"[DOC-NUM]   {rec.get('name','?')}: already has '{existing}' — skip")
            result = {
                "approval_id": approval_id,
                "name": rec.get("name"),
                "action": "skipped",
                "reason": "already_has_number",
                "existing_number": existing,
            }
            _last_result = result
            return result

        owner = rec.get("request_owner_id")
        owner_name = owner[1] if isinstance(owner, (list, tuple)) and len(owner) > 1 else "?"

        # 4. Map company → company_code
        company = rec.get("company_id")
        company_name = company[1] if isinstance(company, (list, tuple)) and len(company) > 1 else None
        company_code = COMPANY_MAP.get(company_name, "CMP") if company_name else "CMP"

        # 5. Document type (from selection field, fallback 'XX')
        doc_type = rec.get("x_studio_documents_types") or "XX"

        # 6. Get next sequence number (atomic, Odoo-side)
        seq_num = odoo.execute(
            "ir.sequence", "next_by_code",
            [Config.APPROVAL_DOC_SEQUENCE_CODE],
        )
        if not seq_num:
            seq_num = Config.APPROVAL_DOC_FALLBACK_NUM
            logger.warning(f"[DOC-NUM]   next_by_code returned None — using fallback '{seq_num}'")

        # 7. Build document number
        doc_number = _format_number(seq_num, doc_type, company_code)
        logger.info(f"[DOC-NUM]   Generated: {doc_number}")

        # 8. Write back to approval.request
        odoo.write("approval.request", [approval_id], {
            "x_studio_documents_number": doc_number,
        })
        _total_assigned += 1
        logger.info(f"[DOC-NUM]   ✅ Written to approval.request {approval_id}")

        result = {
            "approval_id": approval_id,
            "name": rec.get("name"),
            "action": "assigned",
            "doc_number": doc_number,
            "seq_num": seq_num,
            "doc_type": doc_type,
            "company_code": company_code,
            "owner": owner_name,
        }
        _last_result = result
        return result
    except Exception:
        _total_errors += 1
        raise


def get_approval_doc_number_status() -> dict:
    """Health check status."""
    return {
        "enabled": Config.APPROVAL_DOC_NUMBER_ENABLED,
        "sequence_code": Config.APPROVAL_DOC_SEQUENCE_CODE,
        "total_requests": _total_requests,
        "total_assigned": _total_assigned,
        "total_skipped_has_number": _total_skipped_has_number,
        "total_type_synced": _total_type_synced,
        "total_errors": _total_errors,
        "last_result": _last_result,
        "poller_active": _poller_running,
        "poller_last_run": _poller_last_run,
        "poller_total_runs": _poller_total_runs,
        "poller_total_assigned": _poller_total_assigned,
    }


# ═══════════════════════════════════════════
#  POLLING FALLBACK (catches records webhook misses)
# ═══════════════════════════════════════════

import threading
import time as _time

POLL_INTERVAL = int(os.getenv("APPROVAL_DOC_POLL_INTERVAL", "30"))


def _poll_missing_doc_numbers():
    """Poll approval.request records missing document numbers and assign them."""
    global _poller_total_assigned

    # Find unconfirmed approval.request without doc number
    rec_ids = odoo.search("approval.request", [
        ["date_confirmed", "=", False],
        ["x_studio_documents_number", "=", False],
    ], limit=50)

    synced = _poll_type_changes()

    if not rec_ids:
        return synced

    logger.info(f"[DOC-NUM] Poller: {len(rec_ids)} approval(s) missing doc number")

    assigned = 0
    for rec_id in rec_ids:
        try:
            result = generate_doc_number(rec_id)
            if result.get("action") == "assigned":
                assigned += 1
        except Exception as e:
            logger.error(f"[DOC-NUM] Poller: error on approval {rec_id}: {e}")
            # Already counted in generate_doc_number, no duplicate increment needed

    _poller_total_assigned += assigned
    return assigned + synced


def _poll_type_changes() -> int:
    """Unconfirmed requests (last 60 days) whose type segment no longer matches
    the chosen document type."""
    since = (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
    recs = odoo.search_read("approval.request", [
        ["date_confirmed", "=", False],
        ["x_studio_documents_number", "!=", False],
        ["x_studio_documents_types", "!=", False],
        ["create_date", ">=", since],
    ], fields=["id", "name", "x_studio_documents_number", "x_studio_documents_types", "date_confirmed"], limit=200)
    synced = 0
    for rec in recs:
        try:
            if _sync_doc_type(rec):
                synced += 1
        except Exception as e:
            logger.error(f"[DOC-NUM] Poller: type sync error on approval {rec.get('id')}: {e}")
    return synced


def _poller_loop():
    """Background loop: poll every POLL_INTERVAL seconds for missing doc numbers."""
    global _poller_running, _poller_last_run, _poller_total_runs
    _poller_running = True

    interval = POLL_INTERVAL
    logger.info(f"[DOC-NUM] Poller starting — interval: {interval}s (fallback for webhook)")

    _time.sleep(20)  # Let server finish starting

    while _poller_running:
        _poller_total_runs += 1
        try:
            count = _poll_missing_doc_numbers()
            _poller_last_run = datetime.now().isoformat()
            if count:
                logger.info(f"[DOC-NUM] Poller run #{_poller_total_runs}: assigned/synced {count} doc number(s)")
        except Exception as e:
            logger.error(f"[DOC-NUM] Poller error: {e}")

        # Interruptible sleep
        deadline = _time.monotonic() + interval
        while _time.monotonic() < deadline and _poller_running:
            _time.sleep(min(5, max(0, deadline - _time.monotonic())))


def start_approval_doc_number_poller():
    """Start the polling fallback for approval doc numbers."""
    if not Config.APPROVAL_DOC_NUMBER_ENABLED:
        logger.warning("[DOC-NUM] APPROVAL_DOC_NUMBER_ENABLED not true — poller disabled")
        return
    if not Config.ODOO_UID and not Config.ODOO_USER:
        logger.warning("[DOC-NUM] Odoo credentials not set — poller disabled")
        return

    thread = threading.Thread(
        target=_poller_loop, daemon=True, name="approval-doc-poller"
    )
    thread.start()
    logger.info(f"[DOC-NUM] Poller started — every {POLL_INTERVAL}s (fallback for webhook)")