import io
from pathlib import Path

from lanshare.cloud_room import InMemoryCloudHub
from lanshare.super_admin import (
    ADMIN_API_PREFIX, ADMIN_PORTAL_PATH, DEFAULT_ADMIN_PASSWORD, DEFAULT_ADMIN_USER, SuperAdminManager,
)
import lanshare.web_app as lanshare_web_app
from lanshare.web_app import create_lanshare_ui_app


def _make_cloud_client(tmp_path: Path):
    hub = InMemoryCloudHub()
    admin = SuperAdminManager(state_file=tmp_path / "sa_state.json")
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "app",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    return app.test_client(), hub, admin


def test_bugfixes_endpoints_and_security_guards(tmp_path: Path, monkeypatch):
    app = create_lanshare_ui_app(base_dir=tmp_path, auto_start_rx=False)
    c = app.test_client()

    # 1. Fixed GET /local/lanshare/network?refresh=1
    nr = c.get("/local/lanshare/network?refresh=1")
    assert nr.status_code == 200
    nj = nr.get_json()
    assert "network" in nj and "selected_mode" in nj and "network_alert" in nj

    # 2. Fixed POST /local/lanshare/pick-save-dir
    picked_dir = tmp_path / "custom_downloads"
    monkeypatch.setattr(lanshare_web_app, "_pick_dialog", lambda folder=True: str(picked_dir))
    ps = c.post("/local/lanshare/pick-save-dir")
    assert ps.status_code == 200
    assert ps.get_json()["ok"] is True
    assert Path(ps.get_json()["path"]) == picked_dir
    assert picked_dir.exists()

    # 3. Local host security guard blocks non-loopback LAN guests from host controls
    denied = c.post("/local/lanshare/open-save", environ_base={"REMOTE_ADDR": "192.168.1.99"})
    assert denied.status_code == 403
    denied_ns = c.post(
        "/local/lanshare/netsetup",
        json={"action": "analyze", "dry_run": True},
        environ_base={"REMOTE_ADDR": "192.168.1.99"},
    )
    assert denied_ns.status_code == 403


def test_super_admin_secret_portal_stealth_and_bruteforce(tmp_path: Path):
    c, hub, admin = _make_cloud_client(tmp_path)

    # 1. Public "/" NEVER leaks the secret portal URL or secret API prefix
    root_html = c.get("/").get_data(as_text=True)
    assert "window.__SA_PORTAL__=false;window.__SA_API__=\"\";" in root_html
    assert ADMIN_PORTAL_PATH not in root_html
    assert ADMIN_API_PREFIX not in root_html
    assert DEFAULT_ADMIN_USER not in root_html
    assert DEFAULT_ADMIN_PASSWORD not in root_html

    # 2. Common guessable admin URLs & legacy /api/admin/* return 404
    for probe in ("/admin", "/superadmin", "/api/admin/login", "/api/admin/overview", "/api/admin/me"):
        assert c.get(probe).status_code == 404
    assert c.post("/api/admin/login", json={"username": "admin", "password": "123"}).status_code == 404

    # 3. Exact secret portal URL unlocks the console & sets noindex
    portal = c.get(ADMIN_PORTAL_PATH)
    assert portal.status_code == 200
    assert "noindex" in portal.headers.get("X-Robots-Tag", "").lower()
    p_html = portal.get_data(as_text=True)
    assert f'window.__SA_PORTAL__=true;window.__SA_API__="{ADMIN_API_PREFIX}";' in p_html

    # 4. Brute-force lockout after 5 bad attempts -> 429 Too Many Requests
    for _ in range(5):
        r = c.post(f"{ADMIN_API_PREFIX}/login", json={"username": DEFAULT_ADMIN_USER, "password": "bad"}, headers={"X-Forwarded-For": "198.51.100.77"})
        assert r.status_code == 401
    locked = c.post(f"{ADMIN_API_PREFIX}/login", json={"username": DEFAULT_ADMIN_USER, "password": DEFAULT_ADMIN_PASSWORD}, headers={"X-Forwarded-For": "198.51.100.77"})
    assert locked.status_code == 429


