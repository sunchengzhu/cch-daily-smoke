"""A version preflight failure must be understandable without opening job logs."""

import json
import re
import urllib.error
from urllib.parse import urlsplit
from unittest import mock

import pytest

from scripts import send_daily_smoke_report as report
from test_daily_smoke_report import complete_env, fields_by_name, github_summary


RC2_TAG = "v0.11.0-rc2"
RC2_COMMIT = "b6f722f5a5459f56bc253547a713de69e4443b02"
RC2_RELEASE_LINK = "[0.11.0-rc2 release](https://github.com/nervosnetwork/fiber/releases/tag/v0.11.0-rc2)"
RC3_TAG = "v0.11.0-rc3"
RC3_COMMIT = "6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4"
RC3_RELEASE_LINK = "[0.11.0-rc3 release](https://github.com/nervosnetwork/fiber/releases/tag/v0.11.0-rc3)"


def version_env(*, mismatch=True):
    env = complete_env()
    env["CCH_REPORT_FNN_VERSION"] = "fnn Fiber v0.10.0 (d6868d1 2026-11-13)"
    env["CCH_REPORT_FNN_RELEASE_TAG"] = "v0.10.0"
    env["CCH_REPORT_FNN_RELEASE_COMMIT"] = "d6868d1f3a389e32865f67475fbb5e7432656c92"
    env["CCH_REPORT_FNN_LATEST_TAG"] = "v0.10.1"
    env["CCH_REPORT_FNN_CHECK"] = json.dumps({
        "status": "version-mismatch" if mismatch else "verified",
        "expected_tag": "v0.10.0-rc3" if mismatch else "v0.10.0",
        "expected_commit": "7c8b0e2" if mismatch else "d6868d1",
        "nodes": {
            "node1": "fnn Fiber v0.10.0 (d6868d1 2026-11-13)",
            "node2": "fnn Fiber v0.10.0 (d6868d1 2026-11-13)",
        },
        "cli_version": "fnn-cli 0.10.0-rc3" if mismatch else "fnn-cli 0.10.0",
        "running": {},
    })
    if mismatch:
        env["CCH_REPORT_JOB_RESULT"] = "failure"
        env["CCH_REPORT_FNN_OUTCOME"] = "failure"
        for key in ("LOCAL", "DIRECT", "RELAY"):
            env[f"CCH_REPORT_{key}_OUTCOME"] = "skipped"
            env[f"CCH_REPORT_{key}_JSON"] = ""
    return env


def test_version_mismatch_is_visible_in_both_report_headlines_and_all_versions():
    env = version_env()
    payload = report.payload_from_env(env)
    embed = payload["embeds"][0]
    summary = github_summary(env)
    versions = fields_by_name(payload)["Version check"]

    assert "Fiber version mismatch" in embed["title"]
    assert summary.startswith("# CCH Daily Smoke · Fiber version mismatch\n")
    assert summary.index("Version check") < summary.index("## Run overview")
    for value in ("v0.10.0-rc3", "d6868d1", "node1", "node2", "CLI", "No payment scenarios ran."):
        assert value in versions
        assert value in summary
    assert not re.search(r"[\u4e00-\u9fff]", json.dumps(payload, ensure_ascii=False) + summary)
    assert embed["color"] == report.FAILURE_COLOR
    assert "Failure diagnosis" not in fields_by_name(payload)


def test_newer_release_is_advisory_when_the_pinned_versions_match():
    env = version_env(mismatch=False)
    embed = report.payload_from_env(env)["embeds"][0]

    assert embed["title"].startswith("✅")
    assert embed["color"] == report.SUCCESS_COLOR
    assert "version mismatch" not in embed["title"]
    fields = fields_by_name(report.payload_from_env(env))
    assert "Version check" not in fields
    assert "Fiber [0.10.0 release]" in fields["Run overview"]
    assert "latest [0.10.1 release]" in fields["Run overview"]
    assert "informational" not in github_summary(env).lower()


