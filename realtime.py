"""Instagram realtime (MQTT over TLS) listener: Instagram pushes "a DM changed" to us, so the bot does not have
to ask the inbox over and over (that polling is what gets DMs blocked).

This is only a doorbell. When anything arrives, on_event(thread_id_or_None) is called and the engine fetches the inbox
once with its normal code. If this module fails for any reason the engine keeps polling like before (see
Engine._rt_healthy), so a bug here cannot make the bot deaf.

Protocol (the Instagram app's "MQTToT"): MQTT 3.1.1 packets over a TLS socket to edge-mqtt.facebook.com:443,
the CONNECT payload is a zlib-compressed thrift-compact struct with the cookie login, topic 146 delivers DM sync events
and a publish to topic 134 (with seq_id from the inbox) subscribes to them."""
import json
import re
import socket
import ssl
import struct
import threading
import time
import zlib

APP_ID = 567067343352427
TOPIC_MESSAGE_SYNC = "146"
TOPIC_IRIS_SUB = "134"
TOPIC_IRIS_SUB_RESP = "135"
THREAD_RE = re.compile(r"/direct_v2/threads/(\d+)")


# ------------------------------------------------------------ thrift compact writer (just what CONNECT needs)
def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _zigzag(n, bits=64):
    return _varint(((n << 1) ^ (n >> (bits - 1))) & ((1 << bits) - 1))


class Thrift:
    T_TRUE, T_FALSE, T_BYTE, T_I16, T_I32, T_I64, T_BIN, T_LIST, T_STRUCT = 1, 2, 3, 4, 5, 6, 8, 9, 12

    def __init__(self):
        self.b = bytearray()
        self.last = [0]

    def _head(self, fid, t):
        d = fid - self.last[-1]
        if 0 < d <= 15:
            self.b.append((d << 4) | t)
        else:
            self.b.append(t)
            self.b += _zigzag(fid, 16)
        self.last[-1] = fid

    def string(self, fid, s):
        self._head(fid, self.T_BIN)
        s = s.encode() if isinstance(s, str) else s
        self.b += _varint(len(s)) + s

    def i32(self, fid, v):
        self._head(fid, self.T_I32)
        self.b += _zigzag(v, 32)

    def i64(self, fid, v):
        self._head(fid, self.T_I64)
        self.b += _zigzag(v, 64)

    def byte(self, fid, v):
        self._head(fid, self.T_BYTE)
        self.b.append(v & 0xFF)

    def boolean(self, fid, v):
        self._head(fid, self.T_TRUE if v else self.T_FALSE)

    def list_i32(self, fid, vals):
        self._head(fid, self.T_LIST)
        if len(vals) < 15:
            self.b.append((len(vals) << 4) | self.T_I32)
        else:
            self.b.append(0xF0 | self.T_I32)
            self.b += _varint(len(vals))
        for v in vals:
            self.b += _zigzag(v, 32)

    def map_str(self, fid, d):
        self._head(fid, 11)
        self.b += _varint(len(d))
        if d:
            self.b.append(0x88)
            for k, v in d.items():
                for x in (k, v):
                    x = x.encode() if isinstance(x, str) else x
                    self.b += _varint(len(x)) + x

    def begin_struct(self, fid):
        self._head(fid, self.T_STRUCT)
        self.last.append(0)

    def end_struct(self):
        self.b.append(0)
        self.last.pop()

    def stop(self):
        self.b.append(0)
        return bytes(self.b)


# ------------------------------------------------------------ MQTT packets
def _mstr(s):
    s = s.encode() if isinstance(s, str) else s
    return struct.pack(">H", len(s)) + s


def _packet(first, body):
    n, rl = len(body), bytearray()
    while True:
        d = n % 128
        n //= 128
        rl.append(d | (0x80 if n else 0))
        if not n:
            break
    return bytes([first]) + bytes(rl) + body


