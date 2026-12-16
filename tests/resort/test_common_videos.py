"""Videos in the resort's common photos (owner, 2026-12-16): the property's Photos & videos card takes a video, it is
stored as a WhatsApp-ready MP4 and the bot sends it as a WhatsApp video, never twice. Without ffmpeg (these tests) an
MP4 under 16 MB is kept as it is."""

from __future__ import annotations

from test_agent_photos import keys, photo_rows, pw, run  # noqa: F401  (pw is a fixture)
from test_bot import GUEST, world  # noqa: F401  (fixture)
from test_dashboard import _png, env, login  # noqa: F401  (fixture)

from app.resort import photos as ph
from app.resort.agent import outbox
from app.resort.dashboard.deps import BASE

MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64  # an MP4's opening bytes


def test_the_property_photos_take_a_video_and_show_it(env, monkeypatch):
    monkeypatch.setattr(ph, "find_ffmpeg", lambda: None)
    repo, app, (p1, *_rest) = env
    client, token = login(app)
    url = f"{BASE}/properties/{p1.id}/photos"
    client.post(url, data={"csrf": token, "action": "upload"}, files=[("photos", ("pool.mp4", MP4, "video/mp4"))])
    resp = client.post(url, data={"csrf": token, "action": "upload"}, files=[("photos", ("a.png", _png(), "image/png"))])
    video, photo = repo.get_property(p1.id).photo_urls
    assert video.endswith(".mp4") and photo.endswith(".png") and resp.status_code == 200
    served = client.get(video, headers={"Range": "bytes=0-7"})  # phones play a video only with range requests
    assert served.status_code == 206 and served.headers["content-type"] == "video/mp4"
    page = client.get(f"{BASE}/properties/{p1.id}").text
    assert f'<video src="{video}"' in page and "Add photos or videos" in page and "video/*" in page
    assert f'<img src="{photo}"' in client.get(f"{BASE}/properties").text  # the card's picture is a photo


def test_a_room_gallery_refuses_a_video(env, monkeypatch):
    monkeypatch.setattr(ph, "find_ffmpeg", lambda: None)
    repo, app, (p1, _p2, rt1, _rt2) = env
    client, token = login(app)
    resp = client.post(f"{BASE}/properties/{p1.id}/rooms/{rt1.id}/photos", data={"csrf": token, "action": "upload"},
                       files=[("photos", ("pool.mp4", MP4, "video/mp4"))])
    assert "%21" in str(resp.url) and repo.get_room_type(rt1.id).photo_urls == []


def test_a_heic_photo_is_not_taken_for_a_video():
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00"
    assert not ph.is_video_upload(heic, "image/heic", "IMG_1.HEIC") and not ph.is_video_upload(heic)
    assert ph.is_video_upload(b"\x00\x00\x00\x14ftypqt  ") and ph.is_video_upload(b"", "", "C:\\clips\\pool.MOV")


def test_the_bot_sends_a_common_video_as_a_whatsapp_video_once(world, tmp_path, monkeypatch):
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "media" / "r.sqlite3"))
    monkeypatch.setattr(ph, "find_ffmpeg", lambda: None)
    (tmp_path / "pool.mp4").write_bytes(MP4)
    ref = ph.save_video(tmp_path / "pool.mp4")
    w = world
    w.p1.photo_urls = [ref]
    w.repo.save_property(w.p1)
    uploads = []
    real_upload = w.wa.upload_media
    monkeypatch.setattr(w.wa, "upload_media", lambda data, mime, name: uploads.append(mime) or real_upload(data, mime, name))
    assert outbox.send_photos(w.bot, GUEST, [ref]) == 1
    assert uploads == ["video/mp4"] and w.wa.sent[-1][:2] == (GUEST, "video")
    assert ref in w.bot._sent_photos(GUEST)  # logged like a photo: the next photo request does not send it again


