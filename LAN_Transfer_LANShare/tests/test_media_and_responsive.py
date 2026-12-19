import io
from pathlib import Path

from lanshare.cloud_room import InMemoryCloudHub
from lanshare.super_admin import SuperAdminManager
import lanshare.web_app as lanshare_web_app
from lanshare.web_app import create_lanshare_ui_app

# Minimal valid 1x1 PNG bytes
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_cloud_inline_image_preview_and_caption(tmp_path: Path):
    hub = InMemoryCloudHub()
    admin = SuperAdminManager(state_file=tmp_path / "sa_media.json")
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "app",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    c = app.test_client()

    ja = c.post("/api/cloud/join", json={"room": "PIC1", "display_name": "Alice"}).get_json()
    jb = c.post("/api/cloud/join", json={"room": "PIC1", "display_name": "Bob"}).get_json()
    aid, bid = ja["client_id"], jb["client_id"]

    # Direct image upload with generic octet-stream MIME should infer image/png and preserve caption
    up = c.post("/api/cloud/upload/direct", data={
        "file": (io.BytesIO(TINY_PNG), "sunset.png", "application/octet-stream"),
        "room": "PIC1",
        "client_id": aid,
        "sender_name": "Alice",
        "recipient_id": bid,
        "caption": "Look at this sunset!",
    })
    assert up.status_code == 200
    body = up.get_json()
    msg = body["message"]
    assert msg["file_name"] == "sunset.png"
    assert msg["file_mime"] == "image/png"
    assert msg["caption"] == "Look at this sunset!"
    assert msg["text"] == "Look at this sunset!"

    fid = body["file_id"]
    inline_res = c.get(f"/api/cloud/download/{fid}?inline=1")
    assert inline_res.status_code == 200
    assert inline_res.mimetype == "image/png"
    assert inline_res.headers["Content-Disposition"].startswith("inline;")
    assert inline_res.data == TINY_PNG

    dl_res = c.get(f"/api/cloud/download/{fid}")
    assert dl_res.status_code == 200
    assert dl_res.headers["Content-Disposition"].startswith("attachment;")


def test_local_inline_media_and_picked_preview(tmp_path: Path, monkeypatch):
    app = create_lanshare_ui_app(base_dir=tmp_path, auto_start_rx=False)
    c = app.test_client()

    # Browser upload of a PNG on local Wi-Fi exposes inline preview_url and media endpoint
    up = c.post("/local/lanshare/upload", data={
        "file": (io.BytesIO(TINY_PNG), "photo.png"),
        "sender_name": "Phone",
        "caption": "From my phone",
    })
    assert up.status_code == 200
    assert up.get_json()["mime"] == "image/png"

    st = c.get("/local/lanshare/status").get_json()
    msgs = [m for m in st["messages"] if m.get("file_name") == "photo.png"]
    assert len(msgs) == 1
    m = msgs[0]
    assert m["file_mime"] == "image/png"
    assert m["caption"] == "From my phone"
    assert m["preview_url"].endswith("?inline=1")

    inline_dl = c.get(m["preview_url"])
    assert inline_dl.status_code == 200
    assert inline_dl.mimetype == "image/png"
    assert inline_dl.data == TINY_PNG

    media_res = c.get(f"/local/lanshare/media/{m['id']}")
    assert media_res.status_code == 200
    assert media_res.mimetype == "image/png"
    assert media_res.data == TINY_PNG

    # Desktop native file picker registers preview allowlist and blocks arbitrary unpicked paths
    sample_img = tmp_path / "picked.png"
    sample_img.write_bytes(TINY_PNG)
    other_img = tmp_path / "unpicked.png"
    other_img.write_bytes(TINY_PNG)

    monkeypatch.setattr(lanshare_web_app, "_pick_dialog", lambda folder=False: str(sample_img))
    picked = c.post("/local/lanshare/pick-file").get_json()
    assert picked["mime"] == "image/png"
    assert picked["preview_url"].startswith("/local/lanshare/preview-path?path=")

    prev_ok = c.get(picked["preview_url"])
    assert prev_ok.status_code == 200
    assert prev_ok.mimetype == "image/png"
    assert prev_ok.data == TINY_PNG

    prev_denied = c.get(f"/local/lanshare/preview-path?path={other_img}")
    assert prev_denied.status_code == 403


