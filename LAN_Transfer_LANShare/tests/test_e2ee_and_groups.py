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
