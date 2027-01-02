"""Refuse built-in-browser navigation to a site the fleet route table marks identity-browser-only.

The built-in browser has no account session, and shopping sites block it (eBay: 12 of 12 page loads,
t_4b0d820b). The route decision belongs to the fleet home's ``scripts/browsers/browser_route.py pick``,
which this module runs as a subprocess: the home tree is never imported, and an install without that
script browses as before. Only a ``refuse-builtin`` line refuses (the table marks shopping sites). It follows
``R2 <identity> <class>``, or stands alone when the table has no login to give (banned, retired, or several and none
is the default): the site is no more public then. A route without that line, or any lookup failure, allows.
"""
from __future__ import annotations

import logging
import re
import subprocess
import sys
from typing import Optional
from urllib.parse import urlsplit

from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)

_PICK_TIMEOUT_S = 5.0  # measured 0.2 s on the Studio; past this the lookup counts as failed
# The R2 pair counts on any line (a banner may come first); the marker alone only as the first line.
_REFUSED_ROUTE = re.compile(r"^R2 (id-[a-z0-9-]+) (read|act)\nrefuse-builtin$|\Arefuse-builtin$", re.MULTILINE)


def identity_route_error(url: str) -> Optional[str]:
    """The refusal text when the fleet route table marks ``url``'s site refuse-builtin, else None."""
    script = get_default_hermes_root() / "scripts" / "browsers" / "browser_route.py"
    try:
        parts = urlsplit(url)
        if not parts.hostname or not script.is_file():
            return None
        # Host and path only (a cart/checkout path is class act): queries and userinfo can hold secrets.
        site = f"https://{parts.hostname}{parts.path}"
        r = subprocess.run([sys.executable, str(script), "pick", f"--site={site}"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=_PICK_TIMEOUT_S, check=False)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        logger.warning("browser identity route lookup failed, navigation allowed: %s", type(e).__name__)
        return None
    route = _REFUSED_ROUTE.search(r.stdout)
    if route is None:
        if r.returncode and not r.stdout.startswith("R2 "):
            logger.warning("browser identity route lookup gave no route (rc=%s), navigation allowed", r.returncode)
        return None
    identity, klass = route.groups()
    notes = " ".join(r.stderr.split())[:600]  # other accounts of the site, or why the container is not ready
    if identity is None:
        return (f"Refused: {parts.hostname} needs an identity browser and the route table names none. The built-in "
                f"browser is signed out and was not opened. Do not use a host browser or another account instead"
                + (f" (route notes: {notes})" if notes else ""))
    return (f"Refused: {parts.hostname} has an identity browser, {identity}. The built-in browser is signed out "
            f"and was not opened. Lease the identity browser instead: "
            f"browserctl with {identity} --class {klass} -- <cmd>" + (f" (route notes: {notes})" if notes else ""))