def test_whatsapp_media_preview_and_responsive_ui_invariants():
    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")

    # Strictly offline assets (zero external URLs)
    for text in (html, css):
        assert "http://" not in text and "https://" not in text and "cdn" not in text.lower()

    # Inline media bubbles, pre-send preview, E2EE auto-decrypt, and full-screen lightbox
    for token in (
        "id=\"media-lightbox\"",
        "id=\"attach-media-stage\"",
        "id=\"attach-img-preview\"",
        "wa-media-img",
        "wa-media-video",
        "media-bubble",
        "decryptedMediaCache",
        "_ensureDecryptedMediaUrl",
        "openMediaLightbox",
        "toggleChatMoreMenu",
        "visualViewport",
    ):
        assert token in html

    # Multi-device responsiveness: tablets, dual-screen foldables, phones, narrow cover screens, landscape
    for css_token in (
        "var(--app-height, 100dvh)",
        "@media (horizontal-viewport-segments: 2)",
        "@media (max-width: 1024px)",
        "@media (max-width: 679px)",
        "@media (max-width: 400px)",
        "@media (max-width: 330px)",
        "@media (max-height: 500px) and (orientation: landscape)",
        ".media-lightbox",
        ".wa-media-img",
        ".chat-more-menu",
    ):
        assert css_token in css

    # Anti-blink incremental DOM patching, opt-in group members, local IndexedDB media vault & opposite-side call toast guard
    assert 'class="cg-mem-chk" value="${esc(p.ip)}" checked' not in html
    for token in (
        "function _msgRenderSig(",
        "function _buildMsgRowHtml(",
        "dataset.renderSig",
        "removed_groups",
        "updateCreateGroupCount",
        "const LocalMediaDB =",
        "LANShareMediaVaultV1",
        "callUiGuardUntil",
        "_setCallUiActive",
        "const MAX_PINNED_CHATS = 5;",
        "onChatRowPointerDown",
        "bulkTogglePinSelected",
        "bulkDeleteSelected",
        "list-select-bar",
        "/delete",
    ):
        assert token in html
    assert "body.in-call-ui .toast-stack" in css
    assert ".list-select-bar" in css
    assert ".pin-badge" in css

    # Profile picture upload/sync + Google Meet / Zoom open-link group meetings
    for token in (
        'id="profile-avatar-preview"',
        'id="profile-pic-input"',
        "handleProfileAvatarFile",
        "_compressAvatarImage",
        "avatarInnerHtml",
        'id="meet-overlay"',
        'id="meet-lobby-modal"',
        "startGroupMeetingForActiveChat",
        "openMeetLobbyByCode",
        "copyMeetJoinLink",
        "toggleMeetScreen",
    ):
        assert token in html
    for css_token in (
        ".profile-avatar-stage",
        ".meet-overlay",
        ".meet-grid",
        ".meet-invite-card",
    ):
        assert css_token in css


