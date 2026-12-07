# SPDX-FileCopyrightText: 2026 Observal Contributors
# SPDX-License-Identifier: Apache-2.0

"""Transaction serialization before admin/account deletion row locks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# Reserved account-mutation namespace ("OBSVAL"), stable across workers.
_ACCOUNT_MUTATION_LOCK = 0x4F425356414C01


async def lock_account_mutations(db: AsyncSession) -> bool:
    """Serialize before target/all-admin locks; commit/rollback releases the lock.

    Role changes, password resets and deletion otherwise acquire differently
    scoped row locks. Taking this mutex first prevents reciprocal deletions
    from holding each other's target while waiting for the all-admin guard.
    Shared deletion uses it too, so SCIM cannot invert the lock order. Ordinary
    auth/read traffic is unaffected. SQLite test databases have no advisory
    locks and serialize their writes independently; they are not PG proofs.
    """
    if db.get_bind().dialect.name != "postgresql":
        return False
    await db.execute(select(func.pg_advisory_xact_lock(_ACCOUNT_MUTATION_LOCK)))
    return True
