"""Stable-key preservation helpers for in-cycle plan reconciliation.

This is pure logic, not a DB migration. The existing repository must perform
transactional version activation and delivery ledger reconciliation.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping


def key(row: Mapping) -> tuple[str, int]:
    task_uuid, user = row['task_uuid'], row['tg_user_id']
    if not isinstance(task_uuid, str) or not task_uuid or type(user) is not int or user <= 0:
        raise ValueError('Invalid assignment key')
    return task_uuid, user


def reconcile(old: Iterable[Mapping], new: Iterable[Mapping], answers: Iterable[Mapping], *,
              cycle_date: str, old_version: int, new_version: int) -> dict:
    """Copy answers for surviving assignments without changing timestamps/IDs.

    Never carry answers from another cycle/version or to another user/task.
    Removed assignments stay in the historical version; do not delete them.
    No delivery rows copied: their semantics belong to the runtime ledger.
    """
    if new_version <= old_version or old_version <= 0:
        raise ValueError('Version must increase')
    old_keys = {key(r) for r in old}
    new_keys = {key(r) for r in new}
    kept, added, removed = old_keys & new_keys, new_keys - old_keys, old_keys - new_keys
    result, seen = [], set()
    for row in answers:
        if row.get('cycle_date') != cycle_date or row.get('plan_version') != old_version:
            continue
        k = key(row)
        if k not in kept:
            continue
        if k in seen:
            raise ValueError('Duplicate answer for stable key')
        seen.add(k)
        result.append(dict(row, plan_version=new_version))
    return {'kept': sorted(kept), 'added': sorted(added), 'removed': sorted(removed),
            'answers_to_copy': result}
