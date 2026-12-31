"""Behavioural tests for the integration draft entry point.

A fake GitHub client stands in for the REST API so the channel, versioning and
draft-selection logic can be exercised without any network access.
"""

from __future__ import annotations

from typing import Any

import pytest
import update_integration_draft as entry


class FakeClient:
    def __init__(
        self,
        releases: list[dict[str, Any]],
        pull_requests: list[dict[str, Any]],
        *,
        files_by_pull_request: dict[int, list[dict[str, Any]]] | None = None,
    ) -> None:
        self._releases = releases
        self._pull_requests = pull_requests
        self._files_by_pull_request = files_by_pull_request or {}
        self.created: list[dict[str, Any]] = []
        self.updated: list[tuple[int, dict[str, Any]]] = []
        self.release_requests = 0

    def releases(self) -> list[dict[str, Any]]:
        self.release_requests += 1
        return self._releases

    def commit_sha(self, ref: str) -> str:
        return f"sha-of-{ref}"

    def commit_shas_since(self, base_sha: str | None, head_ref: str) -> list[str]:
        return ["sha1", "sha2"]

    def merged_pull_requests(self, commit_shas: list[str]) -> list[dict[str, Any]]:
        return self._pull_requests

    def pull_request_file_details(self, number: int) -> list[dict[str, Any]]:
        return self._files_by_pull_request.get(number, [])

    def create_release(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.created.append(payload)
        return {"id": 999, **payload}

    def update_release(self, release_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        self.updated.append((release_id, payload))
        return {"id": release_id, **payload}


def release(tag: str, *, draft: bool = False, prerelease: bool = False, release_id: int = 1) -> dict[str, Any]:
    return {"id": release_id, "tag_name": tag, "draft": draft, "prerelease": prerelease}


def pr(number: int, title: str, labels: list[str] | None = None, author: str = "octocat") -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "labels": [{"name": name} for name in (labels or [])],
        "user": {"login": author},
    }


def run(monkeypatch: pytest.MonkeyPatch, client: FakeClient, channel: str, head_ref: str) -> FakeClient:
    monkeypatch.setattr(entry, "GitHubClient", lambda *_args, **_kwargs: client)
    # Never reach the network for the supporters section during tests.
    monkeypatch.setattr(entry, "build_supporters_section", lambda: "")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("CHANNEL", channel)
    monkeypatch.setenv("HEAD_REF", head_ref)
    entry.main()
    return client


def test_stable_creates_draft_and_resolves_minor(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0"), release("v1.21.0")],
        pull_requests=[pr(10, "feat: add sensor"), pr(11, "fix: crash")],
    )
    run(monkeypatch, client, channel="stable", head_ref="master")

    assert len(client.created) == 1
    payload = client.created[0]
    assert payload["tag_name"] == "v1.23.0"  # minor bump off latest stable
    assert payload["prerelease"] is False
    assert payload["draft"] is True
    assert "### 🚀 Features" in payload["body"]
    assert "- #10 Add sensor @octocat" in payload["body"]
    assert client.release_requests == 1


@pytest.mark.parametrize("channel", ["stable", "beta"])
def test_config_entry_warning_only_for_1_29_0(monkeypatch: pytest.MonkeyPatch, channel: str) -> None:
    client = FakeClient([release("v1.28.0")], [pr(5411, "refactor: migrate settings"), pr(5412, "feat: groups")])
    run(monkeypatch, client, channel, head_ref="master")
    body = client.created[0]["body"]
    assert body.startswith("> [!WARNING]")
    assert "backup before updating" in body
    assert "v1.28.0 cannot load" in body
    assert "v1.28.0 can ignore settings" in body
    assert "restore your pre-update backup" in body
    assert "## Changes" in body

    following = FakeClient([release("v1.29.0")], [pr(5500, "fix: sensor")])
    run(monkeypatch, following, channel, head_ref="master")
    assert following.created[0]["body"].startswith("## Changes")


def test_stable_updates_existing_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0"), release("v1.23.0", draft=True, release_id=77)],
        pull_requests=[pr(10, "fix: crash")],
    )
    run(monkeypatch, client, channel="stable", head_ref="master")

    assert not client.created
    assert client.updated[0][0] == 77
    assert client.updated[0][1]["tag_name"] == "v1.22.1"  # patch bump


def test_beta_creates_prerelease_with_first_beta_number(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0")],
        pull_requests=[pr(10, "feat: add sensor")],
    )
    run(monkeypatch, client, channel="beta", head_ref="beta")

    payload = client.created[0]
    assert payload["tag_name"] == "v1.23.0-beta.0"
    assert "- #10 Add sensor @octocat" in payload["body"]
    assert payload["prerelease"] is True


def test_beta_number_increments_past_published_betas(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0"), release("v1.23.0-beta.0", prerelease=True)],
        pull_requests=[pr(10, "feat: add sensor")],
    )
    run(monkeypatch, client, channel="beta", head_ref="beta")

    assert client.created[0]["tag_name"] == "v1.23.0-beta.1"