def build_connect(user_id, device_id, user_agent, sessionid, app_version, language="en_US", session_id_int=None):
    """Field numbers and values follow the working open-source client (Nerixyz/instagram_mqtt)."""
    t = Thrift()
    t.string(1, device_id[:20])
    t.begin_struct(4)
    t.i64(1, int(user_id))
    t.string(2, user_agent)
    t.i64(3, 183)
    t.i64(4, 0)
    t.i32(5, 1)
    t.boolean(6, False)
    t.boolean(7, True)
    t.string(8, device_id)
    t.boolean(9, True)
    t.i32(10, 1)
    t.i32(11, 0)
    t.i64(12, session_id_int or (int(time.time() * 1000) & 0xFFFFFFFF))
    t.list_i32(14, [88, 135, 149, 150, 133, 146])      # topics the server pushes to us
    t.string(15, "cookie_auth")
    t.i64(16, APP_ID)
    t.string(20, "")                                   # deviceSecret
    t.byte(21, 3)                                      # clientStack
    t.end_struct()
    t.string(5, f"sessionid={sessionid}")
    t.map_str(10, {
        "app_version": app_version,
        "X-IG-Capabilities": "3brTvw==",
        "everclear_subscriptions": json.dumps({
            "inapp_notification_subscribe_comment": "17899377895239777",
            "inapp_notification_subscribe_comment_mention_and_reply": "17899377895239777",
            "video_call_participant_state_delivery": "17977239895057311",
            "presence_subscribe": "17846944882223835"}, separators=(",", ":")),
        "User-Agent": user_agent,
        "Accept-Language": language.replace("_", "-"),
        "platform": "android",
        "ig_mqtt_route": "django",
        "pubsub_msg_type_blacklist": "direct, typing_type",
        "auth_cache_enabled": "0",
    })
    payload = zlib.compress(t.stop())
    var = _mstr("MQTToT") + bytes([3, 0xC2]) + struct.pack(">H", 20)
    return _packet(0x10, var + payload)


def build_subscribe(pid, topic, qos=1):
    return _packet(0x82, struct.pack(">H", pid) + _mstr(topic) + bytes([qos]))


def build_publish(pid, topic, payload, qos=1):
    return _packet(0x30 | (qos << 1), _mstr(topic) + struct.pack(">H", pid) + payload)


def parse_packets(buf):
    """Yield (type, flags, body) for each complete MQTT packet at the start of buf; returns (packets, rest)."""
    out = []
    while len(buf) >= 2:
        i, mult, rl = 1, 1, 0
        while True:
            if i >= len(buf):
                return out, bytes(buf)
            d = buf[i]
            rl += (d & 0x7F) * mult
            i += 1
            if not d & 0x80:
                break
            mult *= 128
        if len(buf) < i + rl:
            break
        out.append((buf[0] >> 4, buf[0] & 0x0F, bytes(buf[i:i + rl])))
        buf = buf[i + rl:]
    return out, bytes(buf)


def decode_payload(data):
    for f in (lambda d: zlib.decompress(d), lambda d: d):
        try:
            return f(data).decode("utf-8", "replace")
        except Exception:
            continue
    return ""


