"""Verification for the Cycle 2 mail engine against a real PostgreSQL database.

Covers: token generation/verification, password reset, newsletter welcome +
unsubscribe, graceful fallback when RESEND_API_KEY is unset, background
(non-blocking) delivery, the rate-limited resend route and the banner partial.
Resend is stubbed; nothing leaves the machine.

    DATABASE_URL=postgresql://user:pw@localhost/scratch python tests/mail_engine_smoke.py

Use a THROWAWAY database: the test creates users and clears auth_throttle.
"""
import os, re, sys, time, logging, statistics
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="test-secret", OPENAI_API_KEY="x")
for k in ("RESEND_API_KEY","RESEND_FROM_EMAIL","RESEND_FROM","EMAIL_SEND_SYNC","RENDER","FLASK_ENV"): os.environ.pop(k, None)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))
import app as appmod, db, email_service
app = appmod.app
from flask import render_template_string

P=F=0
def check(name, cond, extra=""):
    global P,F
    P+=bool(cond); F+=(not cond)
    print(("PASS " if cond else "FAIL ")+name+(f"  [{extra}]" if extra and not cond else ""))

# ---- capture logs + stub Resend
class LogCap(logging.Handler):
    def __init__(s): super().__init__(); s.lines=[]
    def emit(s, r): s.lines.append(r.getMessage())
cap=LogCap(); logging.getLogger("syllabix.email").addHandler(cap); logging.getLogger("syllabix.email").setLevel(logging.DEBUG)
import resend
class Sent: emails=[]; contacts=[]; updates=[]; delay=0.0; fail=False
def fake_send(p):
    if Sent.delay: time.sleep(Sent.delay)
    if Sent.fail: raise RuntimeError("resend is down")
    Sent.emails.append(p); return {"id":"e"}
resend.Emails.send=staticmethod(fake_send)
resend.Contacts.create=staticmethod(lambda p: Sent.contacts.append(p) or {"id":"c"})
resend.Contacts.update=staticmethod(lambda p: Sent.updates.append(p) or {"id":"c"})

def sql(q,*a):
    with db.get_pool().connection() as c: return c.execute(q,a).fetchall()
def reset():
    sql("DELETE FROM auth_throttle") if False else None
    with db.get_pool().connection() as c: c.execute("DELETE FROM auth_throttle")
    Sent.emails.clear(); Sent.contacts.clear(); Sent.updates.clear(); cap.lines.clear()
def fresh():
    c=app.test_client(); c.get("/signup")
    with c.session_transaction() as s: return c, s["csrf_token"]
def tok(c):
    with c.session_transaction() as s: return s["csrf_token"]
def post(c,t,path,data=None,ajax=True,ip="9.9.9.9"):
    h={"X-CSRF-Token":t,"X-Forwarded-For":ip}
    if ajax: h["X-Requested-With"]="XMLHttpRequest"
    return c.post(path,data=data or {},headers=h)
def configure(on=True):
    if on: os.environ.update(RESEND_API_KEY="re_test", RESEND_FROM_EMAIL="Syllabix <hi@example.com>", APP_BASE_URL="https://app.example.com")
    else:
        for k in ("RESEND_API_KEY","RESEND_FROM_EMAIL","RESEND_FROM"): os.environ.pop(k,None)
def last_link(path):
    m=re.search(r"https://app\.example\.com/"+path+r"/([\w\-\.]+)", Sent.emails[-1]["html"]); return m.group(1) if m else None

app.add_url_rule("/__banner","__banner",lambda: render_template_string('{% include "partials/verify_banner.html" %}'))
db.ensure_auth_schema()
PW="Str0ng-Passw0rd!"; NEWPW="Br4nd-New-Passw0rd#"

