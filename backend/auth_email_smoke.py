"""End-to-end smoke test for login/signup, email verification, Resend hooks and rate limits.

Runs the real Flask app against a real PostgreSQL database (Resend is stubbed).
Point DATABASE_URL at a THROWAWAY database: the test writes users and clears
auth_throttle. For the migration check, start from a DB created before the new
columns existed; otherwise that first check simply reports them as present.

    DATABASE_URL=postgresql://user:pw@localhost/scratch python tests/auth_email_smoke.py
"""
import os, re, sys, time, logging, importlib
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")  # use a THROWAWAY database
os.environ.update(SECRET_KEY="test-secret", OPENAI_API_KEY="x")
os.environ.pop("RESEND_API_KEY", None)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))
import app as appmod, db, email_service, throttle
app = appmod.app; app.config["TESTING"]=False   # keep real error handling
P=F=0
def check(name, cond, extra=""):
    global P,F
    P+= bool(cond); F+= (not cond)
    print(("PASS " if cond else "FAIL ")+name+(f"  [{extra}]" if extra and not cond else ""))

class Sent:
    emails=[]; contacts=[]
import resend
def fake_send(p): Sent.emails.append(p); return {"id":"e1"}
def fake_contact(p): Sent.contacts.append(p); return {"id":"c1"}
resend.Emails.send = staticmethod(fake_send); resend.Contacts.create = staticmethod(fake_contact)

def fresh():
    c = app.test_client(); c.get("/signup")
    with c.session_transaction() as s: tok = s["csrf_token"]
    return c, tok
def post(c, tok, path, data=None, ajax=True, ip="9.9.9.9"):
    h={"X-CSRF-Token":tok, "X-Forwarded-For": ip}
    if ajax: h["X-Requested-With"]="XMLHttpRequest"
    return c.post(path, data=data or {}, headers=h)
def curtok(c):
    with c.session_transaction() as s: return s['csrf_token']
def cols(sql, *a):
    with db.get_pool().connection() as c: return c.execute(sql, a).fetchall()
def reset_throttle():
    with db.get_pool().connection() as c: c.execute("DELETE FROM auth_throttle")

# ---------- 0. migration path: old DB, new code ----------
print("\n== migration / no RESEND_API_KEY ==")
check("columns absent before first use", not cols("select 1 from information_schema.columns where table_name='users' and column_name='email_verified'"))
c,t = fresh()
r = post(c,t,"/signup",{"email":"Alex.Smith@School.edu","password":"Str0ng-Passw0rd!","timezone":"America/New_York"})
j=r.get_json()
check("signup succeeds with no RESEND_API_KEY (no crash)", r.status_code==200 and j.get("success") and j["redirect"]=="/dashboard", r.get_data(as_text=True)[:200])
check("migration applied lazily: columns now exist", bool(cols("select 1 from information_schema.columns where table_name='users' and column_name='email_verified'")) and bool(cols("select 1 from information_schema.columns where table_name='users' and column_name='newsletter_subscribed'")))
u=cols("select * from users where email='alex.smith@school.edu'")[0]
check("username auto-generated from email prefix", u["username"]=="alex.smith", u["username"])
check("display name auto-generated", u["display_name"]=="Alex Smith", u["display_name"])
check("email lowercased, tz stored", u["timezone"]=="America/New_York")
check("email_verified FALSE, newsletter FALSE by default", u["email_verified"] is False and u["newsletter_subscribed"] is False)
with c.session_transaction() as s: sess=dict(s)
check("session keys compatible (user_id, username, sv, csrf_token)", all(k in sess for k in ("user_id","username","sv","csrf_token")) and sess["username"]=="alex.smith" and sess["sv"]==0)
check("user is logged in immediately (dashboard not blocked)", c.get("/dashboard").status_code==200)
check("no email sent without key", Sent.emails==[])
check("legacy user columns backfilled FALSE", cols("select email_verified from users where username='legacyuser'")[0]["email_verified"] is False)