def test_a_guest_asking_for_the_resorts_photos_gets_the_video_too(pw, tmp_path, monkeypatch):
    """The real guest path (the send_photos tool and the live outbox): the video goes in the owner's order, as a video."""
    monkeypatch.setattr(ph, "find_ffmpeg", lambda: None)
    w = pw
    (tmp_path / "pool.mp4").write_bytes(MP4)
    video = ph.save_video(tmp_path / "pool.mp4")
    w.p1.photo_urls = [*w.general, video]
    w.repo.save_property(w.p1)
    run(w, "update_enquiry", {"place": "Alleppey"})
    w.wa.sent.clear()
    _, items, _ = run(w, "send_photos", {"kind": "resort"})
    assert keys(items) == ["photos:4"] and items[0][2] == [*w.general, video]
    assert [kind for to, kind, _ in w.wa.sent if kind in ("image", "video")] == ["image", "image", "image", "video"]
    assert photo_rows(w)[-1] == video


def test_per_person_dates_send_the_common_photos_and_video_before_the_package(world, tmp_path, monkeypatch):
    """Owner, 2026-12-16: the resort's common photos and videos (not sent yet) go before the package details."""
    from test_kanthalloor_packages import call, setup
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "media" / "r.sqlite3"))
    monkeypatch.setattr(ph, "find_ffmpeg", lambda: None)
    monkeypatch.setattr(ph, "_shrink", lambda data: None)
    w = world
    setup(w)
    (tmp_path / "walk.mp4").write_bytes(MP4)
    common = [ph.save_photo(b"\x89PNG\r\n\x1a\n" + b"v" * 40), ph.save_video(tmp_path / "walk.mp4")]
    prop = w.repo.get_property(w.p2.id)
    prop.photo_urls = common
    w.repo.save_property(prop)
    _, sent = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": "2026-11-10", "check_out": "2026-11-12",
                                         "adults": 2}, said="Kanthalloor 10 nov to 12 nov 2 persons")
    keys = [k for k, _, _ in sent]
    assert keys[0] == "common_photos:2" and keys[1].startswith("package:") and sent[0][2] == common
    assert w.wa.sent[0][1] == "image" and w.wa.sent[1][1] == "video"


def test_a_stay_photo_also_in_the_common_photos_still_goes_under_the_stays_name(world, tmp_path, monkeypatch):
    """Live, 2026-12-16: the A-Frame photo was also in the common photos; sent there first, A-Frame got no label and no
    photo. It now goes only under *A-Frame*; the common send keeps the rest."""
    from test_kanthalloor_packages import call, setup
    monkeypatch.setenv("RESORT_DB_PATH", str(tmp_path / "media" / "r.sqlite3"))
    monkeypatch.setattr(ph, "_shrink", lambda data: None)
    w = world
    doc = setup(w)
    view, aframe = ph.save_photo(b"\x89PNG\r\n\x1a\n" + b"view" * 9), ph.save_photo(b"\x89PNG\r\n\x1a\n" + b"af" * 9)
    from app.resort import packages
    packages.stay_for(doc, "A-Frame")["photos"] = [{"ref": aframe}]
    w.repo.save_package_doc(w.p2.id, doc, expected_version=w.repo.get_property(w.p2.id).packages_version)
    prop = w.repo.get_property(w.p2.id)
    prop.photo_urls = [view, aframe]
    w.repo.save_property(prop)
    _, sent = call(w, "update_enquiry", {"place": "Kanthalloor", "check_in": "2026-11-10", "check_out": "2026-11-12",
                                         "adults": 2}, said="Kanthalloor 10 nov to 12 nov 2 persons")
    by_key = {k: (t, refs) for k, t, refs in sent}
    assert by_key["common_photos:1"][1] == [view]
    label = next(k for k, t, _ in sent if t == "*A-Frame*")
    assert by_key[label.replace("stay_label", "stay_photos")][1] == [aframe]
