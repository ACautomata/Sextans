"""Write packages/contracts JSON Schema snapshots."""

import json
from pathlib import Path

from sextans.contracts import SchemaExporter


def main() -> None:
    out = Path(__file__).resolve().parents[5] / "packages" / "contracts" / "schemas"
    out.mkdir(parents=True, exist_ok=True)
    for name, schema in SchemaExporter.export().items():
        (out / name).write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
        print(f"wrote {out / name}")


if __name__ == "__main__":
    main()
