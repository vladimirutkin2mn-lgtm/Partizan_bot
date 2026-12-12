import re
from hashlib import sha256

from fastapi.testclient import TestClient

from app.main import app


def test_v5_stylesheet_and_local_assets_are_served_on_all_customer_surfaces() -> None:
    client = TestClient(app)
    styles = set()
    for path, prefix, header in (
        ("/", "site", "marketing"),
        ("/start", "start", "onboarding"),
        ("/workspace", "workspace", "workspace"),
    ):
        page = client.get(path)
        revision = page.headers[f"x-partizan-{header}-revision"]
        href = f"/{prefix}/assets/customer.v5.css?v={revision}"
        assert page.text.count(href) == 1
        css = client.get(href)
        assert css.status_code == 200
        assert css.headers["content-type"].startswith("text/css")
        styles.add(css.text)

    assert len(styles) == 1
    urls = re.findall(r"url\('([^']+)'\)", styles.pop())
    assert len(urls) == 4
    for url in urls:
        assert url.startswith("/site/assets/")
        response = client.get(url)
        assert response.status_code == 200
        mime = "image/svg+xml" if url.endswith(".svg") else "font/woff"
        assert response.headers["content-type"].startswith(mime)
        assert sha256(response.content).hexdigest()[:10] in url
