"""Publish pure-Python wheels to the TaIQ S3 package index.

Usage: python tools/publish_s3.py dist/*.whl ../clearml-skinny/dist/*.whl ...
AWS credentials are read from the normal boto3 credential chain.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
from pathlib import Path

import boto3
from packaging.utils import parse_wheel_filename


def publish(bucket: str, region: str, wheels: list[Path]) -> None:
    client = boto3.client("s3", region_name=region)
    base = f"https://{bucket}.s3.{region}.amazonaws.com"
    projects: dict[str, list[dict]] = {}
    for path in wheels:
        name, version, _, _ = parse_wheel_filename(path.name)
        project = str(name).replace("_", "-")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        client.put_object(Bucket=bucket, Key=f"packages/{path.name}", Body=data,
                          ContentType="application/octet-stream")
        projects.setdefault(project, []).append({
            "filename": path.name, "version": str(version),
            "url": f"{base}/packages/{path.name}",
            "digests": {"sha256": digest}, "packagetype": "bdist_wheel",
            "python_version": "py3", "requires_python": ">=3.9",
            "size": len(data), "yanked": False,
        })

    for project, files in projects.items():
        links = "".join(
            f'<a href="../../packages/{html.escape(item["filename"])}#sha256={item["digests"]["sha256"]}">'
            f'{html.escape(item["filename"])}</a>' for item in files)
        page = f"<!doctype html><html><body>{links}</body></html>".encode()
        for key in (f"simple/{project}/", f"simple/{project}/index.html"):
            client.put_object(Bucket=bucket, Key=key, Body=page,
                              ContentType="text/html; charset=utf-8")
        releases = {}
        for item in files:
            releases.setdefault(item["version"], []).append(item)
        body = json.dumps({"info": {"name": project, "version": files[-1]["version"],
                       "requires_python": ">=3.9"}, "releases": releases,
                       "urls": files, "last_serial": 1}).encode()
        client.put_object(Bucket=bucket, Key=f"pypi/{project}/json", Body=body,
                          ContentType="application/json")
        print(f"{project}: {len(files)} wheel(s)")

    root = "<!doctype html><html><body>" + "".join(
        f'<a href="{html.escape(name)}/">{html.escape(name)}</a>' for name in sorted(projects)) + "</body></html>"
    for key in ("simple/", "simple/index.html"):
        client.put_object(Bucket=bucket, Key=key, Body=root.encode(),
                          ContentType="text/html; charset=utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("wheels", nargs="+", type=Path)
    parser.add_argument("--bucket", default="einnovator-pipy")
    parser.add_argument("--region", default="eu-west-1")
    args = parser.parse_args()
    publish(args.bucket, args.region, args.wheels)