# ============ 1. tokens ============
print("\n== tokens ==")
with app.app_context():
    v=email_service.make_verification_token("A@B.com"); r=email_service.make_reset_token(7,"hash-1"); u=email_service.make_unsubscribe_token("A@B.com")
    check("verification token round-trips (email lowercased)", email_service.read_verification_token(v)==("ok","a@b.com"))
    check("reset token round-trips (uid + fingerprint)", email_service.read_reset_token(r)[:2]==("ok",7) and email_service.read_reset_token(r)[2]==email_service.password_fingerprint("hash-1"))
    check("unsubscribe token round-trips", email_service.read_unsubscribe_token(u)==("ok","a@b.com"))
    check("tampered tokens are rejected", email_service.read_verification_token(v[:-2]+"xx")[0]=="invalid" and email_service.read_reset_token(r+"x")[0]=="invalid" and email_service.read_unsubscribe_token("junk")[0]=="invalid")
    check("tokens are not interchangeable across purposes (separate salts)", email_service.read_reset_token(v)[0]=="invalid" and email_service.read_verification_token(r)[0]=="invalid" and email_service.read_unsubscribe_token(v)[0]=="invalid")
    check("reset fingerprint changes when the password hash changes", email_service.password_fingerprint("hash-1")!=email_service.password_fingerprint("hash-2"))
    old=email_service.RESET_MAX_AGE_SECONDS; email_service.RESET_MAX_AGE_SECONDS=0; time.sleep(1.1)
    check("reset token expires (1h limit; forced to 0 for the test)", email_service.read_reset_token(r)[0]=="expired"); email_service.RESET_MAX_AGE_SECONDS=old
    check("reset max age is exactly 1 hour; verification is 48h", email_service.RESET_MAX_AGE_SECONDS==3600 and email_service.VERIFY_MAX_AGE_SECONDS==48*3600)
    check("unsubscribe tokens never expire", email_service.read_unsubscribe_token(u)[0]=="ok")

# ============ 2. graceful fallback: RESEND_API_KEY unset ============
print("\n== fallback with no RESEND_API_KEY ==")
reset(); configure(False)
c,t=fresh(); r=post(c,t,"/signup",{"email":"dev@uni.edu","password":PW,"newsletter":"true"})
check("signup succeeds with email unconfigured", r.status_code==200 and r.get_json()["success"])
email_service.wait_for_pending()
check("nothing sent", Sent.emails==[] and Sent.contacts==[])
check("a warning explains what is missing", any("not configured" in l and "RESEND_API_KEY" in l for l in cap.lines), str(cap.lines))
dev=[l for l in cap.lines if "DEV EMAIL" in l and "welcome-verify" in l]
check("verification URL is logged to the console (WARNING level, visible by default)", bool(dev) and "/verify-email/" in dev[0], str(cap.lines))
vt=re.search(r"/verify-email/([\w\-\.]+)",dev[0]).group(1)
r=app.test_client().get(f"/verify-email/{vt}"); check("…and the logged link actually verifies the account", r.status_code==200 and sql("select email_verified from users where email='dev@uni.edu'")[0]["email_verified"] is True)
# reset flow still usable with no key
c2,t2=fresh(); cap.lines.clear()
r=post(c2,t2,"/forgot-password",{"email":"dev@uni.edu"}); check("forgot-password works unconfigured (generic 200)", r.status_code==200 and r.get_json()["success"])
dev=[l for l in cap.lines if "[password-reset]" in l]; check("reset URL logged to console instead of crashing", bool(dev) and "/reset-password/" in dev[0], str(cap.lines))
rt=re.search(r"/reset-password/([\w\-\.]+)",dev[0]).group(1)
r=app.test_client().get(f"/reset-password/{rt}"); check("…and the logged reset link opens the reset form", r.status_code==200 and "Choose a new password" in r.get_data(as_text=True))
# only one of the two env vars set
os.environ["RESEND_API_KEY"]="re_x"; cap.lines.clear(); reset_nl=cap.lines
c3,t3=fresh()
email_service._warned_unconfigured=False; cap.lines.clear(); post(c3,t3,"/forgot-password",{"email":"dev@uni.edu"},ip="1.1.1.2"); 
check("missing RESEND_FROM_EMAIL is named in the warning", any("missing RESEND_FROM_EMAIL" in l for l in cap.lines), str(cap.lines))
check("missing sender -> nothing sent", Sent.emails==[])
# production: the link must NOT be logged
reset(); configure(False); os.environ["RENDER"]="1"; email_service._warned_unconfigured=False
c4,t4=fresh(); post(c4,t4,"/forgot-password",{"email":"dev@uni.edu"},ip="2.2.2.2")
check("in production the reset URL is never logged", not any("/reset-password/" in l for l in cap.lines) and any("not configured" in l for l in cap.lines), str(cap.lines))
os.environ.pop("RENDER")

