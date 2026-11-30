#!/usr/bin/env python3
"""Forward one Telegram command to one configured NexusCore integer function."""
import http.client
import ipaddress
import json
import logging
import os
import random
import re
import ssl
import sys
import time
from dataclasses import dataclass
from urllib.parse import urlsplit


LOG = logging.getLogger("nexus.telegram")
I64 = re.compile(r"[+-]?[0-9]{1,19}\Z")
MAX_USER_ID = (1 << 52) - 1
MAX_UPDATES = 8


class ConfigError(ValueError):
    pass


class Failure(Exception):
    def __init__(self, status=0, *, transient=False, delay=0):
        # Do not include remote URLs, exception text, bodies, or tokens.
        super().__init__("request failed")
        self.status = status
        self.transient = transient
        self.delay = delay


class WorkerDisabled(Failure):
    """The core requires operator configuration before functions can run."""


@dataclass(frozen=True)
class Origin:
    scheme: str
    host: str
    port: int


def core_origin(raw):
    if not raw or not raw.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in raw) or any(c in raw for c in "?#\\%"):
        raise ConfigError("Invalid NEXUS_URL")
    try:
        u = urlsplit(raw)
        host, port = u.hostname, u.port
    except ValueError:
        raise ConfigError("Invalid NEXUS_URL") from None
    if not host or u.username is not None or u.password is not None or u.path not in ("", "/") or u.scheme not in ("http","https"):
        raise ConfigError("NEXUS_URL must be an HTTP(S) origin")
    if port == 0:
        raise ConfigError("Invalid NEXUS_URL port")
    if u.scheme == "http":
        if host == "localhost":
            host = "127.0.0.1"
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ConfigError("Plain HTTP requires a loopback NEXUS_URL")
    return Origin(u.scheme, host, port or (443 if u.scheme == "https" else 80))


@dataclass(frozen=True, repr=False)
class Settings:
    token: str
    core: Origin
    project: str
    key: str
    function: str
    users: frozenset

    @classmethod
    def load(cls, env):
        def setting(name, pattern):
            value = env.get(name, "")
            if not re.fullmatch(pattern, value):
                raise ConfigError("Missing or invalid " + name)
            return value

        raw_users = env.get("TELEGRAM_ALLOWED_USER_IDS", "")
        parts = raw_users.split(",")
        if not 1 <= len(parts) <= 256:
            raise ConfigError("Invalid TELEGRAM_ALLOWED_USER_IDS")
        users = set()
        for part in parts:
            user = part.strip()
            if not re.fullmatch(r"[1-9][0-9]{0,15}", user) or int(user) > MAX_USER_ID:
                raise ConfigError("Invalid TELEGRAM_ALLOWED_USER_IDS")
            users.add(int(user))
        return cls(setting("TELEGRAM_BOT_TOKEN", r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,128}"),
                   core_origin(env.get("NEXUS_URL", "")),
                   setting("NEXUS_PROJECT_ID", r"[0-9a-f]{24}"),
                   setting("NEXUS_FUNCTION_KEY", r"[A-Za-z0-9_-]{43}"),
                   setting("NEXUS_FUNCTION_NAME", r"[a-z][a-z0-9_]{0,47}"),
                   frozenset(users))


def integer(value):
    if not isinstance(value, str) or not I64.fullmatch(value):
        return None
    n = int(value)
    return str(n) if -(1 << 63) <= n < (1 << 63) else None


def command(update, allowed):
    msg = update.get("message")
    if not isinstance(msg, dict) or set(update) != {"update_id","message"}:
        return None
    if any(k in msg for k in ("forward_origin","forward_date","via_bot","sender_chat","sender_business_bot","business_connection_id")):
        return None
    chat, sender, text = msg.get("chat"), msg.get("from"), msg.get("text")
    if not isinstance(chat, dict) or not isinstance(sender, dict) or not isinstance(text, str):
        return None
    user = sender.get("id")
    if (type(user) is not int or user not in allowed or sender.get("is_bot") is not False
            or chat.get("type") != "private" or type(chat.get("id")) is not int or chat["id"] != user):
        return None
    if len(text) > 192 or not re.fullmatch(r"/command(?:[ \t]+[+-]?[0-9]{1,19}){0,8}", text):
        return None
    args = [integer(part) for part in text.split()[1:]]
    return None if None in args else (user, args)


def cooldown(value):
    if type(value) is int or (isinstance(value,str) and re.fullmatch(r"[0-9]{1,10}", value)):
        seconds = int(value)
        if seconds > 86400:
            raise Failure()  # Operator intervention for an unexpectedly long delay.
        return max(0, seconds)
    return 0


def remote_failure(status, delay):
    return Failure(status, transient=status in (408,425,429) or 500 <= status <= 599, delay=delay)


