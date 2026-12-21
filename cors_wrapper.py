"""Serve the ASU app with CORS headers.

The LuCI Attended Sysupgrade page runs in the browser on the router's origin
and calls this server cross-origin. The upstream app sends no CORS headers, so
the browser blocks the responses, including the 301 redirects FastAPI issues
for paths without a trailing slash.
"""

from fastapi.middleware.cors import CORSMiddleware

from asu.main import app

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "HEAD", "POST", "OPTIONS"],
    allow_headers=["*"],
)
