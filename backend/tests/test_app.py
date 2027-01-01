"""End-to-end API tests in mock mode: admin bootstrap → create user →
user login → FBR settings → CSV upload → invoices submitted → receipt/QR →
soft deletes → deactivation."""

import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_URL"] = "sqlite:///./test_fbr.db"
os.environ["ADMIN_EMAIL"] = "admin@example.com"
os.environ["ADMIN_PASSWORD"] = "admin123"

import jwt
import pytest
from fastapi.testclient import TestClient

if os.path.exists("test_fbr.db"):
    os.remove("test_fbr.db")

from app.config import get_settings
from app.main import app

client = TestClient(app)

CSV_OK = """pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,buyer_address,buyer_registration_type,product_description,hs_code,rate,uom,quantity,unit_price,sale_type,scenario_id
POS-1,2026-08-15,1234567,ABC Traders,Punjab,Lahore,Registered,Laptop,8471.3010,18%,"Numbers, pieces, units",2,150000,Goods at standard rate (default),SN001
POS-1,2026-08-15,1234567,ABC Traders,Punjab,Lahore,Registered,Mouse,8471.6020,18%,"Numbers, pieces, units",5,2500,Goods at standard rate (default),SN001
POS-2,2026-08-15,,Walk-in,Sindh,Karachi,Unregistered,Phone,8517.1219,18%,"Numbers, pieces, units",1,45000,Goods at standard rate (default),SN002
"""


@pytest.fixture(autouse=True, scope="module")
def cleanup():
    yield
    if os.path.exists("test_fbr.db"):
        os.remove("test_fbr.db")


def _login(email, password):
    resp = client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


@pytest.fixture(scope="module")
def admin_headers():
    return _login("admin@example.com", "admin123")


# Temp passwords are now server-generated (see test_create_user_...
# below) — this stashes one across two sequential tests that both need
# the same account's real temp password (create → later re-login).
_stash = {}

SHOP_REAL_PASSWORD = "Str0ng!Passw0rd99"