def test_matching_release_is_shown_once_without_node_inventory():
    env = version_env(mismatch=False)
    env["CCH_REPORT_FNN_VERSION"] = "fnn Fiber v0.10.1 (d9b6bbd 2026-11-14)"
    env["CCH_REPORT_FNN_RELEASE_TAG"] = "v0.10.1"
    env["CCH_REPORT_FNN_RELEASE_COMMIT"] = "d9b6bbd74faf5b168244e3ddea5b6762a04e0a71"
    check = json.loads(env["CCH_REPORT_FNN_CHECK"])
    check.update({
        "expected_tag": "v0.10.1", "expected_commit": "d9b6bbd",
        "nodes": {node:env["CCH_REPORT_FNN_VERSION"] for node in ("node1", "node2")},
        "running": {node:"0.10.1 (d9b6bbd 2026-11-14)" for node in ("node1", "node2")},
        "cli_version": "fnn-cli 0.10.1",
    })
    env["CCH_REPORT_FNN_CHECK"] = json.dumps(check)
    payload = report.payload_from_env(env)
    rendered = json.dumps(payload, ensure_ascii=False)
    summary = github_summary(env)
    link = "[0.10.1 release](https://github.com/nervosnetwork/fiber/releases/tag/v0.10.1)"

    assert set(fields_by_name(payload)) == {"Run overview", "Scenarios"}
    assert fields_by_name(payload)["Run overview"].splitlines()[1] == f"Fiber {link}"
    assert rendered.count(link) == summary.count(link) == 1
    for value in ("node1", "node2", "CLI", "d9b6bbd", "Latest", "Version check", "Package"):
        assert value not in rendered
        assert value not in summary
    assert not re.search(r"[\u4e00-\u9fff]", rendered + summary)


@pytest.mark.parametrize(
    ("status", "expected_commit", "actual_commit", "show_pr"),
    [
        ("verified", "54669b4", "54669b4", True),
        ("verified", "abcdef0", "abcdef0", False),
        ("verified", "54669b4", "abcdef0", False),
        ("version-mismatch", "54669b4", "54669b4", False),
    ],
)
def test_legacy_pr_link_requires_a_verified_matching_commit(status, expected_commit, actual_commit, show_pr):
    version = f"fnn Fiber v0.11.0-rc1 ({actual_commit} 2026-11-30)"
    env = complete_env()
    env.update({
        "CCH_REPORT_FIBER_SOURCE": "pr",
        "CCH_REPORT_FIBER_PR_NUMBER": "1812",
        "CCH_REPORT_FIBER_PR_COMMIT": "54669b4",
        "CCH_REPORT_FNN_VERSION": version,
        "CCH_REPORT_FNN_CHECK": json.dumps({"status": status, "expected_commit": expected_commit}),
    })
    expected = f"`v0.11.0-rc1 ({actual_commit})`"
    if show_pr:
        expected += " · [PR #1812](https://github.com/nervosnetwork/fiber/pull/1812)"
    assert_fiber_version(env, expected)


def assert_fiber_version(env, expected):
    overview = fields_by_name(report.payload_from_env(env))["Run overview"]
    assert f"Fiber {expected}" in overview.splitlines()
    assert f"| Fiber | {expected} |" in github_summary(env).splitlines()


def test_matching_rc_release_is_linked_ahead_of_pr():
    env = complete_env()
    env.update({
        "CCH_REPORT_FNN_VERSION": "fnn Fiber v0.11.0-rc2 (b6f722f 2026-12-02)",
        "CCH_REPORT_FNN_RELEASE_TAG": RC2_TAG,
        "CCH_REPORT_FNN_RELEASE_COMMIT": RC2_COMMIT,
        "CCH_REPORT_FNN_PR_NUMBER": "1812",
    })

    assert_fiber_version(env, RC2_RELEASE_LINK)


@pytest.mark.parametrize("pr_number", ["", "1812"])
def test_same_tag_with_different_commit_uses_observed_version(pr_number):
    env = version_env(mismatch=False)
    env["CCH_REPORT_FNN_RELEASE_COMMIT"] = "d9b6bbd74faf5b168244e3ddea5b6762a04e0a71"
    env["CCH_REPORT_FNN_LATEST_TAG"] = ""
    env["CCH_REPORT_FNN_PR_NUMBER"] = pr_number
    expected = "`v0.10.0 (d6868d1)`"
    if pr_number:
        expected += " · [PR #1812](https://github.com/nervosnetwork/fiber/pull/1812)"
    assert_fiber_version(env, expected)


