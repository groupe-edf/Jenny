#! /usr/bin/python3

# SPDX-FileCopyrightText: © 2026-Present EDF
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Aptly backend for Jenny

This module provides the primitives used by the rest of Jenny, backed
by Aptly.
"""

import re
import sys
import os
import os.path
import time
import json
import json.decoder
from typing import Callable, Any, Optional
import functools
import uuid
import requests
import inotify.adapters
import urllib.parse
import datetime
import dateutil.parser
import glob
from http.client import HTTPException
from debian import deb822, debfile
from zoneinfo import ZoneInfo
from base import PackageEntry, logger, de2str, dec2str, str2de, str2dec
from config import jennyconfig

tz = ZoneInfo("Europe/Paris")

jenny_basedir = jennyconfig["jenny"]["basedir"]
aptly_basedir = jennyconfig["jenny"]["aptly"]["basedir"]
aptly_apiport = jennyconfig["jenny"]["aptly"]["apiport"]
aptly_config_file = os.path.join(jenny_basedir, "aptly.conf")
batchsize = 1000

snapre = r"\w+"


def _fill_publish_prefixes():
    filesystempublishendpoints = {}
    for bc_p in jennyconfig["publishes"]:
        if jennyconfig["publishes"][bc_p]["type"] != "filesystem":
            continue
        if "path" in jennyconfig["publishes"][bc_p]:
            filesystempublishendpoints["fs0"] = {
                "path": jennyconfig["publishes"][bc_p]["path"],
                "linkmethod": jennyconfig["publishes"][bc_p]["linkmethod"],
            }
            jennyconfig["publishes"][bc_p]["publishprefix"] = "fs0"
            break
    for bc_p in jennyconfig["publishes"]:
        if jennyconfig["publishes"][bc_p]["type"] != "filesystem":
            continue
        if "path" in jennyconfig["publishes"][bc_p]:
            bc_path = jennyconfig["publishes"][bc_p]["path"]
            if bc_path in [v["path"] for v in filesystempublishendpoints.values()]:
                continue
            newindex = "fs%d" % len(filesystempublishendpoints)
            filesystempublishendpoints[newindex] = {
                "path": bc_path,
                "linkmethod": jennyconfig["publishes"][bc_p]["linkmethod"],
            }
        else:
            bc_path = os.path.join(aptly_basedir, "public")
        ifilesystempublishendpoints = {
            v["path"]: k for k, v in filesystempublishendpoints.items()
        }
        index = ifilesystempublishendpoints[bc_path]
        jennyconfig["publishes"][bc_p]["publishprefix"] = index
        logger.debug("Setting %s for %s", index, bc_p)
    if not filesystempublishendpoints:
        default_rootdir = os.path.join(aptly_basedir, "public")
        filesystempublishendpoints = {
            "fs0": {"path": default_rootdir, "linkmethod": "hardlink"},
        }
        jennyconfig["publishes"][default_rootdir]["publishprefix"] = "fs0"
    jennyconfig["filesystempublishendpoints"] = filesystempublishendpoints


_envvars = {
    "NO_PROXY": jennyconfig["noproxy"],
    "HTTP_PROXY": jennyconfig["proxy"],
    "HTTPS_PROXY": jennyconfig["proxy"],
    "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/local/games:/usr/games",
    "HOME": os.path.expanduser("~"),
}


class AptlyPackageEntry(PackageEntry):
    pass


class ApiException(Exception):
    pass


class AlreadyExistsException(Exception):
    pass


class InvalidNameException(Exception):
    pass


def _parseitem(s: str) -> dict:
    m = re.search(r"^P(\w+) ([-\w0-9.+~]+) ([^ ]*) ([^ ]*)", s)
    if not m:
        raise ValueError
    item = {
        "arch": m.group(1),
        "package": m.group(2),
        "version": m.group(3),
        "key": s,
        "akey": m.group(4),
    }
    return item


def _parsetope(s: str, dist: str, comp: str) -> AptlyPackageEntry:
    t = _parseitem(s)
    pe = AptlyPackageEntry(t["package"], t["version"], dist, comp, t["arch"])
    pe.key = t["key"]
    return pe


def _validate_snapshot_name(name):
    if not name or not re.search(r"^" + snapre + r"$", name):
        raise InvalidNameException("Not a valid snapshot name")


class AptlyApiClient:
    def __init__(self):
        self.api_get = functools.partial(self.api_request, requests.get)
        self.api_post = functools.partial(self.api_request, requests.post)
        self.api_put = functools.partial(self.api_request, requests.put)
        self.api_delete = functools.partial(self.api_request, requests.delete)
        t0 = time.time()
        while time.time() < t0 + 2:
            try:
                self.api_ready()
                break
            except requests.exceptions.ConnectionError:
                time.sleep(0.05)
                continue

    def api_request(
        self,
        call: Callable[..., requests.Response],
        sub_url: str,
        data: dict = None,
        params: dict = None,
        headers: dict = None,
        files: dict = None,
    ) -> tuple[int, Optional[Any]]:
        url = "http://localhost:%d/api/%s" % (aptly_apiport, sub_url)
        logger.debug(url)
        logger.debug(data)
        logger.debug(params)
        logger.debug(files)
        if data:
            if params:
                r = call(url, data=data, params=params, headers=headers, files=files)
            else:
                r = call(url, data=data, headers=headers, files=files)
        else:
            if params:
                r = call(url, params=params, headers=headers, files=files)
            else:
                r = call(url, headers=headers, files=files)

        try:
            j = r.json()
        except json.decoder.JSONDecodeError:
            j = None

        if r.status_code >= 300:
            e = HTTPException(f"API call {call} returned status code {r.status_code}")
            e.status_code = r.status_code
            e.json = j
            raise e

        return r.status_code, j

    def api_ready(self) -> int:
        status_code, ret = self.api_get("ready")
        logger.debug("api_ready returned %d", status_code)
        return status_code

    def api_package_show(self, key: str) -> int:
        status_code, ret = self.api_get("packages/" + urllib.parse.quote(key, safe=""))
        logger.debug("api_package_show returned %d", status_code)
        return status_code, ret

    def api_mirror_list(self) -> Optional[Any]:
        status_code, ret = self.api_get("mirrors")
        logger.debug("api_mirror_list returned %d", status_code)
        return status_code, ret

    def api_mirror_delete(self, name: str, force: bool = False) -> int:
        status_code, ret = self.api_delete(
            "mirrors/" + urllib.parse.quote(name, safe=""),
            params={"force": 1 if force else 0},
        )
        return status_code, ret

    def api_mirror_create(self, spec: dict) -> Optional[Any]:
        status_code, ret = self.api_post("mirrors", data=spec)
        logger.debug("api_mirror_create returned %d", status_code)
        return status_code, ret

    def api_mirror_update(self, name: str, spec=None) -> Optional[Any]:
        if spec is None:
            spec = {}
        status_code, ret = self.api_put(
            "mirrors/" + urllib.parse.quote(name, safe=""), data=spec
        )
        logger.debug("api_mirror_update returned %d", status_code)
        return status_code, ret

    def api_mirror_edit(self, name: str, spec=None) -> Optional[Any]:
        if spec is None:
            spec = {}
        status_code, ret = self.api_post(
            "mirrors/" + urllib.parse.quote(name, safe=""), data=spec
        )
        logger.debug("api_mirror_edit returned %d", status_code)
        return status_code, ret

    def api_mirror_get(self, name: str) -> Optional[Any]:
        status_code, ret = self.api_get("mirrors/" + urllib.parse.quote(name, safe=""))
        logger.debug("api_mirror_get returned %d", status_code)
        return status_code, ret

    def api_mirror_packages(self, name: str, spec: dict) -> int:
        status_code, ret = self.api_get(
            "mirrors/" + urllib.parse.quote(name, safe="") + "/packages", params=spec
        )
        logger.debug("api_mirror_packages returned %d", status_code)
        return status_code, ret

    def api_mirror_snapshot(self, repo: str, snapshot_name: str) -> None:
        status_code, ret = self.api_post(
            "mirrors/" + urllib.parse.quote(repo, safe="") + "/snapshots",
            data={"Name": snapshot_name},
        )
        logger.debug("api_mirror_snapshot returned %d", status_code)
        return status_code, ret

    ## REPOS
    #############
    def api_repo_delete(self, name: str, force: bool = False) -> int:
        status_code, ret = self.api_delete(
            "repos/" + urllib.parse.quote(name, safe=""),
            params={"force": 1 if force else 0},
        )
        return status_code, ret

    def api_repos_update(self, name: str, spec: dict) -> Optional[Any]:
        status_code, ret = self.api_put(
            "repos/" + urllib.parse.quote(name, safe=""), data=spec
        )
        logger.debug("api_repos_update returned %d", status_code)
        return status_code, ret

    def api_repos_get(self, name: str) -> Optional[Any]:
        status_code, ret = self.api_get("repos/" + urllib.parse.quote(name, safe=""))
        logger.debug("api_repos_get returned %d", status_code)
        return status_code, ret

    def api_repos_create(self, spec: dict) -> Optional[Any]:
        status_code, ret = self.api_post("repos", data=spec)
        logger.debug("api_repos_create returned %d", status_code)
        return status_code, ret

    def api_repos_list(self) -> Optional[Any]:
        status_code, ret = self.api_get("repos")
        logger.debug("api_repos_list returned %d", status_code)
        return status_code, ret

    def api_repos_add_packages(self, name: str, spec: list[str]) -> int:
        status_code, ret = self.api_post(
            "repos/" + urllib.parse.quote(name, safe="") + "/packages", data=spec
        )
        logger.debug("api_repos_add_packages returned %d", status_code)
        return status_code, ret

    def api_repos_add_from_upload(self, name: str, dirname: str) -> int:
        status_code, ret = self.api_post(
            "repos/" + urllib.parse.quote(name, safe="") + "/file/" + dirname
        )
        logger.debug("api_repos_add_from_upload returned %d", status_code)
        return status_code, ret

    def api_repos_delete_packages(self, name: str, spec: list[str]) -> int:
        status_code, ret = self.api_delete(
            "repos/" + urllib.parse.quote(name, safe="") + "/packages",
            data=json.dumps(spec),
            headers={"Content-Type": "application/json"},
        )
        logger.debug("api_repos_delete_packages returned %d", status_code)
        return status_code, ret

    def api_snapshots_list(self):
        status_code, ret = self.api_get("snapshots")
        logger.debug("api_snapshots_list returned %d", status_code)
        return status_code, ret

    def api_snapshots_update(self, snapshot: str, spec: dict):
        data = json.dumps(spec)
        status_code, ret = self.api_put(
            "snapshots" + "/" + urllib.parse.quote(snapshot, safe=""), data=data
        )
        logger.debug("api_snapshots_update returned %d", status_code)
        return status_code, ret

    def api_snapshots_delete(self, snapshot: str, _async=True):
        status_code, ret = self.api_delete(
            "snapshots" + "/" + urllib.parse.quote(snapshot, safe=""),
            params={"_async": "true"} if _async else {},
        )
        logger.debug("api_snapshots_delete returned %d", status_code)
        return status_code, ret

    def api_snapshots_diff(self, left: str, right: str):
        status_code, ret = self.api_get(
            "snapshots"
            + "/"
            + urllib.parse.quote(left, safe="")
            + "/diff/"
            + urllib.parse.quote(right, safe="")
        )
        logger.debug("api_snapshots_diff returned %d", status_code)
        return status_code, ret

    def api_snapshots_packages(self, snap: str, spec=dict):
        status_code, ret = self.api_get(
            "snapshots/" + urllib.parse.quote(snap, safe="") + "/packages", params=spec
        )
        logger.debug("api_snapshots_packages returned %d", status_code)
        return status_code, ret

    def api_repos_snapshot(self, repo: str, snapshot_name: str) -> None:
        status_code, ret = self.api_post(
            "repos/" + urllib.parse.quote(repo, safe="") + "/snapshots",
            data={"Name": snapshot_name},
        )
        logger.debug("api_repos_snapshot returned %d", status_code)
        return status_code, ret

    def api_repos_packages(self, repo: str, spec=dict):
        status_code, ret = self.api_get(
            "repos/" + urllib.parse.quote(repo, safe="") + "/packages", params=spec
        )
        logger.debug("api_repos_packages returned %d", status_code)
        return status_code, ret

    ## FILES
    #############

    def api_files_upload(self, dirname: str, files=dict):
        status_code, ret = self.api_post(
            "files/" + urllib.parse.quote(dirname, safe=""), files=files
        )
        logger.debug("api_files_upload returned %d", status_code)
        return status_code, ret

    def api_files_list_dirs(self):
        status_code, ret = self.api_get("files")
        logger.debug("api_files_list_dirs returned %d", status_code)
        return status_code, ret

    def api_files_delete_dir(self, dirname: str):
        status_code, ret = self.api_delete(
            "files/" + urllib.parse.quote(dirname, safe="")
        )
        logger.debug("api_files_delete_dir returned %d", status_code)
        return status_code, ret

    ## PUBLISH
    #############

    def api_publish_list(self) -> list:
        status_code, ret = self.api_get("publish")
        logger.debug("api_publish_list returned %d", status_code)
        return status_code, ret

    def api_publish_get(self, prefix: str, distribution: str) -> Optional[Any]:
        status_code, ret = self.api_get(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
        )
        logger.debug("api_publish_get returned %d", status_code)
        return status_code, (ret if status_code == 200 else False)

    def api_publish_create(self, prefix: str, spec=dict, asyncpub=False) -> int:
        status_code, ret = self.api_post(
            ("publish/" + urllib.parse.quote(prefix, safe="")),
            params={"_async": "true"} if asyncpub else {},
            data=json.dumps(spec),
            headers={"Content-Type": "application/json"},
        )
        logger.debug("api_publish_create returned %d/%s", status_code, ret)
        return status_code, ret

    def api_publish_update(
        self, prefix: str, distribution: str, spec=dict, asyncpub=False
    ) -> int:
        status_code, ret = self.api_put(
            (
                "publish/"
                + urllib.parse.quote(prefix, safe="")
                + "/"
                + urllib.parse.quote(distribution, safe="")
            ),
            params={"_async": "true"} if asyncpub else {},
            data=json.dumps(spec),
            headers={"Content-Type": "application/json"},
        )
        logger.debug("api_publish_update returned %d/%s", status_code, ret)
        return status_code, ret

    def api_publish_delete(
        self,
        prefix: str,
        distribution: str,
        force: bool = True,
        skipCleanup: bool = False,
    ) -> int:
        status_code, ret = self.api_delete(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe=""),
            params={
                "force": 1 if force else 0,
                "skipCleanup": 1 if skipCleanup else 0,
            },
        )
        logger.debug("api_publish_delete returned %d/%s", status_code, ret)
        return status_code, ret

    def api_publish_list_pending_changes(self, prefix: str, distribution: str) -> dict:
        status_code, ret = self.api_get(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
            + "/sources"
        )
        logger.debug("api_publish_list_pending_changes returned %d", status_code)
        return status_code, ret

    def api_publish_discard_pending_changes(
        self, prefix: str, distribution: str
    ) -> int:
        status_code, ret = self.api_delete(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
            + "/sources"
        )
        logger.debug("api_publish_discard_pending_changes returned %d", status_code)
        return status_code, ret

    def api_publish_replace_source_components(
        self, prefix: str, distribution: str, spec=dict
    ) -> dict:
        status_code, ret = self.api_put(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
            + "/sources",
            data=json.dumps(spec),
            headers={"Content-Type": "application/json"},
        )
        logger.debug("api_publish_replace_source_components returned %d", status_code)
        return status_code, ret

    def api_publish_add_source_components(
        self, prefix: str, distribution: str, spec=dict
    ) -> dict:
        status_code, ret = self.api_post(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
            + "/sources",
            data=json.dumps(spec),
            headers={"Content-Type": "application/json"},
        )
        logger.debug("api_publish_add_source_components returned %d", status_code)
        return status_code, ret

    def api_publish_update_source_component(
        self, prefix: str, distribution: str, component: str, spec=dict
    ) -> dict:
        status_code, ret = self.api_put(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
            + "/sources/"
            + urllib.parse.quote(component, safe=""),
            data=json.dumps(spec),
            headers={"Content-Type": "application/json"},
        )
        logger.debug("api_publish_update_source_component returned %d", status_code)
        return status_code, ret

    def api_publish_remove_source_component(
        self, prefix: str, distribution: str, component: str
    ) -> int:
        status_code, ret = self.api_delete(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
            + "/sources/"
            + urllib.parse.quote(component, safe="")
        )
        logger.debug("api_publish_remove_source_component returned %d", status_code)
        return status_code, ret

    def api_publish_update_published_repository(
        self, prefix: str, distribution: str, spec=dict
    ) -> dict:
        status_code, ret = self.api_post(
            "publish/"
            + urllib.parse.quote(prefix, safe="")
            + "/"
            + urllib.parse.quote(distribution, safe="")
            + "/update",
            data=json.dumps(spec),
            headers={"Content-Type": "application/json"},
        )
        logger.debug("api_publish_update_published_repository returned %d", status_code)
        return status_code, ret

    ## CLEANUP
    #############

    def api_db_cleanup(self) -> Optional[Any]:
        status_code, ret = self.api_post("db/cleanup")
        logger.debug("api_db_cleanup returned %d", status_code)
        return status_code, ret

    ## TASKS
    ###########

    def api_tasks(self) -> Optional[Any]:
        status_code, ret = self.api_get("tasks")
        logger.debug("api_tasks returned %d", status_code)
        return status_code, ret

    def api_task_delete(self, tid: int) -> Optional[Any]:
        status_code, ret = self.api_delete(f"tasks/{tid}")
        logger.debug("api_tasks_delete returned %d", status_code)
        return status_code, ret

    def api_task_output(self, tid: int) -> Optional[Any]:
        status_code, ret = self.api_get(f"tasks/{tid}/output")
        logger.debug("api_tasks_output returned %d", status_code)
        return status_code, ret

    def api_task_detail(self, tid: int) -> Optional[Any]:
        status_code, ret = self.api_get(f"tasks/{tid}/detail")
        logger.debug("api_tasks_detail returned %d", status_code)
        return status_code, ret

    def api_tasks_clear(self) -> Optional[Any]:
        status_code, ret = self.api_post("tasks-clear")
        logger.debug("api_tasks_clear returned %d", status_code)
        return status_code, ret


class AptlyManager:
    def __init__(self, verbosity: int):
        super().__init__()
        self.verbosity = verbosity
        self.aptly_via_api = AptlyApiClient()

    def refresh_mirror_list(self) -> None:
        self.mirrors = [m["Name"] for m in self.aptly_via_api.api_mirror_list()[1]]

    def refresh_repo_list(self) -> None:
        repos = set()
        for i in self.aptly_via_api.api_repos_list()[1]:
            repos.add(i["Name"])
        self.repos = sorted(list(repos))

    def refresh_published_repo_list(self) -> None:
        self.published_repos = [m for m in self.aptly_via_api.api_publish_list()[1]]

    def update_mirrors(self) -> None:
        self.refresh_mirror_list()

        for m in self.mirrors:
            if self.verbosity >= 2:
                logger.warning("Updating mirror %s", m)
            self.aptly_via_api.api_mirror_update(m)
            if self.verbosity >= 1:
                logger.warning("Updated mirror %s", m)


def _gen_aptly_config() -> None:
    fspes = {}
    s3pes = {}
    _fill_publish_prefixes()
    for k in jennyconfig["filesystempublishendpoints"]:
        fspes[k] = {
            "linkMethod": jennyconfig["filesystempublishendpoints"][k]["linkmethod"],
            "verifyMethod": "md5",
            "rootDir": jennyconfig["filesystempublishendpoints"][k]["path"],
        }
    for p in jennyconfig["publishes"]:
        if jennyconfig["publishes"][p]["type"] != "s3":
            continue
        s3pes[p] = {
            "debug": False,
            "endpoint": jennyconfig["publishes"][p]["endpoint"],
            "bucket": jennyconfig["publishes"][p]["bucket"],
            "region": "none",
            "awsAccessKeyID": jennyconfig["publishes"][p]["keyid"],
            "awsSecretAccessKey": jennyconfig["publishes"][p]["secretkey"],
        }
    c = {
        "rootDir": os.path.join(aptly_basedir, "aptly-data"),
        "downloadConcurrency": 4,
        "downloadSpeedLimit": 0,
        "downloadRetries": 0,
        "downloader": "default",
        "databaseOpenAttempts": -1,
        "architectures": [],
        "dependencyFollowSuggests": False,
        "dependencyFollowRecommends": False,
        "dependencyFollowAllVariants": False,
        "dependencyFollowSource": False,
        "dependencyVerboseResolve": False,
        "gpgDisableSign": False,
        "gpgDisableVerify": False,
        "gpgProvider": "gpg",
        "downloadSourcePackages": False,
        "skipLegacyPool": True,
        "ppaDistributorID": "ubuntu",
        "ppaCodename": "",
        "skipContentsPublishing": True,
        "skipBz2Publishing": True,
        "SwiftPublishEndpoints": {},
        "AzurePublishEndpoints": {},
        "AsyncAPI": False,
        "enableMetricsEndpoint": False,
        "FileSystemPublishEndpoints": fspes,
        "S3PublishEndpoints": s3pes,
    }

    with open(aptly_config_file, mode="w") as f:
        json.dump(c, f, indent=2)


def _create_aptly_repos(asyncpub=False) -> None:
    am.refresh_repo_list()
    am.refresh_mirror_list()
    am.refresh_published_repo_list()
    impacted_dists = set()
    # Check components for aggregate repositories
    for d in jennyconfig["dists"]:
        if "aggregates" not in jennyconfig["dists"][d]:
            continue
        c = jennyconfig["dists"][d]
        agg_sources = c["aggregates"]
        sourcecomps = set()
        for s in agg_sources:
            sde = de2str(s, jennyconfig["environments"][0])
            sourcecomps |= set(jennyconfig["dists"][sde]["components"])
        if not sourcecomps.issubset(set(c["components"])):
            raise ValueError(
                f"Components for aggregate {d} do not include all the components present in its sources"
            )

    for d in jennyconfig["dists"]:
        c = jennyconfig["dists"][d]
        for comp in c["components"]:
            mname = dec2str(c["basename"], c["env"], comp)
            if c["ismirror"]:
                spec = {
                    "Name": mname,
                    "ArchiveURL": c["upstream"],
                    "Distribution": c["suite"],
                    "Components": [comp] if comp != "flat" else [],
                    "Architectures": c["binary-architectures"],
                    "DownloadSources": c["has-sources"],
                    "DownloadUdebs": c["udebs"] if "udebs" in c else False,
                }
                # Workaround for packages being referenced in Sources but not actually present
                spec["Filter"] = "!Extra-Source-Only (yes)"
                if "filterformula" in c:
                    spec["Filter"] += ", (" + c["filterformula"] + ")"
                if mname not in am.mirrors:
                    logger.warning("Need to create mirror %s", mname)
                    am.aptly_via_api.api_mirror_create(spec)
                    for env, params in jennyconfig["publishes"].items():
                        if c["basename"] in params["dists"]:
                            logger.warning(
                                "Scheduling publication mirror %s/%s",
                                env,
                                c["basename"],
                            )
                            impacted_dists.add(de2str(c["basename"], env))
                else:
                    logger.warning("Mirror %s already exists", mname)
                    _, current_spec = am.aptly_via_api.api_mirror_get(mname)
                    need_update = False
                    for field in spec.copy():
                        if field == "ArchiveURL":
                            if spec["ArchiveURL"] != current_spec["ArchiveRoot"]:
                                logger.warning(
                                    "ArchiveURL field in mirror configuration %s changed",
                                    mname,
                                )
                                need_update = True
                                break
                        # With "flat" miror, aptly show "Components" as null, but we want to consider it as an empty list
                        elif field == "Components" and not spec["Components"]:
                            if current_spec["Components"]:
                                logger.warning(
                                    "Components field in mirror configuration %s changed",
                                    mname,
                                )
                                need_update = True
                                break
                        else:
                            if type(field) is list:
                                current_spec[field] = set(current_spec[field])
                                spec[field] = set(spec[field])
                            if current_spec[field] != spec[field]:
                                logger.warning(
                                    "%s field in mirror configuration %s changed",
                                    field.capitalize(),
                                    mname,
                                )
                                need_update = True
                                break
                    if need_update:
                        logger.warning("Need to edit and update mirror %s", mname)
                        am.aptly_via_api.api_mirror_edit(mname, spec)
                        am.aptly_via_api.api_mirror_update(mname, spec)
                        for env, params in jennyconfig["publishes"].items():
                            if c["basename"] in params["dists"]:
                                logger.warning(
                                    "Scheduling publication repo %s/%s",
                                    env,
                                    c["basename"],
                                )
                                impacted_dists.add(de2str(c["basename"], env))
            else:
                info = {
                    "Name": mname,
                    "Comment": c["description"] if "description" in c else "",
                    "DefaultDistribution": "",
                    "DefaultComponent": "",
                }
                if mname not in am.repos:
                    logger.warning("Need to create repo %s", mname)
                    am.aptly_via_api.api_repos_create(info)
                    for env, params in jennyconfig["publishes"].items():
                        if c["basename"] in params["dists"]:
                            logger.warning(
                                "Scheduling publication repo %s/%s", env, c["basename"]
                            )
                            impacted_dists.add(de2str(c["basename"], env))
                else:
                    logger.warning("Repo %s already exists", mname)
                    # TODO after https://github.com/aptly-dev/aptly/issues/1453 issue will be solved
                    # _, current_info = am.aptly_via_api.api_repos_get(mname)
                    # need_update=False
                    # for field in info:
                    #     if current_info[field] != info[field]:
                    #         logger.warning("%s field in repo configuration %s has changed", field.capitalize(), mname)
                    #         need_update=True
                    #         break
                    # if need_update:
                    #     logger.warning("Need to update repo %s", mname)
                    #     am.aptly_via_api.api_repos_update(mname, info)
                    #     for env, params in jennyconfig['publishes']:
                    #         if mname in params['dists']:
                    #             impacted_dists.add(de2str(c["basename"], env))

    # Clean not used mirrors and published repo linked
    activated_mirrors = [
        dec2str(v["basename"], v["env"], component)
        for k, v in jennyconfig["dists"].items()
        if v["ismirror"]
        for component in v["components"]
    ]
    for m in am.mirrors:
        if m not in activated_mirrors:
            logger.warning("Delete not used mirror %s", m)
            am.aptly_via_api.api_mirror_delete(m, force=True)
            for env, params in jennyconfig["publishes"].items():
                distribution, _, component = str2dec(m)
                if distribution in params["dists"]:
                    logger.warning(
                        "Scheduling publication mirror %s/%s", env, distribution
                    )
                    impacted_dists.add(de2str(distribution, env))

    # Clean not used repositories and published repo linked
    activated_repos = [
        dec2str(v["basename"], v["env"], component)
        for k, v in jennyconfig["dists"].items()
        if not v["ismirror"]
        for component in v["components"]
    ]
    for m in am.repos:
        if m not in activated_repos:
            logger.warning("Delete not used repo %s", m)
            am.aptly_via_api.api_repo_delete(m, force=True)
            for env, params in jennyconfig["publishes"].items():
                distribution, _, component = str2dec(m)
                if distribution in params["dists"]:
                    logger.warning(
                        "Scheduling publication repo %s/%s", env, distribution
                    )
                    impacted_dists.add(de2str(distribution, env))

    for dist in sorted(list(impacted_dists)):
        backend_publish_dist(dist, asyncpub=asyncpub)

    # Clean not used published repository
    activated_published_repositories = [
        de2str(dist, v["prefix"])
        for v in jennyconfig["publishes"].values()
        for dist in v["dists"]
    ]
    for pr in am.published_repos:
        if (
            de2str(pr["Distribution"], pr["Prefix"])
            not in activated_published_repositories
        ):
            logger.warning(
                "Delete not used published repo %s for %s",
                pr["Distribution"],
                pr["Prefix"],
            )
            am.aptly_via_api.api_publish_delete(
                pr["Storage"] + ":" + pr["Prefix"], pr["Distribution"]
            )


def backend_init() -> None:
    global am
    _gen_aptly_config()
    am = AptlyManager(5)
    _create_aptly_repos(asyncpub=True)


def _backend_update_mirror(mname) -> None:
    am.aptly_via_api.api_mirror_update(mname)


def backend_update_mirrors(asyncpub=False) -> None:
    impacted_dists = set()
    for d in jennyconfig["dists"]:
        if not jennyconfig["dists"][d]["ismirror"]:
            continue
        c = jennyconfig["dists"][d]
        for comp in c["components"]:
            mname = dec2str(c["basename"], c["env"], comp)
            _backend_update_mirror(mname)
        impacted_dists.add(de2str(c["basename"], c["env"]))
    for dist in sorted(list(impacted_dists)):
        backend_publish_dist(dist, asyncpub=asyncpub)


def backend_update_aggregates(asyncpub=False) -> None:
    impacted_dists = set()
    for d in jennyconfig["dists"]:
        if not jennyconfig["dists"][d]["isaggregate"]:
            continue
        c = jennyconfig["dists"][d]
        backend_remove_packages_from_formula(
            c["basename"],
            c["env"],
            "Name",  # "Name" as a formula matches everything
            publish=False,
        )
        for aggregate in c["aggregates"]:
            fl1 = {
                "(Name (= %(pname)s),($PackageType (= source)))" % {"pname": i}
                for i in c["aggregates"][aggregate]
            }
            fl2 = {
                "($Source (= %(pname)s),($PackageType (= deb)|$PackageType (= udeb)))|(Name (= %(pname)s))"
                % {"pname": i}
                for i in c["aggregates"][aggregate]
            }
            fl = list(fl1 | fl2)

            de = de2str(aggregate, c["env"])

            if not fl:
                continue

            # 1. Build a single giant formula
            formula = "|".join(fl)
            logger.info("Querying aggregate with formula: %s", formula)
            plist = backend_read_packages(de, q=formula)

            if plist:
                keylists = {}
                # 2. Group all results by component
                for p in plist:
                    if p.component not in keylists:
                        keylists[p.component] = []
                    keylists[p.component].append(p.key)

                # 3. Add all packages in a single API call per component
                for comp, keys in keylists.items():
                    logger.warning(
                        "Adding all %d packages from component %s",
                        len(keys),
                        comp,
                    )
                    am.aptly_via_api.api_repos_add_packages(
                        dec2str(c["basename"], c["env"], comp),
                        {"PackageRefs": keys},
                    )
        impacted_dists.add(de2str(c["basename"], c["env"]))
    for dist in sorted(list(impacted_dists)):
        backend_publish_dist(dist, asyncpub=asyncpub)


def _backend_read_packages(
    distribution, snap: str = None, q: str = None
) -> dict[str, list[AptlyPackageEntry]]:
    d = {}
    for comp in jennyconfig["dists"][distribution]["components"]:
        fulldist = dec2str(
            jennyconfig["dists"][distribution]["basename"],
            jennyconfig["dists"][distribution]["env"],
            comp,
        )
        if snap:
            fullsnap = f"{fulldist}_snapfor_{snap}"
            _, data = am.aptly_via_api.api_snapshots_packages(
                fullsnap,
                {"q": q, "format": "details"},
            )
        elif jennyconfig["dists"][distribution]["ismirror"]:
            _, data = am.aptly_via_api.api_mirror_packages(
                fulldist,
                {"q": q, "format": "details"},
            )
        else:
            _, data = am.aptly_via_api.api_repos_packages(
                fulldist,
                {"q": q, "format": "details"},
            )
        for i in data:
            try:
                pe = _parsetope(i["Key"], fulldist, comp)
            except TypeError:
                continue
            if "Source" in i:
                source = re.sub(" .*", "", i["Source"])
            else:
                source = pe.name
            if source not in d:
                d[source] = []
            d[source].append(pe)
    return d


def backend_read_packages(
    distribution, snap: str = None, q: str = None
) -> list[AptlyPackageEntry]:
    d = _backend_read_packages(distribution, snap, q)
    res = []

    for s in sorted(d.keys()):
        res.extend(sorted(d[s], key=PackageEntry.sortablestr))
    return res


def backend_read_packages_grouped(
    distribution, snap: str = None, q: str = None
) -> dict[str, list[AptlyPackageEntry]]:
    d = _backend_read_packages(distribution, snap, q)
    res = {}

    for sp in sorted(d.keys()):
        res[sp] = d[sp]
        res[sp].sort(key=PackageEntry.sortablestr)
    return res


def _backend_diff_snaps(sn1, leftdist, sn2, rightdist, comp):
    onlyleft = []
    onlyright = []
    diffver = []
    key2pe = {}
    key2source = {}
    _, diff = am.aptly_via_api.api_snapshots_diff(sn1, sn2)
    for d in diff:
        if d == "error":
            continue
        if d["Left"]:
            cleft = _parsetope(d["Left"], leftdist, comp)
            key2pe[d["Left"]] = cleft
        else:
            cleft = None
        if d["Right"]:
            cright = _parsetope(d["Right"], rightdist, comp)
            key2pe[d["Right"]] = cright
        else:
            cright = None

        if cleft:
            if cright:
                diffver.append([cleft, cright])
            else:
                onlyleft.append(cleft)
        else:
            if cright:
                onlyright.append(cright)
            else:
                # Neither left nor right???
                pass

    fl1 = {
        "(Name (= %(pname)s),($PackageType (= source)))" % {"pname": key2pe[k].name}
        for k in key2pe
        if key2pe[k].architecture == "source"
    }
    fl2 = {
        "($Source (= %(pname)s),($PackageType (= deb)|$PackageType (= udeb)))|(Name (= %(pname)s))"
        % {"pname": key2pe[k].name}
        for k in key2pe
        if key2pe[k].architecture != "source"
    }
    fl = list(fl1 | fl2)
    while fl:
        sub = fl[:batchsize]
        formula = "|".join(sub)
        for s in [sn1, sn2]:
            _, tmp = am.aptly_via_api.api_snapshots_packages(
                s,
                {
                    "q": formula,
                    "format": "details",
                },
            )
            if not tmp:
                continue
            for i in tmp:
                if "Source" in i:
                    key2source[i["Key"]] = re.sub(" .*", "", i["Source"])
                elif "Name" in i:
                    key2source[i["Key"]] = i["Name"]
                else:
                    key2source[i["Key"]] = i["Package"]
        fl = fl[batchsize:]

    return {
        "onlyleft": onlyleft,
        "onlyright": onlyright,
        "diffver": diffver,
        "key2pe": key2pe,
        "key2source": key2source,
    }


def backend_diff_dists(
    dist: str, leftenv: str, leftsnap: str, rightenv: str, rightsnap: str
) -> dict:
    leftdist = de2str(dist, leftenv)
    rightdist = de2str(dist, rightenv)
    c = jennyconfig["dists"][leftdist]

    components = c["components"]
    onlyleft = []
    onlyright = []
    diffver = []
    suffix = str(uuid.uuid4())
    key2source = {}
    for comp in components:
        if leftsnap:
            sn1 = "%s_snapfor_%s" % (dec2str(dist, leftenv, comp), leftsnap)
        else:
            sn1 = "%s_%s_tmpfordiff" % (dec2str(dist, leftenv, comp), suffix)
            if jennyconfig["dists"][leftdist]["ismirror"]:
                am.aptly_via_api.api_mirror_snapshot(dec2str(dist, leftenv, comp), sn1)
            else:
                am.aptly_via_api.api_repos_snapshot(dec2str(dist, leftenv, comp), sn1)
        if rightsnap:
            sn2 = "%s_snapfor_%s" % (dec2str(dist, rightenv, comp), rightsnap)
        else:
            sn2 = "%s_%s_tmpfordiff" % (dec2str(dist, rightenv, comp), suffix)
            if jennyconfig["dists"][rightdist]["ismirror"]:
                am.aptly_via_api.api_mirror_snapshot(dec2str(dist, rightenv, comp), sn2)
            else:
                am.aptly_via_api.api_repos_snapshot(dec2str(dist, rightenv, comp), sn2)

        ###
        diffdata = _backend_diff_snaps(sn1, leftdist, sn2, rightdist, comp)
        onlyleft += diffdata["onlyleft"]
        onlyright += diffdata["onlyright"]
        diffver += diffdata["diffver"]
        key2source |= diffdata["key2source"]
        # Workaround for https://github.com/aptly-dev/aptly/issues/1619
        # if not leftsnap:
        #     am.aptly_via_api.api_snapshots_delete(sn1)
        # if not rightsnap:
        #     am.aptly_via_api.api_snapshots_delete(sn2)

    res = {
        "onlyleft": onlyleft,
        "onlyright": onlyright,
        "diffver": diffver,
        "dist": dist,
        "leftenv": leftenv,
        "rightenv": rightenv,
        "leftdist": leftdist,
        "rightdist": rightdist,
        "key2source": key2source,
    }
    return res


def backend_diff_dists_grouped(
    dist: str,
    leftenv: str,
    leftsnap: str,
    rightenv: str,
    rightsnap: str,
    package_filter: list[str] = None,
) -> dict:
    diffdata = backend_diff_dists(dist, leftenv, leftsnap, rightenv, rightsnap)

    pmap = diffdata["key2source"]

    diffdata_grouped = {}
    for only in ["onlyleft", "onlyright"]:
        diffdata_grouped[only] = {}
        for i in diffdata[only]:
            if i.key in pmap:
                source_package = pmap[i.key]
            else:
                source_package = i.name
            if package_filter and (source_package not in package_filter):
                continue
            if source_package not in diffdata_grouped[only]:
                diffdata_grouped[only][source_package] = []
            diffdata_grouped[only][source_package].append(i)

    diffdata_grouped["diffver"] = {}
    for i in diffdata["diffver"]:
        source_package = pmap[i[0].key]
        if package_filter and (source_package not in package_filter):
            continue
        if source_package not in diffdata_grouped["diffver"]:
            diffdata_grouped["diffver"][source_package] = []
        diffdata_grouped["diffver"][source_package].append(i)

    for k in diffdata:
        if k not in diffdata_grouped:
            diffdata_grouped[k] = diffdata[k]

    diffdict = {}
    for side in ["left", "right"]:
        only = f"only{side}"
        for sourcepkg, data in diffdata_grouped[only].items():
            if sourcepkg not in diffdict:
                diffdict[sourcepkg] = {}
            for binpkg in data:
                pv = f"{binpkg.name}/{binpkg.architecture}/{binpkg.component}"
                if pv not in diffdict[sourcepkg]:
                    diffdict[sourcepkg][pv] = {
                        "name": binpkg.name,
                        "architecture": binpkg.architecture,
                        "component": binpkg.component,
                    }
                if side not in diffdict[sourcepkg][pv]:
                    diffdict[sourcepkg][pv][side] = set()
                diffdict[sourcepkg][pv][side].add(binpkg.version)

    for sourcepkg, data in diffdata_grouped["diffver"].items():
        if package_filter and (sourcepkg not in package_filter):
            continue
        if sourcepkg not in diffdict:
            diffdict[sourcepkg] = {}
        for binlist in data:
            binpkg = binlist[0]
            pv = f"{binpkg.name}/{binpkg.architecture}/{binpkg.component}"
            for side in ["left", "right"]:
                if pv not in diffdict[sourcepkg]:
                    diffdict[sourcepkg][pv] = {
                        "name": binpkg.name,
                        "architecture": binpkg.architecture,
                        "component": binpkg.component,
                    }
                if side not in diffdict[sourcepkg][pv]:
                    diffdict[sourcepkg][pv][side] = set()
            diffdict[sourcepkg][pv]["left"].add(binlist[0].version)
            diffdict[sourcepkg][pv]["right"].add(binlist[1].version)

    diffdata_grouped["diffs"] = diffdict
    return diffdata_grouped


def backend_migrate_packages_expert(
    fromdist: str,
    fromenv: str,
    todist: str,
    toenv: str,
    tocomp: str,
    pkgs: list[str],
    asyncpub=False,
) -> None:
    backend_remove_packages(
        distribution=todist,
        environment=toenv,
        packages=pkgs,
        component=tocomp,
        publish=False,
        asyncpub=asyncpub,
    )
    if pkgs:
        # 1. Build one single, large query formula from all package names.
        formula = "|".join(
            [
                "($Source (= %(pname)s),($PackageType (= deb)|$PackageType (= udeb)))|(Name (= %(pname)s))"
                % {"pname": p}
                for p in pkgs
            ]
        )

        # 2. Execute the search query once to get all matching packages.
        plist = backend_read_packages(de2str(fromdist, fromenv), q=formula)

        # 3. Extract all the package keys from the result.
        keylist = [p.key for p in plist]

        # 4. If packages were found, add them all in a single API call.
        if keylist:
            am.aptly_via_api.api_repos_add_packages(
                dec2str(todist, toenv, tocomp), {"PackageRefs": keylist}
            )

    backend_publish_dist(de2str(todist, toenv), asyncpub=asyncpub)


def backend_migrate_packages(
    fromenv: str,
    fromsnap: str,
    toenv: str,
    srcpkgs: dict[str, list[str]] = dict,
    component: str = None,
    asyncpub=False,
) -> None:
    migrated = {}
    impacted_dists = set()
    for d in srcpkgs:
        migrated[d] = []
        fromdist = de2str(d, fromenv)
        # Remove old packages before migrating.
        backend_remove_packages(
            distribution=d,
            environment=toenv,
            packages=srcpkgs[d],
            component=component,
            publish=False,
            asyncpub=asyncpub,
        )
        impacted_dists.add(de2str(d, toenv))

        packages_to_migrate = list(srcpkgs[d])
        if not packages_to_migrate:
            continue

        # 1. Build one single, large search formula from all package names.
        # This avoids looping and sending multiple search queries.
        formula = "|".join(
            [
                "($Source (= %(pname)s),($PackageType (= deb)|$PackageType (= udeb)))|(Name (= %(pname)s))"
                % {"pname": p}
                for p in packages_to_migrate
            ]
        )

        # 2. Execute the search query only once to get all relevant packages.
        all_found_packages = backend_read_packages(fromdist, fromsnap, q=formula)

        # 3. Group the found packages by their component.
        packages_by_component = {}
        for p in all_found_packages:
            if component and p.component != component:
                continue
            if p.component not in packages_by_component:
                packages_by_component[p.component] = []
            packages_by_component[p.component].append(p)

        # 4. For each component, add all its packages in a single API call.
        for comp, packages_in_comp in packages_by_component.items():
            package_keys = [p.key for p in packages_in_comp]
            if package_keys:
                am.aptly_via_api.api_repos_add_packages(
                    dec2str(d, toenv, comp), {"PackageRefs": package_keys}
                )
            migrated[d].extend(packages_in_comp)

    # Publish all impacted distributions.
    for dist in sorted(list(impacted_dists)):
        backend_publish_dist(dist, asyncpub=asyncpub)

    # Workaround for https://github.com/aptly-dev/aptly/issues/1619
    backend_drop_old_tmp_snapshots()

    return migrated


def backend_migrate_all_packages(
    fromenv: str,
    toenv: str,
    dists: list[str],
    component: str = None,
    asyncpub=False,
) -> None:
    migrated = {}
    impacted_dists = set()
    for d in dists:
        migrated[d] = []
        fromdist = de2str(d, fromenv)
        # Remove all existing packages from the destination to ensure a clean migration.
        backend_remove_packages(
            distribution=d,
            environment=toenv,
            packages=["*"],
            component=component,
            publish=False,
            asyncpub=asyncpub,
        )
        impacted_dists.add(de2str(d, toenv))

        # Read all packages from the source distribution at once.
        plistfrom = backend_read_packages(fromdist)

        # Group packages by their component.
        plistbycomp = {}
        for p in plistfrom:
            # If a specific component is targeted, skip others.
            if component and p.component != component:
                continue
            if p.component not in plistbycomp:
                plistbycomp[p.component] = []
            plistbycomp[p.component].append(p)

        # Process each component's packages.
        for comp, packages in plistbycomp.items():
            # Collect all package keys for the current component.
            all_package_keys = [p.key for p in packages]

            if all_package_keys:
                # Add all packages for this component in a single API call.
                # The 'while' loop that processed keys in batches has been removed.
                logger.info(
                    "Migrating %d packages to dist '%s' component '%s'.",
                    len(all_package_keys),
                    de2str(d, toenv, comp),
                    comp,
                )
                am.aptly_via_api.api_repos_add_packages(
                    dec2str(d, toenv, comp), {"PackageRefs": all_package_keys}
                )
                migrated[d].extend(packages)

    # Publish all impacted distributions after all migrations are done.
    for dist in sorted(list(impacted_dists)):
        backend_publish_dist(dist, asyncpub=asyncpub)

    # Workaround for https://github.com/aptly-dev/aptly/issues/1619
    backend_drop_old_tmp_snapshots()
    return migrated


def backend_remove_packages(
    distribution: str,
    environment: str,
    packages: list[str],
    component: str = None,
    publish: bool = True,
    asyncpub=False,
) -> list[PackageEntry]:
    if "*" in packages:
        formula = "$PackageType (= deb)|$PackageType (= udeb)|$PackageType (= source)"
    else:
        formula = "|".join(
            [
                "($Source (= %(pname)s),($PackageType (= deb)|$PackageType (= udeb)))|(Name (= %(pname)s),$PackageType (= source))"
                % {"pname": package}
                for package in packages
            ]
        )
    return backend_remove_packages_from_formula(
        distribution, environment, formula, component, publish, asyncpub=asyncpub
    )


def backend_remove_packages_from_formula(
    distribution: str,
    environment: str,
    formula: str,
    component: str = None,
    publish: bool = True,
    asyncpub=False,
) -> list[PackageEntry]:
    dist = de2str(distribution, environment)
    plist = backend_read_packages(dist, q=formula)
    plistbycomp = {}
    for p in plist:
        if component and p.component != component:
            continue
        if p.component not in plistbycomp:
            plistbycomp[p.component] = []
        plistbycomp[p.component].append(p)
    removed = []
    for comp in plistbycomp:
        crit = [p.key for p in plistbycomp[comp]]
        if crit:
            logger.warning("Deleting all %d packages", len(crit))
            _, res = am.aptly_via_api.api_repos_delete_packages(
                dec2str(distribution, environment, comp),
                {"PackageRefs": crit},
            )
        else:
            logger.warning("No packages to delete.")
        removed.extend(plistbycomp[comp])
    if publish:
        backend_publish_dist(dist, asyncpub=asyncpub)
    return removed


def backend_empty_repository(
    distribution: str, environment: str, asyncpub=False
) -> list[PackageEntry]:
    return backend_remove_packages_from_formula(
        distribution, environment, "Name", publish=False, asyncpub=asyncpub
    )


def backend_include_changes(dist: str, changes: str, asyncpub=False) -> None:
    c = jennyconfig["dists"][dist]
    distcomponents = c["components"]
    if c["ismirror"]:
        return

    distribution, environment = str2de(dist)

    packagedir = os.path.dirname(changes)
    packagefiles = {os.path.basename(changes): open(changes, mode="rb")}
    for stanza in deb822.Packages.iter_paragraphs(open(changes)):
        if "Files" in stanza:
            for line in stanza["Files"].split("\n"):
                line = line.strip()
                if not line:
                    continue
                filename = line.split(" ")[4]
                packagefiles[filename] = open(
                    os.path.join(packagedir, filename), mode="rb"
                )
                if filename.endswith(".deb") or filename.endswith(".udeb"):
                    control = debfile.DebFile(
                        os.path.join(packagedir, filename)
                    ).debcontrol()
                    if "Section" in control:
                        component = (
                            control["Section"].split("/")[0]
                            if control["Section"].split("/")[0] in distcomponents
                            else distcomponents[0]
                        )
        if "Source" in stanza:
            backend_remove_packages(
                distribution=c["basename"],
                environment=c["env"],
                packages=[stanza["Source"]],
                component=component,
                publish=False,
            )
    tmp = str(uuid.uuid4())
    am.aptly_via_api.api_files_upload(tmp, files=packagefiles)
    dec = dec2str(distribution, environment, component)
    am.aptly_via_api.api_repos_add_from_upload(dec, tmp)
    am.aptly_via_api.api_files_delete_dir(tmp)
    for filename in packagefiles:
        os.unlink(os.path.join(packagedir, filename))

    backend_publish_dist(dist, asyncpub=asyncpub)


def backend_include_debs(dist: str, debs: list[str], asyncpub=False) -> None:
    c = jennyconfig["dists"][dist]
    distcomponents = c["components"]
    if c["ismirror"]:
        return
    distribution, environment = str2de(dist)
    packagefiles = {}
    tmp = str(uuid.uuid4())
    removesets = {}
    for deb in debs:
        packagefiles = {os.path.basename(deb): open(deb, mode="rb")}
        # Search component in debian/control or set to first component of distribution
        control = debfile.DebFile(deb).debcontrol()
        if "Section" in control:
            component = (
                control["Section"].split("/")[0]
                if control["Section"].split("/")[0] in distcomponents
                else distcomponents[0]
            )
            target = f"{tmp}-{component}"
            if component not in removesets:
                removesets[component] = set()
        if "Source" in control:
            # The Source: field may contain a version number, strip it
            removesets[component].add(re.sub(" .*", "", control["Source"]))
        elif "Package" in control:
            removesets[component].add(control["Package"])
        am.aptly_via_api.api_files_upload(target, files=packagefiles)

    for component in removesets:
        backend_remove_packages(
            distribution=c["basename"],
            environment=c["env"],
            packages=removesets[component],
            component=component,
            publish=False,
        )
        dec = dec2str(distribution, environment, component)
        target = f"{tmp}-{component}"
        am.aptly_via_api.api_repos_add_from_upload(dec, target)
        am.aptly_via_api.api_files_delete_dir(target)

    for deb in debs:
        packagedir = os.path.dirname(deb)
        os.unlink(os.path.join(packagedir, deb))

    backend_publish_dist(dist, asyncpub=asyncpub)


def get_changes_referenced_files(changes_path: str) -> set[str]:
    """Parse a .changes file using deb822 to extract the referenced files.

    Reuses the exact same extraction pattern as backend_include_changes
    (iterating over deb822 paragraphs and splitting the 'Files' field).
    """
    files: set[str] = set()
    try:
        with open(changes_path, "r", encoding="utf-8", errors="replace") as f:
            for stanza in deb822.Packages.iter_paragraphs(f):
                if "Files" in stanza:
                    for line in stanza["Files"].split("\n"):
                        line = line.strip()
                        if not line:
                            continue
                        parts = line.split(" ")
                        if len(parts) >= 5:
                            files.add(parts[4])
    except Exception as exc:
        logger.error("Failed to parse %s: %s", changes_path, exc)
    return files


def process_ready_changes(dist: str, incomingdir: str) -> set[str]:
    """Inspect all *.changes in incomingdir and process complete sets.

    Returns the set of filenames that are referenced by pending (incomplete)
    .changes files, preventing standalone .deb ingestion from picking them up.
    """
    pending_referenced_files: set[str] = set()

    for changesfile in glob.glob(os.path.join(incomingdir, "*.changes")):
        if not os.path.exists(changesfile):
            continue

        expected_files = get_changes_referenced_files(changesfile)
        if not expected_files:
            continue

        missing = [
            f
            for f in expected_files
            if not os.path.exists(os.path.join(incomingdir, f))
        ]

        if not missing:
            logger.info(
                "All files present for %s in %s, processing changes...",
                changesfile,
                dist,
            )
            backend_include_changes(dist, changesfile, asyncpub=False)
            logger.warning("Included %s in %s", changesfile, dist)
        else:
            logger.debug(
                "Waiting for missing files for %s in %s: %s",
                changesfile,
                dist,
                missing,
            )
            pending_referenced_files.update(missing)

    return pending_referenced_files


def backend_incoming_daemon() -> None:
    am.refresh_repo_list()
    i = inotify.adapters.Inotify()
    watched: dict[str, str] = {}

    # Initialize watches and process backlog
    for d in jennyconfig["dists"]:
        c = jennyconfig["dists"][d]
        if c["ismirror"]:
            continue

        incomingdir = os.path.join(jenny_basedir, "incoming", d)
        os.makedirs(incomingdir, exist_ok=True)
        i.add_watch(incomingdir)
        watched[incomingdir] = d
        logger.warning("Watching %s", incomingdir)

        # 1. Process complete .changes first, gather files still awaiting missing parts
        pending_refs = process_ready_changes(d, incomingdir)

        # 2. Ingest standalone .deb files not tied to any pending .changes
        for debfile_path in glob.glob(os.path.join(incomingdir, "*.deb")):
            if os.path.basename(debfile_path) in pending_refs:
                continue
            backend_include_debs(d, [debfile_path], asyncpub=False)
            logger.warning("Included standalone deb %s in %s", debfile_path, d)

    # Main inotify event loop
    for event in i.event_gen(yield_nones=False):
        _, type_names, path, filename = event

        if path not in watched:
            continue

        # Ignore temporary files or irrelevant extensions
        if not (
            filename.endswith(".changes")
            or filename.endswith(".deb")
            or filename.endswith(".buildinfo")
        ):
            continue

        # Only act once files are fully written and closed or moved in atomically
        if not (set(type_names) & {"IN_CLOSE_WRITE", "IN_MOVED_TO"}):
            continue

        filepath = os.path.join(path, filename)
        if not os.path.exists(filepath):
            continue

        dist = watched[path]

        # 1. Check if this new arrival completes any pending .changes
        pending_refs = process_ready_changes(dist, path)

        # 2. If it is a .deb and not part of any pending .changes, treat as standalone
        if filename.endswith(".deb") and os.path.exists(filepath):
            if filename not in pending_refs:
                backend_include_debs(dist, [filepath], asyncpub=False)
                logger.warning("Included standalone deb %s in %s", filepath, dist)


def backend_publish_dist(dist: str, asyncpub=False) -> None:
    logger.warning("backend_publish_dist (%s))", dist)
    for target_name, target_data in jennyconfig["publishes"].items():
        for target_dist in target_data["dists"]:
            if dist == de2str(target_dist, target_data["env"]):
                backend_publish(target_name, [target_dist], asyncpub=asyncpub)


def backend_publish(target: str, sources: list[str] = None, asyncpub=False) -> None:
    _fill_publish_prefixes()
    if target == "all":
        for t in jennyconfig["publishes"]:
            backend_publish(t, asyncpub=asyncpub)
        return

    pub = jennyconfig["publishes"][target]

    suffix = str(uuid.uuid4())
    # If sources is empty, launch publication for all dists of target
    if not sources:
        sources = pub["dists"]
    for s in sources:
        source = de2str(s, pub["env"])
        if source not in jennyconfig["dists"]:
            logger.warning(
                "%s not allowed to publish for environnement %s", source, target
            )
            continue
        logger.warning("backend_publish for dist %s", s)
        c = jennyconfig["dists"][source]
        snapnames = {}
        logger.warning("publish %s for environnement %s", s, target)

        # For each components: create mirror/repo snapshot, then
        for comp in c["components"]:
            mname = dec2str(s, pub["env"], comp)
            snap = "%s_%s_tmpforpublish" % (dec2str(s, pub["env"], comp), suffix)
            snapnames[mname] = snap
            if jennyconfig["dists"][source]["ismirror"]:
                logger.warning("mirror %s", snap)
                try:
                    status_code, ret = am.aptly_via_api.api_mirror_snapshot(mname, snap)
                except HTTPException as e:
                    if e.status_code == 400:
                        if "mirror not updated" in e.json["error"]:
                            logger.warning("start update of mirror %s", mname)
                            am.aptly_via_api.api_mirror_update(mname)
                            logger.warning("create snap of mirror %s: %s", mname, snap)
                            am.aptly_via_api.api_mirror_snapshot(mname, snap)
                    else:
                        raise
            else:
                logger.warning("create snap of repo %s: %s", mname, snap)
                print(am.aptly_via_api.api_repos_snapshot(mname, snap)[1])

        # Prepare body request of API publication
        if jennyconfig["publishes"][target]["type"] == "filesystem":
            prefix = "filesystem:%(prefix)s:%(target)s" % {
                "prefix": jennyconfig["publishes"][target]["publishprefix"],
                "target": target,
            }
        elif jennyconfig["publishes"][target]["type"] == "s3":
            prefix = "s3:%(target)s:%(prefix)s" % {
                "target": target,
                "prefix": jennyconfig["publishes"][target]["prefix"],
            }
        else:
            prefix = None
            raise KeyError
        distribution = s + pub["suffix"]
        sources = [
            {"Name": snapnames[dec2str(s, pub["env"], c)], "Component": c}
            for c in jennyconfig["dists"][source]["components"]
        ]
        spec = {
            "Signing": {
                "GpgKey": jennyconfig["publishes"][target]["signkey"],
                "Skip": not jennyconfig["publishes"][target]["signexports"],
            },
            "SkipContents": True,
        }
        if (
            "backports" in jennyconfig["dists"][source]
            and jennyconfig["dists"][source]["backports"]
        ):
            spec["NotAutomatic"] = "yes"
            spec["ButAutomaticUpgrades"] = "yes"
        spec["Architectures"] = jennyconfig["dists"][source]["architectures"]
        spec["Distribution"] = distribution
        spec["Sources"] = sources
        spec["SourceKind"] = "snapshot"
        spec["Snapshots"] = sources
        spec["MultiDist"] = True
        try:
            publish = am.aptly_via_api.api_publish_get(prefix, distribution)[1]
        except:
            publish = None
        if publish:
            published_components = set(
                {source["Component"] for source in publish["Sources"]}
            )
            logger.warning("%s/%s published repo exists", prefix, distribution)
            if set(c["components"]) != set(published_components):
                logger.warning("start replace source components for %s", s)
                am.aptly_via_api.api_publish_replace_source_components(
                    prefix, distribution, sources
                )
                am.aptly_via_api.api_publish_update_published_repository(
                    prefix, distribution, spec
                )
            need_update = False
            field_changed = set()
            for field in spec.keys():
                # Signing field is not present in GET /api/publish response
                # The Sources and Snapshots fields may change with each publication.
                if field not in ("Signing", "Snapshots", "Sources", "MultiDist"):
                    if isinstance(spec[field], list):
                        if set(spec[field]) != set(publish[field]):
                            field_changed.add(field)
                            need_update = True

                    elif isinstance(spec[field], str) or isinstance(spec[field], bool):
                        if spec[field] != publish[field]:
                            field_changed.add(field)
                            need_update = True
                    else:
                        logger.warning(
                            "%s type unmanaged for %s field", type(spec[field]), field
                        )

            # We are forced to delete the publish repo and recreate it because there is no API route to update it (to date).
            if need_update:
                logger.warning("%s field(s) changed on publish %s", field_changed, s)
                logger.warning("Drop publish %s", s)
                am.aptly_via_api.api_publish_delete(prefix, distribution, force=True)
                logger.warning("start publish create for %s", s)
                am.aptly_via_api.api_publish_create(prefix, spec, asyncpub=asyncpub)
            logger.warning("start publish update for %s", s)
            try:
                status_code, _ = am.aptly_via_api.api_publish_update(
                    prefix, distribution, spec, asyncpub=asyncpub
                )
            except HTTPException as e:
                logger.warning(
                    "publish update not ok for %s, error: %d", s, e.status_code
                )
                if not pub["ignore-errors"]:
                    raise
            else:
                logger.warning("publish update ok for %s", s)
        else:
            logger.warning("start publish create for %s", s)
            try:
                status_code, _ = am.aptly_via_api.api_publish_create(
                    prefix, spec, asyncpub=asyncpub
                )
            except HTTPException as e:
                logger.warning(
                    "publish create not ok for %s, error: %d", s, e.status_code
                )
                if not pub["ignore-errors"]:
                    raise
            else:
                logger.warning("publish create ok for %s", s)


def backend_fill_distribution_from_source(
    distribution: str, environment: str, url: str, suite: str, asyncpub=False
) -> None:
    logger.warning(
        "Filling distribution %s from url %s with suite %s", distribution, url, suite
    )
    logger.warning("First, emptying target repository %s/%s", distribution, environment)
    backend_empty_repository(distribution, environment)
    d = de2str(distribution, environment)
    c = jennyconfig["dists"][d]
    am.refresh_mirror_list()
    for comp in c["components"]:
        mname = dec2str(distribution, environment, comp)
        if mname not in am.mirrors:
            logger.warning("Need to create mirror %s", mname)
            spec = {
                "Name": mname,
                "ArchiveURL": url,
                "Distribution": suite,
                "Components": [comp] if comp != "flat" else [],
                "Architectures": c["binary-architectures"],
                "DownloadSources": c["has-sources"],
                # Workaround for https://github.com/aptly-dev/aptly/issues/1673
                "DownloadUdebs": c["udebs"]
                if "udebs" in c and comp == "main"
                else False,
            }
            # Workaround for packages being referenced in Sources but not actually present
            spec["Filter"] = "!Extra-Source-Only (yes)"

            _, res = am.aptly_via_api.api_mirror_create(spec)
            if "error" in res:
                logger.warning(res)
                logger.warning("Skipping")
                sys.exit(1)
                continue
        else:
            logger.warning("Mirror %s already exists", mname)
        logger.warning("Updating mirror %s", mname)
        _backend_update_mirror(mname)
        logger.warning("Getting package list from %s", mname)
        _, data = am.aptly_via_api.api_mirror_packages(mname, spec={})
        logger.debug(data)
        logger.warning("Migrating packages from %s", mname)
        if data:
            logger.warning("Migrating all %d packages from %s", len(data), mname)
            _, res = am.aptly_via_api.api_repos_add_packages(
                dec2str(distribution, environment, comp),
                {"PackageRefs": data},
            )
            if "error" in res:
                logger.error("Failed to add packages to repository: %s", res)
        else:
            logger.warning("No packages to migrate from mirror %s", mname)
        logger.warning("Dropping temp mirror %s", mname)
        am.aptly_via_api.api_mirror_delete(mname)
    logger.warning("Scheduling publication repo %s/%s", environment, distribution)
    backend_publish_dist(d, asyncpub=asyncpub)


def backend_search_package(
    package: str,
    dists: list[str] = None,
    envs: list[str] = None,
    stages: list[str] = None,
) -> dict[str, list[AptlyPackageEntry]]:
    res = {}
    spec = {
        "q": f"(Name (= {package}))|($Source (= {package}))",
    }

    for d in jennyconfig["dists"]:
        c = jennyconfig["dists"][d]
        if dists and c["basename"] not in dists:
            continue
        if envs and c["env"] not in envs:
            continue
        if stages and not (set(stages) & set(c["stages"])):
            continue
        for comp in c["components"]:
            mname = dec2str(c["basename"], c["env"], comp)
            if c["ismirror"]:
                # for i in am.aptly_via_api.api_mirror_packages(mname, spec=spec):
                #    logger.warning("%s -- %s -- %s", i, d, comp)
                try:
                    r = [
                        _parsetope(i, d, comp)
                        for i in am.aptly_via_api.api_mirror_packages(mname, spec=spec)[
                            1
                        ]
                    ]
                except ValueError:
                    r = []
            else:
                # for i in am.aptly_via_api.api_repos_packages(mname, spec=spec):
                #    logger.warning("%s -- %s -- %s", i, d, comp)
                try:
                    r = [
                        _parsetope(i, d, comp)
                        for i in am.aptly_via_api.api_repos_packages(mname, spec=spec)[
                            1
                        ]
                    ]
                except ValueError:
                    r = []
            if r:
                key = (c["basename"], c["env"], comp)
                res[key] = r

    return res


def backend_drop_old_tmp_snapshots() -> None:
    for i in am.aptly_via_api.api_snapshots_list()[1]:
        name = i["Name"]
        if not re.search("_tmpfor", name):
            continue
        # There is also a datetime.datetime.fromisoformat() method,
        # but it only works with versions of Python more recent than
        # we currently have
        createdat = dateutil.parser.isoparse(i["CreatedAt"])
        if not createdat < datetime.datetime.now(
            datetime.timezone.utc
        ) - datetime.timedelta(days=1):
            continue
        logger.warning("Deleting snapshot %s", name)
        am.aptly_via_api.api_snapshots_delete(name)


def backend_drop_old_autosnapshots() -> None:
    for i in am.aptly_via_api.api_snapshots_list()[1]:
        name = i["Name"]
        if not re.search("autosnap", name):
            continue
        # There is also a datetime.datetime.fromisoformat() method,
        # but it only works with versions of Python more recent than
        # we currently have
        createdat = dateutil.parser.isoparse(i["CreatedAt"])
        if not createdat < datetime.datetime.now(
            datetime.timezone.utc
        ) - datetime.timedelta(days=30):
            continue
        logger.warning("Deleting snapshot %s", name)
        am.aptly_via_api.api_snapshots_delete(name)


def backend_drop_all_publish() -> None:
    for i in am.aptly_via_api.api_publish_list()[1]:
        print(i)
        distribution = i["Distribution"]
        prefix = i["Prefix"]
        storage = i["Storage"]
        logger.warning("Deleting published repo %s/%s", prefix, distribution)
        am.aptly_via_api.api_publish_delete(storage + ":" + prefix, distribution)


def backend_drop_upload_dirs() -> None:
    for d in am.aptly_via_api.api_files_list_dirs()[1]:
        logger.warning("Deleting upload dir %s", d)
        am.aptly_via_api.api_files_delete_dir(d)


def backend_add_package_from_files(
    distribution: str,
    environment: str,
    component: str,
    package: list[str],
    asyncpub=False,
) -> None:
    """$ curl -X POST http://localhost:8080/api/repos/repo1/file/aptly-0.9
    {"FailedFiles":[],"Report":{"Warnings":[],"Added":["aptly_0.9~dev+217+ge5d646c_i386 added"],"Removed":[]}}
    """
    dec = dec2str(distribution, environment, component)
    de = de2str(distribution, environment)
    if de not in jennyconfig["dists"]:
        raise KeyError(f"Unknown dist/env {distribution}/{environment}")
    if component not in jennyconfig["dists"][de]["components"]:
        raise KeyError(
            f"Unknown component {component} for dist/env {distribution}/{environment}"
        )
    if jennyconfig["dists"][de]["ismirror"]:
        raise RuntimeError("Can't insert packages into a mirror")
    tmp = str(uuid.uuid4())
    am.aptly_via_api.api_files_upload(
        tmp, files={os.path.basename(f): open(f, mode="rb") for f in package}
    )
    am.aptly_via_api.api_repos_add_from_upload(dec, tmp)
    backend_publish_dist(de, asyncpub=asyncpub)


def backend_list_snapshots() -> dict[str, dict[str, list[datetime.datetime]]]:
    snaps = {}
    for i in am.aptly_via_api.api_snapshots_list()[1]:
        name = i["Name"]
        m = re.search(r"(.*)_snapfor_(" + snapre + ")", name)
        if not m:
            continue
        name = m.group(2)
        _, env, _ = str2dec(m.group(1))
        createdat = dateutil.parser.isoparse(i["CreatedAt"]).astimezone(tz=tz)
        if env not in snaps:
            snaps[env] = {}
        if name in snaps[env]:
            snaps[env][name] = min(createdat, snaps[env][name])
        else:
            snaps[env][name] = createdat

    sortedsnaps = {}
    for env in snaps.keys():
        sortedsnaps[env] = {
            k: v
            for k, v in sorted(
                snaps[env].items(), key=lambda item: item[1], reverse=True
            )
        }
    return {
        env: sortedsnaps[env]
        for env in jennyconfig["environments"]
        if env in sortedsnaps
    }


def backend_create_snapshot(environment: str, name: str) -> None:
    _validate_snapshot_name(name)
    snaps = backend_list_snapshots()
    try:
        _ = snaps[environment][name]
        raise AlreadyExistsException(
            f"Snapshot {name} already exists for environment {environment}"
        )
    except KeyError:
        pass
    suffix = f"_snapfor_{name}"
    for de in jennyconfig["dists"]:
        dist, env = str2de(de)
        if env != environment:
            continue
        for comp in jennyconfig["dists"][de]["components"]:
            dec = dec2str(dist, environment, comp)
            sn = f"{dec}{suffix}"
            if jennyconfig["dists"][de]["ismirror"]:
                am.aptly_via_api.api_mirror_snapshot(dec, sn)
            else:
                am.aptly_via_api.api_repos_snapshot(dec, sn)


def backend_delete_snapshot(environment: str, name: str) -> None:
    _validate_snapshot_name(name)
    snaps = backend_list_snapshots()
    _ = snaps[environment][name]
    for i in am.aptly_via_api.api_snapshots_list()[1]:
        iname = i["Name"]
        m = re.search(r"(.*)_snapfor_(" + snapre + ")", iname)
        if not m:
            continue
        sname = m.group(2)
        _, senv, _ = str2dec(m.group(1))
        if sname == name and senv == environment:
            am.aptly_via_api.api_snapshots_delete(i["Name"])


def backend_cleanup() -> None:
    am.aptly_via_api.api_db_cleanup()


def backend_tasks() -> None:
    states = {
        0: "non lancée",
        1: "en cours",
        2: "succès",
        3: "échec",
    }
    tasks = []
    for t in am.aptly_via_api.api_tasks()[1]:
        # Update published snapshot repository filesystem:fs1:stable/trixie
        # The regex says:
        # anything, as long as possible, until a colon (named group "publishtype")
        # then anything, as long as possible, until another colon ("prefix")
        # then anything, as short as possible, until a slash ("publish")
        # then the rest ("dist"), which may include slashes
        show = False
        if m := re.search(
            "Update published snapshot repository (?P<publishtype>.*):(?P<prefix>.*):(?P<publish>.*?)/(?P<dist>.*)",
            t["Name"],
        ):
            t["publishtype"] = m.group("publishtype")
            t["prefix"] = m.group("prefix")
            t["publish"] = m.group("publish")
            t["dist"] = m.group("dist")
            show = True
        elif m := re.search(
            "Publish snapshot repository (?P<publishtype>.*):(?P<prefix>.*):(?P<publish>.*?)/(?P<dist>.*) with components",
            t["Name"],
        ):
            t["publishtype"] = m.group("publishtype")
            t["prefix"] = m.group("prefix")
            t["publish"] = m.group("publish")
            t["dist"] = m.group("dist")
            show = True
        if "State" in t and t["State"] in states:
            t["statetext"] = states[t["State"]]
        else:
            t["statetext"] = "inconnue"
        if show:
            tasks.append(t)
    tasks.reverse()
    return tasks


def backend_delete_task(tid: int):
    return am.aptly_via_api.api_task_delete(tid)[0]


def backend_clear_tasks():
    return am.aptly_via_api.api_tasks_clear()[1]


def backend_task_info(tid: int):
    return {
        "detail": am.aptly_via_api.api_task_detail(tid)[1],
        "output": am.aptly_via_api.api_task_output(tid)[1],
    }


am = AptlyManager(5)
