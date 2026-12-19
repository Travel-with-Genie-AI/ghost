# 👻 Ghost

**Let users browse anonymously, convert them when they're ready.**

Stop losing customers at the signup wall. Ghost turns anonymous visitors into authenticated users without breaking their flow.

```bash
# Install
bench get-app https://github.com/muneeb141/ghost
bench --site your-site install-app ghost
```

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Frappe](https://img.shields.io/badge/Frappe-v15+-orange.svg)](https://frappeframework.com)

---

## ⚡ Quick Start (3 minutes)

1. **Create OAuth Client** → Setup > Integrations > OAuth Client
2. **Enable Ghost** → Setup > Ghost Settings → Paste Client ID
3. **Done!** Test with curl:

```bash
curl -X POST http://your-site:8000/api/method/ghost.api.ghost.create_ghost_session
```

**What you get back:**
```json
{
  "user": "ghost_abc123@guest.local",
  "access_token": "...",    // Use this to make authenticated requests
  "refresh_token": "...",   // Use this to get new access tokens
  "expires_in": 3600        // Token valid for 1 hour
}
```

---

## 🎯 What Problem Does This Solve?

**Before Ghost:**
- User visits your site → Signup wall → 70% bounce
- Mobile app → Complex login flow → User drops off
- E-commerce → "Add to cart" requires account → Lost sale

**After Ghost:**
1. User arrives → Gets temporary "ghost" identity instantly
2. Browses, adds to cart, saves favorites → All tracked
3. Ready to checkout → Quick OTP → Becomes real user
4. **All data preserved!** Cart, favorites, browsing history

**Perfect for:**
- 🛒 E-commerce (browse → cart → checkout → sign up)
- 📱 Mobile apps (explore → authenticate when needed)
- 📰 Content platforms (read → save → register)
- 💼 SaaS (try features → upgrade → convert)

---

## 🚀 How It Works

```
Anonymous User
      ↓
Create Ghost Session  →  Get Bearer Token
      ↓
Browse, Add to Cart   →  Authenticated as ghost_abc123@guest.local
      ↓
Ready to Convert      →  Send OTP to email
      ↓
Enter OTP             →  Convert to user@example.com
      ↓
All cart data stays!  →  New tokens for real user
```

**Under the hood:**
- OAuth2 bearer tokens (industry standard, super secure)
- No cookies needed (perfect for mobile/SPAs)
- Tokens expire & refresh automatically
- Fast split conversion path:
  - **Rename path** when `real_email` does not exist (ghost user is renamed)
  - **Manual migration path** when `real_email` already exists (app-owned ghost data is reassigned, no heavy framework `User` merge)

---

## 📱 Frontend Integration (Copy-Paste Ready)

### JavaScript/React/Vue

```javascript
// 1. Create ghost on page load
const response = await fetch('/api/method/ghost.api.ghost.create_ghost_session', {
  method: 'POST'
});
const { access_token, refresh_token } = await response.json().message;
sessionStorage.setItem('token', access_token);

// 2. Make authenticated requests
fetch('/api/resource/Item', {
  headers: { 'Authorization': `Bearer ${sessionStorage.getItem('token')}` }
});

// 3. Convert when ready
// Send OTP
await fetch('/api/method/ghost.api.otp.send_otp', {
  method: 'POST',
  body: JSON.stringify({ email: 'user@example.com', purpose: 'Conversion' })
});

// Convert with OTP
await fetch('/api/method/ghost.api.ghost.convert_to_real_user', {
  method: 'POST',
  headers: {
    'Authorization': `Bearer ${token}`,
    'Content-Type': 'application/json'
  },
  body: JSON.stringify({
    ghost_email: 'ghost_xxx@guest.local',
    real_email: 'user@example.com',
    otp_code: '123456'
  })
});
// ✨ User converted! All data preserved!
```

---

## 🎮 Test It Out

We've included a **Bruno collection** with ready-to-run API tests:

```bash
# Open apps/ghost/bruno/ in Bruno
# Run tests in order:
1. Create Ghost Session  ✓
2. Refresh Token         ✓
3. Send OTP              ✓
4. Convert to Real User  ✓
```

[Full testing guide →](bruno/README.md)

---

## ⚙️ Configuration (The Important Bits)

**Ghost Settings** (Setup > Ghost Settings):

| Setting | What It Does | Default |
|---------|--------------|---------|
| **Client ID** | OAuth client (required!) | - |
| Access Token Expiry | How long before re-auth | 1 hour |
| Invalidate on Conversion | Revoke ghost tokens when converting | ✓ |
| Verify OTP on Conversion | Require email verification | ✓ |

**That's it!** Everything else has smart defaults.

---

## 🔐 Security (Yes, It's Production-Ready)

✅ **OAuth2 bearer tokens** (same as Google/Facebook)  
✅ **Short-lived access tokens** (1 hour, configurable)  
✅ **Token refresh** without re-login  
✅ **Automatic token revocation** on conversion  
✅ **Rate limiting** on all endpoints  
✅ **HTTPS support** (required in production)

**Mobile apps?** Works perfectly (no cookies needed).

### One-time codes

- Codes are stored only as a keyed hash (HMAC-SHA256 with the site's encryption key and the row name), never in clear. OTP rows are deleted after 7 days.
- A code allows 5 wrong guesses, then it is dead. A right code works once.
- One address gets at most one code every 30 seconds and 5 codes in 15 minutes (`Codes per address in 15 minutes` in Ghost Settings). `send_otp` answers 429 with `retry_in` (seconds) when asked too often.
- Per IP: `send_otp` 20 calls an hour, `auth.login` 30 an hour, `convert_to_real_user` 10 in 10 minutes.
- Codes always need an email address. `send_otp` and `auth.login` do not take phone numbers, and `validate_otp` is not an endpoint.
- `convert_to_real_user` converts only the caller's own ghost session, and only to a real email address of an enabled account.
- The sandbox code works only when site config has `ghost_otp_sandbox: 1` as well as the Ghost Settings switch.

### Phone sign-in (WhatsApp code)

A guest can sign in with a code sent to an Indian mobile number. It ships switched off.

**Switch:** Ghost Settings `Phone Sign-in` (`phone_login_mode`):

| Value | Who gets a code |
|---|---|
| `Off` (default) | Nobody. A code already sent is refused too. |
| `Test numbers` | Only the numbers in `Test Numbers` (one per line, `+91XXXXXXXXXX`). |
| `On` | Everyone with a `+91` mobile number. |

**Endpoints:**

| Endpoint | Caller | Answer |
|---|---|---|
| `GET /api/method/ghost.api.phone.options` | anyone | `{"message": {"whatsapp": true}}` only when the mode is `On`, else `false` |
| `POST /api/method/ghost.api.phone.send_code` `{phone, turnstile_token?}` | the ghost's bearer token | `{"message": {"sent": true, "expires_in": 600, "resend_in": 30}}` |
| `POST /api/method/ghost.api.phone.verify_code` `{phone, code, first_name?, last_name?}` | the same ghost | `{"message": {"user", "phone", "access_token", "refresh_token", "expires_in", "token_type", "conversion_mode", "message"}}` |

`phone` may be typed as `+91 98000 00001`, `09800000001`, `9800000001` and so on; answers use
`+91XXXXXXXXXX`. A caller with no session gets Frappe's 403 before the endpoint runs; every
other refusal is HTTP 400, or 429 for `wait` and `limit`, never 401, 403 or 5xx:

```json
{"message": "Please wait 21 seconds before asking for another code.", "error_code": "wait", "retry_in": 21}
```

| `error_code` | When |
|---|---|
| `not_guest` | The caller is not a ghost session (a signed-in user, or Guest). |
| `country` | Not an Indian mobile number (`+91`, 10 digits starting 6-9). |
| `off` | The mode does not allow this number. |
| `robot` | Turnstile is configured and the token is missing or wrong. |
| `wait` | Less than 30 s since the last code to this number or this session (429, `retry_in`). |
| `limit` | A limit below was reached (429, `retry_in`). |
| `invalid` | Wrong, expired, used or another session's code. The fifth wrong guess kills it. |
| `disabled` | The account that holds the number is disabled. |
| `staff` | The account that holds the number has System Manager. |
| `send_failed` | The sender failed, none is configured, or anything unexpected went wrong. |

The answer to `send_code` is the same whether or not an account holds the number.

**Lost answer:** if a sign-in worked but its answer never reached the browser, the browser still
holds the ghost's token, which now belongs to the account. `verify_code` from that account with
its own verified number answers like a sign-in, with fresh tokens and `conversion_mode:
"already_converted"`, and checks or uses no code. Any other caller that is not a ghost gets
`not_guest`.

**Limits** (`send_code`, checked in this order; the first that fails answers):

| Control | Value |
|---|---|
| Country | `+91`, 10 digits starting 6-9 |
| Mode | `phone_login_mode` |
| Turnstile | only when site config has `turnstile_secret_key`; fails closed |
| Wait | 30 s between codes, per number and per session |
| Per session | 5 codes an hour, 3 different numbers a day |
| Per IP | 10 codes an hour, 30 a day |
| Per number | 4 in 15 minutes; after 12 codes in 24 hours with no sign-in, 1 in 15 minutes (slow mode, with an alert) |

On top of these, Frappe's per-IP limits: `send_code` 30 calls an hour, `verify_code` 60 an hour.

**Which account a number opens:** the enabled user whose `verified_phone` is that number. If
there is none, the ghost becomes a new account `phone_<12 hex>@mobile.login` (the number is not
in the name). `verified_phone` and `phone_verified_at` are custom fields on User that only this
app writes, when a code is verified. `mobile_no` is never used to find an account: anyone can
type a number into it. On a verified sign-in the account gets `mobile_no` = the number, and any
other account that had typed the number loses it. `update_mobile_number` refuses a number
another account has verified, and refuses to change a verified account's number.

**The code** is 6 digits, lives 10 minutes, and belongs to the ghost session that asked for it:
another session asking for the same number neither cancels it nor uses up its guesses. The OTP
row holds keyed hashes of the code, the number and the IP, never any of them in clear. No code,
number or token is written to a log.

**Sender:** Ghost Settings `SMS Sender Function` (`sms_sender`) is called as
`fn(otp_code="123456", phone="+91XXXXXXXXXX", otp_name="<OTP row>")`. It must be in an installed
app. Any exception means "not sent": the code is dropped and the guest gets `send_failed`.

**Hooks** other apps can list in their `hooks.py`:

- `ghost_user_converted = ["app.module.fn"]`: `fn(ghost_email, real_email)` when a ghost signs
  in, by email or phone, to move what the guest made before signing in.
- `ghost_phone_verified = ["app.module.fn"]`: `fn(user, phone)` after a phone sign-in.
- `ghost_phone_alert = ["app.module.fn"]`: `fn(kind, detail)` for a team alert, at most once an
  hour per kind (today: `number in slow mode`; `detail` holds a hash prefix, never the number).

A hook that fails is logged and skipped; it never blocks the sign-in.

**Site config:** `turnstile_secret_key` (optional) turns the Cloudflare Turnstile check on for
`send_code`. Leave it unset until the website sends `turnstile_token`.

---

## 📚 Full Documentation

**Too much info above?** → [Full README →](docs/FULL_README.md)  
**Need API reference?** → [Bruno tests →](bruno/README.md)  
**Want examples?** → See Frontend Integration above ↑

---

## 🤔 Common Questions

**Q: Do I need to handle token refresh myself?**  
A: Yes, but it's one API call. Just call `/refresh_bearer_token` before expiry.

**Q: What happens to ghost user's cart when they convert?**  
A: Conversion preserves app-owned ghost data. New emails use rename conversion; existing emails use explicit app-level migration without generic `User` merge.

**Q: Can I use this in production?**  
A: Yes! OAuth2 tokens are industry-standard. Used in real ecommerce sites.

**Q: Mobile app support?**  
A: Perfect for mobile. No cookies, just tokens. Works on iOS/Android.

**Q: Is it GDPR compliant?**  
A: Yes. Ghost users auto-delete after expiry. Full data control.

---

## 🛠️ Troubleshooting

**"OAuth Client ID is required"**  
→ Create OAuth Client (Setup > Integrations), copy ID to Ghost Settings

**"Invalid token"**  
→ Token expired (1 hour). Call `/refresh_bearer_token` with refresh token.

**"OTP Code required"**  
→ Send OTP first: `/send_otp`, then include code in conversion request.

---

## 📊 What You Get

✅ Instant anonymous user sessions  
✅ OAuth2 bearer token authentication  
✅ OTP verification (email/SMS)  
✅ Seamless ghost → real user conversion  
✅ All data preserved on conversion  
✅ Token refresh for seamless UX  
✅ Auto-cleanup of expired ghosts  
✅ Rate limiting & security  
✅ Mobile-friendly (no cookies)  
✅ Production-ready  

---

## 🤝 Contributing

PRs welcome! 

**Quick start:**
```bash
git clone https://github.com/muneeb141/ghost
cd ghost
# Make changes, run tests
bench --site dev run-tests --app ghost
```

---

## 📜 License

MIT License - Use it however you want!

---

## 💬 Support

- 🐛 [Report Issues](https://github.com/muneeb141/ghost/issues)
- 💡 [Request Features](https://github.com/muneeb141/ghost/discussions)
- 📖 [Full Docs](docs/FULL_README.md)

---

**Made with ❤️ for the Frappe community**

*Stop losing users at the signup wall. Try Ghost today!*