def test_unparseable_commit_preserves_binary_version_text():
    env = complete_env()
    env["CCH_REPORT_FNN_VERSION"] = "fnn Fiber v0.9.0 (unknown unknown)"
    assert_fiber_version(env, "`fnn Fiber v0.9.0 (unknown unknown)`")


def test_same_tag_rpc_commit_mismatch_keeps_the_actual_difference():
    env = version_env()
    check = json.loads(env["CCH_REPORT_FNN_CHECK"])
    check.update({
        "expected_tag": "v0.10.1", "expected_commit": "d9b6bbd",
        "problems": [{
            "component": "node2 RPC", "kind": "version-mismatch",
            "expected": "v0.10.1 (d9b6bbd)", "actual": "0.10.1 (abcdef0 2026-11-13)",
        }],
    })
    env["CCH_REPORT_FNN_CHECK"] = json.dumps(check)
    versions = fields_by_name(report.payload_from_env(env))["Version check"]

    assert "Expected: v0.10.1 (d9b6bbd)" in versions
    assert "node2 RPC: 0.10.1 (abcdef0 2026-11-13)" in versions
    assert "node1" not in versions
    assert "CLI" not in versions
    assert "abcdef0" in github_summary(env)


def test_unavailable_latest_release_does_not_hide_the_actual_mismatch():
    env = version_env()
    env["CCH_REPORT_FNN_LATEST_TAG"] = ""
    versions = fields_by_name(report.payload_from_env(env))["Version check"]

    assert "Fiber version mismatch" in report.payload_from_env(env)["embeds"][0]["title"]
    assert "latest" not in fields_by_name(report.payload_from_env(env))["Run overview"]
    assert "v0.10.0-rc3" in versions


@pytest.mark.parametrize("raw", ["[]", "null", "{broken"])
def test_invalid_version_diagnostic_does_not_invent_a_version_cause(raw):
    env = version_env()
    env["CCH_REPORT_FNN_CHECK"] = raw
    embed = report.payload_from_env(env)["embeds"][0]

    assert "version mismatch" not in embed["title"]
    assert "Version check" not in fields_by_name(report.payload_from_env(env))


@pytest.mark.parametrize("fail", [False, True])
def test_release_lookup_is_bounded_and_never_installs_anything(monkeypatch, tmp_path, fail):
    destination = tmp_path / "env"
    monkeypatch.setenv("GITHUB_ENV", str(destination))
    response = mock.MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps({
        "tag_name": "v0.10.1", "prerelease": False, "draft": False,
    }).encode()
    urlopen = mock.Mock(side_effect=OSError("offline")) if fail else mock.Mock(return_value=response)
    monkeypatch.setattr(report.urllib.request, "urlopen", urlopen)

    report.main(["--check-latest-release"])

    assert urlopen.call_args.kwargs["timeout"] == 8
    assert urlopen.call_args.args[0].full_url == report.FIBER_RELEASE_API
    assert destination.read_text() == f"CCH_REPORT_FNN_LATEST_TAG={'v0.10.1' if not fail else ''}\n"


def mock_fiber_api(monkeypatch, responses):
    def open_response(request, *, timeout):
        assert 0 < timeout <= 8
        url = urlsplit(request.full_url)
        assert url.netloc == "api.github.com"
        if url.path.endswith("/pulls"):
            assert url.query == "per_page=2"
        data = responses[url.path]
        if isinstance(data, OSError):
            raise data
        if isinstance(data, int):
            raise urllib.error.HTTPError(request.full_url, data, "GitHub API error", None, None)
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(data).encode()
        return response

    urlopen = mock.Mock(side_effect=open_response)
    monkeypatch.setattr(report.urllib.request, "urlopen", urlopen)
    return urlopen


