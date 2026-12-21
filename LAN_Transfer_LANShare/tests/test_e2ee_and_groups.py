import io
import json
from pathlib import Path

from lanshare.cloud_room import InMemoryCloudHub
from lanshare.super_admin import ADMIN_API_PREFIX, DEFAULT_ADMIN_PASSWORD, DEFAULT_ADMIN_USER, SuperAdminManager
from lanshare.web_app import create_lanshare_ui_app


def _make_env(tmp_path: Path):
    hub = InMemoryCloudHub()
    admin = SuperAdminManager(state_file=tmp_path / "sa_e2ee.json")
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "app",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    return app.test_client(), hub, admin


def test_e2ee_private_dm_isolation_and_encrypted_files(tmp_path: Path):
    c, hub, admin = _make_env(tmp_path)
    wifi_hdr = {"X-Forwarded-For": "203.0.113.44"}

    pub_a = {"kty": "EC", "crv": "P-256", "x": "alice_x", "y": "alice_y"}
    pub_b = {"kty": "EC", "crv": "P-256", "x": "bob_x", "y": "bob_y"}
    pub_c = {"kty": "EC", "crv": "P-256", "x": "charlie_x", "y": "charlie_y"}

    ja = c.post("/api/cloud/join", json={"display_name": "Alice", "pub_key_jwk": pub_a, "key_fingerprint": "AAAA-1111"}, headers=wifi_hdr).get_json()
    jb = c.post("/api/cloud/join", json={"display_name": "Bob", "pub_key_jwk": pub_b, "key_fingerprint": "BBBB-2222"}, headers=wifi_hdr).get_json()
    jc = c.post("/api/cloud/join", json={"display_name": "Charlie", "pub_key_jwk": pub_c, "key_fingerprint": "CCCC-3333"}, headers=wifi_hdr).get_json()
    assert ja["room"] == jb["room"] == jc["room"]
    room = ja["room"]
    aid, bid, cid = ja["client_id"], jb["client_id"], jc["client_id"]

    # Peers see each other's public keys for ECDH derivation
    st_a = c.get(f"/api/cloud/status?room={room}&client_id={aid}", headers=wifi_hdr).get_json()
    assert any(p["ip"] == bid and p["pub_key_jwk"] == pub_b for p in st_a["peers"])

    # Alice sends an E2EE 1-to-1 DM to Bob (server receives ONLY ciphertext, no plaintext)
    e2ee_env = {"v": 1, "alg": "ECDH-P256-AES256GCM", "iv": "MTIzNDU2Nzg5MDEy", "ct": "U0VDUkVUX0NJUEhFUlRFWFQ=", "sender_pub": pub_a}
    dm_res = c.post("/api/cloud/chat/send", json={
        "room": room,
        "client_id": aid,
        "sender_name": "Alice",
        "recipient_id": bid,
        "e2ee": e2ee_env,
    })
    assert dm_res.status_code == 200
    msg = dm_res.get_json()["message"]
    assert msg["conv_type"] == "dm" and msg["text"] == "" and msg["e2ee"]["ct"] == "U0VDUkVUX0NJUEhFUlRFWFQ="
    mid = msg["id"]

    # Alice & Bob both receive the DM; Charlie on the SAME Wi-Fi receives NOTHING!
    dm_a = c.get(f"/api/cloud/status?room={room}&client_id={aid}", headers=wifi_hdr).get_json()["dm_messages"]
    dm_b = c.get(f"/api/cloud/status?room={room}&client_id={bid}", headers=wifi_hdr).get_json()["dm_messages"]
    st_c = c.get(f"/api/cloud/status?room={room}&client_id={cid}", headers=wifi_hdr).get_json()
    assert len(dm_a) == 1 and dm_a[0]["id"] == mid
    assert len(dm_b) == 1 and dm_b[0]["id"] == mid
    assert st_c["dm_messages"] == [] and st_c["messages"] == []

    # Alice uploads an E2EE file strictly to Bob; Charlie cannot see it in dm_messages or history
    file_env = {"v": 1, "alg": "ECDH-P256-AES256GCM", "iv": "QUJDREVGR0hJSktM", "ct": "RU5DUllQVEVEX0ZJTEVfTUVUQQ==", "sender_pub": pub_a}
    fu = c.post("/api/cloud/upload/direct", data={
        "file": (io.BytesIO(b"\x01\x02\x03ciphertext-blob"), "encrypted.bin"),
        "room": room,
        "client_id": aid,
        "sender_name": "Alice",
        "recipient_id": bid,
        "e2ee_file": "1",
        "e2ee": json.dumps(file_env),
    })
    assert fu.status_code == 200 and fu.get_json()["message"]["e2ee_file"] is True
    st_b2 = c.get(f"/api/cloud/status?room={room}&client_id={bid}", headers=wifi_hdr).get_json()
    st_c2 = c.get(f"/api/cloud/status?room={room}&client_id={cid}", headers=wifi_hdr).get_json()
    assert len(st_b2["dm_messages"]) == 2 and len(st_b2["history"]) == 1
    assert st_c2["dm_messages"] == [] and st_c2["history"] == []

    # Charlie cannot edit or delete Alice's DM
    assert c.post("/api/cloud/chat/edit", json={"room": room, "client_id": cid, "id": mid, "text": "hack"}).status_code == 403
    assert c.post("/api/cloud/chat/delete", json={"room": room, "client_id": cid, "id": mid}).status_code == 404

    # Super Admin room inspector sees E2EE protected placeholder, never plaintext
    tok = c.post(f"{ADMIN_API_PREFIX}/login", json={"username": DEFAULT_ADMIN_USER, "password": DEFAULT_ADMIN_PASSWORD}).get_json()["token"]
    detail = c.get(f"{ADMIN_API_PREFIX}/rooms/{room}", headers={"Authorization": f"Bearer {tok}"}).get_json()["room"]
    assert any(m.get("e2ee_protected") and "[End-to-End Encrypted DM]" in m.get("text", "") for m in detail["messages"])


