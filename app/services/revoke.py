"""Revoking a client app: its token and every history record it wrote.

A snapshot holds the whole state, not a difference, so undoing an app is
removing its snapshots and returning each user to the latest one left,
unless a later snapshot of another app already replaced the app's state.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func

from app.schemas import User, UserProfileSnapshot, UserSnapshot
from app.services.db import Session
from app.services.history import PROFILE_FIELDS
from app.services.user_content import set_user_exists

CHUNK = 5000


@dataclass
class RevokeResult:
    snapshots: int = 0  # history records removed
    restored: int = 0  # users returned to an earlier state
    deleted: int = 0  # users the app created that nobody else confirmed


def restore_counters(db: Session, user: User, snapshot: UserSnapshot) -> None:
    user.followers_count = snapshot.followers_count
    user.following_count = snapshot.following_count
    user.posts_count = snapshot.posts_count
    if user.exists != snapshot.exists:
        # the user's posts and comments follow, as on a real deletion
        set_user_exists(db, user, snapshot.exists, snapshot.recorded_at)


def restore_profile(db: Session, user: User, snapshot: UserProfileSnapshot) -> None:
    for field in PROFILE_FIELDS:
        if field in snapshot.data:  # old backups lack some fields
            setattr(user, field, snapshot.data[field])


def chunks(items: list) -> list[list]:
    return [items[i : i + CHUNK] for i in range(0, len(items), CHUNK)]


def latest_snapshots(db: Session, model, user_ids: list[UUID]) -> dict:
    rows = (
        db.query(model)
        .distinct(model.user_id)
        .where(model.user_id.in_(user_ids))
        .order_by(model.user_id, model.recorded_at.desc())
    )
    return {row.user_id: row for row in rows}


def revoke_app(db: Session, app_id: int) -> RevokeResult:
    """Undo the app's history in the session, the caller commits"""
    result = RevokeResult()
    restored: set[UUID] = set()
    without_records: set[UUID] = set()
    for model, restore in (
        (UserSnapshot, restore_counters),
        (UserProfileSnapshot, restore_profile),
    ):
        revoked_at = dict(
            db.query(model.user_id, func.max(model.recorded_at))
            .where(model.app_id == app_id)
            .group_by(model.user_id)
        )
        result.snapshots += (
            db.query(model)
            .where(model.app_id == app_id)
            .delete(synchronize_session=False)
        )
        for chunk in chunks(list(revoked_at)):
            latest = latest_snapshots(db, model, chunk)
            users = db.query(User).where(User.user_id.in_(chunk))
            for user in users:
                snapshot = latest.get(user.user_id)
                if snapshot is None:
                    without_records.add(user.user_id)
                elif snapshot.recorded_at < revoked_at[user.user_id]:
                    restore(db, user, snapshot)
                    restored.add(user.user_id)

    # a user is created with both kinds of records, one left by another app
    # means it confirmed the user exists
    created = []
    for chunk in chunks(list(without_records)):
        confirmed = {
            user_id
            for model in (UserSnapshot, UserProfileSnapshot)
            for (user_id,) in db.query(model.user_id).where(model.user_id.in_(chunk))
        }
        created.extend(user_id for user_id in chunk if user_id not in confirmed)
    for chunk in chunks(created):
        result.deleted += (
            db.query(User)
            .where(User.user_id.in_(chunk))
            .delete(synchronize_session=False)
        )
    restored.difference_update(created)

    # the update time goes back to the last state that stays, so the
    # scrapers refresh these users soon
    for chunk in chunks(list(restored)):
        last: dict[UUID, datetime] = {}
        for model in (UserSnapshot, UserProfileSnapshot):
            for user_id, moment in (
                db.query(model.user_id, func.max(model.recorded_at))
                .where(model.user_id.in_(chunk))
                .group_by(model.user_id)
            ):
                last[user_id] = max(moment, last.get(user_id, moment))
        for user in db.query(User).where(User.user_id.in_(chunk)):
            if user.user_id in last:
                user.updated_at = last[user.user_id]
    result.restored = len(restored)
    return result
