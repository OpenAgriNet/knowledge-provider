#!/usr/bin/env python3
"""Tag documents with a coverage area (a Location metadata fact) and re-index them.

This calls the same API the console's "Save metadata" button uses
(``PUT /documents/{workflow_id}/metadata-review``), so the edit shows in the UI
at once. Qdrant only changes after re-indexing, which ``--reindex`` queues with
``POST /documents/bulk/reindex``.

Scheme searches boost passages whose ``coverage_area_keys`` contain the
farmer's state, so the area scheme must match what the bot sends: ``lgd``.

Examples (dry run is the default; nothing is written without --apply):

    export KP_API_URL=https://kp.example.org  KP_TOKEN=<bearer token>
    python -m scripts.tag_documents_area --ids-file ids.txt \
        --name Karnataka --code-scheme lgd --code 29
    python -m scripts.tag_documents_area --ids-file ids.txt \
        --name Karnataka --code-scheme lgd --code 29 --apply --reindex

Auth, first one set wins:
  KP_TOKEN          a bearer access token (expires in about 5 minutes)
  KP_REFRESH_TOKEN  a refresh token from a console login. The script renews it
                    through <KP_API_URL>/auth/session/refresh (as the console does,
                    since the console client's secret lives only on the API) and
                    renews again on a 401, so a long run keeps going.
  KP_CLIENT_ID + KP_CLIENT_SECRET (+ KP_TOKEN_URL or KP_REALM)   service-account token
Keep tokens in the environment; never write them into this file. The account
needs the review permission to edit and the pipeline permission to re-index.

The ids file has one workflow id per line (a tab-separated file works: the
first column is used; blank lines and lines starting with # are ignored).
Existing metadata on a document is kept; the Location rows are replaced by
the area given, unless --keep-locations is passed.
"""

import argparse
import os
import sys
from pathlib import Path

import httpx

TIMEOUT = 60.0
REINDEX_BATCH = 50


def read_ids(args) -> list[str]:
    ids = list(args.workflow_ids or [])
    if args.ids_file:
        for line in Path(args.ids_file).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                ids.append(line.split("\t")[0].split(",")[0].strip())
    return list(dict.fromkeys(ids))


class TokenAuth(httpx.Auth):
    """Bearer auth that fetches an access token and renews it once on a 401."""

    def __init__(self, token_url: str, client_id: str, *, access_token: str = "", refresh_token: str = "",
                 client_secret: str = "", post=httpx.post):
        self.token_url, self.client_id, self.client_secret = token_url, client_id, client_secret
        self.access_token, self.refresh_token, self._post = access_token, refresh_token, post

    @property
    def can_renew(self) -> bool:
        return bool(self.token_url and (self.refresh_token or self.client_secret))

    def renew(self) -> None:
        if self.refresh_token and not self.client_secret:
            # The console client is confidential and only the API holds its secret,
            # so a refresh token is renewed through the API, as the console does.
            response = self._post(self.token_url, json={"refresh_token": self.refresh_token}, timeout=TIMEOUT)
        else:
            form = {"client_id": self.client_id, "grant_type": "client_credentials", "client_secret": self.client_secret}
            response = self._post(self.token_url, data=form, timeout=TIMEOUT)
        if response.status_code != 200:
            sys.exit(f"Token request failed: {response.status_code} {response.text[:160]}")
        body = response.json()
        self.access_token = body["access_token"]
        self.refresh_token = body.get("refresh_token") or self.refresh_token  # Keycloak may rotate it

    def auth_flow(self, request):
        if not self.access_token:
            self.renew()
        request.headers["Authorization"] = f"Bearer {self.access_token}"
        response = yield request
        if response.status_code == 401 and self.can_renew:
            self.renew()
            request.headers["Authorization"] = f"Bearer {self.access_token}"
            yield request


def build_auth(api_url: str) -> TokenAuth:
    env = lambda name: os.getenv(name, "").strip()  # noqa: E731
    client_id = env("KP_CLIENT_ID") or "knowledge-engine"
    if env("KP_TOKEN") or env("KP_REFRESH_TOKEN"):
        refresh_url = f"{api_url.rstrip('/')}/auth/session/refresh"
        return TokenAuth(refresh_url, client_id, access_token=env("KP_TOKEN"), refresh_token=env("KP_REFRESH_TOKEN"))
    token_url = env("KP_TOKEN_URL") or f"{api_url.rstrip('/')}/auth/realms/{env('KP_REALM') or 'knowledge-engine'}/protocol/openid-connect/token"
    if env("KP_CLIENT_SECRET"):
        return TokenAuth(token_url, client_id, client_secret=env("KP_CLIENT_SECRET"))
    sys.exit("Set KP_TOKEN, KP_REFRESH_TOKEN, or KP_CLIENT_ID + KP_CLIENT_SECRET (+ KP_TOKEN_URL).")