# ============ 3. password reset (configured) ============
print("\n== password reset ==")
reset(); configure(True); email_service._warned_unconfigured=False
c,t=fresh(); post(c,t,"/signup",{"email":"mia@uni.edu","password":PW},ip="3.3.3.3"); email_service.wait_for_pending(); Sent.emails.clear()
victim=app.test_client(); 
r=victim.post("/login",data={"email":"mia@uni.edu","password":PW},headers={"X-CSRF-Token":fresh()[1]}) if False else None
vc,vt_=fresh(); post(vc,vt_,"/login",{"email":"mia@uni.edu","password":PW},ip="3.3.3.4")   # a second, older session that must be signed out
check("session logged in before reset", vc.get("/dashboard").status_code==200)
old_hash=sql("select password_hash from users where email='mia@uni.edu'")[0]["password_hash"]; old_sv=sql("select session_version from users where email='mia@uni.edu'")[0]["session_version"]
a,ta=fresh(); r=post(a,ta,"/forgot-password",{"email":"MIA@uni.edu"}); email_service.wait_for_pending()
msg=r.get_json()["message"]
check("forgot-password -> generic 200", r.status_code==200 and "If an account exists" in msg)
check("exactly one reset email, to the right address, right subject", len(Sent.emails)==1 and Sent.emails[0]["to"]==["mia@uni.edu"] and "Reset your Syllabix password" in Sent.emails[0]["subject"])
m=Sent.emails[0]; link=last_link("reset-password")
check("email has HTML + plain-text parts both containing the link", bool(link) and f"/reset-password/{link}" in m["text"])
check("HTML email is dark + client-compat (color-scheme meta, bulletproof button, preheader)", 'name="color-scheme"' in m["html"] and 'bgcolor="#FAFAFA"' in m["html"] and "display:none;max-height:0" in m["html"])
x=app.test_client().get(f"/reset-password/{link}"); check("GET reset link -> form", x.status_code==200 and 'name="password"' in x.get_data(as_text=True))
rc,rt_=fresh()
r=post(rc,rt_,f"/reset-password/{link}",{"password":"short"}); check("weak password -> 400, password unchanged", r.status_code==400 and sql("select password_hash from users where email='mia@uni.edu'")[0]["password_hash"]==old_hash)
r=post(rc,rt_,f"/reset-password/{link}",{"password":NEWPW}); check("strong password -> 200 JSON", r.status_code==200 and r.get_json()["success"])
row=sql("select password_hash,email_verified,session_version from users where email='mia@uni.edu'")[0]
check("password hash replaced in Postgres", row["password_hash"]!=old_hash)
check("email_verified now TRUE (link proves control of the address)", row["email_verified"] is True)
check("session_version bumped", row["session_version"]==old_sv+1)
check("older session is signed out", vc.get("/dashboard").status_code in (302,401))
n,tn=fresh(); check("new password logs in", post(n,tn,"/login",{"email":"mia@uni.edu","password":NEWPW},ip="3.3.3.5").status_code==200)
n,tn=fresh(); check("old password no longer works", post(n,tn,"/login",{"email":"mia@uni.edu","password":PW},ip="3.3.3.6").status_code==401)
x=app.test_client().get(f"/reset-password/{link}"); check("link is single-use: reuse -> 400 'isn't valid'", x.status_code==400 and "isn’t valid" in x.get_data(as_text=True))
r=post(rc,rt_,f"/reset-password/{link}",{"password":NEWPW+"x"}); check("POST with a used link is refused (JSON 400)", r.status_code==400 and r.get_json()["code"]=="TOKEN_INVALID")
with app.app_context():
    uid=sql("select id from users where email='mia@uni.edu'")[0]["id"]; ph=sql("select password_hash from users where email='mia@uni.edu'")[0]["password_hash"]
    tk=email_service.make_reset_token(uid,ph)