def test_group_strict_visibility_and_removed_member_sync(tmp_path: Path):
    state_file = tmp_path / "group_priv_state.json"
    hub = InMemoryCloudHub(state_file=str(state_file))
    admin = SuperAdminManager(state_file=tmp_path / "sa_grp_priv.json")
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "app",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    c = app.test_client()

    ja = c.post("/api/cloud/join", json={"room": "PRIV1", "display_name": "Alice"}).get_json()
    jb = c.post("/api/cloud/join", json={"room": "PRIV1", "display_name": "Bob"}).get_json()
    jc = c.post("/api/cloud/join", json={"room": "PRIV1", "display_name": "Charlie"}).get_json()
    aid, bid, cid = ja["client_id"], jb["client_id"], jc["client_id"]

    # Alice creates a private group with ONLY Bob (NOT Charlie)
    cg = c.post("/api/cloud/groups/create", json={
        "room": "PRIV1",
        "client_id": aid,
        "creator_name": "Alice",
        "name": "Secret Duo",
        "member_ids": [bid],
    })
    assert cg.status_code == 200
    gid = cg.get_json()["group"]["id"]

    st_a = c.get(f"/api/cloud/status?room=PRIV1&client_id={aid}").get_json()
    st_b = c.get(f"/api/cloud/status?room=PRIV1&client_id={bid}").get_json()
    st_c = c.get(f"/api/cloud/status?room=PRIV1&client_id={cid}").get_json()
    assert [g["id"] for g in st_a["groups"]] == [gid]
    assert [g["id"] for g in st_b["groups"]] == [gid]
    assert st_c["groups"] == []
    assert st_c["removed_groups"] == []

    # Alice removes Bob -> Bob immediately loses group in `groups` AND gets `gid` in `removed_groups`
    rm = c.post(f"/api/cloud/groups/{gid}/members/remove", json={
        "room": "PRIV1",
        "client_id": aid,
        "target_id": bid,
    })
    assert rm.status_code == 200
    st_b_after = c.get(f"/api/cloud/status?room=PRIV1&client_id={bid}").get_json()
    assert st_b_after["groups"] == []
    assert gid in st_b_after["removed_groups"]

    # Warm hub restart preserves removal tombstone so removed member still cannot view group
    hub2 = InMemoryCloudHub(state_file=str(state_file))
    st_b_warm = hub2.get_room_state("PRIV1", bid)
    assert st_b_warm["groups"] == []
    assert gid in st_b_warm["removed_groups"]

    # Re-adding Bob clears `removed_groups` and restores visibility for Bob (still hidden from Charlie)
    add_back = c.post(f"/api/cloud/groups/{gid}/members/add", json={
        "room": "PRIV1",
        "client_id": aid,
        "member_ids": [bid],
    })
    assert add_back.status_code == 200
    st_b_re = c.get(f"/api/cloud/status?room=PRIV1&client_id={bid}").get_json()
    st_c_re = c.get(f"/api/cloud/status?room=PRIV1&client_id={cid}").get_json()
    assert [g["id"] for g in st_b_re["groups"]] == [gid]
    assert gid not in st_b_re["removed_groups"]
    assert st_c_re["groups"] == []

    # Non-admin Bob cannot delete group via POST /delete (403); admin Alice can (200)
    assert c.post(f"/api/cloud/groups/{gid}/delete", json={"room": "PRIV1", "client_id": bid}).status_code == 403
    del_ok = c.post(f"/api/cloud/groups/{gid}/delete", json={"room": "PRIV1", "client_id": aid})
    assert del_ok.status_code == 200
    st_after_del = c.get(f"/api/cloud/status?room=PRIV1&client_id={bid}").get_json()
    assert st_after_del["groups"] == []
    assert gid in st_after_del["deleted_groups"]


def test_neon_store_sanitizes_media_and_syncs_encrypted_text():
    from lanshare.neon_store import _sanitize_msg_for_db

    sample = {
        "id": "m1",
        "text": "",
        "e2ee": {"v": 1, "iv": "abc", "ct": "ciphertext"},
        "file_b64": "AAAA" * 1000,
        "voice_b64": "B" * 300_000,
    }
    clean = _sanitize_msg_for_db(sample)
    assert "file_b64" not in clean
    assert "voice_b64" not in clean
    assert clean["e2ee"] == sample["e2ee"]

    class _FakePg:
        enabled = True
        def __init__(self):
            self.rooms = {}
            self.peers = {}
            self.groups = {}
            self.msgs = {}
            self.deleted_groups = []
        def upsert_room(self, r): self.rooms[r["code"]] = r
        def upsert_peer(self, rc, cid, p): self.peers[(rc, cid)] = p
        def upsert_group(self, g): self.groups[g["id"]] = g
        def delete_group(self, rc, gid):
            self.groups.pop(gid, None)
            self.deleted_groups.append(gid)
        def upsert_message(self, rc, m): self.msgs[m["id"]] = m
        def delete_message(self, rc, mid): self.msgs.pop(mid, None)
        def clear_conv_messages(self, rc, cid): pass
        def load_room_snapshot(self, rc):
            if rc not in self.rooms:
                return None
            return {
                "code": rc,
                "meta": {},
                "updated_at": __import__("time").time(),
                "peers": {cid: p for (r, cid), p in self.peers.items() if r == rc},
                "groups": {gid: dict(g) for gid, g in self.groups.items() if g["room"] == rc},
                "messages": [],
                "dm_threads": {},
                "deleted_ids": [],
                "deleted_groups": list(self.deleted_groups),
            }

    pg = _FakePg()
    h1 = InMemoryCloudHub(pg_store=pg)
    j1 = h1.join_room("NEON1", "c1", "Alice")
    j2 = h1.join_room("NEON1", "c2", "Bob")
    g = h1.create_group("NEON1", j1["client_id"], "Alice", "Neon Team", member_ids=[j2["client_id"]])
    h1.add_message("NEON1", j1["client_id"], "Alice", group_id=g["id"], e2ee={"v": 1, "iv": "iv1", "ct": "ct1"})
    assert g["id"] in pg.groups
    assert any(m.get("e2ee", {}).get("ct") == "ct1" for m in pg.msgs.values())

    # Second serverless instance hydrates the group from Neon Postgres seamlessly
    h2 = InMemoryCloudHub(pg_store=pg)
    st2 = h2.get_room_state("NEON1", j2["client_id"])
    assert [x["id"] for x in st2["groups"]] == [g["id"]]

    # Deleting on instance 2 removes it in Neon Postgres
    h2.delete_group("NEON1", g["id"], actor_id=j1["client_id"])
    assert g["id"] not in pg.groups
    assert g["id"] in pg.deleted_groups