def test_whatsapp_groups_membership_roles_and_key_rotation(tmp_path: Path):
    c, hub, admin = _make_env(tmp_path)
    ja = c.post("/api/cloud/join", json={"room": "OFFICE", "display_name": "Alice"}).get_json()
    jb = c.post("/api/cloud/join", json={"room": "OFFICE", "display_name": "Bob"}).get_json()
    jc = c.post("/api/cloud/join", json={"room": "OFFICE", "display_name": "Charlie"}).get_json()
    aid, bid, cid = ja["client_id"], jb["client_id"], jc["client_id"]

    # 1. Alice creates encrypted group with Bob (Charlie is NOT invited yet)
    cg = c.post("/api/cloud/groups/create", json={
        "room": "OFFICE",
        "client_id": aid,
        "creator_name": "Alice",
        "name": "Project Alpha",
        "description": "Core team",
        "member_ids": [bid],
        "member_keys": {
            aid: {"iv": "ivA1", "ct": "wrapA1", "from_pub": {"x": "a"}},
            bid: {"iv": "ivB1", "ct": "wrapB1", "from_pub": {"x": "a"}},
        },
    })
    assert cg.status_code == 200
    grp = cg.get_json()["group"]
    gid = grp["id"]
    assert grp["name"] == "Project Alpha" and grp["member_count"] == 2 and grp["key_version"] == 1

    # Charlie cannot see the group or post into it
    assert c.get(f"/api/cloud/status?room=OFFICE&client_id={cid}").get_json()["groups"] == []
    assert c.post("/api/cloud/chat/send", json={
        "room": "OFFICE", "client_id": cid, "sender_name": "Charlie", "group_id": gid,
        "e2ee": {"v": 1, "iv": "iv", "ct": "ct", "key_version": 1},
    }).status_code == 403

    # Alice sends an E2EE group message; Bob receives it along with his wrapped key
    gm = c.post("/api/cloud/chat/send", json={
        "room": "OFFICE", "client_id": aid, "sender_name": "Alice", "group_id": gid,
        "e2ee": {"v": 1, "alg": "GROUP-AES256GCM", "iv": "g_iv1", "ct": "g_ct1", "key_version": 1},
    })
    assert gm.status_code == 200
    bob_groups = c.get(f"/api/cloud/status?room=OFFICE&client_id={bid}").get_json()["groups"]
    assert len(bob_groups) == 1 and bob_groups[0]["my_key"]["ct"] == "wrapB1"
    assert any(m.get("e2ee", {}).get("ct") == "g_ct1" for m in bob_groups[0]["messages"])

    # 2. Add Charlie with wrapped group key
    add_r = c.post(f"/api/cloud/groups/{gid}/members/add", json={
        "room": "OFFICE", "client_id": aid, "member_ids": [cid],
        "member_keys": {cid: {"iv": "ivC1", "ct": "wrapC1", "from_pub": {"x": "a"}}},
    })
    assert add_r.status_code == 200 and add_r.get_json()["group"]["member_count"] == 3
    ch_groups = c.get(f"/api/cloud/status?room=OFFICE&client_id={cid}").get_json()["groups"]
    assert len(ch_groups) == 1 and ch_groups[0]["my_key"]["ct"] == "wrapC1"

    # 3. Only Admins Can Send setting
    assert c.post(f"/api/cloud/groups/{gid}/settings", json={"room": "OFFICE", "client_id": aid, "only_admins_send": True}).status_code == 200
    assert c.post("/api/cloud/chat/send", json={
        "room": "OFFICE", "client_id": bid, "sender_name": "Bob", "group_id": gid,
        "e2ee": {"v": 1, "iv": "iv2", "ct": "ct2", "key_version": 1},
    }).status_code == 403

    # Promote Bob to Group Admin -> Bob can now send
    assert c.post(f"/api/cloud/groups/{gid}/role", json={"room": "OFFICE", "client_id": aid, "target_id": bid, "role": "admin"}).status_code == 200
    assert c.post("/api/cloud/chat/send", json={
        "room": "OFFICE", "client_id": bid, "sender_name": "Bob", "group_id": gid,
        "e2ee": {"v": 1, "iv": "iv2", "ct": "ct2", "key_version": 1},
    }).status_code == 200

    # 4. Remove Charlie with rotated v2 group key -> key_version bumps to 2, Charlie loses access
    rem = c.post(f"/api/cloud/groups/{gid}/members/remove", json={
        "room": "OFFICE", "client_id": aid, "target_id": cid,
        "member_keys": {
            aid: {"iv": "ivA2", "ct": "wrapA2", "from_pub": {"x": "a"}},
            bid: {"iv": "ivB2", "ct": "wrapB2", "from_pub": {"x": "a"}},
        },
    })
    assert rem.status_code == 200 and rem.get_json()["group"]["key_version"] == 2
    assert c.get(f"/api/cloud/status?room=OFFICE&client_id={cid}").get_json()["groups"] == []
    assert c.get(f"/api/cloud/status?room=OFFICE&client_id={bid}").get_json()["groups"][0]["my_key"]["ct"] == "wrapB2"

    # 5. Super Admin lists and deletes the group cleanly
    tok = c.post(f"{ADMIN_API_PREFIX}/login", json={"username": DEFAULT_ADMIN_USER, "password": DEFAULT_ADMIN_PASSWORD}).get_json()["token"]
    auth_h = {"Authorization": f"Bearer {tok}"}
    glist = c.get(f"{ADMIN_API_PREFIX}/groups", headers=auth_h).get_json()["groups"]
    assert any(g["id"] == gid and g["key_version"] == 2 for g in glist)
    assert c.delete(f"{ADMIN_API_PREFIX}/groups/OFFICE/{gid}", headers=auth_h).status_code == 200
    assert c.get(f"{ADMIN_API_PREFIX}/groups", headers=auth_h).get_json()["groups"] == []


def test_e2ee_and_groups_frontend_invariants():
    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")
    for text in (html, css):
        assert "http://" not in text and "https://" not in text and "cdn" not in text.lower()
    for token in (
        "const E2EE =",
        "deriveSharedAesKey",
        "wrapGroupKeyForPeer",
        "unwrapGroupKey",
        "openCreateGroupModal",
        "openGroupInfoModal",
        "openSecurityModal",
        "downloadEncryptedCloudFile",
        "removeGroupMemberUI",
        "refreshInFlight",
        "chatSending",
        "cloudDmStore",
        "cloudGroupStore",
        "cloudPeerKeyStore",
        "_upsertCloudLocalMessage",
        "deleted_ids",
        "deleted_groups",
    ):
        assert token in html
    for css_token in (
        "100dvh",
        "safe-area-inset-bottom",
        "min-width: 0;",
        "@media (max-width: 1024px)",
        "@media (max-width: 400px)",
    ):
        assert css_token in css