def test_super_admin_auth_policies_moderation_and_audit(tmp_path: Path):
    c, hub, admin = _make_cloud_client(tmp_path)
    ap = ADMIN_API_PREFIX

    # Unauthenticated access is blocked on protected endpoints
    assert c.get(f"{ap}/overview").status_code == 401
    assert c.get(f"{ap}/me").get_json()["authenticated"] is False

    # Wrong password rejected
    bad = c.post(f"{ap}/login", json={"username": DEFAULT_ADMIN_USER, "password": "wrong"})
    assert bad.status_code == 401

    # Valid login returns signed Bearer token + sets cookie
    ok = c.post(f"{ap}/login", json={"username": DEFAULT_ADMIN_USER, "password": DEFAULT_ADMIN_PASSWORD})
    assert ok.status_code == 200
    tok = ok.get_json()["token"]
    assert tok and "." in tok
    auth_h = {"Authorization": f"Bearer {tok}"}

    me = c.get(f"{ap}/me", headers=auth_h).get_json()
    assert me["authenticated"] is True and me["role"] == "super_admin" and len(me["capabilities"]) >= 5

    # Create managed room & have two users join
    cr = c.post(f"{ap}/rooms/create", json={"code": "TEAM1", "description": "Engineering"}, headers=auth_h)
    assert cr.status_code == 200 and cr.get_json()["room"]["code"] == "TEAM1"

    # Use separate anonymous clients (without admin cookie) for regular users
    u1_app = create_lanshare_ui_app(base_dir=tmp_path / "u1", auto_start_rx=False, cloud_mode=True, cloud_hub=hub, admin_mgr=admin)
    u = u1_app.test_client()

    j1 = u.post("/api/cloud/join", json={"room": "TEAM1", "display_name": "Alice"}, headers={"X-Forwarded-For": "198.51.100.10"}).get_json()
    j2 = u.post("/api/cloud/join", json={"room": "TEAM1", "display_name": "Bob"}, headers={"X-Forwarded-For": "198.51.100.20"}).get_json()
    cid1, cid2 = j1["client_id"], j2["client_id"]

    # Regular message + direct file upload
    m1 = u.post("/api/cloud/chat/send", json={"room": "TEAM1", "client_id": cid1, "sender_name": "Alice", "text": "Hello room"}).get_json()
    assert m1["ok"] is True
    f1 = u.post(
        "/api/cloud/upload/direct",
        data={"file": (io.BytesIO(b"hello-world-file"), "report.txt"), "room": "TEAM1", "client_id": cid1, "sender_name": "Alice"},
    ).get_json()
    assert f1["ok"] is True
    fid = f1["file_id"]

    # Overview reflects live counts & room history has the file
    ov = c.get(f"{ap}/overview", headers=auth_h).get_json()
    assert ov["metrics"]["room_count"] == 1
    assert ov["metrics"]["online_peers"] == 2
    assert ov["metrics"]["active_files"] == 1
    st_u1 = u.get(f"/api/cloud/status?room=TEAM1&client_id={cid1}", headers={"X-Forwarded-For": "198.51.100.10"}).get_json()
    assert len(st_u1["history"]) == 1 and st_u1["history"][0]["item"] == "report.txt"

    # Global Announcement propagates to user status
    s_ann = c.post(f"{ap}/settings", json={"announcement": "Upgrade at 10 PM", "announcement_level": "warn"}, headers=auth_h)
    assert s_ann.status_code == 200
    assert u.get(f"/api/cloud/status?room=TEAM1&client_id={cid1}", headers={"X-Forwarded-For": "198.51.100.10"}).get_json()["policies"]["announcement"] == "Upgrade at 10 PM"

    # Room Lock blocks new user joins
    assert c.post(f"{ap}/rooms/TEAM1/flags", json={"locked": True}, headers=auth_h).status_code == 200
    blocked_join = u.post("/api/cloud/join", json={"room": "TEAM1", "display_name": "Charlie"}, headers={"X-Forwarded-For": "198.51.100.30"})
    assert blocked_join.status_code == 403
    assert c.post(f"{ap}/rooms/TEAM1/flags", json={"locked": False}, headers=auth_h).status_code == 200

    # Room Freeze blocks regular messages & uploads, but Super Admin broadcast succeeds
    assert c.post(f"{ap}/rooms/TEAM1/flags", json={"frozen": True}, headers=auth_h).status_code == 200
    assert u.post("/api/cloud/chat/send", json={"room": "TEAM1", "client_id": cid1, "sender_name": "Alice", "text": "Blocked"}).status_code == 403
    bc = c.post(f"{ap}/broadcast", json={"room": "TEAM1", "text": "Official notice"}, headers=auth_h)
    assert bc.status_code == 200 and "TEAM1" in bc.get_json()["delivered_rooms"]
    assert c.post(f"{ap}/rooms/TEAM1/flags", json={"frozen": False}, headers=auth_h).status_code == 200

    # Feature policy toggles: disable file uploads, voice notes, video calls
    c.post(f"{ap}/settings", json={"allow_file_uploads": False, "allow_voice_notes": False, "allow_video_calls": False}, headers=auth_h)
    assert u.post(
        "/api/cloud/upload/direct",
        data={"file": (io.BytesIO(b"x"), "x.txt"), "room": "TEAM1", "client_id": cid1, "sender_name": "Alice"},
    ).status_code == 403
    assert u.post(
        "/api/cloud/chat/send",
        json={"room": "TEAM1", "client_id": cid1, "sender_name": "Alice", "voice_b64": "AAAA", "voice_mime": "audio/webm"},
    ).status_code == 403
    assert u.post(
        "/api/rtc/signal",
        json={"room": "TEAM1", "from_id": cid1, "from_name": "Alice", "to_id": cid2, "type": "offer", "payload": {}},
    ).status_code == 403
    c.post(f"{ap}/settings", json={"allow_file_uploads": True, "allow_voice_notes": True, "allow_video_calls": True}, headers=auth_h)

    # Maintenance Mode blocks regular users (503)
    c.post(f"{ap}/settings", json={"maintenance_mode": True, "maintenance_message": "Down for upgrade"}, headers=auth_h)
    assert u.post("/api/cloud/chat/send", json={"room": "TEAM1", "client_id": cid1, "sender_name": "Alice", "text": "hi"}).status_code == 503
    c.post(f"{ap}/settings", json={"maintenance_mode": False}, headers=auth_h)

    # User Moderation: Role, Mute, Kick, Ban & Unban
    assert c.post(f"{ap}/users/role", json={"room": "TEAM1", "client_id": cid1, "role": "moderator"}, headers=auth_h).status_code == 200
    assert c.post(f"{ap}/users/mute", json={"client_id": cid2, "muted": True, "reason": "Spam"}, headers=auth_h).status_code == 200
    assert u.post("/api/cloud/chat/send", json={"room": "TEAM1", "client_id": cid2, "sender_name": "Bob", "text": "spam"}).status_code == 403
    assert c.post(f"{ap}/users/mute", json={"client_id": cid2, "muted": False}, headers=auth_h).status_code == 200

    assert c.post(f"{ap}/users/kick", json={"room": "TEAM1", "client_id": cid2, "reason": "Timeout"}, headers=auth_h).status_code == 200
    kicked_st = u.get(f"/api/cloud/status?room=TEAM1&client_id={cid2}")
    assert kicked_st.status_code == 403 and kicked_st.get_json()["kicked"] is True

    # Ban by IP evicts and blocks rejoin
    ban_res = c.post(f"{ap}/bans", json={"type": "ip", "value": "198.51.100.10", "reason": "Abuse"}, headers=auth_h)
    assert ban_res.status_code == 200 and ban_res.get_json()["kicked_sessions"] == 1
    assert u.post("/api/cloud/join", json={"room": "TEAM1", "display_name": "Alice"}, headers={"X-Forwarded-For": "198.51.100.10"}).status_code == 403
    assert c.delete(f"{ap}/bans/ip:198.51.100.10", headers=auth_h).status_code == 200
    assert u.post("/api/cloud/join", json={"room": "TEAM1", "display_name": "Alice"}, headers={"X-Forwarded-For": "198.51.100.10"}).status_code == 200

    # File moderation: list & delete file
    files = c.get(f"{ap}/files", headers=auth_h).get_json()["files"]
    assert any(f["id"] == fid for f in files)
    assert c.delete(f"{ap}/files/{fid}", headers=auth_h).status_code == 200
    assert u.get(f"/api/cloud/download/{fid}").status_code == 404

    # Destroy room
    assert c.delete(f"{ap}/rooms/TEAM1", headers=auth_h).status_code == 200
    assert c.get(f"{ap}/rooms", headers=auth_h).get_json()["rooms"] == []

    # Audit log recorded actions
    audit = c.get(f"{ap}/audit?limit=100", headers=auth_h).get_json()["entries"]
    actions = {e["action"] for e in audit}
    assert {"auth.login", "room.create", "room.broadcast", "user.ban", "file.delete", "room.delete"} <= actions

    # Password rotation & logout revocation
    assert c.post(f"{ap}/password", json={"current_password": DEFAULT_ADMIN_PASSWORD, "new_password": "NewStrongPassword!99"}, headers=auth_h).status_code == 200
    assert c.post(f"{ap}/logout", headers=auth_h).status_code == 200
    assert c.get(f"{ap}/overview", headers=auth_h).status_code == 401
    assert c.post(f"{ap}/login", json={"username": DEFAULT_ADMIN_USER, "password": "NewStrongPassword!99"}).status_code == 200


