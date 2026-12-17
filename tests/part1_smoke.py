"""Cycle 3, Part 1 smoke test: public routes, Google Sign-In, mail, reset, deletion.

Runs the real Flask app against a real PostgreSQL database (Resend and Google's
token endpoint are stubbed). Use a THROWAWAY database:

    DATABASE_URL=postgresql://sp:sp@localhost/spdb python tests/part1_smoke.py
"""
import base64, json, os, re, sys, time, urllib.parse
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="test-secret", OPENAI_API_KEY="x",
                  RESEND_API_KEY="re_test", RESEND_FROM_EMAIL="SmartPlanner <hi@example.com>",
                  RESEND_AUDIENCE_ID="aud_123", APP_BASE_URL="https://sp.example.com",
                  GOOGLE_CLIENT_ID="cid.apps.googleusercontent.com", GOOGLE_CLIENT_SECRET="gsecret")
os.environ.pop("EMAIL_SEND_SYNC", None)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))
import resend
import app as appmod, db, email_service
app = appmod.app
P = F = 0
def check(name, cond, extra=""):
    global P, F
    P += bool(cond); F += (not cond)
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))

# ---- stubs -----------------------------------------------------------------
sent, removed = [], []
SEND_DELAY = 1.2
def fake_send(payload):
    time.sleep(SEND_DELAY)               # a slow Resend must not slow the request
    sent.append(payload); return {"id": "e1"}
def fake_remove(**kw): removed.append(kw); return {"deleted": True}
resend.Emails.send = staticmethod(fake_send)
resend.Contacts.remove = staticmethod(fake_remove)
resend.Contacts.create = staticmethod(lambda p: {"id": "c"})

GOOGLE = {}
class FakeResp:
    status_code = 200
    def __init__(self, body): self._b = body
    def json(self): return self._b
def make_jwt(claims):
    seg = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{seg({'alg':'RS256'})}.{seg(claims)}.sig"
def fake_post(url, data=None, timeout=None, **kw):
    assert "oauth2.googleapis.com/token" in url
    assert data.get("code_verifier"), "PKCE verifier missing"
    claims = dict(iss="https://accounts.google.com", aud=os.environ["GOOGLE_CLIENT_ID"],
                  exp=int(time.time()) + 600, nonce=GOOGLE["nonce"], **GOOGLE["claims"])
    claims.update(GOOGLE.get("override", {}))
    return FakeResp({"id_token": make_jwt(claims)})
appmod.requests.post = fake_post

with app.app_context():
    db.init_db()
    with db.get_pool().connection() as c:
        c.execute("DELETE FROM auth_throttle")
        c.execute("DELETE FROM users WHERE email LIKE '%@smoke.test'")

def fresh():
    c = app.test_client(); c.get("/signup")
    with c.session_transaction() as s: tok = s["csrf_token"]
    return c, tok
def post(c, path, data=None, ajax=True, ip="9.9.9.9"):
    with c.session_transaction() as s: tok = s["csrf_token"]
    h = {"X-CSRF-Token": tok, "X-Forwarded-For": ip}
    if ajax: h["X-Requested-With"] = "XMLHttpRequest"
    return c.post(path, data=data or {}, headers=h)
def q(sql, *a):
    with db.get_pool().connection() as c:
        cur = c.execute(sql, a or None)
        return cur.fetchall() if cur.description else []
def reset_throttle(): q("DELETE FROM auth_throttle")
def link_in(payload, kind):
    m = re.search(rf"https://sp\.example\.com/{kind}/[\w\-\.]+", payload["text"]); return m.group(0) if m else None

PW = "Str0ng-Passw0rd!"

print("\n== 1. public routes render ==")
c = app.test_client()
for path in ["/", "/about", "/login", "/signup", "/forgot-password", "/terms", "/privacy", "/contact"]:
    r = c.get(path); check(f"GET {path} -> 200", r.status_code == 200, r.status_code)