def test_deleted_tombstones_and_warm_state_persistence(tmp_path: Path):
    state_file = tmp_path / "cloud_hub_state.json"
    hub1 = InMemoryCloudHub(state_file=str(state_file))
    admin = SuperAdminManager(state_file=tmp_path / "sa_persist.json")
    app1 = create_lanshare_ui_app(
        base_dir=tmp_path / "app1",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub1,
        admin_mgr=admin,
    )
    c1 = app1.test_client()

    ja = c1.post("/api/cloud/join", json={"room": "SYNC1", "display_name": "Alice", "pub_key_jwk": {"kty": "EC", "crv": "P-256", "x": "ax", "y": "ay"}}).get_json()
    jb = c1.post("/api/cloud/join", json={"room": "SYNC1", "display_name": "Bob", "pub_key_jwk": {"kty": "EC", "crv": "P-256", "x": "bx", "y": "by"}}).get_json()
    aid, bid = ja["client_id"], jb["client_id"]

    # Send two DMs, delete one, create and delete a group -> tombstones synced in /api/cloud/status
    m1 = c1.post("/api/cloud/chat/send", json={"room": "SYNC1", "client_id": aid, "sender_name": "Alice", "recipient_id": bid, "text": "Keep me"}).get_json()["message"]
    m2 = c1.post("/api/cloud/chat/send", json={"room": "SYNC1", "client_id": aid, "sender_name": "Alice", "recipient_id": bid, "text": "Delete me"}).get_json()["message"]
    assert c1.post("/api/cloud/chat/delete", json={"room": "SYNC1", "client_id": aid, "recipient_id": bid, "id": m2["id"]}).status_code == 200

    grp = c1.post("/api/cloud/groups/create", json={"room": "SYNC1", "client_id": aid, "creator_name": "Alice", "name": "TempGroup", "member_ids": [bid]}).get_json()["group"]
    assert c1.delete(f"/api/cloud/groups/{grp['id']}", json={"room": "SYNC1", "client_id": aid}).status_code == 200

    st = c1.get(f"/api/cloud/status?room=SYNC1&client_id={bid}").get_json()
    assert m2["id"] in st["deleted_ids"]
    assert grp["id"] in st["deleted_groups"]
    assert any(m["id"] == m1["id"] for m in st["dm_messages"])
    assert not any(m["id"] == m2["id"] for m in st["dm_messages"])

    # Warm restart / second hub instance reading same state file preserves DMs, keys, and tombstones
    hub2 = InMemoryCloudHub(state_file=str(state_file))
    st2 = hub2.get_room_state("SYNC1", bid)
    assert any(m["id"] == m1["id"] for m in st2["dm_messages"])
    assert m2["id"] in st2["deleted_ids"]
    assert grp["id"] in st2["deleted_groups"]
    assert any(p["ip"] == aid and p["pub_key_jwk"] == {"kty": "EC", "crv": "P-256", "x": "ax", "y": "ay"} for p in st2["peers"])


class _FakePgStore:
    """In-memory mock of NeonPostgresStore to verify cross-instance sync & backups."""

    enabled = True

    def __init__(self):
        self.admin_state = None
        self.rooms = {}
        self.backups = {}

    def save_admin_state(self, payload):
        self.admin_state = json.loads(json.dumps(payload))

    def load_admin_state(self):
        return json.loads(json.dumps(self.admin_state)) if self.admin_state else None

    def upsert_room(self, room):
        self.rooms.setdefault(room["code"], {"meta": {}, "peers": {}, "groups": {}, "messages": [], "dm_threads": {}})
        self.rooms[room["code"]]["meta"] = {
            "locked": room.get("locked", False),
            "frozen": room.get("frozen", False),
            "description": room.get("description", ""),
            "persistent": room.get("persistent", False),
            "created_at": room.get("created_at", 0.0),
            "created_ts": room.get("created_ts", ""),
        }

    def list_room_codes(self, limit=100):
        return list(self.rooms.keys())[:limit]

    def upsert_peer(self, room_code, client_id, peer):
        self.rooms.setdefault(room_code, {"meta": {}, "peers": {}, "groups": {}, "messages": [], "dm_threads": {}})
        self.rooms[room_code]["peers"][client_id] = dict(peer)

    def upsert_message(self, room_code, msg):
        self.rooms.setdefault(room_code, {"meta": {}, "peers": {}, "groups": {}, "messages": [], "dm_threads": {}})
        self.rooms[room_code]["messages"].append(dict(msg))

    def load_room_snapshot(self, room_code):
        import time as _t
        r = self.rooms.get(room_code)
        if not r:
            return None
        return {
            "code": room_code,
            "meta": dict(r["meta"]),
            "updated_at": _t.time(),
            "peers": dict(r["peers"]),
            "groups": {},
            "messages": list(r["messages"]),
            "dm_threads": {},
            "deleted_ids": [],
            "deleted_groups": [],
        }

    def save_chat_backup(self, email, backup_data, meta):
        self.backups[email.lower()] = {"email": email.lower(), "backup_data": dict(backup_data), "meta": dict(meta), "updated_at": 1.0}
        return True

    def load_chat_backup(self, email):
        return self.backups.get(email.lower())

    def load_chat_backup_meta(self, email):
        rec = self.backups.get(email.lower())
        return {"email": rec["email"], "meta": rec["meta"], "updated_at": rec["updated_at"]} if rec else None

    def delete_chat_backup(self, email):
        return self.backups.pop(email.lower(), None) is not None

    def upsert_status(self, room_code, status_obj):
        pass

    def load_active_statuses(self, room_code, now_ts=None):
        return []

    def delete_status(self, status_id):
        return True


def test_admin_announcement_and_broadcast_cross_instance_sync(tmp_path: Path):
    pg = _FakePgStore()
    # Two independent Vercel-style instances sharing the same Postgres database
    admin_a = SuperAdminManager(state_file=tmp_path / "sa_a.json", pg_store=pg)
    admin_b = SuperAdminManager(state_file=tmp_path / "sa_b.json", pg_store=pg)
    hub_a = InMemoryCloudHub(pg_store=pg)
    hub_b = InMemoryCloudHub(pg_store=pg)

    # User joins room on Instance B
    hub_b.join_room("TEAM99", "u1", "Bob")

    # Super Admin on Instance A publishes global announcement -> Instance B picks it up live!
    pol = admin_a.update_policies({"announcement": "Server upgrade at 9 PM", "announcement_level": "warn"})
    assert pol["announcement_id"]
    admin_b._pg_last_sync = 0.0  # bypass 1.2s throttle in test
    pol_b = admin_b.public_policies()
    assert pol_b["announcement"] == "Server upgrade at 9 PM"
    assert pol_b["announcement_level"] == "warn"
    assert pol_b["announcement_id"] == pol["announcement_id"]

    # Super Admin on Instance A sends room broadcast (even though TEAM99 wasn't in hub_a RAM yet!)
    delivered = hub_a.broadcast_admin_message("Attention everyone!")
    assert "TEAM99" in delivered
    hub_b._pg_last_sync.clear()
    st_b = hub_b.get_room_state("TEAM99", "u1", admin_mgr=admin_b)
    assert any(m.get("kind") == "admin_notice" and m.get("text") == "Attention everyone!" for m in st_b["messages"])