old=email_service.RESET_MAX_AGE_SECONDS; email_service.RESET_MAX_AGE_SECONDS=0; time.sleep(1.1)
x=app.test_client().get(f"/reset-password/{tk}"); check("expired link -> 410 'expired'", x.status_code==410 and "expired" in x.get_data(as_text=True)); email_service.RESET_MAX_AGE_SECONDS=old
check("garbage link -> 400", app.test_client().get("/reset-password/garbage").status_code==400)
# enumeration + rate limits
reset(); configure(True)
a,ta=fresh(); r1=post(a,ta,"/forgot-password",{"email":"nobody@nowhere.com"}); email_service.wait_for_pending()
check("unknown email: identical response, no email sent", r1.status_code==200 and r1.get_json()["message"]==msg and Sent.emails==[])
reset(); configure(True)
codes=[post(a,ta,"/forgot-password",{"email":"mia@uni.edu"},ip=f"5.5.5.{i}").status_code for i in range(4)]
check("per-email limit: 3 requests/hour then 429 (even from new IPs)", codes==[200,200,200,429], str(codes))
reset(); codes=[post(a,ta,"/forgot-password",{"email":f"u{i}@x.com"},ip="6.6.6.6").status_code for i in range(11)]
check("per-IP limit: 10/hour then 429 (counts unknown emails too)", codes[:10]==[200]*10 and codes[10]==429, str(codes))
r=post(a,ta,"/forgot-password",{"email":"not-an-email"},ip="7.7.7.7"); check("invalid email -> 400", r.status_code==400)
r=post(a,ta,"/forgot-password",{"email":"keep@x.com"},ip="7.7.7.8",ajax=False)
r=a.post("/forgot-password",data={"email":"mia@uni.edu"},headers={"X-CSRF-Token":ta,"X-Forwarded-For":"7.7.7.9"}); b=r.get_data(as_text=True)
check("non-JS forgot-password renders the sent state with the generic message", r.status_code==200 and "If an account exists" in b)

# ============ 4. newsletter welcome + unsubscribe ============
print("\n== newsletter welcome + unsubscribe ==")
reset(); configure(True); email_service._warned_unconfigured=False
c,t=fresh()
r=c.post("/subscribe",data={"email":"News@Reader.com","csrf_token":t},headers={"X-Forwarded-For":"8.8.8.1"}); email_service.wait_for_pending()
check("/subscribe still redirects to /#updates (landing contract unchanged)", r.status_code==302 and r.headers["Location"].endswith("/#updates"))
check("newsletter welcome email queued once", len(Sent.emails)==1 and Sent.emails[0]["to"]==["news@reader.com"] and "on the list" in Sent.emails[0]["subject"])
h=Sent.emails[0].get("headers",{}); ulink=last_link("unsubscribe")
check("List-Unsubscribe + one-click List-Unsubscribe-Post headers present", ulink and ulink in h.get("List-Unsubscribe","") and h.get("List-Unsubscribe-Post")=="List-Unsubscribe=One-Click", str(h))
check("unsubscribe link also in the HTML and text bodies", f"/unsubscribe/{ulink}" in Sent.emails[0]["html"] and f"/unsubscribe/{ulink}" in Sent.emails[0]["text"])
check("contact synced to Resend as subscribed", Sent.contacts and Sent.contacts[0]["email"]=="news@reader.com" and Sent.contacts[0]["unsubscribed"] is False)
Sent.emails.clear(); c.post("/subscribe",data={"email":"news@reader.com","csrf_token":t},headers={"X-Forwarded-For":"8.8.8.2"}); email_service.wait_for_pending()
check("duplicate opt-in does NOT send a second welcome", Sent.emails==[])
# signup with newsletter box -> exactly ONE email
Sent.emails.clear(); s,st=fresh(); post(s,st,"/signup",{"email":"nina@uni.edu","password":PW,"newsletter":"true"},ip="8.8.8.3"); email_service.wait_for_pending()
check("signup + newsletter box sends exactly one email (welcome carries the opt-in + unsubscribe link)", len(Sent.emails)==1 and "/unsubscribe/" in Sent.emails[0]["html"] and "/verify-email/" in Sent.emails[0]["html"])
check("signup without the box has no unsubscribe line", (lambda: (Sent.emails.clear(), post(*fresh(),"/signup",{"email":"omar@uni.edu","password":PW},ip="8.8.8.4"), email_service.wait_for_pending(), "/unsubscribe/" not in Sent.emails[0]["html"])[-1])())
# unsubscribe
anon=app.test_client()
r=anon.get(f"/unsubscribe/{ulink}"); b=r.get_data(as_text=True)
check("GET unsubscribe shows a confirmation and changes nothing (safe against link prefetchers)", r.status_code==200 and "Unsubscribe?" in b and bool(sql("select 1 from newsletter_subscribers where email='news@reader.com'")))
Sent.updates.clear(); r=anon.post(f"/unsubscribe/{ulink}"); email_service.wait_for_pending()
check("POST (one-click, no CSRF token) unsubscribes", r.status_code==200 and "You’re unsubscribed" in r.get_data(as_text=True))
check("row removed from newsletter_subscribers", not sql("select 1 from newsletter_subscribers where email='news@reader.com'"))
check("Resend contact marked unsubscribed", any(u["email"]=="news@reader.com" and u["unsubscribed"] is True for u in Sent.updates), str(Sent.updates))
# user-level flag
with app.app_context(): ut=email_service.make_unsubscribe_token("nina@uni.edu")
check("nina has newsletter_subscribed TRUE before", sql("select newsletter_subscribed from users where email='nina@uni.edu'")[0]["newsletter_subscribed"] is True)
anon.post(f"/unsubscribe/{ut}")
check("users.newsletter_subscribed set to FALSE in Postgres", sql("select newsletter_subscribed from users where email='nina@uni.edu'")[0]["newsletter_subscribed"] is False)
check("account itself untouched by unsubscribing", bool(sql("select 1 from users where email='nina@uni.edu'")))
check("unsubscribing twice is harmless", anon.post(f"/unsubscribe/{ut}").status_code==200)
check("bad unsubscribe token -> 400 page (GET and POST)", anon.get("/unsubscribe/nope").status_code==400 and anon.post("/unsubscribe/nope").status_code==400)
Sent.emails.clear(); c.post("/subscribe",data={"email":"news@reader.com","csrf_token":t},headers={"X-Forwarded-For":"8.8.8.5"}); email_service.wait_for_pending()
check("re-subscribing after unsubscribing gets a fresh welcome", len(Sent.emails)==1)
# /api/newsletter
Sent.emails.clear(); r=post(c,t,"/api/newsletter",{"email":"api@reader.com"},ip="8.8.8.6"); email_service.wait_for_pending()
check("/api/newsletter also queues the welcome", r.status_code==200 and len(Sent.emails)==1)

