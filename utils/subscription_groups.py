from db import Session
from models import SubscriptionGroup


def list_groups(guild_id: int) -> list[str]:
    session = Session()
    try:
        rows = (
            session.query(SubscriptionGroup)
            .filter_by(guild_id=str(guild_id))
            .order_by(SubscriptionGroup.name)
            .all()
        )
        return [r.name for r in rows]
    finally:
        session.close()


def add_group(guild_id: int, name: str) -> bool:
    session = Session()
    try:
        existing = session.query(SubscriptionGroup).filter_by(guild_id=str(guild_id), name=name).first()
        if existing:
            return False
        session.add(SubscriptionGroup(guild_id=str(guild_id), name=name))
        session.commit()
        return True
    finally:
        session.close()


def remove_group(guild_id: int, name: str) -> bool:
    session = Session()
    try:
        existing = session.query(SubscriptionGroup).filter_by(guild_id=str(guild_id), name=name).first()
        if not existing:
            return False
        session.delete(existing)
        session.commit()
        return True
    finally:
        session.close()