# ------------------------------------------------------------ listener
class Realtime:
    """One account's realtime connection. on_event(thread_id|None) is called for every DM sync push (any thread);
    get_seq() returns (seq_id, snapshot_at_ms) from the inbox; log(text) reports state."""

    def __init__(self, cl, on_event, get_seq, log, proxy=None):
        self.cl, self.on_event, self.get_seq, self.log, self.proxy = cl, on_event, get_seq, log, proxy
        self.connected = False
        self.subscribed = False
        self.events = 0
        self.last_event = 0.0
        self.last_connect = 0.0
        self._stop = threading.Event()
        self._thread = None
        self._ws = None
        self._pid = 1

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass

    def _next_pid(self):
        self._pid = self._pid % 65000 + 1
        return self._pid

    def _run(self):
        fails = 0
        while not self._stop.is_set():
            try:
                self._session()
                fails = 0
            except Exception as e:
                fails += 1
                if fails in (1, 3, 10) or fails % 30 == 0:
                    self.log(f"realtime connection failed ({fails}): {type(e).__name__}: {str(e)[:160]}")
            self.connected = self.subscribed = False
            self._stop.wait(min(5 * (1 + fails), 120))

    def _connect_socket(self):
        host, port = "edge-mqtt.facebook.com", 443
        if self.proxy:
            import socks            # PySocks (installed with requests[socks])
            m = re.match(r"^(\w+)://(?:([^:@]*):([^@]*)@)?([^:/]+):(\d+)", self.proxy)
            if m:
                sock = socks.socksocket()
                sock.set_proxy(socks.SOCKS5 if m.group(1).startswith("socks") else socks.HTTP,
                               m.group(4), int(m.group(5)), username=m.group(2), password=m.group(3))
                sock.settimeout(30)
                sock.connect((host, port))
                return ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        sock = socket.create_connection((host, port), timeout=30)
        return ssl.create_default_context().wrap_socket(sock, server_hostname=host)

    def _session(self):
        cl = self.cl
        sid = cl.authorization_data.get("sessionid") if getattr(cl, "authorization_data", None) else None
        sid = sid or cl.sessionid
        sock = self._connect_socket()
        self._ws = sock
        try:
            sock.sendall(build_connect(cl.user_id, str(cl.phone_id), cl.user_agent, sid,
                                       cl.device_settings.get("app_version", ""), getattr(cl, "locale", "en_US")))
            buf, last_ping = b"", time.time()
            sock.settimeout(5)
            while not self._stop.is_set():
                try:
                    data = sock.recv(65536)
                    if not data:
                        raise ConnectionError("closed by server")
                except socket.timeout:
                    data = None
                if data:
                    buf += data
                    pkts, buf = parse_packets(buf)
                    for typ, flags, body in pkts:
                        if typ == 2:                                   # CONNACK
                            code = body[1] if len(body) > 1 else 255
                            if code != 0:
                                raise ConnectionError(f"CONNACK refused (code {code})")
                            seq, snap = self.get_seq()
                            sub = json.dumps({"seq_id": seq, "snapshot_at_ms": snap,
                                              "snapshot_app_version": self.cl.device_settings.get("app_version", "")}).encode()
                            sock.sendall(build_publish(self._next_pid(), TOPIC_IRIS_SUB, zlib.compress(sub)))
                            self.connected, self.last_connect = True, time.time()
                            self.log("realtime connected")
                        elif typ == 3:                                  # PUBLISH
                            tl = struct.unpack(">H", body[:2])[0]
                            topic, rest, qos = body[2:2 + tl].decode(errors="replace"), body[2 + tl:], (flags >> 1) & 3
                            if qos:
                                pid = rest[:2]
                                rest = rest[2:]
                                sock.sendall(_packet(0x40, pid))       # PUBACK
                            text = decode_payload(rest)
                            if topic != TOPIC_MESSAGE_SYNC and "theme" in text.lower():
                                self.log("realtime THEME event: " + text[:1500])
                                open("theme_events.log", "a").write(topic + " " + text + "\n")
                            self.log("realtime packet topic=%s %s" % (topic, text[:200])) if self.events < 5 and topic != TOPIC_MESSAGE_SYNC else None
                            if topic == TOPIC_MESSAGE_SYNC:
                                self.events += 1
                                self.last_event = time.time()
                                try:
                                    evs = json.loads(text)
                                except Exception:
                                    evs = None
                                if self.events <= 5:        # shape only, never message text
                                    self.log("realtime push #%d paths=%s" % (
                                        self.events, re.findall(r'"(?:path|op|delta_type)":\s*"([^"]{1,80})"', text)[:6]))
                                if "theme" in text.lower():
                                    self.log("realtime THEME event: " + text[:1500])
                                    open("theme_events.log", "a").write(text + "\n")
                                self.on_event(evs)
                            elif topic == TOPIC_IRIS_SUB_RESP:
                                try:
                                    ok = bool(json.loads(text).get("succeeded"))
                                except Exception:
                                    ok = False
                                if not ok:
                                    raise ConnectionError("subscription refused: " + text[:120])
                                self.subscribed = True
                                self.log("realtime subscribed: pushes active, inbox polling can stay off")
                        elif typ == 14:
                            raise ConnectionError("server disconnected")
                if time.time() - last_ping > 15:
                    sock.sendall(b"\xc0\x00")                          # PINGREQ
                    last_ping = time.time()
        finally:
            try:
                sock.close()
            except Exception:
                pass