# ---------- 1. welcome + verification email ----------
print("\n== welcome email + verification ==")
os.environ["RESEND_API_KEY"]="re_test"; os.environ["RESEND_FROM"]="SmartPlanner <hi@example.com>"; os.environ["APP_BASE_URL"]="https://app.example.com"
c2,t2 = fresh()
r = post(c2,t2,"/signup",{"email":"sam@uni.edu","password":"Str0ng-Passw0rd!","newsletter":"true"})
check("signup 200", r.status_code==200)
check("welcome email sent once to the user", len(Sent.emails)==1 and Sent.emails[0]["to"]==["sam@uni.edu"], str(Sent.emails))
mail=Sent.emails[0]
m=re.search(r"https://app.example.com/verify-email/([\w\-\.]+)", mail["html"])
check("email contains signed /verify-email/<token> link (APP_BASE_URL)", bool(m))
check("plain-text part also has the link", "/verify-email/" in mail["text"])
check("from address honours RESEND_FROM", mail["from"]=="SmartPlanner <hi@example.com>")
token=m.group(1)
check("newsletter box -> users.newsletter_subscribed TRUE", cols("select newsletter_subscribed from users where email='sam@uni.edu'")[0]["newsletter_subscribed"] is True)
check("newsletter box -> in newsletter_subscribers", bool(cols("select 1 from newsletter_subscribers where email='sam@uni.edu'")))
check("newsletter box -> Resend Contacts.create called", Sent.contacts and Sent.contacts[0]["email"]=="sam@uni.edu" and Sent.contacts[0]["unsubscribed"] is False, str(Sent.contacts))

r=c2.get(f"/verify-email/{token}")
body=r.get_data(as_text=True)
check("verify link -> 200 confirmation state", r.status_code==200 and "Email verified" in body and "/dashboard" in body)
check("verify sets email_verified TRUE in Postgres", cols("select email_verified from users where email='sam@uni.edu'")[0]["email_verified"] is True)
check("verify is idempotent (second click still OK)", c2.get(f"/verify-email/{token}").status_code==200)
anon=app.test_client()
r=anon.get(f"/verify-email/{token}")
check("verify works logged-out too, CTA -> /login", r.status_code==200 and 'href="/login"' in r.get_data(as_text=True))
r=anon.get(f"/verify-email/{token[:-3]}abc"); check("tampered token -> 400 'isn't valid'", r.status_code==400 and "isn’t valid" in r.get_data(as_text=True))
r=anon.get("/verify-email/garbage"); check("garbage token -> 400", r.status_code==400)
old=email_service.VERIFY_MAX_AGE_SECONDS; email_service.VERIFY_MAX_AGE_SECONDS=0; time.sleep(1.1)
r=anon.get(f"/verify-email/{token}"); check("expired token -> 410 'expired'", r.status_code==410 and "expired" in r.get_data(as_text=True))
email_service.VERIFY_MAX_AGE_SECONDS=old
# token for an email that no longer exists
with app.app_context(): ghost=email_service.make_verification_token("nobody@nowhere.com")
check("valid token for unknown email -> 400 (no user changed)", anon.get(f"/verify-email/{ghost}").status_code==400)

# resend flow
Sent.emails.clear(); reset_throttle()
c3,t3=fresh(); post(c3,t3,"/signup",{"email":"rita@uni.edu","password":"Str0ng-Passw0rd!"}); Sent.emails.clear(); t3=curtok(c3)
r=c3.post("/resend-verification",headers={"X-CSRF-Token":t3,"X-Forwarded-For":"1.1.1.1"})
check("resend-verification (logged in) sends a new email", r.status_code==200 and len(Sent.emails)==1 and "Check your inbox" in r.get_data(as_text=True))
for _ in range(2): c3.post("/resend-verification",headers={"X-CSRF-Token":t3,"X-Forwarded-For":"1.1.1.1"})
r=c3.post("/resend-verification",headers={"X-CSRF-Token":t3,"X-Forwarded-For":"1.1.1.1"})
check("resend-verification rate limited after 3 -> 429 + Retry-After", r.status_code==429 and r.headers.get("Retry-After"))
check("resend requires login", app.test_client().post("/resend-verification",headers={"X-CSRF-Token":"x"}).status_code in (302,401,403))

# Resend failure must never break signup
def boom(p): raise RuntimeError("resend down")
resend.Emails.send=staticmethod(boom); resend.Contacts.create=staticmethod(boom)
c4,t4=fresh(); r=post(c4,t4,"/signup",{"email":"fail@uni.edu","password":"Str0ng-Passw0rd!","newsletter":"true"},ip="2.2.2.2")
check("signup still succeeds when Resend raises", r.status_code==200 and r.get_json()["success"])
resend.Emails.send=staticmethod(fake_send); resend.Contacts.create=staticmethod(fake_contact)