def test_webrtc_dual_stream_and_track_state_signaling(tmp_path: Path):
    c, hub, admin = _make_cloud_client(tmp_path)
    j1 = c.post("/api/cloud/join", json={"room": "CALL1", "display_name": "Host"}).get_json()
    j2 = c.post("/api/cloud/join", json={"room": "CALL1", "display_name": "Guest"}).get_json()
    cid1, cid2 = j1["client_id"], j2["client_id"]

    # 1. Start call with BOTH camera and screen enabled simultaneously
    both_meta = {
        "mids": {"1": "screen", "2": "cam"},
        "streams": {"s-scr": "screen", "s-cam": "cam"},
        "tracks": {"t-scr": "screen", "t-cam": "cam"},
        "active_roles": {"cam": True, "screen": True},
    }
    r_off = c.post("/api/rtc/signal", json={
        "room": "CALL1", "from_id": cid1, "from_name": "Host", "to_id": cid2,
        "type": "offer",
        "payload": {"sdp": {"type": "offer", "sdp": "v=0"}, "cam": True, "screen": True, "track_meta": both_meta},
    })
    assert r_off.status_code == 200
    sigs = c.get(f"/api/cloud/status?room=CALL1&client_id={cid2}").get_json()["rtc_signals"]
    assert len(sigs) == 1
    assert sigs[0]["payload"]["cam"] is True and sigs[0]["payload"]["screen"] is True
    assert sigs[0]["payload"]["track_meta"]["mids"] == {"1": "screen", "2": "cam"}

    # 2. Instant track_state update when turning screen OFF while keeping camera ON
    r_ts = c.post("/api/rtc/signal", json={
        "room": "CALL1", "from_id": cid1, "from_name": "Host", "to_id": cid2,
        "type": "track_state",
        "payload": {"cam": True, "screen": False, "stopped_screen": True, "track_meta": {"active_roles": {"cam": True, "screen": False}}},
    })
    assert r_ts.status_code == 200
    sigs2 = c.get(f"/api/cloud/status?room=CALL1&client_id={cid2}").get_json()["rtc_signals"]
    assert len(sigs2) == 1 and sigs2[0]["type"] == "track_state" and sigs2[0]["payload"]["stopped_screen"] is True

    # 3. Verify frontend HTML has dual-stream controls, mid-based mapping, and zero external URLs
    html = (Path(__file__).resolve().parent.parent / "web" / "lanshare.html").read_text(encoding="utf-8")
    assert "startCall({ cam: true, screen: true })" in html
    assert "startCall({ cam: false, screen: true })" in html
    assert "startCall({ cam: true, screen: false })" in html
    assert "_collectLocalTrackMeta" in html and "_resolveRemoteVideoRole" in html and "_sendInstantTrackState" in html
    assert "http://" not in html and "https://" not in html and "cdn" not in html.lower()