def test_channels_do_not_touch_each_others_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    # A beta draft exists; a stable push must create a new stable draft, not update the beta one.
    client = FakeClient(
        releases=[release("v1.22.0"), release("v1.23.0-beta.0", draft=True, prerelease=True, release_id=55)],
        pull_requests=[pr(10, "feat: add sensor")],
    )
    run(monkeypatch, client, channel="stable", head_ref="master")

    assert not client.updated
    assert client.created[0]["prerelease"] is False


def test_excluded_labels_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0")],
        pull_requests=[
            pr(10, "chore: bump dep", labels=["dependencies"]),
            pr(11, "feat: measure thing", labels=["measure-tool"]),
            pr(12, "docs: internal", labels=["skip-changelog"]),
        ],
    )
    run(monkeypatch, client, channel="stable", head_ref="master")

    # Every PR is excluded, so nothing is drafted.
    assert not client.created
    assert not client.updated


def test_generated_supporters_footer_is_appended(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(releases=[release("v1.22.0")], pull_requests=[pr(10, "fix: x")])
    monkeypatch.setattr(entry, "GitHubClient", lambda *_a, **_k: client)
    monkeypatch.setattr(entry, "build_supporters_section", lambda: "## Supporters\n\nAlice\n")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("CHANNEL", "stable")
    monkeypatch.setenv("HEAD_REF", "master")
    entry.main()

    assert client.created[0]["body"].endswith("## Supporters\n\nAlice\n")


def test_new_power_profiles_are_grouped_with_unique_authors(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0")],
        pull_requests=[
            pr(10, "Add one", labels=["powerprofile"], author="alice"),
            pr(11, "Add two", labels=["powerprofile"], author="bob"),
            pr(12, "Add another", labels=["powerprofile"], author="alice"),
            pr(13, "fix: ordinary change", labels=["bugfix"], author="carol"),
        ],
        files_by_pull_request={
            10: [{"filename": "profile_library/acme/one/model.json", "status": "added"}],
            11: [
                {"filename": "profile_library/acme/two/model.json", "status": "added"},
                {"filename": "profile_library/acme/three/model.json", "status": "added"},
                {"filename": "profile_library/library.json", "status": "modified"},
            ],
            12: [{"filename": "profile_library/acme/four/model.json", "status": "added"}],
        },
    )

    run(monkeypatch, client, channel="stable", head_ref="master")

    body = client.created[0]["body"]
    assert (
        "- 4 new power profiles by @alice and @bob — [See what's new](https://library.powercalc.nl/whats-new)"
    ) in body
    assert "#10 Add one" not in body
    assert "#11 Add two" not in body
    assert "#12 Add another" not in body
    assert "- #13 Ordinary change @carol" in body


def test_single_new_profile_uses_singular_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0")],
        pull_requests=[pr(10, "Add profile", labels=["powerprofile"], author="alice")],
        files_by_pull_request={
            10: [{"filename": "profile_library/acme/one/model.json", "status": "added"}],
        },
    )

    run(monkeypatch, client, channel="stable", head_ref="master")

    assert "- 1 new power profile by @alice — [See what's new]" in client.created[0]["body"]


def test_updated_and_removed_profiles_keep_existing_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(
        releases=[release("v1.22.0")],
        pull_requests=[
            pr(10, "Update profile", labels=["powerprofile"], author="alice"),
            pr(11, "Remove profile", labels=["powerprofile"], author="bob"),
        ],
        files_by_pull_request={
            10: [{"filename": "profile_library/acme/one/model.json", "status": "modified"}],
            11: [{"filename": "profile_library/acme/two/model.json", "status": "removed"}],
        },
    )

    run(monkeypatch, client, channel="stable", head_ref="master")

    body = client.created[0]["body"]
    assert "- #10 Update profile @alice" in body
    assert "- #11 Remove profile @bob" in body
    assert "new power profile" not in body


def test_supporters_failure_does_not_block_drafting(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(releases=[release("v1.22.0")], pull_requests=[pr(10, "fix: x")])
    monkeypatch.setattr(entry, "GitHubClient", lambda *_a, **_k: client)

    def boom() -> str:
        raise RuntimeError("BMC down")

    monkeypatch.setattr(entry, "build_supporters_section", boom)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("CHANNEL", "stable")
    monkeypatch.setenv("HEAD_REF", "master")
    entry.main()

    assert client.created[0]["tag_name"] == "v1.22.1"
    assert "## Changes" in client.created[0]["body"]


def test_no_stable_release_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(releases=[release("v1.0.0-beta.0", prerelease=True)], pull_requests=[pr(10, "fix: x")])
    run(monkeypatch, client, channel="stable", head_ref="master")
    assert not client.created
    assert not client.updated