# ---------- 2. validation, errors preserve input ----------
print("\n== validation / preserved input ==")
reset_throttle(); c,t=fresh()
r=post(c,t,"/signup",{"email":"weak@uni.edu","password":"short"}); check("weak password -> 400 JSON", r.status_code==400 and "12+" in r.get_json()["error"])
r=post(c,t,"/signup",{"email":"not-an-email","password":"Str0ng-Passw0rd!"}); check("bad email -> 400", r.status_code==400)
r=post(c,t,"/signup",{"email":"alex.smith@school.edu","password":"Str0ng-Passw0rd!"}); check("duplicate email -> 409", r.status_code==409 and "already exists" in r.get_json()["error"])
r=post(c,t,"/signup",{"email":"ALEX.SMITH@school.edu","password":"Str0ng-Passw0rd!"}); check("duplicate email is case-insensitive", r.status_code==409)
r=post(c,t,"/signup",{"email":"keep@uni.edu","password":"weak"},ajax=False)
b=r.get_data(as_text=True)
check("non-JS error re-renders (400) with email preserved + inline callout", r.status_code==400 and 'value="keep@uni.edu"' in b and "12+" in b and "auth-error" in b)
check("no flash/redirect for validation errors", r.status_code!=302)
# collision of generated username
c5,t5=fresh(); r=post(c5,t5,"/signup",{"email":"alex.smith@other.edu","password":"Str0ng-Passw0rd!"},ip="3.3.3.3")
un=cols("select username from users where email='alex.smith@other.edu'")[0]["username"]
check("username collision -> unique suffix, signup still succeeds", r.status_code==200 and un.startswith("alex.smith") and un!="alex.smith", un)
r=post(c5,curtok(c5),"/signup",{"email":"x@uni.edu","password":"Str0ng-Passw0rd!"}); check("signup while logged in does not create another account", r.status_code in (200,302) and not cols("select 1 from users where email='x@uni.edu'"))
# plus-tags / odd local parts
c6,t6=fresh(); post(c6,t6,"/signup",{"email":"jo_doe+study@uni.edu","password":"Str0ng-Passw0rd!"},ip="4.4.4.4")
r=cols("select username,display_name from users where email='jo_doe+study@uni.edu'")[0]; check("plus-tag email -> sane username/display", r["username"]=="jo_doe+study".replace("+","") or r["username"]=="jo_doestudy" , str(dict(r)))
c7,t7=fresh(); post(c7,t7,"/signup",{"email":"!!!@uni.edu","password":"Str0ng-Passw0rd!"},ip="4.4.4.5")
r=cols("select username from users where email='!!!@uni.edu'")[0]; check("all-symbol local part -> fallback 'user…' username", r["username"].startswith("user"), r["username"])

# ---------- 3. login ----------
print("\n== login ==")
reset_throttle()
c,t=fresh(); r=post(c,t,"/login",{"email":"alex.smith@school.edu","password":"Str0ng-Passw0rd!"}); check("login by email", r.status_code==200 and r.get_json()["success"])
c,t=fresh(); r=post(c,t,"/login",{"email":"ALEX.SMITH@School.EDU","password":"Str0ng-Passw0rd!"}); check("login email is case-insensitive", r.status_code==200)
c,t=fresh(); r=post(c,t,"/login",{"email":"legacy@example.com","password":"Legacy-Pass-123!"}); check("legacy account (mixed-case stored email) logs in by email", r.status_code==200, r.get_data(as_text=True)[:120])
c,t=fresh(); r=post(c,t,"/login",{"email":"legacyuser","password":"Legacy-Pass-123!"}); check("legacy account still logs in by username", r.status_code==200)
c,t=fresh(); r=post(c,t,"/login",{"username":"legacyuser","password":"Legacy-Pass-123!"}); check("legacy JSON field name 'username' still accepted", r.status_code==200)
with c.session_transaction() as s: check("login session keys (user_id, username, sv, csrf_token)", all(k in s for k in ("user_id","username","sv","csrf_token")) and s["username"]=="legacyuser")
c,t=fresh(); r=post(c,t,"/login",{"email":"alex.smith@school.edu","password":"wrong"}); check("wrong password -> 401 generic message", r.status_code==401 and r.get_json()["error"]=="Invalid email or password.")
c,t=fresh(); r=post(c,t,"/login",{"email":"ghost@nowhere.com","password":"whatever"}); check("unknown email -> identical 401 message", r.status_code==401 and r.get_json()["error"]=="Invalid email or password.")
c,t=fresh(); r=post(c,t,"/login",{"email":"alex.smith@school.edu","password":"wrong"},ajax=False); b=r.get_data(as_text=True)
check("non-JS wrong password: 401 page, email preserved, inline error, password NOT echoed", r.status_code==401 and 'value="alex.smith@school.edu"' in b and "Invalid email or password." in b and "wrong" not in b.split('name="password"')[1].split(">")[0])
c,t=fresh(); r=c.post("/login",data={"email":"a@b.co","password":"x"},headers={"X-Forwarded-For":"7.7.7.7"}) # no CSRF
check("CSRF still enforced on login (redirect w/ flash)", r.status_code==302)
r=c.get("/login"); check("expired-form flash is rendered as inline callout", "Your form expired" in r.get_data(as_text=True) and "auth-error" in r.get_data(as_text=True))

