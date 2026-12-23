"""Run integration tests in a disposable loopback-only MySQL instance."""

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pymysql


@contextmanager
def isolated_mysql():
    executable = shutil.which("mysqld")
    if not executable:
        raise RuntimeError("运行数据库集成测试需要将 MySQL 8.4+ 的 mysqld 加入 PATH")
    with tempfile.TemporaryDirectory(prefix="omnidesk-test-") as root:
        base = Path(root)
        data = base / "data"
        options = [
            executable,
            "--no-defaults",
            f"--datadir={data}",
            "--skip-log-bin",
            "--innodb-buffer-pool-size=32M",
            "--innodb-redo-log-capacity=16M",
        ]
        if os.name != "nt":
            options.extend(
                [f"--socket={base}/shop.sock", f"--pid-file={base}/shop.pid", f"--secure-file-priv={base}"]
            )
        hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run([*options, "--initialize-insecure"], check=True, timeout=90, creationflags=hidden)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        # No existing database, account or configuration file is used.
        password = secrets.token_hex(24)
        init_file = base / "init.sql"
        init_file.write_text(
            f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{secrets.token_hex(24)}';\n"
            "CREATE DATABASE omnidesk_test;\n"
            f"CREATE USER 'test_app'@'127.0.0.1' IDENTIFIED BY '{password}';\n"
            "GRANT ALL ON omnidesk_test.* TO 'test_app'@'127.0.0.1';\n"
            "GRANT SHUTDOWN ON *.* TO 'test_app'@'127.0.0.1';\n",
            encoding="ascii",
        )
        process = subprocess.Popen(
            [
                *options,
                "--bind-address=127.0.0.1",
                f"--port={port}",
                "--mysqlx=OFF",
                "--skip-name-resolve",
                f"--init-file={init_file}",
                "--console",
            ],
            creationflags=hidden,
        )
        control = None
        try:
            for _ in range(150):
                if process.poll() is not None:
                    raise RuntimeError("临时 MySQL 启动失败")
                try:
                    control = pymysql.connect(
                        host="127.0.0.1",
                        port=port,
                        user="test_app",
                        password=password,
                        database="omnidesk_test",
                        connect_timeout=1,
                        read_timeout=3,
                    )
                    break
                except pymysql.OperationalError:
                    time.sleep(0.2)
            if control is None:
                raise RuntimeError("临时 MySQL 启动超时")
            with patch.dict(
                os.environ,
                MYSQL_HOST="127.0.0.1",
                MYSQL_PORT=str(port),
                MYSQL_DATABASE="omnidesk_test",
                MYSQL_USER="test_app",
                MYSQL_PASSWORD=password,
            ):
                yield
        finally:
            try:
                if control:
                    with control.cursor() as cursor:
                        cursor.execute("SHUTDOWN")
                    control.close()
                    process.wait(timeout=15)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=15)