def test_gmail_encrypted_chat_backup_save_restore_delete(tmp_path: Path):
    pg = _FakePgStore()
    hub = InMemoryCloudHub(pg_store=pg)
    admin = SuperAdminManager(state_file=tmp_path / "sa_bk.json", pg_store=pg)
    app = create_lanshare_ui_app(
        base_dir=tmp_path / "app_bk",
        auto_start_rx=False,
        cloud_mode=True,
        cloud_hub=hub,
        admin_mgr=admin,
    )
    c = app.test_client()

    # Invalid email rejected
    assert c.get("/api/cloud/backup/info?email=not-an-email").status_code == 400
    assert c.get("/api/cloud/backup/info?email=alice@gmail.com").get_json()["exists"] is False

    # Save encrypted chat backup under Gmail
    enc_payload = {"v": 1, "alg": "PBKDF2-AES256GCM", "iter": 120000, "salt": "c2FsdA==", "iv": "aXYxMjM=", "ct": "Y2lwaGVydGV4dA=="}
    sv = c.post("/api/cloud/backup/save", json={
        "email": "Alice@Gmail.com",
        "backup_pin": "my-secret-pin",
        "payload_enc": enc_payload,
        "meta": {"display_name": "Alice", "dm_count": 5, "group_count": 2, "message_count": 14},
    })
    assert sv.status_code == 200
    svj = sv.get_json()
    assert svj["email"] == "alice@gmail.com" and svj["storage"] == "neon_postgres"
    assert svj["meta"]["message_count"] == 14 and "pin_hash" not in svj["meta"]

    # Info check exposes safe metadata only
    info = c.get("/api/cloud/backup/info?email=alice@gmail.com").get_json()
    assert info["exists"] is True and info["meta"]["group_count"] == 2 and "pin_hash" not in info["meta"]

    # Wrong PIN rejected on restore & overwrite
    assert c.post("/api/cloud/backup/restore", json={"email": "alice@gmail.com", "backup_pin": "wrong"}).status_code == 403
    assert c.post("/api/cloud/backup/save", json={"email": "alice@gmail.com", "backup_pin": "newpin", "payload_enc": enc_payload}).status_code == 403

    # Correct PIN restores exact encrypted bundle
    res = c.post("/api/cloud/backup/restore", json={"email": "alice@gmail.com", "backup_pin": "my-secret-pin"})
    assert res.status_code == 200
    assert res.get_json()["payload_enc"]["ct"] == "Y2lwaGVydGV4dA=="

    # Delete requires valid PIN and removes backup
    assert c.post("/api/cloud/backup/delete", json={"email": "alice@gmail.com", "backup_pin": "wrong"}).status_code == 403
    assert c.post("/api/cloud/backup/delete", json={"email": "alice@gmail.com", "backup_pin": "my-secret-pin"}).status_code == 200
    assert c.get("/api/cloud/backup/info?email=alice@gmail.com").get_json()["exists"] is False

    # Frontend invariants for Gmail backup & banner dismissal
    html = (Path(__file__).resolve().parent.parent / "web" / "lanshare.html").read_text(encoding="utf-8")
    for token in ("openBackupModal", "saveGmailBackupUI", "restoreGmailBackupUI", "encryptBackupWithPin", "dismissGlobalAnnouncement"):
        assert token in html


def test_whatsapp_24h_status_privacy_viewers_expiration_and_contact_info(tmp_path: Path):
    c, hub, admin = _make_env(tmp_path)
    ja = c.post("/api/cloud/join", json={"room": "STAT1", "display_name": "Alice", "about": "Building LANShare"}).get_json()
    jb = c.post("/api/cloud/join", json={"room": "STAT1", "display_name": "Bob", "about": "Online 24/7"}).get_json()
    jc = c.post("/api/cloud/join", json={"room": "STAT1", "display_name": "Charlie"}).get_json()
    aid, bid, cid = ja["client_id"], jb["client_id"], jc["client_id"]

    # Profile about & avatar update syncs to peers
    tiny_png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    pr = c.post("/api/cloud/profile", json={"room": "STAT1", "client_id": aid, "display_name": "Alice", "avatar_url": tiny_png, "about": "At the office"})
    assert pr.status_code == 200 and pr.get_json()["about"] == "At the office"
    st_bob = c.get(f"/api/cloud/status?room=STAT1&client_id={bid}").get_json()
    alice_peer = next(p for p in st_bob["peers"] if p["ip"] == aid)
    assert alice_peer["about"] == "At the office" and alice_peer["avatar_url"] == tiny_png

    # 1. Alice posts "Only Share With Bob" text status (24h lifetime)
    s1_res = c.post("/api/cloud/statuses", json={
        "room": "STAT1",
        "client_id": aid,
        "display_name": "Alice",
        "kind": "text",
        "text": "Secret status for Bob only!",
        "bg_color": "#7c3aed",
        "privacy_mode": "only",
        "allowed_ids": [bid],
    })
    assert s1_res.status_code == 200
    s1 = s1_res.get_json()["status"]
    assert s1["expires_at"] - s1["created_at"] >= 86399.0
    assert s1["privacy_mode"] == "only" and s1["allowed_ids"] == [bid]

    # Bob sees s1 (without leaking owner's allowed_ids/viewers); Charlie sees NOTHING and cannot view it!
    bob_list = c.get(f"/api/cloud/statuses?room=STAT1&client_id={bid}").get_json()["statuses"]
    ch_list = c.get(f"/api/cloud/statuses?room=STAT1&client_id={cid}").get_json()["statuses"]
    assert len(bob_list) == 1 and bob_list[0]["id"] == s1["id"]
    assert "allowed_ids" not in bob_list[0] and "viewers" not in bob_list[0] and bob_list[0]["viewed_by_me"] is False
    assert ch_list == []
    assert c.post(f"/api/cloud/statuses/{s1['id']}/view", json={"room": "STAT1", "client_id": cid}).status_code == 403

    # Bob views s1 -> Alice's viewer receipt updates, Bob's viewed_by_me becomes True
    assert c.post(f"/api/cloud/statuses/{s1['id']}/view", json={"room": "STAT1", "client_id": bid, "display_name": "Bob"}).status_code == 200
    alice_list = c.get(f"/api/cloud/statuses?room=STAT1&client_id={aid}").get_json()["statuses"]
    assert alice_list[0]["view_count"] == 1 and alice_list[0]["viewers"][0]["client_id"] == bid
    bob_list2 = c.get(f"/api/cloud/statuses?room=STAT1&client_id={bid}").get_json()["statuses"]
    assert bob_list2[0]["viewed_by_me"] is True

    # 2. Alice posts "Everyone Except Bob" photo status -> Charlie sees it, Bob does NOT
    s2_res = c.post("/api/cloud/statuses", json={
        "room": "STAT1",
        "client_id": aid,
        "kind": "image",
        "media_url": tiny_png,
        "text": "Photo for everyone except Bob",
        "privacy_mode": "except",
        "excluded_ids": [bid],
    })
    assert s2_res.status_code == 200
    s2 = s2_res.get_json()["status"]
    assert [x["id"] for x in c.get(f"/api/cloud/statuses?room=STAT1&client_id={cid}").get_json()["statuses"]] == [s2["id"]]
    assert [x["id"] for x in c.get(f"/api/cloud/statuses?room=STAT1&client_id={bid}").get_json()["statuses"]] == [s1["id"]]

    # 3. 24-hour expiration automatically hides expired statuses
    hub._statuses["STAT1"][s1["id"]]["expires_at"] = 1.0
    assert c.get(f"/api/cloud/statuses?room=STAT1&client_id={bid}").get_json()["statuses"] == []

    # 4. Non-owner cannot delete s2; owner can delete s2
    assert c.delete(f"/api/cloud/statuses/{s2['id']}", json={"room": "STAT1", "client_id": cid}).status_code == 403
    assert c.delete(f"/api/cloud/statuses/{s2['id']}", json={"room": "STAT1", "client_id": aid}).status_code == 200
    assert c.get(f"/api/cloud/statuses?room=STAT1&client_id={cid}").get_json()["statuses"] == []

    # 5. Frontend invariants (zero external URLs + Status & Contact Info UI present)
    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")
    for text in (html, css):
        assert "http://" not in text and "https://" not in text and "cdn" not in text.lower()
    for token in (
        "openStatusCreateModal",
        "submitStatusUI",
        "openStatusViewerForOwner",
        "replyToActiveStatusUI",
        "openActiveChatInfo",
        "openContactInfoModal",
        "_privateMessagesWithPeer",
        "viewContactProfilePicFull",
        "status-strip",
        "contact-info-modal",
        "wallpaper-modal",
        "LocalWallpaperDB",
        "WALLPAPER_PRESETS",
        "openWallpaperModal",
        "applyChatWallpaper",
        "saveWallpaperSelectionUI",
        "resetWallpaperSelectionUI",
        "chat-wallpaper-layer",
    ):
        assert token in html
    assert ".chat-wallpaper-layer" in css and ".wp-presets-grid" in css
    # Strict local-only privacy invariant: server backend never stores or relays chat wallpapers
    backend_dir = Path(__file__).resolve().parent.parent / "lanshare"
    for py_name in ("cloud_room.py", "web_app.py", "neon_store.py"):
        assert "wallpaper" not in (backend_dir / py_name).read_text(encoding="utf-8").lower()


