"""Photo galleries: captions and move up / down, for property and room-type photos. Three targeted tests."""

from __future__ import annotations

from test_dashboard import _png, env, login  # noqa: F401  (fixture)

from app.resort.dashboard.deps import BASE


def test_caption_and_move_persist_for_property_photos(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    url = f"{BASE}/properties/{p1.id}/photos"
    files = [("photos", ("a.png", _png(), "image/png")), ("photos", ("b.png", _png(), "image/png"))]
    client.post(url, data={"csrf": token, "action": "upload", "caption": "Beach"}, files=files)
    first, second = repo.get_property(p1.id).photo_urls
    infos = repo.photo_infos()
    assert infos[first]["caption"] == "Beach" and infos[second]["caption"] == "Beach"  # upload caption kept

    client.post(url, data={"csrf": token, "action": "caption", "ref": first, "caption": "Courtyard"})
    assert repo.photo_infos()[first]["caption"] == "Courtyard"  # per photo, blank would clear it

    client.post(url, data={"csrf": token, "action": "move", "step": "down", "ref": first})
    assert repo.get_property(p1.id).photo_urls == [second, first]  # order saved
    client.post(url, data={"csrf": token, "action": "move", "step": "up", "ref": first})
    assert repo.get_property(p1.id).photo_urls == [first, second]
    client.post(url, data={"csrf": token, "action": "move", "step": "up", "ref": first})  # cover can't move further
    assert repo.get_property(p1.id).photo_urls == [first, second]


def test_room_page_shows_captions_and_move_controls(env):
    repo, app, (p1, p2, rt1, rt2) = env
    client, token = login(app)
    room_url = f"{BASE}/properties/{p1.id}/rooms/{rt1.id}/photos"
    client.post(room_url, data={"csrf": token, "action": "upload", "caption": "Sea view balcony"},
                files=[("photos", ("a.png", _png(), "image/png"))])
    page = client.get(f"{BASE}/properties/{p1.id}/rooms/{rt1.id}").text
    assert "Sea view balcony" in page  # the caption is shown and editable
    assert 'name="step" value="up"' not in page  # a single photo (the cover) has nothing to move
    client.post(room_url, data={"csrf": token, "action": "upload", "caption": ""},
                files=[("photos", ("b.png", _png(), "image/png"))])
    page = client.get(f"{BASE}/properties/{p1.id}/rooms/{rt1.id}").text
    assert 'name="step" value="down"' in page and 'name="step" value="up"' in page


def test_caption_changes_need_csrf_and_the_property_owner(env):
    repo, app, (p1, p2, rt1, rt2) = env
    owner, token = login(app)
    owner.post(f"{BASE}/properties/{p1.id}/photos", data={"csrf": token, "action": "upload"},
               files=[("photos", ("a.png", _png(), "image/png"))])
    ref = repo.get_property(p1.id).photo_urls[0]
    url = f"{BASE}/properties/{p1.id}/photos"
    assert owner.post(url, data={"csrf": "wrong", "action": "caption", "ref": ref, "caption": "X"}).status_code == 403
    assert repo.photo_infos().get(ref, {}).get("caption", "") == ""  # rejected, nothing saved
    manager, mtoken = login(app, "mgr@x.com", "manager-pass-1")  # manager is assigned to p1 only, not p2
    other = f"{BASE}/properties/{p2.id}/photos"
    manager.post(other, data={"csrf": mtoken, "action": "caption", "ref": ref, "caption": "Hijack"})
    assert repo.photo_infos().get(ref, {}).get("caption", "") == ""  # another property's photos are not theirs
