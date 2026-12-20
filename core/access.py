from core import bs


def is_parse_allowed(user_id: int | None) -> bool:
    """Return whether Telegram user ID may use team-member media features."""
    if not user_id:
        return False
    allowed_ids = bs.allowed_user_ids or bs.admin_ids
    return user_id in allowed_ids
