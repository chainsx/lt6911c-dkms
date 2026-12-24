#!/usr/bin/env python3
"""Edit only the LT6911C settings in an Armbian text environment."""
import re
import sys
from pathlib import Path

OVERLAY = "radxa-zero3-lt6911c"
WAIT_FOR_DKMS = "rkcif_clr_unready_dev"


def configure(text):
    lines = text.splitlines()
    values = {}
    for i, line in enumerate(lines):
        key, sep, value = line.partition("=")
        if sep and key in ("overlays", "user_overlays", "extraargs", "fdtfile"):
            if key in values:
                raise ValueError(f"duplicate {key} in armbianEnv.txt")
            values[key] = (i, value)

    def get(key):
        return values.get(key, (None, ""))[1]

    def put(key, value):
        if key in values:
            lines[values[key][0]] = f"{key}={value}"
        else:
            lines.append(f"{key}={value}")

    for name in (get("overlays") + " " + get("user_overlays")).split():
        if name != OVERLAY and re.search(
            r"camera|(^|[-_])(cam[0-9]*|csi[0-9]*|imx\d+|ov\d+|gc\d+|lt6911\w*)($|[-_])",
            name, re.I
        ):
            raise ValueError(f"possible CSI overlay conflict: {name}")
    overlays = [s for s in get("user_overlays").split() if s != OVERLAY]
    put("user_overlays", " ".join(overlays + [OVERLAY]))

    # The kernel processes a comma-separated list. Preserve other boot args,
    # including their original quoting, without sourcing the boot environment.
    pattern = r"(?<!\S)initcall_blacklist=([^\s]*)"
    blocked = []
    for group in re.findall(pattern, get("extraargs")):
        if not re.fullmatch(r"[A-Za-z0-9_.,-]*", group):
            raise ValueError("unsupported initcall_blacklist syntax")
        blocked.extend(item for item in group.split(",") if item)
    blocked.append(WAIT_FOR_DKMS)
    args = re.sub(pattern, "", get("extraargs")).strip()
    put("extraargs", (args + " initcall_blacklist=" + ",".join(dict.fromkeys(blocked))).strip())
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    try:
        sys.stdout.write(configure(Path(sys.argv[1]).read_text()))
    except ValueError as error:
        sys.exit(str(error))
