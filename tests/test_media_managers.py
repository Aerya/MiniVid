import json
import os
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from media_managers import QBittorrentClient, RutorrentClient, TorrentClientError


class FakeTorrentServer(BaseHTTPRequestHandler):
    deleted = []
    duplicate_qbit = False
    alias_qbit = False
    deleted_qbit_hashes = set()
    deleted_rutorrent_hashes = set()

    def log_message(self, *_args):
        pass

    def _send(self, payload, content_type="application/json"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        type(self).last_cookie = self.headers.get("Cookie", "")
        path = urllib.parse.urlsplit(self.path)
        if path.path == "/api/v2/app/version":
            return self._send(b"5.1.2", "text/plain")
        if path.path == "/api/v2/torrents/info":
            torrents = [{
                "hash": "abc123",
                "name": "video.mkv",
                "content_path": "/downloads/video.mkv",
                "save_path": "/downloads",
                "added_on": 1700000000,
                "seeding_time": 7200,
                "ratio": 2.5,
                "num_leechs": 3,
                "num_seeds": 4,
                "num_incomplete": 30,
                "num_complete": 40,
                "state": "stalledUP",
                "total_size": 123,
            }]
            if self.duplicate_qbit:
                torrents.append({**torrents[0], "hash": "abc456", "name": "copie-video.mkv", "ratio": 1.25})
            if self.alias_qbit:
                torrents.append({
                    **torrents[0],
                    "hash": "alias789",
                    "name": "video.mkv",
                    "content_path": "/downloads/cross-seed/video.mkv",
                    "save_path": "/downloads/cross-seed",
                })
            torrents = [torrent for torrent in torrents if torrent["hash"] not in self.deleted_qbit_hashes]
            return self._send(torrents)
        if path.path == "/api/v2/torrents/files":
            return self._send([{"name": "video.mkv", "size": 123}])
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        data = urllib.parse.parse_qs(self.rfile.read(length).decode())
        if self.path == "/api/v2/auth/login":
            if data.get("username") == ["modern"]:
                self.send_response(204)
                self.send_header("Set-Cookie", "QBT_SID_8080=modern-session; Path=/")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            username = data.get("username", [""])[0]
            if username != "no-cookie":
                cookie_name = {"hydranos": "SID", "wrong-cookie": "XSID", "refused": "SID"}.get(username, "QBT_SID")
                self.send_header("Set-Cookie", f"{cookie_name}=legacy-session; Path=/")
            self.end_headers()
            self.wfile.write(b"Fails." if username == "refused" else b"Ok.")
            return
        if self.path == "/api/v2/torrents/delete":
            self.deleted.append(data)
            self.deleted_qbit_hashes.update(data.get("hashes", [""])[0].split("|"))
            return self._send(b"", "text/plain")
        if self.path == "/rutorrent/plugins/httprpc/action.php":
            mode = data.get("mode", [""])[0]
            if mode == "list":
                values = [0] * 35
                values[4] = "video.mkv"
                values[5] = 123
                values[9] = 1000
                values[10] = 2500
                values[17] = 3
                values[18] = 4
                values[21] = 1700000200
                values[25] = "/downloads/video.mkv"
                values[26] = 1700000000
                values[28] = 1
                torrents = {} if "DEF456" in self.deleted_rutorrent_hashes else {"DEF456": values}
                return self._send({"t": torrents, "cid": 1})
            if mode == "removewithdata":
                self.deleted.append(data)
                self.deleted_rutorrent_hashes.add(data.get("hash", [""])[0])
                return self._send([0])
        self.send_error(404)


class TorrentClientsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeTorrentServer)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeTorrentServer.deleted.clear()
        FakeTorrentServer.duplicate_qbit = False
        FakeTorrentServer.alias_qbit = False
        FakeTorrentServer.deleted_qbit_hashes.clear()
        FakeTorrentServer.deleted_rutorrent_hashes.clear()

    def test_qbittorrent_metadata_and_delete_with_data(self):
        client = QBittorrentClient(self.base_url, "user", "password")
        metadata = client.metadata("video.mkv", "/downloads")
        self.assertEqual(metadata["torrent_hash"], "abc123")
        self.assertEqual(metadata["seeding_time"], 7200)
        self.assertEqual(metadata["ratio"], 2.5)
        client.delete_with_data("video.mkv", "/downloads")
        self.assertEqual(FakeTorrentServer.deleted[-1]["hashes"], ["abc123"])
        self.assertEqual(FakeTorrentServer.deleted[-1]["deleteFiles"], ["true"])

    def test_qbittorrent_accepts_modern_204_login_response(self):
        client = QBittorrentClient(self.base_url, "modern", "password")
        result = client.test()
        self.assertEqual(result["version"], "5.1.2")

    def test_qbittorrent_accepts_hydranos_sid_session(self):
        client = QBittorrentClient(self.base_url, "hydranos", "password")
        self.assertEqual(client.test()["version"], "5.1.2")
        self.assertEqual(client._json("/api/v2/torrents/info")[0]["hash"], "abc123")
        self.assertIn("SID=legacy-session", FakeTorrentServer.last_cookie)

    def test_qbittorrent_requires_session_and_success_response(self):
        for username in ("no-cookie", "wrong-cookie", "refused"):
            with self.subTest(username=username):
                client = QBittorrentClient(self.base_url, username, "password")
                with self.assertRaises(TorrentClientError):
                    client.login()

    def test_qbit_file_completion_uses_each_file_not_torrent_progress(self):
        client = QBittorrentClient(self.base_url)
        client.login = mock.Mock()
        torrent = {"hash":"pack", "save_path":"/downloads", "state":"forcedDL", "progress":1}
        files = [{"name":"Pack/ready.mp4", "size":100, "progress":1},
                 {"name":"Pack/partial.mp4", "size":100, "progress":0.999999}]
        client._json = mock.Mock(side_effect=lambda path: [torrent] if path == '/api/v2/torrents/info' else files)
        status = client.file_completion('/downloads')
        self.assertTrue(status['Pack/ready.mp4']['complete'])
        self.assertFalse(status['Pack/partial.mp4']['complete'])
        self.assertEqual(client._json.call_count, 2)
        for state in ('checkingDL','checkingUP','missingFiles','error','moving','unknown',''):
            torrent['state'] = state
            self.assertFalse(client.file_completion('/downloads')['Pack/ready.mp4']['complete'], state)

    def test_qbit_file_completion_keeps_path_boundaries_and_conflicting_matches(self):
        client = QBittorrentClient(self.base_url)
        client.login = mock.Mock()
        torrents = [{"hash":h, "save_path":"/downloads", "state":"stalledUP"} for h in ('ready','partial')]
        client._json = mock.Mock(side_effect=lambda path: torrents if path == '/api/v2/torrents/info' else
            [{"name":"Pack/video.mp4", "size":100, "progress":1 if 'ready' in path else 0.5},
             {"name":"Pack-other/other.mp4", "size":100, "progress":1}])
        status = client.file_completion('/downloads/Pack')
        self.assertEqual(set(status), {'video.mp4'})
        self.assertFalse(status['video.mp4']['complete'])

    def test_rutorrent_completion_checks_chunks_and_hash_verification(self):
        client = RutorrentClient(self.base_url+'/rutorrent')
        torrent = {"hash":"pack", "base_path":"/downloads/Pack", "checking":0, "checked":1, "multi_file":1}
        client._list = mock.Mock(return_value=[torrent])
        client._action = mock.Mock(return_value=[['ready.mp4',10,10,100,1],['partial.mp4',9,10,100,1]])
        status = client.file_completion('/downloads')
        self.assertTrue(status['Pack/ready.mp4']['complete'])
        self.assertFalse(status['Pack/partial.mp4']['complete'])
        torrent['checking'] = 1
        self.assertFalse(client.file_completion('/downloads')['Pack/ready.mp4']['complete'])

    def test_qbittorrent_lists_and_deletes_every_exact_match(self):
        FakeTorrentServer.duplicate_qbit = True
        client = QBittorrentClient(self.base_url, "user", "password")
        metadata = client.metadata_all("video.mkv", "/downloads")
        self.assertEqual([item["torrent_hash"] for item in metadata], ["abc123", "abc456"])
        result = client.delete_with_data("video.mkv", "/downloads")
        self.assertEqual(result["torrent_count"], 2)
        self.assertEqual(FakeTorrentServer.deleted[-1]["hashes"], ["abc123|abc456"])

    def test_qbittorrent_rejects_same_name_and_size_on_another_path(self):
        FakeTorrentServer.alias_qbit = True
        client = QBittorrentClient(self.base_url, "user", "password")
        metadata = client.metadata_all("video.mkv", "/downloads", expected_size=123)
        self.assertEqual([item["torrent_hash"] for item in metadata], ["abc123"])
        result = client.delete_with_data("video.mkv", "/downloads", expected_size=123)
        self.assertEqual(result["torrent_count"], 1)
        self.assertEqual(FakeTorrentServer.deleted[-1]["hashes"], ["abc123"])

    def test_qbittorrent_includes_verified_hardlink_alias(self):
        FakeTorrentServer.alias_qbit = True
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "cross-seed"))
            original = os.path.join(root, "video.mkv")
            with open(original, "wb") as handle:
                handle.write(b"video")
            os.link(original, os.path.join(root, "cross-seed", "video.mkv"))
            client = QBittorrentClient(self.base_url, "user", "password")
            client.local_root = root
            matches = client.metadata_all("video.mkv", "/downloads")
            self.assertEqual([m["torrent_hash"] for m in matches], ["abc123", "alias789"])
            result = client.delete_with_data("video.mkv", "/downloads")
            self.assertEqual(result["torrent_count"], 2)

    def test_qbittorrent_refuses_non_matching_path(self):
        client = QBittorrentClient(self.base_url, "user", "password")
        with self.assertRaises(TorrentClientError):
            client.delete_with_data("other.mkv", "/downloads")
        self.assertEqual(FakeTorrentServer.deleted, [])

    def folder_client(self, files):
        client = QBittorrentClient(self.base_url)
        torrent = {"hash": "pack123", "name": "Pack", "save_path": "/downloads"}
        client.login = mock.Mock()
        client._json = mock.Mock(side_effect=lambda path: (
            [torrent] if path == "/api/v2/torrents/info" else files))
        client.request = mock.Mock(return_value=(200, b"", {}))
        return client

    def test_folder_deletes_multifile_pack_once_with_data(self):
        client = self.folder_client([{"name": name} for name in ("Pack/a.mkv", "Pack/Sub/b.mp4", "Pack/info.nfo")])
        original_json = client._json.side_effect
        client._json.side_effect = lambda path: [] if client.request.called else original_json(path)
        result = client.delete_folder_with_data("Pack", "/downloads", ["Pack/a.mkv", "Pack/Sub/b.mp4"])
        self.assertEqual(result["torrent_count"], 1)
        client.request.assert_called_once_with("/api/v2/torrents/delete", {"hashes": "pack123", "deleteFiles": "true"})

    def test_folder_refuses_external_sibling_traversal_and_uncovered_video(self):
        for names, required in (
            (["Pack/a.mkv", "Elsewhere/b.mkv"], ["Pack/a.mkv"]),
            (["Pack/a.mkv", "Pack-other/b.mkv"], ["Pack/a.mkv"]),
            (["Pack/a.mkv", "Pack/../outside.nfo"], ["Pack/a.mkv"]),
            (["Pack/a.mkv", "/outside.nfo"], ["Pack/a.mkv"]),
            (["Pack/a.mkv"], ["Pack/missing.mkv"]),
        ):
            with self.subTest(names=names, required=required):
                client = self.folder_client([{"name": name} for name in names])
                with self.assertRaises(TorrentClientError):
                    client.delete_folder_with_data("Pack", "/downloads", required)
                client.request.assert_not_called()

    def test_folder_refuses_symlink_escape(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "Pack"))
            os.symlink(root, os.path.join(root, "Pack", "escape"))
            client = self.folder_client([{"name": "Pack/escape/a.mkv"}])
            client.local_root = root
            with self.assertRaises(TorrentClientError):
                client.delete_folder_with_data("Pack", "/downloads", [])
            client.request.assert_not_called()

    def test_folder_batches_multiple_torrents_and_leaves_unrelated_torrent(self):
        client = self.folder_client([])
        torrents = [{"hash": value, "name": value, "save_path": "/downloads"} for value in ("one", "two", "other")]
        manifests = {"one": [{"name": "Pack/a.mkv"}], "two": [{"name": "Pack/b.mkv"}], "other": [{"name": "Pack-other/c.mkv"}]}
        def read(path):
            if path == "/api/v2/torrents/info":
                return torrents[2:] if client.request.called else torrents
            return manifests[urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["hash"][0]]
        client._json.side_effect = read
        result = client.delete_folder_with_data("Pack", "/downloads", ["Pack/a.mkv", "Pack/b.mkv"])
        self.assertEqual(result["torrent_hashes"], ["one", "two"])
        client.request.assert_called_once_with("/api/v2/torrents/delete", {"hashes": "one|two", "deleteFiles": "true"})

    def test_folder_preflights_later_torrents_before_deleting_first(self):
        client = self.folder_client([])
        torrents = [{"hash": value, "save_path": "/downloads"} for value in ("safe", "unsafe")]
        client._json.side_effect = lambda path: torrents if path == "/api/v2/torrents/info" else (
            [{"name": "Pack/a.mkv"}] if "safe" == urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["hash"][0]
            else [{"name": "Pack/b.mkv"}, {"name": "outside.nfo"}])
        with self.assertRaises(TorrentClientError):
            client.delete_folder_with_data("Pack", "/downloads", ["Pack/a.mkv", "Pack/b.mkv"])
        client.request.assert_not_called()

    def test_single_video_still_refuses_multifile_torrent(self):
        client = self.folder_client([{"name": "Pack/a.mkv"}, {"name": "Pack/b.mkv"}])
        client._find_torrents = mock.Mock(return_value=([{"hash": "pack123", "save_path": "/downloads"}], "/downloads/Pack/a.mkv"))
        with self.assertRaises(TorrentClientError):
            client.delete_with_data("Pack/a.mkv", "/downloads")
        client.request.assert_not_called()

    def test_rutorrent_metadata_and_remove_with_data(self):
        client = RutorrentClient(self.base_url + "/rutorrent", "user", "password")
        metadata = client.metadata("video.mkv", "/downloads")
        self.assertEqual(metadata["torrent_hash"], "DEF456")
        self.assertEqual(metadata["ratio"], 2.5)
        client.delete_with_data("video.mkv", "/downloads")
        self.assertEqual(FakeTorrentServer.deleted[-1]["mode"], ["removewithdata"])
        self.assertEqual(FakeTorrentServer.deleted[-1]["hash"], ["DEF456"])


if __name__ == "__main__":
    unittest.main()
