"""emet-cli payload: prints the last turn exactly as it left the app, or would have in a dry run. Sends nothing."""

from __future__ import annotations

import json
from pathlib import Path

from emet_cli._project import PAYLOAD_FILE

HOW = f'Pass on_payload=emet_sdk.write_payload_file("{PAYLOAD_FILE}") to emet_sdk.configure(), then send one question.'


def payload(root: Path) -> tuple[int, str]:
    """Returns the exit code and what to print: the payload as JSON, or how to get one."""
    path = root / PAYLOAD_FILE
    if path.is_symlink() or path.parent.is_symlink():
        return 1, f"{PAYLOAD_FILE} is a symlink, so it was not read. {HOW}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 1, f"No payload has been written yet. {HOW}"
    except (OSError, ValueError) as error:
        return 1, f"{PAYLOAD_FILE} could not be read ({error}). {HOW}"
    return 0, json.dumps(data, indent=2, ensure_ascii=False)