check("GET /verify-email/<garbage> -> 400 page", c.get("/verify-email/garbage").status_code == 400)
check("login 'Forgot password?' links to /forgot-password", b'href="/forgot-password"' in c.get("/login").data)
check("static logo.svg served", c.get("/static/logo.svg").status_code == 200)
check("stale static/tailwind.config.js is gone", c.get("/static/tailwind.config.js").status_code == 404)

print("\n== 2. signup is non-blocking; verification mail + link ==")
reset_throttle(); sent.clear()
c, _ = fresh()
t0 = time.time()
r = post(c, "/signup", {"email": "Ada@smoke.test", "password": PW, "timezone": "America/New_York"})
elapsed = time.time() - t0
check("signup ok", r.status_code == 200 and r.get_json().get("success"), r.get_data(as_text=True)[:120])
check(f"signup returned in {elapsed:.2f}s while Resend takes {SEND_DELAY}s", elapsed < SEND_DELAY * 0.6, elapsed)
email_service.wait_for_pending(10)
check("verification email delivered in background", len(sent) == 1 and sent[0]["to"] == ["ada@smoke.test"], sent)
vlink = link_in(sent[0], "verify-email") if sent else None
check("email has html + text bodies with the link", sent and vlink and vlink in sent[0]["html"])
check("new account starts unverified", q("SELECT email_verified FROM users WHERE email='ada@smoke.test'")[0]["email_verified"] is False)
r = c.get(urllib.parse.urlparse(vlink).path)
check("GET /verify-email/<token> -> 200", r.status_code == 200)
check("email_verified now TRUE", q("SELECT email_verified FROM users WHERE email='ada@smoke.test'")[0]["email_verified"] is True)

print("\n== 3. resend verification is limited to 1 / 60 s ==")
reset_throttle(); sent.clear()
c2, _ = fresh()
post(c2, "/signup", {"email": "bo@smoke.test", "password": PW}); email_service.wait_for_pending(10); sent.clear()
r1 = post(c2, "/resend-verification"); r2 = post(c2, "/resend-verification")
check("first resend 200", r1.status_code == 200, r1.get_data(as_text=True)[:100])
check("second resend within 60s -> 429 + Retry-After", r2.status_code == 429 and r2.headers.get("Retry-After"), r2.status_code)
email_service.wait_for_pending(10)
check("only one resend email was sent", len(sent) == 1, len(sent))

print("\n== 4. forgot / reset password (itsdangerous, 1h, single use) ==")
reset_throttle(); sent.clear()
c3 = app.test_client(); c3.get("/forgot-password")
r = post(c3, "/forgot-password", {"email": "ada@smoke.test"})
check("forgot-password 200 (and does not wait on Resend)", r.status_code == 200 and r.get_json()["success"])
r_ghost = post(c3, "/forgot-password", {"email": "nobody@smoke.test"})
check("unknown email gets the same answer (no enumeration)", r_ghost.get_json() == r.get_json())
email_service.wait_for_pending(10)
check("exactly one reset email sent", len(sent) == 1 and "Reset" in sent[0]["subject"], len(sent))
rlink = link_in(sent[0], "reset-password"); rpath = urllib.parse.urlparse(rlink).path
check("GET /reset-password/<token> renders the form", c3.get(rpath).status_code == 200 and b"Choose a new password" in c3.get(rpath).data)
r = post(c3, rpath, {"password": "weak"}); check("weak password rejected (400)", r.status_code == 400)
NEWPW = "N3w-Passw0rd-Here!"
r = post(c3, rpath, {"password": NEWPW}); check("reset succeeds", r.status_code == 200 and r.get_json()["success"], r.get_data(as_text=True)[:120])
check("link is single-use (now invalid)", c3.get(rpath).status_code == 400)
cl, _ = fresh(); r = post(cl, "/login", {"email": "ada@smoke.test", "password": NEWPW})
check("login works with the new password", r.status_code == 200 and r.get_json().get("success"))
with app.test_request_context("/"):
    old = email_service.RESET_MAX_AGE_SECONDS
    tok = email_service.make_reset_token(1, "x")
