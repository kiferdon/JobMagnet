"""Matcher configuration copied into the assistant read views before each read."""

from datetime import UTC, datetime


def refresh_read_policy(conn, config, now=None):
    """Store the feed's routing parameters so view categories match the dashboard."""
    from .feed import _policy_parameters

    policy = _policy_parameters(config, conn)
    conn.execute(
        """INSERT INTO assistant_read_policy(singleton,soft,hard,partial,active_profiles,weights,updated_at)
        VALUES(true,%s,%s,%s,%s,%s,%s) ON CONFLICT(singleton) DO UPDATE SET soft=EXCLUDED.soft,
        hard=EXCLUDED.hard,partial=EXCLUDED.partial,
        active_profiles=EXCLUDED.active_profiles,weights=EXCLUDED.weights,
        updated_at=EXCLUDED.updated_at""",
        (
            policy["soft"],
            policy["hard"],
            policy["partial"],
            policy["active_profiles"],
            policy["weights"],
            now or datetime.now(UTC),
        ),
    )
