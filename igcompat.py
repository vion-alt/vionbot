"""The one Instagram client the bot uses: instagrapi (synchronous), plus a small helper to share the session.

The engine is thread based, so a synchronous library fits it directly: no event loop, no second library, no
exception translation. `Client` is instagrapi's own client with two additions:
  - request_timeout = 0: the library's built-in pause after each request is off (the bot paces itself)
  - prime(): after the sessionid / authorization is set, give the HTTP session the same cookie and headers the app sends
"""
import instagrapi


class Client(instagrapi.Client):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.request_timeout = 0

    def prime(self):
        """Call after authorization_data (sessionid / ds_user_id) is set."""
        pk = str(self.authorization_data.get("ds_user_id") or self.user_id)
        self.private.cookies.set("ds_user_id", pk)
        self.private.headers.update(self.base_headers)
        self.private.headers.update({"Authorization": self.authorization})