email_service.RESET_MAX_AGE_SECONDS = -1
with app.test_request_context("/"):
    status = email_service.read_reset_token(tok)[0]
email_service.RESET_MAX_AGE_SECONDS = old
check("expired token is reported as expired", status == "expired", status)
bad = c3.get("/reset-password/" + "x" * 30); check("tampered token -> 400", bad.status_code == 400)

print("\n== 5. Google Sign-In ==")
reset_throttle()
cg = app.test_client()
page = cg.get("/login").get_data(as_text=True)
check("/login shows 'Continue with Google' -> /auth/google", "/auth/google" in page and "Continue with Google" in page)
check("/signup shows it too", "/auth/google" in app.test_client().get("/signup").get_data(as_text=True))

def google_login(email, sub, name="Grace Hopper", verified=True, override=None, tz="Europe/London", state_ok=True):
    cc = app.test_client()
    r = cc.get(f"/auth/google?tz={tz}")
    loc = r.headers["Location"]; qs = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(loc).query))
    GOOGLE.clear(); GOOGLE.update(nonce=qs["nonce"], claims={"sub": sub, "email": email, "email_verified": verified, "name": name}, override=override or {})
    r2 = cc.get("/auth/google/callback", query_string={"code": "abc", "state": qs["state"] if state_ok else "WRONG"})
    return cc, r, qs, r2

cc, r, qs, r2 = google_login("grace@smoke.test", "sub-grace")
check("initiation redirects to Google with PKCE + state + nonce",
      r.status_code == 302 and "accounts.google.com" in r.headers["Location"] and qs.get("code_challenge_method") == "S256"
      and qs.get("state") and qs.get("nonce") and qs.get("scope") == "openid email profile", qs)
check("redirect_uri is the sign-in callback (not the Calendar one)", qs["redirect_uri"] == "https://sp.example.com/auth/google/callback", qs.get("redirect_uri"))
check("new Google user lands on /dashboard", r2.status_code == 302 and r2.headers["Location"].endswith("/dashboard"), r2.headers.get("Location"))
row = q("SELECT email_verified, password_set, google_sub, display_name, timezone FROM users WHERE email='grace@smoke.test'")[0]
check("account created verified, passwordless, tz kept", row["email_verified"] and not row["password_set"] and row["google_sub"] == "sub-grace" and row["timezone"] == "Europe/London", dict(row))
check("session is authenticated (dashboard loads)", cc.get("/dashboard").status_code == 200)

cc2, _, _, r2 = google_login("grace@smoke.test", "sub-grace")
check("returning Google user signs straight in", r2.headers["Location"].endswith("/dashboard") and len(q("SELECT 1 FROM users WHERE email='grace@smoke.test'")) == 1)

# pre-hijack: attacker registered victim's address with a password, never verified
reset_throttle(); sent.clear()
ca, _ = fresh(); post(ca, "/signup", {"email": "victim@smoke.test", "password": PW}); email_service.wait_for_pending(10)
cv, _, _, r2 = google_login("victim@smoke.test", "sub-victim")
check("PRE-HIJACK GUARD: unverified email/password account is NOT merged", r2.status_code == 302 and r2.headers["Location"].endswith("/login"), r2.headers.get("Location"))
check("   ...no Google identity attached, no session granted", q("SELECT google_sub FROM users WHERE email='victim@smoke.test'")[0]["google_sub"] is None and cv.get("/dashboard").status_code == 302)
msg = cv.get("/login").get_data(as_text=True)
check("   ...clear inline message asks for email verification first", "hasn&#39;t been verified yet" in msg or "hasn't been verified yet" in msg)
# once verified, the same Google login links and signs in
q("UPDATE users SET email_verified = TRUE WHERE email='victim@smoke.test'")
cv, _, _, r2 = google_login("victim@smoke.test", "sub-victim")
check("verified email/password account links to Google and signs in", r2.headers["Location"].endswith("/dashboard") and q("SELECT google_sub FROM users WHERE email='victim@smoke.test'")[0]["google_sub"] == "sub-victim")
cv, _, _, r2 = google_login("victim@smoke.test", "sub-someone-else")
check("a different Google account can't take over a linked email", r2.headers["Location"].endswith("/login"))

