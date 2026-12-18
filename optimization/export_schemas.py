"""Publish the GitOps JSON Schema artifacts to an explicitly selected local directory."""
import argparse
import json
from pathlib import Path

from .contracts import CalibrationValues, DeploymentIntent, PromotedWorkload

SCHEMAS = {"deployment-intent": DeploymentIntent, "promoted-workload": PromotedWorkload,
           "calibration-values": CalibrationValues}


def export(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    for name, contract in SCHEMAS.items():
        schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", **contract.model_json_schema()}
        # Git artifacts are full dumps of the contracts, including version and kind.
        for component in (schema, *schema.get("$defs", {}).values()):
            if "properties" in component:
                component["required"] = sorted(set(component["properties"]) - {"revalidation"})
        (directory / f"{name}.v1.json").write_text(
            json.dumps(schema, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="\n",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    export(parser.parse_args().directory)