def test_dedup_groups_meet_ring_and_instant_local_invariants(tmp_path: Path):
    """Verify duplicate-group idempotency, meet_ring signaling to all group members,
    and frontend invariants for 0ms local boot, offline contacts, meeting links & universal screen share."""
    c, _hub, _admin = _make_env(tmp_path)

    # Three members join the same room
    aid = c.post("/api/cloud/join", json={"room": "GRP99", "display_name": "Alice", "public_key_jwk": {"kty": "EC", "x": "a"}}).get_json()["client_id"]
    bid = c.post("/api/cloud/join", json={"room": "GRP99", "display_name": "Bob", "public_key_jwk": {"kty": "EC", "x": "b"}}).get_json()["client_id"]
    cid = c.post("/api/cloud/join", json={"room": "GRP99", "display_name": "Charlie", "public_key_jwk": {"kty": "EC", "x": "c"}}).get_json()["client_id"]

    # 1. Duplicate group creation within 30s by same creator returns the exact same group (no double group)
    g1_res = c.post("/api/cloud/groups/create", json={
        "room": "GRP99",
        "client_id": aid,
        "name": "SPM",
        "member_ids": [aid, bid, cid],
    })
    assert g1_res.status_code == 200
    g1 = g1_res.get_json()["group"]

    g2_res = c.post("/api/cloud/groups/create", json={
        "room": "GRP99",
        "client_id": aid,
        "name": "  spm  ",
        "member_ids": [aid, bid, cid],
    })
    assert g2_res.status_code == 200
    g2 = g2_res.get_json()["group"]
    assert g2["id"] == g1["id"]

    alice_groups = c.get(f"/api/cloud/status?room=GRP99&client_id={aid}").get_json()["groups"]
    assert len(alice_groups) == 1
    assert alice_groups[0]["id"] == g1["id"]

    # 2. Starting a group video/screen meeting rings EVERY member in ONE single /api/meet/create call
    meet_res = c.post("/api/meet/create", json={
        "title": "SPM Call",
        "display_name": "Alice",
        "client_id": aid,
        "room": "GRP99",
        "group_id": g1["id"],
        "ring_targets": [bid, cid],
        "ring_payload": {"group_name": "SPM", "cam": True, "screen": True},
    })
    assert meet_res.status_code == 200
    meet_code = meet_res.get_json()["meeting"]["code"]

    for member_id in (bid, cid):
        sig_poll = c.get(f"/api/rtc/signal?room=GRP99&client_id={member_id}").get_json()
        rings = [s for s in sig_poll["signals"] if s.get("type") == "meet_ring"]
        assert len(rings) == 1
        assert rings[0]["from_id"] == aid
        assert rings[0]["payload"]["meet_code"] == meet_code
        assert rings[0]["payload"]["group_name"] == "SPM"
        assert rings[0]["payload"]["screen"] is True

    # 3. Frontend invariants for 0ms local hydration, offline persistence, dedup lock, meet_ring & universal screen share
    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html and "cdn" not in html.lower()
    for token in (
        "_hydrateLocalCloudUiInstant",
        "_buildCloudKnownPeersList",
        "lanshare_last_cloud_room",
        "groupCreating",
        "cg-submit-btn",
        "_acquireScreenStream",
        "pendingMeetRing",
        "joinGroupMeetingDirectly",
        "upgradeCallToMeetingLink",
        "meet_ring",
        "remoteStreamVersion",
        "_longPressSuppressUntil",
        "_patchBulkRowVisualInPlace",
        "_touchHoldingRow",
        'id="settings-modal"',
        'id="top-settings-btn"',
        "openSettingsModal",
        "openSettingsMediaPane",
        "Background Wallpaper",
        "Chat Backup",
        "Media Files",
        "Downloads &amp; Save Folder",
        'id="view-status"',
        'data-nav="status"',
        "renderStatusPage",
        "status-composer-screen",
        "toggleStatusPrivacySheet",
        'id="group-delete-modal"',
        "openGroupDeleteModal",
        "confirmGroupDeleteAction",
        "_clearGroupChatLocally",
        "Delete Chat Only (Stay in Group)",
        "Exit Group &amp; Delete",
        "top-device-chip",
        "Your device",
        "_startFastRtcRingPoller",
        "_acquireMeetCamAndMic",
        "_runAdaptiveMeetHeartbeatLoop",
        "iceCandidatePoolSize",
        "ice_batch",
    ):
        assert token in html
    # Bottom profile footer moved to top beside logo; wallpaper & backup live in Settings
    for removed_clutter in ('id="wallpaper-rail-btn"', 'id="backup-rail-btn"', 'id="backup-hdr-btn"', 'class="list-footer"'):
        assert removed_clutter not in html


