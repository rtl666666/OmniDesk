"""Offline syntax checks for alert rules and dashboards. Install PyYAML and promql-parser."""

import json
from pathlib import Path

import yaml
from promql_parser import parse


def main():
    root = Path(__file__).resolve().parents[1] / "config"
    for path in root.rglob("*.yml"):
        yaml.safe_load(path.read_text(encoding="utf8"))
    rules = yaml.safe_load((root / "alerts/shop.yml").read_text(encoding="utf8"))["groups"][0]["rules"]
    panels = json.loads((root / "grafana/shop/overview.json").read_text(encoding="utf8"))["panels"]
    for rule in rules:
        parse(rule["expr"])
    for panel in panels:
        for target in panel["targets"]:
            parse(target["expr"])
    print(f"Validated {len(rules)} Prometheus rules and {len(panels)} Grafana panels")


if __name__ == "__main__":
    main()