# ============ 5. background (non-blocking) delivery ============
print("\n== background delivery ==")
reset(); configure(True); Sent.delay=2.0
c,t=fresh(); post(c,t,"/signup",{"email":"slow@uni.edu","password":PW},ip="4.0.0.1"); email_service.wait_for_pending(); Sent.emails.clear()
times=[]
for i in range(5):
    a,ta=fresh(); t0=time.perf_counter(); r=post(a,ta,"/forgot-password",{"email":"slow@uni.edu" if i<3 else f"x{i}@uni.edu"},ip=f"4.1.0.{i}"); times.append((time.perf_counter()-t0)*1000)
    reset_pending=None
print(f"     forgot-password with a 2s Resend delay: {', '.join(f'{x:.0f}ms' for x in times)}")
check("forgot-password responds in <150ms while Resend takes 2s", max(times)<150, f"max={max(times):.0f}ms")
check("the email had NOT been delivered yet when the response returned", Sent.emails==[])
t0=time.perf_counter(); email_service.wait_for_pending(); waited=time.perf_counter()-t0
check("…and is delivered in the background afterwards", len(Sent.emails)>=1 and waited>0.5, f"waited {waited:.1f}s")
# signup (includes scrypt hashing) overhead attributable to email
reset(); Sent.delay=2.0; sign=[]
for i in range(3):
    a,ta=fresh(); t0=time.perf_counter(); post(a,ta,"/signup",{"email":f"bg{i}@uni.edu","password":PW,"newsletter":"true"},ip=f"4.2.0.{i}"); sign.append((time.perf_counter()-t0)*1000)
print(f"     signup (incl. password hashing) with 2s Resend delay: {', '.join(f'{x:.0f}ms' for x in sign)}")
check("signup is not delayed by Resend (well under the 2s send time)", max(sign)<900, f"max={max(sign):.0f}ms")
email_service.wait_for_pending()
Sent.delay=0.0; Sent.fail=True
a,ta=fresh(); r=post(a,ta,"/forgot-password",{"email":"slow@uni.edu"},ip="4.3.0.1"); email_service.wait_for_pending()
check("Resend failing inside the thread: request still 200, error logged, no crash", r.status_code==200 and any("failed" in l.lower() for l in cap.lines), str(cap.lines[-2:]))
Sent.fail=False

