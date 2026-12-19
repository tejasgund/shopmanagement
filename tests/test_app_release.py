"""GET /api/app/latest - the newest Android app from GitHub Releases (faked)."""

import pytest

from services import app_release

RELEASE = {"tag_name": "v1.0.12", "published_at": "2026-12-19T06:00:00Z",
           "html_url": "https://github.com/o/r/releases/tag/v1.0.12",
           "assets": [{"name": "ShopManagement-v1.0.12-playstore.aab", "size": 9, "browser_download_url": "x.aab"},
                      {"name": "ShopManagement.apk", "size": 7340032,
                       "browser_download_url": "https://github.com/o/r/releases/download/v1.0.12/ShopManagement.apk"}]}


@pytest.fixture
def gh(monkeypatch):
    calls = []
    answer = {"status": 200, "data": RELEASE}
    def fake(url):
        calls.append(url)
        if answer["status"] == "down":
            raise OSError("no network")
        return answer["status"], answer["data"]
    monkeypatch.setattr(app_release, "_http", fake)
    app_release.clear_cache()
    yield calls, answer
    app_release.clear_cache()


def test_latest_is_public_and_cached(client, db, gh):
    calls, _ = gh
    r = client.get("/api/app/latest")
    assert r.status_code == 200
    d = r.json()
    assert d == {"available": True, "version": "1.0.12", "size_mb": 7.0, "published_at": "2026-12-19T06:00:00Z",
                 "url": "https://github.com/o/r/releases/download/v1.0.12/ShopManagement.apk",
                 "page_url": "https://github.com/o/r/releases/tag/v1.0.12"}
    client.get("/api/app/latest")
    assert calls == ["https://api.github.com/repos/tejasgund/shopmanagement-frontend/releases/latest"]


def test_no_release_and_github_down(client, db, gh):
    calls, answer = gh
    answer["status"] = 404
    assert client.get("/api/app/latest").json()["available"] is False
    app_release.clear_cache()
    answer["status"] = 200
    assert client.get("/api/app/latest").json()["available"]
    # GitHub hiccup after the cache expired: the last good answer is kept
    for k in list(app_release._cache):
        app_release._cache[k] = (0, app_release._cache[k][1])
    answer["status"] = "down"
    assert client.get("/api/app/latest").json()["version"] == "1.0.12"


def test_blank_repo_hides_it_and_bad_repo_refused(client, db, gh, admin_auth):
    r = client.put("/api/settings", headers=admin_auth, json={"values": {"app.android_release_repo": "not a repo"}})
    assert r.status_code == 400
    client.put("/api/settings", headers=admin_auth, json={"values": {"app.android_release_repo": ""}})
    assert client.get("/api/app/latest").json() == {"available": False, "reason": "Not configured"}
