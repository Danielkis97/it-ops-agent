"""Deterministic synthetic dataset: helpdesk tickets and hardware assets.

Everything here is invented: no real company, person or system. Timestamps are
generated relative to a reference time (normally "now"), so the demo always shows
live SLA breaches and expiring warranties no matter when it runs. The same seed
and reference time always produce the same rows, which keeps tests stable.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

SEED = 42

DEPARTMENTS = ["Finance", "Sales", "HR", "Engineering", "Marketing", "Operations", "Legal"]
SITES = ["HQ / Floor 1", "HQ / Floor 2", "HQ / Data Room", "Branch North", "Branch South"]
OFFICE_SITES = [site for site in SITES if site != "HQ / Data Room"]

TEAM_BY_CATEGORY = {
    "network": "Network",
    "hardware": "Workplace",
    "software": "Service Desk",
    "access": "Identity & Access",
    "email": "Service Desk",
    "printer": "Workplace",
}

FILLER_TITLES = {
    "network": [
        "VPN connection drops every few minutes",
        "Wi-Fi unstable in meeting room",
        "Slow access to file share from branch office",
    ],
    "hardware": [
        "Laptop battery drains within an hour",
        "Docking station does not detect external monitors",
        "Laptop fan loud and device overheating",
        "Keyboard keys unresponsive",
    ],
    "software": [
        "Request installation of diagram tool",
        "PDF editor crashes on startup",
        "Statistics package licence expired",
        "Request installation of Python IDE",
    ],
    "access": [
        "Password reset required",
        "New starter needs account and mailbox",
        "Access request for project share",
        "Lost MFA device, needs new enrolment",
    ],
    "email": [
        "Mailbox full, cannot send email",
        "Calendar not syncing to phone",
        "Shared mailbox missing in mail client",
    ],
    "printer": [
        "Printer offline",
        "Repeated paper jams on printer",
    ],
}

# Resolution targets in hours, by priority. Shared with the tools module.
SLA_HOURS = {"P1": 4, "P2": 24, "P3": 72, "P4": 120}

ASSET_MODELS = {
    "laptop": ("LT", "Laptop 14in Gen 4", 20),
    "desktop": ("DT", "Desktop Tower G5", 6),
    "printer": ("PR", "A4 Laser Multifunction Printer", 3),
    "switch": ("SW", "48-Port Access Switch", 4),
    "access_point": ("AP", "Wi-Fi 6 Access Point", 4),
    "server": ("SRV", "2U Rack Server", 3),
}


def _iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat()


def _date(value: datetime) -> str:
    return value.date().isoformat()


def generate_assets(now: datetime, rng: random.Random) -> list[dict]:
    """Return a healthy fleet, then plant a handful of known anomalies."""
    assets: list[dict] = []
    for asset_type, (prefix, model, count) in ASSET_MODELS.items():
        for number in range(1, count + 1):
            asset_id = f"{prefix}-{number:04d}"
            is_endpoint = asset_type in ("laptop", "desktop")
            purchase = now - timedelta(days=rng.randint(60, 1000))
            assets.append(
                {
                    "asset_id": asset_id,
                    "asset_type": asset_type,
                    "model": model,
                    "location": rng.choice(OFFICE_SITES if is_endpoint else SITES),
                    "status": "in_use",
                    "assigned_to": rng.choice(DEPARTMENTS) if is_endpoint else "Infrastructure",
                    "purchase_date": _date(purchase),
                    "warranty_end": _date(purchase + timedelta(days=3 * 365)),
                    "last_seen": _iso(now - timedelta(hours=rng.randint(1, 72))),
                    "last_patched": _date(now - timedelta(days=rng.randint(1, 40))),
                }
            )

    by_id = {asset["asset_id"]: asset for asset in assets}

    def plant(asset_id: str, **fields: object) -> None:
        by_id[asset_id].update(fields)

    # Lifecycle states that are not anomalies.
    plant("LT-0018", status="in_stock", assigned_to="", location="HQ / Floor 1")
    plant("LT-0020", status="in_repair")
    plant("DT-0005", status="retired", assigned_to="")

    # Warranty already expired on devices still in use.
    plant("LT-0007", warranty_end=_date(now - timedelta(days=40)))
    plant("SRV-0002", warranty_end=_date(now - timedelta(days=12)))
    # Warranty about to expire.
    plant("LT-0012", warranty_end=_date(now + timedelta(days=9)))
    plant("SW-0003", warranty_end=_date(now + timedelta(days=21)))
    plant("PR-0002", warranty_end=_date(now + timedelta(days=27)))
    # In use but not seen by device management for weeks.
    plant("LT-0015", last_seen=_iso(now - timedelta(days=23)))
    plant("DT-0004", last_seen=_iso(now - timedelta(days=41)))
    # In use but nobody is responsible for it.
    plant("LT-0019", assigned_to="")
    # Patches overdue.
    plant("DT-0006", last_patched=_date(now - timedelta(days=95)))
    plant("LT-0003", last_patched=_date(now - timedelta(days=74)))
    return assets


# (hours ago, priority, status, category, title, asset_id, requester department)
PLANTED_TICKETS = [
    (
        6.5,
        "P1",
        "open",
        "network",
        "Core switch unreachable, Branch North offline",
        "SW-0002",
        "Operations",
    ),
    (5.2, "P1", "in_progress", "email", "Outgoing email delayed for all users", None, "Sales"),
    (
        3.3,
        "P1",
        "in_progress",
        "software",
        "Payroll application login fails for all users",
        None,
        "Finance",
    ),
    (
        30.0,
        "P2",
        "open",
        "hardware",
        "Laptop does not boot after firmware update",
        "LT-0011",
        "Engineering",
    ),
    (
        27.5,
        "P2",
        "waiting_on_customer",
        "access",
        "Finance share access missing after role change",
        None,
        "HR",
    ),
    (
        20.0,
        "P2",
        "in_progress",
        "network",
        "Wi-Fi drops on HQ Floor 2 every afternoon",
        "AP-0003",
        "Marketing",
    ),
    (80.0, "P3", "open", "printer", "Printer on HQ Floor 1 shows toner error", "PR-0001", "Legal"),
    (130.0, "P4", "open", "software", "Request installation of diagram tool", None, "Engineering"),
]


def generate_tickets(now: datetime, rng: random.Random, assets: list[dict]) -> list[dict]:
    """Return planted tickets plus filler that is either resolved or still within SLA."""
    rows: list[dict] = []
    for hours_ago, priority, status, category, title, asset_id, dept in PLANTED_TICKETS:
        rows.append(
            {
                "created_at": now - timedelta(hours=hours_ago),
                "title": title,
                "category": category,
                "priority": priority,
                "status": status,
                "assignee_team": TEAM_BY_CATEGORY[category],
                "requester_dept": dept,
                "asset_id": asset_id,
                "resolved_at": None,
            }
        )

    asset_ids = {
        "hardware": [a["asset_id"] for a in assets if a["asset_type"] in ("laptop", "desktop")],
        "printer": [a["asset_id"] for a in assets if a["asset_type"] == "printer"],
    }
    priorities = ["P2"] * 3 + ["P3"] * 10 + ["P4"] * 5
    for _ in range(37):
        category = rng.choice(list(FILLER_TITLES))
        priority = rng.choice(priorities)
        target = SLA_HOURS[priority]
        if rng.random() < 0.6:
            # Resolved within SLA at some point in the last two weeks.
            hours_ago = rng.uniform(target, 14 * 24)
            took = rng.uniform(0.2, 0.9) * target
            resolved_at = now - timedelta(hours=hours_ago) + timedelta(hours=took)
            status = rng.choice(["resolved", "closed"])
        else:
            # Still active but comfortably inside the SLA window.
            hours_ago = rng.uniform(0.5, 0.6 * target)
            resolved_at = None
            status = rng.choice(["open", "in_progress", "waiting_on_customer"])
        pool = asset_ids.get(category)
        rows.append(
            {
                "created_at": now - timedelta(hours=hours_ago),
                "title": rng.choice(FILLER_TITLES[category]),
                "category": category,
                "priority": priority,
                "status": status,
                "assignee_team": TEAM_BY_CATEGORY[category],
                "requester_dept": rng.choice(DEPARTMENTS),
                "asset_id": rng.choice(pool) if pool else None,
                "resolved_at": resolved_at,
            }
        )

    rows.sort(key=lambda row: row["created_at"])
    for number, row in enumerate(rows, start=1001):
        row["ticket_id"] = f"INC-{number}"
        row["created_at"] = _iso(row["created_at"])
        row["resolved_at"] = _iso(row["resolved_at"]) if row["resolved_at"] else None
    return rows


def generate(now: datetime, seed: int = SEED) -> tuple[list[dict], list[dict]]:
    """Return (tickets, assets) for the given reference time."""
    rng = random.Random(seed)
    assets = generate_assets(now, rng)
    tickets = generate_tickets(now, rng, assets)
    return tickets, assets
