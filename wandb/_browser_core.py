"""In-process W&B transport for Pyodide.

This replaces the native wandb-core service with synchronous HTTP calls. It
keeps the transport separate from W&B's reusable Python types and public API.
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from pathlib import Path
from typing import Any

import requests


class BrowserCore:
    def __init__(self, base_url: str | None = None, api_key: str | None = None):
        self.base_url = (base_url or os.environ.get("WANDB_BASE_URL") or "").rstrip("/")
        self.api_key = api_key or os.environ.get("WANDB_API_KEY") or ""
        if not self.base_url or not self.api_key:
            raise ValueError("WANDB_BASE_URL and WANDB_API_KEY are required")
        basic = base64.b64encode(("api:" + self.api_key).encode()).decode()
        self.headers = {"Authorization": "Basic " + basic}

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = dict(self.headers)
        headers.update(kwargs.pop("headers", {}))
        response = requests.request(method, f"{self.base_url}/{path.lstrip('/')}",
                                    headers=headers, timeout=60, **kwargs)
        response.raise_for_status()
        return response.json() if response.content else None

    def graphql(self, operation: str, **variables: Any) -> dict:
        response = self.request("POST", "graphql", json={"operationName": operation,
                                 "variables": variables})
        if response.get("errors"):
            raise RuntimeError(response["errors"][0].get("message", "W&B API error"))
        return response.get("data") or {}

    def stream(self, entity: str, project: str, run_id: str,
               history: list[dict] | None = None, summary: dict | None = None,
               complete: bool = False, exitcode: int = 0) -> None:
        files = {}
        if history:
            files["wandb-history.jsonl"] = {"offset": 0,
                "content": [json.dumps(row, default=str) for row in history]}
        if summary is not None:
            files["wandb-summary.json"] = {"offset": 0,
                "content": [json.dumps(summary, default=str)]}
        self.request("POST", f"files/{entity}/{project}/{run_id}/file_stream",
                     json={"files": files, "complete": complete, "exitcode": exitcode})

    def upload_artifact(self, entity: str, project: str, artifact: "BrowserArtifact") -> str:
        created = self.graphql("CreateArtifact", input={
            "entityName": entity, "projectName": project,
            "artifactCollectionName": artifact.name,
            "artifactTypeName": artifact.type,
            "description": artifact.description,
        })["createArtifact"]["artifact"]
        artifact_id = created["id"]
        entries = [{"artifactID": artifact_id, "name": name}
                   for name in artifact.files]
        if entries:
            edges = self.graphql("CreateArtifactFiles", input={"artifactFiles": entries})[
                "createArtifactFiles"]["files"]["edges"]
            for (name, path), edge in zip(artifact.files.items(), edges):
                response = requests.put(edge["node"]["uploadUrl"], data=path.read_bytes(),
                                        timeout=60)
                response.raise_for_status()
        self.graphql("CommitArtifact", artifactID=artifact_id)
        return artifact_id


class BrowserArtifact:
    def __init__(self, name: str, type: str, description: str | None = None,
                 metadata: dict | None = None, **kwargs: Any):
        self.name = name
        self.type = type
        self.description = description
        self.metadata = metadata or {}
        self.files: dict[str, Path] = {}
        self.id: str | None = None

    def add_file(self, local_path: str, name: str | None = None, **kwargs: Any):
        path = Path(local_path)
        self.files[name or path.name] = path
        return self

    def add_dir(self, local_path: str, **kwargs: Any):
        root = Path(local_path)
        for path in root.rglob("*"):
            if path.is_file():
                self.add_file(str(path), str(path.relative_to(root)).replace("\\", "/"))
        return self

    def wait(self):
        return self


class BrowserRun:
    def __init__(self, core: BrowserCore, entity: str, project: str,
                 run_id: str, name: str | None = None, config: dict | None = None,
                 tags: list[str] | None = None, job_type: str | None = None,
                 **kwargs: Any):
        self._core = core
        self.entity = entity
        self.project = project
        self.id = run_id
        self.name = name or run_id
        self.config = config or {}
        self.tags = tags or []
        self.job_type = job_type
        self.summary: dict = {}
        self._history: list[dict] = []
        self._step = 0
        self._finished = False
        core.graphql("UpsertBucket", entity=entity, project=project, name=run_id,
                     displayName=self.name, config=json.dumps(self.config, default=str),
                     tags=self.tags, jobType=job_type, state="running")

    def log(self, data: dict, step: int | None = None, commit: bool = True,
            **kwargs: Any) -> None:
        if self._finished:
            raise RuntimeError("Run has already finished")
        row = dict(data)
        row["_step"] = self._step if step is None else step
        self._step = row["_step"] + 1
        self._history.append(row)
        self.summary.update({k: v for k, v in data.items() if not k.startswith("_")})
        self._core.stream(self.entity, self.project, self.id, history=[row])

    def log_artifact(self, artifact: BrowserArtifact, **kwargs: Any) -> BrowserArtifact:
        artifact.id = self._core.upload_artifact(self.entity, self.project, artifact)
        return artifact

    def finish(self, exit_code: int = 0, **kwargs: Any) -> None:
        if self._finished:
            return
        self._core.stream(self.entity, self.project, self.id,
                          summary=self.summary, complete=True, exitcode=exit_code)
        self._core.graphql("UpsertBucket", entity=self.entity, project=self.project,
                           name=self.id, state="finished" if exit_code == 0 else "failed",
                           summaryMetrics=json.dumps(self.summary, default=str))
        self._finished = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.finish(exit_code=1 if exc_type else 0)
        return False


class BrowserSavedRun:
    def __init__(self, node: dict):
        self.id = node.get("name") or ""
        self.name = node.get("displayName") or self.id
        self.state = node.get("state") or ""
        value = node.get("summaryMetrics") or "{}"
        self.summary = json.loads(value) if isinstance(value, str) else value
        value = node.get("config") or "{}"
        self.config = json.loads(value) if isinstance(value, str) else value


class BrowserSavedArtifact:
    def __init__(self, core: BrowserCore, entity: str, project: str,
                 name: str, alias: str, membership: dict):
        self._core = core
        self.entity = entity
        self.project = project
        self.name = name
        self.alias = alias
        self.id = membership["id"]
        self.version = f"v{membership['versionIndex']}"

    def download(self, root: str | None = None) -> str:
        destination = Path(root or self.name)
        destination.mkdir(parents=True, exist_ok=True)
        edges = self._core.graphql("GetArtifactMembershipFileUrls",
                   entity=self.entity, project=self.project,
                   collection=self.name, alias=self.alias)["project"][
                   "artifactCollection"]["artifactMembership"]["files"]["edges"]
        for edge in edges:
            item = edge["node"]
            relative = Path(item["name"])
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"Invalid artifact path: {item['name']}")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            response = requests.get(item["directUrl"], timeout=60)
            response.raise_for_status()
            target.write_bytes(response.content)
        return str(destination)


class BrowserApi:
    def __init__(self, api_key: str | None = None, overrides: dict | None = None,
                 timeout: int | None = None, **kwargs: Any):
        self._core = BrowserCore((overrides or {}).get("base_url"), api_key)

    def runs(self, path: str, per_page: int = 50, **kwargs: Any):
        entity, project = path.strip("/").split("/", 1)
        cursor = 0
        while True:
            payload = self._core.graphql("Runs", entity=entity, project=project,
                                         perPage=per_page, cursor=str(cursor))["project"]
            if not payload:
                return
            group = payload["runs"]
            for edge in group["edges"]:
                detail = self._core.graphql("Run", entity=entity, project=project,
                                            name=edge["node"]["name"])["project"]["run"]
                yield BrowserSavedRun(detail)
            if not group["pageInfo"]["hasNextPage"]:
                break
            cursor = int(group["pageInfo"]["endCursor"])

    def run(self, path: str) -> BrowserSavedRun:
        entity, project, name = path.strip("/").split("/", 2)
        payload = self._core.graphql("Run", entity=entity, project=project,
                                     name=name)["project"]
        if not payload or not payload.get("run"):
            raise KeyError(path)
        return BrowserSavedRun(payload["run"])

    def artifact(self, name: str, type: str | None = None) -> BrowserSavedArtifact:
        entity, project, ref = name.strip("/").split("/", 2)
        collection, _, alias = ref.partition(":")
        alias = alias or "latest"
        payload = self._core.graphql("ArtifactMembershipByName", entity=entity,
                                     project=project, name=f"{collection}:{alias}")["project"]
        membership = payload["artifactCollectionMembership"] if payload else None
        if not membership:
            raise KeyError(name)
        return BrowserSavedArtifact(self._core, entity, project, collection, alias, membership)


def install(module) -> None:
    """Bind browser transport at the same top-level entry points as W&B."""
    active: list[BrowserRun | None] = [None]

    def init(*, entity=None, project=None, id=None, name=None, config=None,
             tags=None, job_type=None, **kwargs):
        core = BrowserCore()
        entity = entity or os.environ.get("WANDB_ENTITY") or "taiq"
        project = project or os.environ.get("WANDB_PROJECT") or "default"
        active[0] = BrowserRun(core, entity, project, id or uuid.uuid4().hex[:8],
                               name=name, config=config, tags=tags,
                               job_type=job_type, **kwargs)
        module.run = active[0]
        module.config = active[0].config
        module.summary = active[0].summary
        return active[0]

    def current() -> BrowserRun:
        if active[0] is None:
            raise RuntimeError("Call wandb.init() before logging")
        return active[0]

    def finish(*args, **kwargs):
        current().finish(*args, **kwargs)
        active[0] = None
        module.run = None

    def sweep(sweep: dict, entity=None, project=None, **kwargs):
        core = BrowserCore()
        result = core.graphql("UpsertSweep", entityName=entity or os.environ.get("WANDB_ENTITY") or "taiq",
                              projectName=project or os.environ.get("WANDB_PROJECT") or "default",
                              id=sweep.get("name") or uuid.uuid4().hex[:8],
                              config=json.dumps(sweep, default=str))
        return result["upsertSweep"]["sweep"]["name"]

    module.init = init
    module.finish = finish
    module.join = finish
    module.log = lambda data, **kw: current().log(data, **kw)
    module.log_artifact = lambda artifact, **kw: current().log_artifact(artifact, **kw)
    module.Artifact = BrowserArtifact
    module.Api = BrowserApi
    module.sweep = sweep