def test_cross_instance_serverless_encrypted_file_and_chunked_download():
    """Verify encrypted direct & multi-chunk file uploads persist to Neon Postgres
    and download cleanly with exact ciphertext from a brand-new serverless instance."""
    class _PgFileStore:
        enabled = True
        def __init__(self):
            self.rooms = {}
            self.peers = {}
            self.groups = {}
            self.msgs = {}
            self.file_meta = {}
            self.file_chunks = {}
        def upsert_room(self, r): self.rooms[r["code"]] = r
        def upsert_peer(self, rc, cid, p): self.peers[(rc, cid)] = p
        def upsert_group(self, g): self.groups[g["id"]] = g
        def delete_group(self, rc, gid): self.groups.pop(gid, None)
        def upsert_message(self, rc, m): self.msgs[m["id"]] = m
        def delete_message(self, rc, mid): self.msgs.pop(mid, None)
        def clear_conv_messages(self, rc, cid): pass
        def upsert_file_meta(self, fid, rc, meta, complete):
            d = dict(meta)
            d["complete"] = bool(complete)
            self.file_meta[fid] = d
        def put_file_chunk(self, fid, idx, data):
            self.file_chunks.setdefault(fid, {})[int(idx)] = bytes(data)
        def load_file_meta(self, fid):
            m = self.file_meta.get(fid)
            return dict(m) if m else None
        def load_file_chunks(self, fid):
            return dict(self.file_chunks.get(fid, {}))
        def delete_file(self, fid):
            self.file_meta.pop(fid, None)
            self.file_chunks.pop(fid, None)
        def prune_expired_files(self, cutoff): pass
        def load_room_snapshot(self, rc):
            if rc not in self.rooms:
                return None
            return {
                "code": rc,
                "meta": {},
                "updated_at": __import__("time").time(),
                "peers": {cid: p for (r, cid), p in self.peers.items() if r == rc},
                "groups": {gid: g for gid, g in self.groups.items() if g.get("room") == rc},
                "messages": list(self.msgs.values()),
                "deleted_ids": [],
                "deleted_groups": [],
                "removed_groups": {},
            }

    pg = _PgFileStore()
    hub_a = InMemoryCloudHub(pg_store=pg)
    hub_b = InMemoryCloudHub(pg_store=pg)
    hub_c = InMemoryCloudHub(pg_store=pg)

    ja = hub_a.join_room("FILE1", "Alice")
    jb = hub_a.join_room("FILE1", "Bob")
    aid, bid = ja["client_id"], jb["client_id"]

    # 1. Direct encrypted file uploaded on Instance A -> downloaded on cold Instance C
    cipher_img = b"\x01\x02\x03ENCRYPTED_PNG_BYTES\xff\xfe" * 128
    res_dir = hub_a.add_direct_file(
        room_code="FILE1",
        filename="encrypted.bin",
        data=cipher_img,
        sender_id=aid,
        sender_name="Alice",
        recipient_id=bid,
        e2ee_file=True,
        e2ee={"v": 1, "iv": "abc123", "ct": "meta_ct"},
    )
    fid1 = res_dir["file_id"]
    assert fid1 not in hub_c._files  # cold instance has empty RAM
    dl1 = hub_c.get_file(fid1)
    assert dl1 is not None and dl1["complete"] is True
    assert dl1["chunks"][0] == cipher_img

    # 2. Multi-chunk encrypted video: init + chunk 0 on Instance A, chunk 1 + finalize on Instance B, download on Instance C
    part0 = b"CHUNK_ZERO_CIPHERTEXT_" * 500
    part1 = b"CHUNK_ONE_CIPHERTEXT__" * 400
    init_res = hub_a.init_file(
        room_code="FILE1",
        filename="encrypted.bin",
        size_bytes=len(part0) + len(part1),
        total_chunks=2,
        sender_id=aid,
        sender_name="Alice",
        recipient_id=bid,
        e2ee_file=True,
        e2ee={"v": 1, "iv": "vidiv", "ct": "vid_meta_ct"},
    )
    fid2 = init_res["file_id"]
    hub_a.put_chunk(fid2, 0, part0)
    hub_b.put_chunk(fid2, 1, part1)
    fin = hub_b.finalize_file(fid2, e2ee={"v": 1, "iv": "vidiv", "ct": "vid_meta_ct"})
    assert fin["ok"] is True

    assert fid2 not in hub_c._files
    dl2 = hub_c.get_file(fid2)
    assert dl2 is not None and dl2["complete"] is True
    assert dl2["chunks"][0] + dl2["chunks"][1] == part0 + part1


def test_real_whatsapp_read_receipts_and_strict_chronological_order(tmp_path: Path):
    """Verify messages start as Sent (not seen), advance to Delivered on poll (still not seen),
    only become Seen when the receiver explicitly opens the chat (/api/cloud/chat/seen),
    and always preserve exact chronological order between both participants."""
    c, _hub, _admin = _make_env(tmp_path)

    aid = c.post("/api/cloud/join", json={"room": "SEEN1", "display_name": "Alice"}).get_json()["client_id"]
    bid = c.post("/api/cloud/join", json={"room": "SEEN1", "display_name": "Bob"}).get_json()["client_id"]

    # Bob sends first, then Alice replies, then Bob sends again
    m1 = c.post("/api/cloud/chat/send", json={"room": "SEEN1", "client_id": bid, "sender_name": "Bob", "recipient_id": aid, "text": "First from Bob"}).get_json()["message"]
    assert m1["delivered_to"] == [] and m1["seen_by"] == []

    m2 = c.post("/api/cloud/chat/send", json={"room": "SEEN1", "client_id": aid, "sender_name": "Alice", "recipient_id": bid, "text": "Second from Alice"}).get_json()["message"]
    assert m2["delivered_to"] == [] and m2["seen_by"] == []

    m3 = c.post("/api/cloud/chat/send", json={"room": "SEEN1", "client_id": bid, "sender_name": "Bob", "recipient_id": aid, "text": "Third from Bob"}).get_json()["message"]
    assert m1["created_at"] < m2["created_at"] < m3["created_at"]

    # Bob polls status WITHOUT opening Alice's chat -> m2 becomes DELIVERED, NOT SEEN
    st_bob = c.get(f"/api/cloud/status?room=SEEN1&client_id={bid}").get_json()
    assert isinstance(st_bob.get("server_time"), (int, float))
    assert [m["id"] for m in st_bob["dm_messages"]] == [m1["id"], m2["id"], m3["id"]]
    m2_after_poll = [m for m in st_bob["dm_messages"] if m["id"] == m2["id"]][0]
    assert bid in m2_after_poll["delivered_to"]
    assert m2_after_poll["seen_by"] == []

    # Alice checks status -> m2 shows delivered (gray double tick), NOT seen (blue)
    st_alice_before = c.get(f"/api/cloud/status?room=SEEN1&client_id={aid}").get_json()
    assert [m["id"] for m in st_alice_before["dm_messages"]] == [m1["id"], m2["id"], m3["id"]]
    m2_for_alice = [m for m in st_alice_before["dm_messages"] if m["id"] == m2["id"]][0]
    assert bid in m2_for_alice["delivered_to"]
    assert m2_for_alice["seen_by"] == []

    # Bob opens Alice's chat -> calls /api/cloud/chat/seen -> NOW m2 is marked seen by Bob
    seen_res = c.post("/api/cloud/chat/seen", json={
        "room": "SEEN1",
        "client_id": bid,
        "recipient_id": aid,
        "message_ids": [m2["id"]],
    })
    assert seen_res.status_code == 200 and seen_res.get_json()["marked"] == 1

    st_alice_after = c.get(f"/api/cloud/status?room=SEEN1&client_id={aid}").get_json()
    m2_seen = [m for m in st_alice_after["dm_messages"] if m["id"] == m2["id"]][0]
    assert bid in m2_seen["seen_by"]

    # Frontend invariants for instant optimistic send, read receipts, and CSS tick states
    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html and "cdn" not in html.lower()
    for token in (
        "_renderMsgTickHtml",
        "_markActiveChatSeenIfVisible",
        "_cloudSendQueue",
        "_serverClockOffsetSec",
        "/api/cloud/chat/seen",
        "_pushNavState",
        "_handleHardwareBackPop",
        'id="msg-select-bar"',
        "toggleBulkSelectMsg",
        "onMsgRowPointerDown",
        "onMsgRowContextMenu",
        "openForwardModalMulti",
        "msgSelectCopy",
        "msgSelectDelete",
    ):
        assert token in html
    assert "Use Chrome/Edge/Safari on desktop or Chrome on Android." not in html
    for css_tok in (".msg-ticks.sending", ".msg-ticks.sent", ".msg-ticks.delivered", ".msg-ticks.seen", ".msg-select-bar", ".msg-row.msg-selected"):
        assert css_tok in css


