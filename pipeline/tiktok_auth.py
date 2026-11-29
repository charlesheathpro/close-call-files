"""One-time TikTok sign-in: print the authorize link, then trade the returned code for a refresh token.

  python3 pipeline/tiktok_auth.py link <client_key> <redirect_uri>
  python3 pipeline/tiktok_auth.py token <client_key> <client_secret> <redirect_uri> '<full redirected URL or code>'
The refresh token printed by `token` goes into the GitHub secret TIKTOK_REFRESH_TOKEN.
"""
import sys
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

if sys.argv[1] == "link":
    key, redirect = sys.argv[2], sys.argv[3]
    print("https://www.tiktok.com/v2/auth/authorize/?client_key=" + key + "&scope=user.info.basic,video.publish"
          "&response_type=code&state=ccf&redirect_uri=" + quote(redirect, safe=""))
else:
    key, secret, redirect, got = sys.argv[2:6]
    code = parse_qs(urlparse(got).query).get("code", [got])[0] if got.startswith("http") else got
    r = requests.post("https://open.tiktokapis.com/v2/oauth/token/", timeout=30, data={
        "client_key": key, "client_secret": secret, "code": unquote(code), "grant_type": "authorization_code",
        "redirect_uri": redirect}, headers={"Content-Type": "application/x-www-form-urlencoded"})
    j = r.json()
    print({k: j.get(k) for k in ("open_id", "scope", "expires_in", "refresh_expires_in")})
    print("TIKTOK_REFRESH_TOKEN =", j.get("refresh_token") or j)
