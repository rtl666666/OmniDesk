"""One-time offline import from a legacy SQLite snapshot into an empty MySQL database."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv

from core.database import initialize, mysql_engine

# Only these columns are migrated. MySQL generates sequence numbers in SQLite rowid order.
COLUMNS = {
    "users": "username salt verifier role groups_json active revision",
    "sessions": "id username expires",
    "audit": "ts actor subject changes",
    "trace_events": "trace_id owner ts payload",
    "skill_versions": "name version content_hash owner effective_from effective_until path loaded_at",
    "workflows": "id owner conv_id message status created updated",
    "workflow_steps": "workflow_id id description dependencies status result lease_until",
    "workflow_events": "workflow_id ts actor action detail",
}


# Offline archival tables only, never loaded by the storefront.
ARCHIVE = {
    "workflows": """
        id CHAR(36) PRIMARY KEY, owner VARCHAR(48) NOT NULL, conv_id TEXT NOT NULL,
        message TEXT NOT NULL, status VARCHAR(32) NOT NULL, created DOUBLE NOT NULL,
        updated DOUBLE NOT NULL, INDEX owner_time(owner,updated)""",
    "workflow_steps": """
        seq BIGINT AUTO_INCREMENT PRIMARY KEY, workflow_id CHAR(36) NOT NULL, id VARCHAR(48) NOT NULL,
        description TEXT NOT NULL, dependencies TEXT NOT NULL, status VARCHAR(32) NOT NULL,
        result LONGTEXT NOT NULL, lease_until DOUBLE NOT NULL DEFAULT 0,
        UNIQUE KEY workflow_step(workflow_id,id), INDEX step_order(workflow_id,seq),
        FOREIGN KEY(workflow_id) REFERENCES workflows(id)""",
    "workflow_events": """
        seq BIGINT AUTO_INCREMENT PRIMARY KEY, workflow_id CHAR(36) NOT NULL, ts DOUBLE NOT NULL,
        actor VARCHAR(48) NOT NULL, action VARCHAR(64) NOT NULL, detail TEXT NOT NULL,
        INDEX workflow_time(workflow_id,ts), FOREIGN KEY(workflow_id) REFERENCES workflows(id)""",
}


def migrate(path: Path, engine):
    if not path.is_file():
        raise ValueError("旧库文件不存在，请确认备份路径")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "users" not in tables or not source.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            raise ValueError("未发现旧版账号，请检查源文件")
        initialize(engine)
        counts = {}
        with engine.begin() as db:
            for name, ddl in ARCHIVE.items():
                db.exec_driver_sql(
                    f"CREATE TABLE IF NOT EXISTS {name} ({ddl}) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"
                )
            for table in COLUMNS:
                if db.exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1").first():
                    raise ValueError(f"目标表 {table} 非空，已停止，未覆盖数据")
            for table, fields in COLUMNS.items():
                if table not in tables:
                    continue
                columns = fields.split()
                available = {r[1] for r in source.execute(f"PRAGMA table_info({table})")}
                selected = [c for c in columns if c in available]
                missing = set(columns) - available - {"lease_until", "effective_from", "effective_until"}
                if missing:
                    raise ValueError(f"旧版 {table} 表结构不匹配，已中止")
                names = ",".join(selected)
                rows = source.execute(f"SELECT {names} FROM {table} ORDER BY rowid")
                insert = f"INSERT INTO {table}({names}) VALUES({','.join(['%s'] * len(selected))})"
                total = 0
                while batch := rows.fetchmany(200):
                    db.exec_driver_sql(insert, batch)
                    total += len(batch)
                if db.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").scalar_one() != total:
                    raise RuntimeError(f"{table} 行数不匹配")
                counts[table] = total
            if not db.exec_driver_sql(
                "SELECT 1 FROM users WHERE role='admin' AND active=1 LIMIT 1"
            ).first():
                raise ValueError("源库缺少启用中的管理员，已回滚")
        return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    load_dotenv()
    target = mysql_engine()
    try:
        print("导入完成，核对行数", migrate(args.source, target))
    finally:
        target.dispose()