def test_video_status_upload_range_streaming_and_pwa_auto_update(tmp_path: Path):
    """Verify 24h video statuses (direct & chunked), HTTP Range 206 streaming, privacy,
    cleanup on delete, and seamless PWA self-update via /api/version + /sw.js."""
    c, _hub, _admin = _make_env(tmp_path)

    aid = c.post("/api/cloud/join", json={"room": "VSTAT", "display_name": "Alice"}).get_json()["client_id"]
    bid = c.post("/api/cloud/join", json={"room": "VSTAT", "display_name": "Bob"}).get_json()["client_id"]
    cid = c.post("/api/cloud/join", json={"room": "VSTAT", "display_name": "Charlie"}).get_json()["client_id"]

    # 1. Direct video status upload + private post (only Bob can see)
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"VIDEO_FRAME_" * 200)
    up_res = c.post(
        "/api/cloud/statuses/media/direct",
        data={"room": "VSTAT", "client_id": aid, "file": (io.BytesIO(fake_mp4), "clip.mp4", "video/mp4")},
        content_type="multipart/form-data",
    )
    assert up_res.status_code == 200
    up_data = up_res.get_json()
    assert up_data["media_url"].startswith("/api/cloud/status-media/")

    st_res = c.post("/api/cloud/statuses", json={
        "room": "VSTAT",
        "client_id": aid,
        "display_name": "Alice",
        "kind": "video",
        "text": "Watch this clip!",
        "media_url": up_data["media_url"],
        "media_file_id": up_data["file_id"],
        "media_mime": "video/mp4",
        "media_dur": 8.5,
        "privacy_mode": "only",
        "allowed_ids": [bid],
    })
    assert st_res.status_code == 200
    st = st_res.get_json()["status"]
    assert st["kind"] == "video" and st["media_url"] == up_data["media_url"]

    # Bob sees it, Charlie does NOT
    bob_sts = c.get(f"/api/cloud/statuses?room=VSTAT&client_id={bid}").get_json()["statuses"]
    ch_sts = c.get(f"/api/cloud/statuses?room=VSTAT&client_id={cid}").get_json()["statuses"]
    assert len(bob_sts) == 1 and bob_sts[0]["kind"] == "video"
    assert ch_sts == []

    # Video streams cleanly with full 200 AND HTTP 206 Range support (for mobile Safari/Chrome playback)
    full_resp = c.get(up_data["media_url"])
    assert full_resp.status_code == 200 and full_resp.data == fake_mp4
    assert full_resp.headers.get("Accept-Ranges") == "bytes"

    rng_resp = c.get(up_data["media_url"], headers={"Range": "bytes=0-31"})
    assert rng_resp.status_code == 206
    assert rng_resp.data == fake_mp4[:32]
    assert rng_resp.headers.get("Content-Range") == f"bytes 0-31/{len(fake_mp4)}"

    # Deleting the video status also removes the stored video binary
    del_res = c.delete(f"/api/cloud/statuses/{st['id']}", json={"room": "VSTAT", "client_id": aid})
    assert del_res.status_code == 200
    assert c.get(up_data["media_url"]).status_code == 404

    # 2. Chunked video status upload (init -> chunks -> complete)
    ch0, ch1 = b"MP4_PART_ZERO_" * 100, b"MP4_PART_ONE__" * 100
    init_r = c.post("/api/cloud/statuses/media/init", json={
        "room": "VSTAT", "client_id": aid, "filename": "big.mp4",
        "size_bytes": len(ch0) + len(ch1), "total_chunks": 2, "mime": "video/mp4",
    })
    assert init_r.status_code == 200
    fid = init_r.get_json()["file_id"]
    assert c.post(f"/api/cloud/upload/chunk/{fid}/0", data=ch0).status_code == 200
    assert c.post(f"/api/cloud/upload/chunk/{fid}/1", data=ch1).status_code == 200
    comp_r = c.post(f"/api/cloud/statuses/media/complete/{fid}")
    assert comp_r.status_code == 200
    assert c.get(comp_r.get_json()["media_url"]).data == ch0 + ch1

    # 3. PWA auto-update endpoints & Service Worker headers
    ver_r = c.get("/api/version")
    assert ver_r.status_code == 200
    ver = ver_r.get_json()["version"]
    assert isinstance(ver, str) and len(ver) >= 6
    idx_html = c.get("/").get_data(as_text=True)
    assert f"window.__LS_VERSION__={json.dumps(ver)};" in idx_html
    sw_r = c.get("/sw.js")
    assert sw_r.status_code == 200
    assert "no-store" in sw_r.headers.get("Cache-Control", "").lower()
    sw_txt = sw_r.get_data(as_text=True)
    assert "LS_SW_UPDATED" in sw_txt and "SKIP_WAITING" in sw_txt and "skipWaiting()" in sw_txt

    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html and "cdn" not in html.lower()
    for token in (
        'accept="image/*,video/*"',
        'id="st-video-preview"',
        'id="sv-video"',
        "unmuteStatusVideo",
        "_uploadStatusVideoFile",
        "_checkAppAutoUpdate",
        "updateViaCache: 'none'",
    ):
        assert token in html
    assert ".sv-video" in css and ".sv-unmute-btn" in css


