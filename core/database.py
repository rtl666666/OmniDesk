"""MySQL persistence shared by the API, knowledge, audit and trace stores."""

import os

from sqlalchemy import URL, create_engine
from sqlalchemy.engine import Engine

# Case-sensitive keys preserve existing user, group, and step identifiers.
_TABLES = {
    "eval_reviews": """request_id char(36) PRIMARY KEY, trigger_reason varchar(32) NOT NULL,
        state varchar(12) NOT NULL DEFAULT 'pending', scenario TEXT, reviewer varchar(48),
        reviewed double, INDEX review_queue(state,reviewed)""",
    "service_turns": """request_id char(36) primary key, owner varchar(48) not null,
        issue char(36) not null, turn_no int not null, intent varchar(28), outcome varchar(24),
        created double, index by_issue(issue,created),index recent(created)""",
    "handoffs": """id char(36) primary key, buyer varchar(48) not null, revision bigint not null,
        reason varchar(24),summary text, state varchar(16),next_try double, attempts int default 0,
        index retry(state,next_try)""",
    "feedback": """request_id char(36) primary key, helpful boolean not null, topic varchar(30),created double""",
    "qa_jobs": """id CHAR(36) PRIMARY KEY, rid CHAR(36) NOT NULL, baseline CHAR(36),
        generation BIGINT NOT NULL, owner VARCHAR(48) NOT NULL, trace CHAR(36) NOT NULL,
        state VARCHAR(20) NOT NULL, lease CHAR(36), expires DOUBLE NOT NULL DEFAULT 0,
        attempts INT NOT NULL DEFAULT 0, created DOUBLE NOT NULL, report LONGTEXT,
        UNIQUE KEY qa_once(rid,generation), INDEX qa_pending(state,expires,created)""",
    "qa_heads": """scope VARCHAR(48) PRIMARY KEY, active_id CHAR(36),
        generation BIGINT NOT NULL DEFAULT 0""",
    "qa_releases": """id CHAR(36) PRIMARY KEY, scope VARCHAR(48) NOT NULL,
        body LONGTEXT NOT NULL, author VARCHAR(48) NOT NULL, base_generation BIGINT NOT NULL""",
    "qa_checks": """rid CHAR(36) PRIMARY KEY, report LONGTEXT NOT NULL""",
    "qa_events": """seq BIGINT AUTO_INCREMENT PRIMARY KEY, scope VARCHAR(48) NOT NULL,
        rid CHAR(36) NOT NULL, action VARCHAR(16) NOT NULL, actor VARCHAR(48) NOT NULL,
        generation BIGINT NOT NULL, reason VARCHAR(120) NOT NULL, trace VARCHAR(64) NOT NULL,
        created DOUBLE NOT NULL, INDEX qa_scope(scope,seq), INDEX qa_version(rid,action)""",
    "users": """
        username VARCHAR(48) PRIMARY KEY, salt VARBINARY(16) NOT NULL,
        verifier VARBINARY(32) NOT NULL, role VARCHAR(16) NOT NULL,
        groups_json TEXT NOT NULL, active BOOLEAN NOT NULL,
        revision BIGINT NOT NULL DEFAULT 1, INDEX admins(role, active)""",
    "sessions": """
        id CHAR(64) PRIMARY KEY, username VARCHAR(48) NOT NULL, expires DOUBLE NOT NULL,
        INDEX session_expiry(expires), FOREIGN KEY(username) REFERENCES users(username)""",
    "audit": """
        seq BIGINT AUTO_INCREMENT PRIMARY KEY, ts DOUBLE NOT NULL, actor VARCHAR(48) NOT NULL,
        subject VARCHAR(48) NOT NULL, changes TEXT NOT NULL, INDEX subject_time(subject,ts)""",
    "trace_events": """
        seq BIGINT AUTO_INCREMENT PRIMARY KEY, trace_id VARCHAR(64) NOT NULL,
        owner VARCHAR(48) NOT NULL, ts DOUBLE NOT NULL, payload LONGTEXT NOT NULL,
        INDEX trace_time(trace_id,ts), INDEX trace_access(trace_id,owner,ts)""",
    "skill_versions": """
        name VARCHAR(512) NOT NULL, version VARCHAR(128) NOT NULL, content_hash CHAR(64) NOT NULL,
        owner TEXT NOT NULL, effective_from VARCHAR(64) DEFAULT '', effective_until VARCHAR(64) DEFAULT '',
        path TEXT NOT NULL, loaded_at DOUBLE NOT NULL,
        PRIMARY KEY(name,version,content_hash), INDEX skill_time(loaded_at)""",
}


def mysql_engine() -> Engine:
    password = os.getenv("MYSQL_PASSWORD")
    if not password:
        raise RuntimeError("请配置 MYSQL_PASSWORD")
    url = URL.create(
        "mysql+pymysql",
        username=os.getenv("MYSQL_USER", "omnidesk"),
        password=password,
        host=os.getenv("MYSQL_HOST", "127.0.0.1"),
        port=int(os.getenv("MYSQL_PORT", "3306")),
        database=os.getenv("MYSQL_DATABASE", "omnidesk"),
        query={"charset": "utf8mb4"},
    )
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_size=10,
        max_overflow=10,
        pool_timeout=5,
        isolation_level="READ COMMITTED",
        hide_parameters=True,
        connect_args={"connect_timeout": 5, "read_timeout": 10, "write_timeout": 10, "binary_prefix": True},
    )


def initialize(engine: Engine):
    with engine.begin() as db:
        for table, columns in _TABLES.items():
            db.exec_driver_sql(
                f"CREATE TABLE IF NOT EXISTS {table} ({columns}) "
                "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"
            )
