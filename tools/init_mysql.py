"""Provision private Compose settings once. Never rotate an existing volume's passwords."""

import os
import secrets
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent.parent
    if (root / ".env.shop").exists() != (root / ".env.shop.root").exists():
        raise SystemExit("商城库配置不完整，请恢复已有配置文件。")
    for name, values in {
        ".env.redis": "REDIS_PASSWORD=" + secrets.token_hex(20),
        ".env.grafana": "GF_SECURITY_ADMIN_PASSWORD=" + secrets.token_hex(20),
        ".env.shop": "MYSQL_DATABASE=shop\nMYSQL_USER=shop\nMYSQL_PASSWORD=" + secrets.token_hex(28),
        ".env.shop.root": "MYSQL_ROOT_PASSWORD=" + secrets.token_hex(28),
        ".env.gateway": "SHOP_KEY=" + secrets.token_hex(28),
        ".env.staff": "SHOP_SUPPORT_PASSWORD="
        + secrets.token_hex(12)
        + "\nSHOP_REVIEW_PASSWORD="
        + secrets.token_hex(12)
        + "\nSHOP_OTHER_PASSWORD="
        + secrets.token_hex(12),
        ".env.demo": "OMNIDESK_ADMIN_PASSWORD="
        + secrets.token_hex(16)
        + "\nSHOP_DEMO_PASSWORD="
        + secrets.token_hex(10),
    }.items():
        path = root / name
        if not path.exists():
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
                out.write(values + "\n")
    app = root / ".env.mysql"
    admin = root / ".env.mysql.root"
    if app.exists() or admin.exists():
        if not (app.is_file() and admin.is_file()):
            raise SystemExit("MySQL 配置不完整，请恢复已有配置文件。")
        print("使用已有 MySQL 配置。")
        return
    for target, content in (
        (app, "MYSQL_DATABASE=omnidesk\nMYSQL_USER=omnidesk\nMYSQL_PASSWORD="),
        (admin, "MYSQL_ROOT_PASSWORD="),
    ):
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(content + secrets.token_hex(32) + "\n")
    print("已生成 .env.mysql 和 .env.mysql.root，请单独备份并勿提交。")


if __name__ == "__main__":
    main()