class Transport:
    def __init__(self, settings):
        self.settings = settings
        self.tls = ssl.create_default_context()

    def post(self, origin, path, body, *, key=None, timeout=6, ceiling=8192, telegram=False):
        # http.client connects directly, ignores proxy environment settings and
        # never follows a redirect. Telegram and core credentials stay separate.
        if origin.scheme == "https":
            connection = http.client.HTTPSConnection(origin.host, origin.port, timeout=timeout, context=self.tls)
        else:
            connection = http.client.HTTPConnection(origin.host, origin.port, timeout=timeout)
        try:
            headers = {"Content-Type":"application/json", "Accept":"application/json"}
            if key is not None:
                headers["Authorization"] = "Bearer " + key
            connection.request("POST", path, json.dumps(body,separators=(",",":")).encode(), headers)
            response = connection.getresponse()
            status = response.status
            if 300 <= status < 400:
                raise Failure(status)
            delay = cooldown(response.getheader("Retry-After")) if status == 429 else 0
            raw = response.read(ceiling+1)
            if len(raw) > ceiling:
                raise Failure(status)
            try:
                doc = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                if not 200 <= status < 300:
                    raise remote_failure(status,delay) from None
                raise Failure(status) from None
            if not telegram and status == 503 and isinstance(doc, dict):
                error = doc.get("error")
                if isinstance(error, dict) and error.get("code") == "worker_disabled":
                    raise WorkerDisabled(status)
            if telegram and isinstance(doc,dict) and doc.get("ok") is False:
                code = doc.get("error_code")
                if 200 <= status < 300 and type(code) is int and 400 <= code <= 599:
                    status = code
                parameters = doc.get("parameters")
                if status == 429 and isinstance(parameters,dict):
                    delay = max(delay,cooldown(parameters.get("retry_after")))
            if not 200 <= status < 300:
                raise remote_failure(status,delay)
            if not isinstance(doc,dict) or (telegram and doc.get("ok") is not True):
                raise Failure(status)
            return doc
        except ssl.SSLCertVerificationError:
            raise Failure() from None
        except (OSError,http.client.HTTPException):
            raise Failure(transient=True) from None
        finally:
            connection.close()

    def _telegram(self, method, body):
        poll = method == "getUpdates"
        return self.post(Origin("https","api.telegram.org",443),
                         "/bot"+self.settings.token+"/"+method,body,
                         telegram=True,timeout=14 if poll else 6,ceiling=262144 if poll else 16384)

    def updates(self, offset):
        body = {"timeout":8,"limit":MAX_UPDATES,"allowed_updates":["message"]}
        if offset is not None:
            body["offset"] = offset
        result = self._telegram("getUpdates",body).get("result")
        if not isinstance(result,list) or len(result)>MAX_UPDATES:
            raise Failure()
        for update in result:
            if not isinstance(update,dict) or type(update.get("update_id")) is not int or not 0 <= update["update_id"] < (1 << 63)-1:
                raise Failure()
        return result

    def invoke(self, args):
        cfg = self.settings
        path = "/v1/projects/"+cfg.project+"/functions/"+cfg.function
        result = integer(self.post(cfg.core,path,{"args":args},key=cfg.key).get("result"))
        if result is None:
            raise Failure()
        return result

    def reply(self, user, result):
        if type(user) is not int or user not in self.settings.users or integer(result) != result or result is None:
            raise Failure()
        self._telegram("sendMessage",{"chat_id":user,"text":result})


def retry(action, stage, sleep=time.sleep, *, retry_uncertain=True):
    # Only static stage names and status codes are logged.
    backoff = 1
    while True:
        try:
            return action()
        except Failure as err:
            if not err.transient or (not retry_uncertain and err.status != 429):
                raise
            wait = max(err.delay, min(60, backoff + random.random()))
            LOG.warning("%s temporarily unavailable (status %d), retrying in %.1fs",stage,err.status,wait)
            sleep(wait)
            backoff = min(60, backoff * 2)


def poll_once(api, allowed, offset=None, sleep=time.sleep):
    updates = retry(lambda: api.updates(offset),"poll",sleep)
    if not updates:
        # The previous offset was acknowledged by this successful poll. Omit it
        # on idle polls: Telegram may choose a new random ID after a quiet week.
        return None
    for update in sorted(updates,key=lambda u:u["update_id"]):
        uid = update["update_id"]
        if offset is not None and uid < offset:
            continue
        request = command(update,allowed)
        if request is not None:
            user,args = request
            try:
                result = retry(lambda: api.invoke(args),"function",sleep)
            except Failure as err:
                if err.status not in (400,422):
                    raise
                LOG.info("Ignored rejected function arguments")
            else:
                try:
                    retry(lambda: api.reply(user,result),"reply",sleep,retry_uncertain=False)
                except Failure as err:
                    if err.transient:
                        LOG.warning("Reply delivery uncertain; advancing past this update")
                    elif err.status in (400,403):
                        LOG.info("Telegram rejected the reply")
                    else:
                        raise
        offset = uid+1
    return offset


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        cfg = Settings.load(os.environ)
        transport,offset = Transport(cfg),None
        while True:
            offset = poll_once(transport,cfg.users,offset)
    except ConfigError as err:
        LOG.error("%s",err)
    except WorkerDisabled:
        LOG.error("NexusCore function worker is disabled (503). Enable the worker and restart the adapter.")
    except Failure as err:
        LOG.error("Adapter stopped after a permanent upstream failure (status %d)",err.status)
    except KeyboardInterrupt:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
