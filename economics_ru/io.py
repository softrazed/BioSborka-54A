"""JSON and CSV adapters shared by the command-line and HTTP interfaces."""

import csv
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from .model import SCENARIOS


PACKAGE_DIR = Path(__file__).resolve().parent
EXAMPLE_IDS = ("rucaparib", "case-reference")


def read_json(data):
    def unique_object(pairs):
        record = {}
        for key, value in pairs:
            if key in record:
                raise ValueError(f"Повторяющийся ключ JSON: {key}")
            record[key] = value
        return record

    def invalid_constant(token):
        raise ValueError(f"Значение {token} недопустимо в JSON.")

    try:
        return json.loads(data, parse_float=Decimal, parse_constant=invalid_constant,
                          object_pairs_hook=unique_object)
    except InvalidOperation as error:
        raise ValueError("Число вне поддерживаемого формата.") from error


def load_example(example_id):
    if example_id not in EXAMPLE_IDS:
        raise ValueError(f"Неизвестный пример: {example_id}")
    return read_json((PACKAGE_DIR / "examples" / f"{example_id}.json").read_bytes())


def write_csv(result, stream):
    columns = (
        "candidate_id", "cohort_id", "forecast_year", "scenario", "launch_month", "month",
        "eligible_patients", "accessible_patients", "new_patients", "continuing_patients",
        "active_patients", "packs", "net_revenue_rub",
    )
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    for scenario_id in SCENARIOS:
        scenario = result["scenarios"][scenario_id]
        for row in scenario["months"]:
            writer.writerow({
                "candidate_id": result["candidate_id"],
                "cohort_id": result["cohort_id"],
                "forecast_year": result["forecast_year"],
                "scenario": scenario_id,
                "launch_month": scenario["launch_month"],
                **row,
            })
