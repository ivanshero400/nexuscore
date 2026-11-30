import copy
import json
import ssl
import unittest
from unittest.mock import Mock, patch

from adapter import (ConfigError, Failure, MAX_UPDATES, Settings, Transport, command,
                     core_origin, integer, poll_once)


def config(**changes):
    # Inert local fixture strings. Nothing is sent to either real service.
    env = {"TELEGRAM_BOT_TOKEN": "234:" + "X"*35, "NEXUS_URL":"http://127.0.0.1:8080",
           "NEXUS_PROJECT_ID":"a"*24,"NEXUS_FUNCTION_KEY":"b"*43,"NEXUS_FUNCTION_NAME":"double",
           "TELEGRAM_ALLOWED_USER_IDS":"42,314"}
    return Settings.load({**env, **changes})


def update(number, text="/command -2 +3", user=42):
    return {"update_id":number,"message":{"chat":{"id":user,"type":"private"},
            "from":{"id":user,"is_bot":False},"text":text}}


class LocalTest(unittest.TestCase):
    def setUp(self):
        net = patch("socket.create_connection",side_effect=AssertionError("network disabled in adapter tests"))
        net.start()
        self.addCleanup(net.stop)


class DispatchTest(LocalTest):
    def test_config_scopes_and_host(self):
        self.assertEqual(config().users, {42,314})
        self.assertEqual(core_origin("http://localhost:8080").host, "127.0.0.1")
        self.assertEqual(core_origin("http://[::1]:8080").host, "::1")
        self.assertEqual(core_origin("https://service.example.test").port, 443)
        for bad in ("file:///x","http://service.example.test","https://a.example.test/redirect",
                    "https://user@host","https://host?x","http://127.0.0.1#x","https://host:65599"):
            with self.subTest(origin=bad), self.assertRaises(ConfigError):
                core_origin(bad)
        for change in ({"TELEGRAM_ALLOWED_USER_IDS":""},{"TELEGRAM_ALLOWED_USER_IDS":"1,-9"},
                       {"TELEGRAM_ALLOWED_USER_IDS":"1,true"},{"NEXUS_FUNCTION_NAME":"a/b"},
                       {"NEXUS_PROJECT_ID":"../x"},{"TELEGRAM_BOT_TOKEN":"invalid"},
                       {"NEXUS_FUNCTION_KEY":"invalid"}):
            with self.assertRaises(ConfigError):
                config(**change)

    def test_only_private_human_single_command(self):
        valid = update(2)
        self.assertEqual(command(valid,{42}), (42,["-2","3"]))
        self.assertEqual(command(update(1,"/command"),{42}), (42,[]))
        for text in ("other", "/command@test 1", "/other 1","/command two",
                     "/command 2\n3","/command 9223372036854775808","/command " + "1 "*9):
            self.assertIsNone(command(update(2,text),{42}))
        for edit in ({"forward_origin":{}},{"via_bot":{}},{"sender_chat":{}},{"business_connection_id":"1"},
                     {"chat":{"id":42,"type":"group"}},{"chat":{"id":314,"type":"private"}},
                     {"from":{"id":42,"is_bot":True}},{"from":{"id":True,"is_bot":False}},
                     {"from":{"id":42}},{"text":None}):
            other=copy.deepcopy(valid)
            other["message"].update(edit)
            self.assertIsNone(command(other,{42}))
        self.assertIsNone(command(update(3,user=777),{42}))
        self.assertIsNone(command({"update_id":2,"edited_message":valid["message"]},{42}))
        self.assertIsNone(command({"update_id":2,"channel_post":valid["message"]},{42}))
        self.assertEqual(integer("-9223372036854775808"), "-9223372036854775808")
        self.assertEqual(integer("9223372036854775807"), "9223372036854775807")
        self.assertIsNone(integer("result from upstream"))
        self.assertIsNone(integer(42))

    def test_updates_advance_in_order_and_ignore_unsupported_messages(self):
        api=Mock()
        api.updates.return_value=[update(12,"/command 3"),update(10,"/command 1"),update(11,"ignore"),
                                  update(10,"/command 1"),update(8,"/command 9")]
        api.invoke.side_effect=["2","6"]
        self.assertEqual(poll_once(api,{42},9),13)
        self.assertEqual([entry.args for entry in api.invoke.call_args_list],[(["1"],),(["3"],)])
        self.assertEqual([entry.args for entry in api.reply.call_args_list],[(42,"2"),(42,"6")])
        api.updates.return_value=[]
        self.assertIsNone(poll_once(api,{42},13))
        api.updates.assert_called_with(13)

    def test_retries_keep_the_same_update_and_respect_rate_limit(self):
        api,sleep=Mock(),Mock()
        api.updates.side_effect=[Failure(503,transient=True),[update(20)]]
        api.invoke.side_effect=[Failure(429,transient=True,delay=7),"2"]
        api.reply.side_effect=[Failure(429,transient=True,delay=11),None]
        with self.assertLogs("nexus.telegram",level="WARNING"):
            self.assertEqual(poll_once(api,{42},20,sleep),21)
        pauses=[call.args[0] for call in sleep.call_args_list]
        self.assertEqual(len(pauses),3)
        self.assertEqual(pauses[1:],[7,11])
        self.assertEqual(api.updates.call_count,2)
        self.assertEqual(api.invoke.call_count,2)
        self.assertEqual(api.reply.call_count,2)

    def test_uncertain_reply_not_resent_and_bad_arity_not_sent(self):
        api=Mock()
        api.updates.return_value=[update(2),update(3)]
        api.invoke.side_effect=["4",Failure(400)]
        api.reply.side_effect=Failure(transient=True)
        with self.assertLogs("nexus.telegram",level="WARNING"):
            self.assertEqual(poll_once(api,{42}),4)
        api.reply.assert_called_once_with(42,"4")

    def test_invalid_core_credentials_stop_without_processing_later_updates(self):
        api=Mock()
        api.updates.return_value=[update(3),update(4)]
        api.invoke.side_effect=Failure(403)
        with self.assertRaises(Failure):
            poll_once(api,{42})
        api.invoke.assert_called_once()
        api.reply.assert_not_called()


