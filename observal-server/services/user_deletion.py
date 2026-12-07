# SPDX-FileCopyrightText: 2026 Observal Contributors
# SPDX-License-Identifier: Apache-2.0

"""Delete a user account by reducing its row to an empty shell.

Policy: telemetry belongs to the instance once it has been sent. Deleting an
account does not remove or alter sessions, derived activity, snapshots or
reports; they keep the original user ID and age out only through retention.
Everything the user authored (listings, versions, reviews, co-authorship)
also stays, still referencing the same ID.

The ``users`` row is kept, so every reference keeps resolving, but it is
scrubbed of identifying fields, marked ``deleted_at`` and can never log in.
Rows the database would have cascade-deleted with the user (group, work
profile, recommendation feedback, team membership and join requests, inbox)
are removed, exactly as a hard delete would have done.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from loguru import logger as optic
from sqlalchemy import delete, select

from models.agent_share import AgentShareManifest
from models.inbox import InboxItem
from models.mcp_webhook_sync import McpWebhookSync
from models.team import TeamMembership, TeamMembershipRequest
from models.user import DELETED_AUTH_PROVIDER, DELETED_USER_NAME, User, UserRole, is_deleted_account, live_users
from models.user_group import UserGroup
from models.user_profile import RecommendationFeedback, UserWorkProfile
from services.account_mutation_lock import lock_account_mutations

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# Tables whose user FK is ON DELETE CASCADE: account-scoped, not records. A shell keeps its row, so the
# cascade never fires; each of these must be deleted here or the deleted account keeps acting through it
# (a webhook sync that still publishes, a share link that still resolves).
_ACCOUNT_ROWS = (
    (UserGroup, "user_id"),
    (UserWorkProfile, "user_id"),
    (RecommendationFeedback, "user_id"),
    (TeamMembership, "user_id"),
    (TeamMembershipRequest, "user_id"),
    (InboxItem, "user_id"),
    (McpWebhookSync, "enabled_by"),
    (AgentShareManifest, "created_by"),
)


def _shell_identity(user_id) -> tuple[str, str]:
    """Unique, non-identifying email and username that cannot receive mail."""
    return f"deleted-{user_id.hex}@deleted.invalid", f"deleted-{user_id.hex[:24]}"  # username <= 32 chars


_ADMIN_ROLES = (UserRole.admin, UserRole.super_admin)


class UserAlreadyDeletedError(ValueError):
    """The target became a deleted shell before this transaction acquired it."""


class LastAdminError(Exception):
    """Deleting this account would leave the instance with no usable admin."""


async def ensure_not_last_admin(db: AsyncSession, user: User) -> None:
    """Refuse to delete the last live admin, whichever route asks.

    A shell keeps its row, so first-run bootstrap (which requires an empty
    ``users`` table) could never create a replacement. The live admin rows are
    locked, so two concurrent deletions cannot each see the other as the
    remaining admin.
    """
    if user.role not in _ADMIN_ROLES:
        return
    rows = await db.execute(
        select(User.id).where(User.role.in_(_ADMIN_ROLES), live_users()).order_by(User.id).with_for_update()
    )
    if len(rows.scalars().all()) <= 1:
        raise LastAdminError("Cannot delete the last admin")


async def delete_user_account(db: AsyncSession, user: User) -> None:
    """Scrub ``user`` into a deleted shell in the caller's transaction; the caller commits.

    Token revocation is done by ``revoke_deleted_user_tokens`` after commit.
    Authentication also rejects ``deleted_at`` itself, so revocation is
    defence in depth rather than the only barrier.
    """
    if is_deleted_account(user):
        raise UserAlreadyDeletedError("User is already deleted")
    # Take the common mutex before any target/all-admin row lock. A SCIM
    # lookup may predate a promotion/deletion while this request was waiting.
    if await lock_account_mutations(db):
        await db.refresh(user, with_for_update=True)
        if is_deleted_account(user):
            raise UserAlreadyDeletedError("User is already deleted")
    await ensure_not_last_admin(db, user)
    for model, column in _ACCOUNT_ROWS:
        await db.execute(delete(model).where(getattr(model, column) == user.id))
    email, username = _shell_identity(user.id)
    user.email = email
    user.username = username
    user.name = DELETED_USER_NAME
    user.password_hash = None
    user.sso_subject_id = None
    user.avatar_url = None
    user.department = None
    user.auth_provider = DELETED_AUTH_PROVIDER
    user.role = UserRole.user
    user.deleted_at = datetime.now(UTC)


async def revoke_deleted_user_tokens(user_id) -> bool:
    """Revoke outstanding access and refresh tokens for a deleted account.

    Best effort after the commit: authentication also rejects a deleted account directly, so a Redis
    outage leaves no usable token. The failure is logged at error level for the operator.
    """
    try:
        from services.redis import get_redis
        from services.token_revocation import revoke_user_tokens

        redis = get_redis()
        await revoke_user_tokens(redis, user_id)
        await redis.delete(f"must_change_password:{user_id}")
        return True
    except Exception as error:
        optic.error("could not revoke tokens for deleted user {}: {}", user_id, type(error).__name__)
        return False