def test_profile_avatar_cloud_and_local(tmp_path: Path):
    import base64
    avatar_data_uri = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")

    # 1) Cloud mode: avatar_url saved on join & profile update, sanitized on invalid input, visible in peers & groups
    hub = InMemoryCloudHub()
    admin = SuperAdminManager(state_file=tmp_path / "sa_av.json")
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "cloud_app",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    c = app.test_client()

    ja = c.post("/api/cloud/join", json={
        "room": "AVTR1",
        "display_name": "Alice",
        "avatar_url": avatar_data_uri,
    }).get_json()
    jb = c.post("/api/cloud/join", json={
        "room": "AVTR1",
        "display_name": "Bob",
        "avatar_url": "javascript:alert(1)",  # must be stripped
    }).get_json()
    aid, bid = ja["client_id"], jb["client_id"]
    assert ja["avatar_url"] == avatar_data_uri
    assert jb["avatar_url"] == ""

    # Create a group so Bob sees Alice's avatar both in peer list and group member roster
    cg = c.post("/api/cloud/groups/create", json={
        "room": "AVTR1",
        "client_id": aid,
        "creator_name": "Alice",
        "name": "Design",
        "member_ids": [bid],
    }).get_json()
    assert cg["ok"] is True

    st_b = c.get(f"/api/cloud/status?room=AVTR1&client_id={bid}").get_json()
    alice_peer = next(p for p in st_b["peers"] if p["ip"] == aid)
    assert alice_peer["avatar_url"] == avatar_data_uri
    grp_alice = next(m for m in st_b["groups"][0]["members"] if m["client_id"] == aid)
    assert grp_alice["avatar_url"] == avatar_data_uri

    # Bob updates profile with a valid avatar, then Alice removes hers
    upd_b = c.post("/api/cloud/profile", json={
        "room": "AVTR1",
        "client_id": bid,
        "display_name": "Bobby",
        "avatar_url": avatar_data_uri,
    }).get_json()
    assert upd_b["ok"] is True
    assert upd_b["avatar_url"] == avatar_data_uri

    clr_a = c.post("/api/cloud/profile", json={
        "room": "AVTR1",
        "client_id": aid,
        "display_name": "Alice",
        "avatar_url": "",
    }).get_json()
    assert clr_a["ok"] is True
    assert clr_a["avatar_url"] == ""

    st_a = c.get(f"/api/cloud/status?room=AVTR1&client_id={aid}").get_json()
    bob_peer = next(p for p in st_a["peers"] if p["ip"] == bid)
    assert bob_peer["hostname"] == "Bobby"
    assert bob_peer["avatar_url"] == avatar_data_uri

    # 2) Local LAN mode: profile avatar persists in lanshare_profile.json and returns in /local/lanshare/status
    local_app = create_lanshare_ui_app(base_dir=tmp_path / "local_app", auto_start_rx=False)
    lc = local_app.test_client()
    r = lc.post("/local/lanshare/profile", json={
        "display_name": "My Laptop",
        "avatar_url": avatar_data_uri,
    })
    assert r.status_code == 200
    assert r.get_json()["avatar_url"] == avatar_data_uri
    lst = lc.get("/local/lanshare/status").get_json()
    assert lst["display_name"] == "My Laptop"
    assert lst["avatar_url"] == avatar_data_uri
    assert (tmp_path / "local_app" / "lanshare_profile.json").exists()


