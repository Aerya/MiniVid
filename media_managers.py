"""Clients BitTorrent et association sécurisée entre torrents et fichiers MiniVid."""

from __future__ import annotations

import base64
import http.cookiejar
import json
import os
import posixpath
import time
import urllib.error
import urllib.parse
import urllib.request


class TorrentClientError(RuntimeError):
    pass


def _clean_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise TorrentClientError("URL du client invalide")
    return url


def _client_path(root: str, rel: str) -> str:
    root = "/" + (root or "").strip().strip("/")
    rel = (rel or "").replace("\\", "/").lstrip("/")
    path = posixpath.normpath(posixpath.join(root, rel))
    if path != root and not path.startswith(root.rstrip("/") + "/"):
        raise TorrentClientError("Chemin vidéo hors de la source configurée")
    return path


class _HttpClient:
    def __init__(self, url: str, username: str = "", password: str = "", timeout: int = 10):
        self.url = _clean_url(url)
        self.username = username or ""
        self.password = password or ""
        self.timeout = max(2, min(30, int(timeout)))
        self.cookies = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.cookies)]
        if self.username:
            password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            password_mgr.add_password(None, self.url, self.username, self.password)
            handlers.append(urllib.request.HTTPBasicAuthHandler(password_mgr))
        self.opener = urllib.request.build_opener(*handlers)

    def request(self, path: str, data: dict | None = None):
        body = None
        headers = {"Accept": "application/json", "User-Agent": "MiniVid/2.1"}
        if data is not None:
            body = urllib.parse.urlencode(data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(self.url + path, data=body, headers=headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                payload = response.read()
                return response.status, payload, response.headers
        except urllib.error.HTTPError as exc:
            detail = exc.read(300).decode("utf-8", "replace").strip()
            raise TorrentClientError(f"Client HTTP {exc.code}: {detail or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TorrentClientError(f"Client inaccessible: {exc}") from exc


class QBittorrentClient(_HttpClient):
    kind = "qbittorrent"

    def login(self):
        status, payload, _ = self.request(
            "/api/v2/auth/login",
            {"username": self.username, "password": self.password},
        )
        response_text = payload.decode("utf-8", "replace").strip()
        # qBittorrent 5 peut répondre 204 sans corps, tandis que les versions
        # précédentes et Hydranos répondent 200 avec « Ok. ». Le cookie confirme la session.
        has_session = any((cookie.name == "SID" or cookie.name.startswith("QBT_SID")) and cookie.value for cookie in self.cookies)
        if not has_session or not (status == 204 or (status == 200 and response_text == "Ok.")):
            raise TorrentClientError("Authentification qBittorrent refusée")

    def _json(self, path: str):
        _, payload, _ = self.request(path)
        try:
            return json.loads(payload.decode("utf-8"))
        except Exception as exc:
            raise TorrentClientError("Réponse JSON qBittorrent invalide") from exc

    def test(self):
        self.login()
        _, payload, _ = self.request("/api/v2/app/version")
        return {"ok": True, "version": payload.decode("utf-8", "replace").strip()}

    def file_completion(self, client_root):
        """One snapshot per scan, using per-file progress even for selective packs."""
        self.login()
        root = _client_path(client_root, "")
        torrents = self._json("/api/v2/torrents/info")
        if not isinstance(torrents, list):
            raise TorrentClientError("Liste des torrents qBittorrent invalide")
        result = {}
        for torrent in torrents:
            save = str(torrent.get("save_path") or "")
            if not posixpath.isabs(save):
                raise TorrentClientError("Chemin torrent non vérifié")
            save = posixpath.normpath(save)
            if posixpath.commonpath([root, save]) not in (root, save):
                continue
            info_hash = str(torrent.get("hash") or "")
            if not info_hash:
                raise TorrentClientError("Hash qBittorrent manquant")
            files = self._json("/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": info_hash}))
            if not isinstance(files, list) or not files:
                raise TorrentClientError("Liste des fichiers torrent non vérifiée")
            state = str(torrent.get("state") or "")
            available = bool(state) and not state.lower().startswith(("checking", "moving", "error", "missing", "unknown"))
            for item in files:
                name = item.get("name") if isinstance(item, dict) else None
                if not isinstance(name, str) or not name or posixpath.isabs(name) or ".." in name.split("/"):
                    raise TorrentClientError("Chemin torrent non vérifié")
                path = posixpath.normpath(posixpath.join(save, name))
                if not path.startswith(root.rstrip("/") + "/"):
                    continue
                rel = posixpath.relpath(path, root)
                size = int(item.get("size") or 0)
                complete = available and size > 0 and float(item.get("progress") or 0) == 1
                old = result.get(rel)
                if old:
                    complete = complete and old["complete"] and size == old["size"]
                result[rel] = {"complete": complete, "size": size}
        return result

    def _find_torrents(self, rel: str, client_root: str, expected_size: int | None = None):
        self.login()
        target = _client_path(client_root, rel)
        torrents = self._json("/api/v2/torrents/info")
        exact = []
        possible = []
        for torrent in torrents if isinstance(torrents, list) else []:
            content_path = posixpath.normpath(str(torrent.get("content_path") or ""))
            if content_path == target:
                exact.append(torrent)
                continue
            if content_path and target.startswith(content_path.rstrip("/") + "/"):
                possible.append(torrent)
            elif posixpath.basename(target) == str(torrent.get("name") or ""):
                possible.append(torrent)
        verified = []
        for torrent in possible:
            info_hash = str(torrent.get("hash") or "")
            if not info_hash:
                continue
            files = self._json("/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": info_hash}))
            save_path = posixpath.normpath(str(torrent.get("save_path") or ""))
            for item in files if isinstance(files, list) else []:
                candidate = posixpath.normpath(posixpath.join(save_path, str(item.get("name") or "")))
                if candidate == target:
                    verified.append(torrent)
                    break
        matches = exact + verified
        # A name and size match on another path is not evidence of identity.
        # This also applies to torrents tagged cross-seed.
        local_root = getattr(self, "local_root", None)
        if local_root and os.path.isfile(os.path.join(local_root, rel)):
            root_real = os.path.realpath(local_root)
            local_target = os.path.join(root_real, rel)
            known = {str(torrent.get("hash") or "") for torrent in matches}
            for torrent in torrents if isinstance(torrents, list) else []:
                info_hash = str(torrent.get("hash") or "")
                if not info_hash or info_hash in known:
                    continue
                remote_path = posixpath.normpath(str(torrent.get("content_path") or ""))
                if not remote_path.startswith(client_root.rstrip("/") + "/"):
                    continue
                candidate = os.path.realpath(os.path.join(root_real, posixpath.relpath(remote_path, client_root)))
                if not candidate.startswith(root_real + os.sep) or not os.path.isfile(candidate):
                    continue
                if os.path.samefile(candidate, local_target):
                    matches.append(torrent)
                    known.add(info_hash)
        if matches:
            unique = {str(torrent.get("hash") or ""): torrent for torrent in matches}
            return list(unique.values()), target
        raise TorrentClientError(
            "Aucun torrent ne correspond exactement à cette vidéo "
            "(vérifiez le chemin de la source vu par le client BitTorrent)"
        )

    def _metadata(self, torrent: dict, target: str):
        return {
            "client_type": self.kind,
            "torrent_hash": str(torrent.get("hash") or ""),
            "torrent_name": str(torrent.get("name") or ""),
            "target_path": target,
            "added_on": int(torrent.get("added_on") or 0),
            "seeding_time": int(torrent.get("seeding_time") or 0),
            "ratio": float(torrent.get("ratio") or 0),
            "peers_connected": int(torrent.get("num_leechs") or 0),
            "seeds_connected": int(torrent.get("num_seeds") or 0),
            "peers_total": int(torrent.get("num_incomplete") or 0),
            "seeds_total": int(torrent.get("num_complete") or 0),
            "state": str(torrent.get("state") or ""),
            "tags": [tag.strip() for tag in str(torrent.get("tags") or "").split(",") if tag.strip()],
            "cross_seed": "cross-seed" in {tag.strip().casefold() for tag in str(torrent.get("tags") or "").split(",")},
        }

    def metadata_all(self, rel: str, client_root: str, expected_size: int | None = None):
        torrents, target = self._find_torrents(rel, client_root, expected_size)
        return [self._metadata(torrent, target) for torrent in torrents]

    def metadata(self, rel: str, client_root: str, expected_size: int | None = None):
        return self.metadata_all(rel, client_root, expected_size)[0]

    def delete_with_data(self, rel: str, client_root: str, expected_size: int | None = None):
        torrents, target = self._find_torrents(rel, client_root, expected_size)
        local_root = getattr(self, "local_root", None)
        for torrent in torrents:
            files = self._json("/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": torrent["hash"]}))
            save_path = posixpath.normpath(str(torrent.get("save_path") or ""))
            if not isinstance(files, list) or len(files) != 1:
                raise TorrentClientError("Torrent multi-fichiers ou chemin non vérifié : suppression refusée")
            remote_file = posixpath.normpath(posixpath.join(save_path, str(files[0].get("name") or "")))
            if remote_file != target:
                if not local_root or not remote_file.startswith(client_root.rstrip("/") + "/"):
                    raise TorrentClientError("Chemin torrent non vérifié : suppression refusée")
                root_real = os.path.realpath(local_root)
                candidate = os.path.realpath(os.path.join(root_real, posixpath.relpath(remote_file, client_root)))
                if not candidate.startswith(root_real + os.sep) or not os.path.isfile(candidate) or not os.path.samefile(
                        candidate, os.path.join(root_real, rel)):
                    raise TorrentClientError("Chemin torrent non vérifié : suppression refusée")
        return self._delete_verified_torrents(torrents)

    def prepare_folder_deletion(self, rel: str, client_root: str, required_files):
        """Verify the complete file list of every torrent touching this folder."""
        self.login()
        target = _client_path(client_root, rel).rstrip("/") + "/"
        required = {_client_path(client_root, path) for path in required_files}
        covered, selected = set(), []
        torrents = self._json("/api/v2/torrents/info")
        if not isinstance(torrents, list):
            raise TorrentClientError("Liste des torrents qBittorrent invalide")
        for torrent in torrents:
            save_path = str(torrent.get("save_path") or "")
            # Read every manifest: content_path/name alone cannot prove that
            # all data removed by deleteFiles stays inside the chosen folder.
            info_hash = str(torrent.get("hash") or "")
            if not info_hash or not posixpath.isabs(save_path):
                raise TorrentClientError("Chemin ou hash torrent non vérifié")
            files = self._json("/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": info_hash}))
            if not isinstance(files, list) or not files:
                raise TorrentClientError("Liste des fichiers torrent non vérifiée")
            paths = set()
            for item in files:
                name = item.get("name") if isinstance(item, dict) else None
                if not isinstance(name, str) or not name or posixpath.isabs(name) or ".." in name.split("/"):
                    raise TorrentClientError("Chemin torrent non vérifié")
                paths.add(posixpath.normpath(posixpath.join(save_path, name)))
            inside = {path for path in paths if path.startswith(target)}
            if not inside:
                continue
            if inside != paths:
                raise TorrentClientError("Ce torrent contient des fichiers hors du dossier : suppression refusée")
            # Reject local symlinks escaping the selected directory too.
            local_root = getattr(self, "local_root", None)
            if local_root:
                local_folder = os.path.realpath(os.path.join(local_root, rel))
                for path in paths:
                    local_path = os.path.realpath(os.path.join(local_root, posixpath.relpath(path, client_root)))
                    if os.path.commonpath([local_folder, local_path]) != local_folder:
                        raise TorrentClientError("Chemin torrent hors du dossier : suppression refusée")
            covered.update(paths)
            selected.append({**torrent, "_verified_files": sorted(paths)})
        if required - covered:
            raise TorrentClientError("Certaines vidéos du dossier ne correspondent à aucun torrent vérifié")
        return selected

    def delete_folder_with_data(self, rel: str, client_root: str, required_files):
        plan = self.prepare_folder_deletion(rel, client_root, required_files)
        result = self._delete_verified_torrents(plan)
        return {**result, "torrent_files": sorted({path for torrent in plan for path in torrent["_verified_files"]})}

    def _delete_verified_torrents(self, torrents):
        if not torrents:
            return {"torrent_hashes": [], "torrent_names": [], "torrent_count": 0}
        info_hashes = [str(torrent.get("hash") or "") for torrent in torrents]
        if not info_hashes or any(not info_hash for info_hash in info_hashes):
            raise TorrentClientError("Hash qBittorrent manquant")
        status, _, _ = self.request(
            "/api/v2/torrents/delete",
            {"hashes": "|".join(info_hashes), "deleteFiles": "true"},
        )
        if status != 200:
            raise TorrentClientError("Suppression qBittorrent refusée")
        remaining = set(info_hashes)
        for _ in range(20):
            torrents_after = self._json("/api/v2/torrents/info")
            remaining = {
                str(torrent.get("hash") or "")
                for torrent in torrents_after if isinstance(torrents_after, list)
            } & set(info_hashes)
            if not remaining:
                break
            time.sleep(0.25)
        if remaining:
            raise TorrentClientError(
                f"qBittorrent conserve encore {len(remaining)} torrent(s) après la suppression"
            )
        return {
            "torrent_hashes": info_hashes,
            "torrent_names": [str(torrent.get("name") or "") for torrent in torrents],
            "torrent_count": len(torrents),
        }