def test_wifi_autodetect_available_rooms_and_admin_rename(tmp_path: Path):
    state_file = str(tmp_path / "hub_state.json")
    hub = InMemoryCloudHub(state_file=state_file)
    admin = SuperAdminManager(state_file=tmp_path / "sa_state.json")
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "app",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    c = app.test_client()
    ap = ADMIN_API_PREFIX

    # 1. Join from University IP -> auto-detects WIFI room A
    uni_ip = "203.0.113.10"
    home_ip = "198.51.100.55"
    j_uni = c.post("/api/cloud/join", json={"display_name": "Phone"}, headers={"X-Forwarded-For": uni_ip}).get_json()
    uni_room = j_uni["room"]
    cid = j_uni["client_id"]
    assert uni_room.startswith("WIFI-")
    assert j_uni["detected_wifi_room"] == uni_room
    assert j_uni["auto_detected"] is True

    # 2. Admin logs in and renames the room via flags endpoint
    tok = c.post(f"{ap}/login", json={"username": DEFAULT_ADMIN_USER, "password": DEFAULT_ADMIN_PASSWORD}).get_json()["token"]
    auth_h = {"Authorization": f"Bearer {tok}"}
    ren = c.post(f"{ap}/rooms/{uni_room}/flags", json={"display_name": "Uni Wi-Fi"}, headers=auth_h)
    assert ren.status_code == 200
    assert ren.get_json()["room"]["display_name"] == "Uni Wi-Fi"

    # Verify persistence of display_name across hub state file reload
    hub_reloaded = InMemoryCloudHub(state_file=state_file)
    assert hub_reloaded.get_room_display_name(uni_room) == "Uni Wi-Fi"

    # 3. User moves to Home IP while still polling old uni_room -> status reports new detected_wifi_room
    st = c.get(f"/api/cloud/status?room={uni_room}&client_id={cid}", headers={"X-Forwarded-For": home_ip}).get_json()
    home_room = st["detected_wifi_room"]
    assert home_room.startswith("WIFI-")
    assert home_room != uni_room
    assert st["room_display_name"] == "Uni Wi-Fi"

    # 4. Available Wi-Fi rooms endpoint lists both active rooms and marks detected Wi-Fi
    avail = c.get(f"/api/cloud/rooms/available?room={uni_room}", headers={"X-Forwarded-For": home_ip}).get_json()
    assert avail["ok"] is True
    assert avail["detected_wifi_room"] == home_room
    codes = {r["code"]: r for r in avail["rooms"]}
    assert uni_room in codes and codes[uni_room]["display_name"] == "Uni Wi-Fi"
    assert home_room in codes and codes[home_room]["is_detected_wifi"] is True

    # 5. Admin clears room name
    clr = c.post(f"{ap}/rooms/{uni_room}/flags", json={"display_name": ""}, headers=auth_h)
    assert clr.status_code == 200
    assert clr.get_json()["room"]["display_name"] == ""

    # 6. Frontend UI includes Wi-Fi Switcher modal, Admin Rename modal, and auto-detect flags
    html = (Path(__file__).resolve().parent.parent / "web" / "lanshare.html").read_text(encoding="utf-8")
    for token in (
        "wifi-switch-modal",
        "sa-rename-modal",
        "openWifiSwitchModal",
        "loadAvailableWifiRooms",
        "saSubmitRenameRoom",
        "_formatWifiDisplayLabel",
        "cloudRoomHydratedOnly",
    ):
        assert token in html
    assert "http://" not in html and "https://" not in html and "cdn" not in html.lower()