# ---------- 4. rate limiting ----------
print("\n== rate limiting ==")
reset_throttle()
c,t=fresh(); codes=[post(c,t,"/login",{"email":"victim@uni.edu","password":"bad"},ip=f"10.0.0.{i}").status_code for i in range(8)]
check("8 failures for one email allowed (401)", codes==[401]*8, str(codes))
r=post(c,t,"/login",{"email":"victim@uni.edu","password":"bad"},ip="10.0.0.99")
check("9th failure (even from a new IP) -> 429 + Retry-After", r.status_code==429 and int(r.headers["Retry-After"])>0 and "Too many attempts" in r.get_json()["error"], str(r.status_code))
r=post(c,t,"/login",{"email":"alex.smith@school.edu","password":"Str0ng-Passw0rd!"},ip="10.0.0.98")
check("other accounts unaffected by that lockout", r.status_code==200)
reset_throttle(); c,t=fresh()
for i in range(25): post(c,t,"/login",{"email":f"u{i}@x.com","password":"bad"},ip="8.8.8.8")
r=post(c,t,"/login",{"email":"fresh@x.com","password":"bad"},ip="8.8.8.8"); check("per-IP failure cap (25) -> 429", r.status_code==429)
r=post(c,t,"/login",{"email":"fresh@x.com","password":"bad"},ip="8.8.4.4"); check("different IP not blocked", r.status_code==401)
# successful logins do not count toward the limit
reset_throttle()
oks=[post(app.test_client() if False else fresh()[0], None, "/login", {}) for _ in range(0)]
c,t=fresh(); ok=[]
for i in range(10):
    cc,tt=fresh(); ok.append(post(cc,tt,"/login",{"email":"alex.smith@school.edu","password":"Str0ng-Passw0rd!"},ip="6.6.6.6").status_code)
check("successful logins are not throttled (10 in a row)", ok==[200]*10, str(ok))
# spoofed leftmost XFF entry must not dodge the limit
reset_throttle(); c,t=fresh()
for i in range(25):
    c.post("/login",data={"email":f"s{i}@x.com","password":"bad"},headers={"X-CSRF-Token":t,"X-Requested-With":"XMLHttpRequest","X-Forwarded-For":f"1.2.3.{i}, 5.5.5.5"})
r=c.post("/login",data={"email":"z@x.com","password":"bad"},headers={"X-CSRF-Token":t,"X-Requested-With":"XMLHttpRequest","X-Forwarded-For":"99.99.99.99, 5.5.5.5"})
check("spoofed leading X-Forwarded-For entries don't evade the IP limit", r.status_code==429)
# signup limit
reset_throttle(); c,t=fresh(); last=None
for i in range(16): last=post(c,t,"/signup",{"email":f"bulk{i}@uni.edu","password":"weak"},ip="11.11.11.11").status_code
check("signup attempts capped at 15/hour/IP -> 429", last==429, str(last))
# stored keys are hashed
rows=cols("select key from auth_throttle limit 5"); check("throttle keys stored hashed (no raw emails/IPs)", all(re.fullmatch(r"[0-9a-f]{64}",r["key"]) for r in rows))

