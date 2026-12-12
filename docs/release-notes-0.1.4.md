# Explicit Google sign-in links

- Start Google sign-in with start_google_login instead of implicitly launching a browser through a data request.
- Open the short-lived link in the browser profile you choose on the same machine and select the intended account. Check completion with google_login_status.
- Existing OAuth scopes, refresh behavior, named token locations and Application Default Credentials are unchanged. The launcher remains compatible with existing installations; restart Claude to pick up the published server version.
- Tests cover localhost OAuth callbacks with dummy credentials; real Google sign-in still needs an authorized end-to-end check.