def test_fast_sync_receipt_timestamps_voice_played_and_status_hold(tmp_path: Path):
    """Verify fast-sync instant delivery with delivered_at, seen_at, voice played_at timestamps,
    Message Info UI, and touch-and-hold Status pause/resume invariants."""
    c, _hub, _admin = _make_env(tmp_path)

    aid = c.post("/api/cloud/join", json={"room": "FAST1", "display_name": "Alice"}).get_json()["client_id"]
    bid = c.post("/api/cloud/join", json={"room": "FAST1", "display_name": "Bob"}).get_json()["client_id"]

    # Alice sends a voice message to Bob -> starts Sent (no delivered_at, seen_at, played_at)
    vm = c.post("/api/cloud/chat/send", json={
        "room": "FAST1",
        "client_id": aid,
        "sender_name": "Alice",
        "recipient_id": bid,
        "text": "Voice note",
        "voice_b64": "UklGRg==",
        "voice_mime": "audio/webm",
        "voice_sec": 3.2,
    }).get_json()["message"]
    assert vm["delivered_to"] == [] and vm["delivered_at"] == {}
    assert vm["seen_by"] == [] and vm["seen_at"] == {}
    assert vm["played_by"] == [] and vm["played_at"] == {}

    # Bob's 250ms fast-sync receives it immediately and records delivered_at timestamp (NOT seen or played)
    fs_bob = c.get(f"/api/cloud/fast-sync?room=FAST1&client_id={bid}&since=0").get_json()
    assert fs_bob["ok"] is True
    assert len(fs_bob["dm_messages"]) == 1
    m_deliv = fs_bob["dm_messages"][0]
    assert bid in m_deliv["delivered_to"] and bid in m_deliv["delivered_at"]
    assert m_deliv["delivered_at"][bid]["ts"]
    assert m_deliv["seen_by"] == [] and m_deliv["played_by"] == []

    # Bob opens chat -> seen_at recorded (still not played)
    assert c.post("/api/cloud/chat/seen", json={
        "room": "FAST1", "client_id": bid, "recipient_id": aid, "message_ids": [vm["id"]],
    }).status_code == 200
    fs_alice1 = c.get(f"/api/cloud/fast-sync?room=FAST1&client_id={aid}&since=0").get_json()
    m_seen = fs_alice1["dm_messages"][0]
    assert bid in m_seen["seen_by"] and bid in m_seen["seen_at"]
    assert m_seen["played_by"] == []

    # Bob presses play on the voice message -> played_at recorded
    play_r = c.post("/api/cloud/chat/played", json={
        "room": "FAST1", "client_id": bid, "recipient_id": aid, "message_ids": [vm["id"]],
    })
    assert play_r.status_code == 200 and play_r.get_json()["marked"] == 1
    fs_alice2 = c.get(f"/api/cloud/fast-sync?room=FAST1&client_id={aid}&since=0").get_json()
    m_played = fs_alice2["dm_messages"][0]
    assert bid in m_played["played_by"] and bid in m_played["played_at"]
    assert m_played["played_at"][bid]["ts"]

    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html and "cdn" not in html.lower()
    for token in (
        'id="msg-info-modal"',
        'id="ms-info-btn"',
        "openMsgInfoModal",
        "markVoiceMsgPlayed",
        "/api/cloud/chat/played",
        "/api/cloud/fast-sync",
        "_applyFastSyncMessages",
        "onStatusStagePointerDown",
        "onStatusStagePointerUp",
    ):
        assert token in html
    assert ".sv-prog-seg.active.paused" in css and ".mi-section" in css


def test_wifi_display_name_and_mobile_screen_presenter_invariants(tmp_path: Path):
    """Verify shared Wi-Fi display name persistence across peers, local Wi-Fi SSID status key,
    and explicit Mobile Live Screen Presenter (never silently opening the rear camera)."""
    c, _hub, _admin = _make_env(tmp_path)

    # 1. Join a cloud Wi-Fi room -> default room_display_name is empty
    j1 = c.post("/api/cloud/join", json={"room": "WIFI-D724", "display_name": "PhoneA"}).get_json()
    assert j1["room"] == "WIFI-D724"
    assert j1.get("room_display_name", "") == ""

    # 2. Rename Wi-Fi to real SSID -> persists for all peers on the same Wi-Fi
    ren = c.post("/api/cloud/room/name", json={"room": "WIFI-D724", "display_name": "Home_Fiber_5G"})
    assert ren.status_code == 200
    assert ren.get_json()["room_display_name"] == "Home_Fiber_5G"

    # Second device joining sees the real Wi-Fi name immediately
    j2 = c.post("/api/cloud/join", json={"room": "WIFI-D724", "display_name": "LaptopB"}).get_json()
    assert j2["room_display_name"] == "Home_Fiber_5G"

    # Status poll also returns room_display_name
    st = c.get(f"/api/cloud/status?room=WIFI-D724&client_id={j1['client_id']}").get_json()
    assert st["room_display_name"] == "Home_Fiber_5G"

    # Clearing resets back to default
    clr = c.post("/api/cloud/room/name", json={"room": "WIFI-D724", "display_name": ""})
    assert clr.status_code == 200 and clr.get_json()["room_display_name"] == ""

    # 3. Local status endpoint exposes wifi_ssid key (string, auto-detected on Windows desktop)
    loc = c.get("/local/lanshare/status")
    assert loc.status_code == 200
    assert isinstance(loc.get_json().get("wifi_ssid"), str)

    # 4. Frontend invariants: Wi-Fi rename UI + explicit Mobile Screen Presenter chooser
    web_dir = Path(__file__).resolve().parent.parent / "web"
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html and "cdn" not in html.lower()
    for token in (
        "renameCloudRoomPrompt",
        "/api/cloud/room/name",
        'id="mobile-screen-modal"',
        'id="presenter-overlay"',
        'id="presenter-canvas"',
        'id="call-presenter-btn"',
        'id="meet-presenter-btn"',
        "_promptMobileScreenChoice",
        "resolveMobileScreenChoice",
        "_startMobilePresenterStream",
        "openMobilePresenterBoard",
        "minimizeMobilePresenterBoard",
        "_stopMobilePresenterBoard",
        "captureStream",
    ):
        assert token in html
    assert ".presenter-overlay" in css and ".wifi-label-wrap" in css