@pytest.mark.parametrize(
    ("tag_exists", "commit_matches", "pulls", "expected_pr"),
    [
        (True, True, [], ""),
        (True, False, [{"number": 1812}], "1812"),
        (True, False, [{"number": 1812}, {"number": 1813}], ""),
        (False, False, [], ""),
    ],
)
def test_resolve_fiber_version_checks_the_tag_commit_then_pr(
    monkeypatch, tmp_path, tag_exists, commit_matches, pulls, expected_pr,
):
    destination = tmp_path / "env"
    monkeypatch.setenv("GITHUB_ENV", str(destination))
    monkeypatch.setenv("CCH_REPORT_FNN_VERSION", "fnn Fiber v0.11.0-rc2 (b6f722f 2026-12-02)")
    tag = "v0.11.0-rc2"
    observed_sha = RC2_COMMIT
    different_sha = "abcdef0" + "a" * 33
    tag_path = f"/repos/nervosnetwork/fiber/releases/tags/{tag}"
    commit_path = f"/repos/nervosnetwork/fiber/commits/refs/tags/{tag}"
    pr_path = "/repos/nervosnetwork/fiber/commits/b6f722f/pulls"
    latest_path = "/repos/nervosnetwork/fiber/releases/latest"
    responses = {
        tag_path: {
            "tag_name": tag, "draft": False, "prerelease": True, "target_commitish": "develop",
        } if tag_exists else 404,
        commit_path: {"sha": observed_sha if commit_matches else different_sha},
        pr_path: pulls,
        latest_path: {"tag_name": "v0.10.1", "draft": False, "prerelease": False},
    }

    urlopen = mock_fiber_api(monkeypatch, responses)
    report.main(["--resolve-fiber-version"])

    expected_paths = [tag_path]
    if tag_exists:
        expected_paths.append(commit_path)
    if not commit_matches:
        expected_paths.append(pr_path)
    expected_paths.append(latest_path)
    assert [urlsplit(call.args[0].full_url).path for call in urlopen.call_args_list] == expected_paths
    assert dict(line.split("=", 1) for line in destination.read_text().splitlines()) == {
        "CCH_REPORT_FNN_RELEASE_TAG": tag if commit_matches else "",
        "CCH_REPORT_FNN_RELEASE_COMMIT": observed_sha if commit_matches else "",
        "CCH_REPORT_FNN_PR_NUMBER": expected_pr,
        "CCH_REPORT_FNN_LATEST_TAG": "v0.10.1",
    }


