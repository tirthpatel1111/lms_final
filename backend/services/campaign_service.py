"""
Campaign Service — handles email and WhatsApp campaign operations.
Manages campaign creation, sending, and logging.
"""

import aiosqlite
from datetime import datetime, timezone, timedelta

# IST timezone offset (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))

# Default daily email campaign limit
DEFAULT_DAILY_EMAIL_LIMIT = 500


async def get_daily_email_limit(db: aiosqlite.Connection) -> int:
    """
    Get the admin-configurable daily email campaign limit from system_settings.
    Falls back to DEFAULT_DAILY_EMAIL_LIMIT if not set.
    """
    cursor = await db.execute(
        "SELECT value FROM system_settings WHERE key = 'daily_email_limit'"
    )
    row = await cursor.fetchone()
    if row:
        try:
            return int(row["value"])
        except (ValueError, TypeError):
            pass
    return DEFAULT_DAILY_EMAIL_LIMIT


async def get_daily_email_usage(
    db: aiosqlite.Connection, user_id: int = None
) -> dict:
    """
    Get daily email campaign usage stats.
    Uses IST (UTC+5:30) for the daily boundary so the counter resets at midnight IST.

    Returns:
        {
            "daily_limit": 500,
            "total_sent_today": N,
            "remaining": 500 - N,
            "user_sent_today": M,     (only if user_id provided)
            "date": "2026-05-07"
        }
    """
    # Get current date in IST
    now_ist = datetime.now(IST)
    today_ist = now_ist.strftime("%Y-%m-%d")

    # IST day boundaries in UTC for the SQL query
    # IST midnight = UTC 18:30 previous day
    # NOTE: sent_at is stored via isoformat() which uses 'T' separator,
    # so we must use 'T' separator here too for correct SQLite string comparison.
    ist_midnight_utc = (
        datetime(now_ist.year, now_ist.month, now_ist.day, tzinfo=IST)
        .astimezone(timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%S")
    )
    ist_end_utc = (
        datetime(now_ist.year, now_ist.month, now_ist.day, tzinfo=IST)
        + timedelta(days=1)
    ).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    daily_limit = await get_daily_email_limit(db)

    # Total sent today (all users, email campaigns only, status='sent')
    cursor = await db.execute(
        """
        SELECT COUNT(*) as count FROM campaigns
        WHERE campaign_type = 'email'
          AND status = 'sent'
          AND sent_at >= ?
          AND sent_at < ?
        """,
        (ist_midnight_utc, ist_end_utc),
    )
    total_row = await cursor.fetchone()
    total_sent = total_row["count"] if total_row else 0

    result = {
        "daily_limit": daily_limit,
        "total_sent_today": total_sent,
        "remaining": max(0, daily_limit - total_sent),
        "date": today_ist,
    }

    # Per-user usage (if user_id provided)
    if user_id is not None:
        cursor = await db.execute(
            """
            SELECT COUNT(*) as count FROM campaigns
            WHERE campaign_type = 'email'
              AND status = 'sent'
              AND sent_at >= ?
              AND sent_at < ?
              AND owner_id = ?
            """,
            (ist_midnight_utc, ist_end_utc, user_id),
        )
        user_row = await cursor.fetchone()
        result["user_sent_today"] = user_row["count"] if user_row else 0

    return result


async def check_email_quota(db: aiosqlite.Connection, count: int = 1) -> bool:
    """
    Check if `count` more email campaigns can be sent today.
    Returns True if quota allows, False if limit would be exceeded.
    """
    usage = await get_daily_email_usage(db)
    return usage["remaining"] >= count


async def get_campaign_counts_by_lead(
    db: aiosqlite.Connection, user_id: int, role: str
) -> dict:
    """
    Get the number of campaign attempts per lead, grouped by type.
    Counts ALL campaign attempts (sent + failed) so users can see
    how many times they tried contacting each lead.
    Salesperson sees only their own; admin sees all.

    Returns:
        { "12": {"email": 2, "whatsapp": 1}, "15": {"email": 0, "whatsapp": 3} }
    """
    query = """
        SELECT lead_id, campaign_type, COUNT(*) as count
        FROM campaigns
        WHERE 1=1
    """
    params = []

    if role != "admin":
        query += " AND owner_id = ?"
        params.append(user_id)

    query += " GROUP BY lead_id, campaign_type"

    cursor = await db.execute(query, params)
    rows = await cursor.fetchall()

    result = {}
    for row in rows:
        lead_id = str(row["lead_id"])
        ctype = row["campaign_type"]
        if lead_id not in result:
            result[lead_id] = {"email": 0, "whatsapp": 0, "website": 0}
        result[lead_id][ctype] = row["count"]

    return result


async def create_campaign(
    db: aiosqlite.Connection,
    lead_id: int,
    owner_id: int,
    campaign_type: str,
    subject: str = None,
    message: str = "",
    status: str = "pending",
) -> dict:
    """
    Create a new campaign record in the database.
    """
    cursor = await db.execute(
        """
        INSERT INTO campaigns (lead_id, owner_id, campaign_type, subject, message, status)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (lead_id, owner_id, campaign_type, subject, message, status),
    )
    await db.commit()
    campaign_id = cursor.lastrowid
    return await get_campaign_by_id(db, campaign_id)


async def get_campaign_by_id(db: aiosqlite.Connection, campaign_id: int) -> dict | None:
    """Retrieve a single campaign by ID."""
    cursor = await db.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def update_campaign_status(
    db: aiosqlite.Connection,
    campaign_id: int,
    status: str,
    error_message: str = None,
) -> dict:
    """
    Update campaign status after sending attempt.
    Sets sent_at timestamp on success.
    """
    sent_at = datetime.utcnow().isoformat() if status == "sent" else None
    await db.execute(
        """
        UPDATE campaigns 
        SET status = ?, sent_at = ?, error_message = ?
        WHERE id = ?
        """,
        (status, sent_at, error_message, campaign_id),
    )
    await db.commit()
    return await get_campaign_by_id(db, campaign_id)


async def get_campaigns_for_user(
    db: aiosqlite.Connection,
    user_id: int,
    role: str,
    campaign_type: str = None,
    campaign_status: str = None,
) -> list:
    """
    Retrieve campaigns filtered by owner.
    Admin sees all; salesperson sees only their own.
    Includes lead info via JOIN.
    Supports optional campaign_type and campaign_status filters.
    """
    query = """
        SELECT c.*, l.company_name, l.contact_name, l.email as lead_email,
               l.phone as lead_phone, l.status as lead_status,
               u.full_name as sender_name, u.role as sender_role
        FROM campaigns c
        LEFT JOIN leads l ON c.lead_id = l.id
        LEFT JOIN users u ON c.owner_id = u.id
    """
    params = []
    conditions = []

    if role != "admin":
        conditions.append("c.owner_id = ?")
        params.append(user_id)

    if campaign_type:
        conditions.append("c.campaign_type = ?")
        params.append(campaign_type)

    if campaign_status:
        conditions.append("c.status = ?")
        params.append(campaign_status)

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += " ORDER BY c.created_at DESC"

    cursor = await db.execute(query, params)
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]



async def get_campaign_stats(
    db: aiosqlite.Connection, user_id: int, role: str
) -> dict:
    """
    Get campaign statistics for the dashboard.
    """
    owner_filter = "" if role == "admin" else " WHERE owner_id = ?"
    params = [] if role == "admin" else [user_id]

    # Total campaigns
    cursor = await db.execute(f"SELECT COUNT(*) as count FROM campaigns{owner_filter}", params)
    total = dict(await cursor.fetchone())["count"]

    # Campaigns by type
    type_query = f"""
        SELECT campaign_type, COUNT(*) as count 
        FROM campaigns{owner_filter} 
        GROUP BY campaign_type
    """
    cursor = await db.execute(type_query, params)
    type_rows = await cursor.fetchall()
    by_type = {row["campaign_type"]: row["count"] for row in type_rows}

    # Successful campaigns
    success_filter = " WHERE status = 'sent'" if role == "admin" else " WHERE status = 'sent' AND owner_id = ?"
    success_params = [] if role == "admin" else [user_id]
    cursor = await db.execute(f"SELECT COUNT(*) as count FROM campaigns{success_filter}", success_params)
    sent = dict(await cursor.fetchone())["count"]

    return {
        "total": total,
        "sent": sent,
        "email": by_type.get("email", 0),
        "whatsapp": by_type.get("whatsapp", 0),
        "website": by_type.get("website", 0),
    }
