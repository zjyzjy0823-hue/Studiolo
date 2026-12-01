"""用节点事件库验证 Core 聊天批量入库。"""

import argparse
from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import sys

import httpx
from sqlalchemy.engine import make_url


BACKEND = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BACKEND), str(BACKEND.parent / "agent-node")]

from agent_node.core_ingest import _build_batches  # noqa: E402
from agent_node.session_events import EventStore  # noqa: E402


INGEST = "/api/v1/fleet/ingest/batch"
RECORD_LISTS = ("turns", "messages", "toolCalls", "checkpoints")


class VerifyParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse 的原始错误可回显误传到命令行的令牌。
        self.exit(1, "FAIL 参数无效，请查看 --help\n")


class ReadOnlyEventStore(EventStore):
    def __init__(self, path: Path, connection: sqlite3.Connection) -> None:
        super().__init__(path)
        self.connection = connection

    @contextmanager
    def _connection(self):
        # 复用 EventStore 的查询，绕过会创建表、设置 WAL 的初始化逻辑。
        yield self.connection

    def core_upload_cursor(self, session_id: str, epoch: str) -> tuple[int, int]:
        # 每次从头生成批次，已上传的会话也可以重放验证。
        return 0, 0


def read_batches(path: Path):
    path = path.expanduser().resolve()
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        # 按整个会话的事件数排序，选取其中有已完成回合的 epoch。
        row = db.execute("""
            WITH counts AS (SELECT session_id, COUNT(*) AS event_count FROM session_events GROUP BY session_id)
            SELECT e.session_id, e.epoch, counts.event_count
            FROM session_events AS e JOIN counts USING (session_id)
            WHERE e.type = 'turn.ended' AND e.turn_id IS NOT NULL
              AND json_extract(e.payload, '$.status') = 'completed'
            ORDER BY counts.event_count, e.session_id, e.at DESC, e.epoch
            LIMIT 1
        """).fetchone()
        if row is None:
            return 0, []
        session_id, epoch, event_count = row
        return event_count, _build_batches(ReadOnlyEventStore(path, db), session_id, epoch)


def has_delta(record: dict) -> bool:
    kind = record.get("type")
    return (
        "delta" in record
        or "deltaOutput" in record
        or record.get("isPartial") is True
        or (isinstance(kind, str) and kind.lower().endswith("delta"))
    )


def report(label: str, passed: bool) -> None:
    print(f"{'PASS' if passed else 'FAIL'} {label}", flush=True)


def main() -> int:
    parser = VerifyParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--node-db", required=True, type=Path, help="节点 SQLite 事件库路径")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--core-url", help="Core HTTP(S) 基础地址")
    target.add_argument("--core-db", help="已迁移且已注册该节点的 PostgreSQL 连接串")
    parser.add_argument("--node-token", help="节点令牌，也可通过 STUDIOLO_NODE_TOKEN 提供")
    args = parser.parse_args()
    token = args.node_token or os.environ.get("STUDIOLO_NODE_TOKEN")
    if not token:
        report("缺少节点令牌，请提供 --node-token 或 STUDIOLO_NODE_TOKEN", False)
        return 1

    # 应用日志和异常详情可能含令牌、连接串或聊天正文。
    logging.disable(logging.CRITICAL)
    stage = "只读选取会话并生成批次"
    try:
        event_count, batches = read_batches(args.node_db)
        if not batches:
            report("未能从节点事件库生成已完成回合的批次", False)
            return 1
        report(f"只读生成 {len(batches)} 批，所选会话共 {event_count} 条事件", True)

        stage = "检查批次内容"
        payloads = [json.loads(batch.body) for batch in batches]
        records = []
        for payload in payloads:
            records.extend((payload, payload["session"]))
            for name in RECORD_LISTS:
                records.extend(payload.get(name, []))
        message_keys = [row["messageKey"] for payload in payloads for row in payload.get("messages", [])]
        checks = (
            ("payload 无逐帧 delta 或部分消息", not any(map(has_delta, records))),
            ("每批每类最多 200 条", all(
                len(payload.get(name, [])) <= 200
                for payload in payloads for name in (*RECORD_LISTS, "deletedSessionIds")
            )),
            ("所有批次的 messageKey 无重复", len(message_keys) == len(set(message_keys))),
        )
        for label, passed in checks:
            report(label, passed)
        if not all(passed for _, passed in checks):
            return 1

        stage = "配置验收目标"
        if args.core_db is not None:
            url = make_url(args.core_db)
            if url.drivername not in ("postgresql", "postgresql+psycopg"):
                report("--core-db 需要 PostgreSQL 连接串", False)
                return 1
            os.environ["STUDIOLO_MODE"] = "core"
            os.environ["DATABASE_URL"] = url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)
        else:
            os.environ["STUDIOLO_MODE"] = "local"
            os.environ["DATABASE_URL"] = "sqlite://"
        # 节点鉴权只使用传入的令牌。独立进程仍需签名密钥才能载入 Core 模块。
        os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))

        stage = "Core ChatBatchInput 跨边界契约校验"
        from app.fleet.chat_ingest import ChatBatchInput

        for payload in payloads:
            ChatBatchInput.model_validate(payload)
        report(stage, True)

        stage = "连接 Core"
        if args.core_db is not None:
            from fastapi.testclient import TestClient
            from app.main import app

            # 仅调用实际 API 路由，避免验收脚本启动迁移和定时任务。
            client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
            endpoint = INGEST
        else:
            client = httpx.Client(timeout=30)
            endpoint = args.core_url.rstrip("/") + INGEST

        stage = "向 Core 发送批次"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        with closing(client):
            for index, batch in enumerate(batches, start=1):
                response = client.post(endpoint, headers=headers, content=batch.body)
                report(f"第 {index}/{len(batches)} 批 POST HTTP {response.status_code}", response.is_success)
                if not response.is_success:
                    return 1
        return 0
    except Exception as exc:
        report(f"{stage}（{type(exc).__name__}）", False)
        return 1


if __name__ == "__main__":
    sys.exit(main())