@pytest.mark.parametrize(
    ("release_response", "tag_response", "observed_commit", "use_recorded"),
    [
        pytest.param(403, 403, RC2_COMMIT[:7], True, id="rate-limit"),
        pytest.param(429, 429, RC2_COMMIT[:7], True, id="too-many-requests"),
        pytest.param(503, 503, RC2_COMMIT[:7], True, id="service-unavailable"),
        pytest.param(TimeoutError(), TimeoutError(), RC2_COMMIT[:7], True, id="network-timeout"),
        pytest.param(
            {"tag_name": RC2_TAG, "draft": False}, 403, RC2_COMMIT[:7], True,
            id="tag-endpoint-unavailable",
        ),
        pytest.param(403, {"sha": RC2_COMMIT}, RC2_COMMIT, True, id="release-endpoint-unavailable"),
        pytest.param(404, 403, RC2_COMMIT[:7], False, id="deleted-release"),
        pytest.param(403, 404, RC2_COMMIT[:7], False, id="deleted-tag"),
        pytest.param(
            {"tag_name": RC2_TAG, "draft": True}, 403, RC2_COMMIT[:7], False, id="draft-release",
        ),
        pytest.param(
            {"tag_name": "v0.11.0-rc1", "draft": False}, 403, RC2_COMMIT[:7], False,
            id="different-live-release-tag",
        ),
        pytest.param(
            403, {"sha": "abcdef0" + "a" * 33}, RC2_COMMIT[:7], False, id="different-live-tag-commit",
        ),
        pytest.param(
            403, {"sha": RC2_COMMIT[:7] + "a" * 33}, RC2_COMMIT[:7], False,
            id="different-live-tag-commit-with-same-prefix",
        ),
        pytest.param(403, 403, "abcdef0", False, id="different-observed-commit"),
    ],
)
def test_resolve_fiber_version_uses_recorded_rc2_release_only_when_supported(
    monkeypatch, tmp_path, release_response, tag_response, observed_commit, use_recorded,
):
    destination = tmp_path / "env"
    version = f"fnn Fiber {RC2_TAG} ({observed_commit} 2026-12-02)"
    monkeypatch.setenv("GITHUB_ENV", str(destination))
    monkeypatch.setenv("CCH_REPORT_FNN_VERSION", version)
    repo = "/repos/nervosnetwork/fiber"
    tag_path = f"{repo}/commits/refs/tags/{RC2_TAG}"
    pr_path = f"{repo}/commits/{observed_commit}/pulls"
    urlopen = mock_fiber_api(monkeypatch, {
        f"{repo}/releases/tags/{RC2_TAG}": release_response,
        tag_path: tag_response,
        pr_path: [],
        f"{repo}/releases/latest": 403,
    })

    report.main(["--resolve-fiber-version"])

    metadata = dict(line.split("=", 1) for line in destination.read_text().splitlines())
    assert metadata["CCH_REPORT_FNN_RELEASE_TAG"] == (RC2_TAG if use_recorded else "")
    assert metadata["CCH_REPORT_FNN_RELEASE_COMMIT"] == (RC2_COMMIT if use_recorded else "")
    called_paths = [urlsplit(call.args[0].full_url).path for call in urlopen.call_args_list]
    assert (pr_path in called_paths) != use_recorded
    if not RC2_COMMIT.startswith(observed_commit):
        assert tag_path not in called_paths
    env = {**complete_env(), **metadata, "CCH_REPORT_FNN_VERSION": version}
    expected = RC2_RELEASE_LINK if use_recorded else f"`{RC2_TAG} ({observed_commit[:7]})`"
    assert_fiber_version(env, expected)


def test_resolve_fiber_version_preserves_recorded_rc3_release_during_api_outage(monkeypatch, tmp_path):
    destination = tmp_path / "env"
    version = f"fnn Fiber {RC3_TAG} ({RC3_COMMIT[:7]} 2026-12-28)"
    monkeypatch.setenv("GITHUB_ENV", str(destination))
    monkeypatch.setenv("CCH_REPORT_FNN_VERSION", version)
    repo = "/repos/nervosnetwork/fiber"
    mock_fiber_api(monkeypatch, {
        f"{repo}/releases/tags/{RC3_TAG}": 403,
        f"{repo}/commits/refs/tags/{RC3_TAG}": 403,
        f"{repo}/releases/latest": 403,
    })

    report.main(["--resolve-fiber-version"])

    metadata = dict(line.split("=", 1) for line in destination.read_text().splitlines())
    assert metadata == {
        "CCH_REPORT_FNN_RELEASE_TAG": RC3_TAG,
        "CCH_REPORT_FNN_RELEASE_COMMIT": RC3_COMMIT,
        "CCH_REPORT_FNN_PR_NUMBER": "",
        "CCH_REPORT_FNN_LATEST_TAG": "",
    }
    env = {**complete_env(), **metadata, "CCH_REPORT_FNN_VERSION": version}
    assert_fiber_version(env, RC3_RELEASE_LINK)


def test_version_field_preserves_discord_limits():
    env = version_env()
    check = json.loads(env["CCH_REPORT_FNN_CHECK"])
    check["nodes"]["node1"] = "😀" * 4000
    env["CCH_REPORT_FNN_CHECK"] = json.dumps(check)
    embed = report.payload_from_env(env)["embeds"][0]
    units = lambda value: len(value.encode("utf-16-le")) // 2

    assert all(units(field["value"]) <= 1024 for field in embed["fields"])
    assert sum(units(field["name"]) + units(field["value"]) for field in embed["fields"]) + units(embed["title"]) + units(embed["description"]) + units(embed["footer"]["text"]) <= 6000