def same_area(fact: dict, area: dict) -> bool:
    got = fact.get("area") or {}
    return (
        fact.get("field") == "location"
        and got.get("codeScheme", "").casefold() == area["codeScheme"].casefold()
        and str(got.get("areaCode", "")).casefold() == area["areaCode"].casefold()
    )


def build_edit(review: dict, area: dict, name: str, keep_locations: bool) -> tuple[dict | None, str]:
    """The PUT body, or None with the reason nothing needs saving."""
    accepted = review.get("accepted") or {}
    facts = list(accepted.get("facts") or [])
    overrides = list(accepted.get("overrides") or [fact["field"] for fact in facts])
    others = [fact for fact in facts if fact.get("field") != "location"]
    old_locations = [fact for fact in facts if fact.get("field") == "location"]
    if any(same_area(fact, area) for fact in old_locations) and (keep_locations or len(old_locations) == 1):
        return None, "already tagged"
    kept = old_locations if keep_locations else []
    new_fact = {"field": "location", "value": name, "area": area}
    if "location" not in overrides:
        overrides.append("location")
    return {"version": review["version"], "overrides": overrides, "facts": [*others, *kept, new_fact]}, "tag"


def tag_document(client: httpx.Client, workflow_id: str, area: dict, name: str, apply: bool, keep_locations: bool) -> tuple[bool, str]:
    path = f"/documents/{workflow_id}/metadata-review"
    for attempt in (1, 2):
        got = client.get(path)
        if got.status_code != 200:
            return False, f"read failed: {got.status_code} {got.text[:120]}"
        review = got.json()
        if "version" not in review:
            return False, "no edit permission (no version returned)"
        body, why = build_edit(review, area, name, keep_locations)
        if body is None:
            return True, why
        if not apply:
            return True, "would tag"
        saved = client.put(path, json=body)
        if saved.status_code == 200:
            return True, "tagged"
        if saved.status_code == 409 and attempt == 1:
            continue  # the document changed between read and save: read again once
        return False, f"save failed: {saved.status_code} {saved.text[:160]}"
    return False, "save failed"


def reindex(client: httpx.Client, ids: list[str]) -> int:
    failed = 0
    for start in range(0, len(ids), REINDEX_BATCH):
        batch = ids[start:start + REINDEX_BATCH]
        response = client.post("/documents/bulk/reindex", json={"workflow_ids": batch})
        if response.status_code != 200:
            print(f"reindex batch failed: {response.status_code} {response.text[:160]}")
            failed += len(batch)
            continue
        for result in response.json()["results"]:
            print(f"reindex {result['workflow_id']}: {result['message']}")
            failed += 0 if result["ok"] else 1
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("workflow_ids", nargs="*", help="workflow ids to tag")
    parser.add_argument("--ids-file", help="file with one workflow id per line")
    parser.add_argument("--name", required=True, help='location label, e.g. "Karnataka"')
    parser.add_argument("--code-scheme", default="lgd", help="area code scheme (default lgd, what the bot sends)")
    parser.add_argument("--code", required=True, help="area code, e.g. 29 for Karnataka")
    parser.add_argument("--keep-locations", action="store_true", help="keep existing Location rows and add this one")
    parser.add_argument("--apply", action="store_true", help="write the changes (default is a dry run)")
    parser.add_argument("--reindex", action="store_true", help="queue re-indexing of the tagged documents (needs --apply)")
    parser.add_argument("--api-url", default=os.getenv("KP_API_URL", ""), help="KP API base URL (or KP_API_URL)")
    args = parser.parse_args()

    ids = read_ids(args)
    if not ids:
        parser.error("give at least one workflow id or --ids-file")
    if not args.api_url:
        parser.error("set --api-url or KP_API_URL")
    if args.reindex and not args.apply:
        parser.error("--reindex needs --apply")

    area = {"codeScheme": args.code_scheme.strip(), "areaCode": args.code.strip()}
    with httpx.Client(base_url=args.api_url.rstrip("/"), timeout=TIMEOUT, auth=build_auth(args.api_url)) as client:
        tagged, failed = [], 0
        for workflow_id in ids:
            ok, message = tag_document(client, workflow_id, area, args.name, args.apply, args.keep_locations)
            print(f"{'ok  ' if ok else 'FAIL'} {workflow_id}: {message}")
            if not ok:
                failed += 1
            elif message == "tagged":
                tagged.append(workflow_id)
        if args.reindex and tagged:
            failed += reindex(client, tagged)
    mode = "applied" if args.apply else "dry run (use --apply to write)"
    print(f"\n{len(ids)} documents, {len(tagged)} tagged, {failed} failed - {mode}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
