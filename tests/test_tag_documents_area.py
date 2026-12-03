import json

import httpx

from scripts.tag_documents_area import build_edit, tag_document

AREA = {"codeScheme": "lgd", "areaCode": "29"}
VERSION = "a" * 64


def test_new_location_keeps_other_facts_and_adds_override():
    review = {"version": VERSION, "accepted": {"overrides": ["crop"], "facts": [{"field": "crop", "value": "Ragi"}]}}
    body, _ = build_edit(review, AREA, "Karnataka", keep_locations=False)
    assert body["overrides"] == ["crop", "location"]
    assert body["facts"] == [
        {"field": "crop", "value": "Ragi"},
        {"field": "location", "value": "Karnataka", "area": AREA},
    ]


def test_document_without_accepted_metadata_only_overrides_location():
    body, _ = build_edit({"version": VERSION}, AREA, "Karnataka", keep_locations=False)
    assert body["overrides"] == ["location"] and len(body["facts"]) == 1


def test_replaces_other_locations_unless_kept():
    other = {"field": "location", "value": "Goa", "area": {"codeScheme": "lgd", "areaCode": "30"}}
    review = {"version": VERSION, "accepted": {"overrides": ["location"], "facts": [other]}}
    assert [f["value"] for f in build_edit(review, AREA, "Karnataka", False)[0]["facts"]] == ["Karnataka"]
    assert [f["value"] for f in build_edit(review, AREA, "Karnataka", True)[0]["facts"]] == ["Goa", "Karnataka"]


def test_already_tagged_is_skipped():
    done = {"field": "location", "value": "Karnataka", "area": {"codeScheme": "LGD", "areaCode": "29"}}
    review = {"version": VERSION, "accepted": {"overrides": ["location"], "facts": [done]}}
    assert build_edit(review, AREA, "Karnataka", False)[0] is None


def _client(handler):
    return httpx.Client(base_url="https://kp.test", transport=httpx.MockTransport(handler))


def test_dry_run_writes_nothing_and_apply_retries_once_on_stale_version():
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"version": VERSION})
        return httpx.Response(409 if calls.count("PUT") == 1 else 200, json={})

    assert tag_document(_client(handler), "wf", AREA, "Karnataka", False, False) == (True, "would tag")
    assert "PUT" not in calls
    calls.clear()
    assert tag_document(_client(handler), "wf", AREA, "Karnataka", True, False) == (True, "tagged")
    assert calls == ["GET", "PUT", "GET", "PUT"]


def test_reader_without_edit_permission_fails_clearly():
    client = _client(lambda request: httpx.Response(200, json={"accepted": {}}))
    ok, message = tag_document(client, "wf", AREA, "Karnataka", True, False)
    assert not ok and "permission" in message


def test_put_body_matches_api_contract():
    from pipeline.metadata.metadata_edits import MetadataEdit

    body, _ = build_edit({"version": VERSION}, AREA, "Karnataka", False)
    MetadataEdit.model_validate(json.loads(json.dumps(body)))


def test_token_auth_fetches_then_renews_once_on_401():
    from scripts.tag_documents_area import TokenAuth

    issued = iter(["t1", "t2"])
    grants = []

    def post(url, json, timeout):
        grants.append(sorted(json))
        return httpx.Response(200, json={"access_token": next(issued), "refresh_token": "r2"})

    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(401 if len(seen) == 1 else 200, json={})

    auth = TokenAuth("https://kp.test/token", "knowledge-engine", refresh_token="r1", post=post)
    with httpx.Client(base_url="https://kp.test", transport=httpx.MockTransport(handler), auth=auth) as client:
        assert client.get("/x").status_code == 200
    assert seen == ["Bearer t1", "Bearer t2"] and grants == [["refresh_token"], ["refresh_token"]]
    assert auth.refresh_token == "r2"
