"""Private Granian entry point. Keep SearXNG's own WSGI app and initialization."""

from bing_transport import install, install_google
from searx import webapp
from searx.network.network import Network
from searx.search.processors import PROCESSORS
from searx.search.processors.online import OnlineProcessor

app = webapp.app
install(webapp, OnlineProcessor, Network)
install_google(webapp, OnlineProcessor, Network, PROCESSORS)


@app.after_request
def trace_capability(response):
    if webapp.sxng_request.path == "/config":
        response.headers["X-Partizan-Bing-Trace"] = "1"
        response.headers["X-Partizan-Google-Trace"] = "1"
    return response
