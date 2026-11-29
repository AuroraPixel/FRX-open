"""Preview, archive, or restore settled turn request payloads."""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import islice

from fastapi import HTTPException
from sqlalchemy import select

from .auth import UserRecord
from .card_store import CardRequest, CardStore
from .request_oss import (
    ARCHIVABLE,
    REFERENCE,
    compact_request,
    expand_request,
    oss_store,
    reference_of,
)
from .storage import Store


def request_ids(records, name, keep_recent, read_oss, min_age_hours):
    query = records.requests_of(name).with_only_columns(
        CardRequest.id, CardRequest.archive, CardRequest.status, CardRequest.created_at,
        CardRequest.context[REFERENCE].as_string().is_not(None),
    )
    if not read_oss:
        query = query.where(CardRequest.status.in_(ARCHIVABLE))
    with records.sessions() as session:
        rows = session.execute(query.order_by(CardRequest.created_at.desc(), CardRequest.id)).all()
    cutoff = datetime.now(UTC) - timedelta(hours=min_age_hours)
    seen = {}
    for request_id, archive, status, created_at, archived in rows:
        if read_oss:
            if archived:
                yield request_id
            continue
        key = (archive, status)
        count = seen.get(key, 0)
        seen[key] = count + 1
        if not archived and count >= keep_recent:
            created = datetime.fromisoformat(created_at)
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if created <= cutoff:
                yield request_id


def get_payload(records, request_id):
    with records.sessions() as session:
        row = records.attempt(session, request_id)
        if row is not None:
            return row.status, row.context, row.settlement
    return None


def replace_payload(records, request_id, previous, context, settlement):
    with records.sessions.begin() as session:
        row = records.attempt(session, request_id, lock=True)
        if row is None or (row.status, row.context, row.settlement) != previous:
            return False
        row.context, row.settlement = context, settlement
    return True


def transfer_one(records, request_id, apply, restore, verify):
    previous = get_payload(records, request_id)
    if previous is None:
        return None
    status, context, settlement = previous
    if restore or verify:
        if not reference_of(context):
            return None
        size = context[REFERENCE]["bytes"]
        if apply or verify:
            updated = expand_request(records.user_id, request_id, context, settlement)
    else:
        plan = compact_request(context, settlement) if status in ARCHIVABLE else None
        if plan is None:
            return None
        next_context, next_settlement, packed = plan
        size = len(packed)
        if apply:
            store = oss_store()
            metadata = next_context[REFERENCE]
            store.put(records.user_id, request_id, metadata["sha256"], packed)
            # Verify the bytes read back from OSS and their decoded content before changing SQL.
            if expand_request(records.user_id, request_id, next_context, next_settlement,
                              store=store) != (context, settlement):
                raise HTTPException(503, "校验回合归档失败，已保留数据库副本")
            updated = next_context, next_settlement
    changed = replace_payload(records, request_id, previous, *updated) if apply else False
    return size, changed


def transfer(records, *, name=None, keep_recent=40, min_age_hours=0, limit=100,
             apply=False, restore=False, verify=False, jobs=1):
    report = {"eligible": 0, "updated": 0, "changed_during_transfer": 0, "oss_bytes": 0}
    candidates = request_ids(records, name, keep_recent, restore or verify, min_age_hours)
    if apply or verify:
        # Load credentials once before workers can race on a credentials file such as stdin.
        oss_store()
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        while room := min(jobs, limit - report["eligible"]):
            batch = list(islice(candidates, room))
            if not batch:
                break
            for entry in executor.map(
                lambda request_id: transfer_one(records, request_id, apply, restore, verify), batch
            ):
                if entry is None:
                    continue
                size, changed = entry
                report["eligible"] += 1
                report["oss_bytes"] += size
                report["updated"] += int(changed)
                report["changed_during_transfer"] += int(apply and not changed)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.getenv("FRX_DATABASE_URL"), help="数据库连接串")
    owner = parser.add_mutually_exclusive_group(required=True)
    owner.add_argument("--user-id", help="存档所属账号的编号")
    owner.add_argument("--all-users", action="store_true", help="按归属处理所有账号")
    parser.add_argument("--name", help="只处理这个名字的存档")
    parser.add_argument("--keep-recent", type=int, default=40,
                        help="每个存档按已提交和已撤回两类各保留多少最近回合")
    parser.add_argument("--min-age-hours", type=int, default=24, help="冷归档所需的最小回合年龄")
    parser.add_argument("--limit", type=int, default=100, help="本次每个账号最多处理的回合数")
    parser.add_argument("--jobs", type=int, default=1, help="并行传输数量")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--restore", action="store_true", help="将已归档数据恢复到 PostgreSQL")
    mode.add_argument("--verify", action="store_true", help="只读验证 OSS 归档")
    parser.add_argument("--apply", action="store_true", help="实际执行。默认只预览体积")
    args = parser.parse_args(argv)
    if (not args.url or args.keep_recent < 1 or args.min_age_hours < 0
            or not 1 <= args.limit <= 10000 or not 1 <= args.jobs <= 8
            or (args.verify and args.apply)):
        parser.error("需要数据库连接串，并提供有效的归档范围和任务数量")
    store = Store(args.url)
    try:
        with store.sessions() as session:
            owners = select(UserRecord.id)
            if not args.all_users:
                owners = owners.where(UserRecord.id == args.user_id)
            identities = session.scalars(owners.order_by(UserRecord.id)).all()
            if not identities and not args.all_users:
                parser.error("没有这个账号")
        totals = {}
        for user_id in identities:
            report = transfer(CardStore(user_id, store.sessions), name=args.name,
                              keep_recent=args.keep_recent, min_age_hours=args.min_age_hours,
                              limit=args.limit, apply=args.apply, restore=args.restore,
                              verify=args.verify, jobs=args.jobs)
            for key, count in report.items():
                totals[key] = totals.get(key, 0) + count
        print(json.dumps(totals, ensure_ascii=False, indent=2))
    except HTTPException as error:
        parser.exit(1, str(error.detail) + "\n")
    finally:
        store.engine.dispose()


if __name__ == "__main__":
    main()