def test_open_link_group_meeting_and_external_guest(tmp_path: Path):
    import base64
    avatar_data_uri = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")

    hub = InMemoryCloudHub()
    admin = SuperAdminManager(state_file=tmp_path / "sa_meet.json")
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "meet_app",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    c = app.test_client()

    # Alice joins a cloud room and creates a private group
    ja = c.post("/api/cloud/join", json={"room": "MEETRM", "display_name": "Alice", "avatar_url": avatar_data_uri}).get_json()
    aid = ja["client_id"]
    grp = c.post("/api/cloud/groups/create", json={
        "room": "MEETRM",
        "client_id": aid,
        "creator_name": "Alice",
        "name": "Core Team",
        "member_ids": [],
    }).get_json()["group"]

    # Alice creates a shareable open-link meeting tied to the group
    created = c.post("/api/meet/create", json={
        "title": "Core Team Sync",
        "client_id": aid,
        "display_name": "Alice",
        "avatar_url": avatar_data_uri,
        "room": "MEETRM",
        "group_id": grp["id"],
    })
    assert created.status_code == 200
    mdata = created.get_json()
    code = mdata["meeting"]["code"]
    assert code.startswith("MEET-")
    assert mdata["meeting"]["title"] == "Core Team Sync"

    # Alice posts a rich meeting invite message in the group chat
    inv = c.post("/api/cloud/chat/send", json={
        "room": "MEETRM",
        "client_id": aid,
        "sender_name": "Alice",
        "group_id": grp["id"],
        "text": f"Join Core Team Sync ({code})",
        "kind": "meet",
        "meet_code": code,
        "meet_title": "Core Team Sync",
    })
    assert inv.status_code == 200
    assert inv.get_json()["message"]["kind"] == "meet"
    assert inv.get_json()["message"]["meet_code"] == code

    # External guest (NEVER joined MEETRM or Core Team group!) opens the link and inspects lobby info
    info = c.get(f"/api/meet/{code}")
    assert info.status_code == 200
    assert info.get_json()["meeting"]["title"] == "Core Team Sync"
    assert info.get_json()["meeting"]["ended"] is False

    # External guest joins directly with just the meeting link/code
    g_join = c.post(f"/api/meet/{code}/join", json={
        "display_name": "External Guest Zara",
        "avatar_url": avatar_data_uri,
        "cam_on": True,
        "mic_on": True,
    })
    assert g_join.status_code == 200
    gj = g_join.get_json()
    gid_client = gj["client_id"]
    assert gj["meeting"]["host_id"] == aid
    assert len(gj["meeting"]["participants"]) == 2
    assert any(p["display_name"] == "External Guest Zara" for p in gj["meeting"]["participants"])

    # Guest raises hand and sends WebRTC offer signal to host Alice
    hb_g = c.post(f"/api/meet/{code}/heartbeat", json={
        "client_id": gid_client,
        "cam_on": True,
        "mic_on": False,
        "screen_on": False,
        "hand_raised": True,
    }).get_json()
    assert hb_g["ok"] is True

    sig = c.post(f"/api/meet/{code}/signal", json={
        "from_id": gid_client,
        "from_name": "External Guest Zara",
        "to_id": aid,
        "type": "offer",
        "payload": {"sdp": "v=0-fake-offer"},
    })
    assert sig.status_code == 200

    # Host Alice heartbeats and receives both Zara's updated media flags AND the WebRTC offer signal
    hb_a = c.post(f"/api/meet/{code}/heartbeat", json={
        "client_id": aid,
        "cam_on": True,
        "mic_on": True,
        "screen_on": True,
    }).get_json()
    assert hb_a["ok"] is True
    zara = next(p for p in hb_a["participants"] if p["client_id"] == gid_client)
    assert zara["mic_on"] is False
    assert zara["hand_raised"] is True
    assert len(hb_a["signals"]) == 1
    assert hb_a["signals"][0]["type"] == "offer"
    assert hb_a["signals"][0]["from_id"] == gid_client

    # Host ends meeting for everyone -> subsequent join returns 410 Gone
    end_res = c.post(f"/api/meet/{code}/leave", json={
        "client_id": aid,
        "end_for_all": True,
    })
    assert end_res.status_code == 200
    assert end_res.get_json()["ended"] is True

    late_join = c.post(f"/api/meet/{code}/join", json={"display_name": "Latecomer"})
    assert late_join.status_code == 410