class RutorrentClient(_HttpClient):
    kind = "rutorrent"

    @property
    def action_path(self):
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.path.endswith("/plugins/httprpc/action.php"):
            return ""
        return "/plugins/httprpc/action.php"

    def _action(self, fields: list[tuple[str, str]]):
        encoded = urllib.parse.urlencode(fields).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "MiniVid/2.1",
        }
        if self.username:
            token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
            headers["Authorization"] = "Basic " + token
        req = urllib.request.Request(self.url + self.action_path, data=encoded, headers=headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise TorrentClientError(f"ruTorrent HTTP {exc.code}") from exc
        except Exception as exc:
            raise TorrentClientError(f"Réponse ruTorrent invalide: {exc}") from exc

    def _list(self):
        result = self._action([("mode", "list"), ("cid", "0")])
        torrents = result.get("t", {}) if isinstance(result, dict) else {}
        parsed = []
        for info_hash, values in torrents.items():
            if not isinstance(values, list) or len(values) < 35:
                continue
            parsed.append({
                "hash": info_hash,
                "name": values[4],
                "size": values[5],
                "uploaded": values[9],
                "ratio_raw": values[10],
                "peers_connected": values[17],
                "seeds_connected": values[18],
                "state_changed": values[21],
                "base_path": values[25],
                "creation_date": values[26],
                "active": values[28],
                "checking": values[1],
                "checked": values[2],
                "multi_file": values[33],
            })
        return parsed

    def test(self):
        torrents = self._list()
        return {"ok": True, "version": "ruTorrent", "torrent_count": len(torrents)}

    def file_completion(self, client_root):
        # ruTorrent httprpc modes list/fls:
        # https://github.com/Novik/ruTorrent/blob/master/plugins/httprpc/action.php
        root = _client_path(client_root, "")
        result = {}
        for torrent in self._list():
            base = str(torrent.get("base_path") or "")
            if not posixpath.isabs(base):
                raise TorrentClientError("Chemin torrent non vérifié")
            base = posixpath.normpath(base)
            if not base.startswith(root.rstrip("/") + "/"):
                continue
            files = self._action([("mode", "fls"), ("hash", str(torrent["hash"]))])
            if not isinstance(files, list) or not files:
                raise TorrentClientError("Liste des fichiers ruTorrent non vérifiée")
            for item in files:
                if not isinstance(item, list) or len(item) < 4:
                    raise TorrentClientError("Liste des fichiers ruTorrent invalide")
                name, done, chunks, size = item[:4]
                if not isinstance(name, str) or not name or posixpath.isabs(name) or ".." in name.split("/"):
                    raise TorrentClientError("Chemin torrent non vérifié")
                path = posixpath.join(base, name) if int(torrent["multi_file"]) else base
                rel = posixpath.relpath(path, root)
                complete = not int(torrent["checking"]) and bool(int(torrent["checked"])) and int(chunks) > 0 and int(done) == int(chunks) and int(size) > 0
                old = result.get(rel)
                if old:
                    complete = complete and old["complete"] and int(size) == old["size"]
                result[rel] = {"complete": complete, "size": int(size)}
        return result

    def _find_torrents(self, rel: str, client_root: str, expected_size: int | None = None):
        target = _client_path(client_root, rel)
        matches = [
            torrent for torrent in self._list()
            if posixpath.normpath(str(torrent.get("base_path") or "")) == target
        ]
        if not matches:
            raise TorrentClientError("Aucun torrent ruTorrent ne correspond exactement à cette vidéo")
        return matches, target

    def _metadata(self, torrent: dict, target: str):
        ratio_raw = float(torrent.get("ratio_raw") or 0)
        state_changed = int(torrent.get("state_changed") or 0)
        return {
            "client_type": self.kind,
            "torrent_hash": str(torrent.get("hash") or ""),
            "torrent_name": str(torrent.get("name") or ""),
            "target_path": target,
            # La liste standard ruTorrent n'expose pas la date d'ajout au client.
            # Ne pas présenter la date de création du .torrent comme un ajout.
            "added_on": 0,
            "torrent_created_on": int(torrent.get("creation_date") or 0),
            "seeding_time": None,
            "tags": [],
            "cross_seed": False,
            "ratio": ratio_raw / 1000.0,
            "peers_connected": int(torrent.get("peers_connected") or 0),
            "seeds_connected": int(torrent.get("seeds_connected") or 0),
            "peers_total": 0,
            "seeds_total": 0,
            "state": "active" if int(torrent.get("active") or 0) else "stopped",
            "state_changed": state_changed,
        }

    def metadata_all(self, rel: str, client_root: str, expected_size: int | None = None):
        torrents, target = self._find_torrents(rel, client_root, expected_size)
        return [self._metadata(torrent, target) for torrent in torrents]

    def metadata(self, rel: str, client_root: str, expected_size: int | None = None):
        return self.metadata_all(rel, client_root, expected_size)[0]

    def delete_with_data(self, rel: str, client_root: str, expected_size: int | None = None):
        torrents, _ = self._find_torrents(rel, client_root, expected_size)
        hashes = []
        names = []
        for torrent in torrents:
            info_hash = str(torrent.get("hash") or "")
            if not info_hash:
                raise TorrentClientError("Hash ruTorrent manquant")
            result = self._action([
                ("mode", "removewithdata"),
                ("hash", info_hash),
                ("v", "1"),
            ])
            if result is False or result is None:
                raise TorrentClientError("Suppression ruTorrent refusée")
            hashes.append(info_hash)
            names.append(str(torrent.get("name") or ""))
        remaining = {str(torrent.get("hash") or "") for torrent in self._list()} & set(hashes)
        if remaining:
            raise TorrentClientError(
                f"ruTorrent conserve encore {len(remaining)} torrent(s) après la suppression"
            )
        return {"torrent_hashes": hashes, "torrent_names": names, "torrent_count": len(torrents)}


def make_torrent_client(config: dict, password: str):
    cls = QBittorrentClient if config.get("type") == "qbittorrent" else RutorrentClient
    return cls(
        config.get("url", ""),
        config.get("username", ""),
        password,
        config.get("timeout", 10),
    )