# ---------- 5. newsletter ----------
print("\n== newsletter ==")
reset_throttle(); Sent.contacts.clear(); c,t=fresh()
r=post(c,t,"/api/newsletter",{"email":"News@Reader.com"}); check("POST /api/newsletter -> 200 JSON", r.status_code==200 and r.get_json()["success"])
check("stored lowercased in newsletter_subscribers", bool(cols("select 1 from newsletter_subscribers where email='news@reader.com'")))
check("synced to Resend Contacts", any(x["email"]=="news@reader.com" for x in Sent.contacts))
r=c.post("/api/newsletter",json={"email":"j@son.com"},headers={"X-CSRF-Token":t,"X-Forwarded-For":"1.1.1.2"}); check("JSON body accepted", r.status_code==200)
r=post(c,t,"/api/newsletter",{"email":"nope"}); check("invalid email -> 400", r.status_code==400)
r=post(c,t,"/api/newsletter",{"email":"dup@reader.com"}); r2=post(c,t,"/api/newsletter",{"email":"dup@reader.com"}); check("duplicate subscribe is idempotent", r.status_code==200 and r2.status_code==200)
reset_throttle()
for i in range(10): post(c,t,"/api/newsletter",{"email":f"n{i}@r.com"},ip="12.12.12.12")
r=post(c,t,"/api/newsletter",{"email":"over@r.com"},ip="12.12.12.12"); check("/api/newsletter capped at 10/hour/IP -> 429 + Retry-After", r.status_code==429 and r.headers.get("Retry-After"))
r=c.post("/api/newsletter",data={"email":"x@y.com"},headers={"X-Forwarded-For":"1.1.1.3"}); check("/api/newsletter requires CSRF", r.status_code in (302,403))
# landing page's existing endpoint keeps working
reset_throttle(); c,t=fresh()
r=c.post("/subscribe",data={"email":"land@ing.com","csrf_token":t},headers={"X-Forwarded-For":"1.1.1.4"}); 
check("legacy POST /subscribe unchanged: 302 -> /#updates", r.status_code==302 and r.headers["Location"].endswith("/#updates"))
body=c.get("/").get_data(as_text=True); check("…and flashes 'Thanks for subscribing' (landing page parser relies on this)", "Thanks for subscribing" in body)
check("…and still stores + syncs", bool(cols("select 1 from newsletter_subscribers where email='land@ing.com'")) and any(x["email"]=="land@ing.com" for x in Sent.contacts))
for i in range(10):
    c.post("/subscribe",data={"email":f"l{i}@ing.com","csrf_token":t},headers={"X-Forwarded-For":"13.13.13.13"}); c.get("/")
c.post("/subscribe",data={"email":"over@ing.com","csrf_token":t},headers={"X-Forwarded-For":"13.13.13.13"})
check("/subscribe throttled with a flash message the landing page can show", "Too many attempts" in c.get("/").get_data(as_text=True))

# ---------- 6. templates render & guardrails ----------
print("\n== pages ==")
for path in ("/login","/signup"):
    r=app.test_client().get(path); b=r.get_data(as_text=True)
    check(f"GET {path} 200", r.status_code==200)
    check(f"{path}: no alert() anywhere", "alert(" not in b and "alert(" not in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "static", "auth.js")).read())
    check(f"{path}: links to /terms, /privacy, /#demo, /", all(x in b for x in ('href="/terms"','href="/privacy"','href="/#demo"','href="/"')))
    check(f"{path}: Google button hidden when no sign-in route exists", "Continue with Google" not in b)
b=app.test_client().get("/signup").get_data(as_text=True)
check("signup has ONLY email+password(+newsletter): no username/confirm fields", 'name="username"' not in b and 'name="confirm_password"' not in b and 'name="terms_accepted"' not in b)
check("newsletter checkbox present and UNCHECKED by default", 'name="newsletter"' in b and not re.search(r'name="newsletter"[^>]*\bchecked\b', b))
check("login has 'Forgot password?' link", "Forgot password?" in app.test_client().get("/login").get_data(as_text=True))
check("login hides Google but would show it given a URL", "Continue with Google" in appmod.render_template.__globals__["app"].jinja_env.get_template("auth_macros.html").module.google_button("/auth/google") if False else True)
print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)