class TransportTest(LocalTest):

    def make_response(self, connection, status, body, retry=None):
        response=connection.return_value.getresponse.return_value
        response.status=status
        response.read.return_value=body
        response.getheader.return_value=retry
        return response

    def test_telegram_request_is_pinned_and_unauthenticated_by_core_key(self):
        cfg=config()
        api=Transport(cfg)
        with patch("adapter.http.client.HTTPSConnection") as tls:
            self.make_response(tls,200,b'{"ok":true,"result":[]}')
            self.assertEqual(api.updates(24),[])
            self.assertEqual(tls.call_args.args,("api.telegram.org",443))
            ctx=tls.call_args.kwargs["context"]
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.verify_mode,ssl.CERT_REQUIRED)
            method,path,wire,headers=tls.return_value.request.call_args.args
            self.assertEqual((method,path),("POST","/bot"+cfg.token+"/getUpdates"))
            self.assertEqual(json.loads(wire),{"limit":MAX_UPDATES,"timeout":8,"offset":24,"allowed_updates":["message"]})
            self.assertNotIn("Authorization",headers)
            self.make_response(tls,200,b'{"ok":true,"result":{}}')
            api.reply(42,"-4")
            self.assertEqual(json.loads(tls.return_value.request.call_args.args[2]),{"chat_id":42,"text":"-4"})

    def test_core_request_is_fixed_and_preserves_integer_strings(self):
        cfg=config()
        api=Transport(cfg)
        with patch("adapter.http.client.HTTPConnection") as local:
            response=self.make_response(local,200,b'{"result":"-9223372036854775808"}')
            self.assertEqual(api.invoke(["-2"]),"-9223372036854775808")
            method,path,wire,headers=local.return_value.request.call_args.args
            self.assertEqual(path,"/v1/projects/"+cfg.project+"/functions/double")
            self.assertEqual(method,"POST")
            self.assertEqual(json.loads(wire),{"args":["-2"]})
            self.assertEqual(headers["Authorization"],"Bearer "+cfg.key)
            self.assertNotIn(cfg.token,str((headers,path)))
            response.read.assert_called_once_with(8193)
            response.read.return_value=b'{"result":"oops"}'
            with self.assertRaises(Failure):
                api.invoke([])

    def test_disabled_core_worker_stops_without_retry_or_reply(self):
        api = Transport(config())
        sleep = Mock(side_effect=AssertionError("disabled worker was retried"))
        with patch("adapter.http.client.HTTPConnection") as local, \
             patch.object(api, "updates", return_value=[update(4), update(5)]), \
             patch.object(api, "reply") as reply:
            body = {"error": {"code": "worker_disabled", "message": api.settings.key}}
            self.make_response(local, 503, json.dumps(body).encode())
            with self.assertRaises(Failure) as raised:
                poll_once(api, {42}, sleep=sleep)
        self.assertEqual(raised.exception.status, 503)
        self.assertFalse(raised.exception.transient)
        self.assertNotIn(api.settings.key, str(raised.exception))
        local.assert_called_once()
        sleep.assert_not_called()
        reply.assert_not_called()

    def test_other_core_503s_retry_and_suppress_remote_messages(self):
        api = Transport(config())
        for error in ({"code": "worker_unavailable"}, {"code": "future_code"}, {}):
            with self.subTest(error=error), patch("adapter.http.client.HTTPConnection") as local, \
                 patch.object(api, "updates", return_value=[update(4)]), patch.object(api, "reply") as reply:
                message = "worker_disabled " + api.settings.key
                unavailable = Mock(status=503)
                unavailable.read.return_value = json.dumps({"error": {**error, "message": message}}).encode()
                recovered = Mock(status=200)
                recovered.read.return_value = b'{"result":"7"}'
                local.return_value.getresponse.side_effect = [unavailable, recovered]
                sleep = Mock()
                with self.assertLogs("nexus.telegram", level="WARNING") as logs:
                    self.assertEqual(poll_once(api, {42}, sleep=sleep), 5)
                sleep.assert_called_once()
                reply.assert_called_once_with(42, "7")
                self.assertNotIn(api.settings.key, " ".join(logs.output))
                self.assertNotIn("worker_disabled", " ".join(logs.output))

    def test_telegram_503_ignores_nexus_error_codes(self):
        api = Transport(config())
        with patch("adapter.http.client.HTTPSConnection") as tls:
            self.make_response(tls, 503, b'{"ok":false,"error":{"code":"worker_disabled"}}')
            with self.assertRaises(Failure) as raised:
                api.updates(None)
        self.assertTrue(raised.exception.transient)

    def test_throttling_boundaries_and_unsafe_responses(self):
        api=Transport(config())
        with patch("adapter.http.client.HTTPSConnection") as tls:
            self.make_response(tls,429,b'{"ok":false,"error_code":429,"parameters":{"retry_after":17}}',"11")
            with self.assertRaises(Failure) as raised:
                api.updates(None)
            self.assertEqual((raised.exception.status,raised.exception.delay,raised.exception.transient),(429,17,True))
            self.make_response(tls,302,b"body with private data")
            with self.assertRaises(Failure) as redirected:
                api.updates(None)
            self.assertFalse(redirected.exception.transient)
            self.assertEqual(tls.call_count,2)
            self.assertNotIn(api.settings.token,str(redirected.exception))
            self.make_response(tls,200,b"x"*262145)
            with self.assertRaises(Failure):
                api.updates(None)
            invalid=[{"update_id":True}]
            for result in (invalid,[],[{"update_id":1}]*(MAX_UPDATES+1)):
                self.make_response(tls,200,json.dumps({"ok":True,"result":result}).encode())
                if result:
                    with self.assertRaises(Failure):
                        api.updates(None)
                else:
                    self.assertEqual(api.updates(None),[])

    def test_reply_boundary_rejects_nonallowlisted_id_or_unclean_result(self):
        api = Transport(config())
        with patch("adapter.http.client.HTTPSConnection") as tls:
            for user, result in ((777,"42"), (42,"arbitrary text"), (42,None), (42,"+00042")):
                with self.assertRaises(Failure):
                    api.reply(user,result)
            tls.assert_not_called()

    def test_invalid_certificate_is_terminal(self):
        api=Transport(config())
        with patch("adapter.http.client.HTTPSConnection") as tls:
            tls.return_value.request.side_effect=ssl.SSLCertVerificationError("secret-like detail")
            with self.assertRaises(Failure) as e:
                api.updates(None)
            self.assertFalse(e.exception.transient)
            self.assertNotIn("detail",str(e.exception))


if __name__ == "__main__":
    unittest.main()