@pytest.fixture(scope="module")
def user_headers(admin_headers):
    resp = client.post(
        "/api/admin/users",
        json={"email": "shop@example.com", "full_name": "Shop Owner"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    user_id = resp.json()["id"]
    shop_temp_password = resp.json()["temp_password"]
    assert len(shop_temp_password) == 6
    assert shop_temp_password.isalnum() and shop_temp_password == shop_temp_password.upper()
    # FBR settings are admin-managed only — configure them here so every
    # other test can assume a working seller profile is already in place.
    resp = client.put(
        f"/api/admin/users/{user_id}/fbr-settings",
        json={
            "fbr_env": "mock",
            "seller_ntn_cnic": "7654321",
            "seller_business_name": "Shop Owner Pvt Ltd",
            "seller_province": "Punjab",
            "seller_address": "Lahore",
            "default_scenario": "SN001",
        },
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text

    # Admin-issued passwords are temporary — first login must replace it
    # before the account can do real work (mirrors the actual product flow).
    login = client.post(
        "/api/auth/login",
        json={"email": "shop@example.com", "password": shop_temp_password},
    )
    assert login.status_code == 200, login.text
    assert login.json()["must_change_password"] is True
    temp_headers = {"Authorization": f"Bearer {login.json()['token']}"}
    resp = client.post(
        "/api/auth/set-password",
        json={
            "new_password": SHOP_REAL_PASSWORD,
            "confirm_password": SHOP_REAL_PASSWORD,
        },
        headers=temp_headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["must_change_password"] is False

    return _login("shop@example.com", SHOP_REAL_PASSWORD)


def test_password_strength_scoring():
    from app.auth import password_strength

    # The only real requirement is length >= 8 — no complexity scoring.
    assert password_strength("short1!")["ok"] is False  # 7 chars
    assert password_strength("abcdefgh")["ok"] is True  # 8 chars, no complexity needed
    assert password_strength("alllowercase")["ok"] is True
    assert password_strength("Str0ng!Passw0rd")["ok"] is True
    assert password_strength("short1!")["length"] == 7


def test_must_change_password_gates_real_actions(admin_headers):
    # A fresh admin-created user, never through the fixture's set-password step.
    resp = client.post(
        "/api/admin/users",
        json={"email": "temp@example.com", "full_name": "Temp User"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    user_id = resp.json()["id"]
    assert resp.json()["must_change_password"] is True
    temp_password = resp.json()["temp_password"]

    login = client.post(
        "/api/auth/login", json={"email": "temp@example.com", "password": temp_password}
    )
    assert login.status_code == 200
    assert login.json()["must_change_password"] is True
    temp_headers = {"Authorization": f"Bearer {login.json()['token']}"}

    # Real work is blocked until the password is replaced.
    resp = client.post(
        "/api/uploads",
        files={"file": ("x.csv", "a,b\n1,2\n", "text/csv")},
        headers=temp_headers,
    )
    assert resp.status_code == 403
    assert "set your own password" in resp.json()["detail"]

    # Weak password rejected server-side, regardless of the client meter.
    resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "weak", "confirm_password": "weak"},
        headers=temp_headers,
    )
    assert resp.status_code == 400

    # Mismatched confirmation rejected.
    resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "Str0ng!Passw0rd", "confirm_password": "Different1!"},
        headers=temp_headers,
    )
    assert resp.status_code == 400

    # Strong, matching password succeeds.
    resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "Str0ng!Passw0rd", "confirm_password": "Str0ng!Passw0rd"},
        headers=temp_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["must_change_password"] is False
    fresh_headers = {"Authorization": f"Bearer {resp.json()['token']}"}

    # The OLD token (the one that made this very set-password call) is now
    # dead — token_version bumped, so it can't be reused to change the
    # password again or do anything else. Must use the fresh token above.
    resp = client.get("/api/auth/me", headers=temp_headers)
    assert resp.status_code == 401
    resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "AnotherStrong1!", "confirm_password": "AnotherStrong1!"},
        headers=temp_headers,
    )
    assert resp.status_code == 401

    # Uploads no longer blocked by the password gate (fails for a different,
    # expected reason — bad CSV columns — proving the 403 gate is gone).
    resp = client.post(
        "/api/uploads",
        files={"file": ("x.csv", "a,b\n1,2\n", "text/csv")},
        headers=fresh_headers,
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "failed"

    # Re-login with the new password succeeds and no longer flags the account.
    relogin = client.post(
        "/api/auth/login", json={"email": "temp@example.com", "password": "Str0ng!Passw0rd"}
    )
    assert relogin.status_code == 200
    assert relogin.json()["must_change_password"] is False

    # Old temp password no longer works.
    old_login = client.post(
        "/api/auth/login", json={"email": "temp@example.com", "password": temp_password}
    )
    assert old_login.status_code == 401

    client.delete(f"/api/admin/users/{user_id}", headers=admin_headers)


def test_admin_with_temp_password_blocked_from_admin_routes(admin_headers):
    # A freshly created SECOND admin, still on their temp password, must not
    # get admin power for free — otherwise the whole gate is pointless for
    # admin accounts specifically.
    resp = client.post(
        "/api/admin/users",
        json={"email": "newadmin@example.com", "full_name": "New Admin", "role": "admin"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    new_admin_id = resp.json()["id"]
    new_admin_temp_password = resp.json()["temp_password"]

    login = client.post(
        "/api/auth/login",
        json={"email": "newadmin@example.com", "password": new_admin_temp_password},
    )
    assert login.status_code == 200
    assert login.json()["must_change_password"] is True
    temp_admin_headers = {"Authorization": f"Bearer {login.json()['token']}"}

    # Admin-role check passes (it IS an admin) but the password gate blocks
    # every admin action until they set their own password.
    assert client.get("/api/admin/users", headers=temp_admin_headers).status_code == 403
    assert (
        client.post(
            "/api/admin/users",
            json={"email": "x@example.com", "full_name": "X"},
            headers=temp_admin_headers,
        ).status_code
        == 403
    )

    resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "Str0ng!AdminPass", "confirm_password": "Str0ng!AdminPass"},
        headers=temp_admin_headers,
    )
    assert resp.status_code == 200
    fresh_admin_headers = {"Authorization": f"Bearer {resp.json()['token']}"}

    # Now admin routes work normally.
    assert client.get("/api/admin/users", headers=fresh_admin_headers).status_code == 200

    client.delete(f"/api/admin/users/{new_admin_id}", headers=admin_headers)


def test_password_strength_endpoint(user_headers):
    resp = client.post("/api/auth/password-strength", json={"password": "Str0ng!Passw0rd"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    resp = client.post("/api/auth/password-strength", json={"password": "weak"})
    assert resp.json()["ok"] is False


def test_call_handles_malformed_json_response_without_crashing(monkeypatch):
    # Regression test: FBR returning 200 OK with a non-JSON/malformed body
    # (a real incident hit live) must not let json.JSONDecodeError propagate
    # uncaught past _call() — it should retry, then raise a clean FBRError.
    import httpx as httpx_module

    from app.fbr import client
    from app.models import FbrSettings

    calls = {"n": 0}

    class FakeResponse:
        status_code = 200
        text = '{"validationResponse": {"statusCode": "00" "error": "}'  # malformed

        def raise_for_status(self):
            pass

        def json(self):
            import json as json_module

            return json_module.loads(self.text)  # raises JSONDecodeError

    def fake_post(url, headers, json, timeout):
        calls["n"] += 1
        return FakeResponse()

    monkeypatch.setattr(httpx_module, "post", fake_post)
    monkeypatch.setattr(client.time, "sleep", lambda _: None)  # skip real backoff

    fbr = FbrSettings(fbr_env="sandbox", fbr_token="test-token")
    with pytest.raises(client.FBRError, match="failed to parse as JSON"):
        client._call("https://example.invalid/x", {}, fbr)

    # Retried the configured number of times (default retries=2 -> 3 attempts).
    assert calls["n"] == 3


def test_is_valid_checks_item_level_statuses():
    # Spec v1.12 §4.1.5: outer statusCode can be "00" while items fail.
    from app.fbr.client import is_valid

    assert is_valid(
        {"validationResponse": {"statusCode": "00", "invoiceStatuses": [{"statusCode": "00"}]}}
    )
    assert not is_valid(
        {
            "validationResponse": {
                "statusCode": "00",
                "status": "invalid",
                "invoiceStatuses": [{"statusCode": "00"}, {"statusCode": "01"}],
            }
        }
    )
    assert not is_valid({"validationResponse": {"statusCode": "01"}})
    # invoiceStatuses may be null (spec §4.1.4)
    assert is_valid({"validationResponse": {"statusCode": "00", "invoiceStatuses": None}})


def test_applicable_scenarios_matrix():
    from app.fbr.scenarios import applicable_scenarios

    assert applicable_scenarios("Manufacturer", "Steel") == ["SN003", "SN004", "SN011"]
    assert "SN025" not in applicable_scenarios("Manufacturer", "Pharmaceuticals")
    assert "SN025" in applicable_scenarios("Importer", "Pharmaceuticals")
    assert applicable_scenarios("Service Provider", "Services") == ["SN018", "SN019"]
    retailer_fmcg = applicable_scenarios("Retailer", "FMCG")
    assert retailer_fmcg == ["SN008", "SN026", "SN027", "SN028"]


def test_error_code_guidance_appended():
    from app.fbr.client import error_text

    text = error_text(
        {
            "validationResponse": {
                "statusCode": "01",
                "errorCode": "0019",
                "error": "HS Code is either not provided or invalid",
            }
        }
    )
    # Original FBR message preserved, plus PRAL's published remediation.
    assert "HS Code is either not provided or invalid" in text
    assert "reference API" in text

    # Unrecognized code: message passes through unchanged, no crash.
    text2 = error_text(
        {"validationResponse": {"statusCode": "01", "errorCode": "9999", "error": "Some new error"}}
    )
    assert text2 == "Some new error"


def test_scenario_sample_data_covers_all_28():
    from app.fbr.scenario_samples import SCENARIO_SAMPLE_ITEMS

    assert len(SCENARIO_SAMPLE_ITEMS) == 28
    for code in (f"SN{n:03d}" for n in range(1, 29)):
        item = SCENARIO_SAMPLE_ITEMS[code]
        assert item["hsCode"]
        assert item["saleType"]
        assert item["quantity"] > 0
        # 3rd Schedule / retail-reduced-rate goods (SN008, SN027, SN028) are
        # priced via fixedNotifiedValueOrRetailPrice instead —
        # valueSalesExcludingST is legitimately 0 for those, not missing data.
        assert item["valueSalesExcludingST"] > 0 or item["fixedNotifiedValueOrRetailPrice"] > 0


def test_third_schedule_scenarios_price_off_fixed_value():
    from app.fbr.scenario_samples import SCENARIO_SAMPLE_ITEMS

    for code in ("SN008", "SN027", "SN028"):
        item = SCENARIO_SAMPLE_ITEMS[code]
        assert item["valueSalesExcludingST"] == 0
        assert item["fixedNotifiedValueOrRetailPrice"] > 0

    # SN028's official sample also requires an SRO schedule reference.
    sn028 = SCENARIO_SAMPLE_ITEMS["SN028"]
    assert sn028["sroScheduleNo"]
    assert sn028["sroItemSerialNo"]




def test_scenario_aware_csv_template(user_headers):
    resp = client.get("/api/uploads/template?scenario=SN015", headers=user_headers)
    assert resp.status_code == 200
    rows = resp.text.strip().splitlines()
    assert len(rows) == 2  # header + one official-sample row
    assert "SN015" in rows[1]

    # Unknown scenario -> 404, not a silent empty file.
    resp = client.get("/api/uploads/template?scenario=SN999", headers=user_headers)
    assert resp.status_code == 404


def test_scenario_catalog(user_headers):
    resp = client.get("/api/uploads/scenario-catalog", headers=user_headers)
    assert resp.status_code == 200
    codes = {s["code"] for s in resp.json()}
    assert codes == {f"SN{n:03d}" for n in range(1, 29)}


def test_every_scenario_csv_template_parses_cleanly(user_headers):
    # Each of the 28 official-sample templates must itself pass our own CSV
    # pipeline — otherwise "download the sample for this scenario" would
    # hand the customer a file our own uploader rejects. Parse-only (not a
    # live upload) so this doesn't disturb invoice counts other tests assert.
    from app.services.csv_processor import _parse_rows

    for n in range(1, 29):
        code = f"SN{n:03d}"
        resp = client.get(f"/api/uploads/template?scenario={code}", headers=user_headers)
        assert resp.status_code == 200, code
        rows = _parse_rows(resp.text)  # raises CsvError if malformed
        assert len(rows) == 1 and rows[0]["scenario_id"] == code


def test_login_rejects_bad_password():
    resp = client.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": "wrong"},
    )
    assert resp.status_code == 401


def test_auth_required():
    assert client.get("/api/invoices").status_code == 401
    assert client.get("/api/admin/users").status_code == 401


def test_admin_only(user_headers):
    assert client.get("/api/admin/users", headers=user_headers).status_code == 403


def test_fbr_settings_read_only_for_user(user_headers):
    # GET still works — users can view the settings an admin configured.
    data = client.get("/api/settings/fbr", headers=user_headers).json()
    assert data["seller_business_name"] == "Shop Owner Pvt Ltd"
    assert data["has_sandbox_token"] is False
    assert data["has_production_token"] is False
    assert data["can_submit_production"] is False

    # PUT is retired for regular users — 403, not a silent no-op.
    resp = client.put(
        "/api/settings/fbr",
        json={"fbr_env": "sandbox", "seller_business_name": "Hacked Name"},
        headers=user_headers,
    )
    assert resp.status_code == 403

    # An unauthenticated caller gets 401 (auth checked first), not the
    # admin-specific 403 message, which would be misleading with no token.
    resp = client.put(
        "/api/settings/fbr", json={"fbr_env": "sandbox"}
    )
    assert resp.status_code == 401

    # Confirm nothing changed.
    data2 = client.get("/api/settings/fbr", headers=user_headers).json()
    assert data2["seller_business_name"] == "Shop Owner Pvt Ltd"
    assert data2["fbr_env"] == "mock"


def test_admin_manages_user_fbr_settings(admin_headers, user_headers):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    shop = next(u for u in users if u["email"] == "shop@example.com")
    ORIGINAL_PROFILE = {
        "fbr_env": "mock",
        "seller_ntn_cnic": "7654321",
        "seller_business_name": "Shop Owner Pvt Ltd",
        "seller_province": "Punjab",
        "seller_address": "Lahore",
        "default_scenario": "SN001",
    }

    try:
        # A non-admin (even for their own account) cannot reach the admin route.
        resp = client.put(
            f"/api/admin/users/{shop['id']}/fbr-settings",
            json={"fbr_env": "sandbox"},
            headers=user_headers,
        )
        assert resp.status_code == 403

        resp = client.get(
            f"/api/admin/users/{shop['id']}/fbr-settings", headers=user_headers
        )
        assert resp.status_code == 403

        # Admin can read and update it.
        resp = client.get(
            f"/api/admin/users/{shop['id']}/fbr-settings", headers=admin_headers
        )
        assert resp.status_code == 200
        assert resp.json()["seller_business_name"] == "Shop Owner Pvt Ltd"

        resp = client.put(
            f"/api/admin/users/{shop['id']}/fbr-settings",
            json={
                "fbr_env": "mock",
                "seller_ntn_cnic": "9999999",
                "seller_ntn": "1234567",
                "seller_business_name": "Renamed By Admin",
                "seller_province": "Sindh",
                "seller_address": "Karachi",
                "default_scenario": "SN002",
            },
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["seller_business_name"] == "Renamed By Admin"
        assert resp.json()["seller_ntn"] == "1234567"

        # The user sees the admin's change but still cannot edit it themselves.
        seen = client.get("/api/settings/fbr", headers=user_headers).json()
        assert seen["seller_business_name"] == "Renamed By Admin"
        assert seen["seller_ntn"] == "1234567"
        # seller_ntn is display-only — never sent to FBR as sellerNTNCNIC.
        assert seen["seller_ntn_cnic"] == "9999999"
    finally:
        # Always restore the shared profile, even if an assertion above
        # failed — later tests (e.g. test_csv_upload_and_receipts) hard-code
        # this exact seller profile, and a skipped restore would corrupt
        # module-scoped state and mask the real failure in an unrelated test.
        resp = client.put(
            f"/api/admin/users/{shop['id']}/fbr-settings",
            json=ORIGINAL_PROFILE,
            headers=admin_headers,
        )
        assert resp.status_code == 200


def test_csv_template(user_headers):
    resp = client.get("/api/uploads/template", headers=user_headers)
    assert resp.status_code == 200
    assert "pos_invoice_no" in resp.text
    assert "scenario_id" in resp.text  # the shared fixture's user is in mock mode

    # Unauthenticated download is no longer allowed — the response has to
    # be shaped by the requesting user's own FBR environment.
    assert client.get("/api/uploads/template").status_code == 401


def test_production_account_template_omits_scenario_id(admin_headers, user_headers):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    shop = next(u for u in users if u["email"] == "shop@example.com")
    ORIGINAL_PROFILE = {
        "fbr_env": "mock",
        "seller_ntn_cnic": "7654321",
        "seller_business_name": "Shop Owner Pvt Ltd",
        "seller_province": "Punjab",
        "seller_address": "Lahore",
        "default_scenario": "SN001",
    }
    try:
        client.put(
            f"/api/admin/users/{shop['id']}/fbr-settings",
            json={**ORIGINAL_PROFILE, "fbr_env": "production"},
            headers=admin_headers,
        )
        resp = client.get("/api/uploads/template", headers=user_headers)
        assert resp.status_code == 200
        header_row = resp.text.splitlines()[0]
        assert "scenario_id" not in header_row.split(",")
        assert "pos_invoice_no" in header_row

        # A scenario-specific sandbox download still carries scenario_id
        # regardless of env — the frontend just never surfaces it to a
        # production account in the first place.
        scenario_resp = client.get(
            "/api/uploads/template?scenario=SN001", headers=user_headers
        )
        assert "scenario_id" in scenario_resp.text.splitlines()[0]
    finally:
        client.put(
            f"/api/admin/users/{shop['id']}/fbr-settings",
            json=ORIGINAL_PROFILE,
            headers=admin_headers,
        )


def test_csv_upload_and_receipts(user_headers):
    resp = client.post(
        "/api/uploads",
        files={"file": ("sales.csv", CSV_OK, "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    upload = resp.json()
    assert upload["status"] == "completed"
    assert upload["total_rows"] == 3
    assert upload["invoices_created"] == 2  # POS-1 (2 items) + POS-2 (1 item)
    assert upload["invoices_submitted"] == 2

    invoices = client.get("/api/invoices", headers=user_headers).json()
    assert len(invoices) == 2
    assert all(i["status"] == "submitted" for i in invoices)
    assert all(i["fbr_invoice_number"].startswith("MOCK") for i in invoices)

    # POS-1: 2×150000 + 5×2500 = 312500 excl; 18% tax = 56250
    pos1 = next(i for i in invoices if i["pos_invoice_no"] == "POS-1")
    assert pos1["total_excl"] == 312500.0
    assert pos1["total_tax"] == 56250.0

    detail = client.get(f"/api/invoices/{pos1['id']}", headers=user_headers).json()
    assert detail["qr"].startswith("data:image/png;base64")
    assert detail["payload"]["sellerNTNCNIC"] == "7654321"
    assert detail["payload"]["scenarioId"] == "SN001"
    assert len(detail["items"]) == 2
    assert detail["fbr_response"]["validationResponse"]["statusCode"] == "00"
    # Spec v1.12: extraTax is numeric; mock returns per-item statuses
    assert isinstance(detail["payload"]["items"][0]["extraTax"], (int, float))
    item_statuses = detail["fbr_response"]["validationResponse"]["invoiceStatuses"]
    assert len(item_statuses) == 2
    assert all(s["statusCode"] == "00" for s in item_statuses)


def test_csv_upload_bad_format(user_headers):
    resp = client.post(
        "/api/uploads",
        files={"file": ("bad.csv", "foo,bar\n1,2\n", "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "failed"
    assert "Missing required columns" in resp.json()["error"]


def test_users_cannot_delete_uploads(user_headers):
    # An upload can only be removed by an admin — the user-facing DELETE
    # route doesn't exist (so this is a no-op 404, nothing is removed).
    # Deleting a *test* invoice is allowed — see
    # test_user_can_delete_test_invoice_only.
    up_id = client.get("/api/uploads", headers=user_headers).json()[0]["id"]
    assert client.delete(
        f"/api/uploads/{up_id}", headers=user_headers
    ).status_code in (404, 405)


def test_admin_stats(admin_headers):
    stats = client.get("/api/admin/stats", headers=admin_headers).json()
    assert stats["total_users"] == 2
    assert stats["total_invoices"] == 2
    assert stats["submitted_invoices"] == 2

def _make_account(admin_headers, email, **fbr_overrides):
    """Create a throwaway user with a real password + FBR settings, return
    its bearer headers and id. Keeps env-specific tests off the shared
    shop@example.com account whose invoice counts other tests assert on."""
    resp = client.post(
        "/api/admin/users",
        json={"email": email, "full_name": email.split("@")[0]},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    uid = resp.json()["id"]
    temp = resp.json()["temp_password"]
    settings = {
        "fbr_env": "mock",
        "seller_ntn_cnic": "7654321",
        "seller_business_name": "Promo Pvt Ltd",
        "seller_province": "Sindh",
        "seller_address": "Karachi",
        "default_scenario": "SN001",
        **fbr_overrides,
    }
    assert (
        client.put(
            f"/api/admin/users/{uid}/fbr-settings", json=settings, headers=admin_headers
        ).status_code
        == 200
    )
    login = client.post(
        "/api/auth/login", json={"email": email, "password": temp}
    )
    th = {"Authorization": f"Bearer {login.json()['token']}"}
    done = client.post(
        "/api/auth/set-password",
        json={"new_password": "Str0ng!Passw0rd99", "confirm_password": "Str0ng!Passw0rd99"},
        headers=th,
    )
    return {"Authorization": f"Bearer {done.json()['token']}"}, uid


_ENV_CSV = (
    "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
    "buyer_address,buyer_registration_type,product_description,hs_code,"
    "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
    "POS-ENV-1,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
    "Widget,0101.2100,18%,\"Numbers, pieces, units\",1,1000,"
    "Goods at standard rate (default),SN002\n"
)


def test_admin_manages_seller_strns(admin_headers):
    headers, uid = _make_account(admin_headers, "strns@example.com")
    base = {
        "fbr_env": "mock",
        "seller_ntn_cnic": "7654321",
        "seller_business_name": "Strn Pvt Ltd",
        "seller_province": "Sindh",
        "seller_address": "Karachi",
        "default_scenario": "SN001",
    }

    def put(extra):
        r = client.put(
            f"/api/admin/users/{uid}/fbr-settings",
            json={**base, **extra},
            headers=admin_headers,
        )
        assert r.status_code == 200, r.text
        return r.json()

    # Several entries round-trip; each half is trimmed and rows missing
    # either half are dropped.
    out = put(
        {
            "strns": [
                {"business_name": "  Alpha Traders ", "strn": " 111 "},
                {"business_name": "Beta Foods", "strn": "222"},
                {"business_name": "", "strn": "333"},
                {"business_name": "No Number", "strn": ""},
            ]
        }
    )
    assert out["strns"] == [
        {"business_name": "Alpha Traders", "strn": "111"},
        {"business_name": "Beta Foods", "strn": "222"},
    ]

    # The user sees them, read-only.
    assert (
        client.get("/api/settings/fbr", headers=headers).json()["strns"]
        == out["strns"]
    )

    # Omitting the key leaves the saved list untouched; [] clears it.
    assert len(put({})["strns"]) == 2
    assert put({"strns": []})["strns"] == []


def test_invoice_receipt_includes_seller_strns(admin_headers):
    headers, _ = _make_account(
        admin_headers,
        "strnreceipt@example.com",
        strns=[
            {"business_name": "Alpha", "strn": "111"},
            {"business_name": "Beta", "strn": "222"},
        ],
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("s.csv", _ENV_CSV, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    inv_id = client.get(
        f"/api/invoices?upload_id={up['id']}", headers=headers
    ).json()[0]["id"]
    detail = client.get(f"/api/invoices/{inv_id}", headers=headers).json()
    assert detail["seller"]["strns"] == [
        {"business_name": "Alpha", "strn": "111"},
        {"business_name": "Beta", "strn": "222"},
    ]


def test_upload_target_env_is_stamped_and_history_splits(admin_headers):
    headers, uid = _make_account(
        admin_headers, "envsplit@example.com", can_submit_production=True
    )

    sbx = client.post(
        "/api/uploads",
        files={"file": ("s.csv", _ENV_CSV, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    prod = client.post(
        "/api/uploads",
        files={"file": ("p.csv", _ENV_CSV, "text/csv")},
        data={"target": "production"},
        headers=headers,
    ).json()
    assert sbx["fbr_env"] == "sandbox" and sbx["invoices_submitted"] == 1
    assert prod["fbr_env"] == "production" and prod["invoices_submitted"] == 1

    # Submission History splits by ?fbr_env=
    only_sbx = client.get("/api/uploads?fbr_env=sandbox", headers=headers).json()
    only_prod = client.get("/api/uploads?fbr_env=production", headers=headers).json()
    assert [u["id"] for u in only_sbx] == [sbx["id"]]
    assert [u["id"] for u in only_prod] == [prod["id"]]

    # Invoices History splits the same way, and each invoice carries its env.
    inv_sbx = client.get("/api/invoices?fbr_env=sandbox", headers=headers).json()
    inv_prod = client.get("/api/invoices?fbr_env=production", headers=headers).json()
    assert len(inv_sbx) == 1 and inv_sbx[0]["fbr_env"] == "sandbox"
    assert len(inv_prod) == 1 and inv_prod[0]["fbr_env"] == "production"
    # A mock account simulates production too — invoice number still MOCK…
    assert inv_prod[0]["fbr_invoice_number"].startswith("MOCK")

    # bad env value → 400
    assert client.get("/api/invoices?fbr_env=bogus", headers=headers).status_code == 400


def test_production_upload_blocked_without_capability(admin_headers):
    headers, _ = _make_account(admin_headers, "nocap@example.com")  # can_submit_production defaults False
    resp = client.post(
        "/api/uploads",
        files={"file": ("p.csv", _ENV_CSV, "text/csv")},
        data={"target": "production"},
        headers=headers,
    )
    assert resp.status_code == 403


def test_promote_invoice_to_production(admin_headers):
    headers, _ = _make_account(
        admin_headers, "promote@example.com", can_submit_production=True
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("s.csv", _ENV_CSV, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    inv = client.get(
        f"/api/invoices?upload_id={up['id']}", headers=headers
    ).json()[0]
    assert inv["fbr_env"] == "sandbox" and inv["status"] == "submitted"
    sandbox_number = inv["fbr_invoice_number"]

    promoted = client.post(
        f"/api/invoices/{inv['id']}/promote", headers=headers
    )
    assert promoted.status_code == 200, promoted.text
    body = promoted.json()
    assert body["fbr_env"] == "production"
    assert body["status"] == "submitted"
    assert body["fbr_invoice_number"] != sandbox_number

    # It has moved out of sandbox history and into production history.
    assert client.get("/api/invoices?fbr_env=sandbox", headers=headers).json() == []
    prod_hist = client.get("/api/invoices?fbr_env=production", headers=headers).json()
    assert [i["id"] for i in prod_hist] == [inv["id"]]

    # Promoting again → 400 (already production).
    assert (
        client.post(f"/api/invoices/{inv['id']}/promote", headers=headers).status_code
        == 400
    )


def test_promote_whole_upload_to_production(admin_headers):
    headers, _ = _make_account(
        admin_headers, "promotebatch@example.com", can_submit_production=True
    )
    two_row = _ENV_CSV + (
        "POS-ENV-2,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Widget2,0101.2100,18%,\"Numbers, pieces, units\",3,500,"
        "Goods at standard rate (default),SN002\n"
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("batch.csv", two_row, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    assert up["fbr_env"] == "sandbox" and up["invoices_submitted"] == 2

    resp = client.post(f"/api/uploads/{up['id']}/promote", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["fbr_env"] == "production"
    assert body["invoices_submitted"] == 2 and body["invoices_failed"] == 0

    # Both invoices moved to production history; batch left the test history.
    assert client.get("/api/invoices?fbr_env=sandbox", headers=headers).json() == []
    assert len(client.get("/api/invoices?fbr_env=production", headers=headers).json()) == 2
    assert client.get("/api/uploads?fbr_env=sandbox", headers=headers).json() == []
    assert [u["id"] for u in client.get(
        "/api/uploads?fbr_env=production", headers=headers
    ).json()] == [up["id"]]

    # Re-promoting the batch → 400.
    assert (
        client.post(f"/api/uploads/{up['id']}/promote", headers=headers).status_code == 400
    )

    # A non-capable account cannot promote a batch.
    plain, _ = _make_account(admin_headers, "promotebatchno@example.com")
    up2 = client.post(
        "/api/uploads",
        files={"file": ("s.csv", _ENV_CSV, "text/csv")},
        data={"target": "sandbox"},
        headers=plain,
    ).json()
    assert (
        client.post(f"/api/uploads/{up2['id']}/promote", headers=plain).status_code == 403
    )


def test_batch_with_failed_invoices_cannot_be_submitted_to_fbr(admin_headers):
    # "Completed with errors" blocks "Submit this batch to FBR": the failed
    # invoices must be resolved or deleted first. Once the batch is clean, only
    # invoices that actually passed their test go live — never an untested draft.
    headers, _ = _make_account(
        admin_headers, "promoteblocked@example.com", can_submit_production=True
    )

    def row(pos_no, qty):
        return (
            f"{pos_no},2026-08-17,1234567,Buyer,Punjab,Lahore,Registered,Item,"
            f"0101.2100,18%,\"Numbers, pieces, units\",{qty},100,"
            "Goods at standard rate (default),SN001\n"
        )

    head = _ENV_CSV.split("\n", 1)[0] + "\n"
    up = client.post(
        "/api/uploads",
        files={"file": ("pp.csv", head + row("PP-OK", 1) + row("PP-BAD", 0), "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    assert (up["invoices_submitted"], up["invoices_failed"]) == (1, 1)
    invs = {
        i["pos_invoice_no"]: i
        for i in client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()
    }

    # Blocked, and nothing was sent live.
    blocked = client.post(f"/api/uploads/{up['id']}/promote", headers=headers)
    assert blocked.status_code == 400
    assert "1 failed invoice" in blocked.json()["detail"]
    assert "delete them" in blocked.json()["detail"]
    ok = client.get(f"/api/invoices/{invs['PP-OK']['id']}", headers=headers).json()
    assert (ok["fbr_env"], ok["status"]) == ("sandbox", "submitted")

    # Deleting the failed invoice clears the block...
    assert client.post(
        "/api/invoices/bulk-delete", json={"ids": [invs["PP-BAD"]["id"]]}, headers=headers
    ).json()["deleted"] == [invs["PP-BAD"]["id"]]
    done = client.post(f"/api/uploads/{up['id']}/promote", headers=headers)
    assert done.status_code == 200, done.text
    assert done.json()["fbr_env"] == "production"

    # ...and a stopped paced batch: only what passed goes live, the untested
    # draft stays a draft in the test environment.
    up2 = client.post(
        "/api/uploads",
        files={"file": ("pp2.csv", head + row("PP-A", 1) + row("PP-B", 1), "text/csv")},
        data={"target": "sandbox", "defer_submit": "true"},
        headers=headers,
    ).json()
    a, b = reversed(client.get(f"/api/invoices?upload_id={up2['id']}", headers=headers).json())
    assert client.post(f"/api/invoices/{a['id']}/submit", headers=headers).json()["status"] == "submitted"
    r = client.post(f"/api/uploads/{up2['id']}/promote", headers=headers)
    assert r.status_code == 200, r.text
    after = {i["id"]: i for i in client.get(f"/api/invoices?upload_id={up2['id']}", headers=headers).json()}
    assert (after[a["id"]]["fbr_env"], after[a["id"]]["status"]) == ("production", "submitted")
    assert (after[b["id"]]["fbr_env"], after[b["id"]]["status"]) == ("sandbox", "draft")
    assert r.json()["fbr_env"] == "sandbox"  # an untested invoice remains


def test_promote_reports_transient_failures_and_is_retried_via_submit(admin_headers, monkeypatch):
    # What the paced batch modal relies on: a promote that hits a busy FBR
    # comes back flagged transient (the invoice is now failed/production), and
    # the modal's automatic retry goes through /submit, which resubmits to the
    # invoice's own (production) env.
    from app.fbr import client as fbr_client

    headers, _ = _make_account(
        admin_headers, "promotetransient@example.com", can_submit_production=True
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("pt.csv", _ENV_CSV, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    inv_id = client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()[0]["id"]

    real_post = fbr_client.post_invoice

    def busy(payload, fbr_settings):
        raise fbr_client.FBRError("FBR returned HTTP 429", transient=True, retry_after=2.0)

    monkeypatch.setattr(fbr_client, "post_invoice", busy)
    r = client.post(f"/api/invoices/{inv_id}/promote", headers=headers).json()
    assert (r["status"], r["fbr_env"]) == ("failed", "production")
    assert r["transient"] is True and r["retry_after"] == 2.0
    # It is no longer a passed test invoice, and promote refuses it now.
    assert client.get(
        f"/api/invoices?upload_id={up['id']}&status=submitted&fbr_env=test", headers=headers
    ).json() == []
    assert client.post(f"/api/invoices/{inv_id}/promote", headers=headers).status_code == 400

    monkeypatch.setattr(fbr_client, "post_invoice", real_post)
    r = client.post(f"/api/invoices/{inv_id}/submit", headers=headers).json()
    assert (r["status"], r["fbr_env"], r["transient"]) == ("submitted", "production", False)
    batch = client.get(f"/api/uploads/{up['id']}", headers=headers).json()
    assert (batch["fbr_env"], batch["status"]) == ("production", "completed")


def test_promoting_invoices_individually_flips_the_parent_batch(admin_headers):
    # Reported bug: promoting every invoice in a batch one by one left its
    # Submission History row stuck on "Test" — only the batch-level promote
    # flipped the upload. Now the upload rolls up from its invoices.
    headers, _ = _make_account(
        admin_headers, "promoteindiv@example.com", can_submit_production=True
    )
    two_row = _ENV_CSV + (
        "POS-ENV-2,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Widget2,0101.2100,18%,\"Numbers, pieces, units\",3,500,"
        "Goods at standard rate (default),SN002\n"
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("batch.csv", two_row, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    assert up["fbr_env"] == "sandbox"
    inv_ids = [
        i["id"]
        for i in client.get(
            f"/api/invoices?upload_id={up['id']}", headers=headers
        ).json()
    ]
    assert len(inv_ids) == 2

    def batch_env():
        rows = client.get("/api/uploads?fbr_env=all", headers=headers).json()
        return next(u for u in rows if u["id"] == up["id"])["fbr_env"]

    # First of two promoted — a test invoice remains, batch stays "Test".
    assert (
        client.post(
            f"/api/invoices/{inv_ids[0]}/promote", headers=headers
        ).status_code
        == 200
    )
    assert batch_env() == "sandbox"

    # Second (last) promoted — nothing test left, batch flips to Live.
    assert (
        client.post(
            f"/api/invoices/{inv_ids[1]}/promote", headers=headers
        ).status_code
        == 200
    )
    assert batch_env() == "production"
    assert client.get("/api/uploads?fbr_env=sandbox", headers=headers).json() == []

    # The now fully-live batch refuses a batch promote.
    assert (
        client.post(
            f"/api/uploads/{up['id']}/promote", headers=headers
        ).status_code
        == 400
    )


def test_promote_guards(admin_headers):
    # No capability → 403.
    plain, _ = _make_account(admin_headers, "promoteno@example.com")
    up = client.post(
        "/api/uploads",
        files={"file": ("s.csv", _ENV_CSV, "text/csv")},
        data={"target": "sandbox"},
        headers=plain,
    ).json()
    inv_id = client.get(
        f"/api/invoices?upload_id={up['id']}", headers=plain
    ).json()[0]["id"]
    assert client.post(f"/api/invoices/{inv_id}/promote", headers=plain).status_code == 403

    # Capable, but the invoice never submitted cleanly → 400.
    cap, _ = _make_account(
        admin_headers, "promotebad@example.com", can_submit_production=True
    )
    bad_csv = _ENV_CSV.replace(
        "\"Numbers, pieces, units\",1,1000", "\"Numbers, pieces, units\",0,1000"
    )  # quantity 0 trips the mock validator
    up2 = client.post(
        "/api/uploads",
        files={"file": ("bad.csv", bad_csv, "text/csv")},
        data={"target": "sandbox"},
        headers=cap,
    ).json()
    bad_inv = client.get(
        f"/api/invoices?upload_id={up2['id']}", headers=cap
    ).json()[0]
    assert bad_inv["status"] == "failed"
    assert (
        client.post(f"/api/invoices/{bad_inv['id']}/promote", headers=cap).status_code
        == 400
    )


def test_stats_split_by_test_vs_live(admin_headers):
    headers, _ = _make_account(
        admin_headers, "envstats@example.com", can_submit_production=True
    )
    # 1 test batch (2 invoices), 1 live batch (1 invoice).
    two = _ENV_CSV + (
        "POS-ENV-2,2026-08-17,,W,Sindh,Karachi,Unregistered,Y,0101.2100,18%,"
        "\"Numbers, pieces, units\",1,500,Goods at standard rate (default),SN002\n"
    )
    client.post(
        "/api/uploads",
        files={"file": ("t.csv", two, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    )
    client.post(
        "/api/uploads",
        files={"file": ("l.csv", _ENV_CSV, "text/csv")},
        data={"target": "production"},
        headers=headers,
    )

    all_s = client.get("/api/stats", headers=headers).json()
    test_s = client.get("/api/stats?fbr_env=test", headers=headers).json()
    live_s = client.get("/api/stats?fbr_env=live", headers=headers).json()

    assert all_s["total_invoices"] == 3 and all_s["total_uploads"] == 2
    assert test_s["total_invoices"] == 2 and test_s["total_uploads"] == 1
    assert live_s["total_invoices"] == 1 and live_s["total_uploads"] == 1
    assert test_s["submitted_invoices"] + live_s["submitted_invoices"] == all_s["submitted_invoices"]
    # "sandbox" is an alias for test (covers mock too).
    assert client.get("/api/stats?fbr_env=sandbox", headers=headers).json()["total_invoices"] == 2
    assert client.get("/api/stats?fbr_env=bogus", headers=headers).status_code == 400


def test_user_isolation(admin_headers):
    resp = client.post(
        "/api/admin/users",
        json={"email": "other@example.com", "full_name": "Other"},
        headers=admin_headers,
    )
    _stash["other_temp_password"] = resp.json()["temp_password"]
    other = _login("other@example.com", _stash["other_temp_password"])
    assert client.get("/api/invoices", headers=other).json() == []


def test_deactivate_blocks_login(admin_headers):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    other = next(u for u in users if u["email"] == "other@example.com")
    resp = client.patch(
        f"/api/admin/users/{other['id']}",
        json={"is_active": False},
        headers=admin_headers,
    )
    assert resp.status_code == 200
    resp = client.post(
        "/api/auth/login",
        json={"email": "other@example.com", "password": _stash["other_temp_password"]},
    )
    assert resp.status_code == 403


def test_soft_delete_user(admin_headers):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    other = next(u for u in users if u["email"] == "other@example.com")
    assert client.delete(
        f"/api/admin/users/{other['id']}", headers=admin_headers
    ).json() == {"ok": True}
    users = client.get("/api/admin/users", headers=admin_headers).json()
    assert all(u["email"] != "other@example.com" for u in users)


def test_recreate_soft_deleted_email_restores_account(admin_headers):
    # The email of a soft-deleted user must be reusable: creating it again
    # restores the account (same row — users.email is UNIQUE in the DB).
    resp = client.post(
        "/api/admin/users",
        json={"email": "other@example.com", "full_name": "Other Restored"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["is_active"] is True
    assert _login("other@example.com", resp.json()["temp_password"])


def test_third_schedule_csv_upload_prices_and_taxes_off_fixed_value(user_headers):
    # SN008's official sample: fixedNotifiedValueOrRetailPrice=1000, rate=18%.
    # Placed at the end of the file — it adds an extra invoice for the shop
    # user, which would throw off earlier tests' exact invoice-count asserts.
    csv_text = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id,fixed_notified_value\n"
        "POS-3SCH,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Test 3rd Schedule Item,0101.2100,18%,\"Numbers, pieces, units\",1,0,"
        "3rd Schedule Goods,SN008,1000\n"
    )
    resp = client.post(
        "/api/uploads",
        files={"file": ("sn008.csv", csv_text, "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["invoices_submitted"] == 1

    invoices = client.get(
        "/api/invoices?upload_id=" + str(resp.json()["id"]), headers=user_headers
    ).json()
    detail = client.get(f"/api/invoices/{invoices[0]['id']}", headers=user_headers).json()
    item = detail["payload"]["items"][0]
    # FBR's live sandbox rejects a literal 0 here as "invalid" (error 0300)
    # even though it's what PRAL's own spec sample sends — a negligible
    # non-zero placeholder works around that validator quirk.
    assert item["valueSalesExcludingST"] == 0.01
    assert item["fixedNotifiedValueOrRetailPrice"] == 1000
    # Tax must still be computed off the fixed value (1000 × 18% = 180), not
    # the placeholder sale value.
    assert item["salesTaxApplicable"] == 180

    # Our own item serialization (not the FBR payload) also exposes
    # fixed_notified_value, so the receipt can display the real pricing
    # basis instead of the 0.01 placeholder in value_excl_st.
    own_item = detail["items"][0]
    assert own_item["value_excl_st"] == 0.01
    assert own_item["fixed_notified_value"] == 1000


def test_third_schedule_fixed_value_scales_with_quantity(user_headers):
    # fixed_notified_value is entered as a per-unit MRP (what's printed on
    # the package) — selling 4 units must tax 4x the MRP, not 1x. Caught via
    # a real distributor invoice where our receipt showed the same total for
    # a qty-1 and a qty-4 line because quantity was silently dropped from
    # the 3rd Schedule tax basis.
    csv_text = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id,fixed_notified_value\n"
        "POS-3SCH-QTY,2026-08-25,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Test 3rd Schedule Item,0101.2100,18%,\"Numbers, pieces, units\",4,0,"
        "3rd Schedule Goods,SN008,271.19\n"
    )
    resp = client.post(
        "/api/uploads",
        files={"file": ("sn008-qty.csv", csv_text, "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text

    invoices = client.get(
        "/api/invoices?upload_id=" + str(resp.json()["id"]), headers=user_headers
    ).json()
    detail = client.get(f"/api/invoices/{invoices[0]['id']}", headers=user_headers).json()
    item = detail["payload"]["items"][0]
    assert item["fixedNotifiedValueOrRetailPrice"] == 1084.76
    assert item["salesTaxApplicable"] == 195.26


def test_reduced_rate_goods_send_empty_extra_tax_and_tax_off_sale_value(user_headers):
    # "Goods at Reduced Rate" (SN028) has two FBR quirks confirmed live
    # against the real sandbox:
    #  1. extraTax: 0 is rejected as "extra tax provided" (error 0091,
    #     2026-08-17) — must send "" instead, unlike other sale types.
    #  2. Unlike "3rd Schedule Goods" (SN008/SN027), it is NOT taxed off
    #     fixedNotifiedValueOrRetailPrice — FBR rejects salesTaxApplicable
    #     computed that way (2026-08-18: "Provided sales tax amount does
    #     not match the calculated sales tax amount... the provided Sale
    #     Value is used to calculate the Sales Tax"). Tax must be computed
    #     off valueSalesExcludingST instead, matching PRAL's own SN028
    #     sample (salesTaxApplicable: 0, matching valueSalesExcludingST: 0,
    #     even though fixedNotifiedValueOrRetailPrice there is 100).
    csv_text = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id,fixed_notified_value,"
        "sro_schedule_no,sro_item_serial_no\n"
        "POS-REDUCED,2026-08-17,1234567,Test Buyer,Sindh,Karachi,Registered,"
        "Reduced Rate Item,0101.2100,1%,\"Numbers, pieces, units\",1,0,"
        "Goods at Reduced Rate,SN028,100,EIGHTH SCHEDULE Table 1,70\n"
    )
    resp = client.post(
        "/api/uploads",
        files={"file": ("sn028.csv", csv_text, "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["invoices_submitted"] == 1

    invoices = client.get(
        "/api/invoices?upload_id=" + str(resp.json()["id"]), headers=user_headers
    ).json()
    detail = client.get(f"/api/invoices/{invoices[0]['id']}", headers=user_headers).json()
    item = detail["payload"]["items"][0]
    assert item["extraTax"] == ""
    # value_excl (0.01 placeholder, since unit_price=0) must be the tax
    # basis, NOT fixedNotifiedValueOrRetailPrice (100) — 0.01 * 1% rounds
    # to 0.0, matching PRAL's own SN028 sample's salesTaxApplicable of 0.
    assert item["valueSalesExcludingST"] == 0.01
    assert item["fixedNotifiedValueOrRetailPrice"] == 100.0
    assert item["salesTaxApplicable"] == 0.0

    # A standard-rate item (unaffected sale type) must still send numeric 0,
    # matching what's already confirmed working against the live sandbox.
    standard_csv = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
        "POS-STD,2026-08-17,1234567,Test Buyer,Sindh,Karachi,Registered,"
        "Standard Item,0101.2100,18%,\"Numbers, pieces, units\",1,100,"
        "Goods at standard rate (default),SN001\n"
    )
    resp2 = client.post(
        "/api/uploads",
        files={"file": ("sn001.csv", standard_csv, "text/csv")},
        headers=user_headers,
    )
    invoices2 = client.get(
        "/api/invoices?upload_id=" + str(resp2.json()["id"]), headers=user_headers
    ).json()
    detail2 = client.get(f"/api/invoices/{invoices2[0]['id']}", headers=user_headers).json()
    assert detail2["payload"]["items"][0]["extraTax"] == 0.0


def test_optional_amount_columns_pass_through_to_fbr_payload(user_headers):
    # A provider whose POS already carries a discount / withheld tax / FED
    # etc. can now send those columns and have them reach FBR unchanged,
    # instead of being silently dropped. invoice_ref_no and an explicit
    # sales_tax / total_values override travel through the same way.
    csv_text = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id,invoice_ref_no,"
        "sales_tax,sales_tax_withheld_at_source,extra_tax,further_tax,"
        "fed_payable,discount,total_values\n"
        "POS-CHG,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Discounted Item,0101.2100,18%,\"Numbers, pieces, units\",1,1000,"
        "Goods at standard rate (default),SN002,SI-ORIG-9,180,25,5,40,10,150,1055\n"
    )
    resp = client.post(
        "/api/uploads",
        files={"file": ("charges.csv", csv_text, "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["invoices_submitted"] == 1

    invoices = client.get(
        "/api/invoices?upload_id=" + str(resp.json()["id"]), headers=user_headers
    ).json()
    # The list view rolls the line's discount up onto the invoice too.
    assert invoices[0]["total_discount"] == 150
    detail = client.get(f"/api/invoices/{invoices[0]['id']}", headers=user_headers).json()
    payload = detail["payload"]
    assert payload["invoiceRefNo"] == "SI-ORIG-9"
    item = payload["items"][0]
    assert item["salesTaxApplicable"] == 180
    assert item["salesTaxWithheldAtSource"] == 25
    assert item["extraTax"] == 5
    assert item["furtherTax"] == 40
    assert item["fedPayable"] == 10
    assert item["discount"] == 150
    # Explicit total_values wins over the derived line total.
    assert item["totalValues"] == 1055

    # An old-style file with none of these columns still works, and the
    # amounts default to 0 / the derived total.
    plain = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
        "POS-PLAIN,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Plain Item,0101.2100,18%,\"Numbers, pieces, units\",1,1000,"
        "Goods at standard rate (default),SN002\n"
    )
    resp2 = client.post(
        "/api/uploads",
        files={"file": ("plain.csv", plain, "text/csv")},
        headers=user_headers,
    )
    inv2 = client.get(
        "/api/invoices?upload_id=" + str(resp2.json()["id"]), headers=user_headers
    ).json()
    d2 = client.get(f"/api/invoices/{inv2[0]['id']}", headers=user_headers).json()
    it2 = d2["payload"]["items"][0]
    assert it2["discount"] == 0
    assert it2["furtherTax"] == 0
    assert it2["totalValues"] == 1180  # 1000 + 180 sales tax, nothing else


def test_csv_template_carries_optional_amount_columns(user_headers):
    resp = client.get("/api/uploads/template", headers=user_headers)
    assert resp.status_code == 200
    header = resp.text.splitlines()[0].split(",")
    for col in (
        "invoice_ref_no",
        "sales_tax",
        "sales_tax_withheld_at_source",
        "extra_tax",
        "further_tax",
        "fed_payable",
        "discount",
        "total_values",
        "advance_tax",
    ):
        assert col in header


def test_advance_tax_from_csv_is_summed_and_locked(user_headers):
    # advance_tax rows sharing a pos_invoice_no add up onto the invoice; it's
    # a receipt figure (not an item field, so not in the payload), and an
    # upload invoice is "set" so the receipt back-fill is not offered.
    csv_text = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id,advance_tax\n"
        "POS-AIT,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Item A,0101.2100,18%,\"Numbers, pieces, units\",1,1000,"
        "Goods at standard rate (default),SN002,6.25\n"
        "POS-AIT,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "Item B,0101.2100,18%,\"Numbers, pieces, units\",1,500,"
        "Goods at standard rate (default),SN002,3.75\n"
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("ait.csv", csv_text, "text/csv")},
        headers=user_headers,
    ).json()
    inv = client.get(
        f"/api/invoices?upload_id={up['id']}", headers=user_headers
    ).json()[0]
    detail = client.get(f"/api/invoices/{inv['id']}", headers=user_headers).json()
    assert detail["advance_tax"] == 10.0          # 6.25 + 3.75
    assert detail["advance_tax_set"] is True
    assert "advanceTax" not in detail["payload"]
    assert "advance_tax" not in str(detail["payload"]).lower()

    # Already set -> the one-time back-fill is refused.
    resp = client.patch(
        f"/api/invoices/{inv['id']}/advance-tax",
        json={"advance_tax": 99},
        headers=user_headers,
    )
    assert resp.status_code == 400


def test_advance_tax_backfill_sets_once(user_headers):
    from app.database import SessionLocal
    from app.models import Invoice

    up = client.post(
        "/api/uploads",
        files={"file": ("bf.csv", CSV_OK, "text/csv")},
        headers=user_headers,
    ).json()
    inv_id = client.get(
        f"/api/invoices?upload_id={up['id']}", headers=user_headers
    ).json()[0]["id"]

    # Simulate an older, pre-feature invoice.
    with SessionLocal() as db:
        db.get(Invoice, inv_id).advance_tax_set = False
        db.commit()

    d0 = client.get(f"/api/invoices/{inv_id}", headers=user_headers).json()
    assert d0["advance_tax"] == 0.0 and d0["advance_tax_set"] is False

    assert (
        client.patch(
            f"/api/invoices/{inv_id}/advance-tax",
            json={"advance_tax": -1},
            headers=user_headers,
        ).status_code
        == 400
    )

    ok = client.patch(
        f"/api/invoices/{inv_id}/advance-tax",
        json={"advance_tax": 123.456},
        headers=user_headers,
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["advance_tax"] == 123.46 and ok.json()["advance_tax_set"] is True

    # Locked now.
    assert (
        client.patch(
            f"/api/invoices/{inv_id}/advance-tax",
            json={"advance_tax": 0},
            headers=user_headers,
        ).status_code
        == 400
    )


def test_compute_sales_tax_handles_percent_and_fixed_per_unit_rates():
    from app.services.invoice_service import compute_sales_tax

    # Plain percentage (unchanged behaviour).
    assert compute_sales_tax(1000, "18%") == 180.0
    assert compute_sales_tax(100, "1.43%") == 1.43
    assert compute_sales_tax(1000, "0%") == 0.0
    assert compute_sales_tax(1000, "Exempt") == 0.0
    # Fixed rupees per unit x quantity — PRAL SN021 ("Rs.3", qty 12 -> 36)
    # and SN023 ("Rs.200", qty 123 -> 24600).
    assert compute_sales_tax(123, "Rs.3", 12) == 36.0
    assert compute_sales_tax(234, "Rs.200", 123) == 24600.0
    # Percentage + per-unit together — PRAL SN022 ("18% along with rupees
    # 60 per kilogram", value 100, qty 1 -> 18 + 60 = 78).
    assert compute_sales_tax(100, "18% along with rupees 60 per kilogram", 1) == 78.0
    # Exact half-cent boundary (584.75 * 18% == 105.255): plain float
    # round() computes this as 105.25 (binary floating-point error) and
    # FBR's own validator rejected it expecting 105.26 (error 0102,
    # confirmed live 2026-09-08) — must round half-up, not float-round.
    assert compute_sales_tax(584.75, "18%") == 105.26


def test_round_money_handles_half_cent_boundary():
    from app.services.invoice_service import round_money

    assert round_money(624.732906 * 0.936) == 584.75
    assert round_money(584.75 * 0.18) == 105.26
    # A case plain float round() gets right too, as a sanity check the
    # helper isn't over-correcting.
    assert round_money(101.69) == 101.69


def test_csv_upload_with_fixed_per_unit_rate(user_headers):
    # SN023-style: rate is a flat "Rs.200" per unit, so tax must be
    # 200 x quantity, not 0 (which is what a "%"-only parser produced).
    csv_text = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
        "POS-CNG,2026-08-17,,Walk-in Customer,Sindh,Karachi,Unregistered,"
        "CNG,0101.2100,Rs.200,\"Numbers, pieces, units\",123,234,CNG Sales,SN023\n"
    )
    resp = client.post(
        "/api/uploads",
        files={"file": ("sn023.csv", csv_text, "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    invoices = client.get(
        "/api/invoices?upload_id=" + str(resp.json()["id"]), headers=user_headers
    ).json()
    detail = client.get(f"/api/invoices/{invoices[0]['id']}", headers=user_headers).json()
    assert detail["payload"]["items"][0]["salesTaxApplicable"] == 24600.0


def test_admin_views_user_uploads_and_invoices(admin_headers, user_headers):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    shop = next(u for u in users if u["email"] == "shop@example.com")

    own_uploads = client.get("/api/uploads", headers=user_headers).json()
    admin_view_uploads = client.get(
        f"/api/admin/users/{shop['id']}/uploads", headers=admin_headers
    ).json()
    assert admin_view_uploads == own_uploads
    assert len(admin_view_uploads) > 0

    own_invoices = client.get("/api/invoices", headers=user_headers).json()
    admin_view_invoices = client.get(
        f"/api/admin/users/{shop['id']}/invoices", headers=admin_headers
    ).json()
    assert admin_view_invoices == own_invoices
    assert len(admin_view_invoices) > 0

    inv_id = own_invoices[0]["id"]
    own_detail = client.get(f"/api/invoices/{inv_id}", headers=user_headers).json()
    admin_detail = client.get(
        f"/api/admin/users/{shop['id']}/invoices/{inv_id}", headers=admin_headers
    ).json()
    assert admin_detail == own_detail

    # upload_id filter behaves the same as the user's own endpoint.
    upload_id = own_uploads[0]["id"]
    filtered_own = client.get(
        f"/api/invoices?upload_id={upload_id}", headers=user_headers
    ).json()
    filtered_admin = client.get(
        f"/api/admin/users/{shop['id']}/invoices?upload_id={upload_id}",
        headers=admin_headers,
    ).json()
    assert filtered_admin == filtered_own


def test_admin_views_reject_nonexistent_user(admin_headers):
    assert client.get("/api/admin/users/999999/uploads", headers=admin_headers).status_code == 404
    assert client.get("/api/admin/users/999999/invoices", headers=admin_headers).status_code == 404
    assert client.get("/api/admin/users/999999/invoices/1", headers=admin_headers).status_code == 404


def test_admin_invoice_detail_checks_ownership(admin_headers, user_headers):
    # An invoice ID that belongs to a different user must 404 under the
    # wrong user_id in the path — not just "any invoice by ID".
    users = client.get("/api/admin/users", headers=admin_headers).json()
    admin_self = next(u for u in users if u["email"] == "admin@example.com")
    invoices = client.get("/api/invoices", headers=user_headers).json()
    resp = client.get(
        f"/api/admin/users/{admin_self['id']}/invoices/{invoices[0]['id']}",
        headers=admin_headers,
    )
    assert resp.status_code == 404


def test_non_admin_cannot_view_admin_user_views(user_headers):
    assert client.get("/api/admin/users/1/uploads", headers=user_headers).status_code == 403
    assert client.get("/api/admin/users/1/invoices", headers=user_headers).status_code == 403


def test_admin_stats_extended_fields(admin_headers):
    stats = client.get("/api/admin/stats", headers=admin_headers).json()
    assert stats["total_admins"] >= 1
    assert stats["total_regular_users"] >= 1
    assert stats["total_admins"] + stats["total_regular_users"] == stats["total_users"]
    assert "draft_invoices" in stats
    assert len(stats["invoices_by_day"]) == 14
    for bucket in stats["invoices_by_day"]:
        assert set(bucket) == {"date", "total", "submitted", "failed"}
    # Invoices created earlier in this test run must show up in today's bucket.
    assert stats["invoices_by_day"][-1]["total"] >= 1


def test_create_admin_via_admin_users_endpoint(admin_headers):
    resp = client.post(
        "/api/admin/users",
        json={"email": "second-admin@example.com", "full_name": "Second Admin", "role": "admin"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["role"] == "admin"
    users = client.get("/api/admin/users", headers=admin_headers).json()
    created = next(u for u in users if u["email"] == "second-admin@example.com")
    assert created["role"] == "admin"


def test_create_user_gets_auto_generated_6_digit_temp_password(admin_headers):
    resp = client.post(
        "/api/admin/users",
        json={"email": "autogen@example.com", "full_name": "Auto Gen"},
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    temp_password = resp.json()["temp_password"]
    assert len(temp_password) == 6
    assert temp_password.isalnum() and temp_password == temp_password.upper()
    # It's a real, working credential for the one first login.
    login = client.post(
        "/api/auth/login", json={"email": "autogen@example.com", "password": temp_password}
    )
    assert login.status_code == 200
    assert login.json()["must_change_password"] is True

    # A client-supplied password is ignored — the server always generates
    # its own, so there's no way to end up with a weak/guessable temp code.
    resp2 = client.post(
        "/api/admin/users",
        json={
            "email": "autogen2@example.com",
            "full_name": "Auto Gen 2",
            "password": "ignored-if-sent",
        },
        headers=admin_headers,
    )
    assert resp2.status_code == 201, resp2.text
    temp2 = resp2.json()["temp_password"]
    assert temp2 != "ignored-if-sent"
    assert len(temp2) == 6 and temp2.isalnum() and temp2 == temp2.upper()


def test_users_list_role_filter(admin_headers):
    resp = client.get("/api/admin/users?role=admin", headers=admin_headers)
    assert resp.status_code == 200
    assert all(u["role"] == "admin" for u in resp.json())
    assert len(resp.json()) >= 1

    resp = client.get("/api/admin/users?role=user", headers=admin_headers)
    assert all(u["role"] == "user" for u in resp.json())

    assert client.get("/api/admin/users?role=bogus", headers=admin_headers).status_code == 400


def test_users_list_search_filter(admin_headers):
    resp = client.get("/api/admin/users?q=shop@example.com", headers=admin_headers)
    emails = [u["email"] for u in resp.json()]
    assert emails == ["shop@example.com"]

    resp = client.get("/api/admin/users?q=Shop Owner", headers=admin_headers)
    assert "shop@example.com" in [u["email"] for u in resp.json()]

    resp = client.get("/api/admin/users?q=no-such-person-xyz", headers=admin_headers)
    assert resp.json() == []


def test_users_list_active_filter(admin_headers):
    resp = client.get("/api/admin/users?is_active=true", headers=admin_headers)
    assert all(u["is_active"] for u in resp.json())
    resp = client.get("/api/admin/users?is_active=false", headers=admin_headers)
    assert all(not u["is_active"] for u in resp.json())


def test_users_list_pagination(admin_headers):
    full = client.get("/api/admin/users", headers=admin_headers)
    total = int(full.headers["x-total-count"])
    all_users = full.json()
    assert total == len(all_users)
    assert total >= 3  # admin + shop owner + second-admin created above

    resp = client.get("/api/admin/users?page=1&page_size=2", headers=admin_headers)
    assert int(resp.headers["x-total-count"]) == total
    page1 = resp.json()
    assert len(page1) == 2
    assert page1 == all_users[0:2]  # same default order (created_at desc)

    resp2 = client.get("/api/admin/users?page=2&page_size=2", headers=admin_headers)
    page2 = resp2.json()
    assert page2 == all_users[2:4]
    # No overlap between pages.
    assert {u["id"] for u in page1}.isdisjoint({u["id"] for u in page2})

    assert client.get("/api/admin/users?page=0", headers=admin_headers).status_code == 400
    assert client.get("/api/admin/users?page_size=0", headers=admin_headers).status_code == 400
    assert client.get("/api/admin/users?page_size=1001", headers=admin_headers).status_code == 400


def test_uploads_list_pagination_and_filters(admin_headers, user_headers):
    full = client.get("/api/uploads", headers=user_headers)
    total = int(full.headers["x-total-count"])
    all_uploads = full.json()
    assert total == len(all_uploads)
    assert total >= 4

    resp = client.get("/api/uploads?page=1&page_size=2", headers=user_headers)
    assert int(resp.headers["x-total-count"]) == total
    page1 = resp.json()
    assert len(page1) == 2
    assert page1 == all_uploads[0:2]  # same default order (id desc)

    resp2 = client.get("/api/uploads?page=2&page_size=2", headers=user_headers)
    assert resp2.json() == all_uploads[2:4]

    # Create our own guaranteed-failed upload rather than depending on one
    # an earlier test happened to leave behind.
    client.post(
        "/api/uploads",
        files={"file": ("malformed.csv", "foo,bar\n1,2\n", "text/csv")},
        headers=user_headers,
    )

    failed = client.get("/api/uploads?status=failed", headers=user_headers).json()
    assert len(failed) >= 1
    assert all(u["status"] == "failed" for u in failed)
    assert any(u["filename"] == "malformed.csv" for u in failed)

    named = client.get("/api/uploads?q=malformed.csv", headers=user_headers).json()
    assert len(named) == 1

    assert client.get("/api/uploads?status=bogus", headers=user_headers).status_code == 400
    assert client.get("/api/uploads?page_size=0", headers=user_headers).status_code == 400

    # The admin read-only mirror returns byte-identical data, same filters.
    users = client.get("/api/admin/users", headers=admin_headers).json()
    shop = next(u for u in users if u["email"] == "shop@example.com")
    admin_full = client.get(f"/api/admin/users/{shop['id']}/uploads", headers=admin_headers)
    assert int(admin_full.headers["x-total-count"]) == total + 1
    admin_failed = client.get(
        f"/api/admin/users/{shop['id']}/uploads?status=failed", headers=admin_headers
    ).json()
    assert admin_failed == failed


def test_invoices_list_pagination_and_filters(admin_headers, user_headers):
    full = client.get("/api/invoices", headers=user_headers)
    total = int(full.headers["x-total-count"])
    all_invoices = full.json()
    assert total == len(all_invoices)
    assert total >= 5

    resp = client.get("/api/invoices?page=2&page_size=3", headers=user_headers)
    assert int(resp.headers["x-total-count"]) == total
    assert resp.json() == all_invoices[3:6]

    # Manufacture a failed invoice (quantity 0 trips the mock validator) so
    # the status filter has something real to find.
    bad_csv = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
        "POS-BADQTY,2026-08-17,1234567,Test Buyer,Sindh,Karachi,Registered,"
        "Zero Qty Item,0101.2100,18%,\"Numbers, pieces, units\",0,100,"
        "Goods at standard rate (default),SN001\n"
    )
    upload_resp = client.post(
        "/api/uploads",
        files={"file": ("badqty.csv", bad_csv, "text/csv")},
        headers=user_headers,
    )
    assert upload_resp.json()["invoices_failed"] == 1

    failed = client.get("/api/invoices?status=failed", headers=user_headers).json()
    assert len(failed) == 1
    assert failed[0]["pos_invoice_no"] == "POS-BADQTY"

    by_buyer = client.get("/api/invoices?q=ABC Traders", headers=user_headers).json()
    assert len(by_buyer) >= 1
    assert all(i["buyer_name"] == "ABC Traders" for i in by_buyer)

    by_pos_no = client.get("/api/invoices?q=POS-BADQTY", headers=user_headers).json()
    assert len(by_pos_no) == 1

    assert client.get("/api/invoices?status=bogus", headers=user_headers).status_code == 400

    # Admin mirror matches exactly, including the status filter.
    users = client.get("/api/admin/users", headers=admin_headers).json()
    shop = next(u for u in users if u["email"] == "shop@example.com")
    admin_failed = client.get(
        f"/api/admin/users/{shop['id']}/invoices?status=failed", headers=admin_headers
    ).json()
    assert admin_failed == failed


def test_my_stats_scoped_to_current_user(admin_headers, user_headers):
    own_uploads = client.get("/api/uploads", headers=user_headers)
    own_uploads_total = int(own_uploads.headers["x-total-count"])
    own_invoices = client.get("/api/invoices", headers=user_headers)
    own_invoices_total = int(own_invoices.headers["x-total-count"])
    submitted = [i for i in own_invoices.json() if i["status"] == "submitted"]
    failed = [i for i in own_invoices.json() if i["status"] == "failed"]

    stats = client.get("/api/stats", headers=user_headers).json()
    assert stats["total_uploads"] == own_uploads_total
    assert stats["total_invoices"] == own_invoices_total
    assert stats["submitted_invoices"] == len(submitted)
    assert stats["failed_invoices"] == len(failed)
    assert stats["total_sales_value"] == round(sum(i["grand_total"] for i in submitted), 2)
    assert stats["total_tax_collected"] == round(sum(i["total_tax"] for i in submitted), 2)
    assert len(stats["invoices_by_day"]) == 14
    for bucket in stats["invoices_by_day"]:
        assert set(bucket) == {"date", "total", "submitted", "failed"}
    assert stats["invoices_by_day"][-1]["total"] >= 1

    # A second, brand-new user with zero activity sees all zeros — not the
    # first user's data.
    resp = client.post(
        "/api/admin/users",
        json={"email": "quiet@example.com", "full_name": "Quiet One"},
        headers=admin_headers,
    )
    login = client.post(
        "/api/auth/login",
        json={"email": "quiet@example.com", "password": resp.json()["temp_password"]},
    )
    quiet_headers = {"Authorization": f"Bearer {login.json()['token']}"}
    quiet_resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "Str0ng!Passw0rd99", "confirm_password": "Str0ng!Passw0rd99"},
        headers=quiet_headers,
    )
    assert quiet_resp.status_code == 200
    quiet_headers = {
        "Authorization": "Bearer "
        + client.post(
            "/api/auth/login",
            json={"email": "quiet@example.com", "password": "Str0ng!Passw0rd99"},
        ).json()["token"]
    }
    quiet_stats = client.get("/api/stats", headers=quiet_headers).json()
    assert quiet_stats["total_uploads"] == 0
    assert quiet_stats["total_invoices"] == 0
    assert quiet_stats["submitted_invoices"] == 0
    assert quiet_stats["total_sales_value"] == 0
    assert all(b["total"] == 0 for b in quiet_stats["invoices_by_day"])

    assert client.get("/api/stats").status_code == 401


def _one_invoice(headers, csv_text, target):
    up = client.post(
        "/api/uploads",
        files={"file": (f"{target}.csv", csv_text, "text/csv")},
        data={"target": target},
        headers=headers,
    ).json()
    return client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()[0]


def test_mark_paid_feature_is_removed(admin_headers):
    headers, _ = _make_account(
        admin_headers, "paidgone@example.com", can_submit_production=True
    )
    live = _one_invoice(headers, _ENV_CSV, "production")
    assert live["status"] == "submitted"
    # No paid fields on invoices, no endpoint, no "Paid tax" figure.
    assert "is_paid" not in live and "paid_at" not in live
    detail = client.get(f"/api/invoices/{live['id']}", headers=headers).json()
    assert "is_paid" not in detail
    r = client.patch(f"/api/invoices/{live['id']}/paid", json={"is_paid": True}, headers=headers)
    assert r.status_code in (404, 405)
    assert "paid_tax" not in client.get("/api/stats", headers=headers).json()
    assert "paid_tax" not in client.get("/api/admin/stats", headers=admin_headers).json()


def test_user_can_delete_test_invoice_only(admin_headers):
    headers, _ = _make_account(
        admin_headers, "invdel@example.com", can_submit_production=True
    )

    # A test (sandbox) invoice — the user can remove it from their history.
    test_inv = _one_invoice(headers, _ENV_CSV, "sandbox")
    assert test_inv["fbr_env"] == "sandbox"
    assert client.delete(
        f"/api/invoices/{test_inv['id']}", headers=headers
    ).json() == {"ok": True}
    remaining = client.get("/api/invoices", headers=headers).json()
    assert all(i["id"] != test_inv["id"] for i in remaining)
    # Gone from the user's view, and gone for the admin too.
    assert client.get(f"/api/invoices/{test_inv['id']}", headers=headers).status_code == 404

    # A live (production) invoice is a real record — 403, still there.
    live = _one_invoice(headers, _ENV_CSV, "production")
    assert live["fbr_env"] == "production"
    assert (
        client.delete(f"/api/invoices/{live['id']}", headers=headers).status_code == 403
    )
    still = client.get("/api/invoices?fbr_env=production", headers=headers).json()
    assert any(i["id"] == live["id"] for i in still)

    # Another user can't touch it.
    other, _ = _make_account(admin_headers, "invdel-other@example.com")
    assert (
        client.delete(f"/api/invoices/{live['id']}", headers=other).status_code == 404
    )


def test_bulk_delete_test_invoices(admin_headers):
    headers, _ = _make_account(
        admin_headers, "bulkdel@example.com", can_submit_production=True
    )
    other, _ = _make_account(admin_headers, "bulkdel-other@example.com")

    # A test batch: 1 good invoice + 2 that fail (quantity 0 trips the mock validator).
    def row(pos_no, qty):
        return (
            f"{pos_no},2026-08-17,1234567,Buyer,Punjab,Lahore,Registered,Item,"
            f"0101.2100,18%,\"Numbers, pieces, units\",{qty},100,"
            "Goods at standard rate (default),SN001\n"
        )

    csv = _ENV_CSV.split("\n", 1)[0] + "\n" + row("B-OK", 1) + row("B-F1", 0) + row("B-F2", 0)
    up = client.post(
        "/api/uploads",
        files={"file": ("bulk.csv", csv, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    assert (up["invoices_submitted"], up["invoices_failed"]) == (1, 2)
    invoices = client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()
    failed = [i["id"] for i in invoices if i["status"] == "failed"]
    good = next(i["id"] for i in invoices if i["status"] == "submitted")

    live = _one_invoice(headers, _ENV_CSV, "production")
    theirs = _one_invoice(other, _ENV_CSV, "sandbox")

    # Mixed selection: 2 test invoices, 1 live, someone else's, and one that
    # doesn't exist. Only the deletable test ones go; the rest are reported.
    resp = client.post(
        "/api/invoices/bulk-delete",
        json={"ids": [*failed, live["id"], theirs["id"], 999999, failed[0]]},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["deleted"] == failed  # duplicate id collapsed, order kept
    assert {s["id"] for s in out["skipped"]} == {live["id"], theirs["id"], 999999}
    reasons = {s["id"]: s["reason"] for s in out["skipped"]}
    assert "test invoices" in reasons[live["id"]]

    # Soft delete: gone from the owner's view, live + foreign invoices untouched.
    remaining = {i["id"] for i in client.get("/api/invoices", headers=headers).json()}
    assert not remaining & set(failed)
    assert good in remaining and live["id"] in remaining
    assert client.get(f"/api/invoices/{theirs['id']}", headers=other).status_code == 200

    # The batch's counters follow: the failed invoices are gone, so no more
    # "failed" (and nothing left for Retry to pick up).
    refreshed = client.get(f"/api/uploads/{up['id']}", headers=headers).json()
    assert refreshed["invoices_created"] == 1  # deleted invoices no longer count
    assert refreshed["invoices_submitted"] == 1
    assert refreshed["invoices_failed"] == 0
    assert refreshed["status"] == "completed"
    assert refreshed["invoices_deleted"] == 2  # ...and are counted as deleted
    listed = next(
        u for u in client.get("/api/uploads", headers=headers).json() if u["id"] == up["id"]
    )
    assert listed["invoices_deleted"] == 2
    assert up["invoices_deleted"] == 0  # a fresh upload has none

    # Deleting again is a no-op that reports "not found", not an error.
    again = client.post(
        "/api/invoices/bulk-delete", json={"ids": failed}, headers=headers
    ).json()
    assert again["deleted"] == [] and len(again["skipped"]) == 2

    # Bad payloads.
    assert (
        client.post("/api/invoices/bulk-delete", json={"ids": []}, headers=headers).status_code
        == 400
    )
    assert (
        client.post(
            "/api/invoices/bulk-delete",
            json={"ids": list(range(1, 1002))},
            headers=headers,
        ).status_code
        == 400
    )


def test_failed_live_invoices_can_be_deleted_and_history_follows(admin_headers):
    # A live invoice FBR never accepted (failed) is safe to remove; one it
    # accepted is a real tax record and stays. Submission History must track
    # the deletions — including a batch that ends up with nothing left.
    headers, uid = _make_account(
        admin_headers, "livedel@example.com", can_submit_production=True
    )
    head = _ENV_CSV.split("\n", 1)[0] + "\n"

    def row(pos_no, qty):
        return (
            f"{pos_no},2026-08-17,1234567,Buyer,Punjab,Lahore,Registered,Item,"
            f"0101.2100,18%,\"Numbers, pieces, units\",{qty},100,"
            "Goods at standard rate (default),SN001\n"
        )

    def upload(name, csv):
        up = client.post(
            "/api/uploads",
            files={"file": (name, csv, "text/csv")},
            data={"target": "production"},
            headers=headers,
        ).json()
        invs = client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()
        return up, invs

    def batch(upload_id):
        return client.get(f"/api/uploads/{upload_id}", headers=headers).json()

    # Live batch: 1 accepted + 3 failed.
    up, invs = upload("live.csv", head + row("L-OK", 1) + row("L-F1", 0) + row("L-F2", 0) + row("L-F3", 0))
    assert up["fbr_env"] == "production"
    assert (up["invoices_created"], up["invoices_submitted"], up["invoices_failed"]) == (4, 1, 3)
    ok = next(i["id"] for i in invs if i["status"] == "submitted")
    f1, f2, f3 = [i["id"] for i in invs if i["status"] == "failed"]
    assert all(i["fbr_env"] == "production" for i in invs)

    # The accepted live invoice is protected — single and bulk.
    r = client.delete(f"/api/invoices/{ok}", headers=headers)
    assert r.status_code == 403 and "live invoices that failed" in r.json()["detail"]
    assert client.get(f"/api/invoices/{ok}", headers=headers).status_code == 200

    # A failed live invoice can be deleted, and the batch's stats follow.
    assert client.delete(f"/api/invoices/{f1}", headers=headers).json() == {"ok": True}
    assert client.get(f"/api/invoices/{f1}", headers=headers).status_code == 404
    b = batch(up["id"])
    assert (b["invoices_created"], b["invoices_submitted"], b["invoices_failed"]) == (3, 1, 2)
    assert b["status"] == "completed_with_errors" and b["fbr_env"] == "production"

    # Bulk: the other two failed ones go, the accepted one is skipped.
    out = client.post(
        "/api/invoices/bulk-delete", json={"ids": [f2, f3, ok]}, headers=headers
    ).json()
    assert out["deleted"] == [f2, f3]
    assert [s["id"] for s in out["skipped"]] == [ok]
    b = batch(up["id"])
    assert (b["invoices_created"], b["invoices_submitted"], b["invoices_failed"]) == (1, 1, 0)
    assert b["status"] == "completed" and b["fbr_env"] == "production"
    assert b["invoices_deleted"] == 3  # f1 (single) + f2, f3 (bulk)

    # A live batch where everything failed: delete it all -> nothing left
    # counted, nothing left to retry.
    up2, invs2 = upload("allbad.csv", head + row("A-1", 0) + row("A-2", 0))
    assert (up2["invoices_created"], up2["invoices_failed"]) == (2, 2)
    out = client.post(
        "/api/invoices/bulk-delete",
        json={"ids": [i["id"] for i in invs2]},
        headers=headers,
    ).json()
    assert len(out["deleted"]) == 2 and out["skipped"] == []
    b = batch(up2["id"])
    assert (b["invoices_created"], b["invoices_submitted"], b["invoices_failed"]) == (0, 0, 0)
    assert b["status"] == "completed"
    assert b["invoices_deleted"] == 2
    assert client.get(
        f"/api/invoices?upload_id={up2['id']}&status=failed", headers=headers
    ).json() == []

    # The admin's read-only view of the user's uploads carries the same counts.
    admin_view = {
        u["id"]: u["invoices_deleted"]
        for u in client.get(f"/api/admin/users/{uid}/uploads", headers=admin_headers).json()
    }
    assert admin_view == {up["id"]: 3, up2["id"]: 2}


def test_deferred_upload_creates_drafts_and_rolls_up_as_they_submit(admin_headers):
    # defer_submit: create the invoices but don't hit FBR — the UI then
    # submits them one at a time with a pause. The upload stays "processing"
    # until nothing is left in draft.
    headers, _ = _make_account(admin_headers, "deferred@example.com")

    def row(pos_no, qty):
        return (
            f"{pos_no},2026-08-17,1234567,Buyer,Punjab,Lahore,Registered,Item,"
            f"0101.2100,18%,\"Numbers, pieces, units\",{qty},100,"
            "Goods at standard rate (default),SN001\n"
        )

    csv = _ENV_CSV.split("\n", 1)[0] + "\n" + row("D-1", 1) + row("D-2", 0) + row("D-3", 1)
    up = client.post(
        "/api/uploads",
        files={"file": ("deferred.csv", csv, "text/csv")},
        data={"target": "sandbox", "defer_submit": "true"},
        headers=headers,
    ).json()
    assert up["status"] == "processing"
    assert (up["invoices_created"], up["invoices_submitted"], up["invoices_failed"]) == (3, 0, 0)

    invs = client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()
    assert [i["status"] for i in invs] == ["draft"] * 3  # nothing was sent to FBR
    assert not any(i["fbr_invoice_number"] for i in invs)
    assert [
        u["id"] for u in client.get("/api/uploads?status=processing", headers=headers).json()
    ] == [up["id"]]

    # Submit them in file order, as the UI does. Still "processing" until the last.
    ordered = list(reversed(invs))
    expected = ["processing", "processing", "completed_with_errors"]
    for inv, want_status in zip(ordered, expected):
        r = client.post(f"/api/invoices/{inv['id']}/submit", headers=headers)
        assert r.status_code == 200, r.text
        # A validation rejection is a real answer, not a "busy, try again".
        assert r.json()["transient"] is False
        now = client.get(f"/api/uploads/{up['id']}", headers=headers).json()
        assert now["status"] == want_status
    final = client.get(f"/api/uploads/{up['id']}", headers=headers).json()
    assert (final["invoices_created"], final["invoices_submitted"], final["invoices_failed"]) == (3, 2, 1)

    # Default behaviour is unchanged: without the flag it submits inline.
    inline = client.post(
        "/api/uploads",
        files={"file": ("inline.csv", csv, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    assert inline["status"] == "completed_with_errors"
    assert (inline["invoices_submitted"], inline["invoices_failed"]) == (2, 1)


def test_transient_fbr_failures_are_flagged_so_the_ui_can_back_off(admin_headers, monkeypatch):
    import types

    import httpx

    from app.fbr import client as fbr_client

    # --- classification at the FBR client: what is worth retrying
    url = "https://gw.fbr.gov.pk/di_data/v1/di/postinvoicedata_sb"
    fbr = types.SimpleNamespace(fbr_token="tok")

    def respond(status, headers=None):
        monkeypatch.setattr(
            fbr_client.httpx,
            "post",
            lambda *a, **k: httpx.Response(
                status, headers=headers, json={}, request=httpx.Request("POST", url)
            ),
        )
        with pytest.raises(fbr_client.FBRError) as exc:
            fbr_client._call(url, {}, fbr)
        return exc.value

    busy = respond(429, {"Retry-After": "3"})
    assert busy.transient and busy.retry_after == 3.0
    assert respond(429, {"Retry-After": "9999"}).retry_after == 10.0  # capped
    assert respond(503).transient and respond(503).retry_after is None
    assert not respond(400).transient
    assert not respond(401).transient  # bad token/IP: retrying can't help

    # --- through the API: a busy FBR marks the invoice failed but retryable
    headers, _ = _make_account(admin_headers, "transient@example.com")
    up = client.post(
        "/api/uploads",
        files={"file": ("t.csv", _ENV_CSV, "text/csv")},
        data={"target": "sandbox", "defer_submit": "true"},
        headers=headers,
    ).json()
    inv_id = client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()[0]["id"]

    real_post = fbr_client.post_invoice

    def busy_post(payload, fbr_settings):
        raise fbr_client.FBRError("FBR returned HTTP 429", transient=True, retry_after=2.0)

    monkeypatch.setattr(fbr_client, "post_invoice", busy_post)
    r = client.post(f"/api/invoices/{inv_id}/submit", headers=headers).json()
    assert r["status"] == "failed" and r["transient"] is True and r["retry_after"] == 2.0

    # ...and the same invoice goes through once FBR recovers.
    monkeypatch.setattr(fbr_client, "post_invoice", real_post)
    r = client.post(f"/api/invoices/{inv_id}/submit", headers=headers).json()
    assert r["status"] == "submitted" and r["transient"] is False
    assert client.get(f"/api/uploads/{up['id']}", headers=headers).json()["status"] == "completed"


def test_invoice_search_matches_pos_customer_cnic_and_fbr_number(admin_headers):
    headers, uid = _make_account(admin_headers, "invsearch@example.com")
    head = _ENV_CSV.split("\n", 1)[0] + "\n"

    def row(pos_no, cnic, name):
        return (
            f"{pos_no},2026-08-17,{cnic},{name},Punjab,Lahore,Registered,Item,"
            f"0101.2100,18%,\"Numbers, pieces, units\",1,100,"
            "Goods at standard rate (default),SN001\n"
        )

    # One CNIC stored plain, one stored with dashes.
    csv = head + row("SRCH-A", "1234512345671", "Alpha Traders") + row(
        "SRCH-B", "12345-7654321-9", "Beta Stores"
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("search.csv", csv, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    invs = {
        i["pos_invoice_no"]: i
        for i in client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()
    }
    assert all(i["fbr_invoice_number"] for i in invs.values())

    def hits(q):
        rows = client.get("/api/invoices", params={"q": q}, headers=headers).json()
        return sorted(i["pos_invoice_no"] for i in rows)

    # POS number, customer name (case-insensitive, partial), FBR invoice number.
    assert hits("SRCH-A") == ["SRCH-A"]
    assert hits("beta stor") == ["SRCH-B"]
    assert hits(invs["SRCH-A"]["fbr_invoice_number"]) == ["SRCH-A"]
    assert hits(invs["SRCH-B"]["fbr_invoice_number"][:10]) == ["SRCH-B"]

    # Buyer CNIC: exact, partial, and dashes/spaces on either side are ignored.
    assert hits("1234512345671") == ["SRCH-A"]
    assert hits("12345-1234567-1") == ["SRCH-A"]  # typed with dashes, stored plain
    assert hits("12345 1234567 1") == ["SRCH-A"]
    assert hits("1234576543219") == ["SRCH-B"]  # typed plain, stored with dashes
    assert hits("12345-7654321-9") == ["SRCH-B"]
    assert hits("7654321") == ["SRCH-B"]
    assert hits("12345") == ["SRCH-A", "SRCH-B"]

    # No match, and a blank/whitespace search is just "no search".
    assert hits("no-such-buyer-9999") == []
    assert len(hits("   ")) == 2

    # The admin's read-only view of this user's invoices shares the same search.
    admin_rows = client.get(
        f"/api/admin/users/{uid}/invoices", params={"q": "12345-1234567-1"}, headers=admin_headers
    ).json()
    assert [i["pos_invoice_no"] for i in admin_rows] == ["SRCH-A"]

    # Another account never sees these, whatever it searches.
    other, _ = _make_account(admin_headers, "invsearch-other@example.com")
    assert client.get("/api/invoices", params={"q": "1234512345671"}, headers=other).json() == []


def test_invoice_search_finds_a_number_by_any_part_including_its_start(admin_headers, monkeypatch):
    # Real FBR invoice numbers are "<seller NTN/CNIC>DI<suffix>". Typing just the
    # beginning ("99999") must find them, as well as the whole number or a piece
    # of the tail.
    import time

    from app.fbr import client as fbr_client

    headers, _ = _make_account(admin_headers, "invsearch-seller@example.com")
    SELLER = "9999988888777"
    counter = {"n": 0}

    def fake_post(payload, fbr_settings):
        counter["n"] += 1
        number = f"{SELLER}DIQ7{counter['n']:02d}ZX{counter['n']}"
        return {
            "invoiceNumber": number,
            "dated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "validationResponse": {
                "statusCode": "00", "status": "Valid", "error": "",
                "invoiceStatuses": [
                    {"itemSNo": "1", "statusCode": "00", "status": "Valid",
                     "invoiceNo": number + "-1", "errorCode": "", "error": ""}
                ],
            },
        }

    monkeypatch.setattr(fbr_client, "post_invoice", fake_post)

    def row(pos_no, cnic, name):
        return (
            f"{pos_no},2026-08-17,{cnic},{name},Punjab,Lahore,Registered,Item,"
            f"0101.2100,18%,\"Numbers, pieces, units\",1,100,"
            "Goods at standard rate (default),SN001\n"
        )

    head = _ENV_CSV.split("\n", 1)[0] + "\n"
    # Buyer 2 happens to have the same id as the seller (a self-invoice).
    csv = head + row("SL-1", "9000001", "First Buyer") + row("SL-2", SELLER, "Second Buyer") + row(
        "SL-3", "1111111", "Third Buyer"
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("seller.csv", csv, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    invs = {
        i["pos_invoice_no"]: i
        for i in client.get(f"/api/invoices?upload_id={up['id']}", headers=headers).json()
    }
    assert all(i["fbr_invoice_number"].startswith(SELLER + "DI") for i in invs.values())

    def hits(q):
        rows = client.get("/api/invoices", params={"q": q}, headers=headers).json()
        return sorted(i["pos_invoice_no"] for i in rows)

    # The start of the number (the seller's id) finds the account's invoices by
    # their FBR number — plus SL-2, whose *buyer* has that same CNIC.
    assert hits("99999") == ["SL-1", "SL-2", "SL-3"]
    assert hits(SELLER) == ["SL-1", "SL-2", "SL-3"]
    assert hits(SELLER[:11]) == ["SL-1", "SL-2", "SL-3"]

    # Buyer CNIC/NTN and buyer name still work.
    assert hits("9000001") == ["SL-1"]
    assert hits("third buyer") == ["SL-3"]

    # Narrower pieces of the number pick out one invoice.
    assert hits("Q702ZX2") == ["SL-2"]
    assert hits("DIQ703") == ["SL-3"]
    assert hits(invs["SL-1"]["fbr_invoice_number"]) == ["SL-1"]


def test_receipts_endpoint_returns_every_submitted_match_for_printing(admin_headers, monkeypatch):
    from app.routers import invoices as invoices_router

    headers, _ = _make_account(admin_headers, "printall@example.com")
    head = _ENV_CSV.split("\n", 1)[0] + "\n"

    def row(pos_no, day, cnic, name, qty=1):
        return (
            f"{pos_no},2026-08-{day:02d},{cnic},{name},Punjab,Lahore,Registered,Item,"
            f"0101.2100,18%,\"Numbers, pieces, units\",{qty},100,"
            "Goods at standard rate (default),SN001\n"
        )

    # 3 for Alpha (dated out of order), 1 for Beta, and a failed one for Alpha.
    csv = head + "".join(
        [
            row("PR-3", 9, "12345-1234567-1", "Alpha Traders"),
            row("PR-1", 3, "1234512345671", "Alpha Traders"),
            row("PR-2", 5, "1234512345671", "Alpha Traders"),
            row("PR-B", 4, "1234599999999", "Beta Stores"),
            row("PR-X", 6, "1234512345671", "Alpha Traders", qty=0),
        ]
    )
    up = client.post(
        "/api/uploads",
        files={"file": ("printall.csv", csv, "text/csv")},
        data={"target": "sandbox"},
        headers=headers,
    ).json()
    assert (up["invoices_submitted"], up["invoices_failed"]) == (4, 1)

    def receipts(**params):
        r = client.get("/api/invoices/receipts", params=params, headers=headers)
        assert r.status_code == 200, r.text  # not swallowed by /{invoice_id}
        return r.json()

    # Everything submitted, oldest first; the failed invoice is never printed.
    everything = receipts(fbr_env="all")
    assert everything["total"] == 4
    assert [i["pos_invoice_no"] for i in everything["invoices"]] == ["PR-1", "PR-B", "PR-2", "PR-3"]

    # The same filters as the list: a customer's whole history, by name or by CNIC
    # (dashes or not).
    for q in ("alpha", "12345-1234567-1", "1234512345671"):
        got = receipts(q=q, fbr_env="all")
        assert [i["pos_invoice_no"] for i in got["invoices"]] == ["PR-1", "PR-2", "PR-3"], q
    assert receipts(q="beta", fbr_env="all")["total"] == 1
    assert receipts(q="nobody-9999", fbr_env="all") == {
        "total": 0,
        "not_submitted": 0,
        "limit": 200,
        "invoices": [],
    }
    # The failed Alpha invoice isn't printable, and the response says so.
    assert receipts(q="alpha", fbr_env="all")["not_submitted"] == 1
    assert receipts(q="beta", fbr_env="all")["not_submitted"] == 0
    assert receipts(fbr_env="all")["not_submitted"] == 1
    assert receipts(date_from="2026-08-05", fbr_env="all")["total"] == 2
    assert receipts(upload_id=up["id"], fbr_env="all")["total"] == 4

    # Each entry is a full receipt (seller, buyer, items, QR) without the heavy FBR JSON.
    first = everything["invoices"][0]
    assert first["items"] and first["seller"]["business_name"] and first["qr"]
    assert first["fbr_invoice_number"] and first["buyer_ntn_cnic"]
    assert "payload" not in first and "fbr_response" not in first

    # Capped: `total` still says how many matched.
    monkeypatch.setattr(invoices_router, "MAX_PRINT_RECEIPTS", 2)
    capped = receipts(fbr_env="all")
    assert capped["total"] == 4 and len(capped["invoices"]) == 2
    assert [i["pos_invoice_no"] for i in capped["invoices"]] == ["PR-1", "PR-B"]

    # Another account gets nothing of these.
    other, _ = _make_account(admin_headers, "printall-other@example.com")
    assert client.get(
        "/api/invoices/receipts", params={"fbr_env": "all"}, headers=other
    ).json()["total"] == 0
    # ...and it needs a login.
    assert client.get("/api/invoices/receipts").status_code in (401, 403)


def test_admin_user_growth_chart(admin_headers):
    for granularity, expected_periods in [
        ("day", 30),
        ("week", 12),
        ("month", 12),
        ("year", 5),
    ]:
        resp = client.get(
            f"/api/admin/stats/user-growth?granularity={granularity}", headers=admin_headers
        )
        assert resp.status_code == 200, resp.text
        buckets = resp.json()
        assert len(buckets) == expected_periods
        for b in buckets:
            assert set(b) == {"period", "label", "count"}
        # Every account created during this test run must land in some
        # bucket — total counts across all buckets can't be zero.
        assert sum(b["count"] for b in buckets) >= 1

    resp = client.get("/api/admin/stats/user-growth?granularity=bogus", headers=admin_headers)
    assert resp.status_code == 400


def test_excel_upload_happy_path(user_headers):
    import io

    import openpyxl

    from app.services.csv_processor import ALL_COLUMNS

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(ALL_COLUMNS)
    row = [
        "POS-XL1",
        "2026-08-19",
        "1234567",
        "Excel Buyer",
        "Punjab",
        "Lahore",
        "Registered",
        "Excel Item",
        "8471.3010",
        "18%",
        "Numbers, pieces, units",
        3,
        1000,
        "Goods at standard rate (default)",
        "SN001",
    ]
    ws.append(row + [""] * (len(ALL_COLUMNS) - len(row)))
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    resp = client.post(
        "/api/uploads",
        files={
            "file": (
                "sales.xlsx",
                buf.read(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    upload = resp.json()
    assert upload["status"] == "completed"
    assert upload["total_rows"] == 1
    assert upload["invoices_created"] == 1
    assert upload["invoices_submitted"] == 1

    invoices = client.get(
        f"/api/invoices?upload_id={upload['id']}", headers=user_headers
    ).json()
    assert invoices[0]["total_excl"] == 3000.0
    assert invoices[0]["total_tax"] == 540.0


def test_excel_upload_with_percent_and_date_formatted_cells(user_headers):
    # Regression: typing "18%" into an Excel cell stores the underlying
    # value as 0.18 with a percentage number format, and a date-typed cell
    # comes back as a Python datetime — both must be normalized back to
    # the plain strings our validation/pricing logic expects.
    import io

    import openpyxl

    from app.services.csv_processor import ALL_COLUMNS

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(ALL_COLUMNS)
    row_idx = 2
    row = [
        "POS-XL2",
        date(2026, 8, 19),
        "",
        "Walk-in Customer",
        "Sindh",
        "Karachi",
        "Unregistered",
        "Formatted Item",
        "8517.1219",
        0.18,
        "Numbers, pieces, units",
        1,
        1000,
        "Goods at standard rate (default)",
        "SN001",
    ]
    ws.append(row + [""] * (len(ALL_COLUMNS) - len(row)))
    rate_cell = ws.cell(row=row_idx, column=ALL_COLUMNS.index("rate") + 1)
    rate_cell.number_format = "0%"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    resp = client.post(
        "/api/uploads",
        files={
            "file": (
                "formatted.xlsx",
                buf.read(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    upload = resp.json()
    assert upload["status"] == "completed", upload
    assert upload["invoices_submitted"] == 1

    invoices = client.get(
        f"/api/invoices?upload_id={upload['id']}", headers=user_headers
    ).json()
    # 1000 * 18% = 180, proving the rate cell was read back as "18%" (not
    # silently treated as a 0.18% rate).
    assert invoices[0]["total_tax"] == 180.0


def test_excel_upload_corrupt_file_gives_clear_error(user_headers):
    resp = client.post(
        "/api/uploads",
        files={
            "file": (
                "not-really-excel.xlsx",
                b"this is not a real xlsx file",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "failed"
    assert "Excel file" in body["error"]


def test_upload_rejects_unsupported_extension(user_headers):
    resp = client.post(
        "/api/uploads",
        files={"file": ("sales.txt", "pos_invoice_no,invoice_date\n", "text/plain")},
        headers=user_headers,
    )
    assert resp.status_code == 400
    assert ".csv or .xlsx" in resp.json()["detail"]


def test_expired_token_rejected_with_clear_message(user_headers):
    settings = get_settings()
    expired_token = jwt.encode(
        {
            "sub": "1",
            "role": "user",
            "tv": 0,
            "exp": datetime.now(timezone.utc) - timedelta(hours=1),
        },
        settings.jwt_secret,
        algorithm="HS256",
    )
    resp = client.get(
        "/api/uploads", headers={"Authorization": f"Bearer {expired_token}"}
    )
    assert resp.status_code == 401
    assert "expired" in resp.json()["detail"].lower()


def test_change_password_flow(admin_headers):
    # A dedicated throwaway account — must not touch the shared user_headers
    # fixture's token, since change-password invalidates it.
    resp = client.post(
        "/api/admin/users",
        json={"email": "changepw@example.com", "full_name": "Change PW"},
        headers=admin_headers,
    )
    temp_password = resp.json()["temp_password"]
    login = client.post(
        "/api/auth/login", json={"email": "changepw@example.com", "password": temp_password}
    )
    temp_headers = {"Authorization": f"Bearer {login.json()['token']}"}
    set_resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "FirstReal8", "confirm_password": "FirstReal8"},
        headers=temp_headers,
    )
    assert set_resp.status_code == 200, set_resp.text
    headers = {"Authorization": f"Bearer {set_resp.json()['token']}"}

    # Wrong current password rejected — 400, not 401: the bearer token is
    # perfectly valid here, so this must not trigger the frontend's
    # expired-session auto-logout (which fires on any 401 with a token).
    resp = client.post(
        "/api/auth/change-password",
        json={
            "current_password": "WrongPass1",
            "new_password": "SecondReal8",
            "confirm_password": "SecondReal8",
        },
        headers=headers,
    )
    assert resp.status_code == 400
    assert client.get("/api/auth/me", headers=headers).status_code == 200  # token still valid

    # Mismatched confirmation rejected.
    resp = client.post(
        "/api/auth/change-password",
        json={
            "current_password": "FirstReal8",
            "new_password": "SecondReal8",
            "confirm_password": "Different1",
        },
        headers=headers,
    )
    assert resp.status_code == 400

    # Too-short new password rejected (the only real rule now: 8+ chars).
    resp = client.post(
        "/api/auth/change-password",
        json={
            "current_password": "FirstReal8",
            "new_password": "short1",
            "confirm_password": "short1",
        },
        headers=headers,
    )
    assert resp.status_code == 400

    # Success: old token invalidated, new one works, new password logs in.
    resp = client.post(
        "/api/auth/change-password",
        json={
            "current_password": "FirstReal8",
            "new_password": "SecondReal8",
            "confirm_password": "SecondReal8",
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    fresh_headers = {"Authorization": f"Bearer {resp.json()['token']}"}

    assert client.get("/api/auth/me", headers=headers).status_code == 401
    assert client.get("/api/auth/me", headers=fresh_headers).status_code == 200

    assert (
        client.post(
            "/api/auth/login",
            json={"email": "changepw@example.com", "password": "SecondReal8"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/auth/login",
            json={"email": "changepw@example.com", "password": "FirstReal8"},
        ).status_code
        == 401
    )


def test_admin_reset_password(admin_headers):
    resp = client.post(
        "/api/admin/users",
        json={"email": "resetpw@example.com", "full_name": "Reset PW"},
        headers=admin_headers,
    )
    user_id = resp.json()["id"]
    original_temp = resp.json()["temp_password"]
    login = client.post(
        "/api/auth/login", json={"email": "resetpw@example.com", "password": original_temp}
    )
    old_headers = {"Authorization": f"Bearer {login.json()['token']}"}
    set_resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "RealPassw0rd", "confirm_password": "RealPassw0rd"},
        headers=old_headers,
    )
    real_headers = {"Authorization": f"Bearer {set_resp.json()['token']}"}
    assert client.get("/api/auth/me", headers=real_headers).status_code == 200

    reset_resp = client.post(
        f"/api/admin/users/{user_id}/reset-password", headers=admin_headers
    )
    assert reset_resp.status_code == 200, reset_resp.text
    new_temp = reset_resp.json()["temp_password"]
    assert len(new_temp) == 6
    assert new_temp.isalnum() and new_temp == new_temp.upper()
    assert reset_resp.json()["must_change_password"] is True

    # The old session is dead immediately.
    assert client.get("/api/auth/me", headers=real_headers).status_code == 401

    # Old password no longer works; the new temp code does, and forces
    # must_change_password again.
    assert (
        client.post(
            "/api/auth/login",
            json={"email": "resetpw@example.com", "password": "RealPassw0rd"},
        ).status_code
        == 401
    )
    relogin = client.post(
        "/api/auth/login", json={"email": "resetpw@example.com", "password": new_temp}
    )
    assert relogin.status_code == 200
    assert relogin.json()["must_change_password"] is True


def test_admin_cannot_reset_own_password(admin_headers):
    me = client.get("/api/auth/me", headers=admin_headers).json()
    resp = client.post(f"/api/admin/users/{me['id']}/reset-password", headers=admin_headers)
    assert resp.status_code == 400


def test_non_admin_cannot_reset_password(admin_headers, user_headers):
    users = client.get("/api/admin/users", headers=admin_headers).json()
    shop = next(u for u in users if u["email"] == "shop@example.com")
    resp = client.post(f"/api/admin/users/{shop['id']}/reset-password", headers=user_headers)
    assert resp.status_code == 403


def test_retry_updates_the_upload_rollup(admin_headers):
    # Reported bug: a batch with some failed rows, fixed one at a time via
    # retry, kept showing the old failed count in Submission History because
    # the retry endpoint updated the invoice but never rolled the result back
    # up to the upload. Covers both test and live targets.
    from app.database import SessionLocal
    from app.models import InvoiceItem

    for target in ("sandbox", "production"):
        headers, _ = _make_account(
            admin_headers, f"retryrollup-{target}@example.com", can_submit_production=True
        )

        # One good row and one quantity-0 row (trips the mock validator) ->
        # the batch completes with 1 submitted, 1 failed.
        mixed_csv = (
            "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
            "buyer_address,buyer_registration_type,product_description,hs_code,"
            "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
            "POS-OK,2026-08-17,1234567,Good Buyer,Punjab,Lahore,Registered,"
            "Good Item,0101.2100,18%,\"Numbers, pieces, units\",1,1000,"
            "Goods at standard rate (default),SN001\n"
            "POS-BAD,2026-08-17,1234567,Bad Buyer,Punjab,Lahore,Registered,"
            "Zero Qty Item,0101.2100,18%,\"Numbers, pieces, units\",0,100,"
            "Goods at standard rate (default),SN001\n"
        )
        up = client.post(
            "/api/uploads",
            files={"file": ("mixed.csv", mixed_csv, "text/csv")},
            data={"target": target},
            headers=headers,
        ).json()
        assert up["invoices_submitted"] == 1 and up["invoices_failed"] == 1
        assert up["status"] == "completed_with_errors"

        invoices = client.get(
            f"/api/invoices?upload_id={up['id']}", headers=headers
        ).json()
        failed = next(i for i in invoices if i["status"] == "failed")

        # Fix the underlying issue (as if the provider corrected their data)
        # and retry.
        with SessionLocal() as db:
            item = (
                db.query(InvoiceItem)
                .filter(InvoiceItem.invoice_id == failed["id"])
                .first()
            )
            item.quantity = 1
            db.commit()

        resp = client.post(f"/api/invoices/{failed['id']}/submit", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "submitted"

        # Submission History must reflect the fix, not the stale count.
        refreshed = next(
            u
            for u in client.get("/api/uploads", headers=headers).json()
            if u["id"] == up["id"]
        )
        assert refreshed["invoices_submitted"] == 2
        assert refreshed["invoices_failed"] == 0
        assert refreshed["status"] == "completed"


def test_retry_all_failed_invoices_of_an_upload(admin_headers):
    # "Retry failed" on a Submission History row: the UI lists the upload's
    # failed invoices, retries each through the single-invoice endpoint and
    # reads the upload back for the final stats. Every step must leave the
    # upload's counters correct, whether the batch is test or live.
    from app.database import SessionLocal
    from app.models import InvoiceItem

    header = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
    )

    def row(pos_no, qty):
        return (
            f"{pos_no},2026-08-17,1234567,Buyer,Punjab,Lahore,Registered,"
            f"Item,0101.2100,18%,\"Numbers, pieces, units\",{qty},100,"
            "Goods at standard rate (default),SN001\n"
        )

    # One good invoice and three quantity-0 ones (trip the mock validator).
    csv = header + row("POS-OK", 1) + row("POS-B1", 0) + row("POS-B2", 0) + row("POS-B3", 0)

    for target in ("sandbox", "production"):
        headers, _ = _make_account(
            admin_headers, f"retryall-{target}@example.com", can_submit_production=True
        )
        up = client.post(
            "/api/uploads",
            files={"file": ("retry-all.csv", csv, "text/csv")},
            data={"target": target},
            headers=headers,
        ).json()
        assert (up["invoices_submitted"], up["invoices_failed"]) == (1, 3)
        assert up["status"] == "completed_with_errors"

        failed = client.get(
            f"/api/invoices?upload_id={up['id']}&status=failed", headers=headers
        ).json()
        assert len(failed) == 3

        # The provider fixes two of the three, then retries the lot.
        with SessionLocal() as db:
            for inv in failed[:2]:
                item = (
                    db.query(InvoiceItem)
                    .filter(InvoiceItem.invoice_id == inv["id"])
                    .first()
                )
                item.quantity = 1
            db.commit()

        results = [
            client.post(f"/api/invoices/{inv['id']}/submit", headers=headers).json()[
                "status"
            ]
            for inv in failed
        ]
        assert sorted(results) == ["failed", "submitted", "submitted"]

        final = client.get(f"/api/uploads/{up['id']}", headers=headers)
        assert final.status_code == 200, final.text
        final = final.json()
        assert final["invoices_created"] == 4
        assert final["invoices_submitted"] == 3
        assert final["invoices_failed"] == 1
        assert final["status"] == "completed_with_errors"
        assert final["fbr_env"] == target  # a partial retry never flips the mode

        # Only the one still-failing invoice is left to retry.
        left = client.get(
            f"/api/invoices?upload_id={up['id']}&status=failed", headers=headers
        ).json()
        assert len(left) == 1

        # Another account can't read this upload.
        other, _ = _make_account(admin_headers, f"retryall-other-{target}@example.com")
        assert client.get(f"/api/uploads/{up['id']}", headers=other).status_code == 404
        assert client.get("/api/uploads/999999", headers=headers).status_code == 404


def test_admin_deletes_upload_cascades_all_its_invoices(admin_headers, user_headers):
    # A dedicated throwaway account so this doesn't disturb invoice counts
    # other tests assert on via the shared shop@example.com user.
    resp = client.post(
        "/api/admin/users",
        json={"email": "hscascade@example.com", "full_name": "HS Cascade"},
        headers=admin_headers,
    )
    user_id = resp.json()["id"]
    temp_password = resp.json()["temp_password"]
    client.put(
        f"/api/admin/users/{user_id}/fbr-settings",
        json={
            "fbr_env": "mock",
            "seller_ntn_cnic": "1112223",
            "seller_business_name": "HS Cascade Pvt Ltd",
            "seller_province": "Punjab",
            "seller_address": "Lahore",
            "default_scenario": "SN001",
        },
        headers=admin_headers,
    )
    login = client.post(
        "/api/auth/login", json={"email": "hscascade@example.com", "password": temp_password}
    )
    temp_headers = {"Authorization": f"Bearer {login.json()['token']}"}
    set_resp = client.post(
        "/api/auth/set-password",
        json={"new_password": "CascadeReal8", "confirm_password": "CascadeReal8"},
        headers=temp_headers,
    )
    cascade_headers = {"Authorization": f"Bearer {set_resp.json()['token']}"}

    # One good row (→ submitted) and one quantity-0 row (→ trips the mock
    # validator and fails) in the same upload.
    mixed_csv = (
        "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,"
        "buyer_address,buyer_registration_type,product_description,hs_code,"
        "rate,uom,quantity,unit_price,sale_type,scenario_id\n"
        "POS-GOOD,2026-08-17,1234567,Good Buyer,Punjab,Lahore,Registered,"
        "Good Item,0101.2100,18%,\"Numbers, pieces, units\",1,1000,"
        "Goods at standard rate (default),SN001\n"
        "POS-BAD,2026-08-17,1234567,Bad Buyer,Punjab,Lahore,Registered,"
        "Zero Qty Item,0101.2100,18%,\"Numbers, pieces, units\",0,100,"
        "Goods at standard rate (default),SN001\n"
    )
    upload_resp = client.post(
        "/api/uploads",
        files={"file": ("mixed.csv", mixed_csv, "text/csv")},
        headers=cascade_headers,
    )
    assert upload_resp.status_code == 201, upload_resp.text
    upload = upload_resp.json()
    assert upload["invoices_submitted"] == 1
    assert upload["invoices_failed"] == 1

    invoices_before = client.get(
        f"/api/admin/users/{user_id}/invoices", headers=admin_headers
    ).json()
    assert len(invoices_before) == 2
    submitted_inv = next(i for i in invoices_before if i["status"] == "submitted")
    failed_inv = next(i for i in invoices_before if i["status"] == "failed")

    del_resp = client.delete(
        f"/api/admin/users/{user_id}/uploads/{upload['id']}", headers=admin_headers
    )
    assert del_resp.status_code == 200, del_resp.text
    assert del_resp.json() == {"ok": True, "invoices_hidden": 2}

    # Upload itself is gone from history.
    remaining_uploads = client.get(
        f"/api/admin/users/{user_id}/uploads", headers=admin_headers
    ).json()
    assert all(u["id"] != upload["id"] for u in remaining_uploads)

    # The whole batch is hidden — the failed row and the submitted one alike.
    remaining_invoices = client.get(
        f"/api/admin/users/{user_id}/invoices", headers=admin_headers
    ).json()
    assert remaining_invoices == []
    assert client.get(
        f"/api/admin/users/{user_id}/invoices/{failed_inv['id']}", headers=admin_headers
    ).status_code == 404
    assert client.get(
        f"/api/admin/users/{user_id}/invoices/{submitted_inv['id']}", headers=admin_headers
    ).status_code == 404

    own_invoices = client.get("/api/invoices", headers=cascade_headers).json()
    assert own_invoices == []

    # Already-deleted upload (and a nonexistent one) both 404 on retry.
    assert (
        client.delete(
            f"/api/admin/users/{user_id}/uploads/{upload['id']}", headers=admin_headers
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/admin/users/{user_id}/uploads/999999", headers=admin_headers
        ).status_code
        == 404
    )

    # Non-admin can't call this at all.
    assert (
        client.delete(
            f"/api/admin/users/{user_id}/uploads/{upload['id']}", headers=user_headers
        ).status_code
        == 403
    )


def test_products_crud_and_soft_delete(user_headers, admin_headers):
    body = {
        "description": "Urea 50 KG bag",
        "hs_code": "3102.1000",
        "uom": "KG",
        "pack_size": 50,
        "unit_price": 100,
        "rate": "18%",
        "scenario_id": "sn001",
    }
    resp = client.post("/api/products", json=body, headers=user_headers)
    assert resp.status_code == 201, resp.text
    product = resp.json()
    assert product["pack_size"] == 50
    assert product["scenario_id"] == "SN001"
    assert product["rate"] == "18%"
    # Charges default to auto (None) for sales tax / total value, 0 otherwise.
    assert product["sales_tax"] is None and product["total_values"] is None
    assert product["discount"] == 0 and product["advance_tax"] == 0

    # Quantity must be positive; UOM and rate have no silent defaults.
    bad = client.post("/api/products", json={**body, "pack_size": 0}, headers=user_headers)
    assert bad.status_code == 422
    for field in ("uom", "rate"):
        bad = client.post("/api/products", json={**body, field: ""}, headers=user_headers)
        assert bad.status_code == 422

    resp = client.put(
        f"/api/products/{product['id']}",
        json={**body, "unit_price": 120, "discount": 20, "advance_tax": 5, "sales_tax": 900},
        headers=user_headers,
    )
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["unit_price"] == 120
    assert (updated["discount"], updated["advance_tax"], updated["sales_tax"]) == (20, 5, 900)

    listed = client.get("/api/products", headers=user_headers).json()
    assert [p["id"] for p in listed] == [product["id"]]

    # Paginated like the other lists: total in X-Total-Count.
    second = client.post(
        "/api/products", json={**body, "description": "DAP 50 KG bag"}, headers=user_headers
    ).json()
    resp = client.get("/api/products?page=2&page_size=1", headers=user_headers)
    assert resp.headers["X-Total-Count"] == "2"
    assert [p["id"] for p in resp.json()] == [product["id"]]  # sorted by description
    client.delete(f"/api/products/{second['id']}", headers=user_headers)

    # Products are per-user: another account can't see or touch them.
    assert client.get("/api/products", headers=admin_headers).json() == []
    assert (
        client.put(f"/api/products/{product['id']}", json=body, headers=admin_headers).status_code
        == 404
    )

    assert client.delete(f"/api/products/{product['id']}", headers=user_headers).status_code == 200
    assert client.get("/api/products", headers=user_headers).json() == []
    assert client.delete(f"/api/products/{product['id']}", headers=user_headers).status_code == 404


def test_invoice_layout_custom_fields_flow(user_headers, admin_headers):
    # Defaults: built-in columns, every header detail on, logo/QR top-right.
    data = client.get("/api/settings/invoice-layout", headers=user_headers).json()
    layout = data["layout"]
    assert layout["custom_fields"] == []
    assert layout["logo_position"] == layout["qr_position"] == "top-right"
    assert all(layout["header"].values())
    visible = [c["key"] for c in layout["columns"] if c["visible"]]
    assert visible[:3] == ["index", "description", "hs_code"]

    # A column name clashing with a built-in CSV column is rejected.
    bad = client.put(
        "/api/settings/invoice-layout",
        json={"custom_fields": [{"key": "quantity", "label": "Qty", "type": "number"}]},
        headers=user_headers,
    )
    assert bad.status_code == 400

    columns = [{"key": c["key"], "visible": c["visible"]} for c in layout["columns"]]
    columns.insert(0, {"key": "cf:trade_price", "visible": True})
    columns[[c["key"] for c in columns].index("quantity")]["label"] = "Bags"
    resp = client.put(
        "/api/settings/invoice-layout",
        json={
            "custom_fields": [{"key": "trade_price", "label": "Trader Price", "type": "number"}],
            "columns": columns,
            "header": {"seller_cnic": False},
            "logo_position": "bottom-left",
        },
        headers=user_headers,
    )
    assert resp.status_code == 200, resp.text
    layout = resp.json()["layout"]
    assert layout["columns"][0] == {
        "key": "cf:trade_price",
        "visible": True,
        "label": "Trader Price",
        "default_label": "Trader Price",
    }
    # A renamed column prints its new heading but remembers the original.
    qty = next(c for c in layout["columns"] if c["key"] == "quantity")
    assert (qty["label"], qty["default_label"]) == ("Bags", "Qty")
    assert layout["header"]["seller_cnic"] is False and layout["header"]["seller_ntn"] is True
    # Logo and QR move together; only top-right / bottom-left are allowed.
    assert (layout["logo_position"], layout["qr_position"]) == ("bottom-left", "bottom-left")
    bad = client.put(
        "/api/settings/invoice-layout", json={"logo_position": "top-left"}, headers=user_headers
    )
    assert bad.status_code == 400

    # Totals: exclusive value first, inclusive last, whatever order is sent;
    # middle rows can be reordered, renamed and hidden.
    totals = client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]["totals"]
    assert [t["key"] for t in totals] == [
        "total_excl", "discount", "sales_tax", "further_tax", "fed_payable", "advance_tax", "total_incl",
    ]
    assert [t["visible"] for t in totals] == [True, True, True, True, False, True, True]
    sent = [
        {"key": "total_incl", "visible": False, "label": "Payable"},
        {"key": "advance_tax", "visible": False},
        {"key": "sales_tax", "visible": True, "label": "GST"},
        {"key": "total_excl", "visible": False},
    ]
    resp = client.put(
        "/api/settings/invoice-layout",
        json={**resp.json()["layout"], "totals": sent},
        headers=user_headers,
    )
    totals = resp.json()["layout"]["totals"]
    assert [t["key"] for t in totals][:3] == ["total_excl", "advance_tax", "sales_tax"]
    assert totals[-1]["key"] == "total_incl" and totals[-1]["label"] == "Payable"
    assert totals[0]["visible"] and totals[-1]["visible"]  # fixed rows can't be hidden
    assert totals[1]["visible"] is False
    assert totals[2]["label"] == "GST" and totals[2]["default_label"] == "Total Sales Tax Amount"
    layout = resp.json()["layout"]

    # Layouts are per account: another user's is untouched.
    other = client.get("/api/settings/invoice-layout", headers=admin_headers).json()["layout"]
    assert other["custom_fields"] == [] and other["qr_position"] == "top-right"
    assert other["header"]["seller_cnic"] is True

    # The template gains the custom column.
    template = client.get("/api/uploads/template", headers=user_headers).text
    assert template.splitlines()[0].endswith(",trade_price")

    # Products store custom values, type-checked.
    product = {
        "description": "Urea",
        "hs_code": "3102.1000",
        "uom": "KG",
        "pack_size": 50,
        "unit_price": 94,
        "rate": "Exempt",
    }
    resp = client.post(
        "/api/products",
        json={**product, "custom_fields": {"trade_price": "4,650.5", "unknown": "x"}},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["custom_fields"] == {"trade_price": "4650.5"}
    bad = client.post(
        "/api/products", json={**product, "custom_fields": {"trade_price": "abc"}}, headers=user_headers
    )
    assert bad.status_code == 422
    client.delete(f"/api/products/{resp.json()['id']}", headers=user_headers)

    # CSV upload: the column is read onto the invoice line and shown on the receipt.
    csv_text = CSV_OK.splitlines()[0] + ",trade_price\n" + CSV_OK.splitlines()[3] + ",44000\n"
    resp = client.post(
        "/api/uploads",
        files={"file": ("cf.csv", csv_text, "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    inv = client.get(
        f"/api/invoices?upload_id={resp.json()['id']}", headers=user_headers
    ).json()[0]
    detail = client.get(f"/api/invoices/{inv['id']}", headers=user_headers).json()
    assert detail["items"][0]["custom_fields"] == {"trade_price": "44000"}
    assert detail["layout"]["qr_position"] == "bottom-left"
    # Never sent to FBR.
    assert "trade_price" not in json.dumps(detail["payload"])

    # A value that doesn't fit the type fails the upload with the row number.
    bad_csv = CSV_OK.splitlines()[0] + ",trade_price\n" + CSV_OK.splitlines()[3] + ",lots\n"
    resp = client.post(
        "/api/uploads", files={"file": ("bad.csv", bad_csv, "text/csv")}, headers=user_headers
    )
    assert resp.json()["status"] == "failed"
    assert "Row 2" in resp.json()["error"] and "Trader Price" in resp.json()["error"]

    # Reset so later tests see the default layout.
    client.put("/api/settings/invoice-layout", json={}, headers=user_headers)


def test_advance_tax_kept_per_line(user_headers):
    header = CSV_OK.splitlines()[0] + ",advance_tax"
    rows = CSV_OK.splitlines()[1:3]  # POS-1: two lines
    csv_text = "\n".join([header, rows[0] + ",680", rows[1] + ",12.5"]) + "\n"
    resp = client.post(
        "/api/uploads", files={"file": ("adv.csv", csv_text, "text/csv")}, headers=user_headers
    )
    assert resp.status_code == 201, resp.text
    inv = client.get(f"/api/invoices?upload_id={resp.json()['id']}", headers=user_headers).json()[0]
    detail = client.get(f"/api/invoices/{inv['id']}", headers=user_headers).json()
    # Each line keeps its own amount; the invoice total is their sum.
    assert [it["advance_tax"] for it in detail["items"]] == [680, 12.5]
    assert detail["advance_tax"] == 692.5
    # Shown by default as two receipt columns.
    visible = {c["key"] for c in detail["layout"]["columns"] if c["visible"]}
    assert {"advance_tax", "total_incl_adv"} <= visible


def test_pack_pricing_is_admin_gated_and_exact(user_headers, admin_headers):
    product = {
        "description": "Oil Cake (Maund)",
        "hs_code": "2306.1000",
        "uom": "KG",
        "pack_size": 37.324,
        "unit_price": 30,
        "rate": "10%",
        "pack_name": "Maund",
        "pack_price": 1175,
    }
    # Off by default: the user sees it off and pack fields are ignored.
    assert client.get("/api/settings/fbr", headers=user_headers).json()["pack_pricing"] is False
    resp = client.post("/api/products", json=product, headers=user_headers)
    assert resp.status_code == 201, resp.text
    off = resp.json()
    assert (off["pack_name"], off["pack_price"], off["unit_price"]) == ("", None, 30)

    # Admin enables it for this user only.
    user_id = next(
        u["id"] for u in client.get("/api/admin/users", headers=admin_headers).json()
        if u["email"] == "shop@example.com"
    )
    settings = client.get(f"/api/admin/users/{user_id}/fbr-settings", headers=admin_headers).json()
    assert settings["pack_pricing"] is False
    resp = client.put(
        f"/api/admin/users/{user_id}/fbr-settings",
        json={**settings, "pack_pricing": True},
        headers=admin_headers,
    )
    assert resp.status_code == 200 and resp.json()["pack_pricing"] is True
    # A later admin save that doesn't mention it leaves it on.
    body = {k: v for k, v in resp.json().items() if k != "pack_pricing"}
    resp = client.put(f"/api/admin/users/{user_id}/fbr-settings", json=body, headers=admin_headers)
    assert resp.json()["pack_pricing"] is True

    # Now the pack price is kept and decides the per-KG unit price.
    on = client.put(f"/api/products/{off['id']}", json=product, headers=user_headers).json()
    assert (on["pack_name"], on["pack_price"]) == ("Maund", 1175)
    assert on["unit_price"] == round(1175 / 37.324, 8)  # 31.48108456

    # The factory's own invoice: 40,300 KG = 1,079.73422 maunds x Rs 1,175.
    # The single-invoice form sends quantity in KG plus a unit price that
    # reproduces the exact value; the normal upload pipeline must land on it.
    value = round(1079.73422 * 1175, 2)  # 1,268,687.71
    unit_price = f"{value / 40300:.12f}"
    header = "pos_invoice_no,invoice_date,buyer_name,buyer_province,buyer_registration_type,product_description,hs_code,rate,uom,quantity,unit_price"
    row = f"PACK-1,2026-10-23,Muhammad Shabeer,Sindh,Unregistered,Oil Cake,2306.1000,10%,KG,40300,{unit_price}"
    resp = client.post(
        "/api/uploads", files={"file": ("pack.csv", header + "\n" + row + "\n", "text/csv")},
        headers=user_headers,
    )
    assert resp.status_code == 201, resp.text
    inv = client.get(f"/api/invoices?upload_id={resp.json()['id']}", headers=user_headers).json()[0]
    item = client.get(f"/api/invoices/{inv['id']}", headers=user_headers).json()["items"][0]
    assert item["quantity"] == 40300
    assert item["value_excl_st"] == 1268687.71
    assert item["sales_tax"] == 126868.77

    # Clean up: switch off again, remove the product.
    client.put(
        f"/api/admin/users/{user_id}/fbr-settings",
        json={**settings, "pack_pricing": False},
        headers=admin_headers,
    )
    client.delete(f"/api/products/{off['id']}", headers=user_headers)


def test_pack_columns_on_receipt_only_for_pack_users(user_headers, admin_headers):
    keys = lambda layout: [c["key"] for c in layout["columns"]]
    # Without pack pricing the receipt layout has no pack columns at all.
    layout = client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]
    assert "pack_qty" not in keys(layout) and "pack_price" not in keys(layout)

    user_id = next(
        u["id"] for u in client.get("/api/admin/users", headers=admin_headers).json()
        if u["email"] == "shop@example.com"
    )
    settings = client.get(f"/api/admin/users/{user_id}/fbr-settings", headers=admin_headers).json()
    client.put(f"/api/admin/users/{user_id}/fbr-settings", json={**settings, "pack_pricing": True}, headers=admin_headers)

    # With it: both appear, visible, right after the KG quantity, renameable.
    layout = client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]
    k = keys(layout)
    assert k[k.index("quantity") + 1 : k.index("quantity") + 3] == ["pack_qty", "pack_price"]
    cols = {c["key"]: c for c in layout["columns"]}
    assert cols["pack_qty"]["visible"] and cols["pack_qty"]["label"] == "Weight in Maunds"
    assert cols["pack_price"]["visible"] and cols["pack_price"]["label"] == "Price per Maund"
    renamed = [{**c, "label": "Weight in Bags"} if c["key"] == "pack_qty" else c for c in layout["columns"]]
    saved = client.put("/api/settings/invoice-layout", json={**layout, "columns": renamed}, headers=user_headers).json()["layout"]
    assert next(c for c in saved["columns"] if c["key"] == "pack_qty")["label"] == "Weight in Bags"

    # The single-invoice form's row for a pack-priced line keeps the pack data.
    head = "pos_invoice_no,invoice_date,buyer_name,buyer_province,product_description,hs_code,rate,uom,quantity,unit_price"
    value = round(1079.73422 * 1175, 2)
    pack_csv = (head + ",pack_qty,pack_price,pack_name\n"
                f"PK-2,2026-10-23,Shabeer,Sindh,Oil Cake,2306.1000,10%,KG,40300,{value / 40300:.12f},1079.73422,1175,Maund\n")
    up = client.post("/api/uploads", files={"file": ("p.csv", pack_csv, "text/csv")}, headers=user_headers).json()
    inv = client.get(f"/api/invoices?upload_id={up['id']}", headers=user_headers).json()[0]
    item = client.get(f"/api/invoices/{inv['id']}", headers=user_headers).json()["items"][0]
    assert (item["pack_qty"], item["pack_price"], item["pack_name"]) == (1079.73422, 1175, "Maund")
    assert item["value_excl_st"] == 1268687.71

    # A normal row with the pack columns present but blank == the same row
    # without them (what every other line / every existing file looks like).
    def upload_items(csv_text, name):
        r = client.post("/api/uploads", files={"file": (name, csv_text, "text/csv")}, headers=user_headers).json()
        i = client.get(f"/api/invoices?upload_id={r['id']}", headers=user_headers).json()[0]
        return client.get(f"/api/invoices/{i['id']}", headers=user_headers).json()["items"]
    plain = upload_items(head + "\nPL-1,2026-10-23,Walk-in,Sindh,Laptop,8471.3010,18%,Numbers,2,150000\n", "plain.csv")
    blank = upload_items(head + ",pack_qty,pack_price,pack_name\nPL-2,2026-10-23,Walk-in,Sindh,Laptop,8471.3010,18%,Numbers,2,150000,,,\n", "blank.csv")
    assert plain == blank
    assert plain[0]["pack_qty"] is None and plain[0]["pack_price"] is None and plain[0]["pack_name"] == ""

    # Switch off again: the pack columns disappear from the layout.
    client.put(f"/api/admin/users/{user_id}/fbr-settings", json={**settings, "pack_pricing": False}, headers=admin_headers)
    layout = client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]
    assert "pack_qty" not in keys(layout)
    client.put("/api/settings/invoice-layout", json={}, headers=user_headers)


def test_buyer_strn_is_optional_and_receipt_only(user_headers):
    head = "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,buyer_registration_type,product_description,hs_code,rate,uom,quantity,unit_price"
    row = "STRN-1,2026-10-26,0698347,N.P. Cotton Mills,Sindh,Registered,Cotton Lint,5201.0090,18%,KG,100,490"

    def upload(csv_text, name):
        r = client.post("/api/uploads", files={"file": (name, csv_text, "text/csv")}, headers=user_headers).json()
        i = client.get(f"/api/invoices?upload_id={r['id']}", headers=user_headers).json()[0]
        return client.get(f"/api/invoices/{i['id']}", headers=user_headers).json()

    # From the single-invoice form (pack pricing users): kept for the receipt.
    with_strn = upload(f"{head},buyer_strn\n{row},1200520501673\n", "strn.csv")
    assert with_strn["buyer_strn"] == "1200520501673"
    # Never sent to FBR.
    assert "1200520501673" not in json.dumps(with_strn["payload"])

    # Every existing file has no such column: empty, and the invoice is the
    # same as one with the column present but blank.
    without = upload(f"{head}\n{row.replace('STRN-1', 'STRN-2')}\n", "plain.csv")
    blank = upload(f"{head},buyer_strn\n{row.replace('STRN-1', 'STRN-3')},\n", "blank.csv")
    assert without["buyer_strn"] == blank["buyer_strn"] == ""
    strip = lambda d: {k: v for k, v in d.items() if k not in ("id", "pos_invoice_no", "upload_id", "fbr_invoice_number", "payload", "fbr_response", "qr", "fbr_dated")}
    assert strip(without) == strip(blank)
    assert without["payload"]["items"] == with_strn["payload"]["items"]


def test_buyer_strn_print_toggle_only_for_pack_users(user_headers, admin_headers):
    def settings():
        return client.get("/api/settings/invoice-layout", headers=user_headers).json()
    header_keys = lambda d: [h["key"] for h in d["catalog"]["header_fields"]]
    # Without pack pricing: no Buyer STRN toggle, header unchanged.
    off = settings()
    assert "buyer_strn" not in header_keys(off) and "buyer_strn" not in off["layout"]["header"]

    user_id = next(u["id"] for u in client.get("/api/admin/users", headers=admin_headers).json() if u["email"] == "shop@example.com")
    fbr = client.get(f"/api/admin/users/{user_id}/fbr-settings", headers=admin_headers).json()
    client.put(f"/api/admin/users/{user_id}/fbr-settings", json={**fbr, "pack_pricing": True}, headers=admin_headers)

    # With it: the toggle is offered, ticked by default, and can be unticked.
    on = settings()
    assert "buyer_strn" in header_keys(on) and on["layout"]["header"]["buyer_strn"] is True
    saved = client.put("/api/settings/invoice-layout",
                       json={**on["layout"], "header": {**on["layout"]["header"], "buyer_strn": False}},
                       headers=user_headers).json()
    assert saved["layout"]["header"]["buyer_strn"] is False

    client.put(f"/api/admin/users/{user_id}/fbr-settings", json={**fbr, "pack_pricing": False}, headers=admin_headers)
    assert "buyer_strn" not in settings()["layout"]["header"]
    client.put("/api/settings/invoice-layout", json={}, headers=user_headers)


def test_totals_adjustment_rows_in_settings(user_headers):
    def settings():
        return client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]

    before = settings()
    # Nothing changes until a user adds a row.
    assert not any(t.get("adjustment") for t in before["totals"])
    totals = before["totals"]
    rows = totals[:-1] + [
        {"key": "adj:inc1", "label": "Income Tax", "sign": "subtract", "kind": "pct", "value": 1, "visible": False},
        {"key": "adj:frt1", "label": "Freight", "sign": "add", "kind": "pkr", "value": "250"},
    ] + totals[-1:]
    saved = client.put("/api/settings/invoice-layout", json={**before, "totals": rows}, headers=user_headers)
    assert saved.status_code == 200, saved.text
    keys = [t["key"] for t in settings()["totals"]]
    # Kept where placed: before the always-last inclusive total.
    assert keys[-3:] == ["adj:inc1", "adj:frt1", "total_incl"] and keys[0] == "total_excl"
    inc = next(t for t in settings()["totals"] if t["key"] == "adj:inc1")
    assert inc["visible"] is True and inc["value"] == 1 and inc["sign"] == "subtract" and inc["kind"] == "pct"
    assert next(t for t in settings()["totals"] if t["key"] == "adj:frt1")["value"] == 250

    # Moving one up keeps the new order.
    moved = settings()["totals"]
    i = [t["key"] for t in moved].index("adj:inc1")
    moved[1], moved[i] = moved[i], moved[1]
    client.put("/api/settings/invoice-layout", json={**settings(), "totals": moved}, headers=user_headers)
    assert [t["key"] for t in settings()["totals"]][1] == "adj:inc1"

    # Bad rows are refused when saving.
    for bad in (
        {"key": "adj:x1", "label": "", "sign": "add", "kind": "pkr", "value": 1},
        {"key": "adj:x1", "label": "A", "sign": "times", "kind": "pkr", "value": 1},
        {"key": "adj:x1", "label": "A", "sign": "add", "kind": "pct", "value": 150},
        {"key": "adj:x1", "label": "A", "sign": "add", "kind": "pkr", "value": -5},
    ):
        r = client.put("/api/settings/invoice-layout", json={**before, "totals": totals[:-1] + [bad] + totals[-1:]}, headers=user_headers)
        assert r.status_code == 400, bad

    client.put("/api/settings/invoice-layout", json={}, headers=user_headers)
    assert not any(t.get("adjustment") for t in settings()["totals"])


def test_receipt_adjustments_only_from_single_invoice(user_headers):
    head = "pos_invoice_no,invoice_date,buyer_ntn_cnic,buyer_name,buyer_province,buyer_registration_type,product_description,hs_code,rate,uom,quantity,unit_price"
    row = "ADJ-1,2026-10-27,0698347,N.P. Cotton Mills,Sindh,Registered,Cotton Lint,5201.0090,18%,KG,100,490"

    def upload(csv_text, name):
        r = client.post("/api/uploads", files={"file": (name, csv_text, "text/csv")}, headers=user_headers).json()
        i = client.get(f"/api/invoices?upload_id={r['id']}", headers=user_headers).json()[0]
        return client.get(f"/api/invoices/{i['id']}", headers=user_headers).json()

    adj = json.dumps([
        {"key": "adj:inc1", "label": "Income Tax", "sign": "subtract", "kind": "pct", "value": "1"},
        {"key": "adj:frt1", "label": "Freight", "sign": "add", "kind": "pkr", "value": 250},
        {"key": "bad", "label": "Nope", "sign": "add", "kind": "pkr", "value": 1},
    ])
    cell = '"' + adj.replace('"', '""') + '"'
    with_adj = upload(f"{head},receipt_adjustments\n{row},{cell}\n", "adj.csv")
    assert with_adj["adjustments"] == [
        {"key": "adj:inc1", "label": "Income Tax", "sign": "subtract", "kind": "pct", "value": 1.0},
        {"key": "adj:frt1", "label": "Freight", "sign": "add", "kind": "pkr", "value": 250.0},
    ]
    # Never sent to FBR.
    assert "Freight" not in json.dumps(with_adj["payload"])

    # Files without the column (every upload) are exactly as before.
    without = upload(f"{head}\n{row.replace('ADJ-1', 'ADJ-2')}\n", "plain.csv")
    junk = upload(f"{head},receipt_adjustments\n{row.replace('ADJ-1', 'ADJ-3')},not json\n", "junk.csv")
    assert without["adjustments"] == junk["adjustments"] == []
    assert without["payload"]["items"] == with_adj["payload"]["items"]


def test_customers_crud_and_soft_delete(user_headers, admin_headers):
    body = {"name": "  N.P. Cotton Mills ", "ntn_cnic": "0698347", "registration_type": "Registered",
            "province": "Sindh", "address": "Karachi", "strn": "1200520501673"}
    r = client.post("/api/customers", json=body, headers=user_headers)
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["name"] == "N.P. Cotton Mills" and c["registration_type"] == "Registered"
    cid = c["id"]

    # Minimal: just a name.
    walk = client.post("/api/customers", json={"name": "Ahmed Traders"}, headers=user_headers).json()
    assert walk["registration_type"] == "Unregistered" and walk["ntn_cnic"] == ""
    names = [x["name"] for x in client.get("/api/customers", headers=user_headers).json()]
    assert names == ["Ahmed Traders", "N.P. Cotton Mills"]

    # Validation.
    assert client.post("/api/customers", json={"name": " "}, headers=user_headers).status_code == 422
    assert client.post("/api/customers", json={"name": "X", "registration_type": "Other"}, headers=user_headers).status_code == 422

    # Update.
    r = client.put(f"/api/customers/{cid}", json={**body, "address": "Site Area"}, headers=user_headers)
    assert r.json()["address"] == "Site Area"

    # Other users can't see or touch them.
    other = client.post("/api/admin/users", json={"email": "cust-other@example.com", "full_name": "O", "password": "Password123!"}, headers=admin_headers)
    if other.status_code in (200, 201):
        tok = client.post("/api/auth/login", json={"email": "cust-other@example.com", "password": "Password123!"}).json().get("access_token")
        if tok:
            h = {"Authorization": f"Bearer {tok}"}
            assert client.get("/api/customers", headers=h).json() == []
            assert client.delete(f"/api/customers/{cid}", headers=h).status_code in (403, 404)

    # Soft delete.
    assert client.delete(f"/api/customers/{cid}", headers=user_headers).status_code == 200
    assert [x["name"] for x in client.get("/api/customers", headers=user_headers).json()] == ["Ahmed Traders"]
    assert client.put(f"/api/customers/{cid}", json=body, headers=user_headers).status_code == 404
    client.delete(f"/api/customers/{walk['id']}", headers=user_headers)


def test_customer_registration_type_lookup(user_headers, admin_headers, monkeypatch):
    import httpx as _httpx
    from app.fbr import client as fbr_client

    url = "/api/customers/registration-type?number="
    # Not a valid NTN / CNIC: not checked.
    assert client.get(url + "12", headers=user_headers).json() == {"registration_type": None}

    user_id = next(u["id"] for u in client.get("/api/admin/users", headers=admin_headers).json() if u["email"] == "shop@example.com")
    fbr = client.get(f"/api/admin/users/{user_id}/fbr-settings", headers=admin_headers).json()
    client.put(f"/api/admin/users/{user_id}/fbr-settings",
               json={**fbr, "sandbox_token": "good-test", "production_token": "bad-live"}, headers=admin_headers)

    calls = []

    def fake_post(u, headers=None, json=None, timeout=None):
        calls.append(headers["Authorization"])
        req = _httpx.Request("POST", u)
        if headers["Authorization"] == "Bearer bad-live":
            return _httpx.Response(401, request=req, text="Unauthorized")
        kind = "Registered" if json["Registration_No"] == "4120144015589" else "unregistered"
        return _httpx.Response(200, request=req, json={"statuscode": "00", "REGISTRATION_NO": json["Registration_No"], "REGISTRATION_TYPE": kind})

    monkeypatch.setattr(fbr_client.httpx, "post", fake_post)
    # Live token rejected -> falls back to the test token.
    assert client.get(url + "41201-4401558-9", headers=user_headers).json() == {"registration_type": "Registered"}
    assert calls == ["Bearer bad-live", "Bearer good-test"]
    assert client.get(url + "1234567", headers=user_headers).json() == {"registration_type": "Unregistered"}

    # FBR unreachable: not checked, no error.
    def down(*a, **k):
        raise _httpx.ConnectError("down")
    monkeypatch.setattr(fbr_client.httpx, "post", down)
    assert client.get(url + "1234567", headers=user_headers).json() == {"registration_type": None}

    client.put(f"/api/admin/users/{user_id}/fbr-settings", json={**fbr, "sandbox_token": "", "production_token": ""}, headers=admin_headers)


def test_customers_same_ntn_cnic_allowed(user_headers):
    # One buyer (one NTN / CNIC) can trade under several company names and
    # STRNs; each is saved as its own customer.
    a = client.post("/api/customers", json={"name": "A", "ntn_cnic": "4120144015589", "strn": "111"}, headers=user_headers)
    b = client.post("/api/customers", json={"name": "B", "ntn_cnic": "4120144015589", "strn": "222"}, headers=user_headers)
    assert a.status_code == b.status_code == 201
    # Numbers only: dashes or spaces are refused.
    for bad in ("41201-4401558-9", "4120 144015589", "abc"):
        assert client.post("/api/customers", json={"name": "D", "ntn_cnic": bad}, headers=user_headers).status_code == 422
    c = client.post("/api/customers", json={"name": "C", "ntn_cnic": "1234567"}, headers=user_headers).json()
    assert client.put(f"/api/customers/{c['id']}", json={"name": "C", "ntn_cnic": "4120144015589"}, headers=user_headers).status_code == 200
    for x in client.get("/api/customers", headers=user_headers).json():
        client.delete(f"/api/customers/{x['id']}", headers=user_headers)


# ── Product-grid uploads (Date / Invoice No / Buyer Name + product columns) ──


def _xlsx(rows):
    import io as _io

    import openpyxl as _openpyxl

    wb = _openpyxl.Workbook()
    for r in rows:
        wb.active.append(r)
    buf = _io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _grid_account(admin_headers, email, **fbr):
    h, uid = _make_account(admin_headers, email, **fbr)

    def prod(**b):
        body = {"hs_code": "2402.2000", "uom": "Numbers, pieces, units", "rate": "18%", **b}
        return client.post("/api/products", json=body, headers=h).json()

    capstan = prod(description="CAPSTAN  FILTER 20 HL", pack_size=10, unit_price=100)
    gold = prod(description="GOLD LEAF 20HL", pack_size=1, unit_price=500, sales_tax=95, discount=10)
    prod(description="VELO MIX 10 MG", pack_size=1, unit_price=50)
    akram = client.post("/api/customers", json={
        "name": "AKRAM HYD NAWABSHAH", "ntn_cnic": "1234567", "registration_type": "Registered",
        "province": "Sindh", "address": "Nawabshah"}, headers=h).json()
    client.post("/api/customers", json={"name": "A-ONE"}, headers=h)
    return h, capstan, gold, akram


def test_grid_upload_end_to_end(admin_headers):
    h, capstan, gold, akram = _grid_account(admin_headers, "grid1@example.com")
    raw = _xlsx([
        ["Filer"],  # title row above the headings: ignored
        ["Date", "Invoice No", "Buyer Name", "capstan filter 20 hl", None, "GOLD LEAF 20HL", "Total"],
        [None, None, None, "Pack", None, "Pack", "Pack"],  # sub-heading: ignored
        [datetime(2026, 11, 1), "WS-1", "Akram Hyd  Nawabshah", 2.5, None, 3, 999],
        ["01/11/2026", 102, "A-ONE", 0, None, 1, 1],
        ["01/11/2026", "WS-3", "A-ONE", 0, None, None, 0],  # nothing sold: skipped
        [None, None, "Grand Total", 2.5, None, 4, 1000],
    ])
    files = {"file": ("WholeSaler.xlsx", raw, XLSX)}
    check = client.post("/api/uploads/check", files=files, headers=h).json()
    assert check["format"] == "grid" and check["ok"], check
    assert check["summary"] == {"invoices": 2, "lines": 3, "buyers": 2, "products": 2,
                                "packs": 6.5, "date_from": "2026-11-01", "date_to": "2026-11-01"}

    up = client.post("/api/uploads", files=files, headers=h).json()
    assert up["status"] == "completed", up
    assert up["invoices_created"] == 2 and up["total_rows"] == 3
    invoices = {i["pos_invoice_no"]: i for i in client.get("/api/invoices", headers=h).json()}
    assert set(invoices) == {"WS-1", "102"}
    d = client.get(f"/api/invoices/{invoices['WS-1']['id']}", headers=h).json()
    p = d["payload"]
    # Buyer from the saved customer.
    assert p["buyerNTNCNIC"] == "1234567" and p["buyerBusinessName"] == "AKRAM HYD NAWABSHAH"
    assert p["buyerRegistrationType"] == "Registered" and p["buyerProvince"] == "Sindh"
    items = {i["productDescription"]: i for i in p["items"]}
    # 2.5 packs × 10 per pack = 25 units × 100 = 2,500; tax auto 18%.
    cap = items["CAPSTAN  FILTER 20 HL"]
    assert cap["quantity"] == 25 and cap["valueSalesExcludingST"] == 2500 and cap["salesTaxApplicable"] == 450
    # Saved per-pack amounts × packs (3): sales tax 285, discount 30.
    gl = items["GOLD LEAF 20HL"]
    assert gl["quantity"] == 3 and gl["valueSalesExcludingST"] == 1500
    assert gl["salesTaxApplicable"] == 285 and gl["discount"] == 30
    # A buyer saved without a number: same defaults as a normal upload.
    d2 = client.get(f"/api/invoices/{invoices['102']['id']}", headers=h).json()
    assert d2["payload"]["buyerBusinessName"] == "A-ONE"
    assert d2["payload"]["buyerRegistrationType"] == "Unregistered"


def test_grid_upload_lists_every_problem_and_creates_nothing(admin_headers):
    h, *_ = _grid_account(admin_headers, "grid2@example.com")
    raw = _xlsx([
        ["Date", "Invoice No", "Buyer Name", "CAPSTAN FILTER 20 HL", "GOLDLEAF 20HL", "VELO MINT"],
        ["2026-11-01", "A1", "ARSLAN HYDERABAD", 1, 1, None],
        ["2026-11-01", "A1", "A-ONE", 1, None, None],
        ["31/31/2026", "A3", "arslan hyderabad", "two", None, None],
        ["2026-11-01", None, "A-ONE", 1, None, None],
    ])
    files = {"file": ("bad.xlsx", raw, XLSX)}
    check = client.post("/api/uploads/check", files=files, headers=h).json()
    assert check["format"] == "grid" and not check["ok"]
    e = check["errors"]
    assert len(e["products"]) == 2
    assert 'Column E: "GOLDLEAF 20HL" is not a saved product' in e["products"][0]
    assert 'Column F: "VELO MINT"' in e["products"][1]
    assert e["buyers"] == ['Rows 2, 4: "ARSLAN HYDERABAD" is not a saved customer. Check the spelling, '
                           "or add them on the Customers page."]
    other = " | ".join(e["other"])
    assert 'Rows 2 and 3: invoice number "A1" is used twice' in other
    assert '"31/31/2026" is not a date' in other
    assert '"two" is not a number of packs' in other
    assert "Row 5: Invoice No is missing." in other

    up = client.post("/api/uploads", files=files, headers=h).json()
    assert up["status"] == "failed" and up["invoices_created"] == 0
    assert up["error"].startswith("This file wasn't uploaded. Nothing was sent to FBR.")
    assert "GOLDLEAF 20HL" in up["error"] and "ARSLAN HYDERABAD" in up["error"]
    assert client.get("/api/invoices", headers=h).json() == []


def test_grid_check_leaves_normal_files_alone(user_headers):
    # A normal file: the check says "standard" and the upload is unchanged.
    for name, body in (("sales.csv", _ENV_CSV), ("bad.csv", "foo,bar\n1,2\n"),
                       ("half.csv", "buyer_name,invoice no,date\nX,1,2026-11-01\n")):
        r = client.post("/api/uploads/check", files={"file": (name, body, "text/csv")}, headers=user_headers)
        assert r.json() == {"format": "standard"}, name
    up = client.post("/api/uploads", files={"file": ("bad.csv", "foo,bar\n1,2\n", "text/csv")},
                     headers=user_headers).json()
    assert up["status"] == "failed" and up["error"].startswith("Missing required columns")
    # Grid-looking headings next to the normal format's columns: still normal.
    mixed = "Date,Invoice No,Buyer Name,pos_invoice_no\n2026-11-01,1,X,1\n"
    r = client.post("/api/uploads/check", files={"file": ("m.csv", mixed, "text/csv")}, headers=user_headers)
    assert r.json() == {"format": "standard"}
    # Excel in the normal format.
    rows = [
        ["pos_invoice_no", "invoice_date", "product_description", "hs_code", "quantity", "unit_price"],
        ["P1", "2026-11-01", "W", "0101.2100", 1, 10],
    ]
    r = client.post("/api/uploads/check", files={"file": ("n.xlsx", _xlsx(rows), XLSX)}, headers=user_headers)
    assert r.json() == {"format": "standard"}


def test_grid_csv_and_pack_pricing(admin_headers):
    h, *_ = _grid_account(admin_headers, "grid3@example.com", pack_pricing=True)
    client.post("/api/products", json={
        "description": "Wheat Bran", "hs_code": "2302.3000", "uom": "KG", "rate": "18%",
        "pack_size": 37.324, "unit_price": 1, "pack_name": "Maund", "pack_price": 1175}, headers=h)
    client.post("/api/customers", json={"name": "Mill One", "strn": "1200520501673"}, headers=h)
    csv_body = "Date,Invoice No,Buyer Name,Wheat Bran\n2026-11-01,M-1,Mill One,1079.73422\n"
    files = {"file": ("bran.csv", csv_body, "text/csv")}
    assert client.post("/api/uploads/check", files=files, headers=h).json()["ok"]
    up = client.post("/api/uploads", files=files, headers=h).json()
    assert up["status"] == "completed", up
    inv = client.get("/api/invoices", headers=h).json()[0]
    d = client.get(f"/api/invoices/{inv['id']}", headers=h).json()
    item = d["payload"]["items"][0]
    # Same as the single-invoice form: KG to FBR, value = packs × price per pack.
    assert item["quantity"] == 40300.0
    assert item["valueSalesExcludingST"] == round(1079.73422 * 1175, 2)
    line = d["items"][0]
    assert line["pack_qty"] == 1079.73422 and line["pack_price"] == 1175 and line["pack_name"] == "Maund"
    assert d["buyer_strn"] == "1200520501673"


def test_grid_packs_slash_discount(admin_headers):
    h, capstan, gold, _ = _grid_account(admin_headers, "grid6@example.com")
    raw = _xlsx([
        ["Date", "Invoice No", "Buyer Name", "Gold Leaf 20HL / discount", "CAPSTAN  FILTER 20 HL"],
        ["2026-11-01", "D-1", "A-ONE", "3/1,250", "1"],   # typed discount replaces 10 x 3
        ["2026-11-01", "D-2", "A-ONE", "2 / 0", "2"],     # 0 = no discount
        ["2026-11-01", "D-3", "A-ONE", None, 1],          # plain column: saved discount (none)
    ])
    files = {"file": ("disc.xlsx", raw, XLSX)}
    check = client.post("/api/uploads/check", files=files, headers=h).json()
    assert check["format"] == "grid" and check["ok"], check
    assert check["summary"]["lines"] == 5 and check["summary"]["packs"] == 9
    up = client.post("/api/uploads", files=files, headers=h).json()
    assert up["status"] == "completed", up

    def items(no):
        inv = next(i for i in client.get("/api/invoices", headers=h).json() if i["pos_invoice_no"] == no)
        d = client.get(f"/api/invoices/{inv['id']}", headers=h).json()
        return {i["productDescription"]: i for i in d["payload"]["items"]}

    assert items("D-1")["GOLD LEAF 20HL"]["discount"] == 1250
    assert items("D-1")["GOLD LEAF 20HL"]["quantity"] == 3
    assert items("D-1")["CAPSTAN  FILTER 20 HL"]["quantity"] == 10
    assert items("D-2")["GOLD LEAF 20HL"]["discount"] == 0
    # The saved product keeps its own discount.
    saved = {p["id"]: p for p in client.get("/api/products", headers=h).json()}
    assert saved[gold["id"]]["discount"] == 10


def test_grid_packs_slash_discount_problems(admin_headers):
    h, *_ = _grid_account(admin_headers, "grid7@example.com")
    raw = _xlsx([
        ["Date", "Invoice No", "Buyer Name", "GOLD LEAF 20HL/Discount", "Capstan filter 20 hl",
         "CAPSTAN FILTER 20 HL / Discount"],
        ["2026-11-01", "E-1", "A-ONE", "1/ten", None, None],
        ["2026-11-01", "E-2", "A-ONE", "1/-5", None, None],
        ["2026-11-01", "E-3", "A-ONE", "0/20", None, None],
        ["2026-11-01", "E-4", "A-ONE", "x/20", None, None],
        ["2026-11-01", "E-5", "A-ONE", datetime(2026, 5, 10), None, None],  # Excel made 10/5 a date
        ["2026-11-01", "E-6", "A-ONE", "1/2/3", None, None],
        ["2026-11-01", "E-7", "A-ONE", "5", None, None],     # discount column needs packs/discount
        ["2026-11-01", "E-8", "A-ONE", "5/", "3/100", None],  # plain column: packs only
    ])
    check = client.post("/api/uploads/check", files={"file": ("e.xlsx", raw, XLSX)}, headers=h).json()
    assert check["format"] == "grid" and not check["ok"]
    other = " | ".join(check["errors"]["other"])
    assert 'Columns E and F are both "CAPSTAN FILTER 20 HL / Discount"' in other
    assert 'Row 2, column D (GOLD LEAF 20HL): "1/ten" is not packs/discount: the discount is not' in other
    assert '"1/-5" is not packs/discount: the discount is not an amount in Rs.' in other
    assert '"0/20" has a discount but no packs.' in other
    assert '"x/20" is not packs/discount: the packs are not a number.' in other
    assert '"2026-05-10" looks like a date.' in other
    assert '"1/2/3" is not packs/discount.' in other
    assert 'Row 8, column D (GOLD LEAF 20HL): "5" is not packs/discount. Type both, like 10/500' in other
    assert 'Row 9, column D (GOLD LEAF 20HL): "5/" is not packs/discount.' in other
    assert ('Row 9, column E (CAPSTAN  FILTER 20 HL): "3/100" is not a number of packs. '
            'To give a discount, name the column') in other
    assert check["errors"]["products"] == []


def test_grid_template_download(admin_headers):
    import io as _io

    import openpyxl as _openpyxl

    h, capstan, gold, _ = _grid_account(admin_headers, "grid4@example.com")
    r = client.get(f"/api/uploads/grid-template?products={gold['id']},{capstan['id']}&customers=true", headers=h)
    assert r.status_code == 200
    ws = _openpyxl.load_workbook(_io.BytesIO(r.content)).active
    assert [c.value for c in ws[1]] == ["Date", "Invoice No", "Buyer Name", "GOLD LEAF 20HL", "CAPSTAN  FILTER 20 HL"]
    assert ws.cell(2, 4).number_format == "@"  # so Excel keeps 10/500 as typed
    r2 = client.get(f"/api/uploads/grid-template?products={gold['id']},{capstan['id']}&discount=true", headers=h)
    ws2 = _openpyxl.load_workbook(_io.BytesIO(r2.content)).active
    assert [c.value for c in ws2[1]][3:] == ["GOLD LEAF 20HL/Discount", "CAPSTAN  FILTER 20 HL/Discount"]
    assert [ws.cell(n, 3).value for n in (2, 3)] == ["A-ONE", "AKRAM HYD NAWABSHAH"]
    # The untouched template is a valid grid with nothing entered.
    check = client.post("/api/uploads/check", files={"file": ("t.xlsx", r.content, XLSX)}, headers=h).json()
    assert check["format"] == "grid" and not check["ok"]
    assert check["errors"]["other"] == ["The file has no packs entered. Enter at least one pack to make an invoice."]
    # Another user's products can't be used.
    other, *_ = _grid_account(admin_headers, "grid5@example.com")
    assert client.get(f"/api/uploads/grid-template?products={gold['id']}", headers=other).status_code == 400


def test_customer_names_can_repeat(user_headers):
    a = client.post("/api/customers", json={"name": "Rehman Bhai Karachi"}, headers=user_headers).json()
    r = client.post("/api/customers", json={"name": "  rehman  bhai KARACHI "}, headers=user_headers)
    assert r.status_code == 201, r.text
    client.delete(f"/api/customers/{r.json()['id']}", headers=user_headers)
    # Editing keeps its own name; deleting frees it.
    assert client.put(f"/api/customers/{a['id']}", json={"name": "Rehman Bhai Karachi", "address": "X"},
                      headers=user_headers).status_code == 200
    client.delete(f"/api/customers/{a['id']}", headers=user_headers)
    b = client.post("/api/customers", json={"name": "Rehman Bhai Karachi"}, headers=user_headers)
    assert b.status_code == 201
    client.delete(f"/api/customers/{b.json()['id']}", headers=user_headers)


# ── Bulk customer import (Customers page) ──


def test_customer_template_download(admin_headers):
    import io as _io

    import openpyxl as _openpyxl

    h, _ = _make_account(admin_headers, "custtpl1@example.com")
    r = client.get("/api/customers/template", headers=h)
    assert r.status_code == 200
    wb = _openpyxl.load_workbook(_io.BytesIO(r.content))
    assert [c.value for c in wb["Customers"][1]] == ["Buyer Name", "NTN / CNIC", "Registration Type", "Province", "Address"]
    assert "How to fill" in wb.sheetnames
    # Pack pricing users also get STRN.
    h2, _ = _make_account(admin_headers, "custtpl2@example.com", pack_pricing=True)
    wb2 = _openpyxl.load_workbook(_io.BytesIO(client.get("/api/customers/template", headers=h2).content))
    assert wb2["Customers"]["F1"].value == "STRN"
    # The empty template is checked as "no customers", not crashed on.
    r = client.post("/api/customers/import/check", files={"file": ("t.xlsx", client.get("/api/customers/template", headers=h).content, XLSX)}, headers=h).json()
    assert not r["ok"] and r["errors"] == ["The file has no customers. Fill in at least one Buyer Name."]


def test_customer_import_saves_all_rows(admin_headers):
    h, _ = _make_account(admin_headers, "custimp1@example.com")
    raw = _xlsx([
        ["Buyer Name", "NTN / CNIC", "Registration Type", "Province", "Address"],
        ["AKRAM HYD NAWABSHAH", "41201-4401558-9", "registered", "sindh", "Nawabshah"],
        ["A-ONE", None, None, "KPK", None],
        [None, None, None, None, None],  # blank rows are skipped
        ["  Heera   Laal ", 788762, "Unregistered", "Islamabad", "  Main  Road "],
    ])
    files = {"file": ("list.xlsx", raw, XLSX)}
    check = client.post("/api/customers/import/check", files=files, headers=h).json()
    assert check["ok"], check
    assert check["summary"] == {"customers": 3, "registered": 1, "unregistered": 2}
    assert client.get("/api/customers", headers=h).json() == []  # the check saves nothing
    r = client.post("/api/customers/import", files=files, headers=h).json()
    assert r["created"] == 3
    got = {c["name"]: c for c in client.get("/api/customers", headers=h).json()}
    assert got["AKRAM HYD NAWABSHAH"]["ntn_cnic"] == "4120144015589"  # dashes removed
    assert got["AKRAM HYD NAWABSHAH"]["registration_type"] == "Registered"
    assert got["AKRAM HYD NAWABSHAH"]["province"] == "Sindh"
    assert got["A-ONE"]["province"] == "Khyber Pakhtunkhwa" and got["A-ONE"]["registration_type"] == "Unregistered"
    assert got["Heera Laal"]["province"] == "Capital Territory" and got["Heera Laal"]["address"] == "Main Road"
    # CSV works too; names already saved can be added again.
    csv_body = "Buyer Name,NTN / CNIC\nA-ONE,\nNew Buyer,\n"
    r = client.post("/api/customers/import", files={"file": ("c.csv", csv_body, "text/csv")}, headers=h).json()
    assert r["created"] == 2 and not r["errors"]
    assert len(client.get("/api/customers", headers=h).json()) == 5


def test_customer_import_lists_every_problem_and_saves_nothing(admin_headers):
    h, _ = _make_account(admin_headers, "custimp2@example.com")
    client.post("/api/customers", json={"name": "Saved One", "ntn_cnic": "1234567", "registration_type": "Registered"}, headers=h)
    raw = _xlsx([
        ["Buyer Name", "NTN / CNIC", "Registration Type", "Province"],
        ["Good Buyer", None, None, None],
        [None, "999", "Registered", None],
        ["Twice", None, None, None],
        ["twice", None, None, None],
        ["Num Clash", "1234567", "Registered", None],
        ["Letters", "12AB", "Registered", None],
        ["No Type", "7777777", None, None],
        ["Bad Type", None, "Filer", None],
        ["Bad Province", None, None, "Karachi"],
    ])
    r = client.post("/api/customers/import", files={"file": ("bad.xlsx", raw, XLSX)}, headers=h).json()
    assert r["created"] == 0 and not r["ok"]
    e = " | ".join(r["errors"])
    assert "Row 3: Buyer Name is missing." in e
    # Repeated names and numbers are allowed.
    assert "listed twice" not in e and "already saved" not in e
    assert 'Row 7: NTN / CNIC "12AB" must be numbers only.' in e
    assert "Row 8: Registration Type is needed when an NTN / CNIC is given" in e
    assert 'Row 9: Registration Type "Filer" must be Registered or Unregistered.' in e
    assert 'Row 10: Province "Karachi" is not a province.' in e
    assert "Good Buyer" not in e
    assert [c["name"] for c in client.get("/api/customers", headers=h).json()] == ["Saved One"]
    # Wrong headings / file type.
    r = client.post("/api/customers/import/check", files={"file": ("x.csv", "foo,bar\n1,2\n", "text/csv")}, headers=h).json()
    assert r["errors"] == ['The first row must have a "Buyer Name" heading. Download the template for the right format.']
    assert client.post("/api/customers/import/check", files={"file": ("x.txt", "a", "text/plain")}, headers=h).status_code == 400


# ---------------------------------------------------------------------------
# Subscription plans
# ---------------------------------------------------------------------------


def _activate(email, temp):
    login = client.post("/api/auth/login", json={"email": email, "password": temp})
    th = {"Authorization": f"Bearer {login.json()['token']}"}
    done = client.post(
        "/api/auth/set-password",
        json={"new_password": SHOP_REAL_PASSWORD, "confirm_password": SHOP_REAL_PASSWORD},
        headers=th,
    )
    assert done.status_code == 200, done.text
    return {"Authorization": f"Bearer {done.json()['token']}"}, done.json()


def test_plan_dates_chain_and_month_ends():
    from app.models import PlanEntry, User
    from app.services.plans import add_months, chain, status_of

    assert add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert add_months(date(2026, 11, 30), 3) == date(2027, 2, 28)
    # Counted from the start, so the 31st comes back after a short month.
    start = date(2027, 1, 31)
    two = [PlanEntry(kind="initial", months=1), PlanEntry(kind="renewal", months=1)]
    assert chain(start, two)[-1][2] == date(2027, 3, 31)

    # The user's example: due 15 Nov, 15-day extension -> 30 Nov, then a
    # 1-month renewal carries on from there -> 30 Dec.
    start = date(2026, 10, 15)
    entries = [
        PlanEntry(kind="initial", months=1, days=0),
        PlanEntry(kind="extension", months=0, days=15),
        PlanEntry(kind="renewal", months=1, days=0),
    ]
    periods = [(f, t) for _, f, t in chain(start, entries)]
    assert periods == [
        (date(2026, 10, 15), date(2026, 11, 15)),
        (date(2026, 11, 15), date(2026, 11, 30)),
        (date(2026, 11, 30), date(2026, 12, 30)),
    ]

    u = User(role="user", plan_start=start)
    assert status_of(u, entries, date(2026, 12, 23))["status"] == "expiring"
    assert status_of(u, entries, date(2026, 12, 1))["status"] == "active"
    # Blocked from the end date itself.
    assert status_of(u, entries, date(2026, 12, 30))["status"] == "expired"
    assert status_of(u, [], date(2026, 12, 30))["status"] == "none"
    assert status_of(User(role="admin", plan_start=start), entries)["status"] == "none"


def test_plan_full_lifecycle(admin_headers):
    from app.services.plans import add_months, today_pk

    today = today_pk()
    start = add_months(today, -3)
    resp = client.post(
        "/api/admin/users",
        json={
            "email": "planned@example.com",
            "full_name": "Planned Shop",
            "start_date": start.isoformat(),
            "plan_months": 1,
            "initial_fee": 25000,
            "admin_note": "45000 yearly, next year 20000",
        },
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    uid = created["id"]
    assert created["created_at"].startswith(start.isoformat())
    assert created["plan"]["status"] == "expired"
    assert created["plan"]["ends_on"] == add_months(start, 1).isoformat()

    # Sign-in still works; only the dashboard is usable.
    headers, session = _activate("planned@example.com", created["temp_password"])
    assert session["plan"]["status"] == "expired"
    me = client.get("/api/auth/me", headers=headers)
    assert me.json()["plan"]["status"] == "expired"
    assert me.json()["member_since"].startswith(start.isoformat())
    # The user never sees amounts or the admin note.
    for text in (json.dumps(session), me.text):
        assert "25000" not in text and "45000" not in text and "amount" not in text
    assert client.get("/api/stats", headers=headers).status_code == 200
    for path in (
        "/api/invoices",
        "/api/uploads",
        "/api/products",
        "/api/customers",
        "/api/settings/fbr",
        "/api/reference/provinces",
    ):
        r = client.get(path, headers=headers)
        assert r.status_code == 403, path
        assert r.headers.get("x-plan-expired") == "1", path
        assert "plan expired" in r.json()["detail"]
    blocked = client.post(
        "/api/products",
        json={},
        headers=headers,
    )
    assert blocked.status_code == 403
    # Users can't reach the plan endpoints either.
    assert client.get(f"/api/admin/users/{uid}/plan", headers=headers).status_code == 403

    # Late renewals carry on from the old end date, not from today.
    plan = client.get(f"/api/admin/users/{uid}/plan", headers=admin_headers).json()
    assert plan["total_received"] == 25000
    assert plan["admin_note"] == "45000 yearly, next year 20000"
    r = client.post(
        f"/api/admin/users/{uid}/plan/entries",
        json={"kind": "renewal", "months": 1, "amount": 1500},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["ends_on"] == add_months(start, 2).isoformat()
    assert r.json()["status"] == "expired"
    r = client.post(
        f"/api/admin/users/{uid}/plan/entries",
        json={"kind": "renewal", "months": 1, "amount": 1500},
        headers=admin_headers,
    )
    assert r.json()["ends_on"] == add_months(start, 3).isoformat()
    assert r.json()["status"] == "expired"  # ends today = blocked today

    # A 15-day extension unblocks the user straight away.
    r = client.post(
        f"/api/admin/users/{uid}/plan/entries",
        json={"kind": "extension", "days": 15, "note": "waiting for cheque"},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    plan = r.json()
    ext = plan["entries"][-1]
    assert ext["kind"] == "extension" and ext["amount"] == 0
    assert ext["from"] == add_months(start, 3).isoformat()
    assert plan["ends_on"] == (add_months(start, 3) + timedelta(days=15)).isoformat()
    assert plan["status"] == "active"
    assert plan["total_received"] == 28000
    assert client.get("/api/invoices", headers=headers).status_code == 200
    assert client.get("/api/auth/me", headers=headers).json()["plan"]["status"] == "active"

    # Edit: extension down to 3 days -> "ends soon" but still usable.
    r = client.patch(
        f"/api/admin/users/{uid}/plan/entries/{ext['id']}",
        json={"days": 3},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "expiring"
    assert client.get("/api/invoices", headers=headers).status_code == 200

    # The users list shows it and can filter on it.
    listed = client.get("/api/admin/users?role=user&plan=expiring", headers=admin_headers)
    assert uid in [u["id"] for u in listed.json()]
    assert listed.headers["x-total-count"] == str(len(listed.json()))
    assert uid not in [
        u["id"] for u in client.get("/api/admin/users?plan=expired", headers=admin_headers).json()
    ]
    stats = client.get("/api/admin/stats", headers=admin_headers).json()
    assert stats["plans_expiring"] >= 1

    # Delete the extension -> blocked again.
    r = client.delete(f"/api/admin/users/{uid}/plan/entries/{ext['id']}", headers=admin_headers)
    assert r.status_code == 200
    assert r.json()["status"] == "expired"
    assert client.get("/api/invoices", headers=headers).status_code == 403

    # Moving the start date moves the whole chain.
    r = client.patch(
        f"/api/admin/users/{uid}/plan",
        json={"start_date": add_months(today, -1).isoformat(), "admin_note": "changed"},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["ends_on"] == add_months(today, 2).isoformat()
    assert r.json()["status"] == "active"
    assert r.json()["admin_note"] == "changed"

    # Everything is in the history.
    actions = [l["action"] for l in r.json()["log"]]
    for a in ("plan_set", "renewal", "extension", "entry_edited", "entry_deleted",
              "start_changed", "note_changed"):
        assert a in actions, a

    # Deleting every entry puts the account back to "no plan".
    for e in r.json()["entries"]:
        last = client.delete(f"/api/admin/users/{uid}/plan/entries/{e['id']}", headers=admin_headers)
    assert last.json()["status"] == "none" and last.json()["plan_start"] is None


def test_plan_rules_are_checked(admin_headers):
    from app.services.plans import today_pk

    headers, uid = _make_account(admin_headers, "planrules@example.com")
    # An existing account without a plan works exactly as before.
    assert client.get("/api/auth/me", headers=headers).json()["plan"]["status"] == "none"
    assert client.get("/api/invoices", headers=headers).status_code == 200

    base = f"/api/admin/users/{uid}/plan"
    future = (today_pk() + timedelta(days=1)).isoformat()
    assert client.post(base, json={"start_date": future, "months": 1}, headers=admin_headers).status_code == 400
    assert client.post(base, json={"start_date": "2026-01-01", "months": 0}, headers=admin_headers).status_code == 400
    assert (
        client.post(f"{base}/entries", json={"kind": "renewal", "months": 1}, headers=admin_headers).status_code
        == 400
    )  # no plan yet
    ok = client.post(base, json={"start_date": today_pk().isoformat(), "months": 12, "amount": 45000},
                     headers=admin_headers)
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "active"
    assert client.post(base, json={"start_date": "2026-01-01", "months": 1}, headers=admin_headers).status_code == 409
    bad = [
        {"kind": "extension", "days": 5, "amount": 100},
        {"kind": "extension", "days": 0},
        {"kind": "renewal", "months": 0, "amount": 100},
        {"kind": "renewal", "months": 1, "amount": -5},
        {"kind": "renewal", "months": 1, "days": 3},
        {"kind": "initial", "months": 1},
    ]
    for body in bad:
        assert client.post(f"{base}/entries", json=body, headers=admin_headers).status_code == 400, body

    # Admin accounts never get a plan.
    admins = client.get("/api/admin/users?role=admin", headers=admin_headers).json()
    assert all(a["plan"]["status"] == "none" for a in admins)
    assert client.get(f"/api/admin/users/{admins[0]['id']}/plan", headers=admin_headers).status_code == 400

    # Creating a user with a future start date is refused.
    r = client.post(
        "/api/admin/users",
        json={"email": "future@example.com", "full_name": "F", "start_date": future, "plan_months": 1},
        headers=admin_headers,
    )
    assert r.status_code == 400


def test_admin_user_profile_endpoint(admin_headers):
    headers, uid = _make_account(admin_headers, "profile@example.com")
    r = client.get(f"/api/admin/users/{uid}", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["email"] == "profile@example.com"
    assert body["plan"]["status"] == "none"
    assert body["invoice_count"] == 0 and body["upload_count"] == 0
    assert client.get("/api/admin/users/999999", headers=admin_headers).status_code == 404
    # Business users can't read it.
    assert client.get(f"/api/admin/users/{uid}", headers=headers).status_code == 403


def test_admin_can_delete_a_single_invoice(admin_headers):
    headers, uid = _make_account(admin_headers, "admindel@example.com")
    up = client.post(
        "/api/uploads",
        files={"file": ("a.csv", CSV_OK.encode(), "text/csv")},
        headers=headers,
    )
    assert up.status_code in (200, 201), up.text
    invs = client.get(f"/api/admin/users/{uid}/invoices", headers=admin_headers).json()
    assert len(invs) == 2
    target = invs[0]["id"]
    # Business users can't use the admin route.
    assert client.delete(f"/api/admin/users/{uid}/invoices/{target}", headers=headers).status_code == 403
    r = client.delete(f"/api/admin/users/{uid}/invoices/{target}", headers=admin_headers)
    assert r.status_code == 200, r.text
    left = client.get(f"/api/admin/users/{uid}/invoices", headers=admin_headers).json()
    assert [i["id"] for i in left] == [invs[1]["id"]]
    assert target not in [i["id"] for i in client.get("/api/invoices", headers=headers).json()]
    # Already deleted / wrong user -> 404.
    assert client.delete(f"/api/admin/users/{uid}/invoices/{target}", headers=admin_headers).status_code == 404
    assert client.delete(f"/api/admin/users/{uid}/invoices/999999", headers=admin_headers).status_code == 404


def test_admin_advanced_stats_and_attention_lists(admin_headers):
    from app.services.plans import add_months, today_pk

    stats = client.get("/api/admin/stats", headers=admin_headers).json()
    assert "total_tax_collected" not in stats  # moved to /stats/advanced

    adv = client.get("/api/admin/stats/advanced", headers=admin_headers)
    assert adv.status_code == 200, adv.text
    by_env = adv.json()["by_env"]
    # Matches adding up every submitted invoice the slow way.
    users = client.get("/api/admin/users?role=user", headers=admin_headers).json()
    expected = {}
    for u in users:
        for inv in client.get(f"/api/admin/users/{u['id']}/invoices", headers=admin_headers).json():
            if inv["status"] != "submitted":
                continue
            e = expected.setdefault(inv["fbr_env"], {"invoices": 0, "tax": 0.0, "grand_total": 0.0})
            e["invoices"] += 1
            e["tax"] += inv["total_tax"]
            e["grand_total"] += inv["grand_total"]
    assert set(by_env) == set(expected)
    for env, e in expected.items():
        assert by_env[env]["invoices"] == e["invoices"]
        assert abs(by_env[env]["tax"] - e["tax"]) < 0.05
        assert abs(by_env[env]["grand_total"] - e["grand_total"]) < 0.05

    # One user ending soon, one expired, one quiet.
    today = today_pk()
    for email, start, months in (
        ("attn-soon@example.com", add_months(today, -1), 1),
        ("attn-gone@example.com", add_months(today, -3), 1),
    ):
        r = client.post(
            "/api/admin/users",
            json={"email": email, "full_name": email, "start_date": start.isoformat(), "plan_months": months},
            headers=admin_headers,
        )
        assert r.status_code == 201, r.text
    soon_id = client.get("/api/admin/users?q=attn-soon", headers=admin_headers).json()[0]["id"]
    # Ends today + 3 days.
    client.post(
        f"/api/admin/users/{soon_id}/plan/entries",
        json={"kind": "extension", "days": 3},
        headers=admin_headers,
    )
    att = client.get("/api/admin/stats/attention", headers=admin_headers)
    assert att.status_code == 200, att.text
    body = att.json()
    soon = [u for u in body["expiring"]["users"] if u["email"] == "attn-soon@example.com"]
    assert soon and soon[0]["days_left"] == 3
    assert "attn-gone@example.com" in [u["email"] for u in body["expired"]["users"]]
    idle_emails = [u["email"] for u in body["idle"]["users"]]
    # Never invoiced -> idle; expired accounts are left out of the idle list.
    assert body["idle"]["total"] >= 1
    assert "attn-gone@example.com" not in idle_emails
    for u in body["idle"]["users"] + body["expired"]["users"]:
        assert "amount" not in u and "admin_note" not in u
    # Admin only.
    headers, _ = _make_account(admin_headers, "attn-user@example.com")
    assert client.get("/api/admin/stats/attention", headers=headers).status_code == 403
    assert client.get("/api/admin/stats/advanced", headers=headers).status_code == 403


def test_admin_users_stats_revenue_and_plan_counts(admin_headers):
    from app.services.plans import add_months, today_pk

    before = client.get("/api/admin/stats/users", headers=admin_headers).json()
    today = today_pk()
    r = client.post(
        "/api/admin/users",
        json={
            "email": "rev-one@example.com",
            "full_name": "Rev One",
            "start_date": add_months(today, -14).isoformat(),
            "plan_months": 12,
            "initial_fee": 45000,
        },
        headers=admin_headers,
    )
    assert r.status_code == 201, r.text
    uid = client.get("/api/admin/users?q=rev-one", headers=admin_headers).json()[0]["id"]
    # Paid today (counts this month), plus a free extension (no money).
    r = client.post(
        f"/api/admin/users/{uid}/plan/entries",
        json={"kind": "renewal", "months": 12, "amount": 20000, "received_on": today.isoformat()},
        headers=admin_headers,
    )
    assert r.status_code in (200, 201), r.text
    client.post(f"/api/admin/users/{uid}/plan/entries", json={"kind": "extension", "days": 5}, headers=admin_headers)

    after = client.get("/api/admin/stats/users", headers=admin_headers).json()
    assert round(after["total_revenue"] - before["total_revenue"], 2) == 65000
    assert round(after["revenue_this_month"] - before["revenue_this_month"], 2) >= 20000
    assert after["payments"] == before["payments"] + 2
    assert after["users"] == before["users"] + 1
    assert sum(after["plans"].values()) == after["users"]

    # Admin-only.
    assert client.get("/api/admin/stats/users").status_code == 401


def test_invoice_layout_test_as_draft_toggle(user_headers):
    layout = client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]
    assert layout["test_as_draft"] is False  # off by default

    def put(value):
        body = {**layout, "test_as_draft": value}
        return client.put("/api/settings/invoice-layout", json=body, headers=user_headers)

    r = put(True)
    assert r.status_code == 200, r.text
    saved = r.json()["layout"]
    assert saved["test_as_draft"] is True
    # Nothing else in the layout changed.
    assert {k: v for k, v in saved.items() if k != "test_as_draft"} == {
        k: v for k, v in layout.items() if k != "test_as_draft"
    }
    # Receipts carry it (the receipt prints "DRAFT INVOICE" for test invoices).
    invs = client.get("/api/invoices", headers=user_headers).json()
    if invs:
        detail = client.get(f"/api/invoices/{invs[0]['id']}", headers=user_headers).json()
        assert detail["layout"]["test_as_draft"] is True

    assert put("yes").status_code == 400
    assert put(False).json()["layout"]["test_as_draft"] is False


def test_custom_field_on_invoice_flag(user_headers):
    layout = client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]
    fields = [
        {"key": "lot_no", "label": "Lot no", "type": "text", "on_invoice": True},
        {"key": "grade", "label": "Grade", "type": "text"},  # flag left out -> off
    ]
    r = client.put(
        "/api/settings/invoice-layout", json={**layout, "custom_fields": fields}, headers=user_headers
    )
    assert r.status_code == 200, r.text
    saved = {f["key"]: f["on_invoice"] for f in r.json()["layout"]["custom_fields"]}
    assert saved == {"lot_no": True, "grade": False}
    # Read back the same; only a real true turns it on.
    again = client.get("/api/settings/invoice-layout", headers=user_headers).json()["layout"]
    assert {f["key"]: f["on_invoice"] for f in again["custom_fields"]} == saved
    fields[1]["on_invoice"] = "yes"
    r = client.put(
        "/api/settings/invoice-layout", json={**layout, "custom_fields": fields}, headers=user_headers
    )
    assert {f["key"]: f["on_invoice"] for f in r.json()["layout"]["custom_fields"]}["grade"] is False
    # Put the layout back for the tests that follow.
    client.put("/api/settings/invoice-layout", json=layout, headers=user_headers)


def test_reports_customer_and_product_wise(admin_headers):
    import io as _io

    import openpyxl as _openpyxl

    h, capstan, gold, akram = _grid_account(admin_headers, "report1@example.com")
    raw = _xlsx([
        ["Date", "Invoice No", "Buyer Name", "CAPSTAN  FILTER 20 HL", "GOLD LEAF 20HL"],
        ["2026-11-01", "R-1", "AKRAM HYD NAWABSHAH", 2, 3],   # 20 x 100 = 2,000; 3 x 500 = 1,500
        ["2026-11-02", "R-2", "AKRAM HYD NAWABSHAH", 1, None],  # 1,000
        ["2026-11-05", "R-3", "A-ONE", None, 1],               # 500
    ])
    up = client.post("/api/uploads", files={"file": ("r.xlsx", raw, XLSX)}, headers=h).json()
    assert up["status"] == "completed", up

    rep = client.get("/api/reports/customers?fbr_env=all", headers=h).json()
    assert [g["name"] for g in rep["groups"]] == ["AKRAM HYD NAWABSHAH", "A-ONE"]
    akram_g = rep["groups"][0]
    assert akram_g["sub"] == "1234567" and akram_g["invoices"] == 2 and akram_g["value"] == 4500
    # Every product has the same unit, so quantities add up (30 + 3).
    assert akram_g["uom"] == "Numbers, pieces, units" and akram_g["quantity"] == 33
    assert rep["totals"]["quantity"] == 34 and rep["totals"]["uom"] == "Numbers, pieces, units"
    lines = {ln["name"]: ln for ln in akram_g["lines"]}
    assert lines["CAPSTAN  FILTER 20 HL"]["quantity"] == 30 and lines["CAPSTAN  FILTER 20 HL"]["invoices"] == 2
    assert lines["CAPSTAN  FILTER 20 HL"]["value"] == 3000 and lines["CAPSTAN  FILTER 20 HL"]["tax"] == 540
    gl = lines["GOLD LEAF 20HL"]
    assert gl["value"] == 1500 and gl["tax"] == 285 and gl["discount"] == 30
    assert gl["total"] == 1500 + 285 - 30
    t = rep["totals"]
    assert t["value"] == 5000 and t["invoices"] == 3 and t["groups"] == 2 and t["lines"] == 3
    assert t["total"] == round(sum(g["total"] for g in rep["groups"]), 2)

    rep = client.get("/api/reports/products?fbr_env=all", headers=h).json()
    by_product = {g["name"]: g for g in rep["groups"]}
    gold_g = by_product["GOLD LEAF 20HL"]
    assert gold_g["quantity"] == 4 and gold_g["invoices"] == 2 and gold_g["value"] == 2000
    assert [ln["name"] for ln in gold_g["lines"]] == ["AKRAM HYD NAWABSHAH", "A-ONE"]

    # Filters: dates, search, and Live only (these are test invoices).
    rep = client.get("/api/reports/customers?fbr_env=all&date_from=2026-11-02&date_to=2026-11-04", headers=h).json()
    assert rep["totals"]["value"] == 1000
    rep = client.get("/api/reports/products?fbr_env=all&q=gold", headers=h).json()
    assert [g["name"] for g in rep["groups"]] == ["GOLD LEAF 20HL"]
    assert client.get("/api/reports/customers", headers=h).json()["groups"] == []
    assert client.get("/api/reports/nope", headers=h).status_code == 404
    assert client.get("/api/reports/customers?fbr_env=x", headers=h).status_code == 400

    # Excel export: group rows, product lines and the grand total.
    r = client.get("/api/reports/customers/export?fbr_env=all", headers=h)
    assert r.status_code == 200 and "customer_wise_report" in r.headers["content-disposition"]
    rows = list(_openpyxl.load_workbook(_io.BytesIO(r.content)).active.iter_rows(values_only=True))
    assert rows[3][:4] == ("Customer", "Product", "HS Code", "Unit")
    assert rows[4][0] == "AKRAM HYD NAWABSHAH (1234567)" and rows[4][6] == 4500
    assert rows[-1][0] == "Grand total" and rows[-1][6] == 5000

    # A product in another unit: the customer's quantity can't be added up.
    client.post("/api/products", json={"description": "Bran", "hs_code": "2302.3000", "uom": "KG",
                                       "rate": "18%", "pack_size": 1, "unit_price": 10}, headers=h)
    raw = _xlsx([["Date", "Invoice No", "Buyer Name", "Bran"], ["2026-12-01", "R-4", "AKRAM HYD NAWABSHAH", 5]])
    assert client.post("/api/uploads", files={"file": ("b.xlsx", raw, XLSX)}, headers=h).json()["status"] == "completed"
    rep = client.get("/api/reports/customers?fbr_env=all", headers=h).json()
    akram_g = next(g for g in rep["groups"] if g["name"] == "AKRAM HYD NAWABSHAH")
    assert akram_g["quantity"] is None and akram_g["uom"] == ""
    assert rep["totals"]["quantity"] is None
    bran = next(g for g in client.get("/api/reports/products?fbr_env=all", headers=h).json()["groups"]
                if g["name"] == "Bran")
    assert bran["uom"] == "KG" and bran["quantity"] == 5

    # Another user sees none of it.
    other, *_ = _grid_account(admin_headers, "report2@example.com")
    assert client.get("/api/reports/customers?fbr_env=all", headers=other).json()["groups"] == []