_, _, _, r2 = google_login("x@smoke.test", "sub-x", state_ok=False)
check("state mismatch rejected", r2.headers["Location"].endswith("/login") and not q("SELECT 1 FROM users WHERE email='x@smoke.test'"))
_, _, _, r2 = google_login("y@smoke.test", "sub-y", verified=False)
check("Google email_verified=false rejected", r2.headers["Location"].endswith("/login") and not q("SELECT 1 FROM users WHERE email='y@smoke.test'"))
_, _, _, r2 = google_login("z@smoke.test", "sub-z", override={"nonce": "forged"})
check("nonce mismatch rejected", r2.headers["Location"].endswith("/login") and not q("SELECT 1 FROM users WHERE email='z@smoke.test'"))
_, _, _, r2 = google_login("w@smoke.test", "sub-w", override={"aud": "someone-elses-client"})
check("wrong audience rejected", r2.headers["Location"].endswith("/login") and not q("SELECT 1 FROM users WHERE email='w@smoke.test'"))
check("callback with no prior flow rejected", app.test_client().get("/auth/google/callback?code=a&state=b").headers["Location"].endswith("/login"))

print("\n== 6. account deletion removes the Resend contact ==")
removed.clear()
cdel, _, _, _ = google_login("grace@smoke.test", "sub-grace")
with cdel.session_transaction() as s: tok = s["csrf_token"]
r = cdel.post("/api/settings/delete-account", json={"confirmation": "DELETE"}, headers={"X-CSRF-Token": tok})
check("Google-only account deleted with just DELETE", r.status_code == 200 and not q("SELECT 1 FROM users WHERE email='grace@smoke.test'"), r.get_data(as_text=True)[:120])
email_service.wait_for_pending(10)
check("resend.Contacts.remove(email=..., audience_id=...) called", removed == [{"email": "grace@smoke.test", "audience_id": "aud_123"}], removed)

removed.clear()
reset_throttle(); cp, _ = fresh(); post(cp, "/signup", {"email": "pw@smoke.test", "password": PW}); email_service.wait_for_pending(10)
with cp.session_transaction() as s: tok = s["csrf_token"]
r = cp.post("/api/settings/delete-account", json={"confirmation": "DELETE", "password": "wrong"}, headers={"X-CSRF-Token": tok})
check("password account: wrong password refused (403), nothing removed", r.status_code == 403 and q("SELECT 1 FROM users WHERE email='pw@smoke.test'") and not removed)
r = cp.post("/api/settings/delete-account", json={"confirmation": "DELETE", "password": PW}, headers={"X-CSRF-Token": tok})
email_service.wait_for_pending(10)
check("password account deleted; contact removal queued", r.status_code == 200 and removed and removed[0]["email"] == "pw@smoke.test", removed)

# remove() raising must never break deletion
def boom(**kw): raise RuntimeError("resend down")
resend.Contacts.remove = staticmethod(boom)
reset_throttle(); cq, _ = fresh(); post(cq, "/signup", {"email": "boom@smoke.test", "password": PW}); email_service.wait_for_pending(10)
with cq.session_transaction() as s: tok = s["csrf_token"]
r = cq.post("/api/settings/delete-account", json={"confirmation": "DELETE", "password": PW}, headers={"X-CSRF-Token": tok})
email_service.wait_for_pending(10)
check("Resend outage during deletion is swallowed; account still deleted", r.status_code == 200 and not q("SELECT 1 FROM users WHERE email='boom@smoke.test'"))

q("DELETE FROM users WHERE email LIKE '%@smoke.test'")
print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)
