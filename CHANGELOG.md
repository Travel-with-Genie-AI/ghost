# Changelog

## [Unreleased] - 2026-12-19

### Security
- `convert_to_real_user` converts only the caller's own ghost session. `ghost_email` from the request is ignored, and the target must be a real email address of an enabled account, never Administrator or a System Manager account (HTTP 400).
- `auth.login` is removed. It signed a caller in to whatever account an email address resolved to, and the website never used it.
- One-time codes are stored as a keyed hash, die after 5 wrong guesses and work once. Only the newest code for an address is live. 10 wrong guesses for one address in 24 hours lock it for the rest of the 24 hours.
- Sends are limited per address and asker (30 seconds apart, 5 in 15 minutes), per address (12 in 15 minutes) and per IP (`send_otp` 20 an hour). Sends to one address run one at a time, so parallel requests cannot pass the count together.
- A code whose email could not be sent is expired. Code emails are emptied in the Email Queue once sent.
- Codes always need an email address: `allow_anonymous_otp` is no longer used, `send_otp` refuses phone numbers, and `validate_otp` is no longer an endpoint.
- The sandbox code needs `ghost_otp_sandbox: 1` in site config.
- OTP rows older than 7 days are deleted daily. Migrate runs three patches: one hashes live codes, empties stored ones and deletes OTP change history; one removes custom OTP permissions except System Manager; one deletes sent code emails from the Email Queue.

## [2.0.0] - 2026-02-08

### Changed
- **BREAKING**: Switched authentication method to OAuth2.
- Ghost sessions now return OAuth bearer tokens instead of API keys.
- All endpoints updated to require `Authorization: Bearer <token>` header.

### Added
- New `refresh_bearer_token` endpoint for token renewal.
- Token rotation on refresh (old tokens revoked).
- Automatic token invalidation on ghost-to-real user conversion.
- OAuth Token Settings tab in Ghost Settings with configurable expiration.
    - Access token expiry: 3600s (1 hour) default.
    - Refresh token expiry: 30 days default.
