#!/bin/sh
set -eu
python tools/init_mysql.py
docker compose up -d --wait
