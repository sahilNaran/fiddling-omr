# SPDX-License-Identifier: AGPL-3.0-or-later
"""Starts the service. Jobs live in this one process, so it must never run more than one."""

import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",  # noqa: S104
        port=int(os.environ.get("PORT", "8080")),
        workers=1,
        access_log=False,
        log_level="info",
    )