# ============ 6. resend-verification (1 per 60 s) + banner ============
print("\n== resend-verification + banner ==")
reset(); configure(True)
c,t=fresh(); post(c,t,"/signup",{"email":"vera@uni.edu","password":PW},ip="2.0.0.1"); email_service.wait_for_pending(); Sent.emails.clear(); t=tok(c)
r1=c.post("/resend-verification",headers={"X-CSRF-Token":t,"X-Requested-With":"XMLHttpRequest","X-Forwarded-For":"2.0.0.1"}); email_service.wait_for_pending()
check("first resend -> 200 JSON + email sent", r1.status_code==200 and r1.get_json()["success"] and len(Sent.emails)==1 and "/verify-email/" in Sent.emails[0]["html"])
r2=c.post("/resend-verification",headers={"X-CSRF-Token":t,"X-Requested-With":"XMLHttpRequest","X-Forwarded-For":"2.0.0.1"}); j=r2.get_json()
check("second resend within 60s -> 429 with retry_after<=60 + Retry-After header", r2.status_code==429 and 0<j["retry_after"]<=60 and r2.headers.get("Retry-After"), str(j))
check("…and no second email went out", len(Sent.emails)==1)
check("resend requires login (JSON 401)", app.test_client().post("/resend-verification",headers={"X-CSRF-Token":"x","X-Requested-With":"XMLHttpRequest"}).status_code in (401,403))
configure(False); reset_ = None
with db.get_pool().connection() as cc: cc.execute("DELETE FROM auth_throttle")
r3=c.post("/resend-verification",headers={"X-CSRF-Token":t,"X-Requested-With":"XMLHttpRequest","X-Forwarded-For":"2.0.0.1"})
check("resend with email unconfigured -> 503 EMAIL_UNAVAILABLE (honest, no crash)", r3.status_code==503 and r3.get_json()["code"]=="EMAIL_UNAVAILABLE")
# banner partial
tpl='{% include "partials/verify_banner.html" %}'
b=c.get("/__banner").get_data(as_text=True)
check("banner renders for an unverified user, self-contained (no Alpine/Tailwind), with CSRF + endpoint", 'id="spvb"' in b and 'data-endpoint="/resend-verification"' in b and "Resend verification email" in b and "x-data" not in b and "Dismiss" in b)
check("banner is dismissible (sessionStorage) and has a no-JS form fallback", "sessionStorage" in b and 'method="POST" action="/resend-verification"' in b)
check("banner renders nothing for signed-out visitors", "spvb" not in app.test_client().get("/__banner").get_data(as_text=True))
with app.app_context(): vt2=email_service.make_verification_token("vera@uni.edu")
app.test_client().get(f"/verify-email/{vt2}")
check("banner renders nothing once the email is verified", "spvb" not in c.get("/__banner").get_data(as_text=True))

# ============ 7. pages ============
print("\n== pages ==")
cl=app.test_client()
for path,needle in [("/about","Your planner plans for a week that never happens."),("/forgot-password","Reset your password"),("/login","Forgot password?"),("/reset-password/garbage","This link isn’t valid"),("/unsubscribe/garbage","This link isn’t valid")]:
    r=cl.get(path); check(f"GET {path} renders", r.status_code in (200,400) and needle in r.get_data(as_text=True), f"{r.status_code}")
b=cl.get("/about").get_data(as_text=True)
check("/about: shared navbar anchors point at the landing page", all(f'href="/#{x}"' in b for x in ("demo","engine","how")))
check("/about: three principles present", all(x in b for x in ("Zero-Friction Capture","Context-Aware Pacing (Syllabix Intelligence)","Deterministic Control")))
check("/about: CTA -> live demo and free signup", 'href="/#demo"' in b and 'href="/signup"' in b)
check("/about: footer newsletter capture (same component + endpoint as landing)", 'x-data="newsletter"' in b and 'action="/subscribe"' in b and 'name="csrf_token"' in b)
check("/about: footer links Log in / Sign up / About / Privacy / Terms", all(f'href="/{x}"' in b for x in ("login","signup","about","privacy","terms")))
check("/login 'Forgot password?' now points at /forgot-password", 'href="/forgot-password"' in cl.get("/login").get_data(as_text=True))
check("old Cycle-1 route /resend-verification and /verify-email still present", "resend_verification" in app.view_functions and "verify_email" in app.view_functions)

print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)




