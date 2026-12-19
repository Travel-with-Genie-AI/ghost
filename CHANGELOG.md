# Changelog

## [Unreleased] - 2026-12-19

### Security
- `convert_to_real_user` converts only the caller's own ghost session. `ghost_email` from the request is ignored, and the target must be a real email address of an enabled account.
- One-time codes are stored as a keyed hash, die after 5 wrong guesses and work once.
- Sends are limited per address (30 seconds apart, 5 in 15 minutes) and per IP (`send_otp` 20 an hour, `auth.login` 30 an hour).
- Codes always need an email address: `allow_anonymous_otp` is no longer used, `send_otp` and `auth.login` refuse phone numbers, and `validate_otp` is no longer an endpoint.
- The sandbox code needs `ghost_otp_sandbox: 1` in site config.
- OTP rows older than 7 days are deleted daily. Migrate runs two patches: one empties stored codes and deletes OTP change history, one removes custom OTP permissions except System Manager.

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
